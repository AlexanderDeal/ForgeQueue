"""Checks on the local Prometheus and Grafana add-on (compose.monitoring.yaml).

Most read the files as data. The alert rules are also run through
Prometheus's own checker and unit tests when Docker is available.
"""

import json
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from prometheus_client import generate_latest
from prometheus_client.parser import text_string_to_metric_families

from app.metrics import MetricsCollector, build_registry
from tests.test_metrics import JOBS, QUEUE

ROOT = Path(__file__).resolve().parents[1]
MONITORING = ROOT / "monitoring"
PROMETHEUS_IMAGE_PATTERN = re.compile(r"^prom/prometheus:v\d+\.\d+\.\d+$")


def load_yaml(path: Path) -> Any:
    with path.open(encoding="utf-8") as file:
        return yaml.safe_load(file)


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    return load_yaml(ROOT / "compose.monitoring.yaml")


@pytest.fixture(scope="module")
def dashboard() -> dict[str, Any]:
    return json.loads((MONITORING / "grafana/dashboards/forgequeue.json").read_text("utf-8"))


@pytest.fixture(scope="module")
def alerts() -> list[dict[str, Any]]:
    rules = load_yaml(MONITORING / "alerts.yml")
    return [rule for group in rules["groups"] for rule in group["rules"]]


def panel_queries(dashboard: dict[str, Any]) -> list[str]:
    return [target["expr"] for panel in dashboard["panels"] for target in panel.get("targets", [])]


def served_metric_names() -> set[str]:
    registry = build_registry(MetricsCollector(lambda: QUEUE, lambda: JOBS))
    text = generate_latest(registry).decode()
    return {s.name for family in text_string_to_metric_families(text) for s in family.samples}


def test_images_are_pinned(compose: dict[str, Any]) -> None:
    images = {name: service["image"] for name, service in compose["services"].items()}
    assert PROMETHEUS_IMAGE_PATTERN.match(images["prometheus"])
    assert re.match(r"^grafana/grafana:\d+\.\d+\.\d+$", images["grafana"])


def test_ports_are_reachable_only_from_this_computer(compose: dict[str, Any]) -> None:
    ports = [p for service in compose["services"].values() for p in service.get("ports", [])]
    assert ports
    assert all(str(port).startswith("127.0.0.1:") for port in ports)


def test_grafana_has_no_admin_account_and_viewers_only(compose: dict[str, Any]) -> None:
    environment = compose["services"]["grafana"]["environment"]
    assert environment["GF_SECURITY_DISABLE_INITIAL_ADMIN_CREATION"] == "true"
    assert environment["GF_AUTH_ANONYMOUS_ENABLED"] == "true"
    assert environment["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Viewer"


def test_configuration_is_mounted_read_only(compose: dict[str, Any]) -> None:
    mounts = [m for service in compose["services"].values() for m in service.get("volumes", [])]
    repo_mounts = [m for m in mounts if m.startswith("./")]
    assert repo_mounts
    assert all(m.endswith(":ro") for m in repo_mounts)


def test_prometheus_scrapes_the_api_and_loads_the_alerts() -> None:
    config = load_yaml(MONITORING / "prometheus.yml")
    (job,) = [j for j in config["scrape_configs"] if j["job_name"] == "forgequeue"]
    assert job["static_configs"] == [{"targets": ["api:8000"]}]
    assert job.get("metrics_path", "/metrics") == "/metrics"
    assert "/etc/prometheus/alerts.yml" in config["rule_files"]


def test_dashboard_and_alerts_use_only_metrics_the_app_serves(
    dashboard: dict[str, Any], alerts: list[dict[str, Any]]
) -> None:
    expressions = panel_queries(dashboard) + [rule["expr"] for rule in alerts]
    used = {name for expr in expressions for name in re.findall(r"\bforgequeue_\w+", expr)}
    assert used
    assert used <= served_metric_names(), used - served_metric_names()


def test_every_panel_uses_the_provisioned_data_source(dashboard: dict[str, Any]) -> None:
    source = load_yaml(MONITORING / "grafana/provisioning/datasources/prometheus.yml")
    (uid,) = [s["uid"] for s in source["datasources"]]
    panels = [p for p in dashboard["panels"] if p["type"] != "row"]
    assert len(panels) >= 8
    for panel in panels:
        assert panel["datasource"]["uid"] == uid, panel["title"]
        assert panel["targets"], panel["title"]


def test_every_alert_has_a_unit_test(alerts: list[dict[str, Any]]) -> None:
    tests = load_yaml(MONITORING / "alerts.test.yml")["tests"]
    tested = {case["alertname"] for test in tests for case in test["alert_rule_test"]}
    assert {rule["alert"] for rule in alerts} <= tested


def docker_available() -> bool:
    if shutil.which("docker") is None:
        return False
    return subprocess.run(["docker", "info"], capture_output=True).returncode == 0


@pytest.mark.skipif(not docker_available(), reason="Docker is not available")
@pytest.mark.parametrize(
    "arguments",
    [
        ["check", "config", "/etc/prometheus/prometheus.yml"],
        ["test", "rules", "/etc/prometheus/alerts.test.yml"],
    ],
    ids=["config-and-rules-are-valid", "alert-unit-tests-pass"],
)
def test_promtool(compose: dict[str, Any], arguments: list[str]) -> None:
    result = subprocess.run(
        [
            "docker", "run", "--rm",
            "-v", f"{MONITORING}:/etc/prometheus:ro",
            "--entrypoint", "promtool",
            compose["services"]["prometheus"]["image"],
            *arguments,
        ],
        capture_output=True,
        text=True,
        timeout=180,
    )
    assert result.returncode == 0, result.stdout + result.stderr
