"""Send a fixed set of AquaPulse operations to the field RK3588."""

import hmac
import json
import math
import re
import secrets
import time
from threading import Condition
from urllib.error import HTTPError
from urllib.request import Request


CONTROL_PATH = "/feedbot/control"
PULL_PATH = "/feedbot/pull"
RESULT_PATH = "/feedbot/result"
RK_API = "http://127.0.0.1:8080/api/"
UMOT_API = "http://127.0.0.1:8081/"
CAR_API = "http://10.7.5.88:8098/api/"
COMMANDS = {
    "navpoints": ("car", "GET", "navpoints"),
    "preview": ("car", "POST", "preview"),
    "goal": ("car", "POST", "goal"),
    "cancel": ("car", "POST", "cancel"),
    "navpoint-add": ("car", "POST", "navpoints/add"),
    "route-run": ("car", "POST", "route/run"),
    "route-cancel": ("car", "POST", "route/cancel"),
    "maps": ("car", "GET", "maps"),
    "map-switch": ("car", "POST", "maps/switch"),
    "dock-start": ("car", "POST", "dock/start"),
    "dock-cancel": ("car", "POST", "dock/cancel"),
    "dock-undock": ("car", "POST", "dock/undock"),
    "relocalize": ("car", "POST", "relocalize"),
    "mapping-start": ("car", "POST", "mapping/start"),
    "mapping-stop": ("car", "POST", "mapping/stop"),
    "mapping-save": ("car", "POST", "mapping/save"),
    "ptz": ("rk", "POST", "command"),
    "feed-state": ("feed", "GET", "status"),
    "feed-start": ("feed", "POST", "start"),
    "feed-stop": ("feed", "POST", "stop"),
}
MAP_SCOPED = {"preview", "goal", "navpoint-add", "route-run", "map-switch"}
REQUIRES_POSE = {"goal", "navpoint-add", "route-run"}
NAME_RE = re.compile(r"[A-Za-z0-9._\-\u4e00-\u9fff]{1,64}")
DISPATCH_WINDOW = 7
COMMAND_TIMEOUT = 37


def validate_command(data):
    if not isinstance(data, dict) or not isinstance(data.get("action"), str):
        raise ValueError("无效的操作")
    action = data["action"]
    if action not in COMMANDS:
        raise ValueError("不支持此操作")
    args = data.get("args")
    if not isinstance(args, dict):
        raise ValueError("无效的参数")
    map_name = data.get("map_name")
    if action in MAP_SCOPED and (not isinstance(map_name, str) or not 1 <= len(map_name) <= 80):
        raise ValueError("请选择当前车机地图")
    if action in {"preview", "goal"}:
        x, y, yaw = args.get("x"), args.get("y"), args.get("yaw", 0)
        if not all(type(value) in (int, float) and -100000 < value < 100000 for value in (x, y, yaw)) or abs(yaw) > math.tau:
            raise ValueError("坐标或航向无效")
        args = {"x": x, "y": y, "yaw": yaw}
    elif action == "navpoint-add":
        name = args.get("name")
        if not isinstance(name, str) or not NAME_RE.fullmatch(name):
            raise ValueError("导航点名称须为 1–64 个汉字、字母、数字、点、连字符或下划线")
        args = {"name": name}
    elif action == "route-run":
        names = args.get("names")
        if not isinstance(names, list) or not 1 <= len(names) <= 32 or not all(
            isinstance(name, str) and NAME_RE.fullmatch(name) for name in names
        ):
            raise ValueError("请选择有效的导航点")
        args = {"names": names}
    elif action == "map-switch":
        name = args.get("name")
        if not isinstance(name, str) or not 1 <= len(name) <= 80:
            raise ValueError("请选择要切换的地图")
        args = {"name": name}
    elif action == "mapping-save":
        name = args.get("name")
        if not isinstance(name, str) or not 1 <= len(name) <= 80:
            raise ValueError("请输入地图名称")
        args = {"name": name}
    elif action == "ptz":
        direction = args.get("action")
        if direction not in ("left", "right", "up", "down", "stop"):
            raise ValueError("无效的云台方向")
        args = {"action": direction, "mode": "pulse", "hold_ms": 300}
    elif action in {"feed-start", "feed-stop"}:
        args = {}
    else:
        args = {}
    return {"action": action, "map_name": map_name if action in MAP_SCOPED else None, "args": args}


def request_json(opener, origin, route, method, token=None, data=None, timeout=5, extra_headers=None):
    headers = dict(extra_headers or {})
    if token is not None:
        headers["X-Test-Token"] = token
    body = None
    if method == "POST":
        headers["Content-Type"] = "application/json"
        body = json.dumps(data).encode()
    request = Request(origin + route, headers=headers, data=body, method=method)
    try:
        response = opener.open(request, timeout=timeout)
    except HTTPError as error:
        response = error
    with response:
        body = response.read(65537)
        if len(body) > 65536:
            raise ValueError("车机回执过大")
        result = json.loads(body)
        if not isinstance(result, dict):
            raise ValueError("无效的车机回执")
        return response.code, result


def execute_control(opener, navigation_token, payload):
    command = validate_command(payload)
    action, args = command["action"], command["args"]
    target, method, route = COMMANDS[action]
    try:
        if target == "car":
            if not navigation_token:
                return 503, {"error": "RK3588 未配置车机接口"}
            if action == "map-switch":
                return request_json(opener, CAR_API, route, method, navigation_token, args, timeout=29)
            if action in MAP_SCOPED:
                status, state = request_json(opener, CAR_API, "state", "GET", navigation_token)
                if status != 200:
                    return 502, {"error": "无法读取车机当前状态"}
                if action != "map-switch" and state.get("current_map") != command["map_name"]:
                    return 409, {"error": "车机地图已切换，请刷新后重选"}
                if action in REQUIRES_POSE and not state.get("pose"):
                    return 409, {"error": "车机当前没有定位，请先恢复车机定位"}
            return request_json(opener, CAR_API, route, method, navigation_token, args, timeout=29)
        if target == "feed":
            return request_json(
                opener, UMOT_API, route, method,
                data=args if method == "POST" else None,
                timeout=5,
                extra_headers={"Origin": "http://127.0.0.1:18081"},
            )
        return request_json(opener, RK_API, route, method, data=args, timeout=5)
    except (OSError, ValueError):
        return 502, {"error": "未收到现场接口的有效回执，请核对车机状态"}


class FeedbotControl:
    def __init__(self, device_token, operator_token):
        if len(operator_token) < 24:
            raise ValueError("Feedbot operator key is too short")
        self.device_auth = b"Bearer " + device_token
        self.operator_token = operator_token
        self.changed = Condition()
        self.job = None
        self.device_seen = None

    def device_allowed(self, header):
        return hmac.compare_digest(header.encode("latin-1"), self.device_auth)

    def operator_allowed(self, header):
        # Web 控制已经通过 dashboard_gateway 的登录保护，不再要求页面额外输入车机密钥。
        return True

    def submit(self, command):
        with self.changed:
            now = time.monotonic()
            if self.device_seen is None or now - self.device_seen > 32:
                return 503, {"error": "RK3588 指令通道离线"}
            if self.job is not None:
                return 409, {"error": "上一操作尚未返回，请稍后再提交"}
            job = {"id": secrets.token_hex(16), "command": command, "sent": False, "result": None, "expires": time.time() + DISPATCH_WINDOW}
            self.job = job
            self.changed.notify_all()
            try:
                if not self.changed.wait_for(lambda: job["sent"], DISPATCH_WINDOW):
                    return 504, {"error": "RK3588 未领取指令"}
                if not self.changed.wait_for(lambda: job["result"] is not None, COMMAND_TIMEOUT):
                    return 504, {"error": "未收到执行回执，请查看状态后再操作"}
                return job["result"]
            finally:
                self.job = None
                self.changed.notify_all()

    def pull(self):
        with self.changed:
            self.device_seen = time.monotonic()
            if not self.changed.wait_for(lambda: self.job is not None and not self.job["sent"], 18):
                return None
            job = self.job
            job["sent"] = True
            self.changed.notify_all()
            return {"id": job["id"], "command": job["command"], "expires": job["expires"]}

    def complete(self, data):
        if not isinstance(data, dict) or type(data.get("status")) is not int or not 200 <= data["status"] <= 599:
            raise ValueError("无效的执行回执")
        result = data.get("result")
        if not isinstance(result, dict):
            raise ValueError("无效的执行回执")
        with self.changed:
            if not self.job or not self.job["sent"] or self.job["result"] is not None or self.job["id"] != data.get("id"):
                return False
            self.job["result"] = (data["status"], result)
            self.changed.notify_all()
            return True
