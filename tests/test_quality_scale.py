"""The quality scale checklist has the form hassfest requires of core integrations.

Hassfest checks the file only for core integrations, so this test does it here. The
rules are those of script/hassfest/quality_scale.py in Home Assistant Core 2026.12.1.
"""

import functools
import re
from typing import Any, cast, override

import pytest
import yaml

from . import COMPONENT

QUALITY_SCALE = COMPONENT / "quality_scale.yaml"

RULES = frozenset(
    {
        # Bronze
        "action-setup",
        "appropriate-polling",
        "brands",
        "common-modules",
        "config-flow",
        "config-flow-test-coverage",
        "dependency-transparency",
        "docs-actions",
        "docs-conditions",
        "docs-high-level-description",
        "docs-installation-instructions",
        "docs-removal-instructions",
        "docs-triggers",
        "entity-event-setup",
        "entity-unique-id",
        "has-entity-name",
        "runtime-data",
        "test-before-configure",
        "test-before-setup",
        "unique-config-entry",
        # Silver
        "action-exceptions",
        "config-entry-unloading",
        "docs-configuration-parameters",
        "docs-installation-parameters",
        "entity-unavailable",
        "integration-owner",
        "log-when-unavailable",
        "parallel-updates",
        "reauthentication-flow",
        "test-coverage",
        # Gold
        "devices",
        "diagnostics",
        "discovery",
        "discovery-update-info",
        "docs-data-update",
        "docs-examples",
        "docs-known-limitations",
        "docs-supported-devices",
        "docs-supported-functions",
        "docs-troubleshooting",
        "docs-use-cases",
        "dynamic-devices",
        "entity-category",
        "entity-device-class",
        "entity-disabled-by-default",
        "entity-translations",
        "exception-translations",
        "icon-translations",
        "reconfiguration-flow",
        "repair-issues",
        "stale-devices",
        # Platinum
        "async-dependency",
        "inject-websession",
        "strict-typing",
    }
)

# As hassfest: a comment says what is missing or why, not which pull request
PULL_REQUEST_REFERENCE = re.compile(
    r"github\.com/[\w.-]+/[\w.-]+/pull/\d+"
    r"|[\w.-]+/[\w.-]+#\d+"
    r"|\bPR\s*#?\d+"
    r"|(?<![\w&/])#\d{3,}\b",
    re.IGNORECASE,
)


class _UniqueKeyLoader(yaml.SafeLoader):
    """A loader that refuses a key given twice, of which safe_load keeps the last."""

    @override
    def construct_mapping(
        self, node: yaml.MappingNode, deep: bool = False
    ) -> dict[Any, Any]:
        """Return the mapping, if no key is given twice."""
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if duplicates := sorted({str(key) for key in keys if keys.count(key) > 1}):
            msg = f"given twice: {duplicates}"
            raise yaml.constructor.ConstructorError(None, None, msg, node.start_mark)
        return super().construct_mapping(node, deep=deep)


@functools.cache
def _rules() -> dict[str, Any]:
    data = yaml.load(QUALITY_SCALE.read_text("utf-8"), _UniqueKeyLoader)  # noqa: S506
    assert set(data) == {"rules"}
    return cast("dict[str, Any]", data["rules"])


def test_every_rule_is_listed_once() -> None:
    """The checklist has every rule once, and no other."""
    assert set(_rules()) == RULES


@pytest.mark.parametrize("rule", sorted(RULES))
def test_rule_has_a_valid_status(rule: str) -> None:
    """A rule is todo or done, alone or with a comment, or exempt with a comment.

    No comment is empty or refers to a pull request.
    """
    value = _rules()[rule]
    assert isinstance(value, str | dict)
    if isinstance(value, str):
        assert value in {"todo", "done"}
        return
    assert set(value) == {"status", "comment"}
    assert value["status"] in {"todo", "done", "exempt"}
    assert isinstance(value["comment"], str)
    assert value["comment"].strip()
    assert not PULL_REQUEST_REFERENCE.search(value["comment"])
