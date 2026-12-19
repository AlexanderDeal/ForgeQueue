"""Checks on who may use the GitHub deploy role and what it may do.

A mistake here would not break a deployment. It would let someone else in, or
give a leaked token more power than it needs, and nothing would look wrong.
"""

from pathlib import Path
from typing import Any

import pytest
import yaml

TEMPLATE = Path(__file__).resolve().parents[1] / "infra" / "forgequeue-github.yaml"
CLAIM = "token.actions.githubusercontent.com"


class CloudFormationLoader(yaml.SafeLoader):
    """Reads the short function tags, such as !Sub, as {"Sub": value}."""


def _function(loader: yaml.SafeLoader, tag: str, node: yaml.Node) -> dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        return {tag: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {tag: loader.construct_sequence(node, deep=True)}
    return {tag: loader.construct_mapping(node, deep=True)}


CloudFormationLoader.add_multi_constructor("!", _function)


@pytest.fixture(scope="module")
def template() -> dict[str, Any]:
    with TEMPLATE.open(encoding="utf-8") as file:
        return yaml.load(file, Loader=CloudFormationLoader)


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
