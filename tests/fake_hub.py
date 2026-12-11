"""A stand-in for Hugging Face over HTTPS on loopback: the two API calls the engine
makes (a revision's commit, a file's size, SHA-256 and scan state) and downloads with
range requests. It records every request, so tests can see what was fetched.
"""

import hashlib
import json
import re
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

COMMIT = "c" * 40


class Hub(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, cert, key, files):
        super().__init__(("127.0.0.1", 0), Handler)
        self.files = dict(files)  # "owner/name/file" -> bytes
        self.seen = []  # (method, path, range header or None)
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(str(cert), str(key))
        self.socket = context.wrap_socket(self.socket, server_side=True)
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def url(self):
        return f"https://127.0.0.1:{self.server_address[1]}"

    def downloads(self, name):
        return [r for m, p, r in self.seen if m == "GET" and p.endswith("/" + name)]

    def close(self):
        self.shutdown()
        self.server_close()


class Handler(BaseHTTPRequestHandler):
    server: Hub

    def log_message(self, *_):
        pass

    def send(self, status, body, kind="application/json", more=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("content-type", kind)
        self.send_header("content-length", str(len(data)))
        for k, v in (more or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        self.server.seen.append(("GET", self.path, self.headers.get("range")))
        found = re.fullmatch(r"/api/models/([^/]+/[^/]+)/revision/([^/?]+)(\?blobs=true)?", self.path)
        if found:
            repo, _, blobs = found.groups()
            siblings = []
            if blobs:
                for file, data in self.server.files.items():
                    if file.startswith(repo + "/"):
                        siblings.append({"rfilename": file.removeprefix(repo + "/"),
                                         "lfs": {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}})
            return self.send(200, {"id": repo, "sha": COMMIT, "siblings": siblings,
                                   "cardData": {"license": "apache-2.0"}, "gguf": {"architecture": "qwen2"}})
        found = re.fullmatch(r"/([^/]+/[^/]+)/resolve/([0-9a-f]{40})/(.+)", self.path)
        data = self.server.files.get(f"{found.group(1)}/{found.group(3)}") if found else None
        if data is None:
            return self.send(404, {"error": "not found"})
        wanted = self.headers.get("range")
        if wanted:
            a, b = wanted.removeprefix("bytes=").split("-")
            a, b = int(a), min(int(b) if b else len(data) - 1, len(data) - 1)
            return self.send(206, data[a : b + 1], "application/octet-stream",
                             {"content-range": f"bytes {a}-{b}/{len(data)}"})
        return self.send(200, data, "application/octet-stream")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("content-length", 0))) or b"{}")
        self.server.seen.append(("POST", self.path, None))
        found = re.fullmatch(r"/api/models/([^/]+/[^/]+)/paths-info/([0-9a-f]{40})", self.path)
        if not found:
            return self.send(404, {"error": "not found"})
        listed = []
        for path in body.get("paths", []):
            data = self.server.files.get(f"{found.group(1)}/{path}")
            if data is not None:
                listed.append({"type": "file", "path": path, "size": len(data),
                               "lfs": {"oid": hashlib.sha256(data).hexdigest(), "size": len(data), "pointerSize": 134},
                               "securityFileStatus": {"status": "safe", "avScan": {"status": "safe", "message": "fake"}}})
        return self.send(200, listed)
