"""Focused browser coverage for the standardized intervention page."""

from __future__ import annotations

import pytest
from playwright.sync_api import expect

from tests.e2e.conftest import wait_for_htmx
from tests.e2e.pages.intervention import InterventionPage
from tests.e2e.pages.series_list import SeriesListPage

pytestmark = pytest.mark.e2e


class TestInterventionPage:
    """Behavior-first E2E checks for the intervention shell."""

    @pytest.mark.parametrize(
        ("sources", "selected", "link_label", "verified_after_link", "gcd_case"),
        [
            (["gcd_local"], "gcd_local", "Link GCD series", True, "api_off"),
            (["metron_api"], "metron_api", "Link Metron series", True, None),
            (["gcd_local", "metron_api"], "metron_api", "Link series", True, None),
            (["gcd_local", "metron_api"], "gcd_local", "Link series", False, "local_hit"),
            (["gcd_local", "metron_api"], "gcd_api_v2", "Link series", False, "api_hit"),
            (["gcd_local"], "gcd_local", "Link GCD series", True, "shorter"),
            (["gcd_local"], "gcd_api_v2", "Link GCD series", True, "local_error"),
            (["gcd_local"], "gcd_api_v2", "Link GCD series", True, "api_error"),
            (["gcd_local"], "gcd_local", "Link GCD series", True, "collection"),
            (
                ["gcd_local", "gcd_api_v2", "metron_api"],
                "gcd_api_v2",
                "Link series",
                True,
                "collection_fallback",
            ),
            (["gcd_api_v2"], "gcd_api_v2", "Link GCD series", True, "collection_api"),
            (["metron_api"], "metron_api", "Link Metron series", True, "collection_metron"),
        ],
    )
    def test_unverified_coverage_modal_preserves_queue(
        self,
        authed_page,
        seeded_server,
        live_server,
        monkeypatch,
        sources,
        selected,
        link_label,
        verified_after_link,
        gcd_case,
    ):
        from unittest.mock import AsyncMock

        from pullbox.core.metadata_identity import MetadataSource
        from pullbox.database import get_session_factory
        from pullbox.models.pending_match import PendingMatch
        from pullbox.services.direct_acquisition_planner_service import (
            DirectAcquisitionPlanningError,
        )
        from pullbox.services.direct_one_shot_review import OneShotReview, SeriesLinkOffer
        from pullbox.services.intervention_service import InterventionService

        title = "Civil War - Opening Shot Sketchbook (2006)"
        library_title = "Civil War: Opening Shot Sketchbook"
        shorter = "Civil War: Opening Shot"
        collection = (gcd_case or "").startswith("collection")
        result_title = shorter
        if collection:
            library_title = "The Death of Captain America Complete Collection"
            result_title = "Captain America: The Death of Captain America - The Complete Collection"
            title = f"{result_title} (2013)"
        review_name = "Review as collected edition" if collection else "Review as one-shot"

        async def seed():
            async with get_session_factory()() as session:
                row = PendingMatch(
                    issue_id=1,
                    release_title=title,
                    download_url="pullbox-direct://attempt/17",
                    confidence="high",
                    match_details={"source_kind": "direct", "provider_name": "GetComics"},
                )
                session.add(row)
                await session.commit()
                return row.id

        async def cleanup(row_id):
            async with get_session_factory()() as session:
                await session.delete(await session.get_one(PendingMatch, row_id))
                await session.commit()

        approval = AsyncMock(
            side_effect=DirectAcquisitionPlanningError("artifact_coverage_unverified", "Unverified")
        )
        monkeypatch.setattr(InterventionService, "approve_match", approval)
        row_id = live_server.run_on_server(seed())
        try:
            page = authed_page
            intervention = InterventionPage(page, seeded_server)
            intervention.goto()
            trigger = page.get_by_test_id(f"intervention-approve-{row_id}")
            dialog = page.get_by_role("dialog", name="Download not started")
            find_result = dialog.get_by_role("link", name="Find alternative", exact=True)
            for dismiss in ("Close", "Escape"):
                trigger.click()
                expect(dialog).to_be_visible()
                assert dialog.evaluate("el => el.matches(':modal')")
                expect(dialog).to_contain_text(title)
                expect(dialog).to_contain_text("GetComics returned download links")
                expect(dialog).to_contain_text("No download was started")
                expect(find_result).to_be_visible()
                assert "btn-ghost" in find_result.evaluate("el => Array.from(el.classList)")
                expect(dialog.get_by_role("button", name="Review as one-shot")).to_have_count(0)
                expect(dialog.get_by_role("button", name="Link GCD series")).to_have_count(0)
                if dismiss == "Escape":
                    page.keyboard.press("Escape")
                else:
                    dialog.get_by_role("button", name="Close", exact=True).click()
                expect(dialog).not_to_be_visible()
                expect(trigger).to_be_focused()
                expect(intervention.item_by_text("Alt Source")).to_be_visible()
            assert approval.await_count == 2
            confirm = AsyncMock()
            monkeypatch.setattr(InterventionService, "confirm_one_shot", confirm)
            verified_offer = OneShotReview(
                title,
                2013 if collection else 2006,
                "185334" if collection else "18798",
                result_title if collection else "Opening Shot Sketchbook",
                100,
                "preview-token",
                "binding",
                MetadataSource(selected)
                if collection or selected == "metron_api"
                else MetadataSource.GCD_LOCAL,
                "collected edition" if collection else "one-shot",
                "2404162" if collection else None,
                "9780785183792" if collection else None,
            )

            async def offer(session, pending, file, *, resume_token=None):
                assert pending.id == row_id
                if resume_token is None:
                    return SeriesLinkOffer(
                        1,
                        "return-to-this-item",
                        tuple(map(MetadataSource, sources)),
                        result_title if collection else "",
                    )
                assert resume_token == "return-to-this-item" and file is None
                return verified_offer if verified_after_link else None

            monkeypatch.setattr(InterventionService, "one_shot_offer", AsyncMock(side_effect=offer))
            result = dict(
                source=selected,
                identity_namespace=MetadataSource(selected).identity_namespace,
                external_id=verified_offer.provider_series_id,
                title=result_title,
                year_start=verified_offer.year,
                issue_count=1,
            )
            page.route(
                "**/series/1/metadata-links",
                lambda route: route.fulfill(
                    json={
                        "current": {"title": library_title},
                        "identities": [],
                        "sources": [
                            {"source": "comicvine_api", "label": "ComicVine"},
                            {"source": "gcd_local", "label": "GCD Local"},
                            *(
                                [{"source": "gcd_api_v2", "label": "GCD API"}]
                                if gcd_case != "api_off"
                                else []
                            ),
                            {"source": "metron_api", "label": "Metron"},
                        ],
                    }
                ),
            )

            searches = []

            def search_provider(route):
                body = route.request.post_data_json
                (source,) = body["sources"]
                searches.append((source, body["query"]))
                error = (gcd_case == "local_error" and len(searches) == 1) or (
                    gcd_case == "api_error" and len(searches) == 2
                )
                found = source == selected and (
                    gcd_case not in {"shorter", "api_off"} or body["query"] == shorter
                )
                matches = [result] if found and not error else []
                if gcd_case == "api_hit" and found:
                    matches.extend(
                        {**result, "external_id": str(50000 + i), "title": f"Other series {i}"}
                        for i in range(20)
                    )
                route.fulfill(
                    json={
                        "results": matches,
                        "sources": [
                            {
                                "source": source,
                                "status": "timeout" if error else "ok" if found else "empty",
                                "total": len(matches),
                                "next_offset": None,
                            }
                        ],
                    }
                )

            page.route("**/api/v1/metadata/search", search_provider)

            def preview(route):
                assert route.request.post_data_json == {
                    "source": selected,
                    "external_id": result["external_id"],
                }
                route.fulfill(
                    json={
                        "current": {"title": title},
                        "candidate": result,
                        "source_revision": 1,
                        "review": {"event_id": 2, "fingerprint": "fixture", "review_revision": 1},
                    }
                )

            page.route("**/series/1/metadata-links/preview", preview)
            page.route(
                "**/series/1/metadata-links/confirm",
                lambda route: route.fulfill(json={"event_id": 2, "replayed": False}),
            )
            trigger.click()
            link = dialog.get_by_role("button", name=link_label, exact=True)
            link.click()
            picker = page.get_by_role("dialog", name=link_label, exact=True)
            picker.get_by_role("button", name="Cancel").click()
            expect(link).to_be_focused()
            link.click()
            provider_label = "Metron" if selected == "metron_api" else "GCD"
            if len(sources) > 1:
                expect(picker.get_by_role("radio", name="ComicVine")).to_have_count(0)
                expect(picker.get_by_role("radio")).to_have_count(2)
                picker.get_by_role("radio", name=provider_label, exact=True).check()
            else:
                expect(
                    picker.get_by_text("Provider: " + provider_label, exact=True)
                ).to_be_visible()
            search_button = picker.get_by_role("button", name="Search provider")
            search_button.click()
            if gcd_case == "api_error":
                expect(picker.get_by_role("alert")).to_be_visible()
                expect(
                    picker.get_by_role("button", name=f"Search for {shorter}", exact=True)
                ).not_to_be_visible()
                assert searches == [("gcd_local", library_title), ("gcd_api_v2", library_title)]
                searches_before_retry = len(searches)
                search_button.click()
            else:
                searches_before_retry = 0
            if gcd_case in {"shorter", "api_off"}:
                suggestion = picker.get_by_role("button", name=f"Search for {shorter}", exact=True)
                expect(suggestion).to_be_visible()
                expect(picker.get_by_label("Series title")).to_have_value(library_title)
                expected_misses = [("gcd_local", library_title)]
                if gcd_case == "shorter":
                    expected_misses.append(("gcd_api_v2", library_title))
                    expect(
                        picker.get_by_role("status").filter(
                            has_text="No matches in GCD Local or the GCD API"
                        )
                    ).to_be_visible()
                assert searches == expected_misses
                confirm.assert_not_awaited()
                suggestion.click()
            if gcd_case == "api_hit":
                picker.get_by_role("button", name="Next", exact=True).click()
                picker.get_by_role("button", name="Previous", exact=True).click()
                expect(picker.get_by_text("Page 1", exact=True)).to_be_visible()
            pick_result = picker.get_by_role("button", name=f"Review {result_title}")
            expect(pick_result).to_be_visible()
            first = (
                selected
                if selected == "metron_api" or gcd_case == "collection_api"
                else "gcd_local"
            )
            expected = [(first, result_title if collection else library_title)]
            if (selected == "gcd_api_v2" and first != selected) or gcd_case == "shorter":
                expected.append(("gcd_api_v2", result_title if collection else library_title))
            if gcd_case in {"shorter", "api_off"}:
                expected.append(("gcd_local", shorter))
            assert searches[searches_before_retry:] == expected
            pick_result.click()
            picker.get_by_role("button", name="Link this series").click()
            if not verified_after_link:
                expect(dialog).to_contain_text("could not verify this unnumbered file")
                expect(dialog).to_contain_text("Find an alternative or reopen this item")
                expect(dialog.get_by_role("button", name="Review as one-shot")).to_have_count(0)
                expect(dialog.get_by_role("button", name="Confirm and download")).to_have_count(0)
                expect(link).to_have_count(0)
                expect(find_result).to_be_visible()
                assert approval.await_count == 3
                confirm.assert_not_awaited()
                return
            expect(dialog.get_by_role("button", name=review_name)).to_be_visible()
            expect(link).to_have_count(0)
            assert approval.await_count == 3
            confirm.assert_not_awaited()
            confirm_button = dialog.get_by_role("button", name="Confirm and download")
            expect(confirm_button).not_to_be_visible()
            dialog.get_by_role("button", name=review_name).click()
            expect(dialog).to_contain_text(f"File: {verified_offer.artifact_label}")
            if collection:
                expect(dialog.get_by_role("button", name="Review as one-shot")).to_have_count(0)
                expect(dialog).to_contain_text(f"{verified_offer.provider_label} issue 2404162")
                expect(dialog).to_contain_text("ISBN 9780785183792")
            else:
                expect(dialog).to_contain_text(verified_offer.provider_label + " identifies")
            expect(confirm_button).to_be_visible()
            confirm.assert_not_awaited()
            confirm_button.click()
            expect(dialog).not_to_be_visible()
            confirm.assert_awaited_once()
            assert confirm.await_args.args[-1] == "preview-token"
            trigger.click()
            with page.expect_request(
                f"{seeded_server}/issues/1/search?origin=intervention*"
            ) as search:
                find_result.press("Enter")
            assert search.value.method == "GET"
            expect(page.get_by_test_id("issue-search-page")).to_be_visible()
            confirm.assert_awaited_once()
        finally:
            live_server.run_on_server(cleanup(row_id))

    def test_issue_rejection_and_confirmed_global_block(
        self, authed_page, seeded_server, live_server
    ):
        from pullbox.database import get_session_factory
        from pullbox.models.pending_match import PendingMatch
        from pullbox.services.blocklist_service import BlocklistService

        async def seed():
            async with get_session_factory()() as session:
                rows = [
                    PendingMatch(
                        issue_id=1,
                        release_title=f"Test volume {number}",
                        download_url=f"https://example.com/scope/{number}",
                        confidence="medium",
                    )
                    for number in (1, 2)
                ]
                session.add_all(rows)
                await session.commit()
                return [row.id for row in rows]

        async def check():
            async with get_session_factory()() as session:
                assert not await BlocklistService.is_release_blocked(session, "Test volume 1")
                assert await BlocklistService.is_release_blocked(session, "Test volume 2")

        async def cleanup(ids):
            from sqlalchemy import delete

            from pullbox.models.blocklist import BlocklistEntry
            from pullbox.models.pending_match import InterventionDecision

            async with get_session_factory()() as session:
                await session.execute(
                    delete(InterventionDecision).where(
                        InterventionDecision.release_title == "Test volume 1"
                    )
                )
                await session.execute(delete(PendingMatch).where(PendingMatch.id.in_(ids)))
                await session.execute(
                    delete(BlocklistEntry).where(BlocklistEntry.release_title == "Test volume 2")
                )
                await session.commit()

        first, second = live_server.run_on_server(seed())
        try:
            page = authed_page
            page.set_viewport_size({"width": 1280, "height": 900})
            InterventionPage(page, seeded_server).goto()
            reject = page.get_by_test_id(f"intervention-reject-{first}")
            expect(page.get_by_test_id(f"intervention-item-{first}")).to_contain_text(
                "Review expires after"
            )
            block = page.get_by_test_id(f"intervention-blocklist-{second}")
            expect(block).to_be_in_viewport(ratio=1, timeout=2500)
            reject.click()
            expect(reject).to_have_count(0)
            block.click()
            dialog = page.locator("#pb-confirm-dialog")
            expect(dialog).to_contain_text("all issues")
            dialog.get_by_role("button", name="Cancel").click()
            expect(block).to_be_visible()
            block.click()
            dialog.get_by_role("button", name="Blocklist release").click()
            expect(block).to_have_count(0)
            live_server.run_on_server(check())
            page.goto(f"{seeded_server}/intervention?tab=history")
            expect(page.get_by_text("Rejected for this issue", exact=True).first).to_be_visible()
            expect(page.get_by_text("Release blocklisted", exact=True).first).to_be_visible()
            page.get_by_test_id("intervention-tab-rejections").click()
            view = page.get_by_test_id("intervention-rejections-view")
            expect(view).to_contain_text("Test volume 1")
            expect(view).not_to_contain_text("Test volume 2")
            page.set_viewport_size({"width": 390, "height": 844})
            # WebKit rounds the tab rail's clipping edge to a device pixel.
            expect(page.get_by_test_id("intervention-tab-rejections")).to_be_in_viewport(ratio=0.99)
            assert page.evaluate("document.documentElement.scrollWidth <= window.innerWidth")
            row = view.locator("tr").filter(has_text="Test volume 1")
            expect(row.locator('a[href="/issues/1"]')).to_be_visible()
            undo = row.get_by_role("button", name="Undo rejection")
            expect(undo).to_be_in_viewport(ratio=0.99)
            undo.click()
            dialog.get_by_role("button", name="Cancel").click()
            expect(undo).to_be_visible()
            undo.click()
            dialog.get_by_role("button", name="Undo rejection").click()
            expect(view).to_be_visible()
            expect(row).to_have_count(0)
            live_server.run_on_server(check())
        finally:
            live_server.run_on_server(cleanup((first, second)))

    def test_match_comparison_shows_search_evidence_and_opens_manual_search(
        self, authed_page, seeded_server, live_server
    ):
        from pullbox.database import get_session_factory
        from pullbox.models.issue import IssueType
        from pullbox.models.pending_match import PendingMatch, PendingMatchStatus
        from pullbox.providers.base import ReleaseResult
        from pullbox.schemas.publication import PublicationRead
        from pullbox.services.intervention_comparison import review_comparison
        from pullbox.services.intervention_service import InterventionService
        from pullbox.services.release_validator import ReleaseValidator
        from pullbox.services.search_targets import IssueSearchTarget

        async def seed():
            target = IssueSearchTarget(
                1,
                1,
                "Batman",
                1,
                IssueType.HC,
                series_year=2016,
                publication=PublicationRead(
                    publication_type="collected_edition", binding="hardcover"
                ),
            )
            release = ReleaseResult(
                "Batman TPB 01 (2016)",
                "Test indexer",
                "https://example.invalid/compare",
                None,
                1,
                None,
                None,
                None,
                False,
            )
            matches, _ = ReleaseValidator().validate_all_results(
                [release],
                target=target,
                wanted_series=target.series_title,
                wanted_issue=target.issue_number,
                wanted_year=target.series_year,
                wanted_issue_type=target.issue_type,
            )
            (result,) = matches
            async with get_session_factory()() as session:
                row = await InterventionService().create_pending_match(
                    session, 1, result.release, result, comparison=review_comparison(target, result)
                )
                await session.commit()
                return row.id

        async def cleanup(row_id):
            async with get_session_factory()() as session:
                row = await session.get_one(PendingMatch, row_id)
                assert row.status == PendingMatchStatus.PENDING
                await session.delete(row)
                await session.commit()

        row_id = live_server.run_on_server(seed())
        try:
            page = authed_page
            page.set_viewport_size({"width": 1280, "height": 900})
            InterventionPage(page, seeded_server).goto()
            toggle = page.get_by_test_id(f"intervention-item-details-toggle-{row_id}")
            table = page.get_by_test_id(f"intervention-comparison-{row_id}")
            expect(table).not_to_be_visible()
            toggle.press("Enter")
            expect(table).to_be_visible(timeout=2500)
            expect(table.get_by_role("columnheader")).to_have_text(
                ["Field", "Expected", "Detected"]
            )
            binding = table.get_by_role("row", name="Binding")
            expect(binding).to_contain_text("Hardcover")
            expect(binding).to_contain_text("Trade Paperback")
            expect(binding).to_contain_text("Different")
            expect(table).to_be_in_viewport(ratio=1)
            page.set_viewport_size({"width": 390, "height": 844})
            for end in (False, True):
                assert table.evaluate(
                    """(table, end) => {
                    const wrap = table.closest(".series-mission-control-table-wrap");
                    wrap.scrollLeft = end ? wrap.scrollWidth : 0;
                    const bounds = table.getBoundingClientRect();
                    const viewport = wrap.getBoundingClientRect();
                    return bounds.left >= viewport.left && bounds.right <= viewport.right;
                }""",
                    end,
                )
            page.set_viewport_size({"width": 1280, "height": 900})
            toggle.press("Space")
            expect(table).not_to_be_visible()
            toggle.click()
            page.get_by_role("link", name="Find alternative", exact=True).click()
            expect(page.get_by_test_id("issue-search-page")).to_be_visible()
        finally:
            live_server.run_on_server(cleanup(row_id))

    def test_intervention_renders_stable_shell(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        intervention = InterventionPage(authed_page, seeded_server)
        intervention.goto()

        assert intervention.page_root.is_visible()
        assert intervention.shell.is_visible()
        assert intervention.tabs.is_visible()
        assert intervention.content.is_visible()
        assert intervention.summary_cards.is_visible()
        assert intervention.results.is_visible()
        assert intervention.list_region.is_visible()
        assert intervention.queue_tab.get_attribute("aria-current") == "page"
        assert intervention.item_by_text("Alt Source").is_visible()

    def test_bulk_summary_survives_poll_and_history_is_read_only(
        self, authed_page, seeded_server, live_server
    ):
        from sqlalchemy import delete

        from pullbox.database import get_session_factory
        from pullbox.models.pending_match import PendingMatch, PendingMatchStatus

        async def seed():
            async with get_session_factory().begin() as session:
                rows = [
                    PendingMatch(
                        issue_id=1,
                        release_title=f"Midnight City Vol. {number} (2025) TPB",
                        download_url=f"https://example.invalid/batch/{number}",
                        confidence="medium",
                        match_details={
                            "comparison": {
                                "series": {
                                    "expected": "Midnight City",
                                    "detected": "Midnight City",
                                },
                                "binding": {
                                    "expected": "Hardcover",
                                    "detected": "Trade Paperback",
                                    "note": "Different",
                                },
                            },
                            "review_reason": "The binding differs from the requested edition.",
                        },
                    )
                    for number in (1, 2)
                ]
                session.add_all(rows)
                await session.flush()
                return [row.id for row in rows]

        async def expire(item_id):
            async with get_session_factory().begin() as session:
                row = await session.get_one(PendingMatch, item_id)
                row.status = PendingMatchStatus.EXPIRED
                incoming = PendingMatch(
                    issue_id=1,
                    release_title="Midnight City Vol. 3 (2025) TPB",
                    download_url="https://example.invalid/batch/3",
                    confidence="low",
                )
                session.add(incoming)
                await session.flush()
                return incoming.id

        async def cleanup(ids):
            from pullbox.models.pending_match import InterventionDecision

            async with get_session_factory().begin() as session:
                await session.execute(
                    delete(InterventionDecision).where(
                        InterventionDecision.release_title == "Midnight City Vol. 1 (2025) TPB"
                    )
                )
                await session.execute(delete(PendingMatch).where(PendingMatch.id.in_(ids)))

        first, second = live_server.run_on_server(seed())
        ids = [first, second]
        try:
            page = authed_page
            page.set_viewport_size({"width": 1280, "height": 900})
            intervention = InterventionPage(page, seeded_server)
            page.goto(f"{seeded_server}/intervention?search=Midnight")
            intervention.select_mode_toggle.click()
            intervention.select_visible_button.click()
            expect(intervention.bulk_toolbar).to_have_text("2 selected")
            ids.append(live_server.run_on_server(expire(second)))
            busy = []

            def observe_request(route):
                busy.append(
                    (
                        intervention.bulk_approve_button.is_disabled(),
                        intervention.bulk_reject_button.is_disabled(),
                    )
                )
                route.continue_()

            page.route("**/htmx/intervention/bulk-reject", observe_request, times=1)
            intervention.bulk_reject_button.click()
            summary = page.get_by_test_id("intervention-bulk-feedback")
            expect(summary).to_contain_text("1 rejected")
            assert busy == [(True, True)]
            expect(summary).to_contain_text("1 skipped")
            expect(summary).to_contain_text("Midnight City Vol. 2")
            expect(summary.get_by_role("link", name="Batman #1")).to_have_attribute(
                "href", "/issues/1"
            )
            expect(intervention.list_region).to_contain_text("Midnight City Vol. 3")
            expect(intervention.queue_tab).to_contain_text("Match Review (2)", timeout=2000)
            expect(page.get_by_test_id("sidebar-badge-intervention")).to_have_text(
                "2", timeout=2000
            )
            expect(intervention.bulk_toolbar).to_have_text("0 selected")
            expect(intervention.page_root).to_have_attribute("data-toolbar-mode", "browse")
            expect(intervention.page_root).to_have_attribute("data-intervention-bulk-busy", "false")
            assert not page.evaluate("window.interventionQueueRefreshEnabled()")
            summary.get_by_role("button", name="Dismiss").click()
            expect(summary).not_to_be_visible()
            intervention.history_tab.click()
            item = page.get_by_test_id(f"intervention-history-item-{first}")
            item.get_by_role("button", name="Toggle details").click()
            detail = page.get_by_test_id("intervention-history-detail-content")
            expect(detail).to_contain_text("Rejected for this issue")
            expect(detail).not_to_contain_text("Needs review")
            table = detail.get_by_test_id(f"intervention-comparison-{first}")
            expect(table).to_be_in_viewport(ratio=1)
            expect(table).to_contain_text("Trade Paperback")
            expect(detail.get_by_role("link", name="Find alternative")).to_have_count(0)
            page.set_viewport_size({"width": 390, "height": 844})
            table.scroll_into_view_if_needed()
            expect(table).to_be_in_viewport(ratio=1)
        finally:
            live_server.run_on_server(cleanup(ids))

    def test_intervention_selection_toolbar_and_results_refresh_keep_shell_stable(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        intervention = InterventionPage(authed_page, seeded_server)
        intervention.goto()

        intervention.select_mode_toggle.click()
        intervention.select_visible_button.click()
        assert intervention.bulk_toolbar.is_visible()
        assert intervention.bulk_toolbar.locator("text=1 selected").is_visible()
        assert intervention.bulk_approve_button.inner_text().strip() == "Approve selected"
        assert intervention.bulk_reject_button.inner_text().strip() == "Reject selected"

        authed_page.evaluate(
            """() => {
                htmx.ajax('GET', '/intervention?tab=queue', {
                    target: '#intervention-queue-results',
                    swap: 'outerHTML'
                });
            }"""
        )
        wait_for_htmx(authed_page)

        assert authed_page.locator("[data-testid='intervention-page']").count() == 1
        assert authed_page.locator("[data-testid='intervention-queue-results']").count() == 1
        assert authed_page.locator("[data-testid='intervention-results']").count() == 1
        assert intervention.page_root.is_visible()
        assert intervention.content.is_visible()
        assert intervention.results.is_visible()
        assert intervention.item_by_text("Alt Source").is_visible()

    def test_intervention_queue_matches_series_toolbar_spacing_and_sticky_contract(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        series = SeriesListPage(authed_page, seeded_server)
        series.goto()

        series_geometry = authed_page.evaluate(
            """() => {
                const appHeader = document.querySelector("[data-testid='app-header']");
                const header = document.querySelector("[data-testid='series-registry-header']");
                const toolbar = document.querySelector("[data-testid='series-toolbar']");
                if (!appHeader || !header || !toolbar) {
                    return null;
                }
                const appHeaderRect = appHeader.getBoundingClientRect();
                const headerRect = header.getBoundingClientRect();
                const toolbarRect = toolbar.getBoundingClientRect();
                const content = document.querySelector("#content");
                if (content) {
                    const spacer = document.createElement("div");
                    spacer.style.flex = "0 0 480px";
                    spacer.setAttribute("aria-hidden", "true");
                    content.append(spacer);
                    content.scrollTop = 480;
                    content.dispatchEvent(new Event("scroll"));
                } else {
                    window.scrollTo(0, 480);
                }
                const stickyTop = toolbar.getBoundingClientRect().top;
                return {
                    headerOffset: headerRect.top - appHeaderRect.bottom,
                    toolbarGap: toolbarRect.top - headerRect.bottom,
                    stickyTop,
                };
            }"""
        )

        intervention = InterventionPage(authed_page, seeded_server)
        intervention.goto()

        intervention.select_mode_toggle.click()
        assert intervention.bulk_toolbar.is_visible()
        assert intervention.bulk_toolbar.inner_text().strip() == "0 selected"

        intervention_geometry = authed_page.evaluate(
            """() => {
                const appHeader = document.querySelector("[data-testid='app-header']");
                const header = document.querySelector("[data-testid='intervention-header']");
                const toolbar = document.querySelector("[data-testid='intervention-filters']");
                if (!appHeader || !header || !toolbar) {
                    return null;
                }
                const appHeaderRect = appHeader.getBoundingClientRect();
                const headerRect = header.getBoundingClientRect();
                const toolbarRect = toolbar.getBoundingClientRect();
                const content = document.querySelector("#content");
                if (content) {
                    const spacer = document.createElement("div");
                    spacer.style.flex = "0 0 480px";
                    spacer.setAttribute("aria-hidden", "true");
                    content.append(spacer);
                    content.scrollTop = 480;
                    content.dispatchEvent(new Event("scroll"));
                } else {
                    window.scrollTo(0, 480);
                }
                const stickyTop = toolbar.getBoundingClientRect().top;
                return {
                    headerOffset: headerRect.top - appHeaderRect.bottom,
                    toolbarGap: toolbarRect.top - headerRect.bottom,
                    stickyTop,
                };
            }"""
        )

        assert series_geometry is not None
        assert intervention_geometry is not None
        assert abs(intervention_geometry["headerOffset"] - series_geometry["headerOffset"]) <= 2
        assert abs(intervention_geometry["toolbarGap"] - series_geometry["toolbarGap"]) <= 2
        assert abs(intervention_geometry["stickyTop"] - series_geometry["stickyTop"]) <= 2

    def test_intervention_history_wrapper_allows_filter_panels_to_escape_table_bounds(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        intervention = InterventionPage(authed_page, seeded_server)
        intervention.goto()
        intervention.history_tab.click()
        intervention.history_panel.wait_for(state="visible", timeout=5000)

        wrap_style = authed_page.locator(".downloads-table-wrap").first.evaluate(
            """
            node => {
              const style = window.getComputedStyle(node);
              return {
                overflowX: style.overflowX,
                overflowY: style.overflowY,
                position: style.position,
              };
            }
            """
        )

        assert wrap_style == {
            "overflowX": "visible",
            "overflowY": "visible",
            "position": "relative",
        }

    def test_intervention_history_details_toggle_tracks_the_visible_row(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        intervention = InterventionPage(authed_page, seeded_server)
        intervention.goto()
        intervention.history_tab.click()
        intervention.history_panel.wait_for(state="visible", timeout=5000)

        toggle = intervention.first_history_details_toggle
        chevron = toggle.locator("svg")
        detail_rows = intervention.history_panel.locator(
            "[data-testid='intervention-history-detail-content']"
        )

        assert toggle.get_attribute("aria-expanded") == "false"
        assert "rotate-180" not in (chevron.get_attribute("class") or "")
        assert detail_rows.count() == 0

        toggle.click()
        wait_for_htmx(authed_page)
        intervention.first_history_detail.wait_for(state="visible", timeout=5000)
        assert toggle.get_attribute("aria-expanded") == "true"
        assert "rotate-180" in (chevron.get_attribute("class") or "")
        assert detail_rows.count() == 1

        toggle.click()
        authed_page.wait_for_function(
            "() => !document.querySelector('[data-testid=intervention-history-detail-content]')"
        )
        assert toggle.get_attribute("aria-expanded") == "false"
        assert "rotate-180" not in (chevron.get_attribute("class") or "")

        toggle.click()
        wait_for_htmx(authed_page)
        intervention.first_history_detail.wait_for(state="visible", timeout=5000)
        assert toggle.get_attribute("aria-expanded") == "true"
        assert detail_rows.count() == 1

    def test_intervention_queue_table_keeps_actions_reachable_on_narrow_viewport(
        self,
        authed_page,
        seeded_server: str,  # type: ignore[no-untyped-def]
    ) -> None:
        authed_page.set_viewport_size({"width": 900, "height": 900})

        intervention = InterventionPage(authed_page, seeded_server)
        intervention.goto()

        geometry = authed_page.evaluate(
            """() => {
                const wrap = document.querySelector("[data-testid='intervention-queue-table']").closest(".series-mission-control-table-wrap");
                const blockButton = document.querySelector("[data-testid^='intervention-blocklist-']");
                if (!wrap || !blockButton) {
                    return null;
                }
                wrap.scrollLeft = wrap.scrollWidth;
                const wrapRect = wrap.getBoundingClientRect();
                const buttonRect = blockButton.getBoundingClientRect();
                return {
                    clientWidth: wrap.clientWidth,
                    scrollWidth: wrap.scrollWidth,
                    scrollLeft: wrap.scrollLeft,
                    buttonRight: buttonRect.right,
                    wrapRight: wrapRect.right,
                };
            }"""
        )

        assert geometry is not None
        assert geometry["scrollWidth"] > geometry["clientWidth"]
        assert geometry["scrollLeft"] > 0
        assert geometry["buttonRight"] <= geometry["wrapRight"] + 2
