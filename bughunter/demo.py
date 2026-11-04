"""Buggy demo site server, for trying BugsFinder without a real target.

Serves :mod:`bughunter.demo_site` plus a few synthetic routes that exercise the
link checks: a 500, a redirect chain, a redirect loop and an API error.
"""

from __future__ import annotations

import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

SITE_DIR = Path(__file__).resolve().parent / "demo_site"

REDIRECT_CHAIN = {
    "/chain1": "/chain2",
    "/chain2": "/chain3",
    "/chain3": "/chain4",
    "/chain4": "/index.html",
}


class DemoHandler(SimpleHTTPRequestHandler):
    """Static files plus the scripted error responses."""

    def do_GET(self) -> None:  # noqa: N802 - required by BaseHTTPRequestHandler
        path = self.path.split("?")[0]
        if path == "/boom":
            self._text(500, "Internal Server Error: stock service unavailable")
            return
        if path == "/loop":
            self.send_response(302)
            self.send_header("Location", "/loop")
            self.end_headers()
            return
        if path in REDIRECT_CHAIN:
            self.send_response(302)
            self.send_header("Location", REDIRECT_CHAIN[path])
            self.end_headers()
            return
        if path == "/api/stock":
            self._text(503, '{"error": "inventory down"}')
            return
        if path in ("/blog", "/careers"):
            self._text(404, "Not found - this section was never built")
            return
        super().do_GET()

    def _text(self, status: int, body: str) -> None:
        payload = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, format: str, *args: object) -> None:
        return


class DemoServer:
    """Threaded localhost server with a deterministic shutdown."""

    def __init__(self, host: str = "127.0.0.1", port: int = 8000) -> None:
        handler = partial(DemoHandler, directory=str(SITE_DIR))
        self._server = ThreadingHTTPServer((host, port), handler)
        # port 0 asks the OS for a free one: read it back so ``url`` stays correct
        self.host, self.port = host, self._server.server_address[1]
        self._thread: Optional[threading.Thread] = None

    @property
    def url(self) -> str:
        return f"http://{self.host}:{self.port}/index.html"

    def start(self) -> "DemoServer":
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def stop(self) -> None:
        self._server.shutdown()
        self._server.server_close()
        if self._thread:
            self._thread.join(timeout=5)

    def __enter__(self) -> "DemoServer":
        return self.start()

    def __exit__(self, *exc: object) -> None:
        self.stop()

    def serve_forever(self) -> None:
        """Block and serve until Ctrl+C, then release the port cleanly."""
        try:
            self._server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self._server.server_close()
