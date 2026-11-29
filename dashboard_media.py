"""Authenticated storage and transfer for the dashboard's paired recordings."""
import csv
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
from http.client import HTTPConnection
import json
import os
from pathlib import Path
import re
import struct
import time
from threading import Lock
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

ID = r"[A-Za-z0-9_-]{1,64}"
CHUNK = 512 * 1024
SAMPLE = struct.Struct("<Ihhhhhh")
HEADER = struct.Struct("<QQ")


def atomic_json(path, value):
    temp = path.with_suffix(path.suffix + ".tmp")
    temp.write_text(json.dumps(value))
    temp.replace(path)


def checksum(path):
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


class Media:
    def __init__(self, directory, token):
        self.directory = directory
        self.token = token
        self.lock = Lock()
        self.state = directory / "media"
        self.state.mkdir(exist_ok=True)

    def info(self, session):
        path = self.state / f"{session}.json"
        try:
            return json.loads(path.read_text())
        except FileNotFoundError:
            return {}

    def save(self, session, item):
        atomic_json(self.state / f"{session}.json", item)

    def respond(self, request, value, status=200):
        body = json.dumps(value).encode()
        request.response_headers(status, "application/json", len(body))
        request.end_headers()
        request.wfile.write(body)

    def body(self, request, limit):
        size = int(request.headers.get("Content-Length", "0"))
        if not 0 <= size <= limit or request.headers.get("Transfer-Encoding"):
            raise ValueError("Invalid body length")
        data = request.rfile.read(size)
        if len(data) != size:
            raise ValueError("Incomplete body")
        return data

    def state_from_receiver(self):
        connection = HTTPConnection("127.0.0.1", 18080, timeout=4)
        try:
            connection.request("GET", "/state")
            response = connection.getresponse()
            if response.status != 200:
                raise OSError("Receiver unavailable")
            return json.load(response)
        finally:
            connection.close()

    def filter_state(self, state):
        disk = os.statvfs("/")
        block = disk.f_frsize
        used = (disk.f_blocks - disk.f_bfree) * block
        available = disk.f_bavail * block
        state["server_disk"] = {
            "total": disk.f_blocks * block,
            "used": used,
            "available": available,
        }
        state["server_uptime_s"] = int(time.clock_gettime(time.CLOCK_BOOTTIME))
        completed = state.get("completed")
        if completed and self.info(completed).get("deleted"):
            state["completed"] = None
            state["saved_count"] = 0
            if not state.get("active"):
                state.update(phase="idle", started_ms=None, stopped_ms=None)
        return state

    def merge_batches(self, batches):
        indexed = {batch["id"]: batch for batch in batches}
        with self.lock:
            for file in self.directory.glob("*.json"):
                session = file.stem
                if session == "last-capture" or session in indexed or not re.fullmatch(ID, session):
                    continue
                if self.info(session).get("deleted"):
                    continue
                try:
                    summary = json.loads(file.read_text())
                    if summary["session"] == session:
                        indexed[session] = {
                            "id": session, "kind": "six-axis", "count": summary["count"],
                            "started_ms": summary["start"], "duration_ms": summary["stop"] - summary["start"],
                            "estimated": False,
                        }
                except (ValueError, KeyError, OSError):
                    continue
            indexed = [batch for session, batch in indexed.items() if not self.info(session).get("deleted")]
        return sorted(indexed, key=lambda batch: batch["started_ms"], reverse=True)

    def device(self, request, path):
        if not hmac.compare_digest(request.headers.get("Authorization", "").encode(), b"Bearer " + self.token):
            return self.respond(request, {}, 401)
        try:
            if path == "/device/jobs" and request.command == "GET":
                with self.lock:
                    jobs = [
                        {"id": file.stem, **item["job"]}
                        for file in self.state.glob("*.json")
                        if (item := self.info(file.stem)).get("job")
                    ]
                return self.respond(request, jobs)
            match = re.fullmatch(rf"/device/({ID})/(status|video|imu)", path)
            if not match or request.command != "POST":
                return self.respond(request, {}, 404)
            session, kind = match.groups()
            if kind == "status":
                status = json.loads(self.body(request, 4096))
                with self.lock:
                    item = self.info(session)
                    if status.get("recording_failed") and not item.get("deleted"):
                        item.update(video_status="录制失败", local=True)
                    if item.get("job", {}).get("nonce") == status.get("nonce") and status.get("nonce"):
                        item.pop("job")
                        result = status.get("result")
                        item["message"] = {"ok": "盒子操作完成", "missing": "盒子找不到源文件"}.get(result, "盒子操作失败")
                        if result == "ok" and status.get("action") == "purge":
                            item["local"] = False
                    self.save(session, item)
                return self.respond(request, {})
            payload = self.body(request, CHUNK)
            total = int(request.headers["X-File-Size"])
            offset = int(request.headers["X-Offset"])
            digest = request.headers["X-SHA256"]
            started = int(request.headers.get("X-Video-Started", "0"))
            if not 0 < total <= (1024**3 if kind == "video" else 16_000_016):
                raise ValueError("Invalid file size")
            if not re.fullmatch("[a-f0-9]{64}", digest) or not 0 <= offset < total or offset + len(payload) > total or not payload:
                raise ValueError("Invalid chunk")
            with self.lock:
                item = self.info(session)
                if item.get("deleted"):
                    return self.respond(request, {}, 410)
                result = self.upload(item, session, kind, payload, total, offset, digest, started)
            return self.respond(request, result)
        except (ValueError, KeyError, TypeError, struct.error):
            return self.respond(request, {"message": "请求或文件无效"}, 400)
        except (BrokenPipeError, ConnectionResetError):
            return None
        except OSError:
            return self.respond(request, {"message": "存储或接收服务暂不可用"}, 503)

    def upload(self, item, session, kind, payload, total, offset, digest, started):
        if item.get(kind + "_hash") == digest:
            target = (self.state / f"{session}.mp4") if kind == "video" else (self.directory / f"{session}.csv")
            if target.exists() and not item.get("job"):
                return {"offset": total, "done": True}
        partial = self.state / f"{session}.{kind}.part"
        transfer = [total, digest]
        if item.get(kind + "_transfer") != transfer:
            partial.unlink(missing_ok=True)
            item[kind + "_transfer"] = transfer
        received = partial.stat().st_size if partial.exists() else 0
        if offset != received:
            if received < total:
                return {"offset": received}
        else:
            with partial.open("ab") as output:
                output.write(payload)
            received += len(payload)
        if received == total:
            if checksum(partial) != digest:
                partial.unlink()
                item["message"] = "上传校验失败，等待重传"
                self.save(session, item)
                return {"offset": 0}
            if kind == "video":
                partial.replace(self.state / f"{session}.mp4")
                item.update(video_status="已上传", video_started=started, video_revision=uuid4().hex)
                captured = self.directory / f"{session}.csv"
                if captured.is_file():
                    item["csv_hash"] = checksum(captured)
            else:
                self.restore_imu(session, partial)
                item["csv_hash"] = checksum(self.directory / f"{session}.csv")
            item[kind + "_hash"] = digest
            if item.get("message") == "上传校验失败，等待重传":
                item.pop("message")
            item.pop(kind + "_transfer", None)
            item["local"] = True
            self.save(session, item)
            return {"offset": received, "done": True}
        item["local"] = True
        if kind == "video":
            item["video_status"] = f"上传中 {received * 100 // total}%"
        self.save(session, item)
        return {"offset": received}

    def restore_imu(self, session, source):
        target = self.directory / f"{session}.csv"
        temp = target.with_suffix(".restore")
        size = source.stat().st_size
        if size < HEADER.size or (size - HEADER.size) % SAMPLE.size:
            raise ValueError("Invalid IMU data")
        with source.open("rb") as stream, temp.open("w", newline="") as output:
            started, stopped = HEADER.unpack(stream.read(HEADER.size))
            if not 0 < started <= stopped < 4_102_444_800_000:
                raise ValueError("Invalid capture time")
            start = datetime.fromtimestamp(started / 1000, timezone.utc)
            rows = csv.writer(output)
            rows.writerow(["sample_utc", "elapsed_us", "ax_g", "ay_g", "az_g", "gx_dps", "gy_dps", "gz_dps"])
            while chunk := stream.read(CHUNK):
                for micros, ax, ay, az, gx, gy, gz in SAMPLE.iter_unpack(chunk):
                    stamp = (start + timedelta(microseconds=micros)).isoformat(timespec="microseconds")
                    rows.writerow([stamp, micros, ax/2048, ay/2048, az/2048, gx*2000/32768, gy*2000/32768, gz*2000/32768])
        atomic_json(target.with_suffix(".json"), {
            "session": session, "start": started, "stop": stopped,
            "count": (size - HEADER.size) // SAMPLE.size,
        })
        temp.replace(target)
        source.unlink()

    def browser(self, request, path):
        if request.command == "GET" and path == "/media/status":
            with self.lock:
                result = {
                    file.stem: {
                        "local": item.get("local"), "video": (self.state / f"{file.stem}.mp4").is_file(),
                        "video_status": item.get("video_status"), "video_started": item.get("video_started"),
                        "video_revision": item.get("video_revision"),
                        "message": "盒子操作待执行" if item.get("job") else item.get("message"),
                    }
                    for file in self.state.glob("*.json")
                    if not (item := self.info(file.stem)).get("deleted")
                }
            return self.respond(request, result)
        match = re.fullmatch(rf"/media/video/({ID})\.mp4", path)
        if match and request.command == "GET":
            download = parse_qs(urlsplit(request.path).query).get("download") == ["1"]
            return self.stream(request, self.state / f"{match[1]}.mp4", download)
        if path != "/media/action" or request.command != "POST":
            return self.respond(request, {}, 404)
        try:
            data = json.loads(self.body(request, 16384))
            action, sessions = data["action"], data["ids"]
            if action not in {"delete", "imu", "video", "purge"} or type(sessions) is not list or not 1 <= len(sessions) <= 100:
                raise ValueError("Invalid action")
            if any(not isinstance(session, str) or not re.fullmatch(ID, session) for session in sessions):
                raise ValueError("Invalid ID")
            with self.lock:
                active = self.state_from_receiver()["active"]
                changes = []
                for session in dict.fromkeys(sessions):
                    item = self.info(session)
                    csv_path = self.directory / f"{session}.csv"
                    video = self.state / f"{session}.mp4"
                    if session == active or item.get("job") or item.get("deleted"):
                        return self.respond(request, {"message": "批次采集、补传或清理中，或已删除"}, 409)
                    if action == "delete":
                        if item.get("video_transfer") or item.get("imu_transfer"):
                            return self.respond(request, {"message": "批次正在上传，请稍后重试"}, 409)
                        if not csv_path.exists() and not video.exists():
                            return self.respond(request, {"message": "批次文件不存在"}, 404)
                    if action == "purge" and (
                        not (csv_path.is_file() and video.is_file())
                        or item.get("csv_hash") != checksum(csv_path)
                        or item.get("video_hash") != checksum(video)
                    ):
                        return self.respond(request, {"message": "服务器文件缺失或校验失败，请先补传"}, 409)
                    changes.append((session, item, csv_path, video))
                for session, item, csv_path, video in changes:
                    if action == "delete":
                        self.save(session, {"deleted": True})
                        for file in (csv_path, csv_path.with_suffix(".json"), video):
                            file.unlink(missing_ok=True)
                    else:
                        item["job"] = {"action": action, "nonce": uuid4().hex}
                        self.save(session, item)
            return self.respond(request, {})
        except (ValueError, KeyError, TypeError):
            return self.respond(request, {"message": "批次操作请求无效"}, 400)
        except (BrokenPipeError, ConnectionResetError):
            return None
        except OSError:
            return self.respond(request, {"message": "存储或接收服务暂不可用"}, 503)

    def stream(self, request, path, download=False):
        try:
            source = path.open("rb")
        except FileNotFoundError:
            return self.respond(request, {}, 404)
        with source:
            size = source.seek(0, 2)
            header = request.headers.get("Range")
            start, end = 0, size - 1
            if header:
                match = re.fullmatch(r"bytes=(\d*)-(\d*)", header)
                if match and match[1]:
                    start = int(match[1])
                    if match[2]:
                        end = min(end, int(match[2]))
                elif match and match[2]:
                    start = max(0, size - int(match[2]))
                else:
                    start = size
                if start > end:
                    return request.reply(416, "无效的视频范围", ("Content-Range", f"bytes */{size}"))
            remaining = end - start + 1
            request.response_headers(206 if header else 200, "video/mp4", remaining)
            request.send_header("Accept-Ranges", "bytes")
            if download:
                request.send_header("Content-Disposition", f'attachment; filename="{path.name}"')
            if header:
                request.send_header("Content-Range", f"bytes {start}-{end}/{size}")
            request.end_headers()
            source.seek(start)
            try:
                while remaining and (chunk := source.read(min(65536, remaining))):
                    request.wfile.write(chunk)
                    remaining -= len(chunk)
            except OSError:
                pass
