"""The control API's connection handling: request framing and certificate renewal."""

from __future__ import annotations

import json
import socket
import ssl
import tempfile
import unittest
from pathlib import Path

from inference import certs, control
from inference.render import ContainerPaths

KEY = "c" * 40
INNER = f"GET /control/v1/templates HTTP/1.1\r\nhost: x\r\nauthorization: Bearer {KEY}\r\n\r\n".encode()
CLOSING = INNER.replace(b"\r\n\r\n", b"\r\nconnection: close\r\n\r\n")


class ControlCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.store = certs.Store(root / "tls")
        self.store.folder.mkdir()
        certs.ensure(self.store, ["127.0.0.1"])
        paths = ContainerPaths(root / "state", root / "engine", root / "run")
        engine = control.Control(paths, {}, [], False, False, lambda: None)
        self.server = control.ControlServer(("127.0.0.1", 0), engine, KEY, self.store.cert, self.store.key,
                                            authority=self.store.ca)
        self.thread = control.start(self.server)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]

    def connect(self) -> ssl.SSLSocket:
        context = ssl.create_default_context(cafile=str(self.store.ca))
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        plain = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        return context.wrap_socket(plain, server_hostname="127.0.0.1")

    def exchange(self, data: bytes) -> bytes:
        with self.connect() as tls_socket:
            tls_socket.sendall(data)
            tls_socket.settimeout(3)
            received = b""
            try:
                while chunk := tls_socket.recv(65536):
                    received += chunk
            except (TimeoutError, ssl.SSLError, ConnectionError):
                pass
        return received


class Framing(ControlCase):
    def test_an_unread_body_is_never_taken_for_the_next_request(self) -> None:
        for head in ("DELETE /control/v1/models/x HTTP/1.1\r\nhost: x\r\nauthorization: Bearer wrong\r\n",
                     f"DELETE /nowhere HTTP/1.1\r\nhost: x\r\nauthorization: Bearer {KEY}\r\n",
                     f"GET /nowhere HTTP/1.1\r\nhost: x\r\nauthorization: Bearer {KEY}\r\n",
                     "POST /control/v1/models HTTP/1.1\r\nhost: x\r\ntransfer-encoding: chunked\r\n"):
            received = self.exchange(f"{head}content-length: {len(INNER)}\r\n\r\n".encode() + INNER)
            self.assertEqual(received.count(b"HTTP/1.1 "), 1, (head, received))
            self.assertIn(b"connection: close", received.lower(), head)

    def test_a_request_without_a_body_keeps_the_connection(self) -> None:
        received = self.exchange(INNER + CLOSING)
        self.assertEqual(received.count(b"HTTP/1.1 200 "), 2, received)


class Authority(ControlCase):
    def test_the_authority_is_named_to_holders_of_the_key(self) -> None:
        asked = b"GET /control/v1/authority HTTP/1.1\r\nhost: x\r\nconnection: close\r\n"
        received = self.exchange(asked + f"authorization: Bearer {KEY}\r\n\r\n".encode())
        head, _, body = received.partition(b"\r\n\r\n")
        self.assertIn(b"HTTP/1.1 200 ", head)
        self.assertEqual(json.loads(body), {"ca_pem": self.store.ca.read_text()})
        self.assertIn(b"HTTP/1.1 401 ", self.exchange(asked + b"\r\n"))
        self.server.authority = self.store.folder / "none.crt"  # a certificate provided without its authority
        self.assertIn(b"HTTP/1.1 404 ", self.exchange(asked + f"authorization: Bearer {KEY}\r\n\r\n".encode()))


class Renewal(ControlCase):
    def served(self) -> bytes:
        with self.connect() as tls_socket:
            found = tls_socket.getpeercert(binary_form=True)
            tls_socket.sendall(CLOSING)
            while tls_socket.recv(65536):
                pass
        assert found is not None
        return found

    def test_new_connections_get_the_renewed_certificate(self) -> None:
        before = self.served()
        self.assertEqual(certs.ensure(self.store, ["127.0.0.1"], renew=True), ["certificate"])
        self.server.renew(self.store.cert, self.store.key)
        after = self.served()
        self.assertNotEqual(before, after)
        self.assertEqual(after, ssl.PEM_cert_to_DER_cert(self.store.cert.read_text()))
        self.assertTrue(self.thread.is_alive())
        self.assertIn(b"HTTP/1.1 200 ", self.exchange(CLOSING))


if __name__ == "__main__":
    unittest.main()
