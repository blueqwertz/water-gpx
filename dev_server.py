#!/usr/bin/env python3
"""
Lokaler Entwicklungsserver - bildet nach, was Vercel macht:
  /            -> public/index.html
  /api/process -> api/process.py

    python dev_server.py            # http://localhost:8000
    python dev_server.py --port 3000

Fuer das Deployment ist er nicht noetig (und wird auch nicht mitdeployt).
"""

from __future__ import annotations

import argparse
import os
import sys
from http.server import HTTPServer, SimpleHTTPRequestHandler

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(ROOT, "api"))

import process as api_process  # noqa: E402


class Handler(api_process.handler, SimpleHTTPRequestHandler):
    """API-Handler fuer /api/process, sonst statische Dateien aus public/."""

    def __init__(self, *a, **kw):
        super().__init__(*a, directory=os.path.join(ROOT, "public"), **kw)

    def _is_api(self) -> bool:
        return self.path.split("?")[0] == "/api/process"

    def do_GET(self):  # noqa: N802
        if self._is_api():
            api_process.handler.do_GET(self)
        else:
            SimpleHTTPRequestHandler.do_GET(self)

    def do_POST(self):  # noqa: N802
        if self._is_api():
            api_process.handler.do_POST(self)
        else:
            self.send_error(404)

    def log_message(self, fmt, *args):  # noqa: A002
        sys.stderr.write("%s %s\n" % (self.command, self.path))


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8000)
    ap.add_argument("--host", default="127.0.0.1")
    args = ap.parse_args()
    print(f"http://{args.host}:{args.port}  (Strg+C beendet)")
    HTTPServer((args.host, args.port), Handler).serve_forever()


if __name__ == "__main__":
    main()
