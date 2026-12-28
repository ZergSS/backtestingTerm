import asyncio
import ssl

import certifi
import httpx
import pytest

from app.providers.bybit_tls_probe import describe_error, probe
from app.providers.network import bybit_verify


def test_default_trust_unchanged(monkeypatch):
    monkeypatch.delenv("BYBIT_CA_BUNDLE", raising=False)
    assert bybit_verify() is True
    context = ssl.create_default_context(cafile=certifi.where())
    assert bybit_verify(context) is context


def test_configured_bundle_preserves_certificate_and_host_verification(monkeypatch):
    monkeypatch.setenv("BYBIT_CA_BUNDLE", certifi.where())
    context = bybit_verify()
    assert context.verify_mode == ssl.CERT_REQUIRED
    assert context.check_hostname
    assert context.cert_store_stats()["x509_ca"] > 0


def test_invalid_explicit_bundle_fails_closed(monkeypatch, tmp_path):
    monkeypatch.setenv("BYBIT_CA_BUNDLE", str(tmp_path / "not-present.pem"))
    with pytest.raises(ValueError, match="BYBIT_CA_BUNDLE is missing or invalid"):
        bybit_verify()
    invalid = tmp_path / "invalid.pem"
    invalid.write_text("Not a PEM certificate")
    monkeypatch.setenv("BYBIT_CA_BUNDLE", str(invalid))
    with pytest.raises(ValueError, match="BYBIT_CA_BUNDLE is missing or invalid"):
        bybit_verify()


def test_tls_probe_success_and_http_failure(monkeypatch, capsys):
    def transport(status):
        def factory(*args, **kwargs):
            assert kwargs["verify"] is True
            return httpx.MockTransport(lambda request: httpx.Response(
                status, json={"retCode": 0, "result": {"list": [[]]}}))
        return factory

    monkeypatch.setattr("app.providers.bybit_tls_probe.ReliableTransport", transport(200))
    assert asyncio.run(probe("test", lambda: True))
    assert "HTTP 200, retCode=0, candles=1" in capsys.readouterr().out
    monkeypatch.setattr("app.providers.bybit_tls_probe.ReliableTransport", transport(403))
    assert not asyncio.run(probe("test", lambda: True))
    assert "HTTP 403" in capsys.readouterr().out


def test_probe_displays_verification_code_without_raw_request_error():
    cause = ssl.SSLCertVerificationError("private message")
    cause.verify_code = 19
    cause.verify_message = "self-signed certificate in certificate chain"
    error = httpx.ConnectError("private URL")
    error.__cause__ = cause
    assert describe_error(error) == (
        "TLS verification failed: code=19, self-signed certificate in certificate chain")
