"""Export/upload storage abstraction (§9, §10).

Supports `file://` (local) and `s3://` URIs from EXPORT_STORAGE_URI. Writes bytes and
returns a storage URI; `local_path` resolves a file:// URI back to a filesystem path for
streaming downloads.

Also provides S3 report upload helpers used by the runner after a run completes.
S3 path structure: {S3_FOLDER}/{safe_subject}/{run_id}/{filename}
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Optional, Tuple
from urllib.parse import urlsplit

from app.core.config import get_settings


def _base_uri() -> str:
    return get_settings().export_storage_uri.rstrip("/")


def store_bytes(rel_path: str, data: bytes) -> str:
    base = _base_uri()
    if base.startswith("file://"):
        root = Path(urlsplit(base).path)
        dest = root / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        return f"file://{dest}"
    if base.startswith("s3://"):
        try:
            import boto3  # optional dependency

            split = urlsplit(base)
            bucket = split.netloc
            prefix = split.path.lstrip("/")
            key = f"{prefix}/{rel_path}".lstrip("/")
            boto3.client("s3").put_object(Bucket=bucket, Key=key, Body=data)
            return f"s3://{bucket}/{key}"
        except Exception as e:  # pragma: no cover
            raise RuntimeError(f"S3 storage failed: {e}")
    raise RuntimeError(f"Unsupported EXPORT_STORAGE_URI scheme: {base}")


def local_path(storage_uri: str) -> Optional[str]:
    if storage_uri.startswith("file://"):
        return urlsplit(storage_uri).path
    return None


def upload_dir() -> Path:
    base = _base_uri()
    if base.startswith("file://"):
        root = Path(urlsplit(base).path).parent / "uploads"
    else:
        root = Path(os.getenv("TMPDIR", "/tmp")) / "deepdd-uploads"
    root.mkdir(parents=True, exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# S3 report upload helpers
# ---------------------------------------------------------------------------

def _safe_name(s: str) -> str:
    """Replace non-alphanumeric chars with underscores for S3 key safety."""
    return re.sub(r"[^a-zA-Z0-9._-]", "_", s).strip("_") or "unknown"


def _s3_client():
    settings = get_settings()
    import boto3
    kwargs: dict = {"region_name": settings.s3_region}
    if settings.aws_access_key_id and settings.aws_secret_access_key:
        kwargs["aws_access_key_id"] = settings.aws_access_key_id
        kwargs["aws_secret_access_key"] = settings.aws_secret_access_key
    return boto3.client("s3", **kwargs)


def upload_report_to_s3(
    run_id: str,
    subject: str,
    report_data: dict,
    artifact_type: str,  # "final_report" | "raw_report"
) -> Tuple[str, str, str, int]:
    """Upload a report dict as JSON to S3.

    Returns (bucket, s3_key, filename, size_bytes).
    Raises RuntimeError if S3_UPLOAD_REPORTS is False or upload fails.
    """
    settings = get_settings()
    if not settings.s3_upload_reports:
        raise RuntimeError("S3_UPLOAD_REPORTS is disabled")
    if not settings.s3_bucket:
        raise RuntimeError("S3_BUCKET is not configured")

    safe_subject = _safe_name(subject)
    safe_run = run_id.replace("-", "")[:16]
    filename = f"{artifact_type}_{safe_run}.json"
    key = f"{settings.s3_folder}/{safe_subject}/{run_id}/{filename}".lstrip("/")

    body = json.dumps(report_data, ensure_ascii=False, default=str).encode("utf-8")

    put_kwargs: dict = {
        "Bucket": settings.s3_bucket,
        "Key": key,
        "Body": body,
        "ContentType": "application/json",
    }
    if settings.s3_sse:
        put_kwargs["ServerSideEncryption"] = settings.s3_sse

    _s3_client().put_object(**put_kwargs)
    return settings.s3_bucket, key, filename, len(body)


def read_report_from_s3(bucket: str, key: str) -> dict:
    """Read and parse a JSON report from S3. Falls back to presigned URL on access denied."""
    settings = get_settings()
    client = _s3_client()
    try:
        resp = client.get_object(Bucket=bucket, Key=key)
        return json.loads(resp["Body"].read())
    except Exception as e:
        # Fallback: generate presigned URL and fetch via httpx
        try:
            import httpx
            url = client.generate_presigned_url(
                "get_object",
                Params={"Bucket": bucket, "Key": key},
                ExpiresIn=settings.s3_presigned_expiry,
            )
            r = httpx.get(url, timeout=30)
            r.raise_for_status()
            return r.json()
        except Exception:
            raise e
