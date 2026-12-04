"""Serve ``monitor-ui`` locally and sync its in-memory catalog with ``?api=...``.

Reads the static ``monitor-ui`` directory strictly read-only (never modifies the frontend repo).
When opened with ``?api=http://127.0.0.1:8000/demo/OUTLIER`` (or any live/demo API base), it
injects a small synchronous catalog-sync snippet after ``js/config.js`` so ``App.feedById``,
``App.featureByKey``, and ``App.CONFIG.gridDeg`` match the backend's ``/api/catalog`` (e.g.
weekly Tuesday slots and 0.5-degree grid for synthetic fixtures, or hourly/daily for live data).

Usage::

    python3 scripts/ops/serve_monitor_ui.py --ui-dir ../G7-QLDL/BTL/monitor-ui --port 8765
"""

from __future__ import annotations

import argparse
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

_SYNC_SNIPPET = """<script>
(function () {
  var api = new URLSearchParams(location.search).get("api");
  if (!api || !window.App || !App.feedById) return;
  try {
    var xhr = new XMLHttpRequest();
    xhr.open("GET", api.replace(/\\/$/, "") + "/api/catalog", false);
    xhr.send();
    if (xhr.status !== 200) return;
    var cat = JSON.parse(xhr.responseText);
    if (cat && cat.synthetic) {
      App.CONFIG.simStart = Date.UTC(2023, 0, 3);
      App.CONFIG.datasetStart = Date.UTC(2023, 0, 3);
      App.CONFIG.datasetEnd = Date.UTC(2023, 11, 26);
      App.CONFIG.gridDeg = 0.5;
    }
    (cat.datasets || []).forEach(function (d) {
      (d.feeds || []).forEach(function (meta) {
        var feed = App.feedById[meta.id];
        if (!feed) return;
        ["name", "cadence", "weekday", "atHour", "latencyMin", "slaMin", "unitRows"].forEach(
          function (k) {
            if (meta[k] !== undefined) feed[k] = meta[k];
          }
        );
        (meta.features || []).forEach(function (fmeta) {
          var ft = App.featureByKey && App.featureByKey[meta.id + "." + fmeta.id];
          if (!ft) return;
          ["label", "unit", "range"].forEach(function (k) {
            if (fmeta[k] !== undefined) ft[k] = fmeta[k];
          });
        });
      });
    });
  } catch (_) {}
})();
</script>"""


class MonitorUIHandler(SimpleHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        clean_path = self.path.split("?", 1)[0]
        if clean_path in ("/", "/index.html"):
            index_file = Path(self.directory) / "index.html"
            if not index_file.is_file():
                self.send_error(404, "index.html not found")
                return
            html = index_file.read_text(encoding="utf-8")
            marker = '<script src="js/config.js"></script>'
            if marker in html:
                html = html.replace(marker, marker + _SYNC_SNIPPET, 1)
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
    args = parser.parse_args(argv)

    ui_dir = Path(args.ui_dir).resolve()
    if not (ui_dir / "index.html").is_file():
        raise SystemExit(f"index.html not found under {ui_dir}")

    class BoundHandler(MonitorUIHandler):
        def __init__(self, *h_args, **h_kwargs):
            super().__init__(*h_args, directory=str(ui_dir), **h_kwargs)

    server = ThreadingHTTPServer((args.host, args.port), BoundHandler)
    print(f"Serving monitor-ui from {ui_dir} on http://{args.host}:{args.port}")
    print(f"  Demo Outlier: http://{args.host}:{args.port}/?api=http://127.0.0.1:8000/demo/OUTLIER")
    print(f"  Demo All:     http://{args.host}:{args.port}/?api=http://127.0.0.1:8000/demo/ALL")
    print(f"  Live Data:    http://{args.host}:{args.port}/?api=http://127.0.0.1:8000")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
