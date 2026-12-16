"""Owner-authenticated Tower Flow routes and supervised stdio transport."""
import base64
import binascii
import hashlib
import json
import logging
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from urllib.parse import parse_qs, urlsplit
from uuid import uuid4

from .contracts import ContractError, validate_flow_event

PREFIX = "/api/v1/tower/"
MAX_BODY = 256 * 1024
FRAME = 1024 * 1024
TERMINAL = {"SUCCEEDED", "FAILED", "NEEDS_REVIEW"}
KEY = re.compile(r"[A-Za-z0-9._-]{1,128}")
FLOOR = re.compile(r"[a-z][a-z0-9-]{0,47}")
NODE = re.compile(r"[a-z][a-z0-9_]{0,47}")
RUN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
LOG = logging.getLogger(__name__)


class FlowError(ValueError):
    def __init__(self, status, code, message):
        super().__init__(message)
        self.status = status
        self.code = code


def unavailable():
    return FlowError(503, "engine_unavailable", "Tower Flow is unavailable. Retry mutations with the same key.")


def invalid(message):
    return FlowError(422, "invalid_request", message)


def strict_json(raw):
    def pairs(entries):
        obj = dict(entries)
        if len(obj) != len(entries):
            raise ValueError("Duplicate JSON property")
        return obj

    def reject_constant(value):
        raise ValueError("Non-finite JSON number")

    return json.loads(raw, object_pairs_hook=pairs, parse_constant=reject_constant)


class FlowHelper:
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.process = None
        self.jobs = None
        self.thread = threading.Thread(target=self._supervise, daemon=True)
        self.thread.start()

    def _binary(self):
        override = os.environ.get("ORDIVYR_TOWER_FLOW_BIN")
        if override:
            binary = Path(override)
            return binary if binary.is_absolute() else None
        backend = Path(__file__).resolve().parents[3]
        names = (backend / "tower-flowd", Path(sys.executable).with_name("tower-flowd"),
                 backend / "target/release/tower-flowd")
        return next((p for p in names if p.is_file()), None)

    @staticmethod
    def _exchange(process, request):
        process.stdin.write(request)
        process.stdin.flush()
        parts = []
        size = 0
        request_id = json.loads(request)["id"]
        while True:
            raw = process.stdout.readline(FRAME + 1)
            if not raw.endswith(b"\n") or len(raw) > FRAME:
                raise ValueError("Invalid helper frame")
            reply = json.loads(raw)
            if reply["id"] != request_id:
                raise ValueError("Mismatched helper response")
            if "part" not in reply:
                return reply["status"], reply["body"]
            parts.append(reply["part"])
            size += len(raw)
            if size > 100 * FRAME:
                raise ValueError("Oversized helper response")
            if not reply["more"]:
                reply = json.loads("".join(parts))
                if reply["id"] != request_id:
                    raise ValueError("Mismatched helper response")
                return reply["status"], reply["body"]

    def _supervise(self):
        delay = 1
        while not self.closed.is_set():
            process = None
            jobs = queue.Queue(maxsize=32)
            try:
                binary = self._binary()
                if binary is None:
                    raise FileNotFoundError("tower-flowd")
                process = subprocess.Popen([str(binary), str(self.root)], stdin=subprocess.PIPE,
                                           stdout=subprocess.PIPE)
                with self.lock:
                    self.process = process
                self._exchange(process, b'{"id":"startup","op":"ping","body":{}}\n')
                with self.lock:
                    self.jobs = jobs
                    self.ready.set()
                delay = 1
                while not self.closed.is_set() and process.poll() is None:
                    try:
                        request, answer, deadline = jobs.get(timeout=0.2)
                    except queue.Empty:
                        continue
                    if time.monotonic() >= deadline:
                        answer.put(None)
                        continue
                    try:
                        answer.put(self._exchange(process, request))
                    except (OSError, ValueError, KeyError):
                        answer.put(None)
                        raise
            except (OSError, ValueError, KeyError) as error:
                self.ready.set()
                if not self.closed.is_set():
                    LOG.debug("Tower Flow helper unavailable: %s", error)
            finally:
                with self.lock:
                    self.jobs = self.process = None
                if process is not None:
                    process.stdin.close()
                    try:
                        process.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                    process.stdout.close()
                while not jobs.empty():
                    jobs.get_nowait()[1].put(None)
            self.closed.wait(delay)
            delay = min(delay * 2, 30)

    def call(self, op, body):
        frame = json.dumps({"id": str(uuid4()), "op": op, "body": body},
                           ensure_ascii=False, allow_nan=False).encode() + b"\n"
        if len(frame) > FRAME:
            raise FlowError(413, "too_large", "Request exceeds the helper frame limit")
        answer = queue.Queue(1)
        self.ready.wait(2)
        deadline = time.monotonic() + 8
        with self.lock:
            jobs = self.jobs
            if jobs is None:
                raise unavailable()
            try:
                jobs.put_nowait((frame, answer, deadline))
            except queue.Full:
                raise unavailable() from None
        try:
            result = answer.get(timeout=8)
        except queue.Empty:
            with self.lock:
                if self.jobs is jobs and self.process:
                    self.process.kill()
            raise unavailable() from None
        if result is None:
            raise unavailable()
        return result

    def close(self):
        self.closed.set()
        self.thread.join(timeout=1)
        with self.lock:
            if self.process and self.process.poll() is None:
                self.process.terminate()
        self.thread.join(timeout=2)


class FlowAPI:
    def __init__(self, tower, registry_ok):
        self.tower = tower
        self.registry_ok = registry_ok
        self.helper = FlowHelper(tower.root) if registry_ok else None
        self.streams = threading.BoundedSemaphore(16)

    def close(self):
        if self.helper:
            self.helper.close()

    def serve(self, handler, method):
        try:
            target = urlsplit(handler.path)
            parts = target.path[len(PREFIX):].split("/")
            if not self.registry_ok:
                raise FlowError(409, "registry_conflict", "Automation requires the local flows room")
            if method == "GET":
                return self._get(handler, parts, parse_qs(target.query, keep_blank_values=True))
            return handler._send(*self._post(handler, parts))
        except FlowError as error:
            return handler._send(error.status, {"code": error.code, "error": str(error)})

    def _post(self, handler, parts):
        key = handler.headers.get("Idempotency-Key", "")
        if not KEY.fullmatch(key):
            raise FlowError(400, "bad_request", "A valid Idempotency-Key is required")
        length = handler.headers.get("Content-Length", "")
        if not re.fullmatch(r"[0-9]{1,10}", length) or handler.headers.get("Transfer-Encoding"):
            raise FlowError(400, "bad_request", "Invalid Content-Length")
        if int(length) > MAX_BODY:
            raise FlowError(413, "too_large", "JSON body exceeds 256 KiB")
        handler.connection.settimeout(10)
        try:
            body = strict_json(handler.rfile.read(int(length)).decode("utf-8"))
            if not isinstance(body, dict):
                raise ValueError("JSON object required")
            # Also rejects escaped lone surrogates and floats that overflow.
            json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        except (ValueError, RecursionError, TimeoutError) as error:
            raise FlowError(400, "bad_request", "Invalid JSON object") from error
        match parts:
            case ["flows"]:
                if (body.keys() != {"definition", "expected_revision"}
                        or type(body["expected_revision"]) is not int
                        or not 0 <= body["expected_revision"] < 2**63 - 1
                        or not isinstance(body["definition"], dict)):
                    raise invalid("Expected definition and a non-negative expected_revision")
                op = "create_flow"
            case ["flows", flow, "trigger"] if FLOOR.fullmatch(flow):
                if (body.keys() != {"trigger_id", "payload"} or not isinstance(body["trigger_id"], str)
                        or not NODE.fullmatch(body["trigger_id"]) or not isinstance(body["payload"], dict)):
                    raise invalid("Expected trigger_id and an object payload")
                body["id"] = flow
                op = "trigger"
            case ["runs", run, "replay", node] if RUN.fullmatch(run) and NODE.fullmatch(node):
                if body.keys() != {"confirm_effects"} or type(body["confirm_effects"]) is not bool:
                    raise invalid("Expected boolean confirm_effects")
                body.update(run_id=run, node_id=node)
                op = "replay"
            case ["bus", "emit"]:
                fields = {"source_floor_id", "target_floor_id", "topic", "version", "payload"}
                if (body.keys() != fields or type(body["version"]) is not int or
                        any(not isinstance(body[name], str) for name in ("source_floor_id", "target_floor_id", "topic"))):
                    raise invalid("Invalid bus event fields")
                floors = {f["id"] for f in self.tower.snapshot()["floors"]}
                if not {body["source_floor_id"], body["target_floor_id"]} <= floors:
                    raise FlowError(404, "not_found", "Unknown bus floor")
                try:
                    validate_flow_event(body)
                except ContractError as error:
                    raise invalid(str(error)) from error
                correlation = hashlib.sha256(f'{body["source_floor_id"]}:{key}'.encode()).hexdigest()
                body = {"event": {**body, "correlation_id": correlation, "hop_depth": 0}}
                op = "emit"
            case _:
                raise FlowError(404, "not_found", "Unknown Tower Flow endpoint")
        return self.helper.call(op, {**body, "key": key})

    def _get(self, handler, parts, query):
        match parts:
            case ["templates"]:
                templates = Path(__file__).with_name("flow_templates.json").read_text(encoding="utf-8")
                return handler._send(200, {"items": json.loads(templates)})
            case ["flows"]:
                return handler._send(*self._list("list_flows", query))
            case ["runs"]:
                return handler._send(*self._list("list_runs", query, "flow_id"))
            case ["bus", "events"]:
                return handler._send(*self._list("list_bus", query, "floor_id"))
            case ["runs", run] if RUN.fullmatch(run):
                status, out = self.helper.call("get_run", {"run_id": run})
                return handler._send(status, out)
            case ["runs", run, "stream"] if RUN.fullmatch(run):
                return self._stream(handler, run)
            case _:
                raise FlowError(404, "not_found", "Unknown Tower Flow endpoint")

    def _list(self, op, query, field=None):
        filter_id = query.get(field, [""])[0]
        if (field and not FLOOR.fullmatch(filter_id)) or any(len(v) != 1 for v in query.values()):
            raise FlowError(400, "bad_request", "Invalid list filter")
        cursor = None
        if "cursor" in query:
            token = query["cursor"][0]
            try:
                if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", token):
                    raise ValueError()
                cursor = strict_json(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
                if op == "list_runs":
                    valid = (isinstance(cursor, list) and len(cursor) == 2 and type(cursor[0]) is int
                             and 0 <= cursor[0] < 2**63 and isinstance(cursor[1], str) and RUN.fullmatch(cursor[1]))
                elif op == "list_bus":
                    valid = type(cursor) is int and 0 < cursor < 2**63
                else:
                    valid = isinstance(cursor, str) and FLOOR.fullmatch(cursor)
                if not valid:
                    raise ValueError()
            except (ValueError, binascii.Error, RecursionError) as error:
                raise FlowError(400, "bad_cursor", "Invalid list cursor") from error
        status, out = self.helper.call(op, {"filter": filter_id, "cursor": cursor})
        if status == 200 and out["next_cursor"] is not None:
            out["next_cursor"] = base64.urlsafe_b64encode(json.dumps(out["next_cursor"]).encode()).decode().rstrip("=")
        return status, out

    def _stream(self, handler, run):
        header = handler.headers.get("Last-Event-ID", "0")
        if not re.fullmatch(r"[0-9]{1,19}", header) or int(header) >= 2**63:
            raise FlowError(400, "bad_cursor", "Invalid Last-Event-ID")
        after = int(header)
        if not self.streams.acquire(blocking=False):
            raise FlowError(503, "stream_limit", "Too many active Flow streams")
        try:
            status, batch = self.helper.call("read_events", {"run_id": run, "after": after})
            if status != 200:
                return handler._send(status, batch)
            handler.connection.settimeout(10)
            handler.close_connection = True
            handler._code = 200
            handler.send_response(200)
            handler.send_header("Content-Type", "text/event-stream")
            handler.send_header("Cache-Control", "no-store")
            handler.send_header("Connection", "close")
            handler.end_headers()
            deadline = time.monotonic() + 60
            heartbeat = time.monotonic() + 15
            while True:
                for seq, kind, value in batch["events"]:
                    handler.wfile.write(f"id: {seq}\nevent: {kind.lower()}\ndata: {json.dumps(value)}\n\n".encode())
                    after = seq
                now = time.monotonic()
                if now >= heartbeat:
                    handler.wfile.write(b": heartbeat\n\n")
                    heartbeat = now + 15
                handler.wfile.flush()
                if (batch["state"] in TERMINAL and len(batch["events"]) < 100) or now >= deadline:
                    break
                if len(batch["events"]) < 100:
                    time.sleep(0.25)
                try:
                    status, batch = self.helper.call("read_events", {"run_id": run, "after": after})
                except FlowError:
                    break
                if status != 200:
                    break
        except (OSError, ConnectionError):
            pass
        finally:
            self.streams.release()
