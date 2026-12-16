"""Create (or update) the AWS pipeline. Safe to run again.

    python aws/deploy.py

All tagged project=ai-dispatcher:
  S3 bucket       dd-<account>-<region>: company/locations.json, company/matrix.json, code/dispatcher.zip
  DynamoDB        dd_jobs  (day + job_id; also the spend counter)   dd_plans (plans, morning changes)
  Lambda x5       dd-api, dd-agent, dd-matrix, dd-solve, dd-save  (one zip, OR-Tools inside)
  Step Functions  dd-plan-day: matrix -> solve -> save
  API Gateway     HTTP API dd-api, IAM-signed requests only, 2 requests/second
  IAM roles       dd-api-role, dd-agent-role, dd-plan-role (least privilege), dd-sfn-role
Nothing runs or bills while idle. Remove everything with: python aws/teardown.py
"""
import io
import json
import os
import sys
import time
import zipfile
from pathlib import Path

import boto3
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from dispatch import llm

llm.load_env()
REGION = os.environ.get("AWS_REGION", "us-east-2")
PROJECT = "ai-dispatcher"
TAG = {"Key": "project", "Value": PROJECT}
ACCOUNT = boto3.client("sts", region_name=REGION).get_caller_identity()["Account"]
BUCKET = f"dd-{ACCOUNT}-{REGION}"
JOBS, PLANS = "dd_jobs", "dd_plans"
FUNCS = {"dd-api": ("handlers.api", 30, 512, "dd-api-role"), "dd-agent": ("handlers.agent", 300, 1024, "dd-agent-role"),
         "dd-matrix": ("handlers.matrix", 120, 512, "dd-plan-role"), "dd-solve": ("handlers.solve", 60, 1024, "dd-plan-role"),
         "dd-save": ("handlers.save", 15, 256, "dd-plan-role")}
SM_NAME, SFN_ROLE, API_NAME = "dd-plan-day", "dd-sfn-role", "dd-api"
SM_ARN = f"arn:aws:states:{REGION}:{ACCOUNT}:stateMachine:{SM_NAME}"
CLAUDE = ("us.anthropic.claude-haiku-4-5-20251001-v1:0", "anthropic.claude-haiku-4-5-20251001-v1:0")
DEPS = ROOT / "build" / "lambda"  # Linux ARM wheels unpacked: ortools, protobuf, absl-py, immutabledict

s3 = boto3.client("s3", region_name=REGION)
ddb = boto3.client("dynamodb", region_name=REGION)
iam = boto3.client("iam")
lam = boto3.client("lambda", region_name=REGION)
sfn = boto3.client("stepfunctions", region_name=REGION)
apigw = boto3.client("apigatewayv2", region_name=REGION)


def ok_if(codes, fn, *a, **k):
    try:
        return fn(*a, **k)
    except ClientError as e:
        if e.response["Error"]["Code"] not in codes:
            raise


def bucket():
    ok_if(("BucketAlreadyOwnedByYou",), s3.create_bucket, Bucket=BUCKET,
          CreateBucketConfiguration={"LocationConstraint": REGION})
    s3.put_public_access_block(Bucket=BUCKET, PublicAccessBlockConfiguration={
        "BlockPublicAcls": True, "IgnorePublicAcls": True, "BlockPublicPolicy": True, "RestrictPublicBuckets": True})
    s3.put_bucket_tagging(Bucket=BUCKET, Tagging={"TagSet": [TAG]})
    for f in ["locations.json", "matrix.json"]:
        try:
            s3.head_object(Bucket=BUCKET, Key=f"company/{f}")  # never overwrite: AWS may have added locations
        except ClientError:
            s3.upload_file(str(ROOT / "data" / f), BUCKET, f"company/{f}")
    print("bucket", BUCKET)


def tables():
    specs = {JOBS: [("day", "HASH"), ("job_id", "RANGE")], PLANS: [("pk", "HASH")]}
    for name, keys in specs.items():
        ok_if(("ResourceInUseException",), ddb.create_table, TableName=name, BillingMode="PAY_PER_REQUEST",
              AttributeDefinitions=[{"AttributeName": k, "AttributeType": "S"} for k, _ in keys],
              KeySchema=[{"AttributeName": k, "KeyType": t} for k, t in keys], Tags=[TAG])
        ddb.get_waiter("table_exists").wait(TableName=name)
    print("tables", JOBS, PLANS)


def role(name, service, policy):
    trust = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Principal": {"Service": service},
                                                     "Action": "sts:AssumeRole"}]}
    created = ok_if(("EntityAlreadyExists",), iam.create_role, RoleName=name,
                    AssumeRolePolicyDocument=json.dumps(trust), Tags=[TAG])
    iam.put_role_policy(RoleName=name, PolicyName="least-privilege",
                        PolicyDocument=json.dumps({"Version": "2012-10-17", "Statement": policy}))
    if created:
        time.sleep(10)
    return iam.get_role(RoleName=name)["Role"]["Arn"]


def code_zip():
    if not (DEPS / "ortools").exists():
        sys.exit("Missing build/lambda. See README: download the Linux ARM wheels for ortools first.")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in DEPS.rglob("*"):
            if f.is_file() and "__pycache__" not in f.parts and ".dist-info" not in str(f):
                z.write(f, f.relative_to(DEPS))
        for f in (ROOT / "dispatch").glob("*.py"):
            z.write(f, f"dispatch/{f.name}")
        z.write(ROOT / "aws" / "handlers.py", "handlers.py")
    s3.put_object(Bucket=BUCKET, Key="code/dispatcher.zip", Body=buf.getvalue())
    print(f"code zip {len(buf.getvalue()) / 1e6:.1f} MB -> s3://{BUCKET}/code/dispatcher.zip")


def functions(roles):
    env = {"Variables": {"BUCKET": BUCKET, "JOBS_TABLE": JOBS, "PLANS_TABLE": PLANS, "AGENT_FUNCTION": "dd-agent",
                         "SPEND_CAP_USD": "1.00", "DISPATCH_DATA": "/tmp/data"}}
    arns = {}
    for name, (handler, timeout, mem, rname) in FUNCS.items():
        cfg = dict(Role=roles[rname], Handler=handler, Timeout=timeout, MemorySize=mem, Environment=env)
        code = {"S3Bucket": BUCKET, "S3Key": "code/dispatcher.zip"}
        try:
            arns[name] = lam.create_function(FunctionName=name, Runtime="python3.12", Code=code, Architectures=["arm64"],
                                             Tags={TAG["Key"]: TAG["Value"]}, **cfg)["FunctionArn"]
        except ClientError as e:
            if e.response["Error"]["Code"] != "ResourceConflictException":
                raise
            arns[name] = lam.update_function_code(FunctionName=name, **code)["FunctionArn"]
            lam.get_waiter("function_updated_v2").wait(FunctionName=name)
            lam.update_function_configuration(FunctionName=name, **cfg)
        lam.get_waiter("function_active_v2").wait(FunctionName=name)
        lam.get_waiter("function_updated_v2").wait(FunctionName=name)
    ok_if(("ResourceConflictException",), lam.put_function_event_invoke_config, FunctionName="dd-agent",
          MaximumRetryAttempts=0)  # a failed agent run is not retried (it would pay again); status stays RUNNING
    print("functions", ", ".join(arns))
    return arns


def task(arn, nxt):
    t = {"Type": "Task", "Resource": "arn:aws:states:::lambda:invoke", "Parameters": {"FunctionName": arn, "Payload.$": "$"},
         "OutputPath": "$.Payload", "Retry": [{"ErrorEquals": ["Lambda.TooManyRequestsException", "Lambda.ServiceException",
                                                               "Lambda.SdkClientException"], "IntervalSeconds": 3,
                                               "MaxAttempts": 3, "BackoffRate": 2}]}
    t.update({"Next": nxt} if nxt else {"End": True})
    return t


def state_machine(arns, role_arn):
    d = {"Comment": "Plan one day: drive times for new addresses -> OR-Tools -> save", "StartAt": "Matrix",
         "States": {"Matrix": task(arns["dd-matrix"], "Solve"), "Solve": task(arns["dd-solve"], "Save"),
                    "Save": task(arns["dd-save"], None)}}
    try:
        sfn.create_state_machine(name=SM_NAME, definition=json.dumps(d), roleArn=role_arn, type="STANDARD",
                                 tags=[{"key": "project", "value": PROJECT}])
    except ClientError as e:
        if e.response["Error"]["Code"] != "StateMachineAlreadyExists":
            raise
        sfn.update_state_machine(stateMachineArn=SM_ARN, definition=json.dumps(d), roleArn=role_arn)
    print("state machine", SM_NAME)


def http_api(api_arn):
    api = next((a for a in apigw.get_apis()["Items"] if a["Name"] == API_NAME), None) or apigw.create_api(
        Name=API_NAME, ProtocolType="HTTP", Tags={TAG["Key"]: TAG["Value"]})
    api_id = api["ApiId"]
    integ = next(iter(apigw.get_integrations(ApiId=api_id)["Items"]), None) or apigw.create_integration(
        ApiId=api_id, IntegrationType="AWS_PROXY", IntegrationUri=api_arn, PayloadFormatVersion="2.0")
    have = {r["RouteKey"] for r in apigw.get_routes(ApiId=api_id)["Items"]}
    for key in ["POST /requests", "POST /changes", "GET /plans/{day}", "GET /changes/{id}"]:
        if key not in have:
            apigw.create_route(ApiId=api_id, RouteKey=key, Target=f"integrations/{integ['IntegrationId']}",
                               AuthorizationType="AWS_IAM")
    throttle = {"ThrottlingBurstLimit": 5, "ThrottlingRateLimit": 2.0}
    if not any(s["StageName"] == "$default" for s in apigw.get_stages(ApiId=api_id)["Items"]):
        apigw.create_stage(ApiId=api_id, StageName="$default", AutoDeploy=True, DefaultRouteSettings=throttle)
    ok_if(("ResourceConflictException",), lam.add_permission, FunctionName="dd-api", StatementId="apigw-invoke",
          Action="lambda:InvokeFunction", Principal="apigateway.amazonaws.com",
          SourceArn=f"arn:aws:execute-api:{REGION}:{ACCOUNT}:{api_id}/*/*")
    print("API", api["ApiEndpoint"], "(IAM-signed only)")
    return api["ApiEndpoint"]


if __name__ == "__main__":
    bucket()
    tables()
    code_zip()
    tbl = lambda n: f"arn:aws:dynamodb:{REGION}:{ACCOUNT}:table/{n}"
    logs = {"Effect": "Allow", "Action": ["logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"],
            "Resource": f"arn:aws:logs:{REGION}:{ACCOUNT}:*"}
    company = lambda acts: {"Effect": "Allow", "Action": acts, "Resource": f"arn:aws:s3:::{BUCKET}/company/*"}
    bedrock = {"Effect": "Allow", "Action": ["bedrock:InvokeModel"], "Resource": [
        f"arn:aws:bedrock:{REGION}:{ACCOUNT}:inference-profile/{CLAUDE[0]}", f"arn:aws:bedrock:*::foundation-model/{CLAUDE[1]}"]}
    geocode = {"Effect": "Allow", "Action": ["geo-places:Geocode"], "Resource": f"arn:aws:geo-places:{REGION}::provider/default"}
    routes = {"Effect": "Allow", "Action": ["geo-routes:CalculateRouteMatrix"],
              "Resource": f"arn:aws:geo-routes:{REGION}::provider/default"}
    lam_svc = "lambda.amazonaws.com"
    roles = {
        "dd-api-role": role("dd-api-role", lam_svc, [logs, bedrock, geocode, company(["s3:GetObject", "s3:PutObject"]),
            {"Effect": "Allow", "Action": ["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem"],
             "Resource": [tbl(JOBS), tbl(PLANS)]},
            {"Effect": "Allow", "Action": ["lambda:InvokeFunction"],
             "Resource": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:dd-agent"}]),
        "dd-agent-role": role("dd-agent-role", lam_svc, [logs, bedrock, geocode, routes,
            company(["s3:GetObject", "s3:PutObject"]),
            {"Effect": "Allow", "Action": ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:UpdateItem"],
             "Resource": [tbl(JOBS), tbl(PLANS)]}]),
        "dd-plan-role": role("dd-plan-role", lam_svc, [logs, routes, company(["s3:GetObject", "s3:PutObject"]),
            {"Effect": "Allow", "Action": ["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem"],
             "Resource": [tbl(JOBS), tbl(PLANS)]}]),
    }
    arns = functions(roles)
    sfn_role = role(SFN_ROLE, "states.amazonaws.com", [
        {"Effect": "Allow", "Action": ["lambda:InvokeFunction"], "Resource": [arns[f] for f in ("dd-matrix", "dd-solve", "dd-save")]}])
    state_machine(arns, sfn_role)
    url = http_api(arns["dd-api"])
    (ROOT / "results").mkdir(exist_ok=True)
    (ROOT / "results" / "aws_endpoint.txt").write_text(url + "\n")
    print("done.")
