"""Round-trip the isolated model bucket via a local backup, not an S3 copy."""
import hashlib
import os
from pathlib import Path
import tempfile
import uuid


def compare(expected, actual):
    if not expected or actual != expected:
        raise ValueError("empty backup or mismatched object keys or SHA-256 checksums")


def main():
    import boto3
    client = boto3.client("s3", endpoint_url=os.environ["MLFLOW_S3_ENDPOINT_URL"])
    source = "kionga-models"
    dest = "restore-" + uuid.uuid4().hex

    def inventory(bucket):
        for page in client.get_paginator("list_objects_v2").paginate(Bucket=bucket):
            for item in page.get("Contents", []):
                yield item["Key"]

    def fetch(bucket, key):
        return client.get_object(Bucket=bucket, Key=key)["Body"].read()

    with tempfile.TemporaryDirectory() as folder:
        expected = {}
        for i, key in enumerate(inventory(source)):
            data = fetch(source, key)
            expected[key] = hashlib.sha256(data).digest()
            (Path(folder) / str(i)).write_bytes(data)
        client.create_bucket(Bucket=dest)
        for i, key in enumerate(expected):
            client.upload_file(str(Path(folder) / str(i)), dest, key)
        compare(expected, {key: hashlib.sha256(fetch(dest, key)).digest() for key in inventory(dest)})
        print(f"PASS object restore: {len(expected)} keys and SHA-256 checksums in a new bucket")


if __name__ == "__main__":
    main()
