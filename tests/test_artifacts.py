"""Tests for Slice 7 ArtifactService: local backend, zero-dep S3v4 backend, lease gating, redaction, Proof binding."""

from __future__ import annotations

import hashlib
import hmac
import threading
import urllib.parse
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest

from echo_adk.api.server import BackgroundServer
from echo_adk.api.service import AdkService
from echo_adk.core.artifacts import (
    ArtifactError,
    ArtifactRef,
    EchoArtifactService,
    LocalArtifactBackend,
    S3ArtifactBackend,
    _derive_sigv4_key,
    _s3_uri_encode,
    presign_s3v4_url,
    sign_s3v4_headers,
)
from echo_adk.core.ledger import Ledger
from echo_adk.core.types import Lease, Proof, ValidationError, new_id
from tests.conftest import http
from tests.fakes import FakeBroker, ScriptedModel, final_action


class FakeS3Server:
    """Loopback S3v4-verifying object store test server (stdlib only)."""

    def __init__(
        self,
        access_key: str = "TESTACCESSKEY0000001",
        secret_key: str = "test-secret-signing-key-for-loopback-s3v4",
        region: str = "us-east-1",
    ) -> None:
        self.access_key = access_key
        self.secret_key = secret_key
        self.region = region
        self.objects: dict[str, tuple[bytes, str]] = {}
        self.requests: list[dict[str, Any]] = []
        self.fail_status: int | None = None
        parent = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args: Any) -> None:
                return None

            def _verify_header_auth(self, method: str, raw_body: bytes) -> bool:
                auth = self.headers.get("Authorization", "")
                amz_date = self.headers.get("X-Amz-Date", "")
                body_sha = self.headers.get("X-Amz-Content-SHA256", "")
                if hashlib.sha256(raw_body).hexdigest() != body_sha:
                    return False
                if not auth.startswith("AWS4-HMAC-SHA256 ") or len(amz_date) != 16:
                    return False
                parts = dict(item.strip().split("=", 1) for item in auth[len("AWS4-HMAC-SHA256 ") :].split(","))
                date_stamp = amz_date[:8]
                expected_cred = f"{parent.access_key}/{date_stamp}/{parent.region}/s3/aws4_request"
                if parts.get("Credential") != expected_cred:
                    return False
                signed_names = parts.get("SignedHeaders", "").split(";")
                lower_headers = {k.lower(): " ".join(v.strip().split()) for k, v in self.headers.items()}
                canonical_headers = "".join(f"{n}:{lower_headers[n]}\n" for n in signed_names)
                parsed = urllib.parse.urlsplit(self.path)
                canonical_uri = _s3_uri_encode(urllib.parse.unquote(parsed.path or "/"), encode_slash=False)
                q_pairs = sorted(
                    (_s3_uri_encode(k), _s3_uri_encode(v)) for k, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
                )
                canonical_query = "&".join(f"{k}={v}" for k, v in q_pairs)
                canonical_req = "\n".join([method, canonical_uri, canonical_query, canonical_headers, ";".join(signed_names), body_sha])
                sts = "\n".join(
                    [
                        "AWS4-HMAC-SHA256",
                        amz_date,
                        f"{date_stamp}/{parent.region}/s3/aws4_request",
                        hashlib.sha256(canonical_req.encode("utf-8")).hexdigest(),
                    ]
                )
                key = _derive_sigv4_key(parent.secret_key, date_stamp, parent.region, "s3")
                expected_sig = hmac.new(key, sts.encode("utf-8"), hashlib.sha256).hexdigest()
                return hmac.compare_digest(expected_sig, parts.get("Signature", ""))

            def _verify_presigned_get(self) -> bool:
                parsed = urllib.parse.urlsplit(self.path)
                params = dict(urllib.parse.parse_qsl(parsed.query, keep_blank_values=True))
                sig = params.pop("X-Amz-Signature", "")
                amz_date = params.get("X-Amz-Date", "")
                if not sig or len(amz_date) != 16:
                    return False
                date_stamp = amz_date[:8]
                scope = f"{date_stamp}/{parent.region}/s3/aws4_request"
                if params.get("X-Amz-Credential") != f"{parent.access_key}/{scope}":
                    return False
                canonical_uri = _s3_uri_encode(urllib.parse.unquote(parsed.path or "/"), encode_slash=False)
                encoded_pairs = sorted((_s3_uri_encode(k), _s3_uri_encode(v)) for k, v in params.items())
                canonical_query = "&".join(f"{k}={v}" for k, v in encoded_pairs)
                host = self.headers.get("Host", "")
                canonical_req = "\n".join(["GET", canonical_uri, canonical_query, f"host:{host}\n", "host", "UNSIGNED-PAYLOAD"])
                sts = f"AWS4-HMAC-SHA256\n{amz_date}\n{scope}\n{hashlib.sha256(canonical_req.encode('utf-8')).hexdigest()}"
                key = _derive_sigv4_key(parent.secret_key, date_stamp, parent.region, "s3")
                expected = hmac.new(key, sts.encode("utf-8"), hashlib.sha256).hexdigest()
                return hmac.compare_digest(expected, sig)

            def _respond(self, status: int, body: bytes = b"", content_type: str = "application/octet-stream") -> None:
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def _handle(self, method: str) -> None:
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b""
                parent.requests.append({"method": method, "path": self.path, "headers": {k.lower(): v for k, v in self.headers.items()}})
                if parent.fail_status is not None:
                    self._respond(parent.fail_status, b"simulated s3 outage")
                    return
                parsed = urllib.parse.urlsplit(self.path)
                is_presigned = "X-Amz-Signature=" in parsed.query
                ok = self._verify_presigned_get() if (method == "GET" and is_presigned) else self._verify_header_auth(method, raw)
                if not ok:
                    self._respond(403, b"SignatureDoesNotMatch")
                    return
                key = urllib.parse.unquote(parsed.path).lstrip("/")
                if method == "PUT":
                    parent.objects[key] = (raw, self.headers.get("Content-Type", "application/octet-stream"))
                    self._respond(200)
                elif method in ("GET", "HEAD"):
                    if key not in parent.objects:
                        self._respond(404, b"NoSuchKey")
                        return
                    payload, ctype = parent.objects[key]
                    if method == "HEAD":
                        self.send_response(200)
                        self.send_header("Content-Type", ctype)
                        self.send_header("Content-Length", str(len(payload)))
                        self.end_headers()
                    else:
                        self._respond(200, payload, ctype)
                elif method == "DELETE":
                    parent.objects.pop(key, None)
                    self._respond(204)

            def do_PUT(self) -> None:
                self._handle("PUT")

            def do_GET(self) -> None:
                self._handle("GET")

            def do_HEAD(self) -> None:
                self._handle("HEAD")

            def do_DELETE(self) -> None:
                self._handle("DELETE")

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    def __enter__(self) -> FakeS3Server:
        self._thread.start()
        return self

    def __exit__(self, *exc: Any) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_local_artifact_round_trip_redaction_and_proof_binding(tmp_path):
    ledger = Ledger(tmp_path)
    svc = EchoArtifactService(LocalArtifactBackend(tmp_path), ledger=ledger)
    run_id = new_id()
    lease = Lease.mint(run_id, ["echo.caps.search"], ttl_s=300, max_uses=5)

    ref, env = svc.put_artifact(
        run_id,
        "report.json",
        b'{"ok":true}',
        lease=lease,
        content_type="application/json",
        metadata={"note": "Authorization: Bearer super-secret-token-value", "api_key": "raw-secret"},
        step=2,
    )
    assert env.kind == "artifact" and env.verdict == "allowed" and env.ok is True
    assert env.untrusted is True and env.redacted >= 2
    assert "super-secret-token-value" not in str(env.to_dict())
    assert "raw-secret" not in str(ref.to_dict())

    fetched = svc.get_artifact_bytes(ref, lease=lease, step=3)
    assert fetched == b'{"ok":true}'

    events = ledger.read(run_id)
    proof = Proof.from_envelopes(run_id, lease.lease_id, events, "PASS")
    assert len(proof.artifacts) == 1
    assert proof.artifacts[0]["artifact_id"] == ref.artifact_id
    assert proof.artifacts[0]["sha256"] == ref.sha256
    assert proof.artifacts[0]["size"] == len(b'{"ok":true}')

    # Tampering with stored bytes fails closed on readback
    bin_file = tmp_path / "artifacts" / run_id / f"{ref.artifact_id}.bin"
    bin_file.write_bytes(b'{"ok":false}')
    with pytest.raises(ArtifactError, match="sha256 mismatch"):
        svc.get_artifact_bytes(ref, lease=lease, step=4)

    assert svc.delete_run(run_id) == 1
    assert not (tmp_path / "artifacts" / run_id).exists()


def test_artifact_service_enforces_lease_and_scope(tmp_path):
    ledger = Ledger(tmp_path)
    svc = EchoArtifactService(LocalArtifactBackend(tmp_path), ledger=ledger, required_capability="echo.minio.put")
    run_id = new_id()

    # Missing lease -> gated envelope + ArtifactError(code="gated")
    with pytest.raises(ArtifactError) as missing_exc:
        svc.put_artifact(run_id, "out.txt", b"hello", lease=None, step=1)
    assert missing_exc.value.code == "gated"
    assert ledger.read(run_id)[0].verdict == "gated"

    # Lease without required capability -> gated
    wrong_lease = Lease.mint(run_id, ["echo.caps.search"], ttl_s=60, max_uses=2)
    with pytest.raises(ArtifactError) as scope_exc:
        svc.put_artifact(run_id, "out.txt", b"hello", lease=wrong_lease, step=2)
    assert scope_exc.value.code == "gated"

    # Valid lease with exact scope succeeds and consumes 1 lease use
    right_lease = Lease.mint(run_id, ["echo.minio.put"], ttl_s=60, max_uses=1)
    ref, _ = svc.put_artifact(run_id, "out.txt", b"hello", lease=right_lease, step=3)
    assert ref.size == 5 and right_lease.exhausted()


def test_artifact_validation_rejects_traversal_and_oversize(tmp_path):
    svc = EchoArtifactService(LocalArtifactBackend(tmp_path), max_bytes=8)
    run_id = new_id()
    lease = Lease.mint(run_id, ["echo.caps.search"], ttl_s=60, max_uses=5)
    for bad_name in ("../secret.txt", "a/b.txt", ".hidden", "bad space.txt", ""):
        with pytest.raises(ValidationError):
            svc.put_artifact(run_id, bad_name, b"ok", lease=lease)
    with pytest.raises(ArtifactError) as size_exc:
        svc.put_artifact(run_id, "big.bin", b"0123456789", lease=lease)
    assert size_exc.value.code == "denied"


def test_s3_sigv4_known_vector_and_credential_refusal(monkeypatch):
    stamp = datetime(2026, 11, 28, 12, 0, 0, tzinfo=timezone.utc)
    headers = sign_s3v4_headers(
        "PUT",
        "http://127.0.0.1:9000/storage-bucket/echo-adk/test.txt",
        access_key="TESTACCESSKEY0000001",
        secret_key="test-secret-signing-key-for-loopback-s3v4",
        region="us-east-1",
        payload_sha256=hashlib.sha256(b"hello").hexdigest(),
        now=stamp,
    )
    assert headers["X-Amz-Date"] == "20261128T120000Z"
    assert "Credential=TESTACCESSKEY0000001/20261128/us-east-1/s3/aws4_request" in headers["Authorization"]
    url = presign_s3v4_url(
        "http://127.0.0.1:9000/storage-bucket/echo-adk/test.txt",
        access_key="TESTACCESSKEY0000001",
        secret_key="test-secret-signing-key-for-loopback-s3v4",
        region="us-east-1",
        ttl_s=300,
        now=stamp,
    )
    assert "X-Amz-Signature=" in url and "test-secret-signing-key" not in url

    # R1: refuses credential fields in config and non-loopback endpoint without opt-in
    with pytest.raises(ValidationError, match="credential-shaped"):
        S3ArtifactBackend.from_config({"endpoint": "http://127.0.0.1:9000", "bucket": "storage-bucket", "secret_key": "nope"})
    monkeypatch.delenv("ECHO_ADK_ARTIFACT_ALLOW_REMOTE", raising=False)
    with pytest.raises(ValidationError, match="not loopback"):
        S3ArtifactBackend("http://anvil:9000", "storage-bucket")


def test_s3_backend_live_loopback_put_get_presign_delete_and_no_fallback(tmp_path, monkeypatch):
    import urllib.request

    with FakeS3Server() as s3:
        monkeypatch.setenv("ECHO_ADK_ARTIFACT_ACCESS_KEY", s3.access_key)
        monkeypatch.setenv("ECHO_ADK_ARTIFACT_SECRET_KEY", s3.secret_key)
        backend = S3ArtifactBackend(s3.url, "storage-bucket", region="us-east-1", index_dir=tmp_path)
        assert not hasattr(backend, "secret_key")  # R1: never stored on instance

        ledger = Ledger(tmp_path)
        svc = EchoArtifactService(backend, ledger=ledger)
        run_id = new_id()
        lease = Lease.mint(run_id, ["echo.caps.search"], ttl_s=300, max_uses=10)

        payload = b"governed s3 artifact payload"
        ref, env = svc.put_artifact(run_id, "bundle.bin", payload, lease=lease, step=1)
        assert ref.backend == "s3" and env.ok is True
        assert svc.get_artifact_bytes(ref, lease=lease, step=2) == payload

        # Presigned URL fetches exact bytes over plain HTTP GET with verified SigV4 signature
        signed_url = svc.presign_artifact_url(ref, lease=lease, ttl_s=120, step=3)
        with urllib.request.urlopen(signed_url, timeout=5) as resp:
            assert resp.status == 200 and resp.read() == payload

        # R2: S3 failure raises ArtifactError(provider="s3-artifact") with NO fallback to local files
        s3.fail_status = 503
        with pytest.raises(ArtifactError, match="no fallback was used") as outage:
            svc.put_artifact(run_id, "second.bin", b"data", lease=lease, step=4)
        assert outage.value.provider == "s3-artifact" and outage.value.code == "unavailable"

        s3.fail_status = None
        assert svc.delete_run(run_id) == 1
        assert not s3.objects


def test_bot_delete_wipes_local_run_artifacts(agents_copy, tmp_path):
    svc = AdkService(
        agents_copy,
        tmp_path / "state",
        model_factory=lambda _: ScriptedModel([final_action("ok")]),
        broker=FakeBroker(),
        start_scheduler=False,
    )
    try:
        with BackgroundServer(svc) as api:
            bot = http("POST", f"{api}/bots", {"name": "art-bot", "agent": "forge-steward", "daily_cost_cap_usd": 0})[2]
            http("POST", f"{api}/bots/{bot['bot_id']}/resume")
            queued = http("POST", f"{api}/bots/{bot['bot_id']}/message", {"text": "produce artifact"})[2]
            assert svc.bots.tick() == 1
            run_id = queued["run_id"]
            lease = Lease.mint(run_id, ["echo.caps.search"], ttl_s=60, max_uses=5)
            ref, _ = svc.artifacts.put_artifact(run_id, "trace.txt", b"bot output", lease=lease)
            assert (svc.state_dir / "artifacts" / run_id / f"{ref.artifact_id}.bin").is_file()

            status, _, deleted = http("DELETE", f"{api}/bots/{bot['bot_id']}")
            assert status == 200 and deleted["deleted"] is True
            assert not (svc.state_dir / "artifacts" / run_id).exists()
    finally:
        svc.close()


def test_artifact_ref_strict_serialization():
    ref = ArtifactRef(
        artifact_id=new_id(),
        run_id=new_id(),
        name="data.txt",
        content_type="text/plain",
        size=4,
        sha256=hashlib.sha256(b"data").hexdigest(),
        backend="local",
        key="a/b/data.txt",
        created_at="2026-11-28T00:00:00+00:00",
    )
    assert ArtifactRef.from_dict(ref.to_dict()) == ref
    with pytest.raises(ValidationError, match="unknown field"):
        ArtifactRef.from_dict({**ref.to_dict(), "extra": 1})
