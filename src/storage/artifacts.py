from __future__ import annotations

import hashlib
import hmac
import os
import time
from abc import ABC, abstractmethod
from pathlib import Path, PurePosixPath
from typing import Any, Callable, Optional
from urllib.parse import quote


class ArtifactError(ValueError):
    """Raised on unsafe artifact keys or invalid artifact store configuration."""


def validate_artifact_key(key: str) -> str:
    """Validate and normalize a relative artifact key (POSIX-style)."""
    if not isinstance(key, str) or not key.strip():
        raise ArtifactError("Artifact key must be a non-empty string.")
    if "\x00" in key:
        raise ArtifactError("Artifact key must not contain null bytes.")
    normalized = key.strip().replace("\\", "/")
    if normalized.startswith("/"):
        raise ArtifactError(f"Artifact key must be relative, got {key!r}.")
    pure = PurePosixPath(normalized)
    parts = [part for part in pure.parts if part not in ("", ".")]
    if not parts or any(part == ".." for part in parts):
        raise ArtifactError(f"Unsafe artifact key path: {key!r}.")
    return "/".join(parts)


class ArtifactStore(ABC):
    """Storage abstraction for generated binary artifacts (screenshots, CSV exports)."""

    @abstractmethod
    def save_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        """Persist raw bytes under ``key`` and return a storage location/URI."""

    @abstractmethod
    def get_url(self, key: str, *, expires_in_s: int = 3600) -> str:
        """Return a local path or (pre)signed URL to retrieve ``key``."""

    @abstractmethod
    def delete(self, key: str) -> bool:
        """Delete ``key`` if present; returns True when removed."""

    @abstractmethod
    def exists(self, key: str) -> bool:
        """Return True when ``key`` exists in the store."""

    @abstractmethod
    def read_bytes(self, key: str) -> bytes:
        """Read raw bytes stored at ``key``."""


class LocalArtifactStore(ArtifactStore):
    """Local filesystem artifact store used by CLI and offline workflows."""

    def __init__(self, base_dir: Path, *, base_url: Optional[str] = None) -> None:
        self._base_dir = Path(base_dir).resolve()
        self._base_url = base_url.rstrip("/") if base_url else None

    @property
    def base_dir(self) -> Path:
        return self._base_dir

    def resolve_path(self, key: str) -> Path:
        safe_key = validate_artifact_key(key)
        target = (self._base_dir / safe_key).resolve()
        if target != self._base_dir and self._base_dir not in target.parents:
            raise ArtifactError(f"Artifact path escapes base directory: {key!r}.")
        return target

    def save_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        del content_type  # Local disk writes raw bytes without metadata sidecars.
        target = self.resolve_path(key)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
        return str(target)

    def get_url(self, key: str, *, expires_in_s: int = 3600) -> str:
        del expires_in_s
        safe_key = validate_artifact_key(key)
        if self._base_url:
            return f"{self._base_url}/{safe_key}"
        return str(self.resolve_path(safe_key))

    def delete(self, key: str) -> bool:
        target = self.resolve_path(key)
        if not target.exists():
            return False
        target.unlink()
        return True

    def exists(self, key: str) -> bool:
        return self.resolve_path(key).exists()

    def read_bytes(self, key: str) -> bytes:
        target = self.resolve_path(key)
        if not target.is_file():
            raise FileNotFoundError(f"Artifact not found: {key!r}")
        return target.read_bytes()


class S3ArtifactStore(ArtifactStore):
    """S3-compatible artifact store (Cloudflare R2 / AWS S3) for SaaS mode."""

    def __init__(
        self,
        bucket: str,
        *,
        endpoint_url: Optional[str] = None,
        region_name: str = "auto",
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        prefix: str = "",
        client: Optional[Any] = None,
    ) -> None:
        clean_bucket = (bucket or "").strip()
        if not clean_bucket:
            raise ArtifactError("S3ArtifactStore requires a non-empty bucket name.")
        self._bucket = clean_bucket
        self._endpoint_url = endpoint_url.strip() if endpoint_url else None
        self._region_name = (region_name or "auto").strip()
        self._access_key_id = access_key_id
        self._secret_access_key = secret_access_key
        self._prefix = validate_artifact_key(prefix) if prefix and prefix.strip() else ""
        self._client = client

    def _object_key(self, key: str) -> str:
        safe_key = validate_artifact_key(key)
        return f"{self._prefix}/{safe_key}" if self._prefix else safe_key

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            import boto3  # type: ignore
        except ImportError as exc:  # pragma: no cover
            raise RuntimeError(
                "boto3 is required for S3ArtifactStore when no client is injected."
            ) from exc
        kwargs: dict[str, Any] = {"region_name": self._region_name}
        if self._endpoint_url:
            kwargs["endpoint_url"] = self._endpoint_url
        if self._access_key_id and self._secret_access_key:
            kwargs["aws_access_key_id"] = self._access_key_id
            kwargs["aws_secret_access_key"] = self._secret_access_key
        try:
            from botocore.config import Config  # type: ignore

            kwargs["config"] = Config(signature_version="s3v4")
        except ImportError:  # pragma: no cover - optional when stubbed in unit tests
            pass
        self._client = boto3.client("s3", **kwargs)
        return self._client

    def save_bytes(
        self,
        key: str,
        data: bytes,
        *,
        content_type: str = "application/octet-stream",
    ) -> str:
        object_key = self._object_key(key)
        self._get_client().put_object(
            Bucket=self._bucket,
            Key=object_key,
            Body=data,
            ContentType=content_type,
        )
        return f"s3://{self._bucket}/{object_key}"

    def get_url(self, key: str, *, expires_in_s: int = 3600) -> str:
        object_key = self._object_key(key)
        ttl = max(1, min(86400, int(expires_in_s)))
        return str(
            self._get_client().generate_presigned_url(
                "get_object",
                Params={"Bucket": self._bucket, "Key": object_key},
                ExpiresIn=ttl,
            )
        )

    def delete(self, key: str) -> bool:
        object_key = self._object_key(key)
        existed = self.exists(key)
        self._get_client().delete_object(Bucket=self._bucket, Key=object_key)
        return existed

    def exists(self, key: str) -> bool:
        object_key = self._object_key(key)
        try:
            self._get_client().head_object(Bucket=self._bucket, Key=object_key)
            return True
        except Exception:
            return False

    def read_bytes(self, key: str) -> bytes:
        object_key = self._object_key(key)
        resp = self._get_client().get_object(Bucket=self._bucket, Key=object_key)
        return bytes(resp["Body"].read())


def artifact_store_from_settings(settings_obj: Optional[Any] = None) -> ArtifactStore:
    """Build the configured ArtifactStore (defaults to LocalArtifactStore)."""
    if settings_obj is None:
        from src import settings as settings_obj  # type: ignore

    backend = (
        str(getattr(settings_obj, "ARTIFACT_STORE_BACKEND", "") or os.environ.get("ARTIFACT_STORE_BACKEND", "local"))
        .strip()
        .lower()
    )
    if backend in ("s3", "r2"):
        bucket = getattr(settings_obj, "ARTIFACT_S3_BUCKET", None) or os.environ.get("ARTIFACT_S3_BUCKET", "")
        return S3ArtifactStore(
            bucket=str(bucket),
            endpoint_url=getattr(settings_obj, "ARTIFACT_S3_ENDPOINT_URL", None)
            or os.environ.get("ARTIFACT_S3_ENDPOINT_URL")
            or None,
            region_name=getattr(settings_obj, "ARTIFACT_S3_REGION", None)
            or os.environ.get("ARTIFACT_S3_REGION", "auto"),
            access_key_id=getattr(settings_obj, "ARTIFACT_S3_ACCESS_KEY_ID", None)
            or os.environ.get("ARTIFACT_S3_ACCESS_KEY_ID")
            or None,
            secret_access_key=getattr(settings_obj, "ARTIFACT_S3_SECRET_ACCESS_KEY", None)
            or os.environ.get("ARTIFACT_S3_SECRET_ACCESS_KEY")
            or None,
            prefix=getattr(settings_obj, "ARTIFACT_S3_PREFIX", None)
            or os.environ.get("ARTIFACT_S3_PREFIX", ""),
        )
    data_dir = Path(getattr(settings_obj, "DATA_DIR", Path("data")))
    base_dir = Path(
        getattr(settings_obj, "ARTIFACT_LOCAL_DIR", None)
        or os.environ.get("ARTIFACT_LOCAL_DIR", "")
        or (data_dir / "artifacts")
    )
    base_url = getattr(settings_obj, "ARTIFACT_LOCAL_BASE_URL", None) or os.environ.get(
        "ARTIFACT_LOCAL_BASE_URL"
    )
    return LocalArtifactStore(base_dir, base_url=base_url or None)


def _artifact_hmac(secret: str, workspace_id: str, safe_key: str, exp: int) -> str:
    payload = f"{workspace_id}:{safe_key}:{int(exp)}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def sign_artifact_download_path(
    key: str,
    *,
    workspace_id: str,
    secret: str,
    expires_in_s: int = 900,
    clock: Optional[Callable[[], float]] = None,
) -> str:
    """Create a relative API download path signed with HMAC-SHA256 & expiry."""
    clean_secret = (secret or "").strip()
    clean_ws = (workspace_id or "").strip()
    if not clean_secret:
        raise ArtifactError("Signing secret is required for signed artifact URLs.")
    if not clean_ws:
        raise ArtifactError("workspace_id is required for signed artifact URLs.")
    safe_key = validate_artifact_key(key)
    ttl = max(1, min(86400, int(expires_in_s)))
    now_fn = clock or time.time
    exp = int(now_fn()) + ttl
    sig = _artifact_hmac(clean_secret, clean_ws, safe_key, exp)
    return (
        f"/artifacts/download?key={quote(safe_key, safe='')}"
        f"&ws={quote(clean_ws, safe='')}&exp={exp}&sig={sig}"
    )


def verify_artifact_download_signature(
    key: str,
    *,
    workspace_id: str,
    exp: int,
    sig: str,
    secret: str,
    clock: Optional[Callable[[], float]] = None,
) -> tuple[bool, Optional[str]]:
    """Verify an HMAC-signed artifact download query string."""
    clean_secret = (secret or "").strip()
    clean_ws = (workspace_id or "").strip()
    if not clean_secret:
        return False, "Artifact URL signing is not configured."
    if not clean_ws:
        return False, "Missing workspace scope in signed artifact URL."
    try:
        safe_key = validate_artifact_key(key)
    except ArtifactError as exc:
        return False, str(exc)
    if not safe_key.startswith(f"workspaces/{clean_ws}/"):
        return False, "Artifact does not belong to active workspace."
    now_fn = clock or time.time
    if int(exp) < int(now_fn()):
        return False, "Signed artifact URL has expired."
    expected = _artifact_hmac(clean_secret, clean_ws, safe_key, int(exp))
    if not hmac.compare_digest(expected, (sig or "").strip()):
        return False, "Invalid signed artifact signature."
    return True, None
