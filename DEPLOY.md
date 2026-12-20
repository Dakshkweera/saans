# Deploying Saans

Everything is one CloudFormation stack (`saans`) in **ap-south-1 (Mumbai)**. `deploy.py` packages the code, creates or updates the stack, and publishes the site. Nothing needs to be clicked in the console except model access.

## 0. Run it locally first (no AWS, no keys)

```bash
pip install boto3
python local.py
```

- http://127.0.0.1:8787/ is the story page. Press → to move; screen 3 starts tonight's calls.
- http://127.0.0.1:8787/control.html is the control room.
- http://127.0.0.1:8787/phone.html?hh=bashir is a single phone.
- The admin token is `local`.

Without AWS credentials, the browser speaks the message, you type the reply, and keyword rules classify it. Weather comes from Open-Meteo, which needs no key.

## 1. Prerequisites

| What | Why |
|---|---|
| An AWS account | Free tier covers a demo night |
| Python 3.11+ and `pip install boto3` | `deploy.py` uses only boto3 |
| An IAM user or SSO role with admin rights (or CloudFormation, IAM, Lambda, S3, CloudFront, DynamoDB, SQS, Scheduler, Step Functions, Location, SNS, CloudWatch) | The stack creates all of these |
| Amazon Bedrock model access to **Amazon Nova Lite** in ap-south-1 | Reply understanding. Console → Bedrock → Model access → enable Nova Lite |

## 2. Credentials

Put the key in your AWS credentials file yourself. Never commit it or paste it anywhere else.

```bash
aws configure            # region: ap-south-1
# or edit ~/.aws/credentials (Windows: %USERPROFILE%\.aws\credentials)
```

Check it works:

```bash
python -c "import boto3; print(boto3.client('sts').get_caller_identity()['Account'])"
```

## 3. Deploy

```bash
python deploy.py          # first run ~10 min, mostly CloudFront
```

What it does:

1. Generates an admin token into `.env` (git-ignored) if there isn't one.
2. Zips `app/core.py` and `app/handler.py` deterministically and uploads them to `saans-artifacts-<account>-ap-south-1` under a content hash, so an unchanged build doesn't redeploy.
3. Creates or updates the `saans` stack from `infra/template.yaml` and waits; on failure it prints the stack events that failed.
4. Uploads `web/` to the private site bucket, writes `config.json` with the Amazon Location map style, and invalidates CloudFront.
5. Prints the CloudFront URL.

## 4. Seed and run

```bash
python deploy.py seed     # 6 demo households: Bashir and his neighbour Gulzar (Srinagar), Kupwara, Kullu, Anantnag, Gaya
python deploy.py run      # ring tonight's at-risk homes now
python deploy.py run reset  # clear tonight's calls and ring again (demo re-takes)
```

On its own, EventBridge Scheduler runs the first call at **21:30 IST** and the retry at **22:15 IST** every night.

Open the CloudFront URL. On the story page, screen 3 asks once for the admin token (the value in `.env`).

## 5. Optional

- **Alerts by email:** set `ALERT_EMAIL=you@example.com` in the environment before `python deploy.py`, then confirm the SNS email. You then get the DLQ, escalation and model-fallback alarms.
- **Different model:** change the `BedrockModel` parameter (default `apac.amazon.nova-lite-v1:0`).
- **Model evaluation:** `python eval/run_eval.py --model` compares rules, the model and the fused decision on the 63 labelled replies and writes `eval/results.json`.

## 6. Checks

```bash
python app/core.py --offline   # risk model self-check
python test_handler.py         # full night offline: idempotency, escalation, retries
python eval/run_eval.py        # rules-only accuracy and symptom recall
cfn-lint -t infra/template.yaml --regions ap-south-1
```

CI runs all four on every push.

## 7. Tear down

```bash
aws cloudformation delete-stack --stack-name saans --region ap-south-1
```

The DynamoDB table is kept on delete (`DeletionPolicy: Retain`) so call history isn't lost by accident. Delete it, and empty and delete the two S3 buckets, by hand if you want everything gone.

## Troubleshooting

| Symptom | Fix |
|---|---|
| `AccessDeniedException` from Bedrock | Enable Nova Lite in Bedrock → Model access (ap-south-1). Until then replies fall back to rules and the `ModelFallback` alarm counts them |
| Stack stuck in `ROLLBACK_COMPLETE` | Delete the stack, fix the error `deploy.py` printed, deploy again |
| Map is blank | `config.json` missing: rerun `python deploy.py` to republish the site |
| Phone doesn't ring | Run `python deploy.py run reset`; only households in districts at severe or danger risk tonight are called |
| Mic doesn't work on the phone page | The page must be served over HTTPS (CloudFront is) and the browser must allow the microphone |
