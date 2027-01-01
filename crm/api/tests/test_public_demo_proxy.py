"""``crm/public-demo/Caddyfile`` in a real Caddy, beside another site of the same server.

Without the program ``caddy`` only the text is checked.
"""

from __future__ import annotations

import os
import re
import shutil
import socket
import subprocess
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

CADDYFILE = Path(__file__).resolve().parents[2] / "public-demo" / "Caddyfile"
CADDY = shutil.which("caddy")
needs_caddy = pytest.mark.skipif(CADDY is None, reason="no caddy on this machine")
# The stand-in of the API ends a slow request after this long, the real one after
# ``public_gate.REQUEST_S``.
API_S = 1.5


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _env(home: Path) -> dict[str, str]:
    """Caddy keeps its files in the folder of the test."""
    return {**os.environ, "HOME": str(home), "XDG_DATA_HOME": str(home), "XDG_CONFIG_HOME": str(home)}


class _Api:
    """Answers 200 to a complete request and 503 to one that is not complete after ``API_S``."""

    def __init__(self) -> None:
        self.server = socket.create_server(("127.0.0.1", 0))
        self.port = int(self.server.getsockname()[1])
        self.came = threading.Event()
        threading.Thread(target=self._accept, daemon=True).start()

    def _accept(self) -> None:
        while True:
            try:
                peer, _ = self.server.accept()
            except OSError:
                return
            threading.Thread(target=self._answer, args=(peer,), daemon=True).start()

    def _answer(self, peer: socket.socket) -> None:
        with peer:
            got, status, ends = b"", b"503 Service Unavailable", time.monotonic() + API_S
            while (left := ends - time.monotonic()) > 0:
                peer.settimeout(left)
                try:
                    part = peer.recv(65536)
                except TimeoutError:
                    break
                except OSError:
                    return
                if not part:
                    return
                self.came.set()
                got += part
                head, end, body = got.partition(b"\r\n\r\n")
                length = re.search(rb"(?i)content-length: (\d+)", head)
                if end and b"chunked" not in head and len(body) >= (int(length[1]) if length else 0):
                    status = b"200 OK"
                    break
            peer.sendall(b"HTTP/1.1 " + status + b"\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok")


def _start(folder: Path, api: _Api) -> tuple[subprocess.Popen[bytes], int, int] | None:
    """Caddy with the demo and a neighbour in front of the API, and their ports; None when it ended
    at once: another test took a port first. Only the addresses of the site and of the API differ
    from the file, and there is no TLS."""
    demo, neighbour = _free_port(), _free_port()
    text = CADDYFILE.read_text()
    for old, new in (("crm-demo.edgelab.space {", f"http://127.0.0.1:{demo} {{"),
                     ("127.0.0.1:8622", f"127.0.0.1:{api.port}")):
        assert text.count(old) == 1
        text = text.replace(old, new)
    options = "\tadmin off\n\tauto_https off\n"
    if re.search(r"(?m)^\{\n", text):
        text = re.sub(r"(?m)^\{\n", "{\n" + options, text, count=1)
    else:
        text = "{\n" + options + "}\n" + text
    config = folder / "Caddyfile"
    config.write_text(f"{text}\nhttp://127.0.0.1:{neighbour} {{\n\treverse_proxy 127.0.0.1:{api.port}\n}}\n")
    with (folder / "log").open("w") as log:
        process = subprocess.Popen([str(CADDY), "run", "--config", str(config), "--adapter", "caddyfile"],
                                   stdout=log, stderr=log, env=_env(folder))
    for _ in range(600):
        if process.poll() is not None:
            return None
        if "serving initial configuration" in (folder / "log").read_text():
            return process, demo, neighbour
        time.sleep(0.05)
    process.kill()
    process.wait(timeout=10)
    return None


@pytest.fixture
def proxy(tmp_path: Path) -> Iterator[tuple[int, int, _Api]]:
    """The ports of the demo and of a neighbour in one Caddy, and the API behind both."""
    api = _Api()
    started = _start(tmp_path, api) or _start(tmp_path, api) or _start(tmp_path, api)
    if started is None:
        pytest.fail("caddy did not start:\n" + (tmp_path / "log").read_text()[-2000:])
    process, demo, neighbour = started
    try:
        yield demo, neighbour, api
    finally:
        process.kill()
        process.wait(timeout=10)
        api.server.close()


def _talk(port: int, head: str, piece: bytes, wait_s: float, *, again: bool = True) -> tuple[bytes, bool]:
    """Send a head, then ``piece`` (``again``: every 0.1 s). Returns the answer and whether the
    connection was closed by the other side."""
    got, ends = b"", time.monotonic() + wait_s
    with socket.create_connection(("127.0.0.1", port)) as peer:
        peer.sendall(f"{head}\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
        if not again:
            peer.sendall(piece)
        peer.settimeout(0.1)
        while time.monotonic() < ends:
            try:
                if again and piece:
                    peer.sendall(piece)
                part = peer.recv(65536)
            except TimeoutError:
                continue
            except OSError:
                return got, True
            if not part:
                return got, True
            got += part
    return got, False


def test_the_proxy_keeps_no_bodies_and_sets_nothing_for_other_sites() -> None:
    lines = [line.strip() for line in CADDYFILE.read_text().splitlines()]
    text = "\n".join(line for line in lines if line and not line.startswith("#"))
    assert "request_buffers" not in text
    assert text.startswith("crm-demo.edgelab.space {")  # no options of the whole server before it
    assert re.search(r"request_body \{\nmax_size \d+KB\n\}", text)


@needs_caddy
@pytest.mark.parametrize(("head", "piece"), [
    ("POST /x HTTP/1.1\r\nContent-Length: 5000", b"a"),
    ("GET /x HTTP/1.1\r\nContent-Length: 5000", b"a"),
    ("POST /x HTTP/1.1\r\nTransfer-Encoding: chunked", b"1\r\na\r\n"),
], ids=["post", "get", "chunked"])
def test_a_slow_body_goes_to_the_deadline_of_the_api(proxy: tuple[int, int, _Api], head: str, piece: bytes) -> None:
    """It is not kept in the proxy, and the refusal comes while the body is still on its way."""
    demo, _, api = proxy
    answer, _ = _talk(demo, head, piece, API_S + 3)
    assert api.came.is_set()
    assert answer.startswith(b"HTTP/1.1 503")


@needs_caddy
def test_a_big_body_is_refused_here_only(proxy: tuple[int, int, _Api]) -> None:
    demo, neighbour, _ = proxy
    head, body = "POST /x HTTP/1.1\r\nContent-Length: 100000", b"a" * 100000
    assert _talk(demo, head, body, 1, again=False)[0].startswith(b"HTTP/1.1 413")
    assert _talk(neighbour, head, body, 1, again=False)[0].startswith(b"HTTP/1.1 200")


@needs_caddy
def test_a_page_keeps_its_connection(proxy: tuple[int, int, _Api]) -> None:
    answer, closed = _talk(proxy[0], "GET /x HTTP/1.1", b"", 0.5)
    assert answer.startswith(b"HTTP/1.1 200") and not closed


@needs_caddy
def test_the_file_is_valid_as_it_is(tmp_path: Path) -> None:
    done = subprocess.run([str(CADDY), "validate", "--config", str(CADDYFILE), "--adapter", "caddyfile"],
                          capture_output=True, text=True, env=_env(tmp_path))
    assert done.returncode == 0, done.stderr[-2000:]
    assert "not formatted" not in done.stderr
