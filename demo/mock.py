"""Deterministic development substitute. No provider traffic or prompt logging."""

import hashlib
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


def answer(path: str, body: dict) -> dict:
    model = body["model"]
    response = {"model": model, "model_revision": "r1"}
    if path == "/v1/embeddings" and model == "test-embed":
        rows = []
        for index, text in enumerate(body["input"]):
            seed = hashlib.sha256(text.encode()).digest()
            vector = [(v - 127) / 128 for v in seed] * 48
            rows.append({"object": "embedding", "index": index, "embedding": vector})
        response.update(
            object="list", data=rows, usage={"prompt_tokens": 21, "total_tokens": 21}
        )
    elif path == "/v1/chat/completions" and model == "test-chat" and body["messages"]:
        # No access to the fixture key or answers. These outputs test transport only.
        message = {"role": "assistant", "content": "Synthetic development response."}
        response.update(
            id="demo",
            object="chat.completion",
            created=1,
            choices=[{"index": 0, "finish_reason": "stop", "message": message}],
            usage={"prompt_tokens": 21, "completion_tokens": 5, "total_tokens": 26},
        )
    else:
        raise ValueError("unsupported mock route")
    return response


class Provider(BaseHTTPRequestHandler):
    # The gateway uses a pooled HTTP/1.1 client and never replays a dispatched body.
    protocol_version = "HTTP/1.1"

    def log_message(self, *args):
        pass

    def reply(self, status, result):
        payload = json.dumps(result).encode()
        if self.command == "POST":
            print(f"synthetic model response: {status}")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def do_GET(self):
        self.reply(200 if self.path == "/health" else 404, {"synthetic": True})

    def do_POST(self):
        try:
            size = int(self.headers["Content-Length"])
            if not 0 < size <= 2_000_000:
                raise ValueError("invalid size")
            result = answer(self.path, json.loads(self.rfile.read(size)))
        except (ValueError, KeyError, TypeError, AttributeError):
            self.reply(400, {"error": "INVALID_MOCK_REQUEST"})
            return
        self.reply(200, result)


if __name__ == "__main__":
    ThreadingHTTPServer(("127.0.0.1", 9099), Provider).serve_forever()
