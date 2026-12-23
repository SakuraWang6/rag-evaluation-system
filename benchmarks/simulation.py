"""Local deterministic latency and fault injection. Never forward a request."""

import json
import threading
import time
from collections import Counter
from http.server import ThreadingHTTPServer

from mock import Provider, answer  # noqa: UP026 - the local demo/mock.py

MODEL_DELAY = 0.15
SPIKE_DELAY = 0.25
counts = Counter()
lock = threading.Lock()


class Simulated(Provider):
    def do_POST(self):
        size = int(self.headers["Content-Length"])
        if not 0 < size <= 2_000_000:
            self.close_connection = True
            return self.reply(400, {})
        body = json.loads(self.rfile.read(size))
        if body["model"] in ("test-chat", "test-embed"):
            time.sleep(MODEL_DELAY)
            return self.reply(200, answer(self.path, body))
        if (
            body["model"] not in ("quota", "faults")
            or self.path != "/v1/chat/completions"
        ):
            return self.reply(400, {})
        mode = body["messages"][0]["content"]
        if mode == "504":
            time.sleep(SPIKE_DELAY)
            return self.reply(504, {"error": "unknown"})
        if mode == "429":
            key = self.headers["X-Call-Id"]
            with lock:
                counts[key] += 1
                attempt = counts[key]
            if attempt <= 2:
                return self.reply(429, {"error": "burst"})
        self.reply(
            200,
            {
                "model": body["model"],
                "model_revision": "r1",
                "usage": {"prompt_tokens": 1, "completion_tokens": 1},
            },
        )

    def end_headers(self):
        if self.command == "POST" and self.response_status == 429:
            self.send_header("X-Upstream-Executed", "false")
            self.send_header("Retry-After", "0")
        super().end_headers()

    def send_response(self, code, message=None):
        self.response_status = code
        super().send_response(code, message)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 9099), Simulated).serve_forever()
