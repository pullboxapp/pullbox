"""The installed release, never its operator-supplied display label, owns the default."""

import pytest
from pydantic import ValidationError

import pullbox
from pullbox.config import PullboxSettings

FLAG = "PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED"


@pytest.mark.parametrize(
    "version,default",
    [
        ("1.3.0", False),
        ("2.0.0-dev", False),
        ("2.0.0-rc1", False),
        ("2.0.0", True),
        ("2.0.1", True),
    ],
)
def test_installed_version_and_operator_choice(monkeypatch, version, default):
    monkeypatch.setattr(pullbox, "__version__", version)
    for raw, expected in ((None, default), ("", default), ("true", True), ("false", False)):
        if raw is None:
            monkeypatch.delenv(FLAG, raising=False)
        else:
            monkeypatch.setenv(FLAG, raw)
        assert PullboxSettings(_env_file=None).metadata_whats_new_actions_enabled is expected
    monkeypatch.setenv(FLAG, "mistyped")
    with pytest.raises(ValidationError, match="metadata_whats_new_actions_enabled"):
        PullboxSettings(_env_file=None)
