#!/usr/bin/env python3
"""Receive DTU batches, expose device status, and broker capture commands."""
import argparse
import asyncio
import base64
import binascii
from collections import deque
import csv
from datetime import datetime, timedelta, timezone
import hmac
from http.client import HTTPConnection, HTTPException
import json
import logging
from pathlib import Path
import re
import socket
import struct

SENSORS = {
    "hwt605": ("HWT605-CAN", bytes.fromhex("00 00 00 00 00 06")),
    "imu-probe": ("IMU Probe", bytes.fromhex("6C 04 00 00 00 12 78 BA")),
    "wtvb02": ("WTVB02-485", bytes.fromhex("50 03 00 34 00 03 49 84")),
}


DASHBOARD_ASSETS = {
    b"/dashboard-assets/gsap.min.js": ("gsap.min.js", "text/javascript; charset=utf-8"),
    b"/dashboard-assets/ScrollTrigger.min.js": ("ScrollTrigger.min.js", "text/javascript; charset=utf-8"),
}


def timestamp():
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


def valid_crc(frame):
    crc = 0xFFFF
    for byte in frame[:-2]:
        crc ^= byte
        for _ in range(8):
            crc = (crc >> 1) ^ (0xA001 if crc & 1 else 0)
    return crc == int.from_bytes(frame[-2:], "little")


class Receiver:
    def __init__(self, args):
        self.args = args
        self.sensor_name, self.request = SENSORS[args.sensor]
        self.first_register = int.from_bytes(self.request[2:4], "big")
        self.register_count = int.from_bytes(self.request[4:6], "big")
        self.header = self.request[:2] + bytes([self.register_count * 2])
        self.frame_size = self.register_count * 2 + 5
        self.token = args.token_file.read_text().strip().encode()
        if not self.token:
            raise ValueError("Empty control token")
        self.active = None
        self.deadline = 0
        self.first_frame = False
        self.changed = asyncio.Event()
        self.dtu = None
        self.frames = deque(maxlen=120)
        self.trace = deque(maxlen=16)
        self.capture_state = "idle"
        self.upload = None
        self.completed = None
        self.saved_count = 0
        self.started_ms = None
        self.stopped_ms = None
        self.history_cache = {}
        self.dtu_transports = set()
        self.box_seen_ms = None
        self.imu_seen_ms = None
        self.imu_rate_hz = None
        self.device_status = None
        self.link_since_ms = None
        self.imu_since_ms = None
        self.wifi_since_ms = None

    def stop(self):
        if self.args.sensor == "hwt605":
            if self.active and self.capture_state in {"starting", "recording"}:
                self.capture_state = "stopping"
                if self.dtu:
                    self.dtu.write(f"STOP {self.active}\n".encode())
            return
        logging.info("STOP %s", self.active)
        self.active = None
        self.changed.set()

    async def expire(self, session, deadline):
        await asyncio.sleep(max(0, deadline - asyncio.get_running_loop().time()))
        if self.active == session:
            self.stop()

    def command(self, verb, session):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session):
            return "ERR ID"
        if self.args.sensor == "hwt605":
            return self.box_command(verb, session)
        path = self.args.data_dir / f"{session}.csv"
        if verb == "START":
            if self.active == session:
                return "OK RECORDING" if self.first_frame else "OK WAITING"
            if self.active:
                return "ERR BUSY"
            try:
                with path.open("x", newline="") as file:
                    csv.writer(file).writerow(["received_utc", "modbus_rtu_hex"])
            except FileExistsError:
                return "OK STOPPED"
            self.frames.clear()
            self.trace.clear()
            self.active = session
            self.first_frame = False
            self.deadline = asyncio.get_running_loop().time() + self.args.max_duration
            asyncio.create_task(self.expire(session, self.deadline))
            self.changed.set()
            logging.info("START %s", session)
            return "OK WAITING"

        if verb == "STOP":
            if self.active == session:
                self.stop()
            return "OK STOPPED" if path.exists() else "ERR UNKNOWN"
        return "ERR COMMAND"

    def box_command(self, verb, session):
        if verb == "START":
            if self.active == session:
                return "OK " + self.capture_state.upper()
            if self.active:
                return "ERR BUSY"
            if (self.args.data_dir / f"{session}.csv").exists():
                return "ERR EXISTS"
            if not self.dtu:
                return "ERR OFFLINE"
            self.active = session
            self.capture_state = "starting"
            self.frames.clear()
            self.saved_count = 0
            self.completed = None
            self.started_ms = self.stopped_ms = None
            self.deadline = asyncio.get_running_loop().time() + self.args.max_duration
            asyncio.create_task(self.expire(session, self.deadline))
            self.dtu.write(f"START {session}\n".encode())
            logging.info("Requested box capture %s", session)
            return "OK WAITING"
        if verb == "STOP" and self.active == session:
            self.stop()
            return "OK " + self.capture_state.upper()
        return "ERR UNKNOWN"

    def box_message(self, fields):
        if len(fields) < 2:
            return None
        verb, session = fields[:2]
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session):
            return None
        target = self.args.data_dir / f"{session}.csv"
        if verb in {"BEGIN", "END"} and target.exists():
            return f"DONE {session}"
        if verb == "RECORDING" and session == self.active and len(fields) == 3:
            self.started_ms = int(fields[2])
            if self.capture_state == "starting":
                self.capture_state = "recording"
                logging.info("Box started %s", session)
            return None
        if verb == "STOPPED" and session == self.active and len(fields) == 3:
            self.stopped_ms = int(fields[2])
            self.capture_state = "uploading"
            return None
        if verb == "BUSY" and session == self.active and self.capture_state == "starting":
            self.active = None
            self.capture_state = "idle"
            logging.warning("Box rejected START for %s", session)
            return None
        part = target.with_suffix(".part")
        if verb == "BEGIN" and len(fields) == 5:
            started, stopped, count = map(int, fields[2:])
            if not 0 <= count <= 1_000_000 or not 0 < started <= stopped < 4_102_444_800_000:
                return None
            if self.upload is None and self.active in (None, session):
                part.write_bytes(b"")
                self.upload = (session, started, stopped, count)
                self.started_ms, self.stopped_ms = started, stopped
                self.active = session
                self.capture_state = "uploading"
            if self.upload == (session, started, stopped, count):
                return f"ACK {session} -1"
        if self.upload is None or session != self.upload[0]:
            return None
        _, started, stopped, count = self.upload
        if verb == "CHUNK" and len(fields) == 4:
            index = int(fields[2])
            blob = base64.b64decode(fields[3], validate=True)
            offset = index * 4800
            size = part.stat().st_size
            if index < 0 or len(blob) != min(4800, count * 16 - offset):
                return None
            if offset == size:
                with part.open("ab") as output:
                    output.write(blob)
            elif offset + len(blob) > size:
                return None
            return f"ACK {session} {index}"
        if verb == "END" and len(fields) == 2 and part.stat().st_size == count * 16:
            self.save_capture(part, target, started)
            self.completed = session
            self.saved_count = count
            summary = {
                "session": session, "start": started, "stop": stopped, "count": count,
            }
            self.write_summary(target.with_suffix(".json"), summary)
            self.write_summary(self.args.data_dir / "last-capture.json", summary)
            self.active = None
            self.upload = None
            self.capture_state = "saved"
            logging.info("Saved box capture %s: %d samples", session, count)
            return f"DONE {session}"
        return None

    def save_capture(self, part, target, started):
        start = datetime.fromtimestamp(started / 1000, timezone.utc)
        temporary = target.with_suffix(".csv.tmp")
        self.frames.clear()
        with part.open("rb") as source, temporary.open("w", newline="") as output:
            rows = csv.writer(output)
            rows.writerow([
                "sample_utc", "elapsed_us", "ax_g", "ay_g", "az_g",
                "gx_dps", "gy_dps", "gz_dps",
            ])
            while blob := source.read(4800):
                for micros, ax, ay, az, gx, gy, gz in struct.iter_unpack("<Ihhhhhh", blob):
                    sampled = (start + timedelta(microseconds=micros)).isoformat(timespec="microseconds")
                    rows.writerow([
                        sampled, micros, ax / 2048, ay / 2048, az / 2048,
                        gx * 2000 / 32768, gy * 2000 / 32768, gz * 2000 / 32768,
                    ])
                    self.frames.append({
                        "time": sampled, "registers": [v & 65535 for v in (ax, ay, az, gx, gy, gz)]
                    })
        temporary.replace(target)
        part.unlink()

    def relay_media(self, fields):
        request_id, path, size, digest, started, offset, crc, encoded = fields[1:]
        if not re.fullmatch(r"[a-f0-9]{32}", request_id):
            return None
        jobs = path == "/device/jobs"
        if not jobs and not re.fullmatch(r"/device/[A-Za-z0-9_-]{1,64}/(status|video|imu)", path):
            return None
        headers = {"Authorization": "Bearer " + self.token.decode("ascii")}
        if size != "-":
            if not (
                re.fullmatch(r"[0-9]{1,10}", size) and re.fullmatch(r"[a-f0-9]{64}", digest)
                and re.fullmatch(r"[0-9]{1,13}", started) and re.fullmatch(r"[0-9]{1,10}", offset)
            ):
                return None
            headers.update({"X-File-Size": size, "X-SHA256": digest, "X-Video-Started": started, "X-Offset": offset})
        if len(encoded) > 6000:
            return None
        upstream = HTTPConnection("127.0.0.1", 18081, timeout=6)
        try:
            data = None if jobs else base64.b64decode(encoded, validate=True)
            if data is not None:
                if crc != f"{binascii.crc32(data):08x}":
                    return f"MEDIAOK {request_id} 422 e30="
                if size != "-":
                    position, total = int(offset), int(size)
                    expected = min(4500, total - position) if position else 1
                    if len(data) != expected:
                        return f"MEDIAOK {request_id} 422 e30="
            upstream.request("GET" if jobs else "POST", path, data, headers)
            response = upstream.getresponse()
            body = response.read(131072 if jobs else 4500)
            status = response.status
            if jobs and status == 200:
                body = json.dumps(json.loads(body)[:16]).encode()
        except (OSError, ValueError, HTTPException):
            status, body = 503, b"{}"
        finally:
            upstream.close()
        return f"MEDIAOK {request_id} {status} {base64.b64encode(body or b'{}').decode()}"

    async def collect_box(self, reader, writer):
        self.dtu_transports.add(writer)
        try:
            while line := await asyncio.wait_for(reader.readline(), 25):
                fields = line.decode("ascii", errors="replace").split()
                if len(fields) in (2, 4) and fields[0] == "HELLO":
                    if not hmac.compare_digest(fields[1].encode(), self.token):
                        continue
                    if self.dtu not in (None, writer):
                        self.dtu.close()
                    now_ms = int(datetime.now(timezone.utc).timestamp() * 1000)
                    if self.dtu is not writer:
                        self.link_since_ms = now_ms
                        self.device_status = None
                        self.imu_since_ms = self.wifi_since_ms = None
                        logging.info("EAI box online: %s", writer.get_extra_info("peername"))
                    self.dtu = writer
                    self.box_seen_ms = now_ms
                    if len(fields) == 4:
                        try:
                            age, rate = map(int, fields[2:])
                            if 0 <= age <= 18_000:
                                if self.imu_since_ms is None or self.imu_seen_ms is None or now_ms - self.imu_seen_ms > 26_000:
                                    self.imu_since_ms = now_ms
                            else:
                                self.imu_since_ms = None
                            if 0 <= age <= 86_400_000:
                                self.imu_seen_ms = now_ms - age
                            else:
                                self.imu_seen_ms = None
                            self.imu_rate_hz = rate if 0 <= rate <= 2000 else None
                        except ValueError:
                            self.imu_rate_hz = None
                    writer.write(b"READY\n")
                    if self.capture_state in {"starting", "stopping"} and self.active:
                        verb = "START" if self.capture_state == "starting" else "STOP"
                        writer.write(f"{verb} {self.active}\n".encode())
                    await writer.drain()
                elif self.dtu is writer and len(fields) == 2 and fields[0] == "DEVICE":
                    try:
                        payload = json.loads(base64.b64decode(fields[1], validate=True))
                        tf, wifi = payload["tf"], payload["wifi"]
                        if tf is not None:
                            assert type(tf["total"]) is int and type(tf["free"]) is int
                            assert 0 <= tf["free"] <= tf["total"]
                        if wifi is not None:
                            assert isinstance(wifi["ssid"], str) and len(wifi["ssid"]) <= 32
                            assert wifi["signal"] is None or type(wifi["signal"]) is int
                            assert wifi["ip"] is None or isinstance(wifi["ip"], str)
                        pending = payload.get("video_pending", [])
                        if not isinstance(pending, list) or len(pending) > 10 or any(
                            not isinstance(session, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", session)
                            for session in pending
                        ):
                            raise ValueError("Invalid video queue")
                        uptime = payload.get("uptime_s")
                        if uptime is not None and (type(uptime) is not int or uptime < 0):
                            raise ValueError("Invalid box uptime")
                        previous_wifi = (self.device_status or {}).get("wifi") or {}
                        current_wifi = wifi or {}
                        if not current_wifi.get("ip"):
                            self.wifi_since_ms = None
                        elif self.wifi_since_ms is None or any(
                            previous_wifi.get(key) != current_wifi.get(key) for key in ("ssid", "ip")
                        ):
                            self.wifi_since_ms = self.box_seen_ms
                        self.device_status = {"tf": tf, "wifi": wifi, "video_pending": pending, "uptime_s": uptime}
                    except (ValueError, KeyError, TypeError, AssertionError):
                        logging.warning("Invalid box device status")
                elif self.dtu is writer and len(fields) == 9 and fields[0] == "MEDIA":
                    reply = await asyncio.to_thread(self.relay_media, fields)
                    if reply:
                        writer.write((reply + "\n").encode())
                        await writer.drain()
                elif self.dtu is writer:
                    try:
                        reply = self.box_message(fields)
                    except (ValueError, binascii.Error) as error:
                        logging.warning("Invalid box packet: %s", error)
                    else:
                        if reply:
                            writer.write((reply + "\n").encode())
                            await writer.drain()
        except (OSError, TimeoutError, ValueError):
            pass
        finally:
            self.dtu_transports.discard(writer)
            if self.dtu is writer:
                self.dtu = None
                self.device_status = None
                self.link_since_ms = self.imu_since_ms = self.wifi_since_ms = None
            writer.close()

    async def control(self, reader, writer):
        try:
            auth = await asyncio.wait_for(reader.readline(), 15)
            if not hmac.compare_digest(auth.rstrip(b"\r\n"), b"AUTH " + self.token):
                writer.write(b"ERR AUTH\n")
                await writer.drain()
                return
            writer.write(b"OK AUTH\n")
            await writer.drain()
            while line := await reader.readline():
                words = line.decode("ascii", errors="replace").split()
                reply = self.command(*words) if len(words) == 2 else "ERR COMMAND"
                writer.write((reply + "\n").encode())
                await writer.drain()
        except (TimeoutError, OSError, ValueError):
            pass
        finally:
            writer.close()

    async def collect(self, reader, writer):
        if self.args.sensor == "hwt605":
            await self.collect_box(reader, writer)
            return
        if self.dtu is not None:
            writer.close()
            return
        transport_socket = writer.get_extra_info("socket")
        transport_socket.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
        transport_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 60)
        transport_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 15)
        transport_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        transport_socket.setsockopt(socket.IPPROTO_TCP, socket.TCP_USER_TIMEOUT, 15000)
        self.dtu = writer
        logging.info("DTU connected: %s", writer.get_extra_info("peername"))
        loop = asyncio.get_running_loop()
        incoming = asyncio.create_task(reader.read(4096))
        try:
            while True:
                if self.active is None:
                    self.changed.clear()
                    wake = asyncio.create_task(self.changed.wait())
                    done, _ = await asyncio.wait(
                        (incoming, wake), return_when=asyncio.FIRST_COMPLETED
                    )
                    wake.cancel()
                    if incoming in done:
                        if not incoming.result():
                            return
                        incoming = asyncio.create_task(reader.read(4096))
                    continue

                # Consume pending bytes before issuing a new request.
                if incoming.done():
                    if not incoming.result():
                        return
                    incoming = asyncio.create_task(reader.read(4096))
                session = self.active
                start = loop.time()
                writer.write(self.request)
                await writer.drain()
                buffer = bytearray()
                while True:
                    remaining = self.args.timeout - (loop.time() - start)
                    if remaining <= 0:
                        break
                    done, _ = await asyncio.wait((incoming,), timeout=remaining)
                    if not done:
                        break
                    chunk = incoming.result()
                    if not chunk:
                        return
                    incoming = asyncio.create_task(reader.read(4096))
                    self.trace.append(chunk[:64].hex())
                    buffer.extend(chunk)
                    offset = buffer.find(self.header)
                    if offset < 0:
                        del buffer[:-2]
                        continue
                    del buffer[:offset]
                    if len(buffer) < self.frame_size:
                        continue
                    frame = bytes(buffer[:self.frame_size])
                    if valid_crc(frame) and self.active == session:
                        received = timestamp()
                        self.frames.append({
                            "time": received,
                            "registers": [int.from_bytes(frame[i:i + 2], "big")
                                          for i in range(3, self.frame_size - 2, 2)],
                        })
                        with (self.args.data_dir / f"{session}.csv").open("a", newline="") as file:
                            csv.writer(file).writerow([received, frame.hex()])
                        if not self.first_frame:
                            logging.info("First IMU frame for %s", session)
                            self.first_frame = True
                    break

                if self.active == session:
                    await asyncio.sleep(max(0, self.args.interval - (loop.time() - start)))
        except OSError as error:
            logging.warning("DTU session: %s", error)
        finally:
            incoming.cancel()
            writer.close()
            self.dtu = None
            logging.info("DTU disconnected")

    @staticmethod
    def write_summary(path, summary):
        temporary = path.with_suffix(".json.tmp")
        temporary.write_text(json.dumps(summary))
        temporary.replace(path)

    @staticmethod
    def describe_batch(path, summary):
        first = last = None
        count = 0
        with path.open(newline="") as source:
            rows = csv.DictReader(source)
            columns = set(rows.fieldnames or [])
            if {"ax_g", "ay_g", "az_g"} <= columns:
                kind = "six-axis" if {"gx_dps", "gy_dps", "gz_dps"} <= columns else "acceleration"
            else:
                kind = "rtu"
            if summary and kind in {"six-axis", "acceleration"}:
                return {
                    "id": path.stem, "kind": kind, "count": summary["count"],
                    "started_ms": summary["start"],
                    "duration_ms": summary["stop"] - summary["start"],
                    "estimated": False,
                }
            for row in rows:
                stamp = row.get("sample_utc") or row.get("received_utc")
                if not stamp:
                    continue
                when = datetime.fromisoformat(stamp).timestamp() * 1000
                if first is None:
                    first = when - float(row.get("elapsed_us") or 0) / 1000
                    if kind == "rtu" and re.fullmatch(
                        r"500306[0-9a-fA-F]{16}", row.get("modbus_rtu_hex") or ""
                    ):
                        kind = "wtvb02"
                last = when
                count += 1
        if first is None:
            try:
                first = datetime.strptime(path.stem, "web-%Y%m%dT%H%M%S%f").replace(
                    tzinfo=timezone.utc
                ).timestamp() * 1000
            except ValueError:
                first = path.stat().st_mtime * 1000
        return {
            "id": path.stem, "kind": kind, "count": count, "started_ms": round(first),
            "duration_ms": max(0, round(last - first, 3)) if last is not None else 0,
            "estimated": True,
        }

    def batches(self):
        paths = [
            path for path in self.args.data_dir.glob("*.csv")
            if path.stem != self.active and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", path.stem)
        ]
        available = set(paths)
        for path in self.history_cache.keys() - available:
            del self.history_cache[path]
        descriptions = []
        for path in paths:
            try:
                stat = path.stat()
                signature = (stat.st_mtime_ns, stat.st_size)
                cached = self.history_cache.get(path)
                if cached and cached[0] == signature:
                    description = cached[1]
                else:
                    summary_file = path.with_suffix(".json")
                    summary = json.loads(summary_file.read_text()) if summary_file.is_file() else None
                    description = self.describe_batch(path, summary)
                    self.history_cache[path] = signature, description
                descriptions.append(description)
            except (OSError, ValueError, TypeError, csv.Error):
                logging.warning("Unable to index batch %s", path.name)
        return sorted(descriptions, key=lambda batch: batch["started_ms"], reverse=True)

    @staticmethod
    async def stream_csv(writer, file):
        with file.open("rb") as source:
            size = file.stat().st_size
            writer.write((
                "HTTP/1.1 200 OK\r\nContent-Type: text/csv; charset=utf-8\r\n"
                f"Content-Length: {size}\r\nCache-Control: no-store\r\n"
                "Connection: close\r\n\r\n"
            ).encode())
            while chunk := source.read(65536):
                writer.write(chunk)
                await writer.drain()

    async def dashboard(self, reader, writer):
        try:
            head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
            method, path, _ = head.split(b"\r\n", 1)[0].split()
            status = "200 OK"
            kind = "application/json"
            if method == b"GET" and path == b"/":
                kind = "text/html; charset=utf-8"
                body = Path(__file__).with_name("imu_dashboard.html").read_bytes()
            elif method == b"GET" and path in DASHBOARD_ASSETS:
                name, kind = DASHBOARD_ASSETS[path]
                body = Path(__file__).with_name("dashboard_assets").joinpath(name).read_bytes()
            elif method == b"GET" and path == b"/state":
                peer = self.dtu.get_extra_info("peername") if self.dtu else None
                body = json.dumps({
                    "connected": self.dtu is not None,
                    "dtu_tcp": bool(self.dtu_transports) if self.args.sensor == "hwt605"
                               else self.dtu is not None,
                    "box_seen_ms": self.box_seen_ms,
                    "imu_seen_ms": self.imu_seen_ms,
                    "imu_rate_hz": self.imu_rate_hz,
                    "device_status": self.device_status,
                    "node_status": {
                        "dtu_ip": peer[0] if peer else None,
                        "dtu_port": self.args.data_port,
                        "link_since_ms": self.link_since_ms,
                        "imu_since_ms": self.imu_since_ms,
                        "wifi_since_ms": self.wifi_since_ms,
                    },
                    "active": self.active,
                    "interval": self.args.interval,
                    "sensor": self.sensor_name,
                    "phase": self.capture_state,
                    "completed": self.completed,
                    "saved_count": self.saved_count,
                    "started_ms": self.started_ms,
                    "stopped_ms": self.stopped_ms,
                    "server_ms": int(datetime.now(timezone.utc).timestamp() * 1000),
                    "first_register": self.first_register,
                    "register_count": self.register_count,
                    "frames": list(self.frames),
                }).encode()
            elif method == b"GET" and path == b"/batches":
                body = json.dumps(self.batches()).encode()
            elif method == b"GET" and path.startswith(b"/csv/"):
                name = path[5:].decode("ascii", errors="ignore")
                if re.fullmatch(r"[A-Za-z0-9_-]{1,64}\.csv", name):
                    file = self.args.data_dir / name
                    if file.is_file():
                        await self.stream_csv(writer, file)
                        return
                    else:
                        status, body = "404 Not Found", b"{}"
                else:
                    status, body = "404 Not Found", b"{}"
            elif method == b"GET" and path == b"/wire":
                body = json.dumps(list(self.trace)).encode()
            elif method == b"POST" and path == b"/start":
                if not self.same_origin(head):
                    status, body = "403 Forbidden", b"{}"
                elif self.active:
                    status, body = "409 Conflict", b"{}"
                elif self.args.sensor == "hwt605" and self.dtu is None:
                    status, body = "503 Service Unavailable", b"{}"
                else:
                    session = datetime.now(timezone.utc).strftime("web-%Y%m%dT%H%M%S%f")
                    body = json.dumps({"result": self.command("START", session)}).encode()
            elif method == b"POST" and path == b"/stop":
                if not self.same_origin(head):
                    status, body = "403 Forbidden", b"{}"
                else:
                    if self.active:
                        self.stop()
                    body = b"{}"
            else:
                status, body = "404 Not Found", b"{}"
            writer.write(
                (f"HTTP/1.1 {status}\r\nContent-Type: {kind}\r\n"
                 f"Content-Length: {len(body)}\r\nCache-Control: no-store\r\n"
                 "Connection: close\r\n\r\n").encode() + body
            )
            await writer.drain()
        except (TimeoutError, OSError, ValueError, asyncio.IncompleteReadError,
                asyncio.LimitOverrunError):
            pass
        finally:
            writer.close()

    @staticmethod
    def same_origin(head):
        headers = dict(
            (name.lower(), value.strip())
            for name, _, value in (line.partition(b":") for line in head.split(b"\r\n")[1:])
        )
        return b"origin" not in headers or headers[b"origin"] == b"http://" + headers.get(b"host", b"")

    async def run(self):
        self.args.data_dir.mkdir(parents=True, exist_ok=True)
        summary = self.args.data_dir / "last-capture.json"
        if self.args.sensor == "hwt605" and summary.exists():
            last = json.loads(summary.read_text())
            self.completed, self.saved_count = last["session"], last["count"]
            self.started_ms, self.stopped_ms = last["start"], last["stop"]
            newest_summary = self.args.data_dir / f"{self.completed}.json"
            if not newest_summary.exists():
                self.write_summary(newest_summary, last)
            self.capture_state = "saved"
        async with (
            await asyncio.start_server(self.collect, "0.0.0.0", self.args.data_port) as data,
            await asyncio.start_server(
                self.control, self.args.control_bind, self.args.control_port, limit=256
            ) as control,
            await asyncio.start_server(
                self.dashboard, "127.0.0.1", self.args.web_port, limit=8192
            ) as web,
        ):
            logging.info("Listening on TCP %d and %d", self.args.data_port, self.args.control_port)
            await asyncio.gather(data.serve_forever(), control.serve_forever(), web.serve_forever())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sensor", choices=SENSORS, default="imu-probe")
    parser.add_argument("--data-port", type=int, default=15002)
    parser.add_argument("--control-port", type=int, default=15003)
    parser.add_argument("--control-bind", default="127.0.0.1")
    parser.add_argument("--web-port", type=int, default=18080)
    parser.add_argument("--interval", type=float, default=1.0)
    parser.add_argument("--timeout", type=float, default=3.0)
    parser.add_argument("--max-duration", type=float, default=3600)
    parser.add_argument("--data-dir", type=Path, required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    args = parser.parse_args()
    if min(args.interval, args.timeout, args.max_duration) <= 0:
        parser.error("Time settings must be positive.")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    asyncio.run(Receiver(args).run())


if __name__ == "__main__":
    main()
