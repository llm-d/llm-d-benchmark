"""S3 client wrapper for results store."""

import os
from pathlib import Path
from llmdbenchmark.results_store.client.base import StorageClient


def parse_s3_uri(uri: str) -> tuple[str, str]:
    """Parses s3://bucket/prefix into (bucket, prefix)."""
    if not uri.startswith("s3://"):
        raise ValueError(f"Invalid S3 URI: {uri}")
    parts = uri[5:].split("/", 1)
    bucket = parts[0]
    prefix = parts[1] if len(parts) > 1 else ""
    return bucket, prefix


def _belongs(key: str, prefix: str) -> bool:
    """True if key is prefix itself, or a name inside the folder prefix."""
    folder = prefix if not prefix or prefix.endswith("/") else prefix + "/"
    return key == prefix or key.startswith(folder)


class S3Client(StorageClient):
    """Handles pure S3 operations using standard credentials."""

    def __init__(self):
        # Lazy: heavy import, keeps the CLI start fast.
        import boto3

        self.client = boto3.resource("s3")

    def ls(self, uri: str) -> list[str]:
        """Lists object names under the given URI."""
        bucket_name, prefix = parse_s3_uri(uri)
        bucket = self.client.Bucket(bucket_name)
        objects = bucket.objects.filter(Prefix=prefix)
        return [obj.key for obj in objects]

    def push(self, uri: str, local_dir: str) -> int:
        """Pushes all files in a local directory to the remote URI."""
        bucket_name, dest_prefix = parse_s3_uri(uri)
        bucket = self.client.Bucket(bucket_name)
        local_path = Path(local_dir)

        if not local_path.exists() or not local_path.is_dir():
            raise ValueError(
                f"Local directory '{local_dir}' does not exist or is not a directory."
            )

        uploaded_count = 0
        for root, _, files in os.walk(local_path):
            for file in files:
                file_path = Path(root) / file
                relative_path = file_path.relative_to(local_path)
                key = f"{dest_prefix}/{relative_path}".replace("//", "/")
                if key.startswith("/"):
                    key = key[1:]

                bucket.upload_file(str(file_path), key)
                uploaded_count += 1

        return uploaded_count

    def exists(self, uri: str) -> bool:
        """Checks if the URI names an object, or a folder that holds objects."""
        bucket_name, prefix = parse_s3_uri(uri)
        bucket = self.client.Bucket(bucket_name)
        objects = bucket.objects.filter(Prefix=prefix)
        return any(_belongs(obj.key, prefix) for obj in objects)

    def pull(self, uri: str, dest_dir: str) -> int:
        """Pulls all objects from URI to dest_dir."""
        bucket_name, prefix = parse_s3_uri(uri)
        bucket = self.client.Bucket(bucket_name)
        dest_path = Path(dest_dir)
        dest_path.mkdir(parents=True, exist_ok=True)

        downloaded_count = 0
        objects = bucket.objects.filter(Prefix=prefix)
        for obj in objects:
            if not _belongs(obj.key, prefix):
                continue
            relative_name = (
                obj.key[len(prefix) :].lstrip("/") or obj.key.rsplit("/", 1)[-1]
            )
            if not relative_name or relative_name.endswith("/"):
                continue
            file_dest = dest_path / relative_name
            file_dest.parent.mkdir(parents=True, exist_ok=True)
            bucket.download_file(obj.key, str(file_dest))
            downloaded_count += 1

        return downloaded_count
