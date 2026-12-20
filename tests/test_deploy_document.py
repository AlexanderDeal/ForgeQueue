"""Checks on the one command GitHub may run on the server.

The script inside the template is run for real, against a local Git repository
that stands in for GitHub. deploy.sh itself is replaced by a stand-in, because
test_deploy_script.py covers it.
"""

import os
import re
import shutil
import subprocess
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from tests.cloudformation import load_template

SH, GIT = shutil.which("sh"), shutil.which("git")
needs_shell = pytest.mark.skipif(not (SH and GIT), reason="needs sh and git")
DIGEST = "sha256:" + "2" * 64


@pytest.fixture(scope="module")
def document() -> dict[str, Any]:
    return load_template("forgequeue.yaml")["Resources"]["DeployDocument"]["Properties"]


def test_name_is_the_one_the_github_role_may_run(document: dict[str, Any]) -> None:
    assert document["Name"] == {"Sub": "${AWS::StackName}-deploy"}
    assert document["DocumentType"] == "Command"
    # Without this, changing the script would need a new document name.
    assert document["UpdateMethod"] == "NewVersion"


@pytest.mark.parametrize(
    ("parameter", "good", "bad"),
    [
        ("Commit", "a" * 40, ["main", "a" * 39, "a" * 41, "A" * 40, "a" * 40 + ";id"]),
        ("Digest", DIGEST, ["latest", "sha256:", DIGEST[:-1], DIGEST + " x", "$(id)"]),
    ],
)
def test_parameters_accept_nothing_a_shell_could_interpret(
    document: dict[str, Any], parameter: str, good: str, bad: list[str]
) -> None:
    assert set(document["Content"]["parameters"]) == {"Commit", "Digest"}
    pattern = document["Content"]["parameters"][parameter]["allowedPattern"]
    assert pattern.startswith("^") and pattern.endswith("$")
    assert re.search(pattern, good)
    assert not [value for value in bad if re.search(pattern, value)]


class Server:
    def __init__(self, root: Path, script: str) -> None:
        self.app = root / "server" / "forgequeue"
        self.app.parent.mkdir()
        self.work = root / "work"
        self.script = script
        self.env = {
            **os.environ,
            "TMPDIR": root.as_posix(),
            "GIT_CONFIG_GLOBAL": (root / "gitconfig").as_posix(),
        }
        (root / "gitconfig").write_text(
            "[user]\n name = t\n email = t@example.com\n"
            f'[url "{(root / "origin").as_posix()}"]\n'
            " insteadOf = https://github.com/AlexanderDeal/ForgeQueue.git\n"
        )
        self.git("init", "--quiet", "--bare", "-b", "main", str(root / "origin"), at=root)
        self.git("clone", "--quiet", str(root / "origin"), str(self.work), at=root)
        self.git("checkout", "--quiet", "-B", "main")

    def git(self, *args: str, at: Path | None = None) -> str:
        assert GIT is not None
        return subprocess.run(
            [GIT, *args],
            cwd=at or self.work,
            env=self.env,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    def commit(self, version: str, branch: str = "main") -> str:
        deploy = self.work / "deploy"
        deploy.mkdir(exist_ok=True)
        (deploy / "deploy.sh").write_text(
            f'echo "deploy.sh {version} $1 $2 in $(basename "$PWD")"\nexit ${{CODE:-0}}\n',
            newline="\n",
        )
        (deploy / "create-env.sh").write_text(
            '#!/bin/sh\necho "$1 $2" > .env\n', newline="\n"
        )
        self.git("add", "-A")
        self.git("update-index", "--chmod=+x", "deploy/create-env.sh")
        self.git("commit", "--quiet", "-m", version)
        self.git("push", "--quiet", "origin", f"HEAD:{branch}")
        return self.git("rev-parse", "HEAD")

    def run(self, commit: str, **env: str) -> subprocess.CompletedProcess[str]:
        assert SH is not None
        text = self.script.replace("{{ Commit }}", commit).replace("{{ Digest }}", DIGEST)
        assert "{{" not in text
        return subprocess.run(
            [SH, "-c", text],
            env={**self.env, **env},
            capture_output=True,
            text=True,
            timeout=60,
        )


@pytest.fixture
def server(tmp_path: Path, document: dict[str, Any]) -> Server:
    (step,) = document["Content"]["mainSteps"]
    (command,) = step["inputs"]["runCommand"]
    script = command["Sub"]
    for name, value in {
        "${MediaBucket}": "media-bucket",
        "${AWS::Region}": "us-east-2",
        "/opt/forgequeue": (tmp_path / "server" / "forgequeue").as_posix(),
    }.items():
        assert name in script
        script = script.replace(name, value)
    return Server(tmp_path, script)


@needs_shell
def test_first_deploy_prepares_the_server(server: Server) -> None:
    commit = server.commit("v1")
    result = server.run(commit)
    assert result.returncode == 0, result.stderr
    assert f"deploy.sh v1 {commit} {DIGEST} in forgequeue" in result.stdout
    assert (server.app / ".env").read_text().strip() == "media-bucket us-east-2"


@needs_shell
def test_later_deploy_keeps_the_password_and_uses_the_new_script(server: Server) -> None:
    server.run(server.commit("v1"))
    (server.app / ".env").write_text("existing password")
    second = server.commit("v2")
    result = server.run(second)
    assert f"deploy.sh v2 {second}" in result.stdout
    assert (server.app / ".env").read_text() == "existing password"


@needs_shell
def test_old_version_stays_checked_out_until_deploy_sh_changes_it(server: Server) -> None:
    first = server.commit("v1")
    server.run(first)
    server.run(server.commit("v2"))
    assert server.git("rev-parse", "HEAD", at=server.app) == first


@needs_shell
def test_commit_that_is_not_on_main_is_refused(server: Server) -> None:
    server.run(server.commit("v1"))
    unmerged = server.commit("evil", branch="feature")
    for commit in (unmerged, "f" * 40):
        result = server.run(commit)
        assert result.returncode == 1
        assert "not on main" in result.stderr
        assert "deploy.sh" not in result.stdout


@needs_shell
@pytest.mark.parametrize("code", ["1", "3"])
def test_deploy_failure_reaches_aws(server: Server, code: str) -> None:
    assert server.run(server.commit("v1"), CODE=code).returncode == int(code)
