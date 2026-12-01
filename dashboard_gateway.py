#!/usr/bin/env python3
"""Password-protected gateway for the dashboard's HTTPS tunnel."""
import argparse
import base64
import binascii
from collections import OrderedDict
import hashlib
import hmac
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import re
from threading import Lock
import time
from urllib.parse import urlsplit

from dashboard_media import Media
from feedbot_control import CONTROL_PATH, PULL_PATH, RESULT_PATH, FeedbotControl, validate_command
from feedbot_status import FeedbotStatus, INGRESS_PATH, STATE_PATH

GET_PATHS = {
    "/", "/state", "/batches",
    "/dashboard-assets/gsap.min.js", "/dashboard-assets/ScrollTrigger.min.js",
}
POST_PATHS = {"/start", "/stop"}
ITERATIONS = 150_000


class Login:
    def __init__(self, path):
        config = json.loads(path.read_text())
        self.salt = bytes.fromhex(config["salt"])
        self.digest = bytes.fromhex(config["digest"])
        self.failures = OrderedDict()
        self.lock = Lock()

    def status(self, address, header):
        now = time.monotonic()
        with self.lock:
            failures, since = self.failures.get(address, (0, now))
            if now - since < 300 and failures >= 8:
                return 429
        if not header:
            return 401
        try:
            scheme, value = header.split(None, 1)
            if scheme.lower() != "basic" or len(value) > 1024:
                return 401
            credentials = base64.b64decode(value, validate=True)
        except (ValueError, binascii.Error):
            return 401
        digest = hashlib.pbkdf2_hmac("sha256", credentials, self.salt, ITERATIONS)
        with self.lock:
            if hmac.compare_digest(digest, self.digest):
                self.failures.pop(address, None)
                return 200
            failures, since = self.failures.pop(address, (0, now))
            self.failures[address] = (failures + 1, since) if now - since < 300 else (1, now)
            if len(self.failures) > 2048:
                self.failures.popitem(last=False)
        return 401


class Gateway(BaseHTTPRequestHandler):
    server_version = "PondDashboard"
    sys_version = ""

    def setup(self):
        super().setup()
        self.connection.settimeout(45)

    def do_GET(self):
        self.forward()

    def do_POST(self):
        self.forward()

    def response_headers(self, status, content_type, size):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        if size is not None:
            self.send_header("Content-Length", str(size))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; style-src 'self' 'unsafe-inline'; "
            "script-src 'self' 'unsafe-inline'; base-uri 'none'; frame-ancestors 'none'",
        )

    def reply(self, status, message, extra=None):
        body = (message + "\n").encode()
        self.response_headers(status, "text/plain; charset=utf-8", len(body))
        if extra:
            self.send_header(*extra)
        self.end_headers()
        self.wfile.write(body)

    def forward(self):
        host = self.headers.get("Host", "").lower()
        proto = self.headers.get("X-Forwarded-Proto", "http").split(",")[0].strip()
        is_local = host in {"127.0.0.1:18081", "localhost:18081"}
        if not is_local and not re.fullmatch(r"[a-z0-9-]+\.trycloudflare\.com", host):
            self.reply(400, "无效的访问地址")
            return
        if not is_local and proto != "https":
            self.reply(308, "请通过 HTTPS 访问", ("Location", "https://" + host + "/"))
            return
        path = urlsplit(self.path).path
        if self.command == "POST" and path == INGRESS_PATH:
            if self.server.feedbot is None:
                return self.reply(503, "Feedbot 上报未配置")
            return self.server.feedbot.receive(self)
        if (self.command, path) in {("GET", PULL_PATH), ("POST", RESULT_PATH)}:
            control = self.server.feedbot_control
            if control is None or not control.device_allowed(self.headers.get("Authorization", "")):
                return self.reply(401, "Feedbot 认证失败")
            if path == PULL_PATH:
                return self.server.media.respond(self, control.pull())
            try:
                accepted = control.complete(json.loads(self.server.media.body(self, 65536)))
            except (ValueError, OSError, RecursionError):
                return self.reply(400, "Feedbot 回执无效")
            return self.reply(200 if accepted else 409, "OK" if accepted else "指令已结束")
        if path.startswith("/device/"):
            return self.server.media.device(self, path)
        address = self.headers.get("CF-Connecting-IP", self.client_address[0])[:64]
        login = self.server.login.status(address, self.headers.get("Authorization", ""))
        if login == 401:
            self.reply(401, "请输入用户名和密码", ("WWW-Authenticate", 'Basic realm="Fish Pond Dashboard"'))
            return
        if login == 429:
            self.reply(429, "登录尝试过多，请稍后再试", ("Retry-After", "300"))
            return

        if self.command == "GET" and path == STATE_PATH:
            state = self.server.feedbot.state() if self.server.feedbot else {"online": False}
            return self.server.media.respond(self, state)
        if self.command == "POST" and path == CONTROL_PATH:
            control = self.server.feedbot_control
            if control is None:
                return self.server.media.respond(self, {"error": "设备指令通道未配置"}, 503)
            if self.headers.get("Origin", "").lower() != f"{proto}://{host}" or not control.operator_allowed(
                self.headers.get("X-Feedbot-Operator", "")
            ):
                return self.server.media.respond(self, {"error": "操作密钥无效或请求来源不匹配"}, 403)
            try:
                command = validate_command(json.loads(self.server.media.body(self, 4096)))
            except (ValueError, OSError, RecursionError):
                return self.server.media.respond(self, {"error": "指令参数无效"}, 400)
            status, data = control.submit(command)
            return self.server.media.respond(self, data, status)
        if path.startswith("/media/"):
            if self.command == "POST" and self.headers.get("Origin", "").lower() != f"{proto}://{host}":
                return self.reply(403, "请从监测页面发起操作")
            return self.server.media.browser(self, path)
        request_headers = {"Host": "127.0.0.1:18080"}
        if self.command == "POST":
            if path not in POST_PATHS:
                self.reply(404, "页面不存在")
                return
            if self.headers.get("Origin", "").lower() != f"{proto}://{host}":
                self.reply(403, "请从监测页面发起操作")
                return
            # Cloudflare can frame an empty POST with chunked encoding.
            # Forward only the control path and origin, with no request body.
            request_headers["Origin"] = "http://127.0.0.1:18080"
        elif path not in GET_PATHS and not re.fullmatch(r"/csv/[A-Za-z0-9_-]{1,64}\.csv", path):
            self.reply(404, "页面不存在")
            return

        upstream = HTTPConnection("127.0.0.1", 18080, timeout=10)
        try:
            upstream.request(self.command, path, headers=request_headers)
            response = upstream.getresponse()
        except OSError:
            upstream.close()
            self.reply(502, "采集面板暂时不可用")
            return
        try:
            if path == "/state" and response.status == 200:
                state = self.server.media.filter_state(json.load(response))
                return self.server.media.respond(self, state)
            if path == "/batches" and response.status == 200:
                batches = self.server.media.merge_batches(json.load(response))
                return self.server.media.respond(self, batches)
            self.response_headers(
                response.status,
                response.getheader("Content-Type", "application/octet-stream"),
                response.getheader("Content-Length"),
            )
            self.end_headers()
            while chunk := response.read(65536):
                self.wfile.write(chunk)
        except OSError:
            pass
        finally:
            upstream.close()

    def log_message(self, format, *args):
        pass


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--login-file", type=Path, required=True)
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    parser.add_argument("--device-token-file", type=Path, default=Path("control.token"))
    parser.add_argument("--feedbot-token-file", type=Path)
    parser.add_argument("--feedbot-operator-file", type=Path)
    args = parser.parse_args()
    if args.feedbot_operator_file and not args.feedbot_token_file:
        parser.error("--feedbot-operator-file requires --feedbot-token-file")
    device_token = args.feedbot_token_file.read_bytes().strip() if args.feedbot_token_file else None
    with ThreadingHTTPServer(("127.0.0.1", 18081), Gateway) as server:
        server.feedbot = FeedbotStatus(device_token) if device_token is not None else None
        server.feedbot_control = FeedbotControl(
            device_token, args.feedbot_operator_file.read_bytes().strip(),
        ) if args.feedbot_operator_file else None
        server.login = Login(args.login_file)
        server.media = Media(args.data_dir, args.device_token_file.read_bytes().strip())
        server.serve_forever()


if __name__ == "__main__":
    main()
