"""The installed release, never its operator-supplied display label, owns the default."""

import pytest
from pydantic import ValidationError

import pullbox
from pullbox.config import PullboxSettings


@pytest.mark.parametrize(
    "field", ["metadata_whats_new_actions_enabled", "metadata_gcd_api_v2_enabled"]
)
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
def test_installed_version_and_operator_choice(monkeypatch, version, default, field):
    monkeypatch.setattr(pullbox, "__version__", version)
    flag = "PULLBOX_" + field.upper()
    for raw, expected in ((None, default), ("", default), ("true", True), ("false", False)):
        if raw is None:
            monkeypatch.delenv(flag, raising=False)
        else:
            monkeypatch.setenv(flag, raw)
        assert getattr(PullboxSettings(_env_file=None), field) is expected
    monkeypatch.setenv(flag, "mistyped")
    with pytest.raises(ValidationError, match=field):
        PullboxSettings(_env_file=None)
