#!/usr/bin/env python3
"""Report Feedbot diagnostics and relay approved operations via the RK3588."""

import argparse
import base64
import hmac
import json
import math
from email.utils import parsedate_to_datetime
import time
from pathlib import Path
from threading import Lock, Thread
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, ProxyHandler, build_opener

from feedbot_control import PULL_PATH, RESULT_PATH, execute_control


CHANNELS = ("/map", "/tracked_pose", "/raw_odom", "/scan", "/imu/data")
DIAGNOSTICS_URL = "http://127.0.0.1:8091/api/state"
NAVIGATION_URL = "http://10.7.5.88:8098/api/"
NAVIGATION_STATES = (
    "idle", "navigating", "previewing", "undocking", "docking_nav", "docking",
    "charging", "succeeded", "aborted", "cancelled",
)
CHANNEL_STATES = (
    "received", "event", "stale", "waiting", "unavailable", "disconnected", "warning", "error",
)
MAP_SIDE = 1024
MAP_INTERVAL = 60
LOCAL_RESPONSE_LIMIT = 8 * 1024 * 1024
INGRESS_PATH = "/feedbot/report"
STATE_PATH = "/feedbot/state"
MAX_REPORT_BYTES = 65536
STALE_SECONDS = 30
FEED_URL = "http://127.0.0.1:8080/api/feed"
AUTO_FEED_SECONDS = 10.0


def finite_number(value):
    if isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return None
    return value if type(value) in (int, float) and abs(value) < 1e9 and math.isfinite(value) else None



def project_path(value):
    if not isinstance(value, list):
        return []
    step = max(1, math.ceil(len(value) / 140))
    points = []
    for point in value[::step]:
        if isinstance(point, dict):
            x, y = finite_number(point.get("x")), finite_number(point.get("y"))
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            x, y = finite_number(point[0]), finite_number(point[1])
        else:
            continue
        if x is not None and y is not None:
            points.append({"x": round(x, 3), "y": round(y, 3)})
    return points


def project_scan(value):
    if not isinstance(value, list):
        return []
    step = max(1, math.ceil(len(value) / 240))
    points = []
    for point in value[::step]:
        if isinstance(point, dict):
            x, y = finite_number(point.get("x")), finite_number(point.get("y"))
        elif isinstance(point, (list, tuple)) and len(point) >= 2:
            x, y = finite_number(point[0]), finite_number(point[1])
        else:
            continue
        if x is not None and y is not None:
            points.append({"x": round(x, 3), "y": round(y, 3)})
    return points


def feed_request(opener, method, enabled=None):
    data = None
    headers = {}
    if method == "POST":
        data = json.dumps({"enabled": bool(enabled)}).encode()
        headers["Content-Type"] = "application/json"
    request = Request(FEED_URL, headers=headers, data=data, method=method)
    try:
        with opener.open(request, timeout=3) as response:
            return response.status, json.load(response)
    except HTTPError as error:
        with error:
            try:
                return error.code, json.load(error)
            except (OSError, ValueError):
                return error.code, {"error": "投料接口返回无效内容"}


def project_feed(value):
    if not isinstance(value, dict):
        return None
    enabled = value.get("enabled") is True
    return {
        "mode": "running" if enabled else "idle",
        "step": 0,
        "cycles": 0,
        "message": "投料联动运行中" if enabled else "待机",
        "enabled": enabled,
    }

def project_diagnostics(data):
    if not isinstance(data, dict):
        raise ValueError("Invalid diagnostics")
    pose = data.get("pose")
    if isinstance(pose, dict) and data.get("connected") is True:
        pose = {key: finite_number(pose.get(key)) for key in ("x", "y", "yaw")}
        if None in pose.values():
            pose = None
    else:
        pose = None
    health = data.get("health")
    health = health if isinstance(health, dict) else {}
    channels = {}
    for name in CHANNELS:
        entry = health.get(name)
        state = entry.get("state") if isinstance(entry, dict) else entry
        channels[name] = state if state in CHANNEL_STATES else "unavailable"
    map_name = data.get("map_name")
    navigation = data.get("navigation")
    projected = {
        "navigation": navigation if navigation in NAVIGATION_STATES else None,
        "map_name": map_name[:80] if isinstance(map_name, str) else None,
        "diagnostics": data.get("diagnostics", True) is True,
        "connected": data.get("connected") is True,
        "pose": pose,
        "plan": project_path(data.get("plan")),
        "local_plan": project_path(data.get("local_plan")),
        "health": channels,
    }
    projected["scan"] = project_scan(data.get("scan"))
    projected["battery"] = finite_number(data.get("battery"))
    projected["charging"] = data.get("charging") is True
    nav_error = data.get("nav_error")
    projected["nav_error"] = nav_error[:200] if isinstance(nav_error, str) else None
    for key in ("dock", "pre_dock", "docked_pose"):
        value = data.get(key)
        projected[key] = value if isinstance(value, (list, dict)) else None
    feed = data.get("feed")
    projected["feed"] = feed if isinstance(feed, dict) else None
    return projected


def project_navigation(data):
    if not isinstance(data, dict) or data.get("status") not in NAVIGATION_STATES:
        raise ValueError("Invalid navigation state")
    diagnostics = data.get("diag")
    diagnostics = diagnostics if isinstance(diagnostics, dict) else {}
    chassis = diagnostics.get("feedbot_chassis/MCU")
    chassis_values = chassis.get("values") if isinstance(chassis, dict) else {}
    battery = finite_number(chassis_values.get("power"))
    charge = finite_number(chassis_values.get("charge"))
    nav_error = data.get("nav_error")
    health = {
        "/map": {"state": "received" if data.get("current_map") else "waiting"},
        "/tracked_pose": {"state": "received" if data.get("pose") else "waiting"},
    }
    for channel, name in (
        ("/raw_odom", "feedbot_chassis/MCU"),
        ("/scan", "ltr2_ros2"),
        ("/imu/data", "feedbot_imu/WIT"),
    ):
        entry = diagnostics.get(name)
        level = entry.get("level") if isinstance(entry, dict) else None
        if channel == "/raw_odom":
            state = {0: "received", 1: "warning", 2: "error", 3: "stale"}
        else:
            # 雷达/IMU 当前的 level=1 均为已确认无害的时间对齐/交接提示。
            state = {0: "received", 1: "received", 2: "error", 3: "stale"}
        health[channel] = {"state": state.get(level if type(level) is int else None, "waiting")}
    projected = project_diagnostics({
        "connected": True,
        "navigation": data["status"],
        "map_name": data.get("current_map"),
        "pose": data.get("pose"),
        "plan": data.get("plan"),
        "local_plan": data.get("local_plan"),
        "health": health,
    })
    projected["battery"] = battery
    projected["charging"] = charge is not None and 0 < charge < 5
    projected["nav_error"] = nav_error[:200] if isinstance(nav_error, str) else None
    projected["nav_done_at"] = data.get("nav_done_at")
    projected["scan"] = project_scan(data.get("scan"))
    for key, value in (("dock", data.get("dock")), ("pre_dock", data.get("pre_dock")),
                       ("docked_pose", data.get("docked_pose"))):
        projected[key] = value if isinstance(value, (list, dict)) else None
    return projected


def make_map_preview(grid):
    if not isinstance(grid, dict):
        return None
    width, height, cells = grid.get("width"), grid.get("height"), grid.get("data")
    if (type(width) is not int or type(height) is not int or width < 1 or height < 1
            or not isinstance(cells, list) or width * height != len(cells)):
        raise ValueError("Invalid occupancy grid")
    scale = max(1, math.ceil(max(width, height) / MAP_SIDE))
    columns, rows = math.ceil(width / scale), math.ceil(height / scale)
    pixels = bytearray(math.ceil(columns * rows / 4))
    for y in range(rows):
        top = height - y * scale
        bottom = max(0, top - scale)
        for x in range(columns):
            left = x * scale
            right = min(width, left + scale)
            value = max(
                cells[row * width + column]
                for row in range(bottom, top)
                for column in range(left, right)
            )
            color = 0 if value < 0 else 1 if value < 50 else 2
            pixel = y * columns + x
            pixels[pixel // 4] |= color << (2 * (pixel % 4))
    origin = grid.get("origin")
    resolution = finite_number(grid.get("resolution"))
    bounds = None
    if (isinstance(origin, list) and len(origin) == 2 and all(finite_number(n) is not None for n in origin)
            and resolution is not None and resolution > 0):
        bounds = {"left": origin[0], "top": origin[1] + height * resolution, "step": resolution * scale}
    return {"width": columns, "height": rows, "pixels": base64.b64encode(pixels).decode(), "bounds": bounds}


def validate_map_preview(preview):
    if not isinstance(preview, dict):
        raise ValueError("Invalid map preview")
    width, height, pixels = (preview.get(key) for key in ("width", "height", "pixels"))
    if (type(width) is not int or type(height) is not int or not isinstance(pixels, str)
            or not 1 <= width <= MAP_SIDE or not 1 <= height <= MAP_SIDE
            or len(base64.b64decode(pixels, validate=True)) != math.ceil(width * height / 4)):
        raise ValueError("Invalid map dimensions")
    bounds = preview.get("bounds")
    if bounds is not None:
        if (not isinstance(bounds, dict) or any(finite_number(bounds.get(key)) is None for key in ("left", "top", "step"))
                or bounds["step"] <= 0):
            raise ValueError("Invalid map coordinates")
        bounds = {key: bounds[key] for key in ("left", "top", "step")}
    return {"width": width, "height": height, "pixels": pixels, "bounds": bounds}


class FeedbotStatus:
    def __init__(self, token):
        if len(token) < 32:
            raise ValueError("Feedbot token must contain at least 32 bytes")
        self.authorization = b"Bearer " + token
        self.lock = Lock()
        self.report = None
        self.received = None
        self.updated = None
        self.map_preview = None

    def receive(self, handler):
        authorization = handler.headers.get("Authorization", "").encode("latin-1")
        if not hmac.compare_digest(authorization, self.authorization):
            return handler.reply(401, "Feedbot 认证失败")
        try:
            lengths = handler.headers.get_all("Content-Length", [])
            if len(lengths) != 1 or handler.headers.get("Transfer-Encoding") is not None:
                raise ValueError("Invalid content length")
            length = int(lengths[0])
            if not 0 < length <= MAX_REPORT_BYTES:
                raise ValueError("Invalid report length")
            incoming = json.loads(handler.rfile.read(length))
            payload = project_diagnostics(incoming)
            preview = validate_map_preview(incoming["map_preview"]) if incoming.get("map_preview") is not None else None
        except (ValueError, OSError, RecursionError):
            return handler.reply(400, "Feedbot 状态格式无效")
        with self.lock:
            if not payload["connected"] or not self.report or self.report["map_name"] != payload["map_name"]:
                self.map_preview = None
            if payload["connected"] and "map_preview" in incoming:
                self.map_preview = preview
            self.report = payload
            self.received = time.monotonic()
            self.updated = time.time()
        return handler.reply(200, "OK")

    def state(self):
        with self.lock:
            online = self.received is not None and time.monotonic() - self.received <= STALE_SECONDS
            return {
                "online": online,
                "updated": self.updated,
                "status": self.report if online else None,
                "map_preview": self.map_preview if online else None,
            }


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None



def run_control_agent(origin, token, navigation_token_file):
    upstream = build_opener(ProxyHandler({}), NoRedirect())
    local = build_opener(ProxyHandler({}), NoRedirect())
    authorization = {"Authorization": "Bearer " + token}
    checked_at = -float("inf")
    gateway_epoch = 0
    while True:
        try:
            if time.monotonic() - checked_at >= 60:
                sent_at = time.monotonic()
                try:
                    with upstream.open(origin + STATE_PATH, timeout=3) as response:
                        date = response.headers.get("Date")
                except HTTPError as response:
                    with response:
                        if not response.headers.get("Date"):
                            raise
                        date = response.headers["Date"]
                if not date:
                    raise ValueError("Cannot verify gateway clock")
                gateway_epoch = parsedate_to_datetime(date).timestamp() + 1
                checked_at = sent_at
            request = Request(origin + PULL_PATH, headers=authorization)
            with upstream.open(request, timeout=25) as response:
                job = json.load(response)
            if not job:
                continue
            if job["expires"] <= gateway_epoch + time.monotonic() - checked_at:
                status, result = 409, {"error": "指令已过期"}
            else:
                try:
                    navigation_token = Path(navigation_token_file).read_text().strip() if navigation_token_file else None
                    status, result = execute_control(local, navigation_token, job["command"])
                except (OSError, ValueError):
                    status, result = 503, {"error": "RK3588 无法读取指令配置"}
            acknowledgement = Request(
                origin + RESULT_PATH,
                headers={**authorization, "Content-Type": "application/json"},
                data=json.dumps({"id": job["id"], "status": status, "result": result}, allow_nan=False).encode(),
                method="POST",
            )
            with upstream.open(acknowledgement, timeout=5):
                print(f"control {job['command']['action']}: {status}", flush=True)
        except HTTPError as error:
            print(f"control channel HTTP {error.code}", flush=True)
            error.close()
            time.sleep(3)
        except (OSError, ValueError, KeyError) as error:
            print(f"control channel {type(error).__name__}: {error}", flush=True)
            time.sleep(2)

def run_agent(config):
    target = urlsplit(config["dashboard"])
    loopback_uplink = target.scheme == "http" and target.netloc == "127.0.0.1:18081"
    if (not (target.scheme == "https" or loopback_uplink) or not target.hostname or target.username is not None
            or target.path not in ("", "/") or target.query or target.fragment):
        raise ValueError("Feedbot dashboard must be HTTPS or the loopback SSH uplink")
    origin = target.geturl().rstrip("/")
    report_url = origin + INGRESS_PATH
    token = Path(config["token_file"]).read_text().strip()
    if len(token) < 32:
        raise ValueError("Feedbot token must contain at least 32 characters")
    opener = build_opener(ProxyHandler({}), NoRedirect())
    local = build_opener(ProxyHandler({}), NoRedirect())
    navigation_token_file = config.get("navigation_token_file")
    if config.get("controls") is True:
        Thread(target=run_control_agent, args=(origin, token, navigation_token_file), daemon=True).start()
    map_due = 0
    reported_map = None
    last_result = None
    nav_done_initialized = False
    last_nav_done_at = None
    auto_feed_stop_due = None

    def fetch(url, headers=None):
        with local.open(Request(url, headers=headers or {}), timeout=3) as response:
            body = response.read(LOCAL_RESPONSE_LIMIT + 1)
        if len(body) > LOCAL_RESPONSE_LIMIT:
            raise ValueError("Local response is too large")
        return json.loads(body)
    while True:
        try:
            if navigation_token_file:
                navigation_token = Path(navigation_token_file).read_text().strip()
                headers = {"X-Test-Token": navigation_token}
                data = project_navigation(fetch(NAVIGATION_URL + "state", headers))
            else:
                data = project_diagnostics(fetch(DIAGNOSTICS_URL))
        except (OSError, ValueError):
            data = project_diagnostics({"diagnostics": False})
        if navigation_token_file and data["connected"]:
            navigation = data.get("navigation")
            done_at = data.get("nav_done_at")
            if not nav_done_initialized:
                last_nav_done_at = done_at
                nav_done_initialized = True
            elif (done_at is not None and done_at != last_nav_done_at
                    and navigation == "succeeded"):
                try:
                    status, _ = feed_request(local, "POST", True)
                    if status == 200:
                        auto_feed_stop_due = time.monotonic() + AUTO_FEED_SECONDS
                        print("auto feed started after navigation", flush=True)
                except (OSError, ValueError) as error:
                    print(f"auto feed start failed: {type(error).__name__}", flush=True)
            last_nav_done_at = done_at
            if auto_feed_stop_due is not None and time.monotonic() >= auto_feed_stop_due:
                try:
                    feed_request(local, "POST", False)
                    print("auto feed stopped after 10s", flush=True)
                except (OSError, ValueError) as error:
                    print(f"auto feed stop failed: {type(error).__name__}", flush=True)
                finally:
                    auto_feed_stop_due = None
            if navigation in ("aborted", "cancelled") and auto_feed_stop_due is not None:
                try:
                    feed_request(local, "POST", False)
                except (OSError, ValueError):
                    pass
                auto_feed_stop_due = None
            try:
                _, feed = feed_request(local, "GET")
                data["feed"] = project_feed(feed)
            except (OSError, ValueError):
                data["feed"] = None
        if navigation_token_file and data["connected"] and (
            data["map_name"] != reported_map or time.monotonic() >= map_due
        ):
            try:
                data["map_preview"] = make_map_preview(fetch(NAVIGATION_URL + "map", headers).get("map"))
            except (OSError, ValueError, AttributeError, TypeError):
                data["map_preview"] = None
        request = Request(
            report_url,
            data=json.dumps(data, allow_nan=False).encode(),
            headers={"Authorization": "Bearer " + token, "Content-Type": "application/json"},
            method="POST",
        )
        try:
            with opener.open(request, timeout=5) as response:
                result = f"report accepted ({response.status})"
                if "map_preview" in data:
                    map_due = time.monotonic() + MAP_INTERVAL
                    reported_map = data["map_name"]
                if not data["connected"]:
                    map_due = 0
        except HTTPError as error:
            error.close()
            result = f"report rejected ({error.code})"
        except OSError as error:
            result = f"dashboard unreachable ({type(error).__name__})"
        if result != last_result:
            print(result, flush=True)
            last_result = result
        time.sleep(3)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    args = parser.parse_args()
    run_agent(json.loads(args.config.read_text()))


if __name__ == "__main__":
    main()
