"""In-memory Drive/Sheets HTTP substitute. Only mounted by delivery.sh."""

import hashlib
import json
import re
import sys
import time
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from google.auth.credentials import AnonymousCredentials

from src.services.finance import Finance, GoogleHttp, WriteConnection

FAKE = "http://fake:8181"
state: dict = {
    "files": [],
    "rows": [],
    "blocked": False,
    "dropped": False,
    "hidden": False,
}
available = Event()
uploads = {}


class Handler(BaseHTTPRequestHandler):
    def respond(self, data):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(json.dumps(data).encode())

    def do_GET(self):  # noqa: N802
        path = urlsplit(self.path)
        if path.path == "/state":
            self.respond(state)
            return
        if not available.is_set():
            state["blocked"] = True
            assert available.wait(30)
        if path.path == "/drive/v3/files":
            query = parse_qs(path.query)["q"][0]
            *criteria, parent = re.findall("'([^']+)'", query)
            if query.startswith("appProperties has"):
                key, value = criteria
                assert key == "reimbursement"
            else:
                (value,) = criteria
                key = None
            self.respond(
                {
                    "files": [
                        entry
                        for entry in state["files"]
                        if entry["parents"] == [parent]
                        and (
                            entry.get("appProperties", {}).get(key)
                            if key
                            else entry["name"]
                        )
                        == value
                    ]
                }
            )
        else:
            assert unquote(path.path).endswith("/values/'Test Responses'!A:H")
            self.respond(
                {
                    "range": "A:H",
                    "values": [] if state["hidden"] else [r[:8] for r in state["rows"]],
                }
            )

    def do_POST(self):  # noqa: N802
        path = urlsplit(self.path)
        if path.path in {"/release", "/hide", "/reveal", "/dropped"}:
            if path.path == "/release":
                state["released"] = time.monotonic()
                available.set()
            elif path.path == "/dropped":
                state["dropped"] = True
            else:
                state["hidden"] = path.path == "/hide"
            self.respond({})
            return
        data = self.rfile.read(int(self.headers["Content-Length"]))
        if path.path.endswith(":append"):
            assert unquote(path.path).endswith("/values/'Test Responses'!A:H:append")
            assert parse_qs(path.query)["valueInputOption"] == ["RAW"]
            (row,) = json.loads(data)["values"]
            assert len(row) == 8
            # The service commits the row, Finance fills I and the socket closes
            # before a status line or any response body reaches the caller.
            state["rows"].append(row + ["Finance-only"])
            state["elapsed"] = time.monotonic() - state["released"]
            self.close_connection = True
            return
        if path.path == "/upload/drive/v3/files":
            assert parse_qs(path.query)["uploadType"] == ["resumable"]
            session = f"/upload/{len(state['files'])}"
            assert session not in uploads
            uploads[session] = (
                json.loads(data),
                int(self.headers["X-Upload-Content-Length"]),
            )
            self.send_response(200)
            self.send_header("Location", FAKE + session)
            self.end_headers()
            return
        assert path.path == "/drive/v3/files"
        self.save(json.loads(data))

    def do_PUT(self):  # noqa: N802
        entry, size = uploads.pop(self.path)
        assert int(self.headers["Content-Length"]) == size
        assert self.headers["Content-Range"] == f"bytes 0-{size - 1}/{size}"
        content = self.rfile.read(size)
        assert len(content) == size
        entry["sha256Checksum"] = hashlib.sha256(content).hexdigest()
        self.save(entry)

    def save(self, entry):
        entry["id"] = f"id-{len(state['files']) + 1}"
        state["files"].append(entry)
        self.respond(entry)


class LocalConnection(WriteConnection):
    # Same replay guard, plain HTTP inside the isolated Compose network.
    connect = HTTPConnection.connect


class LocalHttp(GoogleHttp):
    write_connection = LocalConnection

    def request(self, uri, method="GET", *args, **kwargs):
        path = urlsplit(uri)
        local = path._replace(scheme="http", netloc="fake:8181").geturl()
        try:
            return super().request(local, method, *args, **kwargs)
        except ConnectionError:
            if method == "POST" and path.path.endswith(":append"):
                requests.post(FAKE + "/dropped", timeout=3).raise_for_status()
                Event().wait(120)  # Test harness sends SIGKILL in this window.
            raise


if __name__ == "__main__":
    mode = sys.argv.pop(1)
    if mode == "server":
        ThreadingHTTPServer(("0.0.0.0", 8181), Handler).serve_forever()
    elif mode == "worker":
        from src.worker import run

        run(Finance(LocalHttp(AnonymousCredentials())))
    elif mode == "admin":
        from src.delivery_admin import main

        main(Finance(LocalHttp(AnonymousCredentials())))
