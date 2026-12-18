"""Name the failing object in Alerta's `resource`, not the exporter's address.

Alerta keys an alert on (environment, resource, event), and the stock
Prometheus parser takes `resource` from the `instance` label. For
kube-state-metrics alerts `instance` is the KSM scrape address
(10.42.x.y:8080): every failing Job / Pod / Deployment of an event then
shares one Alerta alert (tags of all of them merged), a resolve for one of
them closes it for all, and a KSM restart moves them all to a new resource.
The same holds for any exporter that reports on other objects (kured: one
alert per kured pod IP, not per node).

failing_object() returns the object an Alertmanager alert is about, from its
own labels, or None when no label names one (the scrape target IS the
subject then: host metrics, SNMP targets, an exporter's own health):

    <namespace>/<kind>/<name>   job, cronjob, deployment, statefulset,
                                daemonset, persistentvolumeclaim, pod
    node/<name>                 node-scoped alerts

The precedence is the one holmes-poller uses for its recurrence identity
(apps/holmes-poller alert_identity), on exact names: each failing pod and
each Job run is its own Alerta alert. A `pod` label that is the exporter's
own pod (its owner name equals the scrape `service`, e.g. the KSM pod that
target relabelling attaches to kube_deployment_* series) is not the failing
object and is skipped.

Pure Python, no Alerta imports, so it can be tested on its own.
"""

import re
from typing import Dict, Optional

# Most specific owner first; the first label present names the object.
OBJECT_LABELS = (
    ("job_name", "job"),
    ("cronjob", "cronjob"),
    ("deployment", "deployment"),
    ("statefulset", "statefulset"),
    ("daemonset", "daemonset"),
    ("persistentvolumeclaim", "persistentvolumeclaim"),
    ("pod", "pod"),
)

# Kubernetes generated-name alphabet (no vowels, no 0/1/3).
_K8S_RAND = "[bcdfghjklmnpqrstvwxz2456789]"
_POD_RAND_SUFFIX = re.compile(r"-%s{5}$" % _K8S_RAND)
_POD_TEMPLATE_HASH = re.compile(r"-%s{6,10}$" % _K8S_RAND)


def _pod_owner(pod: str) -> str:
    without_rand = _POD_RAND_SUFFIX.sub("", pod)
    if without_rand == pod:
        return pod
    return _POD_TEMPLATE_HASH.sub("", without_rand)


def _value(labels: Dict[str, str], name: str) -> str:
    value = labels.get(name)
    return value.strip() if isinstance(value, str) else ""


def failing_object(labels: Dict[str, str]) -> Optional[str]:
    """The object an alert is about, as a stable Alerta resource, or None."""
    exporters = {s.strip() for s in _value(labels, "service").split(",") if s.strip()}
    namespace = _value(labels, "namespace")
    for label, kind in OBJECT_LABELS:
        name = _value(labels, label)
        if not name:
            continue
        if label == "pod" and _pod_owner(name) in exporters:
            continue
        return f"{namespace}/{kind}/{name}" if namespace else f"{kind}/{name}"
    node = _value(labels, "node")
    if node:
        return f"node/{node}"
    return None


def name_object_in_resource(labels: Dict[str, str]) -> Optional[str]:
    """Point Alerta's parser at the failing object; return it, or None if unchanged.

    The stock parser takes `exported_instance` before `instance` for the
    resource and keeps every label it does not consume as a tag, so the
    scrape address stays visible as `instance=<address>`. An original
    `exported_instance` is kept as `original_exported_instance`.
    """
    obj = failing_object(labels)
    if obj is None:
        return None
    if "exported_instance" in labels:
        labels["original_exported_instance"] = labels.pop("exported_instance")
    labels["exported_instance"] = obj
    return obj
