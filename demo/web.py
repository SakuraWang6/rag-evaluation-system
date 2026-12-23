"""Read-only loopback demo edge. Discard incoming identity and credential headers."""

import http.client
import mimetypes
import re
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path("/opt/demo/dist")
ROUTES = re.compile(
    r"/api/v1/(?:session|studies|jobs(?:\?cursor=[0-9a-f-]{36})?|"
    r"runs/[0-9a-f]{32}/(?:progress|events(?:\?after=[a-zA-Z0-9_-]+)?))"
)
HOST = re.compile(r"(?:127\.0\.0\.1|localhost|\[::1\])(?::[0-9]{1,5})?")
ASSET = re.compile(r"/assets/[\w.-]+\.(?:js|css)")


class Edge(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; object-src 'none'; "
            "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
        )
        super().end_headers()

    def do_GET(self):
        if not HOST.fullmatch(self.headers.get("Host", "")):
            return self.send_error(403)
        if self.path == "/" or ASSET.fullmatch(self.path):
            source = ROOT / ("index.html" if self.path == "/" else self.path[1:])
            if not source.is_file():
                return self.send_error(404)
            payload = source.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mimetypes.guess_type(str(source))[0])
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
            return
        if not ROUTES.fullmatch(self.path):
            return self.send_error(404)
        headers = {
            "X-Principal-Id": "demo-synthetic",
            "X-Role": "researcher",
            "X-Proxy-Secret": Path("/run/identity/proxy").read_text(),
            "Accept": "text/event-stream"
            if "/events" in self.path
            else "application/json",
        }
        if "Last-Event-ID" in self.headers:
            headers["Last-Event-ID"] = self.headers["Last-Event-ID"]
        upstream = http.client.HTTPConnection("127.0.0.1", 8080, timeout=35)
        try:
            try:
                upstream.request("GET", self.path, headers=headers)
                response = upstream.getresponse()
            except (OSError, http.client.HTTPException):
                return self.send_error(503)
            self.send_response(response.status)
            for name in ("Content-Type", "X-Trace-Id"):
                if value := response.getheader(name):
                    self.send_header(name, value)
            self.end_headers()
            while block := response.read1(32768):
                self.wfile.write(block)
                self.wfile.flush()
        except (OSError, http.client.HTTPException):
            self.close_connection = True
        finally:
            upstream.close()


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", 8088), Edge).serve_forever()
