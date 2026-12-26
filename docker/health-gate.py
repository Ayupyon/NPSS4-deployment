#!/usr/bin/env python3
"""Expose health only for the token observed before this game process started."""

import http.server
import os
import pathlib
import urllib.error
import urllib.request

TOKEN = pathlib.Path("/runtime/restart.token")
START_TOKEN = os.environ["NPPS4_START_TOKEN"].encode("utf-8")


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path not in ("/event-health", "/ready"):
            self.send_error(404)
            return
        try:
            if TOKEN.read_bytes().rstrip(b"\n") != START_TOKEN:
                raise ValueError("The game has not started with this token")
            # During Apply the game deliberately gates every route except
            # event-health; checking server_info there would deadlock Apply.
            if self.path == "/ready":
                with urllib.request.urlopen("http://127.0.0.1:51376/server_info.json", timeout=2) as ready:
                    if ready.status != 200:
                        raise ValueError("Game server is not ready")
                    ready.read(65536)
            with urllib.request.urlopen("http://127.0.0.1:51376/event-health", timeout=2) as response:
                body = response.read(65536)
                status = response.status
            if TOKEN.read_bytes().rstrip(b"\n") != START_TOKEN or status != 200:
                raise ValueError("Game readiness changed")
        except (OSError, ValueError, urllib.error.URLError):
            self.send_error(503)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        pass


if __name__ == "__main__":
    http.server.ThreadingHTTPServer(("0.0.0.0", 51378), Handler).serve_forever()
