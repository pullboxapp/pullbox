"""File cover selection is independent of metadata and requires a current review."""

import pytest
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
        for external, name, printing in [
            ("9001", "Cover B - Alex Ross", "2nd Printing"),
            ("9002", "Cover C - Third Printing", "3rd Printing"),
            ("9003", "Classics Edition", None),
        ]:
            db.add(
                IssueCoverListing(
                    identity_id=link.id,
                    source="gcd_local",
                    listing_key=external,
                    external_id=external,
                    name=name,
                    category="reprint",
                    printing=printing,
                )
            )
        await synchronize(db, [1])


@pytest.fixture(scope="module", autouse=True)
def variant_catalog(seeded_server):
    seeded_server.run_on_server(_seed_variant())


def test_file_variant_choice_survives_reload_and_rejects_an_old_tab(authed_page, seeded_server):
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
        expect(
            page.get_by_role("option", name="Cover C - Third Printing (GCD)", exact=True)
        ).to_be_visible()
        expect(
            page.get_by_role("option", name="Classics Edition (Reprint, GCD)", exact=True)
        ).to_be_visible()
        page.get_by_role("option", name="Cover B - Alex Ross (Printing 2, GCD)", exact=True).click()
        save.click()
        expect(page.get_by_test_id("file-cover-status")).to_contain_text("Manually selected")
        older.get_by_test_id("file-cover-trigger").click()
        older.get_by_role("option", name="Cover A", exact=True).click()
        older.get_by_role("button", name="Save cover", exact=True).click()
        expect(older.get_by_test_id("file-cover-error")).to_contain_text("Reload")
        page.set_viewport_size({"width": 375, "height": 760})
        page.reload()
        expect(trigger).to_contain_text("Cover B - Alex Ross (Printing 2, GCD)")
        expect(save).to_be_disabled()
        trigger.click()
        page.get_by_role("option", name="Unidentified", exact=True).click()
        save.click()
        expect(page.get_by_test_id("file-cover-status")).to_contain_text("Unidentified")
        expect(trigger).not_to_contain_text("Printing")
        page.reload()
        expect(trigger).to_contain_text("Unidentified")
        assert page.get_by_test_id("file-cover").evaluate("el => el.scrollWidth <= el.clientWidth")
    finally:
        older.close()


def test_additional_copy_registration_is_not_available(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/1")
    expect(page.get_by_test_id("file-cover-trigger")).to_be_visible()
    status = page.evaluate("""async () => {
        const response = await fetch('/api/v1/issues/1/copies', {
            method: 'POST',
            headers: {'Content-Type': 'application/json', 'X-CSRF-Token': readCsrfTokenFromBody()},
            body: JSON.stringify({primary_id: 1, file_path: '/unused.cbz'})
        });
        return response.status;
    }""")
    assert status == 404
    expect(page.get_by_role("button", name="Add digital copy", include_hidden=True)).to_have_count(
        0
    )
    expect(
        page.get_by_role("button", name="Link copy", exact=True, include_hidden=True)
    ).to_have_count(0)


def test_extra_copy_has_its_own_cover_and_read_only_reader(authed_page, seeded_server, monkeypatch):
    from zipfile import ZipFile

    from pullbox.services import digital_copies
    from tests.e2e.conftest import seeded_library_dir
    from tests.unit.test_library_artwork import jpeg

    monkeypatch.setattr(digital_copies, "REGISTRATION_ENABLED", True)
    path = seeded_library_dir() / "01-batman" / "Second printing.cbz"
    with ZipFile(path, "w") as archive:
        archive.writestr("page1.jpg", jpeg())
        archive.writestr("page2.jpg", jpeg())
    original = path.read_bytes()
    page = authed_page
    writes = []
    page.on(
        "request",
        lambda req: (
            writes.append(req.url) if "/reader/" in req.url and req.method != "GET" else None
        ),
    )
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Add digital copy").click()
    page.get_by_test_id("file-browser-file-entry").filter(has_text=path.name).click()
    page.get_by_role("button", name="Link copy", exact=True).click()
    copy = page.get_by_test_id("digital-copy")
    expect(copy).to_contain_text(path.name)
    trigger = copy.locator("[data-dropdown-select-trigger]")
    expect(trigger).to_contain_text("Unidentified")
    trigger.click()
    page.get_by_role("option", name="Cover B - Alex Ross").click()
    copy.get_by_role("button", name="Save cover").click()
    expect(copy.get_by_role("status")).to_contain_text("Manually selected")
    page.reload()
    expect(trigger).to_contain_text("Cover B - Alex Ross")
    expect(page.get_by_test_id("file-cover-trigger")).to_contain_text("Unidentified")
    copy.get_by_role("button", name="Read copy").click()
    expect(page.get_by_test_id("comic-reader-page")).to_be_visible()
    expect(page.get_by_test_id("comic-reader-next-issue")).to_be_hidden()
    page.get_by_test_id("comic-reader-next").click()
    expect(page.get_by_test_id("comic-reader-page-status")).to_contain_text("2 of 2")
    page.get_by_test_id("comic-reader-close").click()
    assert not writes
    page.set_viewport_size({"width": 375, "height": 760})
    assert copy.evaluate("el => el.scrollWidth <= el.clientWidth")
    copy.get_by_role("button", name="Unlink copy").click()
    copy.get_by_role("button", name="Confirm unlink").click()
    expect(copy).to_have_count(0)
    expect(page.get_by_test_id("file-cover-trigger")).to_be_visible()
    assert path.read_bytes() == original
