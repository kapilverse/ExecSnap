"""Checkpoint-friendly HTTP listener with explicit request accounting."""
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import sys
import threading

state = Path(sys.argv[1])
lock = threading.Lock()
count = 0

class Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        global count
        with lock:
            count += 1
            snapshot = count
        state.write_text(json.dumps({"requests": snapshot}), encoding="utf-8")
        body = json.dumps({"requests": snapshot}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_):
        return

ThreadingHTTPServer(("127.0.0.1", int(sys.argv[2])), Handler).serve_forever()
