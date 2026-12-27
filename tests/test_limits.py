import subprocess

import pytest
from fastapi.testclient import TestClient

import kavach.app as app_module
from kavach import config, ingest
from kavach.store import RateLimiter


@pytest.fixture
def client(monkeypatch, fake_gateway):
    monkeypatch.setattr(app_module, "gateway", fake_gateway())
    monkeypatch.setattr(app_module, "limiter", RateLimiter(10_000))
    with TestClient(app_module.app) as c:
        yield c


def _chunks(total: int, size: int = 64 * 1024):
    for _ in range(total // size + 1):
        yield b"x" * size


def test_spoofed_forwarded_for_does_not_reset_the_rate_limit(client, monkeypatch):
    monkeypatch.setattr(app_module, "TRUST_PROXY", True)
    monkeypatch.setattr(app_module, "limiter", RateLimiter(1))
    codes = [
        client.post("/api/analyze", data={}, headers={"X-Forwarded-For": f"{spoofed}, 203.0.113.7"}).status_code
        for spoofed in ("1.1.1.1", "2.2.2.2")
    ]
    assert codes == [400, 429]


def test_forwarded_for_is_ignored_without_a_trusted_proxy(client, monkeypatch):
    monkeypatch.setattr(app_module, "TRUST_PROXY", False)
    monkeypatch.setattr(app_module, "limiter", RateLimiter(1))
    codes = [client.post("/api/analyze", data={}, headers={"X-Forwarded-For": ip}).status_code for ip in ("1.1.1.1", "2.2.2.2")]
    assert codes == [400, 429]


def test_complaint_is_rate_limited(client, monkeypatch):
    monkeypatch.setattr(app_module, "limiter", RateLimiter(0))
    body = {
        "source": {"modality": "text", "segments": []},
        "analysis": {"document_kind": "sms", "claimed_sender": "", "summary": "", "findings": [],
                     "risk_score": 0, "verdict": "low_risk"},
    }
    assert client.post("/api/complaint", json=body).status_code == 429


def test_declared_oversize_body_is_rejected(client):
    r = client.post("/api/complaint", content=b"x" * (app_module.MAX_CONTEXT_BYTES + 1), headers={"Content-Type": "application/json"})
    assert r.status_code == 413 and "error" in r.json()


def test_chunked_oversize_body_is_rejected(client):
    r = client.post("/api/complaint", content=_chunks(app_module.MAX_CONTEXT_BYTES), headers={"Content-Type": "application/json"})
    assert "content-length" not in r.request.headers
    assert r.status_code == 413 and "error" in r.json()


def test_validation_errors_use_the_error_envelope(client):
    r = client.post("/api/complaint", json={"source": {}})
    assert r.status_code == 422
    assert set(r.json()) == {"error"} and "source" in r.json()["error"]


@pytest.mark.parametrize("value", ["abc", "0", "-3"])
def test_bad_numeric_setting_is_named_at_startup(monkeypatch, value):
    monkeypatch.setenv("KAVACH_MAX_UPLOAD_MB", value)
    with pytest.raises(RuntimeError, match="KAVACH_MAX_UPLOAD_MB"):
        config._int("KAVACH_MAX_UPLOAD_MB", 25)


def test_blank_numeric_setting_uses_the_default(monkeypatch):
    monkeypatch.setenv("KAVACH_MAX_UPLOAD_MB", "")
    assert config._int("KAVACH_MAX_UPLOAD_MB", 25) == 25


def test_ffmpeg_timeout_is_a_user_facing_error(monkeypatch, tmp_path):
    def slow(cmd, **kwargs):
        raise subprocess.TimeoutExpired(cmd, kwargs["timeout"])

    monkeypatch.setattr(ingest, "_ffmpeg", lambda: "ffmpeg")
    monkeypatch.setattr(ingest.subprocess, "run", slow)
    with pytest.raises(ingest.InputError, match="too long"):
        ingest.normalise_audio(tmp_path / "in.wav", tmp_path / "out.wav", 60)
