from setuptools import setup


setup(
    name="alerta-prometheus-cluster-webhook",
    version="0.3.0",
    description=(
        "Map Prometheus cluster labels to Alerta environments, "
        "normalize Prometheus severities to Alerta's alarm model and "
        "optionally name the failing object in the Alerta resource"
    ),
    py_modules=["alerta_prometheus_cluster", "alerta_object_resource"],
    install_requires=[],
    entry_points={
        "alerta.webhooks": [
            (
                "prometheus-cluster = "
                "alerta_prometheus_cluster:PrometheusClusterWebhook"
            ),
        ],
    },
)
