"""The public contract is an exact allowlist, independent of browser URLs."""

import json

import pytest
from fastapi.routing import iter_route_contexts

from pullbox.app import create_app
from pullbox.config import get_settings
from pullbox.core.api_keys import ApiScope

LIBRARY = {
    "library/stats",
    "series",
    "series/{series_id}",
    "issues",
    "issues/{issue_id}",
    "story-arcs",
    "story-arcs/{arc_id}",
    "story-arcs/{arc_id}/memberships",
    "pull-list",
    "whats-new",
    "downloads",
}


def test_permission_vocabulary_matches_the_supported_contract():
    assert set(ApiScope) == {"library:read", "health:read", "reading:read", "reading:write"}


@pytest.mark.parametrize("reader_enabled", [True, False])
def test_only_public_operations_are_registered_and_documented(monkeypatch, reader_enabled):
    settings = get_settings().model_copy(update={"reader_enabled": reader_enabled})
    monkeypatch.setattr("pullbox.app.get_runtime_settings", lambda: settings)
    app = create_app()
    expected = {
        **{("get", path): ["library:read"] for path in LIBRARY},
        ("get", "capabilities"): [],
        ("get", "health"): ["health:read"],
    }
    if reader_enabled:
        expected.update(
            {
                ("get", "reading"): ["reading:read"],
                ("get", "reader/issues/{issue_id}/state"): ["reading:read"],
                ("put", "reader/issues/{issue_id}/completion"): ["reading:read", "reading:write"],
                ("put", "reader/issues/{issue_id}/want-to-read"): ["reading:read", "reading:write"],
            }
        )
    expected = {(verb, "/api/v2/" + path): scopes for (verb, path), scopes in expected.items()}
    schema = app.openapi()
    actual = {
        (method, path): op for path, item in schema["paths"].items() for method, op in item.items()
    }
    assert actual.keys() == expected.keys()
    for name, op in actual.items():
        assert op["security"]
        assert op["x-required-scopes"] == expected[name]
        for grant in expected[name]:
            assert grant in op["description"]
    registered = {
        (method.lower(), route.path)
        for route in iter_route_contexts(app.routes)
        if route.path.startswith("/api/v2/")
        for method in route.methods
    }
    assert registered == expected.keys()
    download_state = schema["components"]["schemas"]["DownloadSummary"]["properties"]["state"]
    state_name = download_state["$ref"].rsplit("/", 1)[-1]
    assert set(schema["components"]["schemas"][state_name]["enum"]) == {
        "queued",
        "sent",
        "downloading",
        "finalizing",
        "paused",
        "retry_pending",
        "confirming",
        "needs_review",
        "completed",
        "cancelled",
        "failed",
    }
    encoded = json.dumps(schema)
    for stale in (
        "/api/v1/",
        "/auth/apikeys",
        "metadata:write",
        "acquisition:write",
        "library:write",
        '"admin"',
        "ImportJob",
        "TransferApproval",
    ):
        assert stale not in encoded
    assert "/ping" not in schema["paths"]
    assert any(route.path == "/api/v1/series" for route in iter_route_contexts(app.routes))
