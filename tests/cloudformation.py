"""Reads CloudFormation templates, whose short tags plain YAML rejects."""

from pathlib import Path
from typing import Any

import yaml

INFRA = Path(__file__).resolve().parents[1] / "infra"


class CloudFormationLoader(yaml.SafeLoader):
    """Reads the short function tags, such as !Sub, as {"Sub": value}."""


def _function(loader: yaml.SafeLoader, tag: str, node: yaml.Node) -> dict[str, Any]:
    if isinstance(node, yaml.ScalarNode):
        return {tag: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {tag: loader.construct_sequence(node, deep=True)}
    return {tag: loader.construct_mapping(node, deep=True)}


CloudFormationLoader.add_multi_constructor("!", _function)


def load_template(name: str) -> dict[str, Any]:
    with (INFRA / name).open(encoding="utf-8") as file:
        return yaml.load(file, Loader=CloudFormationLoader)
