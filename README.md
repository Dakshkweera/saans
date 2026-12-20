# साँस · Saans

**One phone call, only on the nights that kill, at the moment it matters: bedtime.**

Saans is a carbon-monoxide prevention system for rural north India. Every evening it scores tonight's forecast for every district. On dangerous nights it calls every registered home in Hindi just before bedtime and listens to the answer. If anyone in the home sounds unwell, it wakes a neighbour.

![Saans dashboard during an escalation: map, live calls, two phones](docs/escalation.jpg)
*Local run (`python local.py`): Bashir mentions dizziness, the call is classified as **symptoms**, Step Functions rings his neighbour Gulzar, and Gulzar acknowledges.*

---

## The problem

Every winter, families across Kashmir, Himachal and the north Indian plains bring an angithi (a coal brazier), a coal stove or a gas heater into the room. They shut the door and window against the cold and go to sleep. Carbon monoxide has no smell, and whole families die without waking.

- **Faridabad, January 2026:** a couple and their four-year-old son died in a rented room with a coal heater by the bed ([Hindustan Times](https://www.hindustantimes.com/cities/gurugram-news/couple-4-year-old-son-die-in-f-bad-after-inhaling-co2-from-heater-101768329608873.html)).
- **Jammu and Kashmir, last winter:** 19 deaths in six incidents over three weeks, including six members of one family in Kathua. Two more deaths came this month, before Chillai Kalan, the harshest 40 days of the Kashmiri winter, had even begun ([ETV Bharat, 19 Dec 2026](https://www.etvbharat.com/en/state/suffocation-incidents-in-jammu-kashmir-set-alarm-bells-ringing-enn26121902373)).

## The insight

1. **Everyone in the room is asleep**, so an alert after the fact reaches nobody. Only an action taken *before* sleep saves them: put the angithi outside, or open a window.
2. **Daily advisories don't change behaviour.** They arrive every day and at the wrong time, so people learn to ignore them. Saans calls **only on nights cold enough that families seal the room**, and only **at bedtime**.
3. **The people at risk own feature phones, not smartphones.** The channel is an ordinary voice call in Hindi. There is no app to install and nothing to read.
4. **The answer carries information.** "Haan rakh di, par chakkar aa raha hai" ("yes, I moved it, but I feel dizzy") is not a yes; it is an early sign of carbon-monoxide poisoning. Saans listens, understands mixed Hindi and English, and escalates.

## Architecture

```mermaid
flowchart LR
  subgraph Night["Every night, Asia/Kolkata"]
    S1["EventBridge Scheduler<br/>21:30 first call<br/>22:15 retry"]
  end
  S1 --> P["λ planner<br/>risk model"]
  OM[("Open-Meteo<br/>hourly forecast")] --> P
  P -->|"query gsi1 by district"| DB[("DynamoDB<br/>single table")]
  P -->|"SendMessageBatch"| Q[["SQS dial queue<br/>+ DLQ"]]
  Q -->|"max concurrency 5<br/>partial batch failures"| D["λ dialer<br/>idempotent"]
  D --> V(("Voice call<br/>service"))
  V --> PH["Phone"]
  PH -->|"answer"| A["λ api<br/>Function URL"]
  A --> PO["Amazon Polly<br/>neural hi-IN"] --> S3[("S3 audio cache<br/>content-addressed")]
  PH -.->|"presigned WebSocket<br/>16 kHz PCM"| TR["Amazon Transcribe<br/>streaming hi-IN"]
  PH -->|"transcript"| A
  A -->|"Converse + forced tool call"| BR["Amazon Bedrock<br/>Nova Lite"]
  A -->|"symptoms"| SF["Step Functions<br/>escalation"]
  SF --> E["λ escalation"] --> NB["Neighbour's phone<br/>task token"]
  SF -->|"no ack in 2 min"| HW["ASHA worker + 112"]
  CF["CloudFront"] --> S3
  CF -->|"/api/*"| A
  DASH["District dashboard<br/>Amazon Location map"] --> CF
  CW["CloudWatch metrics, alarms → SNS<br/>X-Ray traces"]
  A -.-> CW
  SF -.-> CW
```

Everything is a single CloudFormation stack ([`infra/template.yaml`](infra/template.yaml), 27 resources, passes `cfn-lint`).

| AWS service | What it does in Saans | Why this one |
|---|---|---|
| **EventBridge Scheduler** | Runs the first call at 21:30 and the retry at 22:15 | Native `Asia/Kolkata` time zone, so there's no UTC arithmetic and no daylight-saving edge cases |
| **Lambda** ×4 (arm64) | `api`, `planner`, `dialer`, `escalation`: one code package, four entry points | Each function has its own timeout, memory and trigger; arm64 is cheaper per GB-second |
| **SQS + DLQ** | Fans tonight's calls out to the dialer | Buffers between "who to call" and the rate a telecom gateway accepts; `MaximumConcurrency` caps concurrent dials |
| **DynamoDB** | Households, one call record per home per night, tonight's risk | Single-table design with two GSIs; conditional writes make every state change race-safe; TTL expires call data after 30 days |
| **Amazon Polly** (neural, `hi-IN`, Kajal) | Speaks the bedtime message and the replies | Natural Hindi; the output is cached in S3 by content hash |
| **Amazon Transcribe streaming** (`hi-IN`) | Hears the reply as it is spoken | The browser streams audio directly over a presigned WebSocket, so no audio passes through our servers |
| **Amazon Bedrock** (Nova Lite, APAC inference profile) | Classifies the reply into one of 5 intents, with a confidence and a list of symptoms | A forced tool call returns schema-valid JSON every time; a small model keeps latency low |
| **Step Functions** | Escalation: ring the neighbour, wait for acknowledgement, otherwise alert the health worker | `waitForTaskToken` with a 2-minute timeout models "a human must confirm" exactly |
| **S3 + CloudFront** | Hosts the dashboard and phone, serves cached audio, proxies `/api/*` | One origin for everything (no CORS); S3 stays private through Origin Access Control; India edge locations |
| **Amazon Location Service** | Dark vector basemap for the dashboard | Uses `political-view=IND`, so Jammu & Kashmir and Ladakh are drawn as India officially maps them |
| **CloudWatch + SNS + X-Ray** | Metrics in Embedded Metric Format, three alarms, end-to-end traces | Shows what happens tonight without adding any metric API calls on the hot path |

### The voice call service

In the real deployment, the last mile of the call goes through an Indian telecom voice gateway (with DLT registration), so a ₹1,000 feature phone is enough. In this prototype a browser page ([`web/phone.html`](web/phone.html)) plays that role. It rings when the dialer marks the call `ringing`, plays the Polly audio, and streams the microphone to Transcribe. The backend talks to the phone only through `voice_call()` and the `/api/answer`, `/api/reply` and `/api/decline` endpoints. A telecom adapter replaces the page without changing anything else.

## A night, step by step

```mermaid
sequenceDiagram
  autonumber
  participant SCH as Scheduler 21:30 IST
  participant PL as λ planner
  participant Q as SQS
  participant DI as λ dialer
  participant PH as Phone (Bashir)
  participant API as λ api
  participant TR as Transcribe
  participant BR as Bedrock
  participant SF as Step Functions
  participant NB as Phone (Gulzar)
  SCH->>PL: {"pass": "first"}
  PL->>PL: score 72 districts (hourly forecast 20:00→08:00)
  PL->>Q: one message per home in severe/danger districts
  Q->>DI: batch of 10
  DI->>DI: conditional write queued → ringing
  PH->>API: answer
  API-->>PH: cached Polly mp3: "आज रात श्रीनगर में पारा माइनस 4 डिग्री तक गिरेगा… क्या आप अंगीठी बाहर रख देंगे?"
  PH->>TR: 16 kHz PCM over presigned WebSocket
  TR-->>PH: partial + final transcript (hi-IN)
  PH->>API: "हाँ रख दी, पर थोड़ा चक्कर आ रहा है"
  API->>BR: Converse, toolChoice=record_reply
  BR-->>API: {intent: done, confidence: 0.9}
  API->>API: safety layer: "चक्कर" matched → symptoms
  API-->>PH: "अभी सबको उठाइए और तुरंत बाहर खुली हवा में जाइए…"
  API->>SF: StartExecution
  SF->>NB: notify (task token), status neighbour_ringing
  NB->>API: "मैं जा रहा हूँ"
  API->>SF: SendTaskSuccess
  Note over SF: no ack within 120 s → AlertHealthWorker
```

## Risk model

**Coverage:** 72 districts across the cold belt: Ladakh, Jammu & Kashmir, Himachal, Uttarakhand, Punjab, Haryana, Uttar Pradesh, Bihar, the Jharkhand coal belt, Rajasthan and Madhya Pradesh. All of them are scored every night; only those at severe or danger risk get calls.

Daily minimum temperature is the wrong signal on its own. What matters is whether, **tonight**, it is cold enough, for long enough, in still enough air, that families seal the room and keep a fire burning, and whether those homes burn solid fuel at all. The planner fetches the hourly forecast for all 72 districts in **one** Open-Meteo request and scores the sleeping window, 20:00 to 08:00. (Today's daily minimum describes the morning that has *already passed*, which is the mistake a naive version makes.)

```
p = σ( −3 + 0.35·(8 − low) + 1.2·cold_hours/13 + 0.6·calm_hours/13 + 0.25·cold_spell + 1.5·solid_fuel )
severe ≥ 0.75   danger ≥ 0.45
```

| Feature | Physical reason |
|---|---|
| `low` | how far tonight's low falls below 8 °C, where people start burning fuel indoors |
| `cold_hours` | hours at or below 8 °C between 20:00 and 08:00, i.e. how long the fire keeps burning |
| `calm_hours` | hours with wind under 6 km/h: still air, doors stay shut, smoke does not clear |
| `cold_spell` | cold nights in the previous three; fuel use and sealing build up through a spell |
| `solid_fuel` | share of homes heating with wood, coal or dung, i.e. the exposure itself |

Each district's score is stored together with its **per-feature contributions to the logit**. The dashboard shows them as reasons ("13 h ≤ 8°", "still air", "4th cold night", "85% solid fuel"), so a district officer can see *why* their district is being called tonight.

**Honest limitations.** The weights are hand-set from these mechanisms, not fitted to data. The solid-fuel share per district is a rough estimate in this prototype. The next step is to replace it with the Census 2011 district fuel-use tables, then fit the weights on district-night incident counts (police and hospital CO cases). The feature pipeline does not change.

## Understanding the reply

The call is a short, two-turn conversation driven by a state machine stored on the call record:

```mermaid
stateDiagram-v2
  [*] --> queued: planner (conditional create)
  queued --> ringing: dialer (conditional)
  ringing --> no_answer: declined / unanswered
  ringing --> in_call: answered → safety message
  in_call --> in_call: later / refused / confused (turn 1) → follow-up question
  in_call --> done
  in_call --> later: turn 2
  in_call --> refused: turn 2
  in_call --> confused: turn 2
  in_call --> symptoms
  symptoms --> neighbour_ringing: Step Functions notify
  neighbour_ringing --> neighbour_going: neighbour acknowledges (task token)
  neighbour_ringing --> health_worker: 120 s timeout / no neighbour
  no_answer --> queued: 22:15 retry
  later --> queued: 22:15 retry
  refused --> queued: 22:15 retry
  confused --> queued: 22:15 retry
```

1. **Listening.** The phone opens a WebSocket to Amazon Transcribe streaming. The URL is presigned by the API (SigV4 query auth, 5-minute expiry), so the browser never holds AWS credentials. Audio is downsampled to 16 kHz, converted to 16-bit PCM and wrapped in AWS event-stream frames (prelude, headers, payload, two CRC32 checksums). The framing is implemented by hand in about 20 lines of JavaScript and verified byte-for-byte against botocore's decoder. Partial results render live; the turn ends 1.3 s after the last final result.
2. **Understanding.** Bedrock `Converse` with `toolChoice: any` forces the model to call `record_reply`. Its JSON schema allows `intent ∈ {done, later, refused, confused, symptoms}` plus `confidence`, `symptoms[]` and a one-line English `gist`. Temperature is 0. Because the answer is a tool call, it never needs to be parsed out of free text.
3. **Safety layer** ([`core.decide`](app/core.py)), which the model cannot override:
   - **A symptom word always escalates.** A regular-expression lexicon covers Devanagari and romanised Hinglish, up to two words between body part and complaint ("सिर में बहुत दर्द"), and spelling variants from speech-to-text. Text is normalised first: nukta, chandrabindu → anusvara, case and spacing.
   - **An unsure "yes" is not a yes.** `done` with confidence below 0.6 becomes `confused`, and the call asks again.
   - **Model failure never loses a call.** If Bedrock is throttled, unreachable or returns no tool call, keyword rules classify the reply, and a `ModelFallback` metric fires an alarm.
   - **Negations are escalated on purpose.** "Chakkar wakkar kuch nahi" ("no dizziness at all") still matches. A false alarm costs a neighbour a knock on the door; a miss costs a family.

## Evaluation

[`eval/replies.jsonl`](eval/replies.jsonl) holds 63 replies, written and labelled by the author, in Devanagari, romanised Hinglish and English, plus silence. Twenty-two of them describe symptoms, many indirectly ("अम्मी उठ नहीं रही हैं", "sar bhaari hai", "बच्चा सुस्त पड़ा है"). It also includes two negated symptoms as deliberate traps. The metric that matters is **symptom recall**.

```
python eval/run_eval.py            # rules only, offline
python eval/run_eval.py --model    # rules vs Bedrock alone vs Saans' fused decision, with p50/p95 latency
```

| Classifier | Accuracy | Symptom recall | Symptom precision |
|---|---|---|---|
| Keyword rules only (offline fallback) | 76.2% | 81.8% (18/22) | 90.0% |
| Bedrock alone | run `--model` after deploy | | |
| **Saans: Bedrock + safety layer** | run `--model` after deploy | | |

The four symptom replies the rules miss are paraphrases: "my head is spinning", "थोड़ा भारी भारी लग रहा है सर", "aankhen jal rahi hain aur kamzori…", "बच्चा… सुस्त पड़ा है". That gap is exactly why the model is in the loop. I did not widen the rules to fit this test set.

## Reliability

- **Exactly-once ringing on an at-least-once queue.** SQS can deliver a message twice. The dialer moves a call from `queued` to `ringing` with a DynamoDB `ConditionExpression`, so a duplicate delivery is a no-op and counts toward a `DuplicateDelivery` metric.
- **Partial batch failures.** The dialer returns `batchItemFailures`, so only the failed messages are retried. After 3 receives a message goes to the DLQ, and an alarm fires on the first message there.
- **Idempotent planning.** One call record per home per night is created with `attribute_not_exists(pk)`, so rerunning the planner never calls a home twice.
- **Race-safe transitions.** Every status change names the states it is allowed to come from, so double taps, late callbacks and retries cannot move a call backwards.
- **Single-use task tokens.** The neighbour's acknowledgement calls `SendTaskSuccess` once, then clears the token. A tap after the 120-second timeout gets "already escalated", because Step Functions has already moved on.
- **Night boundary.** A "night" runs from 07:00 to 07:00 IST, so a call or retry after midnight still belongs to the evening it started.
- **Tests.** [`test_handler.py`](test_handler.py) runs the whole night offline against an in-memory store with the same contract as DynamoDB: planning, duplicate delivery, a two-turn dialogue, low-confidence handling, the safety-rule override, the neighbour and timeout paths, the model-down fallback, the retry pass and the demo reset. CI runs it on every push with `cfn-lint` and the rules evaluation.

### Data model (single table)

| pk | sk | Item | Index |
|---|---|---|---|
| `HH#<id>` | `PROFILE` | name, phone, district, role, neighbour | `gsi1`: `DIST#<district>` → who to call when a district turns severe |
| `HH#<id>` | `CALL#<night>` | status, turn, attempts, transcript, intent, source, confidence, symptoms, latency, timeline | `gsi2`: `NIGHT#<night>` → live dashboard and retry pass |
| `RISK` | `NIGHT#<night>` | scored forecast with per-feature contributions | |

Phone numbers are masked when the call record is written, so the dashboard never receives them. Call and risk items expire after 30 days through TTL.

## Cost at scale

Back-of-envelope figures for 1,00,000 homes on one severe night, at AWS list prices (us-east-1, when written; ap-south-1 may differ slightly):

| | Without engineering | Saans |
|---|---|---|
| Polly | 100,000 personalised messages × ~400 characters = 40M characters ≈ **$640** | One message per at-risk district, content-addressed and cached: ≤ 72 × ~400 characters ≈ **$0.46** |
| Transcribe streaming | | billed per second with a 15 s minimum per stream ≈ 25,000 min × $0.024 ≈ **$600** |
| Bedrock Nova Lite | | ~700 input + 80 output tokens per reply ≈ **$6** |
| Lambda, SQS, DynamoDB, Step Functions | | a few dollars |

The deliberate design choice is that **personalisation happens at district level**. Every home in Kupwara hears the same sentence, with Kupwara's name and tonight's temperature, so Polly runs once per district per night and CloudFront serves the cached mp3 to every other call. AWS spend per call stays under one US cent; the telecom minute is the real cost.

## Security and privacy

- **The admin API** (start calls, reset, register households) requires a token, compared in constant time.
- **Inputs are validated at the boundary:** household IDs must match `[a-z0-9-]`, phones must be in `+91…` format, districts must be from the list, and replies are capped at 500 characters.
- **S3 is private.** It is reachable only through CloudFront Origin Access Control, and every store is encrypted at rest.
- **Transcribe access is temporary.** Each call gets a 5-minute presigned URL scoped to one streaming session.
- **Task tokens never leave the backend.** `/api/state` exposes only an allow-list of fields.
- **The IAM role is scoped** to the table and its indexes, the `audio/` prefix, the dial queue and the escalation state machine.
- **Saans prevents; it does not detect carbon monoxide.** The roadmap's ₹500 CO alarm closes that gap.

## Observability

- **Metrics:** Lambdas log CloudWatch Embedded Metric Format lines, which become metrics with no API calls. They are `CallsQueued`, `CallsPlaced`, `DuplicateDelivery`, `Outcome{Intent,Source}`, `Escalations`, `NeighbourCalled`, `NeighbourAck`, `HealthWorkerEscalation`, `ModelLatency`, `ModelFallback`, `AudioCacheHit` and `AudioSynthesised`.
- **Alarms** (to SNS, with an optional email): any escalation, any message in the DLQ, and Bedrock falling back to rules five times in 5 minutes.
- **X-Ray** tracing is active on all four Lambdas and the state machine.

## Run it

Step-by-step AWS deployment, prerequisites and teardown: **[DEPLOY.md](DEPLOY.md)**.

**Locally, in 30 seconds, without AWS.** Uses the same handler code with an in-memory store. Polly, Transcribe and Bedrock are used if AWS credentials are present; otherwise it falls back to browser speech and a typed reply.

```
python local.py                      # http://127.0.0.1:8787/  (story, ← →)   /control.html   admin token: local
python test_handler.py               # the whole night, offline
python eval/run_eval.py              # reply-understanding evaluation
python app/core.py                   # tonight's real risk for every district
```

**On AWS** (ap-south-1, needs credentials):

```
pip install boto3
python deploy.py                     # package → S3, CloudFormation create/update, site → S3, CloudFront invalidation
python deploy.py seed                # demo households: Bashir (neighbour Gulzar), Shabnam, Tashi, Ramesh, Suresh
python deploy.py run                 # ring tonight's at-risk homes now; open / or /control.html
python deploy.py run reset           # clear tonight and ring again
python eval/run_eval.py --model      # evaluate against the real model
```

## Repository

```
app/core.py          risk model, call script, normalisation, symptom lexicon, decision fusion (stdlib only)
app/handler.py       api · plan · dial · escalation Lambdas, DynamoStore, Polly cache, Transcribe presign, Bedrock
web/                 story page driven by the live system (index), control room (control), phone (Transcribe streaming client)
infra/template.yaml  the whole stack as CloudFormation
deploy.py            package, deploy, publish, seed, run
local.py             local server: in-memory store, in-process escalation timer
eval/                labelled replies and the evaluation harness
test_handler.py      end-to-end offline test of a night
```

## From prototype to a real deployment

1. **Telecom adapter.** Connect `voice_call()` to an Indian voice gateway with DLT registration. The webhooks map onto `/api/answer`, `/api/reply` and `/api/decline`.
2. **Enrolment through people already trusted locally:** ASHA workers and panchayat volunteers register households and neighbours, with consent, during winter preparedness drives.
3. **Data:** replace the solid-fuel estimates with Census 2011 district tables, collect district-night incident counts, and fit the risk weights.
4. **Languages:** Kashmiri, Dogri and Punjabi messages. Polly has no voices for these yet, so they would be recorded once per district and cached the same way.
5. **Hardware:** a ₹500 CO alarm that rings the same escalation workflow.

## Who pays

The State Disaster Management Authorities and health departments of J&K, Himachal, Punjab, Haryana and UP already run winter advisories every year; Saans makes those advisories reach people at bedtime. Corporate CSR can fund enrolment. AWS spend is under a cent per call; the telecom minute dominates.

## Built with

Python 3.13, AWS (CloudFormation, EventBridge Scheduler, Lambda, SQS, DynamoDB, Polly, Transcribe, Bedrock, Step Functions, S3, CloudFront, Amazon Location, CloudWatch, SNS, X-Ray), Open-Meteo, MapLibre GL. AI coding assistant: Claude Code.
