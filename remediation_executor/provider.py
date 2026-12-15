"""Fixed Docker API adapter for a deployment-owned restricted Unix proxy."""
import http.client
import socket
from pathlib import Path

from .gateway import HEX, decode, now

MAX_INSPECT = 1024 * 1024


class UnixHTTP(http.client.HTTPConnection):
    def __init__(self, path, timeout):
        super().__init__("localhost", timeout=timeout)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


class DockerProxy:
    def __init__(self, path):
        if (not Path(path).is_absolute()
                or Path(path).resolve() in (Path("/var/run/docker.sock").resolve(),
                                           Path("/run/docker.sock").resolve())):
            raise ValueError("dedicated restricted proxy socket required")
        self.path = str(path)

    def _request(self, method, cid, suffix, expected, timeout):
        if not isinstance(cid, str) or not HEX.fullmatch(cid):
            raise ValueError("exact container ID required")
        conn = UnixHTTP(self.path, timeout)
        try:
            conn.request(method, "/containers/" + cid + suffix,
                         headers={"Accept-Encoding": "identity", "Connection": "close"})
            response = conn.getresponse()
            if (response.status != expected
                    or response.getheader("Content-Encoding", "identity").lower() != "identity"):
                raise RuntimeError("provider response unavailable")
            if expected == 204:
                return None
            data = response.read(MAX_INSPECT + 1)
            if len(data) > MAX_INSPECT:
                raise ValueError("oversized inspection")
            return decode(data)
        finally:
            conn.close()

    def inspect(self, cid):
        return self._request("GET", cid, "/json", 200, 2)

    def restart(self, cid, deadline):
        remaining = (deadline - now()).total_seconds()
        if remaining <= 0:
            raise ValueError("expired before provider call")
        # Fixed method/path; no user options. Docker may continue after timeout.
        self._request("POST", cid, "/restart", 204, min(2, remaining))
