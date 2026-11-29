"""Record each batch locally and upload media over DTU or Wi-Fi."""
import hashlib
import json
import os
from pathlib import Path
import signal
import subprocess
from threading import Thread
import time

CHUNK = 128 * 1024


def store(path, item):
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(item))
    temporary.replace(path)


class Video:
    def __init__(self, directory, token, url, mounted, dtu_request=None):
        self.directory = directory
        self.url = (url or "").rstrip("/")
        self.dtu_request = dtu_request
        self.chunk_size = 4500 if dtu_request else CHUNK
        self.mounted = mounted
        self.auth = Path("/run/eai-media-auth")
        fd = os.open(self.auth, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as stream:
            stream.write(f"Authorization: Bearer {token}\n")
        self.process = None
        self.deadline = None
        if self.mounted():
            for incomplete in self.directory.glob("*.mp4.part"):
                session = incomplete.name.removesuffix(".mp4.part")
                metadata = self.directory / f"{session}.video.json"
                if not metadata.exists():
                    store(metadata, {"started_ms": 0, "failed": True, "reported": False})
        Thread(target=self.work, daemon=True).start()

    def start(self, session, started_ms):
        self.session = session
        self.started_ms = started_ms
        self.deadline = None
        self.temporary = self.directory / f"{session}.mp4.part"
        pipeline = [
            "gst-launch-1.0", "-q", "-e", "v4l2src", "device=/dev/video0",
            "io-mode=mmap", "!", "image/jpeg,width=1280,height=720,framerate=30/1",
            "!", "jpegdec", "!", "videorate", "!",
            "video/x-raw,framerate=15/1,format=I420", "!",
            "x264enc", "bitrate=500", "speed-preset=ultrafast",
            "tune=zerolatency", "key-int-max=30", "!",
            "video/x-h264,profile=baseline", "!", "h264parse", "!",
            "mp4mux", "!", "filesink", f"location={self.temporary}",
        ]
        try:
            self.process = subprocess.Popen(pipeline)
        except OSError:
            self.finish(False)

    def stop(self):
        if self.process and self.deadline is None:
            self.process.send_signal(signal.SIGINT)
            self.deadline = time.monotonic() + 10

    def tick(self):
        if self.process is None:
            return
        result = self.process.poll()
        if result is not None:
            good = (
                result == 0 and self.deadline is not None
                and self.temporary.exists() and self.temporary.stat().st_size > 0
            )
            self.finish(good)
        elif self.deadline is not None and time.monotonic() >= self.deadline:
            self.process.kill()

    def finish(self, good):
        if good:
            with self.temporary.open("rb") as video:
                os.fsync(video.fileno())
            self.temporary.replace(self.directory / f"{self.session}.mp4")
        store(self.directory / f"{self.session}.video.json", {
            "started_ms": self.started_ms, "failed": not good, "reported": False,
        })
        self.process = None
        self.deadline = None

    def request(self, path, data=None, extra=None):
        if self.dtu_request:
            status, reply = self.dtu_request(path, data, extra)
            if status == 410:
                return None
            if status != 200:
                raise OSError(f"DTU media HTTP {status}")
            return reply
        command = [
            "curl", "--http1.1", "--interface", "wlan0", "--proto", "=https",
            "--connect-timeout", "12", "--max-time", "45", "-sS",
            "-H", "@" + str(self.auth), "-w", "\n%{http_code}",
        ]
        for name, value in (extra or {}).items():
            command.extend(["-H", f"{name}: {value}"])
        if data is not None:
            command.extend(["--data-binary", "@-"])
        result = subprocess.run(command + [self.url + path], input=data, capture_output=True)
        if result.returncode:
            raise OSError(result.stderr.decode(errors="replace").strip())
        raw, status = result.stdout.rsplit(b"\n", 1)
        if status == b"410":
            return None
        if status != b"200":
            raise OSError(f"Media HTTP {status.decode()}")
        return json.loads(raw)

    def upload(self, session, kind, path, started=0):
        digest = hashlib.sha256()
        size = path.stat().st_size
        with path.open("rb") as stream:
            while chunk := stream.read(CHUNK):
                digest.update(chunk)
            offset = 0
            headers = {"X-File-Size": size, "X-SHA256": digest.hexdigest(), "X-Video-Started": started}
            restarts = 0
            while offset < size:
                stream.seek(offset)
                payload = stream.read(self.chunk_size if offset else 1)
                reply = self.request(f"/device/{session}/{kind}", payload, {**headers, "X-Offset": offset})
                if reply is None:
                    return False
                if reply.get("done"):
                    return True
                next_offset = reply["offset"]
                if next_offset <= offset:
                    restarts += 1
                if restarts > 4 or not 0 <= next_offset < size:
                    raise OSError("Media upload stopped progressing")
                offset = next_offset
        return False

    def job(self, job):
        session, action = job["id"], job["action"]
        info = self.directory / f"{session}.video.json"
        imu = self.directory / f"{session}.imu-saved"
        video = self.directory / f"{session}.mp4"
        result = "ok"
        if action == "purge":
            for path in (imu, video, info, video.with_suffix(".mp4.part")):
                path.unlink(missing_ok=True)
        else:
            source = imu if action == "imu" else video
            if not source.is_file():
                result = "missing"
            else:
                metadata = json.loads(info.read_text()) if info.exists() else {}
                if not self.upload(session, action, source, metadata.get("started_ms", 0)):
                    result = "failed"
                if action == "video" and result == "ok" and info.exists():
                    store(info, {**metadata, "reported": True})
        self.request(f"/device/{session}/status", json.dumps({
            "nonce": job["nonce"], "result": result, "action": action,
        }).encode())

    def work(self):
        while True:
            try:
                if self.mounted():
                    for job in self.request("/device/jobs"):
                        self.job(job)
                    for info in sorted(self.directory.glob("*.video.json")):
                        metadata = json.loads(info.read_text())
                        if metadata["reported"]:
                            continue
                        session = info.name.removesuffix(".video.json")
                        if not (self.directory / f"{session}.imu-saved").exists():
                            continue
                        if metadata["failed"] or not (self.directory / f"{session}.mp4").is_file():
                            self.request(f"/device/{session}/status", b'{"recording_failed":true}')
                        else:
                            self.upload(session, "video", self.directory / f"{session}.mp4", metadata["started_ms"])
                        store(info, {**metadata, "reported": True})
            except (OSError, ValueError, KeyError, subprocess.SubprocessError) as error:
                transport = "DTU" if self.dtu_request else "Wi-Fi"
                print(f"{transport} media transfer pending: {error}", flush=True)
            time.sleep(1 if self.dtu_request else 5)
