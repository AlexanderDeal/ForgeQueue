"""Checks on the production Compose file that are easy to break by accident.

They read the file as data, so they need no Docker. Running the stack is
covered separately, by bringing it up against a local S3 fake.
"""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
LONG_RUNNING = ["postgres", "redis", "api", "worker"]
REQUIRED = re.compile(r"^\$\{[A-Z0-9_]+:\?[^}]+\}$")


@pytest.fixture(scope="module")
def compose() -> dict[str, Any]:
    with (ROOT / "compose.prod.yaml").open(encoding="utf-8") as file:
        return yaml.safe_load(file)


def environment(compose: dict[str, Any], service: str) -> dict[str, str]:
    return compose["services"][service]["environment"]


@pytest.mark.parametrize("service", LONG_RUNNING)
def test_long_running_services_restart_after_a_crash_or_reboot(
    compose: dict[str, Any], service: str
) -> None:
    assert compose["services"][service]["restart"] == "unless-stopped"


@pytest.mark.parametrize("service", [*LONG_RUNNING, "migrate"])
def test_logs_are_rotated_so_they_cannot_fill_the_disk(
    compose: dict[str, Any], service: str
) -> None:
    logging = compose["services"][service]["logging"]
    assert logging["driver"] == "json-file"
    assert logging["options"]["max-size"] == "10m"
    assert logging["options"]["max-file"] == "3"


def test_only_the_api_is_published_on_port_80(compose: dict[str, Any]) -> None:
    published = {
        name: service["ports"]
        for name, service in compose["services"].items()
        if "ports" in service
    }
    assert published == {"api": ["80:8000"]}


@pytest.mark.parametrize("service", ["migrate", "api", "worker"])
def test_application_uses_s3_storage(compose: dict[str, Any], service: str) -> None:
    env = environment(compose, service)
    assert env["FORGEQUEUE_STORAGE_BACKEND"] == "s3"
    assert "FORGEQUEUE_S3_ENDPOINT_URL" not in env
    assert "volumes" not in compose["services"][service]


@pytest.mark.parametrize(
    ("service", "variable"),
    [
        ("postgres", "POSTGRES_PASSWORD"),
        ("api", "FORGEQUEUE_DB_PASSWORD"),
        ("api", "FORGEQUEUE_S3_BUCKET"),
        ("api", "FORGEQUEUE_S3_REGION"),
    ],
)
def test_secrets_and_deployment_values_must_come_from_the_environment(
    compose: dict[str, Any], service: str, variable: str
) -> None:
    # ${NAME:?message} makes Compose refuse to start when NAME is unset, so a
    # missing .env can never fall back to a default password.
    assert REQUIRED.match(environment(compose, service)[variable])


def test_no_aws_credentials_are_configured(compose: dict[str, Any]) -> None:
    text = (ROOT / "compose.prod.yaml").read_text(encoding="utf-8")
    assert "AWS_ACCESS_KEY_ID" not in text
    assert "AWS_SECRET_ACCESS_KEY" not in text


def test_every_application_service_runs_the_same_image(compose: dict[str, Any]) -> None:
    # FORGEQUEUE_IMAGE selects a published image. Without it, Compose builds
    # one locally, so the migration, API and workers can never be mixed.
    images = {compose["services"][name]["image"] for name in ("migrate", "api", "worker")}
    assert images == {"${FORGEQUEUE_IMAGE:-forgequeue:local}"}


def test_workers_get_time_to_finish_their_job_on_a_deploy(
    compose: dict[str, Any],
) -> None:
    # Docker kills a container 10 seconds after asking it to stop. After 60,
    # another worker may take over the job, so waiting longer gains nothing.
    assert compose["services"]["worker"]["stop_grace_period"] == "60s"


def test_docker_waits_for_the_api_to_reach_its_dependencies(
    compose: dict[str, Any],
) -> None:
    (command,) = [part for part in compose["services"]["api"]["healthcheck"]["test"] if "http" in part]
    assert "http://localhost:8000/ready" in command
