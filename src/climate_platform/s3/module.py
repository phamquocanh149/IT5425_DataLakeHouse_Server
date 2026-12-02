"""Storage wiring: the object repository is always MinIO/S3.

There is no filesystem object-storage backend in production: Bronze and every other data
artifact live in the object store. Local disk holds only SQLite registries and temporary
staging (see ``AGENTS.md``).
"""


def object_repository():
    """Return the single object repository used by the application."""
    from climate_platform.s3.minio_repository import S3Storage

    return S3Storage()
