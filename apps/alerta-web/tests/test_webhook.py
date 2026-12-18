"""Tests for the alerta-web webhook (webhook/).

Run from apps/alerta-web:  python -m pytest
failing_object() needs nothing; the end-to-end tests run the real
PrometheusClusterWebhook + Alerta's parse_prometheus and are skipped unless
alerta-server (the version in docker-bake.hcl) is installed.
"""

import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "webhook"))

from alerta_object_resource import failing_object, name_object_in_resource  # noqa: E402

KSM = {"service": "kps-kube-state-metrics", "pod": "kps-kube-state-metrics-ffc89f956-zg6v8",
       "container": "kube-state-metrics", "instance": "10.42.1.182:8080", "cluster": "k8s-infra"}


@pytest.mark.parametrize(
    "labels, expected",
    [
        # kube-state-metrics: the exporter pod rides along as a target label.
        (dict(KSM, alertname="KubeJobFailed", namespace="elastic", job_name="risk-inventory-fleet-29959875"),
         "elastic/job/risk-inventory-fleet-29959875"),
        (dict(KSM, alertname="KubeDeploymentReplicasMismatch", namespace="elastic", deployment="risk-inventory-collector"),
         "elastic/deployment/risk-inventory-collector"),
        (dict(KSM, alertname="KubeDaemonSetRolloutStuck", namespace="elastic", daemonset="risk-inventory-node-packages"),
         "elastic/daemonset/risk-inventory-node-packages"),
        (dict(KSM, alertname="KubePodCrashLooping", namespace="elastic", pod="risk-inventory-node-packages-f5dng", container="risk-inventory"),
         "elastic/pod/risk-inventory-node-packages-f5dng"),
        # No instance at all (aggregated rule): still named.
        ({"alertname": "KubeStatefulSetUpdateNotRolledOut", "namespace": "openbao", "statefulset": "openbao", "cluster": "k8s-home"},
         "openbao/statefulset/openbao"),
        # kubelet: the pod label is the real pod, the node is secondary.
        ({"alertname": "MimirAllocatingTooMuchMemory", "service": "kps-kubelet", "namespace": "monitoring",
          "pod": "mimir-ingester-1", "node": "k8s-worker-05", "instance": "172.16.9.125:10250"},
         "monitoring/pod/mimir-ingester-1"),
        # kured: one alert per kured pod; the node is the object.
        ({"alertname": "KuredRebootStuck", "service": "kured", "namespace": "kube-system", "pod": "kured-b8k6h",
          "node": "k8s-master-05", "instance": "10.42.4.28:8080"},
         "node/k8s-master-05"),
    ],
)
def test_failing_object_names_the_object(labels, expected):
    assert failing_object(labels) == expected


@pytest.mark.parametrize(
    "labels",
    [
        # The scrape target is the subject: keep `instance`.
        {"alertname": "AiboxDiskUsageHigh", "host": "ai-box", "instance": "ai-box.bernardi.lan:9100"},
        {"alertname": "SnmpNasStorageHigh", "service": "snmp-exporter-nas", "namespace": "monitoring",
         "pod": "snmp-exporter-nas-69cf6fb8c9-97m4j", "instance": "192.168.20.52"},
        # The exporter's own pod failing: nothing tells it from a target label.
        dict(KSM, alertname="OomKilled", namespace="monitoring"),
        {"alertname": "MimirRequestLatency", "namespace": "monitoring", "route": "api_v1_push"},
    ],
)
def test_failing_object_keeps_the_target_when_nothing_names_an_object(labels):
    assert failing_object(labels) is None
    before = dict(labels)
    assert name_object_in_resource(labels) is None
    assert labels == before


def test_name_object_keeps_scrape_address_and_original_exported_instance():
    labels = dict(KSM, alertname="KubeJobFailed", namespace="elastic", job_name="j-1", exported_instance="x:1")
    assert name_object_in_resource(labels) == "elastic/job/j-1"
    assert labels["exported_instance"] == "elastic/job/j-1"
    assert labels["original_exported_instance"] == "x:1"
    assert labels["instance"] == "10.42.1.182:8080"


# --- end to end, real Alerta parser ------------------------------------------------


@pytest.fixture
def webhook(monkeypatch):
    pytest.importorskip("alerta")
    from flask import Flask

    import alerta_prometheus_cluster

    app = Flask("test")
    app.config.update(DEFAULT_ENVIRONMENT="Production", ALERT_TIMEOUT=86400, DEFAULT_SEVERITY="indeterminate")
    with app.app_context():
        yield alerta_prometheus_cluster.PrometheusClusterWebhook()


def _payload(labels, status="firing"):
    return {"externalURL": "http://am", "alerts": [{
        "status": status, "labels": dict(labels), "annotations": {"description": "d"},
        "startsAt": "2026-12-18T09:00:00Z",
        "endsAt": "0001-01-01T00:00:00Z" if status == "firing" else "2026-12-18T10:00:00Z",
        "generatorURL": "http://prom"}]}


KURED = {"alertname": "KuredRebootStuck", "severity": "warning", "cluster": "k8s-home", "service": "kured",
         "namespace": "kube-system", "pod": "kured-b8k6h", "node": "k8s-master-05", "instance": "10.42.4.28:8080"}


def test_flag_off_keeps_todays_resource(webhook, monkeypatch):
    monkeypatch.delenv("RESOURCE_FROM_OBJECT", raising=False)
    (alert,) = webhook.incoming("", {}, _payload(KURED))
    assert alert.resource == "10.42.4.28:8080"
    assert alert.environment == "k8s-home"


def test_flag_on_names_the_object_and_keeps_the_address_as_a_tag(webhook, monkeypatch):
    monkeypatch.setenv("RESOURCE_FROM_OBJECT", "true")
    (alert,) = webhook.incoming("", {}, _payload(KURED))
    assert alert.resource == "node/k8s-master-05"
    assert "instance=10.42.4.28:8080" in alert.tags
    assert "node=k8s-master-05" in alert.tags and "pod=kured-b8k6h" in alert.tags
    assert alert.event == "KuredRebootStuck" and alert.environment == "k8s-home"


def test_flag_on_same_object_after_exporter_restart(webhook, monkeypatch):
    monkeypatch.setenv("RESOURCE_FROM_OBJECT", "true")
    moved = dict(KURED, pod="kured-q2w5x", instance="10.42.4.77:8080")
    (before,) = webhook.incoming("", {}, _payload(KURED))
    (after,) = webhook.incoming("", {}, _payload(moved))
    assert before.resource == after.resource


def test_flag_on_resolve_maps_to_the_same_resource(webhook, monkeypatch):
    monkeypatch.setenv("RESOURCE_FROM_OBJECT", "true")
    (firing,) = webhook.incoming("", {}, _payload(KURED))
    (resolved,) = webhook.incoming("", {}, _payload(KURED, status="resolved"))
    assert firing.resource == resolved.resource
