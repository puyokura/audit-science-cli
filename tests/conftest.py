from __future__ import annotations

import json
import threading
import time
import urllib.parse
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, cast

import pytest

from audit_science import config, db
from audit_science.rpc import RpcClient
from audit_science.sync import sync_index

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures"
SRC_DIR = Path(__file__).resolve().parents[1] / "src"

Response = tuple[int, dict[str, str], bytes]


class ScriptedServer(ThreadingHTTPServer):
    """Local HTTP server with scripted per-path responses for offline tests."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), ScriptedHandler)
        self.routes: dict[str, list[Response]] = {}
        self.recorded: list[tuple[str, float]] = []
        self.lock = threading.Lock()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{int(self.server_address[1])}"

    @property
    def requests(self) -> list[tuple[str, float]]:
        with self.lock:
            return list(self.recorded)

    def add_route(
        self,
        path: str,
        body: dict[str, Any] | str | bytes,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ) -> None:
        if isinstance(body, bytes):
            data = body
        elif isinstance(body, str):
            data = body.encode("utf-8")
        else:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        with self.lock:
            self.routes.setdefault(path, []).append((status, headers or {}, data))

    def clear_routes(self) -> None:
        with self.lock:
            self.routes.clear()
            self.recorded.clear()


class ScriptedHandler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:  # noqa: N802
        server = cast(ScriptedServer, self.server)
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        with server.lock:
            server.recorded.append((self.path, time.monotonic()))
            queue = server.routes.get(path)
            if not queue:
                status = 404
                headers: dict[str, str] = {}
                body = b'{"error":"not found"}'
            elif len(queue) > 1:
                status, headers, body = queue.pop(0)
            else:
                status, headers, body = queue[0]
        if status == 0:
            self.close_connection = True
            return
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, format: str, *args: Any) -> None:
        return


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES_DIR


@pytest.fixture
def fixture_json() -> Callable[[str], Any]:
    def _load(name: str) -> Any:
        return json.loads((FIXTURES_DIR / name).read_text(encoding="utf-8"))

    return _load


@pytest.fixture
def audit_server() -> Iterator[ScriptedServer]:
    server = ScriptedServer()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def fast_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(config, "MIN_REQUEST_INTERVAL_SEC", 0.0)
    monkeypatch.setattr(config, "RETRY_BACKOFF_SECONDS", (0.0, 0.0, 0.0))


@pytest.fixture
def db_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    db_path = tmp_path / "index.db"
    monkeypatch.setenv("AUDIT_SCIENCE_DB_PATH", str(db_path))
    return db_path


@pytest.fixture
def synced_index(
    db_env: Path,
    audit_server: ScriptedServer,
    fixture_json: Callable[[str], Any],
    fast_config: None,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    monkeypatch.setenv("AUDIT_SCIENCE_BASE_URL", audit_server.base_url)
    audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page1.json"))
    audit_server.add_route("/rpc/findings.list", fixture_json("findings_list_page2.json"))
    conn = db.open_db(db_env)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        sync_index(conn, client=client, progress=lambda message: None)
    finally:
        conn.close()
    return db_env


@pytest.fixture
def tombstoned_index(
    synced_index: Path,
    audit_server: ScriptedServer,
    fixture_json: Callable[[str], Any],
) -> Path:
    page1 = fixture_json("findings_list_page1.json")
    page2 = fixture_json("findings_list_page2.json")
    kept = page1["items"] + [item for item in page2["items"] if item["id"] == 9116]
    page = {
        "items": kept,
        "total": 3,
        "page": 1,
        "page_size": 100,
        "total_pages": 1,
    }
    audit_server.clear_routes()
    audit_server.add_route("/rpc/stats.overview", fixture_json("stats_overview.json"))
    audit_server.add_route("/rpc/findings.list", page)
    conn = db.open_db(synced_index)
    assert conn is not None
    try:
        client = RpcClient(conn, base_url=audit_server.base_url)
        sync_index(conn, client=client, force=True, progress=lambda message: None)
    finally:
        conn.close()
    return synced_index
