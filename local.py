"""Run Saans on your machine: python local.py  ->  http://127.0.0.1:8787/demo.html

Same handler code as the Lambda functions, with an in-memory store instead of DynamoDB and an in-process
timer instead of Step Functions. If AWS credentials are present, Polly, Transcribe and Bedrock are real;
without them the phone falls back to browser speech and a typed reply, and replies are classified by rules.
"""
import copy
import json
import mimetypes
import os
import sys
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, "app"))
os.environ.setdefault("ADMIN_TOKEN", "local")
import core  # noqa: E402
import handler  # noqa: E402


class MemStore:
    """Same contract as handler.DynamoStore, including conditional status transitions."""

    def __init__(self):
        self.hh, self.calls_, self.risk_ = {}, {}, {}
        self.lock = threading.Lock()

    def put_household(self, h): self.hh[h["id"]] = dict(h)
    def household(self, hid): return copy.deepcopy(self.hh.get(hid))
    def households_in(self, d): return [copy.deepcopy(h) for h in self.hh.values() if h["district"] == d]
    def call(self, hid, night): return copy.deepcopy(self.calls_.get((hid, night)))
    def calls(self, night): return [copy.deepcopy(c) for (h, n), c in self.calls_.items() if n == night]
    def delete_call(self, hid, night): self.calls_.pop((hid, night), None)
    def put_risk(self, night, rows): self.risk_[night] = rows
    def risk(self, night): return self.risk_.get(night, [])

    def create_call(self, hid, night, item, event):
        with self.lock:
            if (hid, night) in self.calls_:
                return False
            self.calls_[(hid, night)] = {"hid": hid, "timeline": [[handler.clock(), event]], **copy.deepcopy(item)}
            return True

    def update_call(self, hid, night, expect=None, event=None, **fields):
        with self.lock:
            c = self.calls_.get((hid, night))
            if c is None or (expect and c.get("status") not in expect):
                return None
            c.update(copy.deepcopy(fields))
            if event:
                c["timeline"].append([handler.clock(), event])
            return copy.deepcopy(c)


def has_aws():
    try:
        import boto3
        return boto3.Session().get_credentials() is not None
    except Exception:
        return False


def wire_local(store):
    """Point the handler at local stand-ins. Step Functions: notify now, escalate if no ack in 120 s."""
    handler.STORE = store
    os.environ.pop("QUEUE_URL", None)
    tokens = {}

    def start_escalation(hid, night):
        token = f"local-{hid}-{time.time()}"
        timer = threading.Timer(120, lambda: tokens.pop(token, None) and handler.escalation(
            {"task": "escalate", "hh": hid, "night": night}))
        tokens[token] = timer
        timer.start()
        try:
            handler.escalation({"task": "notify", "hh": hid, "night": night, "token": token})
        except RuntimeError:  # no neighbour registered: straight to the health worker
            tokens.pop(token).cancel()
            handler.escalation({"task": "escalate", "hh": hid, "night": night})

    def task_success(token, output):
        t = tokens.pop(token, None)
        if not t:
            raise RuntimeError("TaskTimedOut")
        t.cancel()

    handler.start_escalation, handler.task_success = start_escalation, task_success
    if not has_aws():  # skip the model call instead of waiting on credential lookup; rules classify
        handler.understand = lambda text: (None, 0)
    return tokens


def seed(store):
    for h in ({"id": "gulzar", "name": "Gulzar", "phone": "+910000000002", "district": "Srinagar", "role": "neighbour"},
              {"id": "bashir", "name": "Bashir", "phone": "+910000000001", "district": "Srinagar", "neighbour": "gulzar"},
              {"id": "shabnam", "name": "Shabnam", "phone": "+910000000003", "district": "Kupwara"},
              {"id": "tashi", "name": "Tashi", "phone": "+910000000004", "district": "Kullu"},
              {"id": "ramesh", "name": "Ramesh", "phone": "+910000000005", "district": "Anantnag"},
              {"id": "suresh", "name": "Suresh", "phone": "+910000000006", "district": "Gaya"}):
        store.put_household({"role": "home", "neighbour": "", **h})


AUDIO = os.path.join(HERE, ".local", "audio")


def local_speech(text):
    """Polly into a local folder when credentials exist; otherwise None and the phone speaks with the browser."""
    if not has_aws():
        return None
    import hashlib
    name = hashlib.sha256((json.dumps(handler.VOICE) + text).encode()).hexdigest()[:32] + ".mp3"
    path = os.path.join(AUDIO, name)
    if not os.path.exists(path):
        os.makedirs(AUDIO, exist_ok=True)
        mp3 = handler.aws("polly").synthesize_speech(Text=text, OutputFormat="mp3", **handler.VOICE)["AudioStream"].read()
        open(path, "wb").write(mp3)
    return "/audio/" + name


class Server(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("cache-control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _api(self, method):
        u = urllib.parse.urlsplit(self.path)
        n = int(self.headers.get("content-length") or 0)
        event = {"requestContext": {"http": {"method": method}}, "rawPath": u.path,
                 "queryStringParameters": dict(urllib.parse.parse_qsl(u.query)),
                 "headers": dict(self.headers), "body": self.rfile.read(n).decode() if n else ""}
        if u.path in ("/api/listen", "/api/hear") and not has_aws():
            return self._send(503, b'{"error":"no AWS credentials: type the reply"}', "application/json")
        r = handler.api(event)
        self._send(r["statusCode"], r["body"].encode(), "application/json")

    def do_POST(self):
        self._api("POST")

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path.startswith("/api/"):
            return self._api("GET")
        if path == "/config.json":
            return self._send(200, json.dumps({"mapStyle": None, "local": True}).encode(), "application/json")
        root, rel = (AUDIO, path[len("/audio/"):]) if path.startswith("/audio/") else \
            (os.path.join(HERE, "web"), path.lstrip("/") or "index.html")
        full = os.path.realpath(os.path.join(root, rel))
        if not full.startswith(os.path.realpath(root)) or not os.path.isfile(full):
            return self._send(404, b"not found", "text/plain")
        self._send(200, open(full, "rb").read(), mimetypes.guess_type(full)[0] or "application/octet-stream")


if __name__ == "__main__":
    store = MemStore()
    wire_local(store)
    seed(store)
    handler.speech = local_speech
    port = int(os.environ.get("PORT", 8787))
    print(f"Saans local: http://127.0.0.1:{port}/demo.html   (admin token: {os.environ['ADMIN_TOKEN']})"
          f"   AWS: {'yes' if has_aws() else 'no, offline fallbacks'}")
    ThreadingHTTPServer(("127.0.0.1", port), Server).serve_forever()
