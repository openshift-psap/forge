"""Tests for library/token.py (Rule 10)."""

from __future__ import annotations

import base64
import json
import time

from forge.projects.dch_perf.library.token import token_expired


def _make_jwt(exp: float) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload_bytes = json.dumps({"exp": exp}).encode()
    payload = base64.urlsafe_b64encode(payload_bytes).rstrip(b"=").decode()
    return f"{header}.{payload}.fake_signature"


def test_token_expired_when_empty() -> None:
    assert token_expired("") is True
    assert token_expired(None) is True  # type: ignore[arg-type]


def test_token_expired_when_malformed() -> None:
    assert token_expired("not-a-jwt") is True
    assert token_expired("a.b") is True


def test_token_not_expired_with_future_exp() -> None:
    jwt = _make_jwt(exp=time.time() + 3600)
    assert token_expired(jwt) is False


def test_token_expired_when_past_exp() -> None:
    jwt = _make_jwt(exp=time.time() - 10)
    assert token_expired(jwt) is True


def test_token_expired_within_margin() -> None:
    # exp is 30s away, margin is 60s → should count as expired
    jwt = _make_jwt(exp=time.time() + 30)
    assert token_expired(jwt, margin_s=60) is True


def _make_jwt_no_exp() -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = base64.urlsafe_b64encode(b'{"sub":"test"}').rstrip(b"=").decode()
    return f"{header}.{payload}.sig"


def test_token_expired_no_exp_claim() -> None:
    # Missing exp should be treated as expired (fail closed)
    jwt = _make_jwt_no_exp()
    assert token_expired(jwt) is True


def test_token_expired_nbf_future() -> None:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = (
        base64.urlsafe_b64encode(
            json.dumps({"exp": time.time() + 3600, "nbf": time.time() + 600}).encode()
        )
        .rstrip(b"=")
        .decode()
    )
    jwt = f"{header}.{payload}.sig"
    assert token_expired(jwt) is True


def test_token_expired_empty_signature() -> None:
    header = base64.urlsafe_b64encode(b'{"alg":"RS256"}').rstrip(b"=").decode()
    payload = (
        base64.urlsafe_b64encode(json.dumps({"exp": time.time() + 3600}).encode())
        .rstrip(b"=")
        .decode()
    )
    jwt = f"{header}.{payload}."
    assert token_expired(jwt) is True
