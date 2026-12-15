"""A real local HTTP server that can lose its answer, for the `http.request` tests: it reads the whole request
and then does what its path's action says. Every request that arrived is in `.requests` as (method, path)."""

from __future__ import annotations

import socket
import socketserver
import threading

# (bytes to send, whether to keep the connection open without saying more)
SILENT = (b"", True)  # reads the request and never answers
CLOSE = (b"", False)  # reads the request and closes
HALF = (b"HTTP/1.1 200 OK\r\nContent-Type: text/plain\r\nContent-Length: 100\r\n\r\n" + b"x" * 50, False)
NOT_TLS = (b"HTTP/1.1 400 Bad Request\r\n\r\n", False)  # the answer to a TLS ClientHello


def answer(status: int, body: bytes = b"", **headers: str) -> tuple[bytes, bool]:
    lines = [f"HTTP/1.1 {status} X", f"Content-Length: {len(body)}", "Connection: close"]
    lines += [f"{name.replace('_', '-')}: {value}" for name, value in headers.items()]
    return ("\r\n".join(lines) + "\r\n\r\n").encode("latin-1") + body, False


class LostServer:
    def __init__(self, default: tuple[bytes, bool] = SILENT, **routes: tuple[bytes, bool]) -> None:
        self.requests: list[tuple[str, str]] = []
        stop = self._stop = threading.Event()
        requests = self.requests

        class Handler(socketserver.BaseRequestHandler):
            def handle(self) -> None:
                data = self.request.recv(65536)
                if not data:
                    return
                if data[0] == 0x16:  # a TLS ClientHello: not a request
                    action = default
                else:
                    while b"\r\n\r\n" not in data:
                        data += self.request.recv(65536)
                    head, _, body = data.partition(b"\r\n\r\n")
                    method, target = head.split(b"\r\n")[0].decode("latin-1").split(" ")[:2]
                    length = next((int(line.split(b":")[1]) for line in head.split(b"\r\n")
                                   if line.lower().startswith(b"content-length:")), 0)
                    while len(body) < length:
                        body += self.request.recv(65536)
                    path = target.split("?")[0]
                    requests.append((method, path))
                    action = routes.get(path.strip("/"), default)
                reply, hang = action
                if reply:
                    self.request.sendall(reply)
                if hang:
                    stop.wait(30)

        class Server(socketserver.ThreadingTCPServer):
            daemon_threads = True
            block_on_close = False

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port: int = self._server.server_address[1]

    def url(self, path: str = "x", scheme: str = "http") -> str:
        return f"{scheme}://127.0.0.1:{self.port}/{path}"

    def __enter__(self) -> "LostServer":
        threading.Thread(target=self._server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True).start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        self._server.shutdown()
        self._server.server_close()


def refusing_port() -> int:
    """A port nothing listens on (just released, so a connection is refused)."""
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        return taken.getsockname()[1]
