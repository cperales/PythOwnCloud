"""
Downloads must stop reading the file once the client disconnects (issue #27).

The ASGI driver below mimics uvicorn 0.34 (ASGI spec 2.3): after the client
goes away, ``receive()`` returns ``http.disconnect`` and ``send()`` silently
drops every message instead of raising. Without a guard, ``FileResponse``
keeps reading the whole file into that void.
"""

import base64
import os
import socket
import threading
import time
from pathlib import Path
from urllib.parse import urlsplit

import anyio
import pytest
import uvicorn
from fastapi.testclient import TestClient

from pythowncloud.config import settings
from pythowncloud.passwords import hash_password
from pythowncloud.responses import DisconnectAwareFileResponse
from test_s3_uploads import S3_ACCESS_KEY, S3_SECRET_KEY, _sign

API_KEY = "disconnect-test-key"
DAV_PASSWORD = "disconnect-test-pass"
FILE_SIZE = 20 * 1024 * 1024
CHUNK = 64 * 1024
# A guarded response sends the headers plus at most a couple of chunks.
MAX_BODY_AFTER_DISCONNECT = 4 * CHUNK

HAS_PROC = Path("/proc/self/fd").is_dir()


@pytest.fixture(scope="module")
def storage(tmp_path_factory):
    path = tmp_path_factory.mktemp("disconnect")
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(settings, "storage_path", str(path))
        mp.setattr(settings, "api_key", API_KEY)
        mp.setattr(settings, "login_password_hash", hash_password(DAV_PASSWORD))
        mp.setattr(settings, "s3_access_key", S3_ACCESS_KEY)
        mp.setattr(settings, "s3_secret_key", S3_SECRET_KEY)
        yield path


@pytest.fixture(scope="module")
def big_file(storage):
    """A 20 MB file of random bytes at the storage root."""
    target = storage / "big.bin"
    with target.open("wb") as f:
        for _ in range(FILE_SIZE // (1024 * 1024)):
            f.write(os.urandom(1024 * 1024))
    return target


@pytest.fixture(scope="module")
def app(storage):
    import pythowncloud.main as main
    return main.app


def _open_handles(path: Path) -> int:
    """How many fds of this process point at ``path``."""
    real = str(path.resolve())
    count = 0
    for fd in os.listdir("/proc/self/fd"):
        try:
            if os.readlink(f"/proc/self/fd/{fd}") == real:
                count += 1
        except OSError:
            continue
    return count


def _auth_request(route: str, extra_headers: dict | None = None) -> tuple[str, str, dict]:
    """(path, query string, headers) for GET big.bin through one of the three routes."""
    headers = dict(extra_headers or {})
    if route == "files":
        return "/files/big.bin", "", {**headers, "X-API-Key": API_KEY}
    if route == "dav":
        creds = base64.b64encode(f"admin:{DAV_PASSWORD}".encode()).decode()
        return "/dav/big.bin", "", {**headers, "Authorization": f"Basic {creds}"}
    if route == "s3":
        url, signed = _sign("GET", "/storage/big.bin")
        parts = urlsplit(url)
        return parts.path, parts.query, {**headers, **signed}
    raise ValueError(route)


def _scope(path: str, query: str, headers: dict) -> dict:
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "query_string": query.encode(),
        "headers": [(b"host", b"testserver")]
        + [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }


async def _run_and_disconnect(asgi_app, scope) -> dict:
    """
    Drive one request like uvicorn 0.34 would, with a client that drops the
    connection right after the first body chunk. Returns what was sent.
    """
    gone = anyio.Event()
    request_sent = False
    sent = {"status": None, "headers": {}, "body_bytes": 0, "body_messages": 0}

    async def receive():
        nonlocal request_sent
        if not request_sent:
            request_sent = True
            return {"type": "http.request", "body": b"", "more_body": False}
        await gone.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        if gone.is_set():
            return  # uvicorn 0.34: send() after a disconnect is a silent no-op
        if message["type"] == "http.response.start":
            sent["status"] = message["status"]
            sent["headers"] = {k.decode(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            sent["body_bytes"] += len(message.get("body", b""))
            sent["body_messages"] += 1
            gone.set()  # the client hangs up after the first chunk
        await anyio.sleep(0)

    # Count the bytes the app tries to push after the hang-up too.
    pushed = {"bytes": 0}

    async def counting_send(message):
        if message["type"] == "http.response.body":
            pushed["bytes"] += len(message.get("body", b""))
        await send(message)

    with anyio.fail_after(5):
        await asgi_app(scope, receive, counting_send)
    sent["pushed_bytes"] = pushed["bytes"]
    return sent


def _assert_stopped(result: dict, big_file: Path, expected_status: int) -> None:
    assert result["status"] == expected_status
    assert result["pushed_bytes"] <= MAX_BODY_AFTER_DISCONNECT, (
        f"kept reading after disconnect: pushed {result['pushed_bytes']} bytes of {FILE_SIZE}"
    )
    if HAS_PROC:
        assert _open_handles(big_file) == 0, "file handle left open after disconnect"


# ─── Unit: the response class on its own ──────────────────────────────────────


class TestResponseClass:
    def test_stops_after_disconnect(self, big_file):
        response = DisconnectAwareFileResponse(big_file)
        result = anyio.run(_run_and_disconnect, response, _scope("/x", "", {}))
        _assert_stopped(result, big_file, 200)

    def test_stops_after_disconnect_on_range(self, big_file):
        response = DisconnectAwareFileResponse(big_file)
        scope = _scope("/x", "", {"Range": "bytes=1000-"})
        result = anyio.run(_run_and_disconnect, response, scope)
        _assert_stopped(result, big_file, 206)

    def test_full_read_sends_whole_file(self, big_file):
        """A client that stays connected still gets every byte."""
        response = DisconnectAwareFileResponse(big_file)
        received = bytearray()
        done = anyio.Event()

        async def receive():
            if not hasattr(receive, "called"):
                receive.called = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await done.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.body":
                received.extend(message.get("body", b""))
                if not message.get("more_body", False):
                    done.set()

        async def main():
            with anyio.fail_after(30):
                await response(_scope("/x", "", {}), receive, send)

        anyio.run(main)
        assert len(received) == FILE_SIZE
        assert bytes(received[:CHUNK]) == big_file.read_bytes()[:CHUNK]
        if HAS_PROC:
            assert _open_handles(big_file) == 0


# ─── Every download route, through the full app and its middleware ────────────


@pytest.mark.parametrize("route", ["files", "dav", "s3"])
@pytest.mark.parametrize(
    "range_header, expected_status",
    [(None, 200), ("bytes=1000-", 206)],
    ids=["full", "range"],
)
def test_route_stops_reading_after_disconnect(app, big_file, route, range_header, expected_status):
    extra = {"Range": range_header} if range_header else {}
    path, query, headers = _auth_request(route, extra)
    result = anyio.run(_run_and_disconnect, app, _scope(path, query, headers))
    _assert_stopped(result, big_file, expected_status)


# ─── Full reads still work (regression) ───────────────────────────────────────


@pytest.mark.parametrize("route", ["files", "dav"])
def test_full_download_has_whole_body(app, big_file, route):
    path, _query, headers = _auth_request(route)
    resp = TestClient(app).get(path, headers=headers)
    assert resp.status_code == 200
    assert resp.headers["content-length"] == str(FILE_SIZE)
    assert resp.content == big_file.read_bytes()


@pytest.mark.parametrize("route", ["files", "dav"])
def test_range_download_has_the_slice(app, big_file, route):
    path, _query, headers = _auth_request(route, {"Range": "bytes=1000-1999"})
    resp = TestClient(app).get(path, headers=headers)
    assert resp.status_code == 206
    assert resp.headers["content-range"] == f"bytes 1000-1999/{FILE_SIZE}"
    assert resp.content == big_file.read_bytes()[1000:2000]


# ─── End to end: a real uvicorn server and a client that hangs up ─────────────


def _bytes_read() -> int:
    """Bytes this process has read through read()-like syscalls, all threads included."""
    for line in Path("/proc/self/io").read_text().splitlines():
        if line.startswith("rchar:"):
            return int(line.split()[1])
    raise RuntimeError("no rchar in /proc/self/io")


@pytest.mark.skipif(
    not Path("/proc/self/io").exists(), reason="needs /proc to inspect reads and open files"
)
def test_real_uvicorn_stops_reading_after_client_hangs_up(app, big_file):
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    config = uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False)
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    try:
        deadline = time.monotonic() + 5
        while not server.started:
            assert time.monotonic() < deadline, "uvicorn did not start"
            time.sleep(0.01)

        # A tiny receive window makes the server hit flow control at once,
        # like a slow phone on mobile data.
        client = socket.socket()
        client.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
        client.connect(("127.0.0.1", port))
        read_before = _bytes_read()
        client.sendall(
            b"GET /files/big.bin HTTP/1.1\r\nHost: test\r\n"
            + f"X-API-Key: {API_KEY}\r\n\r\n".encode()
        )
        assert client.recv(4096).startswith(b"HTTP/1.1 200")

        # Wait until the server is mid-transfer with the file open, then hang up.
        deadline = time.monotonic() + 5
        while _open_handles(big_file) == 0:
            assert time.monotonic() < deadline, "server never opened the file"
            time.sleep(0.01)
        client.close()

        deadline = time.monotonic() + 10
        while _open_handles(big_file) > 0:
            assert time.monotonic() < deadline, "file still open 10 s after the client hung up"
            time.sleep(0.01)

        # Unguarded, the server reads all 20 MB into the dead connection.
        read = _bytes_read() - read_before
        assert read < FILE_SIZE // 4, f"read {read} bytes of {FILE_SIZE} for an aborted download"
    finally:
        server.should_exit = True
        thread.join(timeout=5)
