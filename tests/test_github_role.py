"""Checks on who may use the GitHub deploy role and what it may do.

A mistake here would not break a deployment. It would let someone else in, or
give a leaked token more power than it needs, and nothing would look wrong.
"""

from typing import Any

import pytest

from tests.cloudformation import load_template

CLAIM = "token.actions.githubusercontent.com"


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    return load_template("forgequeue-github.yaml")


@pytest.fixture(scope="module")
def trust(template: dict[str, Any]) -> dict[str, Any]:
    role = template["Resources"]["DeployRole"]["Properties"]
    (statement,) = role["AssumeRolePolicyDocument"]["Statement"]
    return statement


@pytest.fixture(scope="module")
def permissions(template: dict[str, Any]) -> list[dict[str, Any]]:
    policy = template["Resources"]["DeployPolicy"]["Properties"]
    return policy["PolicyDocument"]["Statement"]


def test_only_main_of_this_exact_repository_can_assume_the_role(
    trust: dict[str, Any],
) -> None:
    # StringEquals, not StringLike: no wildcard can widen the match. The IDs
    # never change hands, unlike an account name that is renamed or deleted.
    assert trust["Action"] == "sts:AssumeRoleWithWebIdentity"
    assert trust["Condition"] == {
        "StringEquals": {
            f"{CLAIM}:aud": "sts.amazonaws.com",
            f"{CLAIM}:sub": {
                "Sub": "repo:${GitHubOwner}@${GitHubOwnerId}/"
                "${GitHubRepository}@${GitHubRepositoryId}:ref:refs/heads/main"
            },
        }
    }


def test_role_is_limited_to_the_deploy_actions(
    permissions: list[dict[str, Any]],
) -> None:
    actions = {
        action
        for statement in permissions
        for action in (
            [statement["Action"]]
            if isinstance(statement["Action"], str)
            else statement["Action"]
        )
    }
    assert all(statement["Effect"] == "Allow" for statement in permissions)
    assert actions == {
        "cloudformation:DescribeStacks",
        "ssm:SendCommand",
        "ssm:GetCommandInvocation",
    }


def test_role_can_run_only_the_deploy_document(
    permissions: list[dict[str, Any]],
) -> None:
    # With AWS-RunShellScript, the role could run any command as root.
    documents = [
        statement["Resource"]
        for statement in permissions
        if statement["Action"] == "ssm:SendCommand" and "Condition" not in statement
    ]
    assert documents == [
        {
            "Sub": "arn:${AWS::Partition}:ssm:${AWS::Region}:${AWS::AccountId}"
            ":document/${AppStackName}-deploy"
        }
    ]


def test_role_can_target_only_forgequeue_instances(
    permissions: list[dict[str, Any]],
) -> None:
    instances = [
        statement
        for statement in permissions
        if statement["Action"] == "ssm:SendCommand" and "Condition" in statement
    ]
    assert [statement["Condition"] for statement in instances] == [
        {"StringEquals": {"ssm:resourceTag/Project": "forgequeue"}}
    ]
    assert instances[0]["Resource"]["Sub"].endswith(":instance/*")


def test_sessions_last_no_longer_than_an_hour(template: dict[str, Any]) -> None:
    role = template["Resources"]["DeployRole"]["Properties"]
    assert role["MaxSessionDuration"] == 3600
