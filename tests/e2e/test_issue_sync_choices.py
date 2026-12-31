"""Resolve only real differences in the regular Issue editor."""

import re

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Issue
from pullbox.schemas.metadata_credits import MetadataCredit
from pullbox.services.metadata_credits import read_issue_credits, write_issue_credits
from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _run_async_blocking
from tests.e2e.test_issue_credit_editor import add_credit, expect_credits
from tests.e2e.test_issue_credit_editor import credit_issue as credit_issue
from tests.integration.metadata_identity.test_issue_tag_editor import source

pytestmark = pytest.mark.e2e

INSTRUCTIONS = (
    "Select what to keep for the following fields. "
    "You must resolve these conflicts before making any additional metadata changes."
)


def test_review_embedded_provider_id_before_editing(authed_page, seeded_server, credit_issue):
    page = authed_page
    path, plan = credit_issue
    iid = plan.target.binding.metadata.issues[0].local_id
    url = f"**/api/v1/issues/{iid}/"
    before = path.read_bytes()
    linked = False
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    review = {"namespace": "gcd", "entity": "issue", "embedded": "670231", "parent": "229870"}
    page.route(
        url + "metadata-links",
        lambda route: route.fulfill(
            json={
                "current": {"issue_number_text": "50-X", "series_title": "Example"},
                "sources": []
                if linked
                else [
                    {"source": "gcd_api_v2", "series_external_id": "229870", "label": "GCD API"},
                    {"source": "gcd_local", "series_external_id": "229870", "label": "GCD Local"},
                ],
                "identities": [],
                "origins": [],
                "can_refresh": True,
            }
        ),
    )
    page.route(
        url + "metadata-links/candidates",
        lambda route: route.fulfill(
            json={
                "status": "ok",
                "data": {
                    "results": [
                        {
                            "issue_number_text": "50-X",
                            "external_id": "2862935",
                            "series_external_id": "229870",
                            "identity_namespace": "gcd",
                            "source": "gcd_local",
                        }
                    ],
                    "total": 1,
                },
            }
        ),
    )

    page.route(
        url + "metadata-links/preview",
        lambda route: route.fulfill(
            json={
                "current": {"issue_number_text": "50-X", "series_title": "Example"},
                "candidate": {
                    "issue_number_text": "50-X",
                    "external_id": "2862935",
                    "identity_namespace": "gcd",
                },
                "source_revision": 1,
                "review": {
                    "event_id": 1,
                    "fingerprint": "a" * 64,
                    "review_revision": 1,
                    "external_id": "2862935",
                },
            }
        ),
    )

    def confirm(route):
        nonlocal linked
        linked = True
        route.fulfill(json={"event_id": 2, "replayed": False})

    page.route(url + "metadata-links/confirm", confirm)

    def preview(route):
        correct = route.request.post_data_json.get("correct_provider_id")
        route.fulfill(
            json={
                "file_id": 1,
                "file_name": "example.cbz",
                "ready": bool(correct),
                "unchanged": not correct,
                "editor_changed": bool(correct),
                "editor_fields": [],
                "editor_file_revision": "a" * 64,
                "conflicts": [],
                "review_key": "b" * 64,
                "changes": [
                    {
                        "document": "MetronInfo.xml",
                        "field": "GCD issue ID",
                        "before": "670231",
                        "after": "2862935",
                    }
                ]
                if correct
                else [],
                "provider_ids": [
                    dict(review, linked="2862935" if linked else None, correctable=linked)
                ],
            }
        )

    page.route(url + "metadata-editor/preview", preview)
    page.goto(f"{seeded_server}/issues/{iid}")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_role("button", name="Review provider IDs").click()
    expect(dialog.get_by_text("670231", exact=False).first).to_be_visible()
    with page.expect_request("**/metadata-links/candidates") as request:
        dialog.get_by_role("button", name="Compare GCD issues").click()
    assert request.value.post_data_json["source"] == "gcd_local"
    expect(page.get_by_test_id("issue-link-results")).to_contain_text("2862935")
    page.get_by_role("button", name="Review issue 50-X").click()
    page.get_by_role("button", name="Link this issue").click()
    expect(dialog).to_be_visible()
    assert linked
    dialog.get_by_role("button", name="Review provider IDs").click()
    dialog.get_by_role("button", name="Preview ID correction").click()
    expect(dialog.get_by_text("Proposed: 2862935")).to_be_visible()
    expect(dialog.get_by_role("button", name="Correct provider ID")).to_be_enabled()
    assert_no_axe_violations(
        page, name="issue-id-review", include=['[aria-labelledby="issue-editor-title"]']
    )
    dialog.get_by_role("button", name="Back", exact=True).click()
    dialog.get_by_role("button", name="Close", exact=True).click()
    assert before == path.read_bytes()
    assert not errors


def test_unlinked_id_removal_requires_a_fresh_confirmation(
    authed_page, seeded_server, credit_issue
):
    page = authed_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    path, plan = credit_issue
    iid = plan.target.binding.metadata.issues[0].local_id
    _run_async_blocking(
        source(
            get_session_factory(),
            plan,
            path,
            "",
            "",
            extra_ids='<ID source="Grand Comics Database">4000</ID>',
        )
    )
    original = path.read_bytes()
    page.goto(f"{seeded_server}/issues/{iid}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_role("button", name="Review provider IDs").click()
    preview = dialog.get_by_role("button", name="Preview ID removal")
    preview.click()
    confirm = dialog.get_by_role("checkbox", name="Remove GCD issue ID 4000 from MetronInfo.xml")
    remove = dialog.get_by_role("button", name="Remove provider ID", exact=True)
    expect(remove).to_be_disabled()
    expect(dialog.get_by_text("Current: 4000", exact=True)).to_be_visible()
    confirm.check()
    expect(remove).to_be_enabled()
    dialog.get_by_role("button", name="Back", exact=True).click()
    preview.click()
    expect(confirm).not_to_be_checked()
    expect(remove).to_be_disabled()
    assert_no_axe_violations(
        page, name="issue-id-removal", include=['[aria-labelledby="issue-editor-title"]']
    )
    dialog.get_by_role("button", name="Close", exact=True).click()
    assert path.read_bytes() == original
    assert not errors


def test_credit_removal_warning_and_optional_combine(authed_page, seeded_server, credit_issue):
    page = authed_page
    path, plan = credit_issue
    iid = plan.target.binding.metadata.issues[0].local_id
    factory = get_session_factory()

    async def replace(credits):
        async with factory.begin() as session:
            original = (await read_issue_credits(session, [iid])).get(iid, ())
            await write_issue_credits(session, {iid: credits})
        return original

    _run_async_blocking(
        source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra=(
                "<Penciller>Jason Felix</Penciller><CoverArtist>Jason Felix</CoverArtist>"
                "<Editor>Sandy King</Editor>"
            ),
        )
    )
    before = path.read_bytes()
    old = _run_async_blocking(replace((MetadataCredit(name="Jason Felix", role="artist, cover"),)))
    try:
        page.goto(f"{seeded_server}/issues/{iid}")
        page.get_by_role("button", name="Edit metadata", exact=True).click()
        dialog = page.get_by_role("dialog", name="Edit issue metadata")
        combine = dialog.get_by_role("radio", name=re.compile(r"^Combine \(suggested\)"))
        expect(combine).to_be_visible()
        expect(combine).not_to_be_checked()
        expect(dialog.get_by_role("button", name="Preview file changes")).to_be_disabled()
        warning = dialog.get_by_text("This would remove creator credits:", exact=False)
        expect(warning).not_to_be_visible()
        dialog.get_by_role("radio", name=re.compile("^Library")).check()
        expect(warning).to_contain_text("Sandy King (editor)")
        expect(warning).to_contain_text("Jason Felix (penciller)")
        assert_no_axe_violations(
            page, name="credit-removal-warning", include=['[aria-labelledby="issue-editor-title"]']
        )
        dialog.get_by_role("radio", name=re.compile("^ComicInfo.xml")).check()
        expect(warning).to_contain_text("Jason Felix (artist)")
        expect(warning).not_to_contain_text("Sandy King")
        combine.check()
        expect(warning).not_to_be_visible()
        expect_credits(
            dialog, ("Jason Felix", "artist, cover, penciller"), ("Sandy King", "editor")
        )
        dialog.get_by_role("radio", name=re.compile("^Library")).check()
        dialog.get_by_role("button", name="Save changes").click()
        expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
        expect(warning).to_contain_text("Sandy King (editor)")
        assert path.read_bytes() == before
    finally:
        _run_async_blocking(replace(old))


def test_verified_additions_show_name_and_role_without_manual_conflict(
    authed_page, seeded_server, credit_issue
):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    _run_async_blocking(source(get_session_factory(), plan, path, "", ""))
    page = authed_page

    def preview(route):
        response = route.fetch()
        additions = ["Drew Gill (designer)", "Rob Liefeld (penciller)"]
        route.fulfill(response=response, json={**response.json(), "credit_additions": additions})

    page.route("**/metadata-editor/preview", preview)
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    card = dialog.get_by_role("group", name=re.compile("^Resolve metadata differences"))
    expect(card.get_by_role("heading", name="Auto reconciled")).to_be_visible()
    expect(card.get_by_role("listitem")).to_have_text(
        ["Creator credits from the library: Drew Gill (designer); Rob Liefeld (penciller)."]
    )
    expect(card.get_by_role("radio")).to_have_count(0)
    add_credit(page, dialog, "Different", "Writer")
    expect(card).to_have_count(0)


@pytest.mark.parametrize("roles", [True, False], ids=["overlapping-roles", "different-genres"])
def test_gap_fills_and_explicit_combine(authed_page, seeded_server, credit_issue, roles):
    page = authed_page
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    factory = get_session_factory()

    async def replace(credits):
        async with factory.begin() as session:
            old = (await read_issue_credits(session, [issue])).get(issue, ())
            await write_issue_credits(session, {issue: credits})
        return old

    _run_async_blocking(
        source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra="<PageCount>33</PageCount><Summary>File summary</Summary><Letterer>Chris</Letterer>"
            + ("" if roles else "<Genre>Thriller</Genre>"),
            mi_extra=""
            if roles
            else "<PageCount>33</PageCount><Genres><Genre>Historical</Genre></Genres>",
        )
    )
    previous = _run_async_blocking(
        replace((MetadataCredit(name="Chris", role="designer"),) if roles else ())
    )
    original = path.read_bytes(), path.stat().st_mtime_ns
    try:
        page.goto(f"{seeded_server}/issues/{issue}")
        edit = page.get_by_role("button", name="Edit metadata", exact=True)
        edit.click()
        dialog = page.get_by_role("dialog", name="Edit issue metadata")
        heading = dialog.get_by_text("Resolve metadata differences (1)", exact=True)
        card = dialog.get_by_role("group", name="Resolve metadata differences (1)", exact=True)
        expect(card).to_be_visible()
        expect(card).to_have_class(re.compile(r"\bborder-pb-warning\b"))
        expect(card.locator(":scope > legend")).to_have_class(re.compile(r"\btext-pb-warning\b"))
        expect(card.locator("summary")).to_have_count(0)
        expect(card.get_by_role("heading", name="Auto reconciled")).to_be_visible()
        fills = ["Summary from ComicInfo.xml"]
        if not roles:
            fills.append("Creator credits from ComicInfo.xml")
        expect(card.get_by_role("listitem")).to_have_text(fills)
        expect(card.get_by_text(INSTRUCTIONS, exact=True)).to_be_visible()
        content = card.inner_text()
        assert (
            content.index("Auto reconciled") < content.index(fills[0]) < content.index(INSTRUCTIONS)
        )
        field = "Creator credits" if roles else "Genres"
        status = dialog.locator("footer").get_by_role("status")
        expect(status).to_have_text(f"The following fields require resolution: {field}.")
        assert_no_axe_violations(
            page, name="issue-sync-card", include=['[aria-labelledby="issue-editor-title"]']
        )
        expect(dialog.get_by_role("button", name="Advanced fields")).to_have_count(0)
        more = dialog.get_by_role("button", name="Additional file fields", exact=True)
        expect(more).to_have_attribute("aria-expanded", "false")
        more.click()
        additional = dialog.locator("#issue-additional-file-fields")
        expect(additional.get_by_text("Library: Not set", exact=True)).to_have_count(0)
        expect(additional.get_by_text("Saved source: None", exact=True).first).to_be_visible()
        expect(heading).to_be_visible()
        expect(dialog.get_by_label("Reference URL 1", exact=True)).to_be_visible()
        expect(additional.get_by_role("button", name="Value source for")).to_have_count(0)
        expect(dialog.get_by_role("button", name="Value source for Creator credits")).to_have_count(
            0
        )
        expect(dialog.get_by_role("button", name="All fields", exact=True)).to_have_count(0)
        expect(dialog.get_by_label("New Catalog page count", exact=True)).to_have_value("")
        expect(dialog.get_by_label("New Summary", exact=True)).to_have_value("File summary")
        more.click()
        expect(dialog.get_by_label("New Summary", exact=True)).to_have_value("File summary")
        expect_credits(dialog, ("Chris", "designer" if roles else "letterer"))
        dialog.get_by_role("button", name="Close", exact=True).click()
        expect(dialog).to_be_hidden()
        edit.click()
        combine = dialog.get_by_role("radio", name=re.compile("^Combine"))
        expect(combine).to_have_count(1)
        expect(combine).not_to_be_checked()
        save = dialog.get_by_role("button", name="Save changes", exact=True)
        expect(save).to_be_disabled()
        dialog.get_by_role("button", name="Keep changes in library only").click()
        expect(dialog.get_by_label("New Summary", exact=True)).to_have_value("")
        dialog.get_by_role("button", name="Review comic file").click()
        expect(dialog.get_by_label("New Summary", exact=True)).to_have_value("File summary")
        expect(combine).not_to_be_checked()
        combine.check()
        expect(status).not_to_contain_text("require resolution")
        control = dialog.get_by_label(f"New {field}", exact=True)
        if roles:
            expect_credits(dialog, ("Chris", "designer, letterer"))
        else:
            for name in ("Thriller", "Historical"):
                expect(
                    dialog.get_by_role("button", name=f"Remove {name}", exact=True)
                ).to_be_visible()
        expect(combine).to_be_checked()
        expect(save).to_be_enabled()
        if roles:
            add_credit(page, dialog, "Alex", "Writer")
        else:
            control.click()
            page.get_by_role("option", name="Noir", exact=True).click()
        expect(combine).not_to_be_checked()
        combine.check()
        with page.expect_response("**/metadata-editor/preview") as preview:
            dialog.get_by_role("button", name="Save changes").click()
        payload = preview.value.request.post_data_json
        assert payload["edits"]["description"]["selection"]["source"] == "ComicInfo.xml"
        assert "page_count" not in payload["edits"]
        if not roles:
            assert payload["edits"]["credits"]["selection"]["source"] == "ComicInfo.xml"
            assert payload["edits"]["genres"]["value"] == "Thriller\nHistorical"
        expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
        assert (path.read_bytes(), path.stat().st_mtime_ns) == original
    finally:
        _run_async_blocking(replace(previous))


def test_duplicate_characters_fill_but_locations_need_a_choice(
    authed_page, seeded_server, credit_issue
):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    locations = "Cheyenne Mountain, Colorado, Denver, Colorado"
    _run_async_blocking(
        source(
            get_session_factory(),
            plan,
            path,
            "",
            "",
            ci_extra=f"<Characters>Emiko, Usama, Usama</Characters><Locations>{locations}</Locations>",
        )
    )
    before = path.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text("Characters from ComicInfo.xml", exact=True)).to_be_visible()
    expect(dialog.get_by_text(re.compile(locations))).to_be_visible()
    expect(dialog.locator("footer").get_by_role("status")).to_contain_text("resolution: Locations")
    cleanup = dialog.get_by_role("radio", name=re.compile("^Cleaned-up Locations"))
    save = dialog.get_by_role("button", name=re.compile("^(Preview file changes|Save changes)$"))
    expect(cleanup).not_to_be_checked()
    expect(save).to_be_disabled()
    cleanup.check()
    expect(save).to_be_enabled()
    with page.expect_response("**/metadata-editor/preview") as preview:
        save.click()
    body = preview.value.request.post_data_json
    assert body["file_revision"]
    assert body["edits"]["characters"]["selection"]["source"] == "ComicInfo.xml"
    assert body["edits"]["characters"]["value"] == "Emiko\nUsama"
    assert body["edits"]["locations"]["value"] == "Cheyenne Mountain\nColorado\nDenver"
    expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    assert path.read_bytes() == before


def test_cleaned_summary_is_an_explicit_paired_edit(authed_page, seeded_server, credit_issue):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    _run_async_blocking(
        source(
            get_session_factory(),
            plan,
            path,
            "",
            "",
            ci_extra="<Summary>MINISERIES FINALEThe ending.</Summary>",
            mi_extra="<Summary>The ending.</Summary><Notes>Existing note.</Notes>",
        )
    )
    before = path.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    cleanup = dialog.get_by_role("radio", name=re.compile("^Cleaned-up Summary"))
    save = dialog.get_by_role("button", name=re.compile("^(Preview file changes|Save changes)$"))
    summary = dialog.get_by_label("New Summary", exact=True)
    notes = dialog.get_by_label("New Notes", exact=True)
    expect(cleanup).to_be_visible()
    expect(cleanup).not_to_be_checked()
    expect(dialog.get_by_text("Optional Summary cleanup", exact=True)).to_be_visible()
    expect(dialog.locator("footer")).not_to_contain_text("resolution: Summary")
    expect(save).to_be_enabled()
    expect(dialog.get_by_text("Notes after cleanup", exact=True)).to_be_visible()
    cleanup.check()
    expect(summary).to_have_value("The ending.")
    expect(notes).to_have_value("Existing note.\n\nMINISERIES FINALE")
    dialog.get_by_role("button", name="Undo Summary value change").click()
    expect(notes).to_have_value("")
    expect(save).to_be_enabled()
    cleanup.check()
    dialog.locator('input[name="resolve-issue.description"][value="ComicInfo.xml"]').check()
    expect(notes).to_have_value("")
    cleanup.check()
    dialog.get_by_role("button", name="Compare Summary sources", exact=True).click()
    dialog.get_by_role("menuitem", name="ComicInfo.xml: MINISERIES FINALEThe ending.").click()
    expect(notes).to_have_value("")
    cleanup.check()
    notes.fill("My note.")
    expect(cleanup).to_be_disabled()
    dialog.locator('input[name="resolve-issue.description"][value="ComicInfo.xml"]').check()
    expect(notes).to_have_value("My note.")
    dialog.get_by_role("button", name="Undo Notes value change").click()
    cleanup.check()
    with page.expect_response("**/metadata-editor/preview") as preview:
        save.click()
    body = preview.value.request.post_data_json
    assert body["file_revision"]
    assert body["edits"]["description"]["selection"]["source"] == "MetronInfo.xml"
    assert body["edits"]["notes"]["value"] == "Existing note.\n\nMINISERIES FINALE"
    expect(
        dialog.get_by_text("Summary: Library, ComicInfo.xml and MetronInfo.xml", exact=True)
    ).to_be_visible()
    expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    assert path.read_bytes() == before


def test_cleaned_summary_preserves_the_saved_source_when_only_notes_change(
    authed_page, seeded_server, credit_issue
):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    factory = get_session_factory()
    body = "The ending."
    covers = "Cover A - Alex RayCover B - Jo King"

    async def set_summary(text):
        async with factory.begin() as session:
            row = await session.get(Issue, issue)
            previous, row.description = row.description, text
            return previous

    _run_async_blocking(
        source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Summary>{body}{covers}</Summary>",
            mi_extra=f"<Summary>{body}</Summary><Notes>My note.</Notes>",
        )
    )
    before = path.read_bytes()
    previous = _run_async_blocking(set_summary(body))
    try:
        page = authed_page
        page.goto(f"{seeded_server}/issues/{issue}")
        page.get_by_role("button", name="Edit metadata", exact=True).click()
        dialog = page.get_by_role("dialog", name="Edit issue metadata")
        cleanup = dialog.get_by_role("radio", name=re.compile("^Cleaned-up Summary"))
        expect(cleanup).to_be_visible()
        expect(cleanup).not_to_be_checked()
        expect(
            dialog.get_by_role("radio", name="Library, MetronInfo.xml The ending.")
        ).to_be_visible()
        cleanup.check()
        notes = dialog.get_by_label("New Notes", exact=True)
        expect(notes).to_have_value("My note.\n\n" + covers)
        dialog.get_by_role("button", name="Undo Notes value change").click()
        expect(cleanup).not_to_be_checked()
        cleanup.check()
        with page.expect_response("**/metadata-editor/preview") as preview:
            dialog.get_by_role(
                "button", name=re.compile("^(Preview file changes|Save changes)$")
            ).click()
        edits = preview.value.request.post_data_json["edits"]
        assert edits["description"] == {"source": "library", "protect": False}
        assert edits["notes"]["value"] == "My note.\n\n" + covers
        expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
        assert path.read_bytes() == before
    finally:
        _run_async_blocking(set_summary(previous))


def test_summary_paragraphs_are_suggested_only_for_the_untouched_file_draft(
    authed_page, seeded_server, credit_issue
):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    factory = get_session_factory()
    flat, rich = "His power.NEXT", "His power.\n\nNEXT"

    async def set_summary(text):
        async with factory.begin() as session:
            row = await session.get(Issue, issue)
            previous, row.description = row.description, text
            return previous

    _run_async_blocking(
        source(
            factory,
            plan,
            path,
            "",
            "",
            ci_extra=f"<Summary>{flat}</Summary>",
            mi_extra=f"<Summary>{rich}</Summary>",
        )
    )
    original = path.read_bytes()
    previous = _run_async_blocking(set_summary(flat))
    try:
        page = authed_page
        page.goto(f"{seeded_server}/issues/{issue}")
        page.get_by_role("button", name="Edit metadata", exact=True).click()
        dialog = page.get_by_role("dialog", name="Edit issue metadata")
        field = dialog.get_by_label("New Summary", exact=True)
        expect(dialog.get_by_text("Summary from MetronInfo.xml", exact=True)).to_be_visible()
        expect(field).to_have_value(rich)
        dialog.get_by_role("button", name="Keep changes in library only").click()
        expect(field).to_have_value(flat)
        field.fill("My own summary.")
        dialog.get_by_role("button", name="Review comic file").click()
        expect(field).to_have_value("My own summary.")
        assert path.read_bytes() == original
    finally:
        _run_async_blocking(set_summary(previous))


@pytest.fixture
def rating_issue(seeded_server, credit_issue, request):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    saved, left, right = getattr(request, "param", ("Teen Plus", "Mature 17+", "Unknown"))

    async def set_rating(value):
        async with get_session_factory().begin() as session:
            item = await session.get(Issue, issue)
            previous, item.content_rating = item.content_rating, value
            return previous

    seeded_server.run_on_server(
        source(
            get_session_factory(),
            plan,
            path,
            "",
            "",
            ci_extra=f"<AgeRating>{left}</AgeRating>",
            mi_extra=f"<AgeRating>{right}</AgeRating>",
        )
    )
    previous = seeded_server.run_on_server(set_rating(saved))
    try:
        yield path, issue
    finally:
        seeded_server.run_on_server(set_rating(previous))


@pytest.mark.parametrize("rating_issue", [("Rated T+ / Teen Plus", "Teen", "Teen")], indirect=True)
def test_rating_groups_keep_signed_sources_and_preview_both_files(
    authed_page, seeded_server, rating_issue
):
    path, issue = rating_issue
    original = path.read_bytes()
    page = authed_page
    page.route(
        f"**/issues/{issue}/metadata-editor/sources",
        lambda route: route.fulfill(
            json={
                "can_fetch": False,
                "sources": [
                    {
                        "source": "gcd_local",
                        "label": "GCD Local",
                        "values": {"content_rating": "Rated Teen+"},
                        "proofs": {"content_rating": "b" * 64},
                    }
                ],
            }
        ),
    )
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    group = dialog.get_by_role("group", name="Resolve metadata differences").get_by_role(
        "group", name="Content rating"
    )
    expect(group.get_by_text("GCD Local", exact=False)).to_be_visible()
    expect(group.get_by_role("radio")).to_have_count(2)
    expect(group.locator("input:checked")).to_have_count(0)
    plus = group.get_by_role("radio", name=re.compile(r"^Teen Plus .*Library.*GCD Local"))
    teen = group.get_by_role("radio", name=re.compile(r"^Teen .*ComicInfo.xml.*MetronInfo.xml"))
    expect(plus).to_be_visible()
    teen.check()
    expect(group.get_by_text("ComicInfo.xml: Teen", exact=True)).to_be_visible()
    expect(group.get_by_text("MetronInfo.xml: Teen", exact=True)).to_be_visible()
    plus.check()
    expect(group.get_by_text("ComicInfo.xml: Remove Teen", exact=True)).to_be_visible()
    expect(group.get_by_text("MetronInfo.xml: Teen Plus", exact=True)).to_be_visible()
    expect(group.get_by_role("radio", checked=True)).to_have_count(1)
    with page.expect_request("**/metadata-editor/preview") as request:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert request.value.post_data_json["edits"]["content_rating"] == {
        "source": "library",
        "protect": False,
    }
    dialog.get_by_role("button", name="Back", exact=True).click()
    expect(plus).to_be_checked()
    dialog.get_by_role("button", name="Compare Content rating sources").click()
    dialog.get_by_role("menuitem", name="MetronInfo.xml: Teen", exact=True).click()
    expect(teen).to_be_checked()
    with page.expect_request("**/metadata-editor/preview") as request:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    edit = request.value.post_data_json["edits"]["content_rating"]
    assert edit["value"] == "Teen" and edit["selection"]["source"] == "MetronInfo.xml"
    assert edit["selection"]["proof"]
    expect(dialog.get_by_text("ComicInfo.xml: Teen", exact=True)).to_be_visible()
    expect(dialog.get_by_text("MetronInfo.xml: Teen", exact=True)).to_be_visible()
    assert original == path.read_bytes()


@pytest.mark.parametrize(
    ("rating_issue", "choices"),
    [
        (
            ("Rated Teen+", "Teen", "Teen Plus"),
            [r"Teen Plus Library.*MetronInfo.xml", "Teen ComicInfo.xml"],
        ),
        ((None, "Teen", "Teen Plus"), ["Teen ComicInfo.xml", "Teen Plus MetronInfo.xml"]),
        (
            ("Teen Plus", "Adults Only 18+", "Adult"),
            ["Teen Plus Library", r"Adults Only ComicInfo.xml.*MetronInfo.xml"],
        ),
    ],
    indirect=["rating_issue"],
)
def test_rating_groups_distinguish_thresholds_without_defaulting_to_a_source(
    authed_page, seeded_server, rating_issue, choices
):
    path, issue = rating_issue
    original = path.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    group = dialog.get_by_role("group", name="Resolve metadata differences").get_by_role(
        "group", name="Content rating"
    )
    expect(group.get_by_role("radio")).to_have_count(len(choices))
    for label in choices:
        expect(group.get_by_role("radio", name=re.compile("^" + label))).not_to_be_checked()
    if "Adults Only" in choices[-1]:
        group.get_by_role("radio", name=re.compile("^Adults Only")).check()
        dialog.get_by_role("button", name="Save changes", exact=True).click()
        expect(dialog.get_by_role("button", name="Confirm adult ratings and apply")).to_be_enabled()
        expect(dialog.get_by_text("ComicInfo.xml: Adults Only 18+", exact=True)).to_be_visible()
        expect(dialog.get_by_text("MetronInfo.xml: Adult", exact=True)).to_be_visible()
    assert original == path.read_bytes()


def test_single_rating_conflict_requires_explicit_removal(authed_page, seeded_server, rating_issue):
    path, issue = rating_issue
    original = path.read_bytes()
    page = authed_page
    writes = []

    def write(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=409, json={"detail": "Stopped after confirming"})

    page.route("**/metadata-editor/write", write)
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    rating = dialog.get_by_label("New Content rating", exact=True)
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    library = dialog.get_by_role("radio", name=re.compile("^Teen Plus Library"))
    expect(library).to_be_visible()
    expect(dialog.get_by_text("Age classification", exact=True)).to_have_count(0)
    expect(dialog.get_by_text("File rating", exact=True)).to_have_count(0)
    expect(dialog.get_by_role("button", name="Preview file changes")).to_be_disabled()
    dialog.get_by_role("radio", name=re.compile(r"^Mature ComicInfo.xml.*Mature 17\+")).check()
    expect(rating).to_have_value("Mature")
    library.check()
    expect(rating).to_have_value("Teen Plus")
    save.click()
    confirm = dialog.get_by_role("button", name="Confirm rating removal and apply")
    expect(confirm).to_be_enabled()
    expect(dialog.get_by_text("ComicInfo.xml: Not set", exact=True)).to_be_visible()
    expect(dialog.get_by_text("MetronInfo.xml: Teen Plus", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Back", exact=True).click()
    assert not writes
    save.click()
    with page.expect_request("**/metadata-editor/write"):
        confirm.click()
    assert writes[0]["confirmed_rating"] == "Remove ComicInfo rating"
    assert writes[0]["edits"] == {"content_rating": {"source": "library", "protect": False}}
    assert original == path.read_bytes()


def test_unclassified_rating_is_a_file_suggestion_not_a_library_only_edit(
    authed_page, seeded_server, credit_issue
):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    _run_async_blocking(
        source(get_session_factory(), plan, path, "", "", ci_extra="<AgeRating>MA15+</AgeRating>")
    )
    original = path.read_bytes(), path.stat().st_mtime_ns
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text("Content rating from ComicInfo.xml", exact=True)).to_be_visible()
    rating = dialog.get_by_label("New Content rating", exact=True)
    expect(rating).to_have_value("MA15+")
    dialog.get_by_role("button", name="Keep changes in library only").click()
    expect(rating).to_have_value("")
    dialog.get_by_role("button", name="Review comic file").click()
    expect(rating).to_have_value("MA15+")
    with page.expect_response("**/metadata-editor/preview") as preview:
        dialog.get_by_role("button", name="Save changes").click()
    payload = preview.value.request.post_data_json
    assert payload["edits"]["content_rating"]["selection"]["source"] == "ComicInfo.xml"
    assert "classification" not in payload["edits"]["content_rating"]
    assert "age_rating" not in payload["edits"]
    expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    assert (path.read_bytes(), path.stat().st_mtime_ns) == original


@pytest.mark.parametrize(
    ("repair", "message"),
    [
        ("summary_note", "Library Summary kept; on-sale citation preserved in Notes."),
        ("mature_rating", "Mature 17+ from ComicInfo.xml; Mature in MetronInfo.xml."),
    ],
)
def test_verified_repair_is_explained_only_for_file_sync(
    authed_page, seeded_server, credit_issue, repair, message
):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    # A separate XML conflict makes the library-only alternative available.
    _run_async_blocking(
        source(
            get_session_factory(),
            plan,
            path,
            "",
            "",
            ci_extra="<Genre>Thriller</Genre>",
            mi_extra="<Genres><Genre>Historical</Genre></Genres>",
        )
    )
    page = authed_page

    def preview(route):
        response = route.fetch()
        route.fulfill(response=response, json={**response.json(), "verified_repair": repair})

    page.route("**/metadata-editor/preview", preview)
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text(message, exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Keep changes in library only").click()
    expect(dialog.get_by_text(message, exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="Review comic file").click()
    expect(dialog.get_by_text(message, exact=True)).to_be_visible()


@pytest.mark.parametrize("fill", [True, False], ids=["automatic-only", "no-differences"])
def test_reconciliation_card_visibility(authed_page, seeded_server, credit_issue, fill):
    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    _run_async_blocking(
        source(
            get_session_factory(),
            plan,
            path,
            "",
            "",
            ci_extra="<PageCount>33</PageCount>"
            + ("<Summary>File summary</Summary>" if fill else ""),
        )
    )
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_role("button", name="Additional file fields")).to_be_visible()
    card = dialog.get_by_role("group", name=re.compile("^Resolve metadata differences"))
    if fill:
        expect(card).to_be_visible()
        expect(card.get_by_role("listitem")).to_have_text(["Summary from ComicInfo.xml"])
        expect(card.get_by_text(INSTRUCTIONS)).to_have_count(0)
    else:
        expect(card).to_have_count(0)
    expect(dialog.get_by_text("Filling automatically:", exact=False)).to_have_count(0)
    expect(dialog.locator("footer")).not_to_contain_text("require resolution")
