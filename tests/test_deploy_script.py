"""Checks on the decisions deploy/deploy.sh makes.

Stand-ins for docker, git and curl record what the script asks for and can be
told to fail, so no test needs Docker. They show the order of the steps, not
that the real tools behave.
"""

import os
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(SH is None, reason="needs a POSIX shell")

NAME = "ghcr.io/alexanderdeal/forgequeue"
OLD_COMMIT, NEW_COMMIT = "a" * 40, "b" * 40
OLD_DIGEST, NEW_DIGEST = "sha256:" + "1" * 64, "sha256:" + "2" * 64
OLD_IMAGE, NEW_IMAGE = f"{NAME}@{OLD_DIGEST}", f"{NAME}@{NEW_DIGEST}"

DOCKER = r"""#!/bin/sh
echo "docker $* [${FORGEQUEUE_IMAGE:-}]" >> "$CALLS"
case "$*" in
"pull "*) [ "${FAIL_PULL:-}" != yes ] ;;
"image inspect "*) echo "$REVISION" ;;
"image ls "*) printf '%s\n' "$OLD_IMAGE" "$NEW_IMAGE" "$NAME@sha256:older" ;;
"compose up "*)
    case " ${FAIL_UP:-} " in *" $FORGEQUEUE_IMAGE "*) exit 1 ;; esac ;;
"compose run "*) [ "${FAIL_MIGRATION:-}" != yes ] ;;
"compose ps "*) echo container ;;
"compose logs "*) echo private-application-log ;;
"inspect "*)
    if [ "${CRASH_LOOP:-}" = "$FORGEQUEUE_IMAGE" ]; then
        echo x >> "$CALLS.restarts"
        echo "container true $(wc -l < "$CALLS.restarts")"
    else
        echo "container true 0"
    fi ;;
esac
"""
GIT = r"""#!/bin/sh
echo "git $*" >> "$CALLS"
[ "${FAIL_GIT:-}" != yes ]
"""
CURL = r"""#!/bin/sh
echo "curl $*" >> "$CALLS"
[ "${FAIL_CURL:-}" != "$FORGEQUEUE_IMAGE" ]
"""
FLOCK = r"""#!/bin/sh
[ "${LOCKED:-}" != yes ]
"""

Deploy = Callable[..., tuple[subprocess.CompletedProcess[str], list[str]]]


@pytest.fixture
def server(tmp_path: Path) -> Path:
    app = tmp_path / "app"
    app.mkdir()
    (app / "compose.prod.yaml").touch()
    (app / ".env").touch()
    (app / ".deployed").write_text(f"{OLD_COMMIT} {OLD_DIGEST}\n", newline="\n")
    return app


@pytest.fixture
def deploy(server: Path, tmp_path: Path) -> Deploy:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fakes = {
        "docker": DOCKER,
        "git": GIT,
        "curl": CURL,
        "flock": FLOCK,
        "sleep": "#!/bin/sh\n",
    }
    for name, text in fakes.items():
        (bin_dir / name).write_text(text, newline="\n")
        (bin_dir / name).chmod(0o755)
    calls = tmp_path / "calls"

    def run(
        *args: str, **settings: str
    ) -> tuple[subprocess.CompletedProcess[str], list[str]]:
        assert SH is not None
        calls.write_text("")
        result = subprocess.run(
            [SH, (ROOT / "deploy" / "deploy.sh").as_posix(), *args],
            cwd=server,
            env={
                **os.environ,
                "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                "CALLS": calls.as_posix(),
                "REVISION": NEW_COMMIT,
                "NAME": NAME,
                "OLD_IMAGE": OLD_IMAGE,
                "NEW_IMAGE": NEW_IMAGE,
                **settings,
            },
            capture_output=True,
            text=True,
            timeout=60,
        )
        return result, calls.read_text().splitlines()

    return run


def deployed(server: Path) -> str:
    return (server / ".deployed").read_text().strip()


def starts(calls: list[str], image: str) -> list[str]:
    return [c for c in calls if c.startswith("docker compose up") and image in c]


def test_good_deploy_is_recorded(deploy: Deploy, server: Path) -> None:
    result, calls = deploy(NEW_COMMIT, NEW_DIGEST)
    assert result.returncode == 0, result.stderr
    assert deployed(server) == f"{NEW_COMMIT} {NEW_DIGEST}"
    assert starts(calls, NEW_IMAGE)
    assert not starts(calls, OLD_IMAGE)


def test_image_is_downloaded_before_anything_changes(deploy: Deploy) -> None:
    _, calls = deploy(NEW_COMMIT, NEW_DIGEST)
    first = [c.split(" [")[0] for c in calls][0]
    assert first == f"docker pull --quiet {NEW_IMAGE}"


def test_old_images_are_removed_but_the_rollback_image_is_kept(deploy: Deploy) -> None:
    _, calls = deploy(NEW_COMMIT, NEW_DIGEST)
    removed = [c.split()[3] for c in calls if c.startswith("docker image rm")]
    assert removed == [f"{NAME}@sha256:older"]


@pytest.mark.parametrize("failure", ["FAIL_UP", "FAIL_CURL", "CRASH_LOOP"])
def test_unhealthy_version_is_rolled_back(
    deploy: Deploy, server: Path, failure: str
) -> None:
    result, calls = deploy(NEW_COMMIT, NEW_DIGEST, **{failure: NEW_IMAGE})
    assert result.returncode == 1
    assert "rolled back" in result.stderr
    assert deployed(server) == f"{OLD_COMMIT} {OLD_DIGEST}"
    assert f"git checkout --quiet --detach {OLD_COMMIT}" in calls
    assert starts(calls, OLD_IMAGE)


def test_migration_runs_while_the_old_version_still_serves(deploy: Deploy) -> None:
    # Left to its own ordering, Compose stops the old API before migrating.
    _, calls = deploy(NEW_COMMIT, NEW_DIGEST)
    (migration,) = [i for i, c in enumerate(calls) if c.startswith("docker compose run")]
    switch = [i for i, c in enumerate(calls) if "compose up" in c and " api" in c]
    assert migration < min(switch)
    assert all("--no-deps" in calls[i] for i in switch)


def test_compose_does_not_wait_for_a_crashing_worker(deploy: Deploy) -> None:
    # It would wait for the whole timeout. The restart check takes seconds.
    _, calls = deploy(NEW_COMMIT, NEW_DIGEST)
    waits = [c for c in starts(calls, NEW_IMAGE) if "--wait" in c]
    assert waits
    assert not any("worker" in c for c in waits)


def test_failed_migration_never_stops_the_old_version(deploy: Deploy) -> None:
    result, calls = deploy(NEW_COMMIT, NEW_DIGEST, FAIL_MIGRATION="yes")
    assert result.returncode == 1
    assert not [c for c in starts(calls, NEW_IMAGE) if " api" in c]


def test_failed_image_is_removed_after_the_rollback(deploy: Deploy) -> None:
    _, calls = deploy(NEW_COMMIT, NEW_DIGEST, FAIL_UP=NEW_IMAGE)
    removed = [c.split()[3] for c in calls if c.startswith("docker image rm")]
    assert NEW_IMAGE in removed
    assert OLD_IMAGE not in removed


def test_rollback_does_not_run_the_old_migrations(deploy: Deploy) -> None:
    # The database may already be at a revision the old image has never heard
    # of. Its migration would fail, and Compose would not start the API.
    _, calls = deploy(NEW_COMMIT, NEW_DIGEST, FAIL_UP=NEW_IMAGE)
    application = [c for c in starts(calls, OLD_IMAGE) if " api" in c]
    assert application and all("--no-deps" in c for c in application)
    assert not any("migrate" in c and OLD_IMAGE in c for c in calls)


def test_failed_rollback_is_reported_as_an_outage(deploy: Deploy) -> None:
    result, _ = deploy(
        NEW_COMMIT, NEW_DIGEST, FAIL_UP=f"{NEW_IMAGE} {OLD_IMAGE}"
    )
    assert result.returncode == 3
    assert "ROLLBACK FAILED" in result.stderr


def test_first_deploy_has_nothing_to_roll_back_to(deploy: Deploy, server: Path) -> None:
    (server / ".deployed").unlink()
    result, calls = deploy(NEW_COMMIT, NEW_DIGEST, FAIL_UP=NEW_IMAGE)
    assert result.returncode == 3
    assert "no earlier version" in result.stderr
    assert not (server / ".deployed").exists()
    assert not starts(calls, OLD_IMAGE)


@pytest.mark.parametrize(
    "settings",
    [
        {"FAIL_PULL": "yes"},
        {"REVISION": OLD_COMMIT},  # the image was built from another commit
        {"FAIL_GIT": "yes"},
        {"LOCKED": "yes"},
    ],
)
def test_early_failure_leaves_the_running_version_alone(
    deploy: Deploy, server: Path, settings: dict[str, str]
) -> None:
    result, calls = deploy(NEW_COMMIT, NEW_DIGEST, **settings)
    assert result.returncode == 1
    assert "nothing was changed" in result.stderr
    assert not any(c.startswith("docker compose") for c in calls)
    assert deployed(server) == f"{OLD_COMMIT} {OLD_DIGEST}"


@pytest.mark.parametrize(
    "args",
    [
        (),
        (NEW_COMMIT,),
        ("main", NEW_DIGEST),
        (NEW_COMMIT[:7], NEW_DIGEST),
        (NEW_COMMIT, "latest"),
        (NEW_COMMIT, NEW_DIGEST[:-1]),
        (NEW_COMMIT, NEW_DIGEST, "extra"),
        (f"{NEW_COMMIT}\nid", NEW_DIGEST),
        (NEW_COMMIT, f"{NEW_DIGEST}\nid"),
        ("$(id)" + "a" * 35, NEW_DIGEST),
    ],
)
def test_anything_but_a_full_commit_and_digest_is_refused(
    deploy: Deploy, args: tuple[str, ...]
) -> None:
    result, calls = deploy(*args)
    assert result.returncode == 2
    assert calls == []


def test_application_logs_stay_on_the_server(deploy: Deploy, server: Path) -> None:
    # The output ends up in a public GitHub Actions log.
    result, _ = deploy(NEW_COMMIT, NEW_DIGEST, FAIL_UP=NEW_IMAGE)
    assert "private-application-log" not in result.stdout + result.stderr
    assert "private-application-log" in (server / ".deploy.log").read_text()


def test_new_version_must_reach_its_dependencies(deploy: Deploy) -> None:
    _, calls = deploy(NEW_COMMIT, NEW_DIGEST)
    checks = [c for c in calls if c.startswith("curl ")]
    assert checks and all(c.endswith("http://localhost/ready") for c in checks)
