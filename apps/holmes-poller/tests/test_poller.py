"""Unit tests for poller.py: Holmes API key, recurrence memory, settle delay.

Run from apps/holmes-poller:  python -m pytest
Needs only requests, redis and pytest; no network, Redis or Holmes.
"""

import logging
import os
import sys
from datetime import datetime, timedelta, timezone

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
    """Records every request; Holmes answers with `holmes_status`.

    `alerts` is what Alerta's GET /alerts returns (run_cycle tests).
    """

    def __init__(self, holmes_status=200, alerts=None, analysis="root cause"):
        self.holmes_status = holmes_status
        self.alerts = alerts or []
        self.analysis = analysis
        self.posts = []
        self.puts = []

    def get(self, url, params=None, headers=None, timeout=None):
        return FakeResponse(200, payload={"alerts": self.alerts}, url=url)

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append({"url": url, "json": json, "headers": headers})
        if url.endswith("/api/chat"):
            return FakeResponse(self.holmes_status, payload={"analysis": self.analysis}, url=url)
        return FakeResponse(200)

    def put(self, url, json=None, headers=None, timeout=None):
        self.puts.append({"url": url, "json": json})
        return FakeResponse(200)


class FakeRedis:
    """The Redis subset the poller uses, with TTLs on a clock tests can advance."""

    def __init__(self):
        self.store = {}
        self.expiry = {}
        self.now = 0.0

    def advance(self, seconds):
        self.now += seconds

    def _live(self, key):
        if key in self.expiry and self.expiry[key] <= self.now:
            self.store.pop(key, None)
            self.expiry.pop(key, None)
        return key in self.store

    def get(self, key):
        return self.store.get(key) if self._live(key) else None

    def exists(self, key):
        return int(self._live(key))

    def set(self, key, value, nx=False, ex=None):
        if nx and self._live(key):
            return None
        self.store[key] = value
        self.expiry.pop(key, None)
        if ex:
            self.expiry[key] = self.now + ex
        return True

    def delete(self, key):
        self.expiry.pop(key, None)
        return int(self.store.pop(key, None) is not None)

    def incr(self, key):
        self.store[key] = int(self.get(key) or 0) + 1
        return self.store[key]

    def expire(self, key, seconds):
        if not self._live(key):
            return False
        self.expiry[key] = self.now + seconds
        return True

    def hset(self, key, mapping):
        if not self._live(key):
            self.store[key] = {}
        self.store[key].update({k: str(v) for k, v in mapping.items()})
        return len(mapping)

    def hgetall(self, key):
        return dict(self.store[key]) if self._live(key) else {}

    def hincrby(self, key, field, amount):
        if not self._live(key):
            self.store[key] = {}
        value = int(self.store[key].get(field, 0)) + amount
        self.store[key][field] = str(value)
        return value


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
        recurrence_window_seconds=604800,
        settle_seconds=600,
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


# --- recurrence identity -----------------------------------------------------

OLD = "2026-01-01T00:00:00.000Z"  # long settled


def ksm_job_failed(alert_id="j1", resource="10.42.1.182:8080", job_names=("risk-inventory-fleet-29948715",), severity="critical"):
    """Shape of a real Alerta KubeJobFailed alert: resource is the KSM scrape address."""
    tags = [
        "pod=kps-kube-state-metrics-ffc89f956-zg6v8",
        "container=kube-state-metrics",
        "endpoint=http",
        "__replica__=prom-agent-kps-0",
        "namespace=elastic",
        "cluster=k8s-infra",
        "severity=warning",
    ] + [f"job_name={j}" for j in job_names]
    return {
        "id": alert_id,
        "environment": "k8s-infra",
        "event": "KubeJobFailed",
        "resource": resource,
        "severity": severity,
        "service": ["kps-kube-state-metrics"],
        "tags": tags,
        "attributes": {},
        "createTime": OLD,
        "receiveTime": OLD,
        "updateTime": OLD,
    }


def test_identity_ksm_job_alert_names_the_cronjob_not_the_exporter():
    a = ksm_job_failed(job_names=("risk-inventory-fleet-29948715", "risk-inventory-fleet-29945535"))
    assert poller.alert_identity(a) == ["elastic/cronjob/risk-inventory-fleet"]


def test_identity_stable_across_exporter_restart():
    before = ksm_job_failed(resource="10.42.1.182:8080")
    after = ksm_job_failed(resource="10.42.3.70:8080", job_names=("risk-inventory-fleet-29957700",))
    after["tags"][0] = "pod=kps-kube-state-metrics-5b7f87d8b5-lwkd2"
    assert poller.alert_identity(before) == poller.alert_identity(after)


def test_identity_two_failing_jobs_are_two_objects():
    a = ksm_job_failed(job_names=("risk-inventory-fleet-29948715", "risk-inventory-external-29955315", "n8n-workflows-apply"))
    assert poller.alert_identity(a) == [
        "elastic/cronjob/risk-inventory-external",
        "elastic/cronjob/risk-inventory-fleet",
        "elastic/job/n8n-workflows-apply",
    ]


def test_identity_ksm_crashloop_uses_pod_owner():
    a = {
        "event": "KubePodCrashLooping",
        "resource": "10.42.1.182:8080",
        "service": ["kps-kube-state-metrics"],
        "tags": [
            "namespace=elastic",
            "pod=risk-inventory-collector-6b4c7d955c-zhzzh",
            "pod=risk-inventory-collector-5964bd6b85-4klwp",
            "pod=risk-inventory-node-packages-sznbn",
            "container=risk-inventory",
        ],
    }
    assert poller.alert_identity(a) == [
        "elastic/pod/risk-inventory-collector",
        "elastic/pod/risk-inventory-node-packages",
    ]


def test_identity_statefulset_pod_keeps_ordinal_and_ignores_node_address():
    a = {
        "event": "MimirAllocatingTooMuchMemory",
        "resource": "172.16.9.125:10250",
        "service": ["kps-kubelet"],
        "tags": ["namespace=monitoring", "pod=mimir-ingester-1", "node=k8s-worker-05"],
    }
    assert poller.alert_identity(a) == ["monitoring/pod/mimir-ingester-1"]


def test_identity_node_alert_skips_the_exporter_pod():
    # kured's own pod carries the alert; the failing thing is the node.
    a = {
        "event": "KuredRebootStuck",
        "resource": "10.42.4.28:8080",
        "service": ["kured"],
        "tags": ["namespace=kube-system", "pod=kured-b8k6h", "node=k8s-master-05", "container=kured"],
    }
    assert poller.alert_identity(a) == ["-/node/k8s-master-05"]


def test_identity_host_alert():
    a = {"event": "AiboxDiskUsageHigh", "resource": "ai-box.bernardi.lan:9100", "tags": ["host=ai-box", "mountpoint=/srv/ai"]}
    assert poller.alert_identity(a) == ["-/host/ai-box"]


def test_identity_without_object_labels_falls_back_to_resource_or_alert():
    with_resource = {"event": "TargetDown", "resource": "192.168.20.10:9100", "tags": ["severity=warning"]}
    assert poller.alert_identity(with_resource) == ["-/resource/192.168.20.10:9100"]
    no_resource = {"event": "MimirRequestLatency", "resource": "n/a", "tags": ["namespace=monitoring", "route=api_v1_push"]}
    assert poller.alert_identity(no_resource) == ["monitoring/alert/-"]
    nothing = {"event": "Watchdog", "resource": "n/a", "tags": []}
    assert poller.alert_identity(nothing) == ["-/alert/-"]


# --- recurrence memory (run_cycle) ---------------------------------------------


def _slack_posts(session):
    return [p for p in session.posts if p["url"] == "http://slack/hook"]


def _cycle(session, r, cfg):
    poller.run_cycle(session, r, cfg, 1)


def test_repeat_inside_window_costs_nothing(k8s_infra_env, cfg):
    r = FakeRedis()
    first = FakeSession(alerts=[ksm_job_failed("j1")], analysis="the fleet job lacks a secret")
    _cycle(first, r, cfg)
    assert len(_chat_posts(first)) == 1
    assert poller.get_daily_budget_spent(r) == 1

    # Next day: the alert closed, KSM restarted, a new Alerta alert for the
    # same CronJob arrives with a new resource.
    r.advance(86400)
    second = FakeSession(alerts=[ksm_job_failed("j2", resource="10.42.3.70:8080", job_names=("risk-inventory-fleet-29957700",))])
    _cycle(second, r, cfg)

    assert _chat_posts(second) == []
    assert poller.get_daily_budget_spent(r) == 1
    (slack,) = _slack_posts(second)
    assert "2nd time this week" in slack["json"]["text"]
    assert "the fleet job lacks a secret" in slack["json"]["text"]
    attrs = [p["json"]["attributes"] for p in second.puts if "attributes" in p["json"]]
    assert attrs[0]["holmesInvestigated"] == "repeat"
    assert attrs[0]["holmesRepeatCount"] == "2"
    notes = [p["json"]["text"] for p in second.puts if "text" in p["json"]]
    assert "the fleet job lacks a secret" in notes[0]


def test_repeat_count_keeps_climbing(k8s_infra_env, cfg):
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1")]), r, cfg)
    texts = []
    for n in range(2, 5):
        r.advance(7200)
        s = FakeSession(alerts=[ksm_job_failed(f"j{n}")])
        _cycle(s, r, cfg)
        assert _chat_posts(s) == []
        texts.append(_slack_posts(s)[0]["json"]["text"])
    assert "4th time this week" in texts[-1]
    assert poller.get_daily_budget_spent(r) == 1


def test_repeat_after_window_is_investigated_once(k8s_infra_env, cfg):
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1")]), r, cfg)
    r.advance(cfg.recurrence_window_seconds + 1)
    later = FakeSession(alerts=[ksm_job_failed("j2")])
    _cycle(later, r, cfg)
    assert len(_chat_posts(later)) == 1
    # A week later yesterday's counter has expired: one charge, on the new day.
    assert poller.get_daily_budget_spent(r) == 1
    assert _slack_posts(later) and ":mag:" in _slack_posts(later)[0]["json"]["text"]


def test_failed_previous_run_is_retried(k8s_infra_env, cfg):
    r = FakeRedis()
    failing = FakeSession(holmes_status=500, alerts=[ksm_job_failed("j1")])
    _cycle(failing, r, cfg)
    assert len(_chat_posts(failing)) == 1
    assert poller.get_daily_budget_spent(r) == 0

    r.advance(cfg.cooldown_seconds + 1)
    retry = FakeSession(alerts=[ksm_job_failed("j2", resource="10.42.3.70:8080")])
    _cycle(retry, r, cfg)
    assert len(_chat_posts(retry)) == 1
    assert poller.get_daily_budget_spent(r) == 1


def test_higher_severity_is_investigated_again(k8s_infra_env, cfg):
    cfg.severities = {"critical", "warning"}
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1", severity="warning")]), r, cfg)
    r.advance(cfg.cooldown_seconds + 1)
    worse = FakeSession(alerts=[ksm_job_failed("j2", severity="critical")])
    _cycle(worse, r, cfg)
    assert len(_chat_posts(worse)) == 1


def test_lower_or_equal_severity_is_still_a_repeat(k8s_infra_env, cfg):
    cfg.severities = {"critical", "warning"}
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1", severity="critical")]), r, cfg)
    r.advance(cfg.cooldown_seconds + 1)
    milder = FakeSession(alerts=[ksm_job_failed("j2", severity="warning")])
    _cycle(milder, r, cfg)
    assert _chat_posts(milder) == []


def test_new_failing_object_is_not_a_repeat(k8s_infra_env, cfg):
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1")]), r, cfg)
    r.advance(cfg.cooldown_seconds + 1)
    other = FakeSession(alerts=[ksm_job_failed("j2", job_names=("risk-inventory-fleet-1", "risk-inventory-external-29955315"))])
    _cycle(other, r, cfg)
    assert len(_chat_posts(other)) == 1


def test_recurrence_window_zero_disables_memory(k8s_infra_env, cfg):
    cfg.recurrence_window_seconds = 0
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1")]), r, cfg)
    r.advance(cfg.cooldown_seconds + 1)
    again = FakeSession(alerts=[ksm_job_failed("j2")])
    _cycle(again, r, cfg)
    assert len(_chat_posts(again)) == 1
    assert not any(k.startswith("holmes:recur:") for k in r.store)


def test_repeat_mark_makes_the_alert_ineligible(cfg, k8s_infra_env):
    a = ksm_job_failed()
    a["attributes"] = {"holmesInvestigated": "repeat", "holmesMarkedAt": "2026-01-01T00:00:00Z"}
    assert not poller.is_eligible(a, cfg)
    assert not poller.mark_has_expired(a["attributes"], cfg.retry_marked_after)


def test_redis_keys_from_0_3_0_still_apply(k8s_infra_env, cfg):
    r = FakeRedis()
    a = ksm_job_failed("j1")
    # A cooldown claimed by 0.3.0 for this fingerprint holds the alert back.
    r.set("holmes:cooldown:k8s-infra:KubeJobFailed:10.42.1.182:8080", "1", ex=3600)
    s = FakeSession(alerts=[a])
    _cycle(s, r, cfg)
    assert _chat_posts(s) == []
    # Today's 0.3.0 budget counter is the same key and still caps spend.
    r.advance(3601)
    r.set(poller._budget_key(), "5")
    s = FakeSession(alerts=[a])
    _cycle(s, r, cfg)
    assert _chat_posts(s) == []
    assert any(p["json"].get("attributes", {}).get("holmesInvestigated") == "skipped-budget" for p in s.puts)


# --- settle delay ----------------------------------------------------------------


def _iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%S.000Z")


def test_young_alert_waits_and_costs_nothing(k8s_infra_env, cfg):
    a = ksm_job_failed()
    a["createTime"] = a["receiveTime"] = a["updateTime"] = _iso(datetime.now(timezone.utc) - timedelta(seconds=120))
    s = FakeSession(alerts=[a])
    r = FakeRedis()
    _cycle(s, r, cfg)
    assert _chat_posts(s) == [] and s.puts == []
    assert r.store == {}


def test_alert_open_longer_than_settle_is_investigated(k8s_infra_env, cfg):
    a = ksm_job_failed()
    a["createTime"] = a["receiveTime"] = a["updateTime"] = _iso(datetime.now(timezone.utc) - timedelta(seconds=601))
    s = FakeSession(alerts=[a])
    _cycle(s, FakeRedis(), cfg)
    assert len(_chat_posts(s)) == 1


def test_settle_counts_from_the_reopen_not_the_creation():
    now = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
    a = {"createTime": "2026-12-01T00:00:00.000Z", "receiveTime": "2026-12-01T00:00:00.000Z", "updateTime": _iso(now - timedelta(seconds=60))}
    assert not poller.has_settled(a, 600, now)
    assert poller.has_settled(a, 600, now + timedelta(seconds=600))


def test_settle_zero_disables_and_missing_timestamps_do_not_block():
    young = {"updateTime": _iso(datetime.now(timezone.utc))}
    assert poller.has_settled(young, 0)
    assert poller.has_settled({}, 600)


# --- settings ----------------------------------------------------------------------


_LIMIT_VARS = (
    "POLL_INTERVAL", "SETTLE_SECONDS", "RECURRENCE_WINDOW_SECONDS", "COOLDOWN_SECONDS",
    "DAILY_BUDGET", "MAX_ATTEMPTS", "RETRY_MARKED_AFTER", "MAX_ALERTS_PER_INCIDENT",
    "MAX_CONTEXT_ALERTS", "HOLMES_TIMEOUT",
)


@pytest.fixture
def base_env(monkeypatch):
    monkeypatch.setenv("ALERTA_API_KEY", "alerta-key")
    monkeypatch.setenv("REDIS_URL", "redis://unused")
    for name in _LIMIT_VARS + ("SEVERITIES",):
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_new_settings_defaults(base_env):
    c = poller.load_config()
    assert c.recurrence_window_seconds == 604800
    assert c.settle_seconds == 600


def test_settings_are_read_from_the_environment(base_env):
    base_env.setenv("RECURRENCE_WINDOW_SECONDS", "0")
    base_env.setenv("SETTLE_SECONDS", "300")
    base_env.setenv("MAX_ATTEMPTS", "7")
    c = poller.load_config()
    assert (c.recurrence_window_seconds, c.settle_seconds, c.max_attempts) == (0, 300, 7)


@pytest.mark.parametrize("value", ["ten", "-1"])
def test_bad_setting_stops_startup_with_its_name(base_env, value):
    base_env.setenv("SETTLE_SECONDS", value)
    with pytest.raises(SystemExit, match="SETTLE_SECONDS"):
        poller.load_config()


def test_startup_line_lists_every_limit(base_env):
    line = poller.describe_limits(poller.load_config())
    for name in _LIMIT_VARS + ("SEVERITIES",):
        assert f"{name}=" in line
    assert "alerta-key" not in line
