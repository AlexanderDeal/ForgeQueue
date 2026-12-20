"""Checks on the rules for publishing an image from CI.

The published image is what gets deployed, so it must come only from main,
only after the tests, and only after that same image has been run.
"""

import re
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


def test_only_the_image_job_can_publish(
    workflow: dict[str, Any], image_job: dict[str, Any]
) -> None:
    assert workflow["permissions"] == {"contents": "read"}
    assert image_job["permissions"] == {"contents": "read", "packages": "write"}
    for name, job in workflow["jobs"].items():
        assert name == "image" or "packages" not in job.get("permissions", {})


@pytest.fixture(scope="module")
def deploy_job(workflow: dict[str, Any]) -> dict[str, Any]:
    return workflow["jobs"]["deploy"]


def test_deploy_runs_only_for_main_and_only_after_publishing(
    deploy_job: dict[str, Any],
) -> None:
    assert deploy_job["needs"] == "image"
    assert deploy_job["if"] == (
        "github.event_name == 'push' && github.ref == 'refs/heads/main'"
    )


def test_deploy_uses_the_digest_that_was_just_published(
    deploy_job: dict[str, Any],
) -> None:
    step = deploy_job["steps"][step_index(deploy_job, "start-deploy.sh")]
    assert step["env"]["DIGEST"] == "${{ needs.image.outputs.digest }}"
    assert step["run"] == 'deploy/start-deploy.sh "$GITHUB_SHA" "$DIGEST"'


def test_only_the_deploy_job_can_ask_for_an_aws_identity(
    workflow: dict[str, Any], deploy_job: dict[str, Any]
) -> None:
    assert deploy_job["permissions"] == {"contents": "read", "id-token": "write"}
    for name, job in workflow["jobs"].items():
        assert name == "deploy" or "id-token" not in job.get("permissions", {})


def test_no_aws_keys_are_stored(deploy_job: dict[str, Any]) -> None:
    (sign_in,) = [s for s in deploy_job["steps"] if "aws-actions" in s.get("uses", "")]
    assert sign_in["with"]["role-to-assume"] == "${{ secrets.AWS_DEPLOY_ROLE_ARN }}"
    assert not [key for key in sign_in["with"] if "key" in key or "token" in key]


def test_jobs_that_can_publish_or_deploy_pin_their_actions(
    image_job: dict[str, Any], deploy_job: dict[str, Any]
) -> None:
    # A tag can be moved to other code. A full commit hash cannot.
    for job in (image_job, deploy_job):
        for step in job["steps"]:
            if "uses" in step:
                assert re.fullmatch(r"[\w./-]+@[0-9a-f]{40}", step["uses"])


def test_pushes_are_handled_one_at_a_time_and_in_order(workflow: dict[str, Any]) -> None:
    # Otherwise a slow older run could deploy over a newer one. A run is never
    # stopped halfway, because that could interrupt a deploy.
    assert workflow["concurrency"] == {
        "group": "ci-${{ github.ref }}",
        "cancel-in-progress": False,
    }
