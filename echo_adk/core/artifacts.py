"""Governed ArtifactService (Slice 7): zero-dependency local and S3v4 object backends.

Enforces Echo ADK invariants:
- R1: Credentials are never stored on objects, passed by agents, or logged; S3 keys are read
  exclusively from operator environment variables at call time.
- R2: No silent fallback. If S3 is configured and unreachable or misconfigured, calls fail closed
  with ``ArtifactError(code="unavailable", provider="s3-artifact")`` and never fall back to disk.
- R3: Every run-scoped operation checks a live ``Lease`` matching ``run_id`` (and an exact capability
  scope when ``required_capability`` is set) before touching storage or network.
- R4: Every put/get/presign/refusal emits an ``Envelope(kind="artifact", ...)`` to the ``Ledger``,
  and ``Proof.from_envelopes`` binds allowed artifact digests into ``Proof.artifacts``.
- R5: Filenames, MIME types, metadata keys, byte sizes, and SHA-256 digests are validated fail-closed;
  secret-shaped metadata values are redacted before persistence.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional, Protocol

from .ledger import Ledger
from .log import get_logger
from .policy import ALLOWED, DENIED, GATED
from .redact import is_secret_field, redact, redact_value
from .types import (
    CAP_ID,
    SHA256_HEX,
    Envelope,
    Lease,
    ValidationError,
    canonical_json,
    is_id,
    new_id,
    now_iso,
    parse_iso,
)

log = get_logger("artifacts")

ARTIFACT_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
CONTENT_TYPE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,63}$")
BUCKET_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
REGION_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
PREFIX_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,127}$")

DEFAULT_MAX_ARTIFACT_BYTES = 16 * 1024 * 1024
HARD_MAX_ARTIFACT_BYTES = 64 * 1024 * 1024
MAX_METADATA_KEYS = 16
MAX_METADATA_JSON_BYTES = 4096
MAX_PRESIGN_TTL_S = 3600
BACKENDS = ("local", "s3")

DEFAULT_S3_ACCESS_KEY_ENV = "ECHO_ADK_ARTIFACT_ACCESS_KEY"
DEFAULT_S3_SECRET_KEY_ENV = "ECHO_ADK_ARTIFACT_SECRET_KEY"
_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}


class ArtifactError(Exception):
    """Fail-closed artifact failure carrying a contract-aligned ``code`` and optional ``provider``."""

    def __init__(self, message: str, *, code: str = "unavailable", provider: Optional[str] = None) -> None:
        self.code = code
        self.provider = provider
        super().__init__(message)


def _max_artifact_bytes(configured: Optional[int] = None) -> int:
    if configured is not None:
        if isinstance(configured, bool) or not isinstance(configured, int) or not 1 <= configured <= HARD_MAX_ARTIFACT_BYTES:
            raise ValidationError(f"max_bytes must be an integer between 1 and {HARD_MAX_ARTIFACT_BYTES}")
        return configured
    raw = os.environ.get("ECHO_ADK_ARTIFACT_MAX_BYTES", "").strip()
    if not raw:
        return DEFAULT_MAX_ARTIFACT_BYTES
    try:
        parsed = int(raw)
    except ValueError as exc:
        raise ValidationError("ECHO_ADK_ARTIFACT_MAX_BYTES must be an integer") from exc
    return max(1, min(parsed, HARD_MAX_ARTIFACT_BYTES))


def validate_artifact_name(name: Any) -> str:
    if not isinstance(name, str) or not ARTIFACT_NAME_RE.match(name) or ".." in name:
        raise ValidationError("artifact name must match ^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ without '..'")
    return name


def validate_content_type(content_type: Any) -> str:
    if not isinstance(content_type, str) or not CONTENT_TYPE_RE.match(content_type):
        raise ValidationError("artifact content_type must be a bare type/subtype MIME string")
    return content_type.lower()


def clean_artifact_metadata(metadata: Optional[Mapping[str, Any]]) -> tuple[dict[str, Any], int]:
    if metadata is None:
        return {}, 0
    if not isinstance(metadata, Mapping):
        raise ValidationError("artifact metadata must be an object")
    if len(metadata) > MAX_METADATA_KEYS:
        raise ValidationError(f"artifact metadata has more than {MAX_METADATA_KEYS} keys")
    for key in metadata:
        if not isinstance(key, str) or not key.strip() or len(key) > 64:
            raise ValidationError("artifact metadata keys must be non-empty strings <= 64 chars")
    cleaned, redacted = redact_value(dict(metadata))
    encoded = canonical_json(cleaned).encode("utf-8")
    if len(encoded) > MAX_METADATA_JSON_BYTES:
        raise ValidationError(f"artifact metadata exceeds {MAX_METADATA_JSON_BYTES} UTF-8 bytes")
    return cleaned, redacted


@dataclass(frozen=True)
class ArtifactRef:
    """Immutable descriptor of a stored artifact, suitable for envelopes and ``Proof.artifacts``."""

    artifact_id: str
    run_id: str
    name: str
    content_type: str
    size: int
    sha256: str
    backend: str
    key: str
    created_at: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not is_id(self.artifact_id):
            raise ValidationError("artifact.artifact_id must be 32 lowercase hex characters")
        if not is_id(self.run_id):
            raise ValidationError("artifact.run_id must be 32 lowercase hex characters")
        validate_artifact_name(self.name)
        object.__setattr__(self, "content_type", validate_content_type(self.content_type))
        if isinstance(self.size, bool) or not isinstance(self.size, int) or not 0 <= self.size <= HARD_MAX_ARTIFACT_BYTES:
            raise ValidationError(f"artifact.size must be an integer between 0 and {HARD_MAX_ARTIFACT_BYTES}")
        if not isinstance(self.sha256, str) or not SHA256_HEX.match(self.sha256):
            raise ValidationError("artifact.sha256 must be a 64-character lowercase hex sha256 digest")
        if self.backend not in BACKENDS:
            raise ValidationError(f"artifact.backend must be one of {', '.join(BACKENDS)}")
        if not isinstance(self.key, str) or not self.key.strip() or len(self.key) > 512 or ".." in self.key:
            raise ValidationError("artifact.key must be a safe non-empty object key <= 512 chars")
        parse_iso(self.created_at)
        cleaned, _ = clean_artifact_metadata(self.metadata)
        object.__setattr__(self, "metadata", cleaned)

    def proof_entry(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "name": self.name,
            "content_type": self.content_type,
            "size": self.size,
            "sha256": self.sha256,
            "backend": self.backend,
            "key": self.key,
        }

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_id": self.artifact_id,
            "run_id": self.run_id,
            "name": self.name,
            "content_type": self.content_type,
            "size": self.size,
            "sha256": self.sha256,
            "backend": self.backend,
            "key": self.key,
            "created_at": self.created_at,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Any) -> ArtifactRef:
        if not isinstance(data, Mapping):
            raise ValidationError("artifact must be an object")
        allowed = {"artifact_id", "run_id", "name", "content_type", "size", "sha256", "backend", "key", "created_at", "metadata"}
        extra = sorted(set(data) - allowed)
        if extra:
            raise ValidationError(f"artifact: unknown field(s) {', '.join(extra)}")
        required = ("artifact_id", "run_id", "name", "content_type", "size", "sha256", "backend", "key", "created_at")
        missing = [k for k in required if k not in data]
        if missing:
            raise ValidationError(f"artifact: missing field(s) {', '.join(missing)}")
        return cls(
            artifact_id=data["artifact_id"],
            run_id=data["run_id"],
            name=data["name"],
            content_type=data["content_type"],
            size=data["size"],
            sha256=data["sha256"],
            backend=data["backend"],
            key=data["key"],
            created_at=data["created_at"],
            metadata=dict(data.get("metadata") or {}),
        )


class ArtifactBackend(Protocol):
    name: str

    def make_key(self, run_id: str, artifact_id: str, filename: str) -> str: ...
    def put(self, ref: ArtifactRef, payload: bytes) -> None: ...
    def get_bytes(self, ref: ArtifactRef, *, max_bytes: int) -> bytes: ...
    def delete_run(self, run_id: str) -> int: ...


# --------------------------------------------------------------------------- Local backend


class LocalArtifactBackend:
    """Atomic filesystem artifact store under ``<state_dir>/artifacts/<run_id>/``."""

    name = "local"

    def __init__(self, state_dir: str | Path) -> None:
        self.root = Path(state_dir) / "artifacts"
        self.root.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def _run_dir(self, run_id: str) -> Path:
        if not is_id(run_id):
            raise ValidationError("run_id must be 32 lowercase hex characters")
        return self.root / run_id

    def make_key(self, run_id: str, artifact_id: str, filename: str) -> str:
        validate_artifact_name(filename)
        if not is_id(run_id) or not is_id(artifact_id):
            raise ValidationError("run_id and artifact_id must be 32 lowercase hex characters")
        return f"{run_id}/{artifact_id}/{filename}"

    def put(self, ref: ArtifactRef, payload: bytes) -> None:
        run_dir = self._run_dir(ref.run_id)
        bin_path = run_dir / f"{ref.artifact_id}.bin"
        meta_path = run_dir / f"{ref.artifact_id}.json"
        with self._lock:
            run_dir.mkdir(parents=True, exist_ok=True)
            tmp_bin = bin_path.with_suffix(".bin.tmp")
            with open(tmp_bin, "wb") as handle:
                handle.write(payload)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_bin, bin_path)

            tmp_meta = meta_path.with_suffix(".json.tmp")
            meta_bytes = json.dumps(ref.to_dict(), indent=2, ensure_ascii=False).encode("utf-8")
            with open(tmp_meta, "wb") as handle:
                handle.write(meta_bytes)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp_meta, meta_path)

    def get_ref(self, run_id: str, artifact_id: str) -> Optional[ArtifactRef]:
        if not is_id(run_id) or not is_id(artifact_id):
            raise ValidationError("run_id and artifact_id must be 32 lowercase hex characters")
        meta_path = self._run_dir(run_id) / f"{artifact_id}.json"
        if not meta_path.is_file():
            return None
        return ArtifactRef.from_dict(json.loads(meta_path.read_text(encoding="utf-8")))

    def list_refs(self, run_id: str) -> list[ArtifactRef]:
        run_dir = self._run_dir(run_id)
        if not run_dir.is_dir():
            return []
        refs = [ArtifactRef.from_dict(json.loads(p.read_text(encoding="utf-8"))) for p in sorted(run_dir.glob("*.json"))]
        return sorted(refs, key=lambda r: (r.created_at, r.artifact_id))

    def get_bytes(self, ref: ArtifactRef, *, max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES) -> bytes:
        bin_path = self._run_dir(ref.run_id) / f"{ref.artifact_id}.bin"
        if not bin_path.is_file():
            raise ArtifactError(f"artifact {ref.artifact_id} not found", code="not_found", provider="local-artifact")
        size = bin_path.stat().st_size
        if size > max_bytes:
            raise ArtifactError(f"artifact exceeds max_bytes ({max_bytes})", code="invalid", provider="local-artifact")
        payload = bin_path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != ref.sha256:
            raise ArtifactError("local artifact sha256 mismatch (corrupted or tampered)", code="unavailable", provider="local-artifact")
        return payload

    def delete_run(self, run_id: str) -> int:
        run_dir = self._run_dir(run_id)
        with self._lock:
            if not run_dir.exists():
                return 0
            count = len(list(run_dir.glob("*.json")))
            shutil.rmtree(run_dir)
            return count


# --------------------------------------------------------------------------- Zero-dep AWS SigV4 + S3 backend


def _s3_uri_encode(value: str, *, encode_slash: bool = True) -> str:
    safe = "-_.~" if encode_slash else "/-_.~"
    return urllib.parse.quote(value, safe=safe)


def _host_header(parsed: urllib.parse.SplitResult) -> str:
    hostname = parsed.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    port = parsed.port
    if port is None or (parsed.scheme == "http" and port == 80) or (parsed.scheme == "https" and port == 443):
        return hostname
    return f"{hostname}:{port}"


def _derive_sigv4_key(secret_key: str, date_stamp: str, region: str, service: str = "s3") -> bytes:
    k_date = hmac.new(("AWS4" + secret_key).encode("utf-8"), date_stamp.encode("utf-8"), hashlib.sha256).digest()
    k_region = hmac.new(k_date, region.encode("utf-8"), hashlib.sha256).digest()
    k_service = hmac.new(k_region, service.encode("utf-8"), hashlib.sha256).digest()
    return hmac.new(k_service, b"aws4_request", hashlib.sha256).digest()


def sign_s3v4_headers(
    method: str,
    url: str,
    *,
    access_key: str,
    secret_key: str,
    region: str,
    payload_sha256: str,
    extra_headers: Optional[Mapping[str, str]] = None,
    now: Optional[datetime] = None,
) -> dict[str, str]:
    """Build AWS Signature Version 4 headers for an S3-compatible request (stdlib only)."""
    parsed = urllib.parse.urlsplit(url)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = stamp.strftime("%Y%m%d")

    headers_lower: dict[str, str] = {
        "host": _host_header(parsed),
        "x-amz-content-sha256": payload_sha256,
        "x-amz-date": amz_date,
    }
    for key, value in (extra_headers or {}).items():
        headers_lower[key.lower()] = " ".join(str(value).strip().split())

    sorted_names = sorted(headers_lower)
    canonical_headers = "".join(f"{name}:{headers_lower[name]}\n" for name in sorted_names)
    signed_headers = ";".join(sorted_names)

    raw_path = urllib.parse.unquote(parsed.path or "/")
    canonical_uri = _s3_uri_encode(raw_path, encode_slash=False)
    query_pairs = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    encoded_pairs = sorted((_s3_uri_encode(k), _s3_uri_encode(v)) for k, v in query_pairs)
    canonical_query = "&".join(f"{k}={v}" for k, v in encoded_pairs)

    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            canonical_headers,
            signed_headers,
            payload_sha256,
        ]
    )
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    digest = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n{digest}"
    signing_key = _derive_sigv4_key(secret_key, date_stamp, region, "s3")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()

    out = {
        "X-Amz-Date": amz_date,
        "X-Amz-Content-SHA256": payload_sha256,
        "Authorization": (
            f"AWS4-HMAC-SHA256 Credential={access_key}/{credential_scope}, SignedHeaders={signed_headers}, Signature={signature}"
        ),
    }
    for key, value in (extra_headers or {}).items():
        out[key] = str(value)
    return out


def presign_s3v4_url(
    url: str,
    *,
    access_key: str,
    secret_key: str,
    region: str,
    ttl_s: int = 300,
    method: str = "GET",
    now: Optional[datetime] = None,
) -> str:
    """Create a short-lived SigV4 presigned S3 URL without exposing the secret key."""
    if isinstance(ttl_s, bool) or not isinstance(ttl_s, int) or not 1 <= ttl_s <= MAX_PRESIGN_TTL_S:
        raise ValidationError(f"presign ttl_s must be an integer between 1 and {MAX_PRESIGN_TTL_S}")
    parsed = urllib.parse.urlsplit(url)
    stamp = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    amz_date = stamp.strftime("%Y%m%dT%H%M%SZ")
    date_stamp = stamp.strftime("%Y%m%d")
    credential_scope = f"{date_stamp}/{region}/s3/aws4_request"
    host = _host_header(parsed)

    raw_path = urllib.parse.unquote(parsed.path or "/")
    canonical_uri = _s3_uri_encode(raw_path, encode_slash=False)
    params = list(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
    params.extend(
        [
            ("X-Amz-Algorithm", "AWS4-HMAC-SHA256"),
            ("X-Amz-Credential", f"{access_key}/{credential_scope}"),
            ("X-Amz-Date", amz_date),
            ("X-Amz-Expires", str(ttl_s)),
            ("X-Amz-SignedHeaders", "host"),
        ]
    )
    encoded_pairs = sorted((_s3_uri_encode(k), _s3_uri_encode(v)) for k, v in params)
    canonical_query = "&".join(f"{k}={v}" for k, v in encoded_pairs)
    canonical_request = "\n".join(
        [
            method.upper(),
            canonical_uri,
            canonical_query,
            f"host:{host}\n",
            "host",
            "UNSIGNED-PAYLOAD",
        ]
    )
    digest = hashlib.sha256(canonical_request.encode("utf-8")).hexdigest()
    string_to_sign = f"AWS4-HMAC-SHA256\n{amz_date}\n{credential_scope}\n{digest}"
    signing_key = _derive_sigv4_key(secret_key, date_stamp, region, "s3")
    signature = hmac.new(signing_key, string_to_sign.encode("utf-8"), hashlib.sha256).hexdigest()
    final_query = f"{canonical_query}&X-Amz-Signature={signature}"
    return urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, canonical_uri, final_query, ""))


def validate_s3_endpoint(endpoint: str, *, allow_remote: Optional[bool] = None) -> str:
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise ValidationError("S3 artifact endpoint must be a non-empty URL")
    parsed = urllib.parse.urlsplit(endpoint.strip())
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValidationError(f"S3 artifact endpoint {endpoint!r} must be an http(s) origin")
    if parsed.username or parsed.password:
        raise ValidationError("S3 artifact endpoint must not embed credentials (R1)")
    if parsed.query or parsed.fragment or parsed.path not in ("", "/"):
        raise ValidationError("S3 artifact endpoint must be a bare scheme://host[:port] origin")
    remote_ok = allow_remote if allow_remote is not None else (os.environ.get("ECHO_ADK_ARTIFACT_ALLOW_REMOTE") == "1")
    if parsed.hostname.lower() not in _LOOPBACK_HOSTS and not remote_ok:
        raise ValidationError(
            f"S3 artifact endpoint host {parsed.hostname!r} is not loopback; "
            "set ECHO_ADK_ARTIFACT_ALLOW_REMOTE=1 for private cluster or managed S3 endpoints"
        )
    return endpoint.strip().rstrip("/")


class S3ArtifactBackend:
    """Zero-dependency S3v4 artifact backend compatible with ANVIL MinIO, RustFS, SeaweedFS, and R2.

    Credentials are never stored on the instance (R1): ``access_key_env`` and ``secret_key_env``
    name environment variables read only inside ``_credentials()`` at request time.
    """

    name = "s3"
    provider = "s3-artifact"

    def __init__(
        self,
        endpoint: str,
        bucket: str,
        *,
        region: str = "us-east-1",
        prefix: str = "echo-adk",
        access_key_env: str = DEFAULT_S3_ACCESS_KEY_ENV,
        secret_key_env: str = DEFAULT_S3_SECRET_KEY_ENV,
        timeout_s: float = 15.0,
        allow_remote: Optional[bool] = None,
        index_dir: Optional[str | Path] = None,
    ) -> None:
        self.endpoint = validate_s3_endpoint(endpoint, allow_remote=allow_remote)
        if not isinstance(bucket, str) or not BUCKET_NAME_RE.match(bucket):
            raise ValidationError("S3 artifact bucket must match ^[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]$")
        if not isinstance(region, str) or not REGION_RE.match(region):
            raise ValidationError("S3 artifact region must match ^[a-z0-9][a-z0-9-]{0,62}$")
        clean_prefix = prefix.strip("/")
        if clean_prefix and not PREFIX_RE.match(clean_prefix):
            raise ValidationError("S3 artifact prefix contains invalid characters")
        if not isinstance(access_key_env, str) or not access_key_env or not isinstance(secret_key_env, str) or not secret_key_env:
            raise ValidationError("access_key_env and secret_key_env must be env var names")
        self.bucket = bucket
        self.region = region
        self.prefix = clean_prefix
        self.access_key_env = access_key_env
        self.secret_key_env = secret_key_env
        self.timeout_s = max(1.0, min(float(timeout_s), 120.0))
        self._index = LocalArtifactBackend(index_dir) if index_dir is not None else None

    @classmethod
    def from_config(cls, config: Mapping[str, Any], *, index_dir: Optional[str | Path] = None) -> S3ArtifactBackend:
        if not isinstance(config, Mapping):
            raise ValidationError("S3 config must be an object")
        for key in config:
            if is_secret_field(str(key)) and key not in ("access_key_env", "secret_key_env"):
                raise ValidationError(f"S3 config refuses credential-shaped field {key!r} (R1)")
        allowed = {"endpoint", "bucket", "region", "prefix", "access_key_env", "secret_key_env", "timeout_s", "allow_remote"}
        extra = sorted(set(config) - allowed)
        if extra:
            raise ValidationError(f"S3 config: unknown field(s) {', '.join(extra)}")
        if "endpoint" not in config or "bucket" not in config:
            raise ValidationError("S3 config requires endpoint and bucket")
        return cls(
            config["endpoint"],
            config["bucket"],
            region=config.get("region", "us-east-1"),
            prefix=config.get("prefix", "echo-adk"),
            access_key_env=config.get("access_key_env", DEFAULT_S3_ACCESS_KEY_ENV),
            secret_key_env=config.get("secret_key_env", DEFAULT_S3_SECRET_KEY_ENV),
            timeout_s=float(config.get("timeout_s", 15.0)),
            allow_remote=config.get("allow_remote"),
            index_dir=index_dir,
        )

    def _credentials(self) -> tuple[str, str]:
        access_key = os.environ.get(self.access_key_env, "").strip()
        secret_key = os.environ.get(self.secret_key_env, "").strip()
        if not access_key or not secret_key:
            raise ArtifactError(
                f"{self.access_key_env}/{self.secret_key_env} is not set; no fallback was used",
                code="unavailable",
                provider=self.provider,
            )
        return access_key, secret_key

    def make_key(self, run_id: str, artifact_id: str, filename: str) -> str:
        validate_artifact_name(filename)
        if not is_id(run_id) or not is_id(artifact_id):
            raise ValidationError("run_id and artifact_id must be 32 lowercase hex characters")
        base = f"{run_id}/{artifact_id}/{filename}"
        return f"{self.prefix}/{base}" if self.prefix else base

    def _object_url(self, key: str) -> str:
        encoded_key = _s3_uri_encode(key.lstrip("/"), encode_slash=False)
        return f"{self.endpoint}/{self.bucket}/{encoded_key}"

    def _request(
        self,
        method: str,
        key: str,
        *,
        body: bytes = b"",
        content_type: Optional[str] = None,
        max_read_bytes: int = HARD_MAX_ARTIFACT_BYTES,
    ) -> tuple[int, dict[str, str], bytes]:
        access_key, secret_key = self._credentials()
        url = self._object_url(key)
        payload_hash = hashlib.sha256(body).hexdigest()
        extra: dict[str, str] = {}
        if content_type:
            extra["Content-Type"] = content_type
        if method in ("PUT", "POST"):
            extra["Content-Length"] = str(len(body))
        signed = sign_s3v4_headers(
            method,
            url,
            access_key=access_key,
            secret_key=secret_key,
            region=self.region,
            payload_sha256=payload_hash,
            extra_headers=extra,
        )
        req = urllib.request.Request(url, data=body if method in ("PUT", "POST") else None, method=method)
        for header_name, header_val in signed.items():
            req.add_header(header_name, header_val)
        opener = urllib.request.build_opener(_NoRedirect())
        try:
            with opener.open(req, timeout=self.timeout_s) as resp:
                data = resp.read(max_read_bytes + 1) if method != "HEAD" else b""
                if len(data) > max_read_bytes:
                    raise ArtifactError(
                        f"S3 response exceeded {max_read_bytes} bytes; no fallback was used",
                        code="unavailable",
                        provider=self.provider,
                    )
                headers = {k.lower(): v for k, v in resp.headers.items()}
                return resp.status, headers, data
        except urllib.error.HTTPError as exc:
            detail = redact(exc.read(2048).decode("utf-8", "replace"))[0][:240]
            if exc.code == 404:
                raise ArtifactError(f"S3 object not found ({key})", code="not_found", provider=self.provider) from None
            raise ArtifactError(
                f"S3 artifact backend returned HTTP {exc.code}: {detail}; no fallback was used",
                code="unavailable",
                provider=self.provider,
            ) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = redact(str(getattr(exc, "reason", exc)))[0][:240]
            raise ArtifactError(
                f"S3 artifact backend unreachable ({reason}); no fallback was used",
                code="unavailable",
                provider=self.provider,
            ) from None

    def put(self, ref: ArtifactRef, payload: bytes) -> None:
        self._request("PUT", ref.key, body=payload, content_type=ref.content_type)
        if self._index is not None:
            self._save_manifest(ref)

    def _save_manifest(self, ref: ArtifactRef) -> None:
        assert self._index is not None
        run_dir = self._index._run_dir(ref.run_id)
        meta_path = run_dir / f"{ref.artifact_id}.json"
        with self._index._lock:
            run_dir.mkdir(parents=True, exist_ok=True)
            tmp_meta = meta_path.with_suffix(".json.tmp")
            tmp_meta.write_text(json.dumps(ref.to_dict(), indent=2, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp_meta, meta_path)

    def get_ref(self, run_id: str, artifact_id: str) -> Optional[ArtifactRef]:
        if self._index is None:
            return None
        return self._index.get_ref(run_id, artifact_id)

    def list_refs(self, run_id: str) -> list[ArtifactRef]:
        if self._index is None:
            return []
        return self._index.list_refs(run_id)

    def get_bytes(self, ref: ArtifactRef, *, max_bytes: int = DEFAULT_MAX_ARTIFACT_BYTES) -> bytes:
        _, _, payload = self._request("GET", ref.key, max_read_bytes=max_bytes)
        if hashlib.sha256(payload).hexdigest() != ref.sha256:
            raise ArtifactError("S3 artifact sha256 mismatch; no fallback was used", code="unavailable", provider=self.provider)
        return payload

    def head(self, ref: ArtifactRef) -> dict[str, str]:
        _, headers, _ = self._request("HEAD", ref.key)
        return headers

    def delete_object(self, key: str) -> None:
        try:
            self._request("DELETE", key)
        except ArtifactError as exc:
            if exc.code != "not_found":
                raise

    def delete_run(self, run_id: str) -> int:
        refs = self.list_refs(run_id)
        for ref in refs:
            self.delete_object(ref.key)
        if self._index is not None:
            self._index.delete_run(run_id)
        return len(refs)

    def presign_get(self, ref: ArtifactRef, *, ttl_s: int = 300, now: Optional[datetime] = None) -> str:
        access_key, secret_key = self._credentials()
        return presign_s3v4_url(
            self._object_url(ref.key),
            access_key=access_key,
            secret_key=secret_key,
            region=self.region,
            ttl_s=ttl_s,
            method="GET",
            now=now,
        )


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        raise urllib.error.HTTPError(req.full_url, code, f"refused redirect ({code})", headers, fp)


# --------------------------------------------------------------------------- Governed service


class EchoArtifactService:
    """Lease-governed artifact storage emitting ``kind:"artifact"`` envelopes to the ledger."""

    def __init__(
        self,
        backend: ArtifactBackend,
        *,
        ledger: Optional[Ledger] = None,
        required_capability: Optional[str] = None,
        max_bytes: Optional[int] = None,
        clock=time.monotonic,
    ) -> None:
        if required_capability is not None and not CAP_ID.match(required_capability):
            raise ValidationError("required_capability must be a valid Echo capability id")
        self.backend = backend
        self.ledger = ledger
        self.required_capability = required_capability
        self.max_bytes = _max_artifact_bytes(max_bytes)
        self._clock = clock
        self._step_lock = threading.Lock()
        self._step_seq = 0

    @classmethod
    def from_env(
        cls,
        state_dir: str | Path,
        *,
        ledger: Optional[Ledger] = None,
        required_capability: Optional[str] = None,
    ) -> EchoArtifactService:
        """Select S3 when ``ECHO_ADK_ARTIFACT_ENDPOINT`` is set (fail-closed), else ``LocalArtifactBackend``."""
        endpoint = os.environ.get("ECHO_ADK_ARTIFACT_ENDPOINT", "").strip()
        if endpoint:
            bucket = os.environ.get("ECHO_ADK_ARTIFACT_BUCKET", "").strip()
            if not bucket:
                raise ValidationError("ECHO_ADK_ARTIFACT_BUCKET is required when ECHO_ADK_ARTIFACT_ENDPOINT is set")
            region = os.environ.get("ECHO_ADK_ARTIFACT_REGION", "us-east-1").strip() or "us-east-1"
            prefix = os.environ.get("ECHO_ADK_ARTIFACT_PREFIX", "echo-adk").strip()
            backend: ArtifactBackend = S3ArtifactBackend(
                endpoint,
                bucket,
                region=region,
                prefix=prefix,
                index_dir=state_dir,
            )
        else:
            backend = LocalArtifactBackend(state_dir)
        return cls(backend, ledger=ledger, required_capability=required_capability)

    def _next_step(self, step: Optional[int]) -> int:
        if step is not None:
            return step
        with self._step_lock:
            self._step_seq += 1
            return self._step_seq

    def _emit(self, env: Envelope, on_step=None) -> Envelope:
        if self.ledger is not None:
            self.ledger.append(env)
        if on_step is not None:
            on_step(env)
        return env

    def _authorize(self, run_id: str, lease: Optional[Lease], *, step: int, op: str, on_step=None) -> None:
        if not is_id(run_id):
            raise ValidationError("run_id must be 32 lowercase hex characters")
        now = datetime.now(timezone.utc)
        if lease is None or lease.run_id != run_id or lease.expired(now):
            reason = (
                "no valid lease for this run" if lease is None else ("lease.run_id mismatch" if lease.run_id != run_id else "lease expired")
            )
            self._emit(
                Envelope(
                    run_id=run_id,
                    step=step,
                    kind="artifact",
                    verdict=GATED,
                    ok=False,
                    capability=self.required_capability,
                    needs="lease",
                    how="supply an active Lease bound to this run_id",
                    data={"op": op, "error": reason, "code": "gated"},
                ),
                on_step=on_step,
            )
            raise ArtifactError(reason, code="gated")
        if self.required_capability is not None:
            if not lease.permits(self.required_capability):
                reason = "lease exhausted" if lease.exhausted() else f"capability {self.required_capability} not in lease scopes"
                self._emit(
                    Envelope(
                        run_id=run_id,
                        step=step,
                        kind="artifact",
                        verdict=GATED,
                        ok=False,
                        capability=self.required_capability,
                        needs=f"lease scope {self.required_capability}",
                        how=f"mint a Lease including {self.required_capability}",
                        data={"op": op, "error": reason, "code": "gated"},
                    ),
                    on_step=on_step,
                )
                raise ArtifactError(reason, code="gated")
            lease.consume()

    def put_artifact(
        self,
        run_id: str,
        name: str,
        data: bytes | str,
        *,
        lease: Optional[Lease],
        content_type: str = "application/octet-stream",
        metadata: Optional[Mapping[str, Any]] = None,
        step: Optional[int] = None,
        on_step=None,
    ) -> tuple[ArtifactRef, Envelope]:
        """Validate, authorize under ``lease``, store bytes, and emit a ``kind:"artifact"`` envelope."""
        s = self._next_step(step)
        self._authorize(run_id, lease, step=s, op="put", on_step=on_step)
        t0 = self._clock()
        payload = data.encode("utf-8") if isinstance(data, str) else bytes(data)
        if len(payload) > self.max_bytes:
            env = self._emit(
                Envelope(
                    run_id=run_id,
                    step=s,
                    kind="artifact",
                    verdict=DENIED,
                    ok=False,
                    capability=self.required_capability,
                    data={"op": "put", "error": f"artifact exceeds max_bytes ({self.max_bytes})", "code": "denied"},
                ),
                on_step=on_step,
            )
            raise ArtifactError(env.data["error"], code="denied")

        clean_name = validate_artifact_name(name)
        clean_type = validate_content_type(content_type)
        clean_meta, redacted = clean_artifact_metadata(metadata)
        artifact_id = new_id()
        digest = hashlib.sha256(payload).hexdigest()
        key = self.backend.make_key(run_id, artifact_id, clean_name)
        ref = ArtifactRef(
            artifact_id=artifact_id,
            run_id=run_id,
            name=clean_name,
            content_type=clean_type,
            size=len(payload),
            sha256=digest,
            backend=self.backend.name,
            key=key,
            created_at=now_iso(),
            metadata=clean_meta,
        )
        try:
            self.backend.put(ref, payload)
        except ArtifactError as exc:
            self._emit(
                Envelope(
                    run_id=run_id,
                    step=s,
                    kind="artifact",
                    verdict=ALLOWED,
                    ok=False,
                    capability=self.required_capability,
                    duration_ms=int((self._clock() - t0) * 1000),
                    data={"op": "put", "error": redact(str(exc))[0], "code": exc.code, "provider": exc.provider},
                ),
                on_step=on_step,
            )
            raise
        env = self._emit(
            Envelope(
                run_id=run_id,
                step=s,
                kind="artifact",
                verdict=ALLOWED,
                ok=True,
                capability=self.required_capability,
                redacted=redacted,
                duration_ms=int((self._clock() - t0) * 1000),
                data={"op": "put", **ref.to_dict()},
            ),
            on_step=on_step,
        )
        log.info("artifact_stored", run_id=run_id, artifact_id=artifact_id, backend=ref.backend, size=ref.size)
        return ref, env

    def get_artifact_bytes(
        self,
        ref: ArtifactRef,
        *,
        lease: Optional[Lease],
        step: Optional[int] = None,
        on_step=None,
    ) -> bytes:
        s = self._next_step(step)
        self._authorize(ref.run_id, lease, step=s, op="get", on_step=on_step)
        t0 = self._clock()
        try:
            payload = self.backend.get_bytes(ref, max_bytes=self.max_bytes)
        except ArtifactError as exc:
            self._emit(
                Envelope(
                    run_id=ref.run_id,
                    step=s,
                    kind="artifact",
                    verdict=ALLOWED,
                    ok=False,
                    capability=self.required_capability,
                    duration_ms=int((self._clock() - t0) * 1000),
                    data={"op": "get", "artifact_id": ref.artifact_id, "error": redact(str(exc))[0], "code": exc.code},
                ),
                on_step=on_step,
            )
            raise
        self._emit(
            Envelope(
                run_id=ref.run_id,
                step=s,
                kind="artifact",
                verdict=ALLOWED,
                ok=True,
                capability=self.required_capability,
                duration_ms=int((self._clock() - t0) * 1000),
                data={"op": "get", "artifact_id": ref.artifact_id, "size": len(payload), "sha256": ref.sha256},
            ),
            on_step=on_step,
        )
        return payload

    def presign_artifact_url(
        self,
        ref: ArtifactRef,
        *,
        lease: Optional[Lease],
        ttl_s: int = 300,
        step: Optional[int] = None,
        on_step=None,
    ) -> str:
        s = self._next_step(step)
        self._authorize(ref.run_id, lease, step=s, op="presign", on_step=on_step)
        if not isinstance(self.backend, S3ArtifactBackend):
            raise ArtifactError("presigned URLs require S3ArtifactBackend", code="invalid", provider=self.backend.name)
        url = self.backend.presign_get(ref, ttl_s=ttl_s)
        self._emit(
            Envelope(
                run_id=ref.run_id,
                step=s,
                kind="artifact",
                verdict=ALLOWED,
                ok=True,
                capability=self.required_capability,
                data={"op": "presign", "artifact_id": ref.artifact_id, "ttl_s": ttl_s, "backend": "s3"},
            ),
            on_step=on_step,
        )
        return url

    def delete_run(self, run_id: str) -> int:
        """Delete artifacts belonging to ``run_id`` (used when wiping a deleted bot)."""
        return self.backend.delete_run(run_id)
