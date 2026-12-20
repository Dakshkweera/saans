"""Deploy Saans to AWS with CloudFormation (ap-south-1). Safe to re-run.

  python deploy.py              package Lambda code -> S3, create/update the stack, publish the site to S3,
                                invalidate CloudFront, print the URLs
  python deploy.py seed         demo households: Bashir (Srinagar, neighbour Gulzar), Shabnam, Tashi, Ramesh
  python deploy.py run [reset]  ring tonight's at-risk homes now ("reset" clears tonight for a re-take)

Needs AWS credentials (your AWS credentials file). ADMIN_TOKEN is generated into .env on first run.
"""
import hashlib
import io
import json
import mimetypes
import os
import secrets
import sys
import time
import urllib.request
import zipfile

import boto3
from botocore.exceptions import ClientError, WaiterError

REGION, STACK = "ap-south-1", "saans"
HERE = os.path.dirname(os.path.abspath(__file__))
ENV_PATH = os.path.join(HERE, ".env")
s = boto3.Session(region_name=REGION)


def admin_token():
    env = {}
    if os.path.exists(ENV_PATH):
        for line in open(ENV_PATH, encoding="utf-8"):
            if "=" in line and not line.lstrip().startswith("#"):
                k, v = line.strip().split("=", 1)
                env[k.strip()] = v.strip()
    if not env.get("ADMIN_TOKEN"):
        env["ADMIN_TOKEN"] = secrets.token_urlsafe(24)
        with open(ENV_PATH, "a", encoding="utf-8") as f:
            f.write(f"\nADMIN_TOKEN={env['ADMIN_TOKEN']}\n")
    return env["ADMIN_TOKEN"]


def package():
    """Deterministic zip (fixed timestamps) so the S3 key is a content hash and unchanged code is not redeployed."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in ("core.py", "handler.py"):
            info = zipfile.ZipInfo(f, date_time=(2026, 1, 1, 0, 0, 0))
            info.external_attr = 0o644 << 16
            z.writestr(info, open(os.path.join(HERE, "app", f), "rb").read())
    data = buf.getvalue()
    return data, f"code/{hashlib.sha256(data).hexdigest()[:20]}.zip"


def artifact_bucket(acct):
    name = f"saans-artifacts-{acct}-{REGION}"
    s3 = s.client("s3")
    try:
        s3.head_bucket(Bucket=name)
    except ClientError:
        s3.create_bucket(Bucket=name, CreateBucketConfiguration={"LocationConstraint": REGION})
        s3.put_public_access_block(Bucket=name, PublicAccessBlockConfiguration={
            "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    return name


def outputs():
    st = s.client("cloudformation").describe_stacks(StackName=STACK)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in st.get("Outputs", [])}


def deploy():
    acct = s.client("sts").get_caller_identity()["Account"]
    cfn = s.client("cloudformation")
    bucket = artifact_bucket(acct)
    code, key = package()
    s.client("s3").put_object(Bucket=bucket, Key=key, Body=code)
    print(f"code  s3://{bucket}/{key}")

    params = [{"ParameterKey": "CodeBucket", "ParameterValue": bucket},
              {"ParameterKey": "CodeKey", "ParameterValue": key},
              {"ParameterKey": "AdminToken", "ParameterValue": admin_token()}]
    if os.environ.get("ALERT_EMAIL"):
        params.append({"ParameterKey": "AlertEmail", "ParameterValue": os.environ["ALERT_EMAIL"]})
    kw = dict(StackName=STACK, TemplateBody=open(os.path.join(HERE, "infra", "template.yaml"), encoding="utf-8").read(),
              Parameters=params, Capabilities=["CAPABILITY_IAM"], Tags=[{"Key": "project", "Value": "saans"}])
    try:
        cfn.describe_stacks(StackName=STACK)
        exists = True
    except ClientError:
        exists = False
    try:
        if exists:
            cfn.update_stack(**kw)
            waiter, verb = "stack_update_complete", "updating"
        else:
            cfn.create_stack(**kw, OnFailure="ROLLBACK")
            waiter, verb = "stack_create_complete", "creating"
        print(f"stack {verb} (CloudFront takes ~5-10 min on first create)...")
        cfn.get_waiter(waiter).wait(StackName=STACK, WaiterConfig={"Delay": 15, "MaxAttempts": 160})
    except ClientError as e:
        if "No updates are to be performed" not in str(e):
            raise
        print("stack unchanged")
    except WaiterError:
        events = cfn.describe_stack_events(StackName=STACK)["StackEvents"]
        for ev in events[:15]:
            if "FAILED" in ev["ResourceStatus"]:
                print("FAILED", ev["LogicalResourceId"], ev.get("ResourceStatusReason", ""))
        sys.exit("stack failed, see above")

    out = outputs()
    publish_site(out)
    print(f"\nStory            {out['SiteUrl']}/\nControl room     {out['SiteUrl']}/control.html"
          f"\nBashir's phone   {out['SiteUrl']}/phone.html?hh=bashir\nGulzar's phone   {out['SiteUrl']}/phone.html?hh=gulzar"
          f"\nAdmin token is in {ENV_PATH}")


def publish_site(out):
    """Static site to S3 + a config.json carrying the Amazon Location style URL, then a CloudFront invalidation."""
    s3 = s.client("s3")
    key = s.client("location").describe_key(KeyName=out["MapKeyName"])["Key"]
    style = (f"https://maps.geo.{REGION}.amazonaws.com/v2/styles/Monochrome/descriptor"
             f"?key={key}&color-scheme=Dark&political-view=IND")
    files = {"config.json": json.dumps({"mapStyle": style}).encode()}
    web = os.path.join(HERE, "web")
    for f in os.listdir(web):
        files[f] = open(os.path.join(web, f), "rb").read()
    for name, body in files.items():
        s3.put_object(Bucket=out["SiteBucket"], Key=name, Body=body, CacheControl="no-cache",
                      ContentType=(mimetypes.guess_type(name)[0] or "application/octet-stream") + "; charset=utf-8")
    s.client("cloudfront").create_invalidation(DistributionId=out["DistributionId"], InvalidationBatch={
        "Paths": {"Quantity": 1, "Items": ["/*"]}, "CallerReference": str(time.time())})
    print(f"site  {len(files)} files published")


def api(path, body):
    url = outputs()["ApiUrl"].rstrip("/")  # straight to the Function URL: works before CloudFront finishes
    req = urllib.request.Request(url + path, data=json.dumps(body).encode(),
                                 headers={"x-admin-token": admin_token(), "content-type": "application/json"})
    with urllib.request.urlopen(req, timeout=120) as r:
        print(r.read().decode())


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "deploy"
    if cmd == "seed":
        # ponytail: placeholder numbers, the prototype's voice service is the browser phone
        for h in ({"id": "gulzar", "name": "Gulzar", "phone": "+910000000002", "district": "Srinagar", "role": "neighbour"},
                  {"id": "bashir", "name": "Bashir", "phone": "+910000000001", "district": "Srinagar", "neighbour": "gulzar"},
                  {"id": "shabnam", "name": "Shabnam", "phone": "+910000000003", "district": "Kupwara"},
                  {"id": "tashi", "name": "Tashi", "phone": "+910000000004", "district": "Kullu"},
                  {"id": "ramesh", "name": "Ramesh", "phone": "+910000000005", "district": "Anantnag"},
                  {"id": "suresh", "name": "Suresh", "phone": "+910000000006", "district": "Gaya"}):
            api("/api/households", h)
    elif cmd == "run":
        api("/api/run", {"pass": "first", "reset": "reset" in sys.argv})
    else:
        deploy()
