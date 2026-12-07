#!/usr/bin/env python3
"""Minimal web control app for a 2-axis RS485 PTZ on LPB3588."""

from __future__ import annotations

import argparse
import json
import os
import threading
import time
from dataclasses import asdict, dataclass
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

from ptz_pelco_d import action_frame as pelco_d_action_frame, open_serial, pelco_d_frame, write_frames


BASE_DIR = Path(__file__).resolve().parent
UI_PATH = BASE_DIR / "web" / "ptz_web_ui.html"
VENDOR_PELCO_D_COMMANDS = {
    "self_test_off": (0x00, 0x03, 0x00, 0x69),
    "self_test_on": (0x00, 0x07, 0x00, 0x69),
    "watch_guard_off": (0x00, 0x07, 0x00, 0x6E),
    "restore_default": (0x00, 0x07, 0x00, 0x7D),
}
MAX_AUTO_PAN_SPEED = 0x3F
FAN_LEAD_SECONDS = 1.0


def pelco_p_frame(address: int, command1: int, command2: int, data1: int, data2: int) -> bytes:
    for name, value in {
        "address": address,
        "command1": command1,
        "command2": command2,
        "data1": data1,
        "data2": data2,
    }.items():
        if not 0 <= value <= 0xFF:
            raise ValueError(f"{name} must be in range 0..255")
    checksum = address ^ command1 ^ command2 ^ data1 ^ data2
    return bytes([0xA0, address, command1, command2, data1, data2, checksum, 0xAF])


def pelco_p_action_frame(address: int, action: str, speed: int = 0x20, tilt_speed: int | None = None) -> bytes:
    if tilt_speed is None:
        tilt_speed = speed
    if action == "left":
        return pelco_p_frame(address, 0x00, 0x04, speed, 0x00)
    if action == "right":
        return pelco_p_frame(address, 0x00, 0x02, speed, 0x00)
    if action == "up":
        return pelco_p_frame(address, 0x00, 0x08, 0x00, tilt_speed)
    if action == "down":
        return pelco_p_frame(address, 0x00, 0x10, 0x00, tilt_speed)
    if action == "stop":
        return pelco_p_frame(address, 0x00, 0x00, 0x00, 0x00)
    raise ValueError(f"unsupported action: {action}")


@dataclass
class PTZConfig:
    device: str = "/dev/ttyS0"
    protocol: str = "pelco-d"
    address: int = 1
    baudrate: int = 9600
    pan_speed: int = 0x20
    tilt_speed: int = 0x20
    hold_ms: int = 800
    fan_relay_gpio: int = 39
    fan_relay_active_value: int = 1
    motor_relay_gpio: int = 40
    motor_relay_active_value: int = 1
    auto_pan_hold_ms: int = 1200


class SerialFrameWriter:
    def __init__(self, config: PTZConfig) -> None:
        self._config = config
        self._lock = threading.Lock()

    def __call__(self, frames: list[bytes]) -> None:
        with self._lock:
            fd = open_serial(self._config.device, self._config.baudrate)
            try:
                write_frames(fd, frames, delay_s=0.0)
            finally:
                os.close(fd)


class SysfsRelayWriter:
    def __init__(self, gpio: int, active_value: int = 1) -> None:
        self._gpio = gpio
        self._active_value = 1 if active_value else 0
        self._ready = False
        self._lock = threading.Lock()

    def update(self, gpio: int, active_value: int) -> None:
        with self._lock:
            if gpio != self._gpio:
                self._ready = False
            self._gpio = gpio
            self._active_value = 1 if active_value else 0

    def __call__(self, enabled: bool) -> None:
        with self._lock:
            self._ensure_ready()
            value = self._active_value if enabled else 1 - self._active_value
            value_path = f"/sys/class/gpio/gpio{self._gpio}/value"
            with open(value_path, "w", encoding="utf-8") as handle:
                handle.write(str(value))

    def _ensure_ready(self) -> None:
        if self._ready:
            return
        gpio_path = f"/sys/class/gpio/gpio{self._gpio}"
        if not os.path.exists(gpio_path):
            with open("/sys/class/gpio/export", "w", encoding="utf-8") as handle:
                handle.write(str(self._gpio))
        direction_path = f"{gpio_path}/direction"
        with open(direction_path, "w", encoding="utf-8") as handle:
            handle.write("out")
        self._ready = True

class PTZController:
    def __init__(
        self,
        config: PTZConfig,
        writer: Callable[[list[bytes]], None] | None = None,
    ) -> None:
        self._config = config
        self._writer = writer or SerialFrameWriter(config)
        self._lock = threading.Lock()

    @property
    def config(self) -> PTZConfig:
        return self._config

    def update_config(self, **updates: object) -> PTZConfig:
        with self._lock:
            for key, value in updates.items():
                if hasattr(self._config, key):
                    setattr(self._config, key, value)
        return self._config

    def _frame_for(
        self,
        action: str,
        pan_speed: int | None = None,
        tilt_speed: int | None = None,
    ) -> bytes:
        current_pan_speed = self._config.pan_speed if pan_speed is None else pan_speed
        current_tilt_speed = self._config.tilt_speed if tilt_speed is None else tilt_speed
        if self._config.protocol == "pelco-p":
            return pelco_p_action_frame(
                self._config.address,
                action,
                current_pan_speed,
                current_tilt_speed,
            )
        return pelco_d_action_frame(
            self._config.address,
            action,
            current_pan_speed,
            current_tilt_speed,
        )

    def press(self, action: str) -> bytes:
        frame = self._frame_for(action)
        self._writer([frame])
        return frame

    def release(self) -> bytes:
        frame = self._frame_for("stop")
        self._writer([frame])
        return frame

    def press_with_speed(self, action: str, pan_speed: int, tilt_speed: int | None = None) -> bytes:
        frame = self._frame_for(action, pan_speed=pan_speed, tilt_speed=tilt_speed)
        self._writer([frame])
        return frame

    def pulse(self, action: str, hold_ms: int | None = None) -> tuple[bytes, bytes]:
        delay = (hold_ms if hold_ms is not None else self._config.hold_ms) / 1000.0
        move = self._frame_for(action)
        stop = self._frame_for("stop")
        self._writer([move])
        time.sleep(delay)
        self._writer([stop])
        return move, stop

    def vendor_command(self, name: str) -> bytes:
        if self._config.protocol != "pelco-d":
            raise ValueError("vendor commands are only supported in pelco-d mode")
        try:
            command1, command2, data1, data2 = VENDOR_PELCO_D_COMMANDS[name]
        except KeyError as exc:
            raise ValueError(f"unsupported vendor command: {name}") from exc
        frame = pelco_d_frame(self._config.address, command1, command2, data1, data2)
        self._writer([frame])
        return frame

class AutoPanController:
    def __init__(self, ptz: PTZController, sweep_hold_ms: int) -> None:
        self._ptz = ptz
        self._sweep_hold_ms = sweep_hold_ms
        self._stop_requested = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def update_hold_ms(self, sweep_hold_ms: int) -> None:
        with self._lock:
            self._sweep_hold_ms = max(1, sweep_hold_ms)

    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._stop_requested.clear()
            self._thread = threading.Thread(target=self._run, name="auto-pan", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        with self._lock:
            thread = self._thread
            self._stop_requested.set()
            self._thread = None
        if thread is not None:
            thread.join(timeout=8.0)
        self._ptz.release()

    def _run(self) -> None:
        sequence = ("left", "right", "right", "left")
        index = 0
        while True:
            with self._lock:
                hold_ms = self._sweep_hold_ms
            action = sequence[index]
            self._ptz.press_with_speed(action, MAX_AUTO_PAN_SPEED)
            time.sleep(hold_ms / 1000.0)
            self._ptz.release()
            index = (index + 1) % len(sequence)
            if index == 0 and self._stop_requested.is_set():
                break


class FeedController:
    def __init__(
        self,
        fan_writer: Callable[[bool], None],
        motor_writer: Callable[[bool], None],
        auto_pan: AutoPanController,
    ) -> None:
        self._fan_writer = fan_writer
        self._motor_writer = motor_writer
        self._auto_pan = auto_pan
        self._enabled = False
        self._lock = threading.Lock()

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> bool:
        if enabled:
            with self._lock:
                if self._enabled:
                    return True
                self._enabled = True
            try:
                self._fan_writer(True)
                deadline = time.monotonic() + FAN_LEAD_SECONDS
                while time.monotonic() < deadline:
                    with self._lock:
                        if not self._enabled:
                            self._fan_writer(False)
                            return False
                    time.sleep(0.05)
                with self._lock:
                    if not self._enabled:
                        self._fan_writer(False)
                        return False
                self._motor_writer(True)
                self._auto_pan.start()
                return True
            except Exception:
                with self._lock:
                    self._enabled = False
                self._fan_writer(False)
                self._motor_writer(False)
                raise
        with self._lock:
            self._enabled = False
        self._fan_writer(False)
        self._motor_writer(False)
        self._auto_pan.stop()
        return False


class PTZRequestHandler(BaseHTTPRequestHandler):
    server_version = "PTZControl/0.1"

    @property
    def controller(self) -> PTZController:
        return self.server.controller  # type: ignore[attr-defined]

    @property
    def feed_controller(self) -> FeedController:
        return self.server.feed_controller  # type: ignore[attr-defined]

    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/":
            body = UI_PATH.read_bytes()
            self._send_bytes(HTTPStatus.OK, "text/html; charset=utf-8", body)
            return
        if parsed.path == "/api/config":
            self._send_json(HTTPStatus.OK, asdict(self.controller.config))
            return
        if parsed.path in {"/api/fan", "/api/feed"}:
            self._send_json(
                HTTPStatus.OK,
                {
                    "enabled": self.feed_controller.enabled,
                    "fan_relay_gpio": self.controller.config.fan_relay_gpio,
                    "fan_active_value": self.controller.config.fan_relay_active_value,
                    "motor_relay_gpio": self.controller.config.motor_relay_gpio,
                    "motor_active_value": self.controller.config.motor_relay_active_value,
                    "auto_pan_hold_ms": self.controller.config.auto_pan_hold_ms,
                },
            )
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_POST(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path == "/api/config":
            payload = self._read_json()
            allowed = {
                "device",
                "protocol",
                "address",
                "baudrate",
                "pan_speed",
                "tilt_speed",
                "hold_ms",
                "fan_relay_gpio",
                "fan_relay_active_value",
                "motor_relay_gpio",
                "motor_relay_active_value",
                "auto_pan_hold_ms",
            }
            updates = {k: v for k, v in payload.items() if k in allowed}
            config = self.controller.update_config(**updates)
            self.server.fan_relay_writer.update(config.fan_relay_gpio, config.fan_relay_active_value)  # type: ignore[attr-defined]
            self.server.motor_relay_writer.update(config.motor_relay_gpio, config.motor_relay_active_value)  # type: ignore[attr-defined]
            self.server.auto_pan.update_hold_ms(config.auto_pan_hold_ms)  # type: ignore[attr-defined]
            self._send_json(HTTPStatus.OK, asdict(config))
            return
        if parsed.path in {"/api/fan", "/api/feed"}:
            payload = self._read_json()
            enabled = bool(payload.get("enabled"))
            try:
                current = self.feed_controller.set_enabled(enabled)
                self._send_json(
                    HTTPStatus.OK,
                    {"enabled": current},
                )
            except Exception as exc:  # pragma: no cover - hardware/runtime path
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return
        if parsed.path == "/api/command":
            payload = self._read_json()
            action = payload.get("action")
            mode = payload.get("mode", "pulse")
            allowed_actions = {"left", "right", "up", "down", "stop"} | set(VENDOR_PELCO_D_COMMANDS)
            if action not in allowed_actions:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "invalid action"})
                return
            try:
                if action in VENDOR_PELCO_D_COMMANDS:
                    frame = self.controller.vendor_command(action)
                    self._send_json(HTTPStatus.OK, {"frame": frame.hex(" "), "mode": "vendor"})
                    return
                if action == "stop" or mode == "release":
                    frame = self.controller.release()
                    self._send_json(HTTPStatus.OK, {"frame": frame.hex(" "), "mode": "release"})
                    return
                if mode == "press":
                    frame = self.controller.press(action)
                    self._send_json(HTTPStatus.OK, {"frame": frame.hex(" "), "mode": "press"})
                    return
                move, stop = self.controller.pulse(action, payload.get("hold_ms"))
                self._send_json(
                    HTTPStatus.OK,
                    {"move_frame": move.hex(" "), "stop_frame": stop.hex(" "), "mode": "pulse"},
                )
            except Exception as exc:  # pragma: no cover - hardware/runtime path
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "not found"})

    def do_OPTIONS(self) -> None:
        self.send_response(HTTPStatus.NO_CONTENT)
        self._send_cors_headers()
        self.send_header("Content-Length", "0")
        self.end_headers()

    def log_message(self, format: str, *args) -> None:  # noqa: A003
        return

    def _read_json(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length) if length else b"{}"
        return json.loads(raw.decode("utf-8"))

    def _send_json(self, status: HTTPStatus, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=True).encode("utf-8")
        self._send_bytes(status, "application/json; charset=utf-8", body)

    def _send_bytes(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self._send_cors_headers()
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_cors_headers(self) -> None:
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Serve a minimal PTZ web controller.")
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--device", default="/dev/ttyS0")
    parser.add_argument("--protocol", choices=("pelco-d", "pelco-p"), default="pelco-d")
    parser.add_argument("--address", type=int, default=1)
    parser.add_argument("--baudrate", type=int, choices=(1200, 2400, 4800, 9600), default=9600)
    parser.add_argument("--pan-speed", type=int, default=0x20)
    parser.add_argument("--tilt-speed", type=int, default=0x20)
    parser.add_argument("--hold-ms", type=int, default=800)
    parser.add_argument("--fan-relay-gpio", type=int, default=39)
    parser.add_argument("--fan-relay-active-value", type=int, choices=(0, 1), default=1)
    parser.add_argument("--motor-relay-gpio", type=int, default=40)
    parser.add_argument("--motor-relay-active-value", type=int, choices=(0, 1), default=1)
    parser.add_argument("--auto-pan-hold-ms", type=int, default=1200)
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    config = PTZConfig(
        device=args.device,
        protocol=args.protocol,
        address=args.address,
        baudrate=args.baudrate,
        pan_speed=args.pan_speed,
        tilt_speed=args.tilt_speed,
        hold_ms=args.hold_ms,
        fan_relay_gpio=args.fan_relay_gpio,
        fan_relay_active_value=args.fan_relay_active_value,
        motor_relay_gpio=args.motor_relay_gpio,
        motor_relay_active_value=args.motor_relay_active_value,
        auto_pan_hold_ms=args.auto_pan_hold_ms,
    )
    writer = SerialFrameWriter(config)
    controller = PTZController(config, writer=writer)
    fan_relay_writer = SysfsRelayWriter(config.fan_relay_gpio, config.fan_relay_active_value)
    motor_relay_writer = SysfsRelayWriter(config.motor_relay_gpio, config.motor_relay_active_value)
    auto_pan = AutoPanController(ptz=controller, sweep_hold_ms=config.auto_pan_hold_ms)
    feed_controller = FeedController(
        fan_writer=fan_relay_writer,
        motor_writer=motor_relay_writer,
        auto_pan=auto_pan,
    )
    feed_controller.set_enabled(False)
    server = ThreadingHTTPServer((args.host, args.port), PTZRequestHandler)
    server.controller = controller  # type: ignore[attr-defined]
    server.feed_controller = feed_controller  # type: ignore[attr-defined]
    server.fan_relay_writer = fan_relay_writer  # type: ignore[attr-defined]
    server.motor_relay_writer = motor_relay_writer  # type: ignore[attr-defined]
    server.auto_pan = auto_pan  # type: ignore[attr-defined]
    print(f"PTZ web control listening on http://{args.host}:{args.port}")
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
