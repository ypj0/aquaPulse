#!/usr/bin/env python3
"""Minimal PELCO-D sender for RS485 PTZ testing on LPB3588."""

from __future__ import annotations

import argparse
import os
import select
import sys
import termios
import time
from typing import Iterable


PELCO_D_SYNC = 0xFF


def pelco_d_frame(address: int, command1: int, command2: int, data1: int, data2: int) -> bytes:
    for name, value in {
        "address": address,
        "command1": command1,
        "command2": command2,
        "data1": data1,
        "data2": data2,
    }.items():
        if not 0 <= value <= 0xFF:
            raise ValueError(f"{name} must be in range 0..255")

    checksum = (address + command1 + command2 + data1 + data2) & 0xFF
    return bytes([PELCO_D_SYNC, address, command1, command2, data1, data2, checksum])


def action_frame(address: int, action: str, speed: int = 0x20, tilt_speed: int | None = None) -> bytes:
    if tilt_speed is None:
        tilt_speed = speed

    if action == "left":
        return pelco_d_frame(address, 0x00, 0x04, speed, 0x00)
    if action == "right":
        return pelco_d_frame(address, 0x00, 0x02, speed, 0x00)
    if action == "up":
        return pelco_d_frame(address, 0x00, 0x08, 0x00, tilt_speed)
    if action == "down":
        return pelco_d_frame(address, 0x00, 0x10, 0x00, tilt_speed)
    if action == "stop":
        return pelco_d_frame(address, 0x00, 0x00, 0x00, 0x00)
    raise ValueError(f"unsupported action: {action}")


def _baud_attr(baudrate: int) -> int:
    mapping = {
        1200: termios.B1200,
        2400: termios.B2400,
        4800: termios.B4800,
        9600: termios.B9600,
    }
    try:
        return mapping[baudrate]
    except KeyError as exc:
        raise ValueError(f"unsupported baudrate: {baudrate}") from exc


def _apply_termios_speed(attrs: list, speed: int) -> list:
    # Python builds differ: some expose cfsetispeed/cfsetospeed, some only support
    # writing the input/output speed slots returned by tcgetattr.
    if hasattr(termios, "cfsetispeed") and hasattr(termios, "cfsetospeed"):
        termios.cfsetispeed(attrs, speed)
        termios.cfsetospeed(attrs, speed)
        return attrs

    attrs[4] = speed
    attrs[5] = speed
    return attrs


def open_serial(path: str, baudrate: int) -> int:
    fd = os.open(path, os.O_RDWR | os.O_NOCTTY | os.O_SYNC)
    attrs = termios.tcgetattr(fd)

    attrs[0] = 0
    attrs[1] = 0
    attrs[2] = termios.CS8 | termios.CREAD | termios.CLOCAL
    attrs[3] = 0

    speed = _baud_attr(baudrate)
    attrs = _apply_termios_speed(attrs, speed)
    termios.tcsetattr(fd, termios.TCSANOW, attrs)
    termios.tcflush(fd, termios.TCIOFLUSH)
    return fd


def write_frames(fd: int, frames: Iterable[bytes], delay_s: float = 0.2) -> None:
    for frame in frames:
        os.write(fd, frame)
        termios.tcdrain(fd)
        time.sleep(delay_s)


def read_frame(fd: int, response_len: int = 7, timeout_s: float = 0.5) -> bytes | None:
    deadline = time.monotonic() + timeout_s
    chunks = bytearray()
    while len(chunks) < response_len:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        ready, _, _ = select.select([fd], [], [], remaining)
        if not ready:
            break
        chunk = os.read(fd, response_len - len(chunks))
        if not chunk:
            break
        chunks.extend(chunk)
    if len(chunks) < response_len:
        return None
    return bytes(chunks[:response_len])


def _parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Send minimal PELCO-D PTZ commands over RS485.")
    parser.add_argument("--device", default="/dev/ttyS0", help="serial device path, default: /dev/ttyS0")
    parser.add_argument("--address", type=int, default=1, help="PELCO-D address, default: 1")
    parser.add_argument(
        "--baudrate",
        type=int,
        default=9600,
        choices=(1200, 2400, 4800, 9600),
        help="serial baudrate, default: 9600",
    )
    parser.add_argument(
        "action",
        choices=("left", "right", "up", "down", "stop", "pulse"),
        help="command to send; pulse sends move then stop",
    )
    parser.add_argument("--speed", type=int, default=0x20, help="pan speed 0-255, default: 32")
    parser.add_argument("--tilt-speed", type=int, help="tilt speed 0-255, default: same as --speed")
    parser.add_argument("--duration", type=float, default=0.8, help="pulse duration in seconds, default: 0.8")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="print frame bytes only, do not open serial device",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv or sys.argv[1:])
    if args.action == "pulse":
        move_frame = action_frame(args.address, "right", args.speed, args.tilt_speed)
        stop_frame = action_frame(args.address, "stop")
        if args.dry_run:
            print(move_frame.hex(" "))
            print(stop_frame.hex(" "))
            return 0
        fd = open_serial(args.device, args.baudrate)
        try:
            write_frames(fd, [move_frame])
            time.sleep(args.duration)
            write_frames(fd, [stop_frame], delay_s=0.0)
        finally:
            os.close(fd)
        return 0

    frame = action_frame(args.address, args.action, args.speed, args.tilt_speed)
    if args.dry_run:
        print(frame.hex(" "))
        return 0

    fd = open_serial(args.device, args.baudrate)
    try:
        write_frames(fd, [frame], delay_s=0.0)
    finally:
        os.close(fd)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
