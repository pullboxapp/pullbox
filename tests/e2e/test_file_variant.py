"""File cover selection is independent of metadata and requires a current review."""

from playwright.sync_api import expect


async def _seed_variant() -> None:
    from pullbox.database import get_session_factory
    from pullbox.models import Issue, IssueCoverListing
    from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
    from pullbox.services.variant_registry import synchronize

    async with get_session_factory().begin() as db:
        issue = await db.get(Issue, 1)
        attrs = dict(
            identity_namespace="gcd", verification_state="verified", evidence_kind="user_selection"
        )
        link = IssueExternalIdentity(issue_id=1, external_id="9000", **attrs)
        db.add_all(
            [link, SeriesExternalIdentity(series_id=issue.series_id, external_id="2000", **attrs)]
        )
        await db.flush()
        db.add(
            IssueCoverListing(
                identity_id=link.id,
                source="gcd_local",
                listing_key="9001",
                external_id="9001",
                name="Cover B - Alex Ross",
                category="other",
            )
        )
        await synchronize(db, [1])


def test_file_variant_choice_survives_reload_and_rejects_an_old_tab(authed_page, seeded_server):
    seeded_server.run_on_server(_seed_variant())
    page = authed_page
    page.goto(f"{seeded_server}/issues/1")
    trigger = page.get_by_test_id("file-cover-trigger")
    save = page.get_by_role("button", name="Save cover", exact=True)
    expect(trigger).to_be_visible()
    expect(trigger).to_contain_text("Unidentified")
    expect(save).to_be_disabled()
    older = page.context.new_page()
    try:
        older.goto(page.url)
        expect(older.get_by_test_id("file-cover-trigger")).to_be_visible()
        trigger.focus()
        trigger.press("Enter")
        expect(page.get_by_role("option", name="Identify automatically")).to_have_count(0)
        page.get_by_role("option", name="Cover B - Alex Ross").click()
        save.click()
        expect(page.get_by_test_id("file-cover-status")).to_contain_text("Manually selected")
        older.get_by_test_id("file-cover-trigger").click()
        older.get_by_role("option", name="Cover A", exact=True).click()
        older.get_by_role("button", name="Save cover", exact=True).click()
        expect(older.get_by_test_id("file-cover-error")).to_contain_text("Reload")
        page.set_viewport_size({"width": 375, "height": 760})
        page.reload()
        expect(trigger).to_contain_text("Cover B - Alex Ross")
        expect(save).to_be_disabled()
        trigger.click()
        page.get_by_role("option", name="Unidentified", exact=True).click()
        save.click()
        expect(page.get_by_test_id("file-cover-status")).to_contain_text("Unidentified")
        page.reload()
        expect(trigger).to_contain_text("Unidentified")
        assert page.get_by_test_id("file-cover").evaluate("el => el.scrollWidth <= el.clientWidth")
    finally:
        older.close()
