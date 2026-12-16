"""Legacy encrypted settings must not turn on a new provider or lose an existing opt-in."""

import json

import pytest

from pullbox.core import config_resolver
from pullbox.core.encryption import encrypt_secret
from pullbox.models.config import SystemConfig
from pullbox.services.metadata_proxy import KEY, public_settings, read_settings, resolve_draft


@pytest.mark.parametrize(("pilot", "enabled"), [(True, True), (True, False), (False, True)])
def test_only_existing_enabled_pilot_inherits_a_legacy_route(monkeypatch, pilot, enabled):
    runtime = config_resolver.get_settings().model_copy(
        update={"metadata_locg_experimental_enabled": pilot}
    )
    monkeypatch.setattr(config_resolver, "get_settings", lambda: runtime)
    legacy = dict(enabled=enabled, host="proxy.test", metron=True)
    encrypted = encrypt_secret(json.dumps(legacy))
    row = SystemConfig(key=KEY, value=encrypted, value_type="secret")
    assert public_settings(read_settings(None))["locg"] is False
    settings = read_settings(row)
    assert settings.locg is (enabled and pilot)
    assert row.value == encrypted
    # Old clients do not know about the new switch.
    assert resolve_draft(json.dumps(legacy).encode(), settings).locg is settings.locg
    row.value = encrypt_secret(json.dumps(legacy | {"locg": False}))
    assert read_settings(row).locg is False
    assert not resolve_draft(json.dumps(legacy).encode(), read_settings(None)).locg


def test_locg_can_be_the_only_route_and_requires_an_explicit_boolean():
    route = dict(enabled=True, host="proxy.test", locg=True)
    settings = resolve_draft(json.dumps(route).encode(), read_settings(None))
    assert settings.locg and not (settings.comicvine or settings.metron or settings.gcd)
    for value in ("true", 1, False, None):
        with pytest.raises(ValueError):
            resolve_draft(json.dumps(route | {"locg": value}).encode(), settings)
