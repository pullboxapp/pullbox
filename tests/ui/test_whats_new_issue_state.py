"""Release tables surface existing issue state without changing series actions."""

import re
from datetime import UTC, date, datetime
from html.parser import HTMLParser

import pytest

from pullbox.config import get_settings
from pullbox.core.metadata_identity import IdentityEvidenceKind, IdentityNamespace
from pullbox.core.metadata_identity_state import IdentityVerificationState
from pullbox.models import Issue, IssueStatus, Series
from pullbox.models.metadata_identity import SeriesExternalIdentity
from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
from pullbox.ui.whats_new_routes import _release_list_view
from tests.ui.test_whats_new_ui_routes import _issue_summary

pytest_plugins = ["conftest_security"]


class _ReleaseLinkParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.nodes: list[tuple[str, dict[str, str | None]]] = []
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.nodes.append((tag, dict(attrs)))

    def handle_data(self, data: str) -> None:
        self.text.append(data)


@pytest.fixture
def actions_enabled(monkeypatch):
    monkeypatch.setenv("PULLBOX_METADATA_WHATS_NEW_ACTIONS_ENABLED", "true")
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


@pytest.mark.parametrize(
    "series_title",
    ["Absolute Flash", 'Flash" onfocus="alert(1)"><i data-label-x>&'],
    ids=["normal", "escaped"],
)
async def test_confirmed_release_links_issue_and_unresolved_row_stays_non_actionable(
    authenticated_client, sec_db, actions_enabled, series_title
):
    async with sec_db.begin() as session:
        series = Series(title=series_title, sort_title=series_title)
        session.add(series)
        await session.flush()
        identity = SeriesExternalIdentity(
            series_id=series.id,
            identity_namespace=IdentityNamespace.LOCG,
            external_id="_replaced",
            verification_state=IdentityVerificationState.VERIFIED,
            evidence_kind=IdentityEvidenceKind.USER_SELECTION,
        )
        source = _issue_summary()
        assert isinstance(source["series"], dict)
        source["series"]["title"] = series_title
        identity.external_id = str(source["series"]["locg_series_id"])
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            store_date=date(2026, 3, 11),
            status=IssueStatus.WANTED,
        )
        session.add_all([identity, issue])
        unresolved = {
            **source,
            "locg_issue_id": 1514021,
            "issue_number": "2",
            "display_title": "Absolute Flash #2",
        }
        session.add(
            WhatsNewReleaseCache(
                cache_key="current-week:2026-03-11",
                cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                store_date=date(2026, 3, 11),
                payload={"store_date": "2026-03-11", "issues": [source, unresolved]},
                fetched_at=datetime.now(UTC),
                last_successful_refresh_at=datetime.now(UTC),
            )
        )
        await session.flush()
        issue_id = issue.id
    response = await authenticated_client.get("/whats-new")
    assert response.status_code == 200
    rows = re.findall(r'<tr\b[^>]*data-testid="whats-new-release-row".*?</tr>', response.text, re.S)
    linked = next(row for row in rows if "#1" in row)
    assert 'data-testid="whats-new-issue-state"' in linked, (
        "existing issue state is absent from the release table"
    )
    assert re.search(r'data-testid="whats-new-issue-state"[^>]*>\s*Missing\s*</span>', linked)
    assert f'href="/issues/{issue_id}"' in linked
    assert 'data-testid="whats-new-local-series"' in linked
    unlinked = next(row for row in rows if "#2" in row)
    assert "Issue not linked" in unlinked
    assert 'data-testid="whats-new-local-issue"' not in unlinked
    assert 'data-testid="whats-new-grab"' not in response.text
    parser = _ReleaseLinkParser()
    parser.feed(response.text)
    links = [
        attrs
        for tag, attrs in parser.nodes
        if tag == "a" and attrs.get("data-testid") == "whats-new-local-issue"
    ]
    assert len(links) == 1
    assert links[0]["aria-label"] == f"View issue 1 of {series_title}"
    assert links[0]["href"] == f"/issues/{issue_id}"
    assert "View issue" in parser.text
    assert "onfocus" not in links[0]
    assert not any("data-label-x" in attrs for _, attrs in parser.nodes)


def test_grouping_retains_every_source_release_without_changing_cache():
    from copy import deepcopy

    first = _issue_summary()
    second = {
        **first,
        "locg_issue_id": 1514021,
        "locg_url": first["locg_url"] + "?variant=1514021",
        "metron_issue_id": 999,
    }
    sources = [first, second]
    snapshot = deepcopy(sources)
    grouped = _release_list_view(sources)
    assert len(grouped) == 1
    assert grouped[0].get("_discovery_releases") == sources, (
        "variant evidence is lost before resolution"
    )
    assert sources == snapshot


def test_canonical_groups_keep_real_primary_and_separately_dated_covers_searchable():
    from pullbox.ui.whats_new_routes import _filter_releases, _series_action_source

    source = _issue_summary()
    primary = {
        **source,
        "variant_count": 0,
        "locg_series_id": None,
        "series": {"title": "Absolute Flash"},
    }
    variant = {
        **source,
        "locg_issue_id": 1514021,
        "locg_url": source["locg_url"] + "?variant=1514021",
        "title": "Absolute Flash #1 Dan Mora",
        "display_title": "Absolute Flash #1 Dan Mora",
        "variant_count": 0,
    }
    later = {
        **variant,
        "locg_issue_id": 1514022,
        "locg_url": source["locg_url"] + "?variant=1514022",
        "store_date": "2026-03-18",
    }
    rows = _release_list_view([variant, primary, later])
    assert len(rows) == 2
    assert rows[0]["locg_url"] == primary["locg_url"]
    assert rows[0]["locg_series_id"] is None
    assert _series_action_source(rows[0]) is variant
    assert rows[0]["_discovery_releases"] == [variant, primary]
    assert rows[1]["locg_url"] == later["locg_url"]
    assert [row["variant_count"] for row in rows] == [1, 1]
    assert _filter_releases(rows, q="dan mora", publisher="") == rows


def test_conflicting_sibling_series_cannot_authorize_a_series_action():
    from pullbox.services.whats_new_actions import WhatsNewSelectionError
    from pullbox.ui.whats_new_routes import _series_action_source

    source = _issue_summary()
    variant = {
        **source,
        "locg_issue_id": 1514021,
        "locg_url": source["locg_url"] + "?variant=1514021",
        "locg_series_id": 181111,
        "series": {"locg_series_id": 181111, "title": "Other"},
    }
    rows = _release_list_view([source, variant])
    with pytest.raises(WhatsNewSelectionError):
        _series_action_source(rows[0])


def test_same_number_or_title_is_not_a_shared_edition_identity():
    source = _issue_summary()
    other = {
        **source,
        "locg_issue_id": 1514021,
        "locg_url": "https://leagueofcomicgeeks.com/comic/1514021/another",
    }
    rows = _release_list_view([source, other])
    assert len(rows) == 2
    assert all(row["_ambiguous_primary"] for row in rows)
    assert len(_release_list_view([{**row, "issue_number": None} for row in (source, other)])) == 2
    assert len(_release_list_view([source, {**other, "locg_url": source["locg_url"]}])) == 2


def test_upcoming_cover_keeps_its_own_store_date_and_printing():
    from pullbox.ui.whats_new_routes import _payload_view

    source = _issue_summary()
    later = {
        **source,
        "locg_issue_id": 1514021,
        "locg_url": source["locg_url"] + "?variant=1514021",
        "display_title": "Absolute Flash #1 Second Printing",
        "store_date": "2026-03-12",
    }
    view = _payload_view({"weeks": [{"store_date": "2026-03-11", "issues": [source, later]}]})
    assert [row["store_date"] for row in view["issues"]] == [date(2026, 3, 11), date(2026, 3, 12)]
    assert view["issues"][1]["additional_printing"]
    same_printing = {
        **later,
        "locg_issue_id": 1514022,
        "locg_url": source["locg_url"] + "?variant=1514022",
        "display_title": "Absolute Flash #1 2nd Printing Cover B",
    }
    assert len(_release_list_view([later, same_printing])) == 1


async def test_series_editions_and_printings_do_not_imply_variant_ownership(
    authenticated_client, sec_db, actions_enabled, tmp_path
):
    from pullbox.models import LibraryRoot
    from tests.integration.metadata_identity.test_whats_new_issue_state import add_file

    async with sec_db.begin() as session:
        series = Series(title="Absolute Flash", sort_title="Absolute Flash")
        root = LibraryRoot(path=str(tmp_path), name="Releases")
        session.add_all([series, root])
        await session.flush()
        session.add(
            SeriesExternalIdentity(
                series_id=series.id,
                identity_namespace=IdentityNamespace.LOCG,
                external_id="180901",
                verification_state=IdentityVerificationState.VERIFIED,
                evidence_kind=IdentityEvidenceKind.USER_SELECTION,
            )
        )
        issue = Issue(
            series_id=series.id,
            issue_number=1,
            store_date=date(2026, 3, 11),
            status=IssueStatus.OWNED,
        )
        session.add(issue)
        await session.flush()
        await add_file(session, root, issue)
        primary = {**_issue_summary(), "variant_count": 0}

        def listing(identifier, title, url, number=None):
            return {
                **primary,
                "title": title,
                "display_title": title,
                "locg_issue_id": identifier,
                "locg_url": url,
                "issue_number": number,
            }

        data = [
            primary,
            listing(42, "Cover B", primary["locg_url"] + "?variant=42", "1"),
            listing(43, "Absolute Flash #1 2nd Printing", primary["locg_url"] + "?variant=43", "1"),
            listing(
                44, "Absolute Flash Vol. 1 TP", "https://leagueofcomicgeeks.com/comic/44/flash-tp"
            ),
            listing(
                45, "Absolute Flash Vol. 1 HC", "https://leagueofcomicgeeks.com/comic/45/flash-hc"
            ),
            listing(
                46,
                "Absolute Flash #2 Cover C",
                "https://leagueofcomicgeeks.com/comic/99/flash-2?variant=46",
                "2",
            ),
        ]
        session.add(
            WhatsNewReleaseCache(
                cache_key="current-week:2026-03-11",
                cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                store_date=date(2026, 3, 11),
                payload={"store_date": "2026-03-11", "issues": data},
                fetched_at=datetime.now(UTC),
                last_successful_refresh_at=datetime.now(UTC),
            )
        )
    page = await authenticated_client.get("/whats-new")
    assert page.status_code == 200
    assert page.text.count('data-testid="whats-new-release-row"') == 5
    assert page.text.count("Issue owned") == 1
    assert page.text.count("Different edition") == 2
    assert "Trade Paperback" in page.text and "Hardcover" in page.text
    assert "Additional printing" in page.text and "Variant release" in page.text
    assert page.text.count('data-testid="whats-new-local-issue"') == 1
    assert "Issue not linked" not in page.text


async def test_sort_state_is_on_column_headers_not_buttons(authenticated_client, sec_db):
    async with sec_db.begin() as session:
        session.add(
            WhatsNewReleaseCache(
                cache_key="current-week:2026-03-11",
                cache_kind=WhatsNewCacheKind.CURRENT_WEEK,
                store_date=date(2026, 3, 11),
                payload={"store_date": "2026-03-11", "issues": [_issue_summary()]},
                fetched_at=datetime.now(UTC),
                last_successful_refresh_at=datetime.now(UTC),
            )
        )
    response = await authenticated_client.get("/whats-new")
    assert re.search(r'<th\b[^>]*aria-sort="ascending"', response.text), (
        "sort state is missing from the column header"
    )
    assert not re.search(r"<button\b[^>]*aria-sort=", response.text)
