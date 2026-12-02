"""In-memory object store used by offline tests.

This is a test double, not a production backend: the application always talks to
MinIO/S3. It implements the subset of the object-repository contract the registry,
maintenance and medallion code paths call.
"""

from __future__ import annotations

import hashlib
import io
import threading

from botocore.exceptions import ClientError

from climate_platform.config import settings


class FakeS3:
    def __init__(self, bucket=None):
        self.bucket = bucket or settings.S3_BUCKET_BRONZE
        self.data = {}
        self.versions = {}
        self.lock = threading.Lock()
        self.on_io = lambda: None

    def publish(self, path, key, sha256, size):
        self.on_io()
        body = path.read_bytes()
        if len(body) != size or hashlib.sha256(body).hexdigest() != sha256:
            raise ValueError("publish checksum mismatch")
        with self.lock:
            existing = self.data.get(key)
            if existing is not None and existing != body:
                raise ValueError("existing object differs")
            self.data[key] = body
            self.versions.setdefault(key, []).append("v-" + sha256[:8])
        return self.versions[key][-1]

    def verify(self, key, sha256, size, bucket=None):
        self.on_io()
        try:
            body = self.data[key]
        except KeyError as exc:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject") from exc
        if len(body) != size or hashlib.sha256(body).hexdigest() != sha256:
            raise ValueError("verify checksum mismatch")
        return self.versions.get(key, ["v-" + sha256[:8]])[-1]

    def objects(self):
        self.on_io()
        return [{"Key": key, "Size": len(body)} for key, body in self.data.items()]

    def get_object(self, Bucket=None, Key=None, VersionId=None, **kwargs):
        return {"Body": io.BytesIO(self.data[Key])}


def install(monkeypatch, bucket=None):
    """Point the application's object-repository factory at a ``FakeS3`` instance."""
    fake = FakeS3(bucket=bucket)
    monkeypatch.setattr("climate_platform.s3.minio_repository.S3Storage", lambda: fake)
    return fake
