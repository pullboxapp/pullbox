"""Keep the production Pillow requirement above the vulnerable 12.x release."""

import tomllib
from pathlib import Path

from packaging.requirements import Requirement


def test_runtime_pillow_requirement_allows_patched_release_only() -> None:
    manifest = Path(__file__).resolve().parents[2] / "pyproject.toml"
    with manifest.open("rb") as stream:
        declarations = tomllib.load(stream)["project"]["dependencies"]
    requirements = [Requirement(dependency) for dependency in declarations]
    [pillow] = [requirement for requirement in requirements if requirement.name.lower() == "pillow"]

    assert not pillow.specifier.contains("12.3.0")
    assert pillow.specifier.contains("13.0.0")
    assert not pillow.specifier.contains("14.0.0")
