"""Unit tests for poller.py: Holmes API key, recurrence memory, settle delay.

Run from apps/holmes-poller:  python -m pytest
Needs only requests, redis and pytest; no network, Redis or Holmes.
"""

import logging
import os
import re
import sys
from datetime import datetime, timedelta, timezone

import pytest
import requests

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

import poller  # noqa: E402

poller._THREAD_PAUSE_SECONDS = 0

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

    def __init__(
        self,
        holmes_status=200,
        alerts=None,
        analysis="root cause",
        chat_payload=None,
        slack_status=200,
        slack_api_payload=None,
    ):
        self.holmes_status = holmes_status
        self.alerts = alerts or []
        self.analysis = analysis
        # Full /api/chat body (e.g. with metadata); default {"analysis": ...}.
        self.chat_payload = chat_payload
        self.slack_status = slack_status
        # chat.postMessage reply; default {"ok": True}.
        self.slack_api_payload = slack_api_payload
        self.posts = []
        self.puts = []

    def get(self, url, params=None, headers=None, timeout=None):
        return FakeResponse(200, payload={"alerts": self.alerts}, url=url)

    def post(self, url, json=None, headers=None, timeout=None):
        self.posts.append({"url": url, "json": json, "headers": headers})
        if url.endswith("/api/chat"):
            payload = self.chat_payload if self.chat_payload is not None else {"analysis": self.analysis}
            return FakeResponse(self.holmes_status, payload=payload, url=url)
        if url == poller.SLACK_API_URL:
            payload = self.slack_api_payload if self.slack_api_payload is not None else {"ok": True, "ts": f"17.{len(self.posts)}"}
            return FakeResponse(200, payload=payload, url=url)
        return FakeResponse(self.slack_status, url=url)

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

    def scan_iter(self, match=None, count=None):
        # The subset of Redis glob syntax the poller builds: `\x` is a
        # literal x, an unescaped `*` matches anything.
        regex = None
        if match is not None:
            parts, i = [], 0
            while i < len(match):
                if match[i] == "\\" and i + 1 < len(match):
                    parts.append(re.escape(match[i + 1]))
                    i += 2
                    continue
                parts.append(".*" if match[i] == "*" else re.escape(match[i]))
                i += 1
            regex = re.compile("^" + "".join(parts) + "$", re.S)
        for key in list(self.store):
            if self._live(key) and (regex is None or regex.match(key)):
                yield key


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
    attrs = [p["json"]["attributes"] for p in second.puts if "attributes" in p["json"]]
    assert attrs[0]["holmesInvestigated"] == "repeat"
    assert attrs[0]["holmesRepeatCount"] == "2"
    notes = [p["json"]["text"] for p in second.puts if "text" in p["json"]]
    assert "the fleet job lacks a secret" in notes[0]


def test_repeat_count_keeps_climbing(k8s_infra_env, cfg):
    cfg.repeat_notice_seconds = 0  # announce every repeat, as 0.4.x did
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


# --- non-answers (0.4.1) -------------------------------------------------------

# The exact reply Holmes 0.49 gave on 2026-12-17 when coder (the fallback
# model) ran out of context: HTTP 200, this text as `analysis`.
LENGTH_REPLY = (
    "The model ended its turn without an answer (finish_reason: length). "
    "Try the request again."
)
# The same reply with the response fields Holmes sends alongside it.
LENGTH_PAYLOAD = {
    "analysis": LENGTH_REPLY,
    "conversation_history": [],
    "metadata": {
        "finish_reason": "length",
        "usage": {"prompt_tokens": 129917, "completion_tokens": 1155, "total_tokens": 131072},
        "max_tokens": 200000,
        "max_output_tokens": 64000,
    },
}


def _attrs(session):
    return [p["json"]["attributes"] for p in session.puts if "attributes" in p["json"]]


def _notes(session):
    return [p for p in session.puts if p["url"].endswith("/note")]


def _rca_posts(session):
    return [p for p in _slack_posts(session) if ":mag:" in p["json"]["text"]]


def _recur_keys(r):
    return [k for k in r.store if k.startswith("holmes:recur:")]


@pytest.mark.parametrize(
    "payload",
    [{"analysis": LENGTH_REPLY}, LENGTH_PAYLOAD],
    ids=["text-only", "with-metadata"],
)
def test_exact_length_reply_is_a_failed_investigation(k8s_infra_env, cfg, payload):
    r = FakeRedis()
    session = FakeSession(alerts=[ksm_job_failed("j1")], chat_payload=payload)
    _cycle(session, r, cfg)

    assert len(_chat_posts(session)) == 1
    assert _rca_posts(session) == []          # no Slack "analysis" post
    assert _slack_posts(session) == []        # attempt 1 of 3: nothing to announce yet
    assert _recur_keys(r) == []               # nothing in recurrence memory
    assert _notes(session) == []              # no analysis note on the alert
    (attrs,) = _attrs(session)
    assert "holmesInvestigated" not in attrs  # not marked investigated
    assert attrs["holmesAttempts"] == "1"
    assert "finish_reason=length" in attrs["holmesLastFailure"]
    # The run happened, so it is charged, and counted as a non-answer.
    assert poller.get_daily_budget_spent(r) == 1
    assert r.hgetall(poller._no_answer_key())["count"] == "1"


def test_non_answer_is_retried_and_a_later_answer_is_stored(k8s_infra_env, cfg):
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1")], chat_payload=LENGTH_PAYLOAD), r, cfg)
    r.advance(cfg.cooldown_seconds + 1)
    retry_alert = ksm_job_failed("j1")
    retry_alert["attributes"] = {"holmesAttempts": "1"}
    ok = FakeSession(alerts=[retry_alert], analysis="the fleet job lacks a secret")
    _cycle(ok, r, cfg)
    assert len(_chat_posts(ok)) == 1
    assert len(_rca_posts(ok)) == 1
    assert _recur_keys(r)
    assert any(a.get("holmesInvestigated") == "true" for a in _attrs(ok))


@pytest.mark.parametrize("analysis", ["", "   \n\t "])
def test_empty_or_whitespace_reply_is_a_non_answer(k8s_infra_env, cfg, analysis):
    r = FakeRedis()
    session = FakeSession(analysis=analysis)
    poller.process_incident(session, r, cfg, "k8s-infra", [dict(ALERT)], [])
    assert _slack_posts(session) == []
    assert "holmesInvestigated" not in _attrs(session)[0]
    assert _attrs(session)[0]["holmesLastFailure"] == "Holmes returned an empty reply"


def test_missing_analysis_field_is_a_non_answer():
    assert poller.non_answer_reason({"metadata": {"finish_reason": "stop"}}) == "Holmes returned an empty reply"
    assert poller.non_answer_reason(["not", "a", "dict"]) == "Holmes reply was not a JSON object"


def test_finish_reason_length_counts_even_with_partial_text():
    payload = {"analysis": "## Root cause\nThe DaemonSet is", "metadata": {"finish_reason": "length"}}
    reason = poller.non_answer_reason(payload)
    assert reason is not None and "finish_reason=length" in reason


@pytest.mark.parametrize("finish_reason", ["content_filter", "refusal"])
def test_provider_refusal_is_a_non_answer(finish_reason):
    text = (
        "The model declined to answer this request: its provider stopped the response "
        f"(finish_reason: {finish_reason}). Rephrase the request or use a different model."
    )
    assert f"finish_reason={finish_reason}" in poller.non_answer_reason({"analysis": text})
    assert "refused" in poller.non_answer_reason(
        {"analysis": "x", "metadata": {"finish_reason": finish_reason}}
    )


@pytest.mark.parametrize("metadata", [None, {}, {"finish_reason": "stop"}, {"finish_reason": "tool_calls"}])
def test_real_analysis_is_an_answer(metadata):
    payload = {"analysis": "Root cause: the collector image lacks /etc/os-release.", "metadata": metadata}
    assert poller.non_answer_reason(payload) is None


def test_reason_carries_holmes_token_accounting():
    reason = poller.non_answer_reason(LENGTH_PAYLOAD)
    assert "last prompt 129,917 tokens against the 200,000 Holmes assumed" in reason
    # Only Holmes' fixed vocabulary and numbers, never the reply text.
    assert "Try the request again" not in reason


def test_call_holmes_raises_on_non_answer():
    with pytest.raises(poller.HolmesNoAnswer) as info:
        poller.call_holmes(FakeSession(chat_payload=LENGTH_PAYLOAD), "http://holmes", "p", 5)
    assert "finish_reason=length" in info.value.reason


def _exhausted_alert(alert_id="a1", update_time=OLD, notified=None):
    alert = dict(ALERT, id=alert_id, createTime=OLD, receiveTime=OLD, updateTime=update_time)
    alert["attributes"] = {"holmesAttempts": str(2)}
    if notified:
        alert["attributes"]["holmesFailureNotified"] = notified
    return alert


def test_exhausted_non_answers_post_one_short_line(k8s_infra_env, cfg):
    r = FakeRedis()
    session = FakeSession(chat_payload=LENGTH_PAYLOAD)
    poller.process_incident(session, r, cfg, "k8s-infra", [_exhausted_alert()], [])

    (line,) = _slack_posts(session)
    text = line["json"]["text"]
    assert "no answer" in text and "finish_reason=length" in text
    assert "3 attempt(s)" in text and "retried in 6h" in text
    assert LENGTH_REPLY not in text and "\n" not in text
    (attrs,) = _attrs(session)
    assert attrs["holmesInvestigated"] == "failed"
    assert attrs["holmesFailureNotified"] == "2026-01-01T00:00:00Z"
    assert _recur_keys(r) == []


def test_exhausted_line_is_posted_once_per_episode(k8s_infra_env, cfg):
    # Same episode, next retry round after the failed mark expired.
    same = FakeSession(chat_payload=LENGTH_PAYLOAD)
    poller.process_incident(same, FakeRedis(), cfg, "k8s-infra", [_exhausted_alert(notified="2026-01-01T00:00:00Z")], [])
    assert _slack_posts(same) == []
    assert _attrs(same)[0]["holmesInvestigated"] == "failed"

    # The alert closed and reopened: a new episode is announced again.
    reopened = FakeSession(chat_payload=LENGTH_PAYLOAD)
    alert = _exhausted_alert(update_time="2026-01-02T00:00:00.000Z", notified="2026-01-01T00:00:00Z")
    poller.process_incident(reopened, FakeRedis(), cfg, "k8s-infra", [alert], [])
    assert len(_slack_posts(reopened)) == 1


def test_failed_slack_post_leaves_the_episode_unannounced(k8s_infra_env, cfg):
    session = FakeSession(chat_payload=LENGTH_PAYLOAD, slack_status=500)
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [_exhausted_alert()], [])
    (attrs,) = _attrs(session)
    assert attrs["holmesInvestigated"] == "failed"
    assert "holmesFailureNotified" not in attrs


def test_holmes_error_is_not_charged_but_is_announced_when_exhausted(k8s_infra_env, cfg):
    r = FakeRedis()
    session = FakeSession(holmes_status=500, chat_payload={"detail": "Connection error."})
    poller.process_incident(session, r, cfg, "k8s-infra", [_exhausted_alert()], [])
    assert poller.get_daily_budget_spent(r) == 0
    (line,) = _slack_posts(session)
    assert "Holmes returned HTTP 500" in line["json"]["text"]
    assert "Connection error" not in line["json"]["text"]


def test_compaction_failure_500_is_charged_as_a_non_answer(k8s_infra_env, cfg):
    detail = (
        "Conversation history compaction failed to reduce tokens sufficiently. Current: "
        "85000 tokens + 16384 max output = 101384, but context window is 96000. "
        "Please start a new conversation."
    )
    r = FakeRedis()
    session = FakeSession(holmes_status=500, chat_payload={"detail": detail})
    poller.process_incident(session, r, cfg, "k8s-infra", [dict(ALERT)], [])
    assert poller.get_daily_budget_spent(r) == 1
    assert _attrs(session)[0]["holmesLastFailure"].startswith("context window exceeded")
    assert "holmesInvestigated" not in _attrs(session)[0]


def test_timeout_reason_names_the_setting():
    assert poller.holmes_failure_reason(requests.ReadTimeout(), 1800) == (
        "Holmes did not answer within HOLMES_TIMEOUT=1800s"
    )


def test_failure_line_never_carries_the_key(k8s_infra_env, cfg):
    k8s_infra_env.setenv("HOLMES_API_KEY_K8S_INFRA", FAKE_KEY)
    session = FakeSession(holmes_status=401)
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [_exhausted_alert()], [])
    (line,) = _slack_posts(session)
    assert FAKE_KEY not in line["json"]["text"]
    assert "HTTP 401" in line["json"]["text"]


def test_non_answers_cannot_loop_past_the_daily_budget(k8s_infra_env, cfg):
    r = FakeRedis()
    calls = 0
    for n in range(12):
        session = FakeSession(chat_payload=LENGTH_PAYLOAD)
        poller.process_incident(session, r, cfg, "k8s-infra", [dict(ALERT, id=f"a{n}")], [])
        calls += len(_chat_posts(session))
    assert calls == cfg.daily_budget


def test_budget_spent_on_non_answers_is_announced_once_per_day(k8s_infra_env, cfg):
    cfg.daily_budget = 1
    r = FakeRedis()
    poller.process_incident(FakeSession(chat_payload=LENGTH_PAYLOAD), r, cfg, "k8s-infra", [dict(ALERT)], [])

    skipped = FakeSession()
    poller.process_incident(skipped, r, cfg, "k8s-infra", [dict(ALERT, id="a2")], [])
    assert _chat_posts(skipped) == []
    (notice,) = _slack_posts(skipped)
    assert "stopped for today" in notice["json"]["text"]
    assert "1 of today's runs produced no answer" in notice["json"]["text"]
    assert _attrs(skipped)[0]["holmesInvestigated"] == "skipped-budget"

    again = FakeSession()
    poller.process_incident(again, r, cfg, "k8s-infra", [dict(ALERT, id="a3")], [])
    assert _slack_posts(again) == []


def test_budget_spent_on_analyses_posts_no_notice(k8s_infra_env, cfg):
    cfg.daily_budget = 1
    r = FakeRedis()
    poller.process_incident(FakeSession(), r, cfg, "k8s-infra", [dict(ALERT)], [])
    skipped = FakeSession()
    poller.process_incident(skipped, r, cfg, "k8s-infra", [dict(ALERT, id="a2")], [])
    assert _slack_posts(skipped) == []



# --- one problem, one investigation (0.5.0) ----------------------------------------

def _ago(seconds):
    return _iso(datetime.now(timezone.utc) - timedelta(seconds=seconds))


@pytest.fixture
def k8s_home_env(monkeypatch):
    monkeypatch.setenv("HOLMES_URL_K8S_HOME", "http://holmes-home")
    monkeypatch.setenv("SLACK_WEBHOOK_K8S_HOME", "http://slack/hook")
    monkeypatch.delenv("HOLMES_API_KEY_K8S_HOME", raising=False)
    return monkeypatch


def kured_stuck(alert_id, node, resource, kured_pod, mark=None, marked_at=None):
    """Shape of the 2026-12-17 KuredRebootStuck alerts: one Alerta alert per kured pod."""
    attributes = {}
    if mark:
        attributes = {"holmesInvestigated": mark, "holmesMarkedAt": marked_at, "holmesAttempts": "3"}
    return {
        "id": alert_id,
        "environment": "k8s-home",
        "event": "KuredRebootStuck",
        "resource": resource,
        "severity": "warning",
        "service": ["kured"],
        "tags": [f"pod={kured_pod}", "namespace=kube-system", f"node={node}", "container=kured"],
        "attributes": attributes,
        "text": f"kured on {node} has been unable to reboot for 1h",
        "createTime": OLD,
        "receiveTime": OLD,
        "updateTime": OLD,
    }


def _replay_2026_12_17():
    return [
        kured_stuck("k1", "k8s-master-05", "10.42.4.28:8080", "kured-b8k6h"),
        # Retried from a `failed` mark at different times: in 0.4.1 these two
        # became a second incident 18 minutes after the first.
        kured_stuck("k2", "k8s-master-02", "10.42.1.39:8080", "kured-x7q2m", "failed", _ago(2 * 3600)),
        kured_stuck("k3", "k8s-master-03", "10.42.3.40:8080", "kured-z9w4c", "failed", _ago(5 * 3600)),
    ]


def _apply_puts(session, alerts):
    """Write the attribute PUTs a session made back onto the alerts (Alerta's side)."""
    by_id = {a["id"]: a for a in alerts}
    for put in session.puts:
        if "attributes" in put["json"]:
            alert_id = put["url"].rsplit("/", 2)[-2]
            by_id[alert_id]["attributes"] = {**(by_id[alert_id].get("attributes") or {}), **put["json"]["attributes"]}


def test_kured_on_three_nodes_is_one_investigation_replay_2026_12_17(k8s_home_env, cfg):
    cfg.severities = {"critical", "warning"}
    r = FakeRedis()
    alerts = _replay_2026_12_17()
    session = FakeSession(alerts=alerts, analysis="kured is blocked by the openbao PDB")
    _cycle(session, r, cfg)

    (chat,) = _chat_posts(session)
    assert poller.get_daily_budget_spent(r) == 1
    prompt = chat["json"]["ask"]
    assert "1 problem(s) (3 alerts)" in prompt
    for node in ("k8s-master-02", "k8s-master-03", "k8s-master-05"):
        assert f"node/{node}" in prompt
    attrs = {p["url"].rsplit("/", 2)[-2]: p["json"]["attributes"] for p in session.puts if "attributes" in p["json"]}
    assert {a["holmesInvestigated"] for a in attrs.values()} == {"true"}
    assert set(attrs) == {"k1", "k2", "k3"}
    assert len({a["incidentId"] for a in attrs.values()}) == 1
    assert len(_notes(session)) == 3
    (rca,) = _rca_posts(session)
    assert "KuredRebootStuck on 3 objects" in rca["json"]["text"]

    # The next cycle, once the old `failed` marks of k2/k3 have expired (in
    # 0.4.1 this is when they became the second incident): nothing runs.
    _apply_puts(session, alerts)
    for alert in alerts:
        if alert["attributes"].get("holmesMarkedAt"):
            alert["attributes"]["holmesMarkedAt"] = _ago(cfg.retry_marked_after + 60)
    r.advance(cfg.cooldown_seconds + 1)
    later = FakeSession(alerts=alerts)
    _cycle(later, r, cfg)
    assert len(_chat_posts(session)) + len(_chat_posts(later)) == 1
    assert _slack_posts(later) == []
    assert poller.get_daily_budget_spent(r) == 1


def test_group_with_only_marked_members_waits_then_runs_once(k8s_home_env, cfg):
    cfg.severities = {"warning"}
    r = FakeRedis()
    alerts = [
        kured_stuck("k1", "k8s-master-05", "10.42.4.28:8080", "kured-b8k6h", "skipped-budget", _ago(3600)),
        kured_stuck("k2", "k8s-master-02", "10.42.1.39:8080", "kured-x7q2m", "failed", _ago(2 * 3600)),
    ]
    waiting = FakeSession(alerts=alerts)
    _cycle(waiting, r, cfg)
    assert _chat_posts(waiting) == []
    # The older mark expires: that alert leads, the other one rides along.
    alerts[1]["attributes"]["holmesMarkedAt"] = _ago(cfg.retry_marked_after + 60)
    run = FakeSession(alerts=alerts)
    _cycle(run, r, cfg)
    assert len(_chat_posts(run)) == 1
    assert {p["json"]["attributes"]["holmesInvestigated"] for p in run.puts if "holmesInvestigated" in p["json"].get("attributes", {}) and p["json"]["attributes"]["holmesInvestigated"]} == {"true"}
    assert poller.get_daily_budget_spent(r) == 1


def test_fourth_node_next_day_is_a_repeat(k8s_home_env, cfg):
    cfg.severities = {"warning"}
    r = FakeRedis()
    _cycle(FakeSession(alerts=_replay_2026_12_17(), analysis="kured is blocked by the openbao PDB"), r, cfg)
    r.advance(86400)
    fourth = FakeSession(alerts=[kured_stuck("k4", "k8s-master-01", "10.42.0.17:8080", "kured-p4r8t")])
    _cycle(fourth, r, cfg)
    assert _chat_posts(fourth) == []
    (slack,) = _slack_posts(fourth)
    assert ":repeat:" in slack["json"]["text"]
    assert "kured is blocked by the openbao PDB" in _notes(fourth)[0]["json"]["text"]
    assert _attrs(fourth)[0]["holmesInvestigated"] == "repeat"
    assert poller.get_daily_budget_spent(r) == 1


def test_fourth_node_matches_recurrence_memory_written_by_0_4_1(k8s_home_env, cfg):
    cfg.severities = {"warning"}
    r = FakeRedis()
    # Exactly what 0.4.1's record_analysis left behind for one node.
    r.hset("holmes:recur:k8s-home:KuredRebootStuck:-/node/k8s-master-05", mapping={
        "incidentId": "k8s-home-20261217T012137Z", "analysedAt": "2026-12-17T01:30:00Z",
        "severity": "warning", "analysis": "kured is blocked by the openbao PDB", "count": 1,
    })
    r.expire("holmes:recur:k8s-home:KuredRebootStuck:-/node/k8s-master-05", 604800)
    s = FakeSession(alerts=[kured_stuck("k4", "k8s-master-01", "10.42.0.17:8080", "kured-p4r8t")])
    _cycle(s, r, cfg)
    assert _chat_posts(s) == []
    assert "k8s-home-20261217T012137Z" in str(_slack_posts(s)[0]["json"]["blocks"])


def ksm_alert(alert_id, event, ns, label, value, resource="10.42.1.182:8080", severity="critical", attributes=None, env="k8s-infra"):
    return {
        "id": alert_id, "environment": env, "event": event, "resource": resource, "severity": severity,
        "service": ["kps-kube-state-metrics"],
        "tags": ["pod=kps-kube-state-metrics-ffc89f956-zg6v8", "container=kube-state-metrics", f"namespace={ns}", f"{label}={value}"],
        "attributes": dict(attributes or {}), "createTime": OLD, "receiveTime": OLD, "updateTime": OLD,
    }


def test_two_failing_cronjobs_are_two_problems(k8s_infra_env, cfg):
    fleet = ksm_alert("c1", "KubeJobFailed", "elastic", "job_name", "risk-inventory-fleet-29959875", resource="elastic/job/risk-inventory-fleet-29959875")
    external = ksm_alert("c2", "KubeJobFailed", "elastic", "job_name", "risk-inventory-external-29959875", resource="elastic/job/risk-inventory-external-29959875")
    assert len(poller.group_alerts([fleet, external])) == 2

    # One fails first and is investigated; the other fails an hour later
    # while the first is still open: it gets its own investigation, it is
    # neither folded into the first nor reported as a repeat of it.
    r = FakeRedis()
    first = FakeSession(alerts=[fleet])
    _cycle(first, r, cfg)
    _apply_puts(first, [fleet])
    r.advance(3600)
    second = FakeSession(alerts=[fleet, external])
    _cycle(second, r, cfg)
    (chat,) = _chat_posts(second)
    assert "elastic/cronjob/risk-inventory-external" in chat["json"]["ask"]
    assert "risk-inventory-fleet" not in chat["json"]["ask"].split("For context")[0]
    assert poller.get_daily_budget_spent(r) == 2
    assert all(":repeat:" not in p["json"]["text"] for p in _slack_posts(second))


def test_two_cronjobs_failing_together_are_two_problems_in_one_batched_call(k8s_infra_env, cfg):
    fleet = ksm_alert("c1", "KubeJobFailed", "elastic", "job_name", "risk-inventory-fleet-29959875", resource="elastic/job/risk-inventory-fleet-29959875")
    external = ksm_alert("c2", "KubeJobFailed", "elastic", "job_name", "risk-inventory-external-29959875", resource="elastic/job/risk-inventory-external-29959875")
    s = FakeSession(alerts=[fleet, external])
    _cycle(s, FakeRedis(), cfg)
    (chat,) = _chat_posts(s)  # per-environment batching, unchanged since 0.2
    assert "2 problem(s) (2 alerts)" in chat["json"]["ask"]
    assert "Problem 1:" in chat["json"]["ask"] and "Problem 2:" in chat["json"]["ask"]


def test_location_memory_never_hides_a_different_workload(k8s_infra_env, cfg):
    r = FakeRedis()
    collector = ksm_alert("p1", "KubePodCrashLooping", "elastic", "pod", "risk-inventory-collector-6b4c7d955c-mnb65")
    _cycle(FakeSession(alerts=[collector]), r, cfg)
    r.advance(cfg.cooldown_seconds + 1)
    other = ksm_alert("p2", "KubePodCrashLooping", "elastic", "pod", "risk-inventory-api-5d8f9c7b6d-k2x4p", resource="elastic/pod/risk-inventory-api-5d8f9c7b6d-k2x4p")
    s = FakeSession(alerts=[other])
    _cycle(s, r, cfg)
    assert len(_chat_posts(s)) == 1


def mimir_memory(alert_id, ordinal, node_ip, node, attributes=None):
    return {
        "id": alert_id, "environment": "k8s-infra", "event": "MimirAllocatingTooMuchMemory",
        "resource": f"{node_ip}:10250", "severity": "critical", "service": ["kps-kubelet"],
        "tags": ["namespace=monitoring", "container=ingester", f"pod=mimir-ingester-{ordinal}", f"node={node}"],
        "attributes": dict(attributes or {}), "createTime": OLD, "receiveTime": OLD, "updateTime": OLD,
    }


def test_statefulset_replicas_are_one_problem_other_statefulsets_are_not(k8s_infra_env, cfg):
    r = FakeRedis()
    s = FakeSession(alerts=[mimir_memory("m0", 0, "172.16.9.124", "k8s-worker-04"), mimir_memory("m1", 1, "172.16.9.125", "k8s-worker-05")])
    _cycle(s, r, cfg)
    (chat,) = _chat_posts(s)
    assert "1 problem(s) (2 alerts)" in chat["json"]["ask"]
    # ingester-2 tomorrow is a repeat; a store-gateway replica is not.
    r.advance(86400)
    s2 = FakeSession(alerts=[mimir_memory("m2", 2, "172.16.9.126", "k8s-worker-06")])
    _cycle(s2, r, cfg)
    assert _chat_posts(s2) == []
    gateway = mimir_memory("g0", 0, "172.16.9.124", "k8s-worker-04")
    gateway["tags"][2] = "pod=mimir-store-gateway-0"
    s3 = FakeSession(alerts=[gateway])
    _cycle(s3, r, cfg)
    assert len(_chat_posts(s3)) == 1


def test_incident_cap_counts_problems_and_never_splits_one(k8s_home_env, cfg):
    cfg.severities = {"warning"}
    cfg.max_alerts_per_incident = 1
    nodes = [kured_stuck(f"k{i}", f"k8s-node-{i:02d}", f"10.42.{i}.9:8080", f"kured-a{i}b{i}c") for i in range(6)]
    other = ksm_alert("j1", "KubeJobFailed", "elastic", "job_name", "risk-inventory-fleet-29959875", severity="warning", env="k8s-home")
    s = FakeSession(alerts=nodes + [other])
    _cycle(s, FakeRedis(), cfg)
    (chat,) = _chat_posts(s)
    ask = chat["json"]["ask"]
    assert ("1 problem(s) (6 alerts)" in ask) != ("1 problem(s) (1 alerts)" in ask)


def test_stale_alert_is_not_investigated(k8s_infra_env, cfg):
    stale = ksm_job_failed("j1")
    stale["lastReceiveTime"] = _ago(cfg.stale_after_seconds + 60)
    s = FakeSession(alerts=[stale])
    _cycle(s, FakeRedis(), cfg)
    assert _chat_posts(s) == []
    fresh = ksm_job_failed("j2")
    fresh["lastReceiveTime"] = _ago(6 * 3600)  # inside one repeat_interval
    s = FakeSession(alerts=[fresh])
    _cycle(s, FakeRedis(), cfg)
    assert len(_chat_posts(s)) == 1


def test_stale_after_zero_disables_and_is_a_setting(base_env):
    base_env.setenv("STALE_AFTER_SECONDS", "0")
    c = poller.load_config()
    assert c.stale_after_seconds == 0
    assert "STALE_AFTER_SECONDS=0" in poller.describe_limits(c)
    assert not poller.is_stale({"lastReceiveTime": "2020-01-01T00:00:00Z"}, 0)


# --- cut-over: Alerta `resource` becomes the failing object -------------------------
#
# After the alerta-web webhook names the object in `resource`, every open
# alert that had a scrape address there gets a twin (new Alerta key) the next
# time Alertmanager sends it; the old one stays open until Alerta's timeout.


def _twin(old, alert_id, resource, tags=None):
    twin = {k: v for k, v in old.items() if k != "attributes"}
    twin.update(id=alert_id, resource=resource, attributes={})
    twin["tags"] = list(tags if tags is not None else old["tags"]) + [f"instance={old['resource']}"]
    twin["createTime"] = twin["receiveTime"] = twin["updateTime"] = _ago(60)
    return twin


def test_cutover_twin_of_an_investigated_alert_takes_its_mark_silently(k8s_infra_env, cfg):
    old = ksm_alert("o1", "KubeDeploymentReplicasMismatch", "elastic", "deployment", "risk-inventory-collector",
                    attributes={"holmesInvestigated": "true", "incidentId": "k8s-infra-20261218T040000Z"})
    new = _twin(old, "n1", "elastic/deployment/risk-inventory-collector")
    r = FakeRedis()
    s = FakeSession(alerts=[old, new])
    _cycle(s, r, cfg)
    assert _chat_posts(s) == [] and _slack_posts(s) == []
    (attrs,) = _attrs(s)
    assert attrs["holmesInvestigated"] == "true"
    assert attrs["incidentId"] == "k8s-infra-20261218T040000Z"
    assert attrs["holmesCarriedFrom"] == "o1"
    assert "Took over its mark" in _notes(s)[0]["json"]["text"]
    assert poller.get_daily_budget_spent(r) == 0


def test_cutover_merged_old_alert_covers_every_per_pod_twin(k8s_infra_env, cfg):
    # The old KSM alert merged the pods of a DaemonSet and a Deployment.
    old = ksm_alert("o1", "KubePodCrashLooping", "elastic", "pod", "risk-inventory-node-packages-f5dng",
                    attributes={"holmesInvestigated": "true", "incidentId": "k8s-infra-20261218T043200Z"})
    old["tags"] += ["pod=risk-inventory-node-packages-5chwj", "pod=risk-inventory-collector-6b4c7d955c-mnb65"]
    twins = [
        _twin(old, f"n{i}", f"elastic/pod/{pod}", ["namespace=elastic", f"pod={pod}", "container=risk-inventory"])
        for i, pod in enumerate(["risk-inventory-node-packages-f5dng", "risk-inventory-node-packages-5chwj", "risk-inventory-collector-6b4c7d955c-mnb65"])
    ]
    s = FakeSession(alerts=[old] + twins)
    _cycle(s, FakeRedis(), cfg)
    assert _chat_posts(s) == [] and _slack_posts(s) == []
    assert [a["holmesInvestigated"] for a in _attrs(s)] == ["true"] * 3


def test_cutover_twin_of_a_skipped_alert_waits_for_the_same_expiry_then_one_run(k8s_infra_env, cfg):
    marked = _ago(3600)
    old = mimir_memory("o1", 1, "172.16.9.125", "k8s-worker-05", {"holmesInvestigated": "skipped-budget", "holmesMarkedAt": marked})
    new = _twin(old, "n1", "monitoring/pod/mimir-ingester-1")
    r = FakeRedis()
    s = FakeSession(alerts=[old, new])
    _cycle(s, r, cfg)
    assert _chat_posts(s) == []
    (attrs,) = _attrs(s)
    assert attrs["holmesInvestigated"] == "skipped-budget" and attrs["holmesMarkedAt"] == marked

    # Both marks expire together: one investigation for both.
    _apply_puts(s, [old, new])
    expired = _ago(cfg.retry_marked_after + 60)
    for a in (old, new):
        a["attributes"]["holmesMarkedAt"] = expired
        a["createTime"] = a["receiveTime"] = a["updateTime"] = OLD
    run = FakeSession(alerts=[old, new])
    _cycle(run, r, cfg)
    assert len(_chat_posts(run)) == 1
    assert poller.get_daily_budget_spent(r) == 1


def test_cutover_twin_with_higher_severity_is_not_silenced(k8s_infra_env, cfg):
    cfg.severities = {"critical", "warning"}
    old = ksm_alert("o1", "KubeDeploymentReplicasMismatch", "elastic", "deployment", "risk-inventory-collector",
                    severity="warning", attributes={"holmesInvestigated": "true", "incidentId": "x"})
    new = _twin(old, "n1", "elastic/deployment/risk-inventory-collector")
    new["severity"] = "critical"
    new["createTime"] = new["receiveTime"] = new["updateTime"] = OLD
    s = FakeSession(alerts=[old, new])
    _cycle(s, FakeRedis(), cfg)
    assert len(_chat_posts(s)) == 1


def test_cutover_old_alert_left_open_goes_stale_instead_of_being_investigated(k8s_infra_env, cfg):
    # The twin resolved and closed; the old key never receives the resolve
    # and its transient mark expires before Alerta's 24h timeout.
    old = ksm_alert("o1", "KubeDeploymentReplicasMismatch", "elastic", "deployment", "risk-inventory-collector",
                    attributes={"holmesInvestigated": "skipped-budget", "holmesMarkedAt": _ago(cfg.retry_marked_after + 60)})
    old["lastReceiveTime"] = _ago(8 * 3600)
    s = FakeSession(alerts=[old])
    _cycle(s, FakeRedis(), cfg)
    assert _chat_posts(s) == []



def test_repeat_of_a_cronjob_failing_every_run_is_announced_once_per_day(k8s_infra_env, cfg):
    # With `resource` = the Job, every failed run is a new Alerta alert, and
    # the previous run's alert has usually resolved before the next fires.
    r = FakeRedis()
    run = lambda n: ksm_alert(f"r{n}", "KubeJobFailed", "elastic", "job_name", f"risk-inventory-fleet-2995{n:04d}",  # noqa: E731
                              resource=f"elastic/job/risk-inventory-fleet-2995{n:04d}")
    first = FakeSession(alerts=[run(1)], analysis="the fleet job lacks a secret")
    _cycle(first, r, cfg)
    assert len(_chat_posts(first)) == 1
    posts, marks = [], []
    for n in range(2, 8):  # six more failed runs, 30 min apart
        r.advance(1800)
        s = FakeSession(alerts=[run(n)])
        _cycle(s, r, cfg)
        assert _chat_posts(s) == []
        posts += _slack_posts(s)
        marks += [a["holmesInvestigated"] for a in _attrs(s)]
    assert len(posts) == 1 and ":repeat:" in posts[0]["json"]["text"]
    assert marks == ["repeat"] * 6  # every run is still marked and noted in Alerta
    r.advance(86400)
    s = FakeSession(alerts=[run(9)])
    _cycle(s, r, cfg)
    assert len(_slack_posts(s)) == 1  # next day: announced again
    assert poller.get_daily_budget_spent(r) == 0  # yesterday's charge has expired; no new one


def test_repeat_notice_is_a_setting(base_env):
    base_env.setenv("REPEAT_NOTICE_SECONDS", "0")
    c = poller.load_config()
    assert c.repeat_notice_seconds == 0
    assert "REPEAT_NOTICE_SECONDS=0" in poller.describe_limits(c)


# --- Slack routing: channels per purpose with the bot token (0.6.0) ----------------

BOT_TOKEN = "xoxb-test-" + "9" * 24


@pytest.fixture
def bot_env(k8s_infra_env):
    k8s_infra_env.setenv("SLACK_BOT_TOKEN", BOT_TOKEN)
    k8s_infra_env.setenv("SLACK_CHANNEL_INCIDENTS", "#incidents")
    k8s_infra_env.setenv("SLACK_CHANNEL_AUTOMATION", "#automation")
    return k8s_infra_env


def _bot_posts(session, channel=None):
    return [
        p
        for p in session.posts
        if p["url"] == poller.SLACK_API_URL and (channel is None or p["json"]["channel"] == channel)
    ]


def test_without_a_bot_token_the_channels_are_ignored(k8s_infra_env, cfg):
    # 0.5.x behaviour until both settings are there: the env's webhook only.
    k8s_infra_env.setenv("SLACK_CHANNEL_INCIDENTS", "#incidents")
    session = FakeSession()
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [dict(ALERT)], [])
    assert _bot_posts(session) == []
    (rca,) = _slack_posts(session)
    assert ":mag:" in rca["json"]["text"]


def test_rca_goes_to_the_incidents_channel(bot_env, cfg):
    session = FakeSession()
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [dict(ALERT)], [])
    rca, analysis = _bot_posts(session, "#incidents")
    assert ":mag: Production" in rca["json"]["text"]
    assert analysis["json"]["thread_ts"] and analysis["json"]["text"] == "root cause"
    assert rca["headers"] == {"Authorization": f"Bearer {BOT_TOKEN}"}
    assert _slack_posts(session) == []  # the webhook is only the fallback


def test_repeat_notice_goes_to_the_incidents_channel(bot_env, cfg):
    r = FakeRedis()
    _cycle(FakeSession(alerts=[ksm_job_failed("j1")], analysis="the fleet job lacks a secret"), r, cfg)
    r.advance(86400)
    second = FakeSession(alerts=[ksm_job_failed("j2", resource="10.42.3.70:8080")])
    _cycle(second, r, cfg)
    (notice,) = _bot_posts(second, "#incidents")
    assert ":repeat:" in notice["json"]["text"]
    assert _slack_posts(second) == []


def test_no_answer_line_goes_to_the_automation_channel(bot_env, cfg):
    session = FakeSession(chat_payload=LENGTH_PAYLOAD)
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [_exhausted_alert()], [])
    (line,) = _bot_posts(session, "#automation")
    assert ":x: *AI RCA: no answer*" in line["json"]["text"]
    assert _bot_posts(session, "#incidents") == [] and _slack_posts(session) == []
    assert "holmesFailureNotified" in _attrs(session)[0]


def test_budget_notice_goes_to_the_automation_channel(bot_env, cfg):
    cfg.daily_budget = 1
    r = FakeRedis()
    poller.process_incident(FakeSession(chat_payload=LENGTH_PAYLOAD), r, cfg, "k8s-infra", [dict(ALERT)], [])
    skipped = FakeSession()
    poller.process_incident(skipped, r, cfg, "k8s-infra", [dict(ALERT, id="a2")], [])
    (notice,) = _bot_posts(skipped, "#automation")
    assert "stopped for today" in notice["json"]["text"]
    assert _slack_posts(skipped) == []


def test_automation_channel_unset_keeps_those_notices_on_the_webhook(bot_env, cfg):
    bot_env.delenv("SLACK_CHANNEL_AUTOMATION")
    session = FakeSession(chat_payload=LENGTH_PAYLOAD)
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [_exhausted_alert()], [])
    assert _bot_posts(session) == []
    (line,) = _slack_posts(session)
    assert "no answer" in line["json"]["text"]


def test_refused_bot_post_falls_back_to_the_env_webhook(bot_env, cfg, caplog):
    # Slack says ok=false with HTTP 200 (channel missing, bot not allowed in it):
    # the message still reaches the old channel.
    session = FakeSession(slack_api_payload={"ok": False, "error": "channel_not_found"})
    with caplog.at_level(logging.ERROR, logger="holmes-poller"):
        poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [dict(ALERT)], [])
    assert len(_bot_posts(session, "#incidents")) == 1
    (rca,) = _slack_posts(session)
    assert ":mag:" in rca["json"]["text"]
    assert "channel_not_found" in caplog.text
    assert BOT_TOKEN not in caplog.text


def test_refused_bot_post_without_a_webhook_leaves_the_episode_unannounced(bot_env, cfg):
    bot_env.delenv("SLACK_WEBHOOK_K8S_INFRA")
    session = FakeSession(chat_payload=LENGTH_PAYLOAD, slack_api_payload={"ok": False, "error": "not_in_channel"})
    poller.process_incident(session, FakeRedis(), cfg, "k8s-infra", [_exhausted_alert()], [])
    assert len(_bot_posts(session, "#automation")) == 1
    (attrs,) = _attrs(session)
    assert attrs["holmesInvestigated"] == "failed"
    assert "holmesFailureNotified" not in attrs  # retried at the next exhaustion


def test_env_without_webhook_is_served_by_the_incidents_channel(bot_env):
    bot_env.delenv("SLACK_WEBHOOK_K8S_INFRA")
    assert poller.env_endpoints("k8s-infra") == ("http://holmes", "")
    bot_env.delenv("SLACK_CHANNEL_INCIDENTS")
    # Analyses would have nowhere to go: the environment is not served.
    assert poller.env_endpoints("k8s-infra") is None


def test_slack_routing_start_up_line_has_channels_not_the_token(bot_env):
    assert poller.describe_slack_routing() == "INCIDENTS=#incidents AUTOMATION=#automation"
    bot_env.delenv("SLACK_BOT_TOKEN")
    assert poller.describe_slack_routing() == "INCIDENTS=webhook AUTOMATION=webhook"
