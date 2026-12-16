"""Delete everything deploy.py created.    python aws/teardown.py"""
import boto3
from botocore.exceptions import ClientError

from deploy import API_NAME, BUCKET, FUNCS, JOBS, PLANS, PROJECT, REGION, SFN_ROLE, SM_ARN


def quiet(fn, *a, **k):
    try:
        fn(*a, **k)
    except ClientError as e:
        print("  skip:", e.response["Error"]["Code"])


apigw = boto3.client("apigatewayv2", region_name=REGION)
for a in apigw.get_apis()["Items"]:
    if a["Name"] == API_NAME:
        quiet(apigw.delete_api, ApiId=a["ApiId"])
quiet(boto3.client("stepfunctions", region_name=REGION).delete_state_machine, stateMachineArn=SM_ARN)
lam, logs = boto3.client("lambda", region_name=REGION), boto3.client("logs", region_name=REGION)
for f in FUNCS:
    quiet(lam.delete_function, FunctionName=f); quiet(logs.delete_log_group, logGroupName=f"/aws/lambda/{f}")
ddb = boto3.client("dynamodb", region_name=REGION)
for t in (JOBS, PLANS):
    quiet(ddb.delete_table, TableName=t)
b = boto3.resource("s3", region_name=REGION).Bucket(BUCKET)
quiet(lambda: b.objects.all().delete()); quiet(b.delete)
iam = boto3.client("iam")
for r in {v[3] for v in FUNCS.values()} | {SFN_ROLE}:
    quiet(iam.delete_role_policy, RoleName=r, PolicyName="least-privilege"); quiet(iam.delete_role, RoleName=r)
left = boto3.client("resourcegroupstaggingapi", region_name=REGION).get_resources(
    TagFilters=[{"Key": "project", "Values": [PROJECT]}])["ResourceTagMappingList"]
print("tagged resources still listed:", [r["ResourceARN"] for r in left] or "none")
