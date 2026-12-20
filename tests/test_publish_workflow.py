"""Tests of the check in the publish workflow that a release matches the manifest."""

import functools
import json
from pathlib import Path
import shutil
import subprocess
from typing import Any

import pytest
import yaml

from . import COMPONENT

PUBLISH = COMPONENT.parents[1] / ".github/workflows/publish.yml"
CHECK = "Check the release against the manifest"


@functools.cache
def _steps() -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))[
        "jobs"
    ]["release_zip_file"]["steps"]
    return steps


def _check() -> dict[str, Any]:
    [step] = [step for step in _steps() if step.get("name") == CHECK]
    return step


def _run_check(
    tmp_path: Path, manifest: dict[str, Any], tag: str, prerelease: str
) -> subprocess.CompletedProcess[str]:
    path = tmp_path / "custom_components/amshan/manifest.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(manifest), encoding="utf-8")
    bash = shutil.which("bash")
    assert bash is not None
    # The script comes from the workflow of this repository, not from input
    return subprocess.run(  # noqa: S603
        [bash, "-e", "-c", _check()["run"]],
        cwd=tmp_path,
        env={"PATH": "/usr/bin:/bin", "TAG": tag, "PRERELEASE": prerelease},
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("version", "tag", "prerelease"),
    [
        pytest.param("2026.12.5", "2026.12.5", "false", id="release"),
        pytest.param("2026.12.5b0", "2026.12.5b0", "true", id="beta"),
        pytest.param("2026.12.5rc1", "2026.12.5rc1", "true", id="release-candidate"),
        pytest.param("2026.12.5RC1", "2026.12.5RC1", "true", id="upper-case"),
    ],
)
def test_release_that_matches_the_manifest_passes(
    tmp_path: Path, version: str, tag: str, prerelease: str
) -> None:
    """A tag equal to the version, a pre-release only with a letter, passes."""
    result = _run_check(tmp_path, {"version": version}, tag, prerelease)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("manifest", "tag", "prerelease", "reason"),
    [
        pytest.param(
            {"version": "2026.12.5"},
            "v2026.12.5",
            "false",
            "is not the version",
            id="other-tag",
        ),
        pytest.param(
            {"version": "2026.12.5b0"},
            "2026.12.5b0",
            "false",
            "pre-release",
            id="beta-as-release",
        ),
        pytest.param(
            {"version": "2026.12.5"},
            "2026.12.5",
            "true",
            "pre-release",
            id="release-as-pre-release",
        ),
        pytest.param(
            {}, "2026.12.5", "false", "Cannot read the version", id="no-version"
        ),
    ],
)
def test_release_that_does_not_match_the_manifest_fails(
    tmp_path: Path, manifest: dict[str, Any], tag: str, prerelease: str, reason: str
) -> None:
    """A tag that is not the version, or a wrong pre-release mark, fails with why."""
    result = _run_check(tmp_path, manifest, tag, prerelease)

    assert result.returncode != 0
    assert "::error::" in result.stdout
    assert reason in result.stdout


def test_check_reads_the_published_release() -> None:
    """The check gets the tag and the pre-release mark of the release."""
    assert _check()["env"] == {
        "TAG": "${{ github.event.release.tag_name }}",
        "PRERELEASE": "${{ github.event.release.prerelease }}",
    }


def test_check_stops_the_upload() -> None:
    """A release that fails the check gets no amshan.zip."""
    names = [step.get("name") for step in _steps()]

    assert names.index(CHECK) < names.index("Upload zip to release")
    # A step that runs whatever came before could upload the zip anyway
    assert [
        step.get("name")
        for step in _steps()
        if {"if", "continue-on-error"} & step.keys()
    ] == []
