"""Bind the machine-local Tower to the personal Board owner's API key."""
import hmac
import threading
from pathlib import Path

from .api import MAX_BOARD_BYTES, TowerAPI, default_root, seed_starter
from .flow_api import FlowAPI, PREFIX


class TowerRoutes:
    def __init__(self, board):
        self.board = board
        self.lock = threading.Lock()
        self.flow = None
        self.tower = None

    def owner(self, principal, token):
        if principal.org != "local" or principal.role != "admin" or principal.project:
            return False
        try:
            owner = (self.board.home / "admin.token").read_bytes().strip()
        except OSError:
            return False
        return bool(owner) and hmac.compare_digest(owner, token.encode())

    def serve(self, handler, principal, token, method, path, tls):
        host = handler.headers.get("Host", "")
        port = handler.server.server_port
        origin = ("https://" if tls else "http://") + host
        if (handler.client_address[0] not in ("127.0.0.1", "::1")
                or host not in {f"{name}:{port}" for name in ("localhost", "127.0.0.1", "[::1]")}
                or handler.headers.get("Origin", origin) != origin
                or (method != "GET" and handler.headers.get("X-Board-Tower") != "1")
                or not self.owner(principal, token)):
            return handler._send(403, {"error": "Tower requires the local Board owner"})
        if self.board.killed and method != "GET":
            return handler._send(503, {"error": "Board stopped"})
        self.board._scope(principal, "main", "admin")
        with self.lock:
            if self.tower is None:
                root = default_root(self.board.home)
                starter = Path(__file__).resolve().parent
                self.registry_ok = seed_starter(root, starter)
                self.tower = TowerAPI(root, starter=starter)
            if path.startswith(PREFIX):
                if method not in ("GET", "POST"):
                    return handler._send(405, {"error": "Unsupported method"})
                if self.flow is None:
                    self.flow = FlowAPI(self.tower, self.registry_ok)
        if path.startswith(PREFIX):
            return self.flow.serve(handler, method)
        body = {}
        if method == "PUT" and path.startswith("/api/rooms/") and path.endswith("/board"):
            body = handler._body(MAX_BOARD_BYTES)
        elif method != "GET":
            body = handler._body()
        return handler._send(*self.tower.handle(method, path, body))

    def close(self):
        if self.flow:
            self.flow.close()
