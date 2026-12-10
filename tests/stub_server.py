"""A HTTP server that replies with test-selected plans."""

import json
import time
from collections import deque
from collections.abc import Mapping
from contextlib import suppress
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Lock, Thread

CHAT_PATH = "/v1/chat/completions"


@dataclass(frozen=True, slots=True)
class RecordedRequest:
    """One request the stub received"""

    arrival: float
    method: str
    path: str
    headers: Mapping[str, str]
    body: bytes

    @property
    def json_body(self) -> object | None:
        """The body parsed as JSON, or `None` when it is not JSON."""
        try:
            parsed: object = json.loads(self.body)
        except ValueError:
            return None
        return parsed


@dataclass(frozen=True, slots=True)
class ReplyPlan:
    """One canned answer: status, extra headers, body, delay before the status line, drop."""

    status: int = 200
    headers: Mapping[str, str] = field(default_factory=dict)
    body: bytes = b""
    delay: float = 0.0
    drop: bool = False


def success(
    text: str | None = "Analise.", finish_reason: str = "stop", *, delay: float = 0.0
) -> ReplyPlan:
    """200 answer with `text` as the assistant message."""
    payload = {
        "id": "chatcmpl-stub",
        "object": "chat.completion",
        "created": 0,
        "model": "stub-model",
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": text},
                "finish_reason": finish_reason,
            }
        ],
    }
    return ReplyPlan(body=json.dumps(payload).encode(), delay=delay)


def empty_content(content_is_null: bool = True) -> ReplyPlan:
    """A 200 answer whose content is `null` (default) or the empty string."""
    return success(None if content_is_null else "")


def error(
    status: int, headers: Mapping[str, str] | None = None, message: str | None = None
) -> ReplyPlan:
    """An error body with the given status, extra headers and error message."""
    payload = {
        "error": {
            "message": f"stub error {status}" if message is None else message,
            "type": "invalid_request_error",
            "param": None,
            "code": "stub_error",
        }
    }
    return ReplyPlan(status=status, headers=headers or {}, body=json.dumps(payload).encode())


def drop(delay: float = 0.0) -> ReplyPlan:
    """An answer cut off mid-body by closing the connection before the body ends."""
    return ReplyPlan(body=success().body, delay=delay, drop=True)


class _StubHTTPServer(ThreadingHTTPServer):
    stub: "StubServer"


class _Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def do_GET(self) -> None:
        self._answer()

    def do_POST(self) -> None:
        self._answer()

    def do_PUT(self) -> None:
        self._answer()

    def do_PATCH(self) -> None:
        self._answer()

    def do_DELETE(self) -> None:
        self._answer()

    def log_message(self, format: str, *args: object) -> None:
        pass

    def _answer(self) -> None:
        # The client gave up (read timeout, drop).
        with suppress(ConnectionError):
            self._answer_recorded()

    def _answer_recorded(self) -> None:
        server = self.server
        assert isinstance(server, _StubHTTPServer)
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        server.stub._record(
            RecordedRequest(
                arrival=time.monotonic(),
                method=self.command,
                path=self.path,
                headers={name.lower(): value for name, value in self.headers.items()},
                body=body,
            )
        )
        if self.command != "POST" or self.path != CHAT_PATH:
            self._write(ReplyPlan(status=404, body=b'{"error": {"message": "not found"}}'))
            return
        plan = server.stub._take_plan()
        if plan.delay:
            time.sleep(plan.delay)
        if plan.drop:
            self._write_dropped(plan)
            return
        self._write(plan)

    def _write(self, plan: ReplyPlan) -> None:
        self.send_response(plan.status)
        for name, value in plan.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(plan.body)))
        self.end_headers()
        self.wfile.write(plan.body)

    def _write_dropped(self, plan: ReplyPlan) -> None:
        self.send_response(plan.status)
        for name, value in plan.headers.items():
            self.send_header(name, value)
        self.send_header("Content-Type", "application/json")
        # More bytes than are sent, so an empty body still cannot look like a valid answer.
        self.send_header("Content-Length", str(max(len(plan.body), 2)))
        self.end_headers()
        self.wfile.write(plan.body[: len(plan.body) // 2])
        self.wfile.flush()
        self.close_connection = True


class StubServer:
    """A fake LLM endpoint: a FIFO of reply plans plus the requests it received."""

    def __init__(self) -> None:
        self._plans: deque[ReplyPlan] = deque()
        self._requests: list[RecordedRequest] = []
        self._lock = Lock()
        self._thread: Thread | None = None
        self._httpd = _StubHTTPServer(("127.0.0.1", 0), _Handler)
        self._httpd.stub = self
        self._base_url = f"http://127.0.0.1:{self._httpd.server_port}/v1"

    @property
    def base_url(self) -> str:
        """The `.../v1` URL to give to a client."""
        return self._base_url

    @property
    def requests(self) -> list[RecordedRequest]:
        """A copy of the requests received so far, in arrival order."""
        with self._lock:
            return list(self._requests)

    def enqueue(self, *plans: ReplyPlan) -> None:
        """Queue plans to answer the next calls in order."""
        with self._lock:
            self._plans.extend(plans)

    def start(self) -> None:
        """Serve in a daemon thread."""
        self._thread = Thread(
            target=self._httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        self._thread.start()

    def shutdown(self) -> None:
        """Stop accepting requests; `server_close` and `join` must follow."""
        self._httpd.shutdown()

    def server_close(self) -> None:
        """Close the listening socket."""
        self._httpd.server_close()

    def join(self, timeout: float = 5.0) -> None:
        """Wait for the serving thread to end."""
        if self._thread is not None:
            self._thread.join(timeout)

    def _record(self, request: RecordedRequest) -> None:
        with self._lock:
            self._requests.append(request)

    def _take_plan(self) -> ReplyPlan:
        with self._lock:
            if self._plans:
                return self._plans.popleft()
        return _DEFAULT_PLAN


_DEFAULT_PLAN = success()
