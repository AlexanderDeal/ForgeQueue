"""Checks on the rules for publishing an image from CI.

The published image is what gets deployed, so it must come only from main,
only after the tests, and only after that same image has been run.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    with (ROOT / ".github" / "workflows" / "ci.yml").open(encoding="utf-8") as file:
        return yaml.safe_load(file)


@pytest.fixture(scope="module")
def image_job(workflow: dict[str, Any]) -> dict[str, Any]:
    return workflow["jobs"]["image"]


def step_index(job: dict[str, Any], command: str) -> int:
    (index,) = [
        index for index, step in enumerate(job["steps"]) if command in step.get("run", "")
    ]
    return index


def test_image_is_built_only_after_the_tests_pass(image_job: dict[str, Any]) -> None:
    assert image_job["needs"] == "test"


def test_image_is_built_for_the_servers_arm_processor(
    image_job: dict[str, Any],
) -> None:
    assert image_job["runs-on"] == "ubuntu-24.04-arm"


def test_image_is_published_only_by_a_push_to_main(image_job: dict[str, Any]) -> None:
    publish = image_job["steps"][step_index(image_job, "publish-image.sh")]
    assert publish["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )


def test_the_same_image_is_built_then_run_then_published(
    image_job: dict[str, Any],
) -> None:
    build = step_index(image_job, "docker build")
    smoke = step_index(image_job, "smoke-test.sh")
    publish = step_index(image_job, "publish-image.sh")
    assert build < smoke < publish
    # One build. A second one could differ from the image that was tested.
    assert all('"$IMAGE"' in image_job["steps"][i]["run"] for i in (build, smoke, publish))


def test_image_is_tagged_with_its_commit(image_job: dict[str, Any]) -> None:
    assert image_job["env"]["IMAGE"] == (
        "ghcr.io/alexanderdeal/forgequeue:${{ github.sha }}"
    )


def test_only_the_image_job_can_write_and_only_packages(
    workflow: dict[str, Any], image_job: dict[str, Any]
) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    assert image_job["permissions"] == {"contents": "read", "packages": "write"}
    others = [job for name, job in workflow["jobs"].items() if name != "image"]
    assert all("permissions" not in job for job in others)
