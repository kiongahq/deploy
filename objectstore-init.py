"""Idempotent bootstrap for the S3-compatible object store (RustFS by default),
using the boto3 already in MLflow's image: the platform buckets, a read-only user
for the serving manager, which passes its credentials to artifact downloads, and
a user for the gateway's blog media, which can only put, get and delete objects
under media/ in the blog media bucket.
Every run writes each policy and user again, so a rerun changes nothing and a
changed secret in the configuration takes effect."""

import hashlib
import json
import os
import secrets
import time
import urllib.error
import urllib.parse
import urllib.request

import boto3
from botocore.auth import S3SigV4Auth
from botocore.awsrequest import AWSRequest
from botocore.exceptions import ClientError, EndpointConnectionError


BUCKETS = (
    "kionga-models",
    "kionga-artifacts",
    "kionga-features",
    "kionga-traces",
    "kionga-agents",
    "kionga-pipeline-logs",
    "kionga-blog-media",
)
EXISTS_CODES = {"BucketAlreadyOwnedByYou", "BucketAlreadyExists"}
# Where MLflow stores model artifacts; nothing else is readable by the reader.
READER_BUCKETS = ("kionga-models", "kionga-artifacts")
READER_POLICY_NAME = "kionga-model-reader"
READER_POLICY = {
    "Version": "2012-10-17",
    "Statement": [{
        "Effect": "Allow",
        "Action": ["s3:GetObject", "s3:ListBucket", "s3:GetBucketLocation"],
        "Resource": [arn for bucket in READER_BUCKETS for arn in (f"arn:aws:s3:::{bucket}", f"arn:aws:s3:::{bucket}/*")],
    }],
}
READER_CHECK_KEY = ".kionga-reader-write-check"
# The gateway's blog media store (platform go/internal/editorial/mediastore.go)
# keeps every object at media/<id>/<variant> and only puts, gets and deletes
# single objects: it never lists, so the user has no ListBucket. A missing object
# is then refused (403) rather than not found (404); the gateway answers 404
# for both.
BLOG_MEDIA_BUCKET = "kionga-blog-media"
BLOG_MEDIA_PREFIX = "media/"
BLOG_MEDIA_POLICY_NAME = "kionga-blog-media"
BLOG_MEDIA_POLICY = {
    "Version": "2012-10-17",
    "Statement": [{
        "Effect": "Allow",
        "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
        "Resource": [f"arn:aws:s3:::{BLOG_MEDIA_BUCKET}/{BLOG_MEDIA_PREFIX}*"],
    }],
}
BLOG_MEDIA_CHECK_KEY = ".kionga-blog-media-access-check"


def admin_put(endpoint, credentials, path, query, body=b""):
    """One signed PUT to the store's admin API. Errors never include the body."""
    url = f"{endpoint.rstrip('/')}/rustfs/admin/v3/{path}?{urllib.parse.urlencode(query)}"
    signed = AWSRequest(method="PUT", url=url, data=body, headers={"X-Amz-Content-SHA256": hashlib.sha256(body).hexdigest()})
    S3SigV4Auth(credentials, "s3", "us-east-1").add_auth(signed)
    request = urllib.request.Request(url, data=body, method="PUT", headers=dict(signed.headers))
    try:
        with urllib.request.urlopen(request, timeout=30) as response:  # endpoint is operator configuration
            response.read()
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"object store admin call {path} returned {error.code}") from None


def ensure_user(admin, policy_name, policy, access_key, secret_key):
    """Write the policy, create or update the user, and attach the policy (each a
    replace, so a rerun leaves the same state)."""
    admin("add-canned-policy", {"name": policy_name}, json.dumps(policy).encode())
    admin("add-user", {"accessKey": access_key}, json.dumps({"secretKey": secret_key, "status": "enabled"}).encode())
    admin("set-user-or-group-policy", {"policyName": policy_name, "userOrGroup": access_key, "isGroup": "false"})


def s3_client(endpoint, access_key, secret_key):
    return boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1",
                        aws_access_key_id=access_key, aws_secret_access_key=secret_key)


def denied(call):
    """True when the store refuses the call; any other failure is raised."""
    try:
        call()
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "AccessDenied":
            raise
        return True
    return False


def ensure_model_reader(endpoint, client, admin, access_key, secret_key, reader=None):
    """Create or update the read-only user, then prove it cannot write."""
    ensure_user(admin, READER_POLICY_NAME, READER_POLICY, access_key, secret_key)
    reader = reader or s3_client(endpoint, access_key, secret_key)
    reader.list_objects_v2(Bucket=READER_BUCKETS[0], MaxKeys=1)
    try:
        reader.put_object(Bucket=READER_BUCKETS[0], Key=READER_CHECK_KEY, Body=b"")
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") != "AccessDenied":
            raise
    else:
        client.delete_object(Bucket=READER_BUCKETS[0], Key=READER_CHECK_KEY)
        raise RuntimeError("the model reader can write to the object store; refusing to continue")
    print(f"Model reader can read {', '.join(READER_BUCKETS)} and cannot write", flush=True)


def ensure_blog_media_user(endpoint, client, admin, access_key, secret_key, user=None):
    """Create or update the blog media user, then prove it can put, get and delete
    under media/ in the blog media bucket and nothing else: not another bucket's
    objects, no key outside media/, no listing. The root client places the probe
    the user must not read or delete, and removes every probe afterwards."""
    ensure_user(admin, BLOG_MEDIA_POLICY_NAME, BLOG_MEDIA_POLICY, access_key, secret_key)
    user = user or s3_client(endpoint, access_key, secret_key)
    # A new name each run, so a probe never overwrites or removes an object it did not write.
    probe = f"{BLOG_MEDIA_CHECK_KEY}-{secrets.token_hex(8)}"
    inside = BLOG_MEDIA_PREFIX + probe
    other = READER_BUCKETS[0]
    refusals = {
        f"write {other}": lambda: user.put_object(Bucket=other, Key=inside, Body=b""),
        f"read {other}": lambda: user.get_object(Bucket=other, Key=probe),
        f"delete in {other}": lambda: user.delete_object(Bucket=other, Key=probe),
        f"write {BLOG_MEDIA_BUCKET} outside {BLOG_MEDIA_PREFIX}": lambda: user.put_object(
            Bucket=BLOG_MEDIA_BUCKET, Key=probe, Body=b""),
        f"list {BLOG_MEDIA_BUCKET}": lambda: user.list_objects_v2(Bucket=BLOG_MEDIA_BUCKET, MaxKeys=1),
    }
    try:
        user.put_object(Bucket=BLOG_MEDIA_BUCKET, Key=inside, Body=b"check")
        if user.get_object(Bucket=BLOG_MEDIA_BUCKET, Key=inside)["Body"].read() != b"check":
            raise RuntimeError("the blog media user read back something other than it wrote")
        user.delete_object(Bucket=BLOG_MEDIA_BUCKET, Key=inside)
        client.put_object(Bucket=other, Key=probe, Body=b"")
        allowed = [action for action, call in refusals.items() if not denied(call)]
    finally:
        for bucket in (BLOG_MEDIA_BUCKET, other):
            for key in (inside, probe):
                client.delete_object(Bucket=bucket, Key=key)
    if allowed:
        raise RuntimeError(f"the blog media user can {', '.join(allowed)}; refusing to continue")
    print(f"Blog media user can put, get and delete {BLOG_MEDIA_BUCKET}/{BLOG_MEDIA_PREFIX}* and nothing else", flush=True)


def main():
    endpoint = os.environ["S3_ENDPOINT"]
    client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
    deadline = time.monotonic() + 120
    while True:
        try:
            client.list_buckets()
            break
        except EndpointConnectionError:
            if time.monotonic() >= deadline:
                raise TimeoutError(f"{endpoint} did not accept connections within 120 seconds") from None
            time.sleep(2)
    for bucket in BUCKETS:
        try:
            client.create_bucket(Bucket=bucket)
            print(f"Created bucket {bucket}", flush=True)
        except ClientError as exc:
            # S3 implementations differ on which code they return for a bucket
            # the caller already owns.
            if exc.response.get("Error", {}).get("Code") not in EXISTS_CODES:
                raise
            print(f"Bucket {bucket} already exists", flush=True)


def distinct_users(root, *users):
    """Each user needs its own access key: a shared one would overwrite the other
    user's secret and policy, or name the root user."""
    if len({root, *users}) != 1 + len(users):
        raise ValueError("SERVING_OBJECTSTORE_ACCESS_KEY, BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY and the "
                         "object store's root access key must all differ")


def bootstrap_users():
    endpoint = os.environ["S3_ENDPOINT"]
    client = boto3.client("s3", endpoint_url=endpoint, region_name="us-east-1")
    credentials = boto3.Session().get_credentials().get_frozen_credentials()
    reader, blog = os.environ["SERVING_OBJECTSTORE_ACCESS_KEY"], os.environ["BLOG_MEDIA_OBJECTSTORE_ACCESS_KEY"]
    distinct_users(credentials.access_key, reader, blog)
    admin = lambda *args: admin_put(endpoint, credentials, *args)  # noqa: E731
    ensure_model_reader(endpoint, client, admin, reader, os.environ["SERVING_OBJECTSTORE_SECRET_KEY"])
    ensure_blog_media_user(endpoint, client, admin, blog, os.environ["BLOG_MEDIA_OBJECTSTORE_SECRET_KEY"])


if __name__ == "__main__":
    main()
    bootstrap_users()
