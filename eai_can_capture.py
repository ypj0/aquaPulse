#!/usr/bin/env python3
"""Capture HWT605-CAN locally and transfer the file only after STOP."""
import argparse
import base64
import binascii
import json
import os
from pathlib import Path
from queue import Empty, SimpleQueue
import re
import selectors
import socket
import struct
import subprocess
import termios
from threading import Event
import time
from uuid import uuid4

from eai_video import Video

SAMPLE = struct.Struct("<Ihhhhhh")
HEADER = struct.Struct("<QQ")
CHUNK_BYTES = 4800
TF_DIRECTORY = Path("/mnt/imu-data/pond-captures")


def open_serial(path):
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY)
    mode = termios.tcgetattr(fd)
    mode[:6] = [
        0, 0, termios.CS8 | termios.CREAD | termios.CLOCAL, 0,
        termios.B115200, termios.B115200,
    ]
    mode[6][termios.VMIN] = 1
    mode[6][termios.VTIME] = 0
    termios.tcsetattr(fd, termios.TCSANOW, mode)
    return fd


class MediaCommand:
    def __init__(self, path, data, headers):
        self.id = uuid4().hex
        headers = headers or {}
        payload = base64.b64encode(data).decode() if data else "-"
        crc = f"{binascii.crc32(data):08x}" if data else "-"
        values = [headers.get(key, "-") for key in ("X-File-Size", "X-SHA256", "X-Video-Started", "X-Offset")]
        self.message = " ".join(map(str, ("MEDIA", self.id, path, *values, crc, payload)))
        self.completed = Event()
        self.result = None

    def respond(self, status, payload):
        try:
            self.result = (int(status), json.loads(base64.b64decode(payload, validate=True)))
        except (ValueError, binascii.Error):
            pass
        self.completed.set()


class Capture:
    def __init__(self, serial, directory, token, media_url=None, media_dtu=False):
        self.serial = serial
        self.directory = directory
        self.token = token
        self.session = None
        self.acceleration = None
        self.output = None
        self.pending = None
        self.ready = False
        self.waiting = None
        self.retry_at = 0.0
        self.heartbeat = 0.0
        self.heartbeat_sampled = None
        self.accel_frames = 0
        self.last_accel = None
        self.rx = bytearray()
        self.directory.mkdir(parents=True, exist_ok=True)
        for path in self.directory.glob("*.recording"):
            path.rename(path.with_suffix(".ready"))

        self.media_commands = SimpleQueue()
        self.media_active = None
        self.media_dtu = media_dtu
        self.video = (
            Video(directory, token, media_url, self.storage_ready, self.media_request if media_dtu else None)
            if media_url or media_dtu else None
        )

    def media_request(self, path, data, headers):
        command = MediaCommand(path, data, headers)
        self.media_commands.put(command)
        if not command.completed.wait(4):
            command.completed.set()
            raise OSError("DTU media response timed out")
        if command.result is None:
            raise OSError("Invalid DTU media response")
        return command.result

    def send_media(self):
        if self.media_active and not self.media_active.completed.is_set():
            return
        try:
            command = self.media_commands.get_nowait()
        except Empty:
            self.media_active = None
            return
        if not command.completed.is_set():
            self.media_active = command
            self.send(command.message)

    def storage_ready(self):
        return self.directory.parent.is_mount() if self.directory == TF_DIRECTORY else True

    def device_status_message(self):
        info = {
            "tf": None, "wifi": None, "video_pending": [],
            "uptime_s": int(time.clock_gettime(time.CLOCK_BOOTTIME)),
        }
        if self.directory == TF_DIRECTORY and self.storage_ready():
            usage = os.statvfs(self.directory)
            info["tf"] = {
                "total": usage.f_blocks * usage.f_frsize,
                "free": usage.f_bavail * usage.f_frsize,
            }
            pending = []
            for metadata in self.directory.glob("*.video.json"):
                try:
                    if not json.loads(metadata.read_text())["reported"]:
                        pending.append(metadata.name.removesuffix(".video.json"))
                except (OSError, ValueError, KeyError):
                    continue
            info["video_pending"] = sorted(pending, reverse=True)[:10]
        try:
            link = subprocess.check_output(["iw", "dev", "wlan0", "link"], text=True, timeout=1)
            ssid = re.search(r"^\s*SSID: (.+)$", link, re.MULTILINE)
            signal = re.search(r"signal: (-?\d+) dBm", link)
            addresses = subprocess.check_output(
                ["ip", "-4", "-o", "addr", "show", "dev", "wlan0"], text=True, timeout=1
            )
            ip = re.search(r"\binet ([0-9.]+)/", addresses)
            if ssid:
                info["wifi"] = {
                    "ssid": ssid[1], "signal": int(signal[1]) if signal else None,
                    "ip": ip[1] if ip else None,
                }
        except (OSError, subprocess.SubprocessError):
            pass
        payload = base64.b64encode(json.dumps(info).encode()).decode()
        return f"DEVICE {payload}"

    def send(self, message):
        data = memoryview((message + "\n").encode("ascii"))
        while data:
            data = data[os.write(self.serial, data):]
        termios.tcdrain(self.serial)

    def sample(self, frame):
        can_id, length, payload = struct.unpack("=IB3x8s", frame)
        if can_id != 0x050 or length != 8 or payload[0] != 0x55:
            return
        if payload[1] == 0x51:
            self.last_accel = time.monotonic()
            self.accel_frames += 1
        if not self.output:
            return
        if payload[1] == 0x51:
            elapsed = (time.monotonic_ns() - self.started_mono) // 1000
            self.acceleration = (elapsed, *struct.unpack("<hhh", payload[2:]))
        elif payload[1] == 0x52 and self.acceleration is not None:
            self.output.write(SAMPLE.pack(*self.acceleration, *struct.unpack("<hhh", payload[2:])))
            self.acceleration = None

    def start(self, session):
        if self.session == session:
            self.send(f"RECORDING {session} {self.started_ms}")
            return
        if (not self.storage_ready() or self.session or self.pending
                or (self.video and self.video.process) or list(self.directory.glob("*.ready"))):
            self.send(f"BUSY {session}")
            return
        self.session = session
        self.started_mono = time.monotonic_ns()
        self.started_ms = time.time_ns() // 1_000_000
        self.acceleration = None
        self.cutoff = time.monotonic() + 3600
        self.path = self.directory / f"{session}.recording"
        self.output = self.path.open("xb")
        self.output.write(HEADER.pack(self.started_ms, 0))
        if self.video:
            self.video.start(session, time.time_ns() // 1_000_000)
        self.send(f"RECORDING {session} {self.started_ms}")

    def stop(self):
        if not self.session:
            return
        stopped = self.started_ms + (time.monotonic_ns() - self.started_mono) // 1_000_000
        if self.video:
            self.video.stop()
        self.output.seek(0)
        self.output.write(HEADER.pack(self.started_ms, stopped))
        self.output.flush()
        os.fsync(self.output.fileno())
        self.output.close()
        self.output = None
        self.path.rename(self.path.with_suffix(".ready"))
        self.send(f"STOPPED {self.session} {stopped}")
        self.session = None

    def handle(self, line):
        fields = line.split()
        if fields == ["READY"]:
            self.ready = True
            return
        if len(fields) == 2 and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", fields[1]):
            verb, session = fields
            if verb == "START":
                self.start(session)
            elif verb == "STOP" and self.session == session:
                self.stop()
            elif verb == "DONE" and self.pending and self.pending.stem == session:
                self.pending.rename(self.pending.with_suffix(".imu-saved"))
                self.pending = self.waiting = None
            return
        if len(fields) == 4 and fields[0] == "MEDIAOK" and self.media_active:
            if fields[1] == self.media_active.id:
                self.media_active.respond(fields[2], fields[3])
            return
        if len(fields) == 3 and fields[0] == "ACK" and self.pending:
            if fields[1] == self.pending.stem and fields[2] == str(self.index):
                self.index += 1
                self.waiting = None

    def receive(self, data):
        self.rx.extend(data)
        while b"\n" in self.rx:
            line, _, rest = self.rx.partition(b"\n")
            self.rx = bytearray(rest)
            self.handle(line.decode("ascii", errors="ignore").strip())
        if len(self.rx) > 8192:
            self.rx.clear()

    def tick(self):
        now = time.monotonic()
        if self.video:
            self.video.tick()
        if self.session and now >= self.cutoff:
            self.stop()
        media_in_flight = self.media_active and not self.media_active.completed.is_set()
        if now >= self.heartbeat and not media_in_flight:
            age = -1 if self.last_accel is None else round((now - self.last_accel) * 1000)
            rate = 0 if self.heartbeat_sampled is None else round(
                self.accel_frames / max(0.001, now - self.heartbeat_sampled)
            )
            if self.media_dtu:
                self.ready = False
            self.send(f"HELLO {self.token} {age} {rate}\n{self.device_status_message()}")
            self.heartbeat_sampled = now
            self.accel_frames = 0
            self.heartbeat = now + 8
        if not self.ready or self.session:
            return
        if self.pending is None:
            self.pending = next(iter(sorted(self.directory.glob("*.ready"))), None)
            if self.pending is None:
                self.send_media()
                return
            self.index = -1
            self.waiting = None
        if self.waiting is None:
            with self.pending.open("rb") as file:
                if self.index == -1:
                    started, stopped = HEADER.unpack(file.read(HEADER.size))
                    count = (self.pending.stat().st_size - HEADER.size) // SAMPLE.size
                    if not stopped:
                        stopped = started
                        if count:
                            file.seek(HEADER.size + (count - 1) * SAMPLE.size)
                            stopped += SAMPLE.unpack(file.read(SAMPLE.size))[0] // 1000
                    self.waiting = f"BEGIN {self.pending.stem} {started} {stopped} {count}"
                else:
                    file.seek(HEADER.size + self.index * CHUNK_BYTES)
                    payload = file.read(CHUNK_BYTES)
                    if payload:
                        encoded = base64.b64encode(payload).decode("ascii")
                        self.waiting = f"CHUNK {self.pending.stem} {self.index} {encoded}"
                    else:
                        self.waiting = f"END {self.pending.stem}"
            self.retry_at = now
        if now >= self.retry_at:
            self.send(self.waiting)
            self.retry_at = time.monotonic() + 3


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--directory", type=Path, default=Path("/var/lib/eai-can-capture"))
    parser.add_argument("--media-url")
    parser.add_argument("--media-dtu", action="store_true")
    args = parser.parse_args()
    with socket.socket(socket.AF_CAN, socket.SOCK_RAW, socket.CAN_RAW) as can:
        can.setsockopt(socket.SOL_CAN_RAW, socket.CAN_RAW_FILTER, struct.pack("=II", 0x050, 0xC00007FF))
        can.bind(("can1",))
        fd = open_serial("/dev/ttyS8")
        try:
            capture = Capture(
                fd, args.directory, args.token_file.read_text().strip(), args.media_url, args.media_dtu,
            )
            with selectors.DefaultSelector() as selector:
                selector.register(can, selectors.EVENT_READ)
                selector.register(fd, selectors.EVENT_READ)
                while True:
                    for event, _ in selector.select(.04):
                        if event.fileobj == can:
                            capture.sample(can.recv(16))
                        else:
                            capture.receive(os.read(fd, 1024))
                    capture.tick()
        finally:
            os.close(fd)


if __name__ == "__main__":
    main()
