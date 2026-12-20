"""Saans backend. One code package, four Lambda entry points:

  api         Lambda Function URL behind CloudFront /api/*   dashboard state, the phone, the call API
  plan        EventBridge Scheduler 21:30 / 22:15 IST         risk model -> homes in at-risk districts -> SQS
  dial        SQS consumer with bounded concurrency           idempotent queued -> ringing, then the voice service
  escalation  Step Functions tasks                            neighbour call (task token), health worker

The voice call service is an adapter. In the prototype ("browser") the phone page polls /api/call and rings;
a telecom adapter would place the PSTN call in voice_call() and drive the same /api/answer and /api/reply.
"""
import base64
import hashlib
import hmac
import json
import os
import re
import time
from datetime import datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError

import core

REGION = os.environ.get("AWS_REGION", "ap-south-1")
MODEL = os.environ.get("BEDROCK_MODEL", "apac.amazon.nova-lite-v1:0")
HEAR_MODEL = os.environ.get("HEAR_MODEL", "mistral.voxtral-small-24b-2507")
MAX_WAV = 44 + 12 * 16000 * 2  # 12 s of 16 kHz 16-bit mono; the phone stops at 10 s
VOICE = {"VoiceId": "Kajal", "Engine": "neural", "LanguageCode": "hi-IN"}
RETRYABLE = ["ringing", "no_answer", "later", "refused", "confused"]
MAX_ATTEMPTS = 2
TTL_DAYS = 30
_clients = {}


def aws(name):
    """Lazy clients, so tests and the local server import this module without credentials."""
    if name not in _clients:
        _clients[name] = boto3.client(name, region_name=REGION)
    return _clients[name]


def clock():
    return datetime.now(core.IST).strftime("%H:%M:%S")


def metric(name, value=1, unit="Count", **dims):
    """CloudWatch Embedded Metric Format: a structured log line becomes a metric, no PutMetricData calls."""
    print(json.dumps({"_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
        "Namespace": "Saans", "Dimensions": [list(dims)], "Metrics": [{"Name": name, "Unit": unit}]}]},
        name: value, **dims}))


def _dec(v):
    if isinstance(v, float):
        return Decimal(str(v))
    if isinstance(v, list):
        return [_dec(x) for x in v]
    if isinstance(v, dict):
        return {k: _dec(x) for k, x in v.items()}
    return v


def _plain(v):
    return int(v) if isinstance(v, Decimal) and v == v.to_integral_value() else float(v) if isinstance(v, Decimal) else str(v)


# ---------------------------------------------------------------- storage
class DynamoStore:
    """Single-table design.

    pk          sk             what                                         index
    HH#<id>     PROFILE        household (name, phone, district, neighbour) gsi1: DIST#<district> / HH#<id>
    HH#<id>     CALL#<night>   one call per home per night: status, turn,   gsi2: NIGHT#<night> / HH#<id>
                               attempts, transcript, intent, timeline
    RISK        NIGHT#<night>  the scored forecast for that night
    Call and risk items expire through TTL after 30 days. Every status change is a conditional write, so
    duplicate SQS deliveries, double taps and late Step Functions callbacks cannot corrupt a call.
    """

    def __init__(self, table):
        self.t = boto3.resource("dynamodb", region_name=REGION).Table(table)

    def _query(self, **kw):
        items = []
        while True:
            r = self.t.query(**kw)
            items += r["Items"]
            if "LastEvaluatedKey" not in r:
                return items
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    def put_household(self, h):
        self.t.put_item(Item={"pk": f"HH#{h['id']}", "sk": "PROFILE", "gsi1pk": f"DIST#{h['district']}",
                              "gsi1sk": f"HH#{h['id']}", **h})

    def household(self, hid):
        return self.t.get_item(Key={"pk": f"HH#{hid}", "sk": "PROFILE"}).get("Item")

    def households_in(self, district):
        return self._query(IndexName="gsi1", KeyConditionExpression=Key("gsi1pk").eq(f"DIST#{district}"))

    def call(self, hid, night):
        return self.t.get_item(Key={"pk": f"HH#{hid}", "sk": f"CALL#{night}"}).get("Item")

    def calls(self, night):
        return self._query(IndexName="gsi2", KeyConditionExpression=Key("gsi2pk").eq(f"NIGHT#{night}"))

    def create_call(self, hid, night, item, event):
        try:
            self.t.put_item(Item=_dec({"pk": f"HH#{hid}", "sk": f"CALL#{night}", "gsi2pk": f"NIGHT#{night}",
                                       "gsi2sk": f"HH#{hid}", "hid": hid, "ttl": int(time.time()) + TTL_DAYS * 86400,
                                       "timeline": [[clock(), event]], **item}),
                            ConditionExpression="attribute_not_exists(pk)")
            return True
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return False
            raise

    def delete_call(self, hid, night):
        self.t.delete_item(Key={"pk": f"HH#{hid}", "sk": f"CALL#{night}"})

    def update_call(self, hid, night, expect=None, event=None, **fields):
        """Atomic update of an existing call. expect: statuses the call must currently be in.
        Returns the new item, or None if the call is missing or not in an expected state."""
        names, values, sets = {}, {}, []   # DynamoDB rejects unused placeholders, so add only what is used
        for i, (k, v) in enumerate(fields.items()):
            ph = "#st" if k == "status" else f"#f{i}"
            names[ph] = k
            values[f":f{i}"] = _dec(v)
            sets.append(f"{ph} = :f{i}")
        if event:
            names["#tl"] = "timeline"
            values.update({":ev": [[clock(), event]], ":empty": []})
            sets.append("#tl = list_append(if_not_exists(#tl, :empty), :ev)")
        cond = "attribute_exists(pk)"
        if expect:
            ph = {f":e{i}": s for i, s in enumerate(expect)}
            values.update(ph)
            names["#st"] = "status"
            cond += f" AND #st IN ({', '.join(ph)})"
        try:
            return self.t.update_item(Key={"pk": f"HH#{hid}", "sk": f"CALL#{night}"},
                                      UpdateExpression="SET " + ", ".join(sets), ConditionExpression=cond,
                                      ExpressionAttributeNames=names, ExpressionAttributeValues=values,
                                      ReturnValues="ALL_NEW")["Attributes"]
        except ClientError as e:
            if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                return None
            raise

    def put_risk(self, night, rows):
        self.t.put_item(Item={"pk": "RISK", "sk": f"NIGHT#{night}", "rows": json.dumps(rows, ensure_ascii=False),
                              "ttl": int(time.time()) + TTL_DAYS * 86400})

    def risk(self, night):
        it = self.t.get_item(Key={"pk": "RISK", "sk": f"NIGHT#{night}"}).get("Item")
        return json.loads(it["rows"]) if it else []


STORE = DynamoStore(os.environ["TABLE"]) if os.environ.get("TABLE") else None


# ---------------------------------------------------------------- speech, listening, understanding
def speech(text):
    """Content-addressed audio cache: key = hash(voice + text). Polly runs once per distinct sentence; every
    other call gets the same immutable mp3 from S3 through CloudFront."""
    key = f"audio/{hashlib.sha256((json.dumps(VOICE) + text).encode()).hexdigest()[:32]}.mp3"
    bucket = os.environ["BUCKET"]
    try:
        aws("s3").head_object(Bucket=bucket, Key=key)
        metric("AudioCacheHit")
    except ClientError:
        mp3 = aws("polly").synthesize_speech(Text=text, OutputFormat="mp3", **VOICE)["AudioStream"].read()
        aws("s3").put_object(Bucket=bucket, Key=key, Body=mp3, ContentType="audio/mpeg",
                             CacheControl="public, max-age=31536000, immutable")
        metric("AudioSynthesised")
    return "/" + key


def transcribe_url():
    """Presigned (SigV4 query auth, 5 min) WebSocket URL for Amazon Transcribe streaming, hi-IN, 16 kHz PCM.
    The browser streams audio straight to Transcribe; no audio passes through our backend."""
    creds = boto3.Session().get_credentials().get_frozen_credentials()
    url = (f"wss://transcribestreaming.{REGION}.amazonaws.com:8443/stream-transcription-websocket"
           "?language-code=hi-IN&media-encoding=pcm&sample-rate=16000")
    req = AWSRequest(method="GET", url=url)
    SigV4QueryAuth(creds, "transcribe", REGION, expires=300).add_auth(req)
    return req.url


def understand(text):
    """Bedrock Converse with a forced tool call: the model must answer in the record_reply JSON schema.
    Returns (tool input dict or None, latency ms)."""
    t0 = time.time()
    out = None
    try:
        r = aws("bedrock-runtime").converse(
            modelId=MODEL, system=[{"text": core.SYSTEM_PROMPT}],
            messages=[{"role": "user", "content": [{"text": text or "(silence)"}]}],
            toolConfig=core.TOOL, inferenceConfig={"maxTokens": 300, "temperature": 0})
        out = next(b["toolUse"]["input"] for b in r["output"]["message"]["content"] if "toolUse" in b)
    except Exception as e:  # no model access, throttled, bad output: decide() falls back to rules
        print("bedrock fallback:", repr(e))
        metric("ModelFallback")
    ms = int((time.time() - t0) * 1000)
    metric("ModelLatency", ms, unit="Milliseconds")
    return out, ms


def hear(wav):
    """Speech-to-text with an audio model on Bedrock (Mistral Voxtral) for when Transcribe streaming is not
    available, e.g. AWS Free plan accounts. Returns (transcript or None, latency ms)."""
    t0 = time.time()
    text = None
    try:
        body = {"messages": [{"role": "user", "content": [
            {"type": "input_audio", "input_audio": {"data": base64.b64encode(wav).decode(), "format": "wav"}},
            {"type": "text", "text": core.HEAR_PROMPT}]}], "max_tokens": 200, "temperature": 0}
        r = json.loads(aws("bedrock-runtime").invoke_model(modelId=HEAR_MODEL, body=json.dumps(body))["body"].read())
        text = (r["choices"][0]["message"]["content"] or "").strip()
    except Exception as e:  # no model access, throttled, bad output: the phone falls back to typing
        print("hear failed:", repr(e))
        metric("HearFailed")
    ms = int((time.time() - t0) * 1000)
    metric("HearLatency", ms, unit="Milliseconds")
    return text, ms


def start_escalation(hid, night):
    aws("stepfunctions").start_execution(stateMachineArn=os.environ["ESCALATION_ARN"],
                                         name=f"{hid}-{night}-{int(time.time())}",
                                         input=json.dumps({"hh": hid, "night": night}))


def task_success(token, output):
    aws("stepfunctions").send_task_success(taskToken=token, output=json.dumps(output))


def voice_call(call):
    """Voice call service adapter. 'browser': the phone page polls /api/call and rings itself."""
    provider = os.environ.get("VOICE_PROVIDER", "browser")
    if provider != "browser":
        raise NotImplementedError(f"voice provider {provider}")


# ---------------------------------------------------------------- scheduled: plan and dial
def mask(phone):
    return phone[:3] + " ••••• ••" + phone[-3:] if len(phone) > 6 else "•••"


def plan(event, context=None):
    """21:30: score tonight, create one call per at-risk home (idempotent), queue them.
    22:15: re-queue homes that did not answer or did not commit, up to MAX_ATTEMPTS."""
    night, pass_ = core.night_of(), event.get("pass", "first")
    jobs = []
    if pass_ == "first":
        rows = core.fetch_tonight()
        STORE.put_risk(night, rows)
        for r in rows:
            if r["risk"] == "safe":
                continue
            for h in STORE.households_in(r["district"]):
                if h.get("role", "home") != "home":
                    continue
                item = {"status": "queued", "attempts": 1, "turn": 0, "role": "home", "name": h.get("name", ""),
                        "district": r["district"], "phone": mask(h["phone"]), "min_c": r["min_c"], "risk": r["risk"]}
                if STORE.create_call(h["id"], night, item,
                                     f"queued: {r['district']} low {r['min_c']}°C, risk {r['score']:.2f} {r['risk']}"):
                    jobs.append({"hh": h["id"], "night": night, "attempt": 1})
    else:
        for c in STORE.calls(night):
            n = int(c.get("attempts", 1))
            if c.get("role") == "home" and c["status"] in RETRYABLE and n < MAX_ATTEMPTS:
                if STORE.update_call(c["hid"], night, expect=[c["status"]], status="queued", attempts=n + 1, turn=0,
                                     event=f"retry queued (was {c['status']})"):
                    jobs.append({"hh": c["hid"], "night": night, "attempt": n + 1})
    enqueue(jobs)
    metric("CallsQueued", len(jobs), Pass=pass_)
    return {"night": night, "pass": pass_, "queued": len(jobs)}


def enqueue(jobs):
    q = os.environ.get("QUEUE_URL")
    if not q:  # local server and tests: dial inline
        return dial({"Records": [{"messageId": str(i), "body": json.dumps(j)} for i, j in enumerate(jobs)]})
    for i in range(0, len(jobs), 10):
        r = aws("sqs").send_message_batch(QueueUrl=q, Entries=[
            {"Id": str(n), "MessageBody": json.dumps(j)} for n, j in enumerate(jobs[i:i + 10])])
        if r.get("Failed"):
            raise RuntimeError(f"SQS rejected {len(r['Failed'])} messages")


def dial(event, context=None):
    """SQS is at-least-once. The conditional queued -> ringing write makes each delivery ring at most once;
    failures are reported per message so only they are retried (and land in the DLQ after 3 tries)."""
    failures = []
    for rec in event["Records"]:
        try:
            j = json.loads(rec["body"])
            c = STORE.update_call(j["hh"], j["night"], expect=["queued"], status="ringing",
                                  event=f"call {j['attempt']}: ringing")
            if c is None:
                metric("DuplicateDelivery")
                continue
            voice_call(c)
            metric("CallsPlaced")
        except Exception as e:
            print("dial failed", rec.get("messageId"), repr(e))
            failures.append({"itemIdentifier": rec["messageId"]})
    return {"batchItemFailures": failures}


# ---------------------------------------------------------------- Step Functions tasks
def escalation(event, context=None):
    hid, night = event["hh"], event["night"]
    hh = STORE.household(hid) or {}
    if event["task"] == "notify":
        nid = hh.get("neighbour")
        nb = STORE.household(nid) if nid else None
        if not nb:
            raise RuntimeError("NoNeighbourRegistered")  # state machine catches this and escalates
        fields = {"status": "neighbour_ringing", "alert_for": hid, "alert_name": hh.get("name", ""),
                  "token": event["token"]}
        note = f"emergency call: {hh.get('name', hid)} reported symptoms"
        if not STORE.create_call(nid, night, {**fields, "role": "neighbour", "name": nb.get("name", ""),
                                              "district": nb["district"], "phone": mask(nb["phone"]),
                                              "attempts": 1, "turn": 0}, note):
            STORE.update_call(nid, night, event=note, **fields)
        STORE.update_call(hid, night, status="neighbour_ringing",
                          event=f"Step Functions: calling neighbour {nb.get('name', nid)}, waiting for acknowledgement")
        metric("NeighbourCalled")
        return {"neighbour": nid}
    if event["task"] == "escalate":
        STORE.update_call(hid, night, status="health_worker",
                          event="no acknowledgement in 2 min: ASHA worker and 112 alerted")
        metric("HealthWorkerEscalation")
        return {"escalated": hid}
    raise ValueError(event["task"])


# ---------------------------------------------------------------- HTTP
def resp(code, body):
    return {"statusCode": code, "headers": {"content-type": "application/json", "cache-control": "no-store"},
            "body": json.dumps(body, default=_plain, ensure_ascii=False)}


def is_admin(headers):
    expected = os.environ.get("ADMIN_TOKEN", "")
    return bool(expected) and hmac.compare_digest(headers.get("x-admin-token", ""), expected)


PUBLIC = ["hid", "name", "district", "phone", "role", "status", "attempts", "turn", "heard", "intent", "source",
          "confidence", "gist", "symptoms", "latency_ms", "timeline", "alert_for", "alert_name", "min_c", "risk"]


def public(c):
    return {k: c[k] for k in PUBLIC if k in c}  # never the task token


def api(event, context=None):
    method = event["requestContext"]["http"]["method"]
    path = event.get("rawPath", "/")
    q = event.get("queryStringParameters") or {}
    headers = {k.lower(): v for k, v in (event.get("headers") or {}).items()}
    raw = event.get("body") or ""
    if event.get("isBase64Encoded"):
        raw = base64.b64decode(raw).decode()
    try:
        data = json.loads(raw) if raw else {}
    except ValueError:
        return resp(400, {"error": "body must be JSON"})
    night = core.night_of()

    if path == "/api/state":
        return resp(200, {"night": night, "clock": clock(), "risk": STORE.risk(night),
                          "calls": sorted((public(c) for c in STORE.calls(night)), key=lambda c: c["hid"])})

    if path == "/api/run" and method == "POST":
        if not is_admin(headers):
            return resp(403, {"error": "admin token required"})
        if data.get("reset"):  # demo re-takes
            for c in STORE.calls(night):
                STORE.delete_call(c["hid"], night)
        return resp(200, plan({"pass": data.get("pass", "first")}))

    if path == "/api/households" and method == "POST":
        if not is_admin(headers):
            return resp(403, {"error": "admin token required"})
        h = {"id": str(data.get("id") or int(time.time() * 1000)), "name": str(data.get("name", ""))[:60],
             "phone": str(data.get("phone", "")), "district": data.get("district"),
             "role": data.get("role", "home"), "neighbour": str(data.get("neighbour", ""))}
        if (h["district"] not in core.HINDI_NAME or not re.fullmatch(r"\+\d{10,15}", h["phone"])
                or h["role"] not in ("home", "neighbour") or not re.fullmatch(r"[a-z0-9-]{1,40}", h["id"])):
            return resp(400, {"error": "need id [a-z0-9-], phone +91..., a listed district, role home|neighbour"})
        STORE.put_household(h)
        return resp(200, {"id": h["id"]})

    # ----- the phone
    hid = q.get("hh", "")
    if not re.fullmatch(r"[a-z0-9-]{1,40}", hid):
        return resp(400, {"error": "hh required"})
    hh = STORE.household(hid)
    if not hh:
        return resp(404, {"error": "unknown household"})
    c = STORE.call(hid, night) or {}
    status = c.get("status", "idle")

    if path == "/api/call":
        return resp(200, {"status": status, "name": hh.get("name"), "district": hh["district"],
                          "hi": core.HINDI_NAME[hh["district"]], "role": hh.get("role", "home"),
                          "alert_name": c.get("alert_name", ""), "min_c": c.get("min_c")})

    if path == "/api/answer" and method == "POST":
        if c.get("role") == "neighbour" and status == "neighbour_ringing":
            STORE.update_call(hid, night, expect=["neighbour_ringing"], event="neighbour answered")
            text = core.SAY["neighbour"].format(name=c.get("alert_name", ""))
            return resp(200, {"mode": "neighbour", "text": text, "audio": speech(text)})
        if not STORE.update_call(hid, night, expect=["ringing"], status="in_call", turn=1,
                                 event="answered, safety message played"):
            return resp(409, {"error": "not ringing"})
        text = core.message(c["district"], float(c["min_c"]))
        return resp(200, {"mode": "home", "text": text, "audio": speech(text)})

    if path == "/api/decline" and method == "POST":
        STORE.update_call(hid, night, expect=["ringing"], status="no_answer", event="not answered")
        return resp(200, {"ok": True})

    if path == "/api/listen":
        if status != "in_call":
            return resp(409, {"error": "not in a call"})
        return resp(200, {"url": transcribe_url(), "language": "hi-IN", "sample_rate": 16000})

    if path == "/api/hear" and method == "POST":
        if status != "in_call":
            return resp(409, {"error": "not in a call"})
        try:
            wav = base64.b64decode(str(data.get("audio", "")), validate=True)
        except ValueError:
            wav = b""
        if not (wav[:4] == b"RIFF" and wav[8:12] == b"WAVE" and len(wav) <= MAX_WAV):
            return resp(400, {"error": "audio must be base64 WAV, 16 kHz mono, at most 12 s"})
        text, ms = hear(wav)
        if text is None:
            return resp(502, {"error": "could not transcribe"})
        return resp(200, {"text": text[:500], "latency_ms": ms})

    if path == "/api/reply" and method == "POST":
        if status != "in_call":
            return resp(409, {"error": "not in a call"})
        text = str(data.get("text", ""))[:500]
        model, ms = understand(text)
        intent, source = core.decide(text, model)
        turn = int(c.get("turn", 1))
        listen_again = intent in core.FOLLOW_UP and turn < 2
        say = core.SAY[intent] if (listen_again or intent in ("done", "symptoms")) else core.SAY["final"]
        conf = float(model["confidence"]) if model and "confidence" in model else None
        symptoms = (model or {}).get("symptoms") or core.symptom_hits(text)
        tag = f"{source}{f', {conf:.2f}' if conf is not None else ''}, {ms} ms"
        if not STORE.update_call(hid, night, expect=["in_call"], status="in_call" if listen_again else intent,
                                 turn=turn + 1, heard=text, intent=intent, source=source, confidence=conf or 0,
                                 gist=(model or {}).get("gist", ""), symptoms=symptoms, latency_ms=ms,
                                 event=f'turn {turn}: "{text[:80]}" -> {intent} ({tag})'):
            return resp(409, {"error": "call changed state"})
        metric("Outcome", Intent=intent, Source=source)
        if intent == "symptoms":
            start_escalation(hid, night)
            metric("Escalations")
        return resp(200, {"intent": intent, "source": source, "confidence": conf, "latency_ms": ms,
                          "symptoms": symptoms, "gist": (model or {}).get("gist", ""), "text": say,
                          "audio": speech(say), "listen_again": listen_again})

    if path == "/api/ack" and method == "POST":
        if status != "neighbour_ringing" or not c.get("token"):
            return resp(409, {"error": "no active alert"})
        try:
            task_success(c["token"], {"ack": hid})
        except Exception as e:  # TaskTimedOut: Step Functions already escalated
            print("ack too late:", repr(e))
            return resp(409, {"error": "alert already escalated"})
        STORE.update_call(hid, night, expect=["neighbour_ringing"], status="neighbour_going", token="",
                          event="acknowledged: on the way")
        STORE.update_call(c["alert_for"], night, status="neighbour_going",
                          event=f"{hh.get('name', 'neighbour')} acknowledged, on the way")
        metric("NeighbourAck")
        return resp(200, {"ok": True})

    return resp(404, {"error": "not found"})
