"""Network route cards live on the Metadata tab and never echo stored secrets."""

from pullbox.core.encryption import encrypt_secret
from pullbox.models.config import SystemConfig
from pullbox.providers.metadata.locg import LocgDiscovery
from pullbox.providers.metadata.locg_reader import LocgPreviewReader
from pullbox.services.metadata_proxy import TRAWL_KEY, TRAWL_PROXY_KEY

pytest_plugins = ["conftest_security"]


async def test_cards_moved_from_general_to_metadata(authenticated_client, sec_app):
    sec_app.state.locg_discovery = LocgDiscovery(LocgPreviewReader())
    general = (await authenticated_client.get("/settings?tab=general")).text
    assert 'data-testid="metadata-proxy"' not in general
    assert 'data-testid="locg-trawl"' not in general
    metadata = await authenticated_client.get("/settings?tab=metadata")
    assert metadata.status_code == 200
    assert 'data-testid="metadata-proxy"' in metadata.text
    assert 'data-testid="locg-trawl"' in metadata.text
    assert metadata.text.index("LOCG access") < metadata.text.index('data-testid="metadata-proxy"')
    assert 'aria-label="Enable LOCG"' in metadata.text
    assert 'id="locg-enabled"' in metadata.text
    assert "LOCG requires this proxy" not in metadata.text


async def test_trawl_card_hidden_without_experimental_locg(authenticated_client, sec_app):
    sec_app.state.locg_discovery = None
    response = await authenticated_client.get("/settings?tab=metadata")
    assert response.status_code == 200
    assert 'data-testid="metadata-proxy"' in response.text
    assert 'data-testid="locg-trawl"' not in response.text
    assert 'id="locg-enabled"' not in response.text


async def test_card_shows_saved_route_without_proxy_secrets(authenticated_client, sec_app, sec_db):
    sec_app.state.locg_discovery = LocgDiscovery(LocgPreviewReader())
    secret = (
        '{"enabled":true,"host":"isp.example","port":12323,"locg":true,'
        '"username":"fixture-user","password":"fixture-pass-9x"}'
    )
    async with sec_db() as session:
        session.add(
            SystemConfig(
                key=TRAWL_KEY,
                value='{"enabled":true,"host":"trawl-box","mode":"proxy","api_port":9191}',
                value_type="json",
            )
        )
        session.add(
            SystemConfig(key=TRAWL_PROXY_KEY, value=encrypt_secret(secret), value_type="secret")
        )
        await session.commit()
    text = (await authenticated_client.get("/settings?tab=metadata")).text
    assert "LOCG challenge resolver" in text and "trawl-box" in text and "9191" in text
    assert "isp.example" in text and "Experimental. Running TRAWL through a proxy" in text
    assert "fixture-user" not in text and "fixture-pass-9x" not in text
    assert "Enable LOCG separately" in text


async def test_shared_locg_switch_stays_editable_while_trawl_routes_locg(
    authenticated_client, sec_app, monkeypatch
):
    from pullbox.core import metadata_proxy

    sec_app.state.locg_discovery = LocgDiscovery(LocgPreviewReader())
    monkeypatch.setattr(metadata_proxy, "_trawl", metadata_proxy.TrawlRoute(enabled=True))
    text = (await authenticated_client.get("/settings?tab=metadata")).text
    assert "&#34;locg_via_trawl&#34;: true" in text or '"locg_via_trawl": true' in text
    assert 'data-testid="metadata-proxy-locg-trawl-note"' in text
    assert 'x-model="draft.locg" :disabled="busy"' in text
    assert "Turn off the resolver to use this switch" not in text
