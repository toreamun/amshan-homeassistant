"""Tests of the check in the publish workflow that a release matches the manifest."""

import json
from pathlib import Path
import shutil
import subprocess

import pytest
import yaml

from . import COMPONENT

PUBLISH = COMPONENT.parents[1] / ".github/workflows/publish.yml"
CHECK = "Check the release against the manifest"

pytestmark = pytest.mark.xfail(
    reason="The publish workflow does not check the release", strict=True
)


def _check_script() -> str:
    steps = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))["jobs"][
        "release_zip_file"
    ]["steps"]
    [step] = [step for step in steps if step.get("name") == CHECK]
    script: str = step["run"]
    return script


def _run_check(
    tmp_path: Path, version: str, tag: str, prerelease: str
) -> subprocess.CompletedProcess[str]:
    manifest = tmp_path / "custom_components/amshan/manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"version": version}), encoding="utf-8")
    bash = shutil.which("bash")
    assert bash is not None
    # The script is the step in the workflow of this repository
    return subprocess.run(  # noqa: S603
        [bash, "-e", "-c", _check_script()],
        cwd=tmp_path,
        env={
            "PATH": "/usr/bin:/bin",
            "TAG": tag,
            "PRERELEASE": prerelease,
        },
        capture_output=True,
        text=True,
        check=False,
    )


@pytest.mark.parametrize(
    ("version", "tag", "prerelease"),
    [
        pytest.param("2026.12.5", "2026.12.5", "false", id="release"),
        pytest.param("2026.12.5b0", "2026.12.5b0", "true", id="beta"),
    ],
)
def test_release_that_matches_the_manifest_passes(
    tmp_path: Path, version: str, tag: str, prerelease: str
) -> None:
    """A tag equal to the version, marked as a pre-release only for a beta, passes."""
    result = _run_check(tmp_path, version, tag, prerelease)

    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("version", "tag", "prerelease", "reason"),
    [
        pytest.param(
            "2026.12.5b0", "2026.12.5", "false", "is not the version", id="other-tag"
        ),
        pytest.param(
            "2026.12.5b0", "2026.12.5b0", "false", "pre-release", id="beta-as-release"
        ),
        pytest.param(
            "2026.12.5", "2026.12.5", "true", "pre-release", id="release-as-pre-release"
        ),
    ],
)
def test_release_that_does_not_match_the_manifest_fails(
    tmp_path: Path, version: str, tag: str, prerelease: str, reason: str
) -> None:
    """A tag that is not the version, or a wrong pre-release mark, fails with why."""
    result = _run_check(tmp_path, version, tag, prerelease)

    assert result.returncode != 0
    assert reason in result.stdout + result.stderr


def test_check_comes_before_the_upload() -> None:
    """A release that fails the check gets no amshan.zip."""
    steps = yaml.safe_load(PUBLISH.read_text(encoding="utf-8"))["jobs"][
        "release_zip_file"
    ]["steps"]
    names = [step.get("name") for step in steps]

    assert names.index(CHECK) < names.index("Upload zip to release")
