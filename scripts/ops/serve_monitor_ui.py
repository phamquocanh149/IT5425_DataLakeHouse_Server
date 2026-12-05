"""Serve ``monitor-ui`` locally (single API-only build, no mock mode).

Reads the static ``monitor-ui`` directory strictly read-only. Passes ``--api`` (default
``http://127.0.0.1:8000``) via ``window.__CLIMATE_DEFAULT_API`` so opening
``http://127.0.0.1:8765`` connects directly to the backend ``/api/*`` server.

Usage::

    python3 scripts/ops/serve_monitor_ui.py --ui-dir ../G7-QLDL/BTL/monitor-ui --port 8765
"""

from __future__ import annotations

import argparse
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

DEFAULT_API_URL = "http://127.0.0.1:8000"


def inject_html(html: str, default_api: str = DEFAULT_API_URL) -> str:
    """Inject ``window.__CLIMATE_DEFAULT_API`` before ``js/api.js`` in memory."""
    if not default_api:
        return html
    snippet = f"<script>window.__CLIMATE_DEFAULT_API = {json.dumps(default_api)};</script>\n"
    marker = '<script src="js/config.js"></script>'
    if marker in html:
        return html.replace(marker, snippet + marker, 1)
    return html


class MonitorUIHandler(SimpleHTTPRequestHandler):
    default_api: str = DEFAULT_API_URL

    def do_GET(self):  # noqa: N802
        clean_path = self.path.split("?", 1)[0]
        if clean_path in ("/", "/index.html"):
            index_file = Path(self.directory) / "index.html"
            if not index_file.is_file():
                self.send_error(404, "index.html not found")
                return
            html = inject_html(index_file.read_text(encoding="utf-8"), self.default_api)
            payload = html.encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)
            return
        super().do_GET()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ui-dir", default="../G7-QLDL/BTL/monitor-ui")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--api",
        default=DEFAULT_API_URL,
        help="Backend API base URL (default: http://127.0.0.1:8000).",
    )
    args = parser.parse_args(argv)

    ui_dir = Path(args.ui_dir).resolve()
    if not (ui_dir / "index.html").is_file():
        raise SystemExit(f"index.html not found under {ui_dir}")

    default_api = (args.api or DEFAULT_API_URL).strip().rstrip("/")

    class BoundHandler(MonitorUIHandler):
        def __init__(self, *h_args, **h_kwargs):
            self.default_api = default_api
            super().__init__(*h_args, directory=str(ui_dir), **h_kwargs)

    server = ThreadingHTTPServer((args.host, args.port), BoundHandler)
    print(f"Serving monitor-ui from {ui_dir} on http://{args.host}:{args.port}")
    print(f"  Dashboard: http://{args.host}:{args.port}  (API -> {default_api})")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
