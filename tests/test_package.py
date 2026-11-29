import tomllib
from pathlib import Path

import agentcluster


def test_installed_version_matches_project_metadata() -> None:
    manifest = Path(__file__).resolve().parents[1] / "pyproject.toml"
    with manifest.open("rb") as stream:
        project = tomllib.load(stream)["project"]
    assert agentcluster.__version__ == project["version"]
