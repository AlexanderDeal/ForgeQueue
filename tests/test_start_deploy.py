"""Checks on how the workflow asks AWS for a deploy and reads the answer.

A stand-in for the AWS CLI plays back AWS's answers. The error texts are the
ones AWS returned in real runs of this project.
"""

import json
import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX shell")

COMMIT, DIGEST = "b" * 40, "sha256:" + "2" * 64
NO_STACK = (
    "aws: [ERROR]: An error occurred (ValidationError) when calling the "
    "DescribeStacks operation: Stack with id forgequeue does not exist"
)
DENIED = (
    "aws: [ERROR]: An error occurred (AccessDenied) when calling the "
    "DescribeStacks operation: not authorized, stack/forgequeue does not exist"
)
AWS = r"""#!/bin/sh
echo "$*" >> "$CALLS"
case "$1 $2" in
"cloudformation describe-stacks")
    [ -z "${STACK_ERROR:-}" ] || { echo "$STACK_ERROR" >&2; exit 254; }
    echo "${INSTANCE:-i-0123456789abcdef0}" ;;
"ssm send-command")
    [ -z "${SEND_ERROR:-}" ] || { echo "$SEND_ERROR" >&2; exit 254; }
    echo 2e8262a7-d561-4bd0-8d00-22ce3d541a5c ;;
"ssm get-command-invocation")
    echo x >> "$CALLS.polls"
    n=$(wc -l < "$CALLS.polls")
    status=$(echo "$STATUSES" | cut -d' ' -f"$n")
    [ -n "$status" ] || status=$(echo "$STATUSES" | awk '{print $NF}')
    if [ "$status" = Missing ]; then
        echo "An error occurred (InvocationDoesNotExist)" >&2
        exit 254
    fi
    case "$*" in
    *StandardOutputContent*) echo "deploy: a message from the server" ;;
    *) printf '%s\t%s\n' "$status" "${CODE:-0}" ;;
    esac ;;
esac
"""

Start = Callable[..., tuple[subprocess.CompletedProcess[str], list[str]]]


@pytest.fixture
def start(tmp_path: Path) -> Start:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, text in {"aws": AWS, "sleep": "#!/bin/sh\n"}.items():
        (bin_dir / name).write_text(text, newline="\n")
        (bin_dir / name).chmod(0o755)
    calls = tmp_path / "calls"
    calls.touch()

    def run(
        *args: str, **settings: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        assert SH is not None
        result = subprocess.run(
            [SH, (ROOT / "deploy" / "start-deploy.sh").as_posix(), *args],
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "CALLS": calls.as_posix(),
                "STATUSES": "Success",
                **settings,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result, calls.read_text().splitlines()

    return run


def sent(calls: list[str]) -> list[str]:
    return [call for call in calls if call.startswith("ssm send-command")]


def test_waits_for_the_server_and_reports_success(start: Start) -> None:
    result, calls = start(COMMIT, DIGEST, STATUSES="Missing Pending InProgress Success")
    assert result.returncode == 0, result.stderr
    assert f"::notice::Deployed {COMMIT}" in result.stdout
    assert "a message from the server" in result.stdout
    (command,) = sent(calls)
    assert "--document-name forgequeue-deploy" in command
    assert "--instance-ids i-0123456789abcdef0" in command
    parameters = command.split("--parameters ")[1].split(" --")[0]
    assert json.loads(parameters) == {"Commit": [COMMIT], "Digest": [DIGEST]}


def test_skips_when_there_is_no_server(start: Start) -> None:
    result, calls = start(COMMIT, DIGEST, STACK_ERROR=NO_STACK)
    assert result.returncode == 0
    assert "::notice::No server is running" in result.stdout
    assert not sent(calls)


@pytest.mark.parametrize(
    "settings",
    [
        {"STACK_ERROR": DENIED},
        {"STACK_ERROR": "Could not connect to the endpoint URL"},
        {"INSTANCE": "None"},
        {"SEND_ERROR": "An error occurred (InvalidInstanceId)"},
    ],
)
def test_any_other_problem_fails_instead_of_skipping(
    start: Start, settings: dict[str, str]
) -> None:
    result, _ = start(COMMIT, DIGEST, **settings)
    assert result.returncode == 1
    assert "::error::" in result.stdout


@pytest.mark.parametrize(
    ("status", "code", "message"),
    [
        ("Failed", "1", "still runs what it ran before"),
        ("Failed", "3", "may be down"),
        ("TimedOut", "-1", "TimedOut"),
        ("Cancelled", "-1", "Cancelled"),
        ("Undeliverable", "-1", "Undeliverable"),
    ],
)
def test_failed_deploy_fails_the_workflow(
    start: Start, status: str, code: str, message: str
) -> None:
    result, _ = start(COMMIT, DIGEST, STATUSES=f"InProgress {status}", CODE=code)
    assert result.returncode == 1
    assert "::error::" in result.stdout
    assert message in result.stdout
    assert "a message from the server" in result.stdout


@pytest.mark.parametrize("status", ["InProgress", "Missing"])
def test_does_not_wait_forever(start: Start, status: str) -> None:
    result, _ = start(COMMIT, DIGEST, STATUSES=status, POLL_LIMIT="5")
    assert result.returncode == 1
    assert "::error::" in result.stdout


def test_instance_id_is_kept_out_of_the_public_log(start: Start) -> None:
    result, _ = start(COMMIT, DIGEST)
    assert result.stdout.startswith("::add-mask::i-0123456789abcdef0\n")


@pytest.mark.parametrize("args", [(), (COMMIT,), (COMMIT, "")])
def test_needs_a_commit_and_a_digest(start: Start, args: tuple[str, ...]) -> None:
    result, calls = start(*args)
    assert result.returncode == 2
    assert calls == []
