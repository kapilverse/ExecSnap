"""Authenticated coordinator HTTP service and client."""
import argparse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from http import HTTPStatus
import json
import logging
import os
from pathlib import Path
import secrets
import sqlite3
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import Request, build_opener, HTTPRedirectHandler

from coordination import Coordinator, Conflict, Unauthorized, name
from execsnap_service import load_token
from migration_bundle import _pairs

MAX_BODY = 256 * 1024


class APIError(RuntimeError):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, target):
        return None


class Client:
    def __init__(self, url, token, *, timeout=5):
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname or parts.username
                or parts.password or parts.query or parts.fragment or parts.path not in ("", "/")):
            raise ValueError("coordinator URL must be an HTTP(S) origin")
        if parts.scheme == "http" and parts.hostname not in ("localhost", "127.0.0.1", "::1"):
            raise ValueError("use HTTPS or an SSH tunnel for a remote coordinator")
        self.url, self.token, self.timeout = url.rstrip("/"), token, timeout
        self.opener = build_opener(NoRedirect())

    def request(self, method, path, body=None):
        payload = json.dumps(body, allow_nan=False).encode() if body is not None else None
        request = Request(self.url + path, data=payload, method=method,
                          headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"})
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                data = response.read(4 * 1024 * 1024 + 1)
                if len(data) > 4 * 1024 * 1024:
                    raise RuntimeError("coordinator response exceeds size limit")
                return json.loads(data)
        except HTTPError as exc:
            data = exc.read(MAX_BODY)
            try:
                message = json.loads(data).get("error", str(exc))
            except (ValueError, AttributeError):
                message = str(exc)
            raise APIError(exc.code, message) from exc


def reject_constant(value):
    raise ValueError("nonfinite JSON number")


def make_handler(coordinator, admin_token):
    class Handler(BaseHTTPRequestHandler):
        server_version = "ExecSnapCoordinator/1"

        def setup(self):
            super().setup()
            self.connection.settimeout(10)

        def log_message(self, template, *args):
            logging.info("coordinator_request %s", template % args)

        def send(self, status, value):
            payload = json.dumps(value, allow_nan=False).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(payload)))
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            self.wfile.write(payload)

        def body(self):
            if self.headers.get("Transfer-Encoding"):
                raise ValueError("chunked requests are unsupported")
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= MAX_BODY:
                raise ValueError("invalid request body length")
            value = json.loads(self.rfile.read(length), object_pairs_hook=_pairs,
                               parse_constant=reject_constant)
            if not isinstance(value, dict):
                raise ValueError("request must be a JSON object")
            return value

        def route(self, method):
            parts = self.path.split("/")
            supplied = self.headers.get("Authorization", "")
            if not supplied.startswith("Bearer "):
                raise Unauthorized("authentication required")
            token = supplied[7:]
            if len(parts) == 5 and parts[1:3] == ["v1", "nodes"] and parts[4] in ("heartbeat", "jobs"):
                node = name(parts[3])
                coordinator.authenticate(node, token)
                if method == "POST" and parts[4] == "heartbeat":
                    return coordinator.heartbeat(node, self.body())
                if method == "GET" and parts[4] == "jobs":
                    return {"jobs": [job for job in coordinator.list_jobs() if job["node"] == node]}
                raise ValueError("unsupported node request")
            if not secrets.compare_digest(token, admin_token):
                raise Unauthorized("invalid administrator credentials")
            if method == "GET" and self.path == "/v1/nodes":
                return {"cluster": coordinator.cluster_id(), "nodes": coordinator.list_nodes()}
            if method == "GET" and len(parts) == 4 and parts[1:3] == ["v1", "checkpoints"]:
                return coordinator.checkpoints.get(parts[3])
            if method == "GET" and self.path == "/v1/checkpoints":
                return {"checkpoints": coordinator.checkpoints.list()}
            if method == 'GET' and self.path == '/v1/recoveries':
                return {'recoveries': coordinator.recoveries.list()}
            if method == 'GET' and len(parts) == 4 and parts[1:3] == ['v1', 'recoveries']:
                return coordinator.recoveries.get(parts[3])
            if method == "GET" and self.path == "/v1/jobs":
                return {"cluster": coordinator.cluster_id(), "jobs": coordinator.list_jobs()}
            if method == "GET" and len(parts) == 5 and parts[1:3] == ["v1", "jobs"] and parts[4] == "history":
                return {"events": coordinator.history(parts[3])}
            if method != "POST":
                raise ValueError("unknown endpoint")
            request = self.body()
            if self.path == '/v1/recoveries':
                return coordinator.recoveries.create(request['checkpoint'], request['name'], request['mode'],
                                                     request['key'], request.get('timeout', 120))
            if len(parts) == 5 and parts[1:3] == ['v1', 'recoveries'] and parts[4] == 'abort':
                coordinator.recoveries.abort(parts[3])
                return {'cancellation_requested': parts[3]}
            if self.path == "/v1/nodes":
                coordinator.add_node(request["node"], request["token"], request["capacity"], request.get("labels", {}))
                return {"enrolled": request["node"]}
            if self.path == "/v1/checkpoints":
                return coordinator.checkpoints.create(request["name"], request["jobs"],
                                                      request["key"], request.get("timeout", 120))
            if len(parts) == 5 and parts[1:3] == ["v1", "checkpoints"] and parts[4] == "abort":
                coordinator.checkpoints.abort(parts[3])
                return {"abort_requested": parts[3]}
            if self.path == "/v1/jobs":
                return coordinator.submit(request["request"], request["key"])
            if len(parts) == 5 and parts[1:3] == ["v1", "jobs"]:
                if parts[4] == "cancel":
                    coordinator.cancel(parts[3])
                    return {"cancel_requested": parts[3]}
                if parts[4] == "fence":
                    coordinator.fence(parts[3], request.get("confirmed_stopped"))
                    return {"ownership_released": parts[3]}
            if len(parts) == 5 and parts[1:3] == ["v1", "nodes"] and parts[4] == "enabled":
                coordinator.enable(parts[3], request["enabled"])
                return {"node": parts[3], "enabled": request["enabled"]}
            raise ValueError("unknown endpoint")

        def handle_request(self, method):
            if method == "GET" and self.path == "/healthz":
                return self.send(HTTPStatus.OK, {"status": "ok"})
            try:
                self.send(HTTPStatus.OK, self.route(method))
            except Unauthorized as exc:
                self.send(HTTPStatus.UNAUTHORIZED, {"error": str(exc)})
            except Conflict as exc:
                self.send(HTTPStatus.CONFLICT, {"error": str(exc)})
            except (ValueError, KeyError, TypeError) as exc:
                self.send(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            except sqlite3.Error:
                logging.exception("coordinator_database_error")
                self.send(HTTPStatus.SERVICE_UNAVAILABLE, {"error": "coordinator database unavailable"})

        def do_GET(self):
            self.handle_request("GET")

        def do_POST(self):
            self.handle_request("POST")

    return Handler


def main():
    parser = argparse.ArgumentParser(description="ExecSnap single durable coordinator")
    parser.add_argument("--database", required=True)
    parser.add_argument("--token-file", type=Path, required=True)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8790)
    parser.add_argument("--lease-seconds", type=int, default=20)
    args = parser.parse_args()
    os.umask(0o077)
    database = Path(args.database).resolve()
    coordinator = Coordinator(database, lease_seconds=args.lease_seconds)
    token = load_token(args.token_file)
    # A single local coordinator owns this database throughout its lifetime.
    from store_lock import locked
    with locked(database.parent / (database.name + ".owner")):
        server = ThreadingHTTPServer((args.host, args.port), make_handler(coordinator, token))
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.server_close()


if __name__ == "__main__":
    main()
