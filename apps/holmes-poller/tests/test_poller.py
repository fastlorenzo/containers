"""Unit tests for the Holmes API key handling in poller.py.

Run from apps/holmes-poller:  python -m pytest
Needs only requests, redis and pytest; no network, Redis or Holmes.
"""

import logging
import os
import sys

import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import poller  # noqa: E402

FAKE_KEY = "0123456789abcdef" * 4


class FakeResponse:
    def __init__(self, status_code=200, payload=None, url="http://holmes/api/chat"):
        self.status_code = status_code
        self._payload = payload if payload is not None else {"analysis": "root cause"}
        self.url = url

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(
                f"{self.status_code} Client Error: Unauthorized for url: {self.url}",
                response=self,
            )

    def json(self):
        return self._payload


class FakeSession:
    """Records every request; Holmes answers with `holmes_status`."""

    def __init__(self, holmes_status=200):
        self.holmes_status = holmes_status
        self.posts = []
        self.puts = []

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append({"url": url, "json": json, "headers": headers})
        if url.endswith("/api/chat"):
            return FakeResponse(self.holmes_status, url=url)
        return FakeResponse(200)

    def put(self, url, json=None, headers=None, timeout=None):
        self.puts.append({"url": url, "json": json})
        return FakeResponse(200)


class FakeRedis:
    def __init__(self):
        self.store = {}

    def get(self, key):
        return self.store.get(key)

    def incr(self, key):
        self.store[key] = int(self.store.get(key, 0)) + 1
        return self.store[key]

    def expire(self, key, seconds):
        return True


@pytest.fixture
def cfg():
    return poller.Config(
        alerta_url="http://alerta/api",
        alerta_api_key="alerta-key",
        redis_url="redis://unused",
        poll_interval=60,
        daily_budget=5,
        cooldown_seconds=3600,
        severities={"critical"},
        holmes_timeout=5,
        max_attempts=3,
        heartbeat_file="/tmp/unused",
        max_alerts_per_incident=5,
        max_context_alerts=20,
        retry_marked_after=21600,
    )


@pytest.fixture
def k8s_infra_env(monkeypatch):
    monkeypatch.setenv("HOLMES_URL_K8S_INFRA", "http://holmes")
    monkeypatch.setenv("SLACK_WEBHOOK_K8S_INFRA", "http://slack/hook")
    monkeypatch.delenv("HOLMES_API_KEY_K8S_INFRA", raising=False)
    return monkeypatch


ALERT = {"id": "a1", "environment": "k8s-infra", "event": "E", "resource": "r", "severity": "critical"}


def _chat_posts(session):
    return [p for p in session.posts if p["url"].endswith("/api/chat")]


# --- call_holmes -----------------------------------------------------------


def test_call_holmes_sends_x_api_key_header():
    session = FakeSession()
    assert poller.call_holmes(session, "http://holmes", "p", 5, FAKE_KEY) == "root cause"
    assert session.posts[0]["headers"] == {"X-API-Key": FAKE_KEY}


@pytest.mark.parametrize("api_key", [None, ""])
def test_call_holmes_without_key_sends_no_credential(api_key):
    session = FakeSession()
    poller.call_holmes(session, "http://holmes", "p", 5, api_key)
    assert session.posts[0]["headers"] is None


def test_call_holmes_default_signature_unchanged():
    session = FakeSession()
    poller.call_holmes(session, "http://holmes", "p", 5)
    assert session.posts[0]["headers"] is None
    assert session.posts[0]["json"] == {"ask": "p", "request_source": "episode_poller"}


# --- env lookup ------------------------------------------------------------


def test_env_holmes_api_key_per_environment(monkeypatch):
    monkeypatch.setenv("HOLMES_API_KEY_K8S_HOME", FAKE_KEY)
    monkeypatch.delenv("HOLMES_API_KEY_K8S_INFRA", raising=False)
    assert poller.env_holmes_api_key("k8s-home") == FAKE_KEY
    assert poller.env_holmes_api_key("k8s-infra") is None


@pytest.mark.parametrize("value", ["", "   "])
def test_env_holmes_api_key_blank_is_unset(monkeypatch, value):
    monkeypatch.setenv("HOLMES_API_KEY_K8S_HOME", value)
    assert poller.env_holmes_api_key("k8s-home") is None


def test_configured_holmes_key_envs_lists_names_not_values(monkeypatch):
    for name in [n for n in os.environ if n.startswith("HOLMES_API_KEY_")]:
        monkeypatch.delenv(name)
    monkeypatch.setenv("HOLMES_API_KEY_K8S_HOME", FAKE_KEY)
    monkeypatch.setenv("HOLMES_API_KEY_K8S_INFRA", "")
    names = poller.configured_holmes_key_envs()
    assert names == ["HOLMES_API_KEY_K8S_HOME"]
    assert FAKE_KEY not in "".join(names)


# --- process_incident wiring -------------------------------------------------


def test_process_incident_sends_the_environments_key(k8s_infra_env, cfg):
    k8s_infra_env.setenv("HOLMES_API_KEY_K8S_INFRA", FAKE_KEY)
    session = FakeSession()
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [dict(ALERT)], [])
    (chat,) = _chat_posts(session)
    assert chat["headers"] == {"X-API-Key": FAKE_KEY}


def test_process_incident_without_key_behaves_as_before(k8s_infra_env, cfg):
    session = FakeSession()
    r = FakeRedis()
    poller.process_incident(session, r, cfg, "k8s-infra", [dict(ALERT)], [])
    (chat,) = _chat_posts(session)
    assert chat["headers"] is None
    # Successful investigation still charges the budget and marks the alert.
    assert poller.get_daily_budget_spent(r) == 1
    assert any(p["json"].get("attributes", {}).get("holmesInvestigated") == "true" for p in session.puts)


def test_unauthorized_never_logs_the_key(k8s_infra_env, cfg, caplog):
    k8s_infra_env.setenv("HOLMES_API_KEY_K8S_INFRA", FAKE_KEY)
    session = FakeSession(holmes_status=401)
    r = FakeRedis()
    with caplog.at_level(logging.DEBUG, logger="holmes-poller"):
        poller.process_incident(session, r, cfg, "k8s-infra", [dict(ALERT)], [])
    assert "401" in caplog.text
    assert FAKE_KEY not in caplog.text
    # A failed call is still an attempt failure and is not charged to the budget.
    assert poller.get_daily_budget_spent(r) == 0
    assert any(p["json"].get("attributes", {}).get("holmesAttempts") == "1" for p in session.puts)
