"""End-to-end check of the call flow without AWS: in-memory store, fake model, real routing, state machine and
escalation logic.  python test_handler.py"""
import json
import os
import sys

os.environ["ADMIN_TOKEN"] = "adm"
os.environ.pop("QUEUE_URL", None)
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import local  # noqa: E402
from local import core, handler  # noqa: E402

store = local.MemStore()
tokens = local.wire_local(store)
handler.speech = lambda text: "/audio/x.mp3"
MODEL = {"reply": {"intent": "done", "confidence": 0.93, "symptoms": [], "gist": "moved it outside"}}
handler.understand = lambda text: (MODEL["reply"], 420)
core.fetch_tonight = lambda: [
    {"district": "Srinagar", "min_c": -3.9, "score": 0.91, "risk": "severe"},
    {"district": "Kullu", "min_c": 4.5, "score": 0.62, "risk": "danger"},
    {"district": "Gaya", "min_c": 10.6, "score": 0.10, "risk": "safe"}]
NIGHT = core.night_of()


def call(method, path, qs="", body=None, admin=False):
    import urllib.parse
    r = handler.api({"requestContext": {"http": {"method": method}}, "rawPath": path,
                     "queryStringParameters": dict(urllib.parse.parse_qsl(qs)),
                     "body": json.dumps(body) if body is not None else "",
                     "headers": {"X-Admin-Token": "adm"} if admin else {}})
    return r["statusCode"], json.loads(r["body"])


def st(h):
    return (store.call(h, NIGHT) or {}).get("status", "idle")


# households: admin-only, validated
assert call("POST", "/api/households", body={"id": "x", "phone": "+919999999999", "district": "Srinagar"})[0] == 403
assert call("POST", "/api/households", body={"id": "x", "phone": "999", "district": "Srinagar"}, admin=True)[0] == 400
assert call("POST", "/api/households", body={"id": "X!", "phone": "+919999999999", "district": "Srinagar"}, admin=True)[0] == 400
for h in ({"id": "gulzar", "name": "Gulzar", "phone": "+910000000002", "district": "Srinagar", "role": "neighbour"},
          {"id": "bashir", "name": "Bashir", "phone": "+910000000001", "district": "Srinagar", "neighbour": "gulzar"},
          {"id": "sita", "name": "Sita", "phone": "+910000000003", "district": "Kullu"},
          {"id": "lone", "name": "Lone", "phone": "+910000000005", "district": "Srinagar"},
          {"id": "ram", "name": "Ram", "phone": "+910000000004", "district": "Gaya"}):
    assert call("POST", "/api/households", body=h, admin=True)[0] == 200

# 21:30: homes in severe/danger districts are queued and dialled; safe districts and neighbours are not
assert handler.plan({"pass": "first"})["queued"] == 3
assert [st(h) for h in ("bashir", "sita", "lone", "ram", "gulzar")] == ["ringing"] * 3 + ["idle", "idle"]
assert handler.plan({"pass": "first"})["queued"] == 0                      # idempotent: no double calls
dup = handler.dial({"Records": [{"messageId": "m", "body": json.dumps({"hh": "sita", "night": NIGHT, "attempt": 1})}]})
assert dup == {"batchItemFailures": []} and st("sita") == "ringing"        # duplicate SQS delivery is a no-op
assert "•" in store.call("bashir", NIGHT)["phone"]                         # numbers masked at write time

# a clear yes
assert call("POST", "/api/reply", "hh=sita", {"text": "x"})[0] == 409     # must answer first
code, a = call("POST", "/api/answer", "hh=sita", {})
assert code == 200 and "माइनस" not in a["text"] and "कुल्लू" in a["text"]
assert call("POST", "/api/answer", "hh=sita", {})[0] == 409                # double tap
code, r = call("POST", "/api/reply", "hh=sita", {"text": "हाँ, अंगीठी बाहर रख दी"})
assert r["intent"] == "done" and r["source"] == "model" and not r["listen_again"] and st("sita") == "done"

# two-turn conversation: "later" gets a follow-up question, the second answer closes the call
call("POST", "/api/answer", "hh=lone", {})
MODEL["reply"] = {"intent": "later", "confidence": 0.8, "symptoms": [], "gist": "after dinner"}
r = call("POST", "/api/reply", "hh=lone", {"text": "खाना खा के रख देंगे"})[1]
assert r["listen_again"] and st("lone") == "in_call"
MODEL["reply"] = {"intent": "done", "confidence": 0.4, "symptoms": [], "gist": "ok?"}
r = call("POST", "/api/reply", "hh=lone", {"text": "हम्म ठीक"})[1]
assert r["intent"] == "confused" and r["source"] == "low-confidence" and not r["listen_again"]
assert st("lone") == "confused"

# model hears "yes", the person also said they are dizzy: the safety rule wins and Step Functions starts
call("POST", "/api/answer", "hh=bashir", {})
MODEL["reply"] = {"intent": "done", "confidence": 0.95, "symptoms": [], "gist": "moved it"}
r = call("POST", "/api/reply", "hh=bashir", {"text": "हाँ रख दी, पर थोड़ा चक्कर आ रहा है"})[1]
assert (r["intent"], r["source"]) == ("symptoms", "safety-rule") and r["symptoms"]
assert st("bashir") == "neighbour_ringing" and st("gulzar") == "neighbour_ringing"
code, c = call("GET", "/api/call", "hh=gulzar")
assert c["role"] == "neighbour" and c["alert_name"] == "Bashir"
assert "Bashir" in call("POST", "/api/answer", "hh=gulzar", {})[1]["text"]
assert call("POST", "/api/ack", "hh=gulzar", {})[0] == 200
assert st("bashir") == "neighbour_going" and st("gulzar") == "neighbour_going" and not tokens
assert call("POST", "/api/ack", "hh=gulzar", {})[0] == 409                 # task token is single-use
assert "token" not in json.dumps(call("GET", "/api/state")[1])             # never exposed

# no neighbour registered -> straight to the health worker
store.put_household({"id": "sita", "name": "Sita", "phone": "+910000000003", "district": "Kullu", "role": "home",
                     "neighbour": ""})
store.update_call("sita", NIGHT, status="in_call", turn=1)
MODEL["reply"] = None                                                     # model down: rules classify
r = call("POST", "/api/reply", "hh=sita", {"text": "sar mein bahut dard hai"})[1]
assert (r["intent"], r["source"]) == ("symptoms", "rules") and st("sita") == "health_worker"

# 22:15 retry: only unresolved homes, once
assert handler.plan({"pass": "retry"})["queued"] == 1 and st("lone") == "ringing"
assert handler.plan({"pass": "retry"})["queued"] == 0

# dashboard state and demo reset
s = call("GET", "/api/state")[1]
assert len(s["calls"]) == 4 and any("Step Functions" in e for c in s["calls"] for _, e in c["timeline"])
assert call("POST", "/api/run", body={"reset": True})[1]["queued"] == 3    # open: no admin token needed
assert st("bashir") == "ringing" and st("gulzar") == "idle"

# speech-to-text through Bedrock when Transcribe streaming is unavailable: only in a call, only a small WAV
import base64  # noqa: E402
handler.hear = lambda wav: ("हाँ रख दी", 380)
WAV = base64.b64encode(b"RIFF" + b"\0" * 4 + b"WAVE" + b"\0" * 32).decode()
assert call("POST", "/api/hear", "hh=lone", {"audio": WAV})[0] == 409         # ringing, not yet in a call
call("POST", "/api/answer", "hh=lone", {})
assert call("POST", "/api/hear", "hh=lone", {"audio": "not base64!"})[0] == 400
assert call("POST", "/api/hear", "hh=lone", {"audio": base64.b64encode(b"ID3 mp3 bytes").decode()})[0] == 400
big = base64.b64encode(b"RIFF" + b"\0" * 4 + b"WAVE" + b"\0" * handler.MAX_WAV).decode()
assert call("POST", "/api/hear", "hh=lone", {"audio": big})[0] == 400                 # over 12 s
code, h = call("POST", "/api/hear", "hh=lone", {"audio": WAV})
assert code == 200 and h["text"] == "हाँ रख दी" and h["latency_ms"] == 380 and st("lone") == "in_call"
handler.hear = lambda wav: (None, 900)                                        # model down: the phone types instead
assert call("POST", "/api/hear", "hh=lone", {"audio": WAV})[0] == 502
print("handler checks ok")
