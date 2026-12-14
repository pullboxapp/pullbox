"""The issue editor is available without a conflict and uses the standard modal."""

from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


@pytest.mark.parametrize("width", [390, 1280])
def test_review_both_comicinfo_copies_before_editing(authed_page, seeded_server, width):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 800})
    errors, previews, writes = [], [], []
    page.on("pageerror", lambda error: errors.append(error.stack or str(error)))
    copies = {
        "digest": "d" * 64,
        "nested_path": "pages/ComicInfo.xml",
        "additions": ["Summary", "Writer"],
        "conflicts": [
            {"field": "Publisher", "root": "Marvel", "nested": "Marvel Entertainment"},
            {"field": "PageCount", "root": "383", "nested": "382"},
        ],
    }

    def preview(route):
        body = route.request.post_data_json
        previews.append(body)
        data = dict(
            file_id=1,
            file_name="Issue.cbz",
            changes=[],
            review_key="a" * 64,
            unchanged=False,
            editor_fields=[],
            conflicts=[],
        )
        if "comicinfo_merge" in body:
            data.update(ready=True, editor_file_revision="b" * 64, editor_changed=True)
        else:
            data.update(ready=False, comicinfo_copies=copies)
        route.fulfill(json=data)

    def write(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=202, json={"job_id": "copies", "state": "QUEUED"})

    page.route("**/issues/1/metadata-editor/preview", preview)
    page.route("**/issues/1/metadata-editor/write", write)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    compare = dialog.get_by_role("group", name="Compare ComicInfo.xml copies")
    expect(compare).to_be_visible()
    expect(compare.get_by_text("pages/ComicInfo.xml", exact=False)).to_be_visible()
    expect(compare.get_by_text("Summary, Writer", exact=False)).to_be_visible()
    proceed = dialog.get_by_role("button", name="Continue to editor")
    compare.get_by_role("radio", name="Root Marvel", exact=True).check()
    expect(proceed).to_be_disabled()
    compare.get_by_role("radio", name="Root 383", exact=True).check()
    proceed.click()
    dialog.get_by_role("button", name="Compare copies again").click()
    expect(compare.get_by_role("radio", name="Root Marvel", exact=True)).to_be_checked()
    compare.get_by_role("radio", name="Nested 382", exact=True).check()
    proceed.click()
    expect(dialog.get_by_label("New Title", exact=True)).to_be_editable()
    dialog.get_by_role("button", name="Preview file changes").click()
    expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    expect(
        dialog.get_by_text("One ComicInfo.xml will replace both copies.", exact=False)
    ).to_be_visible()
    assert not writes
    assert len(previews) == 4
    assert previews[1]["comicinfo_merge"]["choices"]["PageCount"] == "root"
    for body in previews[2:]:
        assert body["comicinfo_merge"] == dict(
            digest="d" * 64, choices={"Publisher": "root", "PageCount": "nested"}
        )
    assert previews[-1]["file_revision"] == "b" * 64
    assert previews[-1]["sync_file"]
    with page.expect_response("**/issues/1/metadata-editor/write"):
        dialog.get_by_role("button", name="Apply selected changes").click()
    assert len(writes) == 1
    assert writes[0]["comicinfo_merge"] == previews[-1]["comicinfo_merge"]
    assert not errors, "\n".join(errors)


def test_compare_writer_lists_requires_explicit_choice_and_allows_manual_edits(
    authed_page, seeded_server
):
    page = authed_page
    errors, previews, writes = [], [], []
    page.on("pageerror", lambda error: errors.append(error.stack or str(error)))
    page.set_viewport_size({"width": 390, "height": 800})

    def preview(route):
        body = route.request.post_data_json
        previews.append(body)
        data = dict(
            file_id=1,
            file_name="Issue.cbz",
            changes=[],
            review_key="a" * 64,
            unchanged=False,
            editor_fields=[],
            conflicts=[],
            ready=False,
        )
        if "comicinfo_merge" not in body:
            data["comicinfo_copies"] = dict(
                digest="c" * 64,
                nested_path=None,
                additions=[],
                conflicts=[
                    dict(
                        field="Writer",
                        first="Alex, Sam",
                        second="Sam, Lee",
                        combine="Alex, Sam, Lee",
                    )
                ],
            )
        else:
            data.update(
                ready=True,
                editor_file_revision="b" * 64,
                editor_changed=True,
                editor_direct_save=False,
            )
        route.fulfill(json=data)

    page.route("**/issues/1/metadata-editor/preview", preview)

    def reject_write(route):
        writes.append(route.request)
        route.abort()

    page.route("**/issues/1/metadata-editor/write", reject_write)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    compare = dialog.get_by_role("group", name="Compare writer credits")
    expect(compare).to_be_visible()
    expect(compare.get_by_role("radio", name="First list Alex, Sam")).to_be_visible()
    expect(compare.get_by_role("radio", name="Second list Sam, Lee")).to_be_visible()
    proceed = dialog.get_by_role("button", name="Continue to editor")
    expect(proceed).to_be_disabled()
    combine = compare.get_by_role("radio", name="Combine Alex, Sam, Lee")
    combine.check()
    proceed.click()
    dialog.get_by_role("button", name="Compare writers again").click()
    expect(combine).to_be_checked()
    proceed.click()
    dialog.get_by_label("New Creator credits", exact=True).fill("Alex | Writer\nLee | Writer")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(
        dialog.get_by_text("One Writer field will replace both lists.", exact=False)
    ).to_be_visible()
    expect(dialog.get_by_text("The nested copy will be removed", exact=False)).to_have_count(0)
    expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    assert previews[-1]["comicinfo_merge"] == dict(digest="c" * 64, choices={"Writer": "combine"})
    assert previews[-1]["edits"]["credits"]["value"] == "Alex | Writer\nLee | Writer"
    assert not writes
    assert not errors, "\n".join(errors)


def test_additional_fields_share_one_editor_and_keep_drafts_until_discard(
    authed_page, seeded_server
):
    page = authed_page
    errors, advanced, writes = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    basic = {
        "file_id": 1,
        "file_name": "Issue.cbz",
        "file_page_count": 37,
        "ready": True,
        "unchanged": False,
        "review_key": "a" * 64,
        "changes": [],
    }

    def preview(route):
        advanced.append(route.request.post_data_json)
        route.fulfill(
            json={
                **basic,
                "review_key": "b" * 64,
                "editor_changed": bool(advanced[-1]["edits"]),
                "editor_fields": [
                    {
                        "key": "issue.scan_information",
                        "label": "Scan information",
                        "input_type": "textarea",
                        "current": "Original",
                        "options": [{"source": "library", "value": "Original"}],
                        "differs": True,
                        "editable": True,
                    }
                ],
            }
        )

    def write(route):
        writes.append(route.request.post_data_json)
        route.abort()

    page.route("**/issues/1/file-metadata/preview", lambda route: route.fulfill(json=basic))
    page.route("**/issues/1/metadata-editor/preview", preview)
    page.route("**/issues/1/*/write", write)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    library = page.get_by_role("dialog", name="Edit issue metadata")
    expect(library.get_by_text("File page count: 37", exact=True)).to_be_visible()
    expect(library.get_by_label("New Catalog page count", exact=True)).to_be_editable()
    expect(library.get_by_label("New File page count", exact=True)).to_have_count(0)
    expect(library.get_by_role("group", name="Save to")).to_have_count(0)
    expect(library.get_by_role("button", name="Review file fields")).to_have_count(0)
    expect(library.get_by_role("button", name="Additional file fields")).to_be_enabled()
    expect(page.get_by_role("button", name="Write file metadata")).to_have_count(0)
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = library
    expect(dialog.get_by_role("button", name="Additional file fields", exact=True)).to_be_visible()
    toggle = dialog.get_by_role("button", name="Additional file fields", exact=True)
    write_both = dialog.get_by_role("button", name="Preview file changes")
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(write_both).to_be_enabled()
    expect(dialog.get_by_role("button", name="All fields")).to_be_hidden()
    assert len(advanced) == 1
    toggle.click()
    expect(toggle).to_have_attribute("aria-expanded", "true")
    notes = dialog.get_by_label("New Scan information", exact=True)
    notes.fill("Only on explicit approval")
    dialog.get_by_label("New Notes", exact=True).fill("Same editor")
    toggle.click()
    expect(dialog.get_by_role("button", name="Keep changes in library only")).to_be_hidden()
    expect(dialog.get_by_text("Scan information is pending", exact=False)).to_be_visible()
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    toggle.click()
    expect(notes).to_have_value("Only on explicit approval")
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_enabled()
    assert advanced[-1] == {
        "library_revision": advanced[0]["library_revision"],
        "edits": {
            "scan_information": {
                "source": "custom",
                "value": "Only on explicit approval",
                "protect": False,
            },
            "notes": {"source": "custom", "value": "Same editor", "protect": False},
        },
    }
    dialog.get_by_role("button", name="Back", exact=True).click()
    expect(notes).to_have_value("Only on explicit approval")
    expect(dialog.get_by_label("New Notes", exact=True)).to_have_value("Same editor")
    dialog.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("button", name="Discard changes").click()
    trigger.click()
    expect(dialog.get_by_role("button", name="Additional file fields", exact=True)).to_be_visible()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(write_both).to_be_enabled()
    assert not writes and not errors


@pytest.mark.parametrize("accepted", [False, True], ids=["not-recorded", "queued"])
def test_lost_issue_edit_response_checks_the_exact_job(
    authed_page, seeded_server, accepted, tmp_path
):
    page = authed_page
    writes, previews, checks = [], [], []
    job_url = "**/api/v1/issues/1/file-metadata/job"
    page.route(job_url, lambda route: route.fulfill(json={"job": None}))

    def check(route):
        assert route.request.method == "GET"
        checks.append(route.request.url.partition("editor_request_id=")[2])
        if len(checks) == 1:
            route.fulfill(status=503, body="")
        else:
            result = {"id": "receipt-job", "state": "QUEUED", "message": "Queued", "percent": 0}
            route.fulfill(json={"job": result if accepted else None})

    def preview(route):
        previews.append(route.request.post_data_json)
        route.fulfill(
            json={
                "file_name": "Issue.cbz",
                "review_key": "a" * 64,
                "ready": True,
                "changes": [],
                "editor_changed": bool(previews[-1].get("edits")),
                "editor_fields": [
                    {
                        "key": "issue.title",
                        "label": "Title",
                        "input_type": "text",
                        "editable": True,
                        "current": "Original",
                        "differs": True,
                        "options": [{"source": "library", "value": "Original"}],
                    }
                ],
            }
        )

    def write(route):
        writes.append(route.request.post_data_json)
        route.abort()

    page.route(job_url + "?*", check)
    page.route("**/metadata-editor/preview", preview)
    page.route("**/metadata-editor/write", write)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_label("New Title", exact=True).fill("Revised title")
    dialog.get_by_role("button", name="Save changes").click()
    apply = dialog.get_by_role("button", name="Apply selected changes")
    apply.click()
    check_button = dialog.get_by_role("button", name="Check this edit")
    expect(check_button).to_be_focused()
    expect(apply).to_be_hidden()
    if not accepted:
        dialog.screenshot(path=tmp_path / "issue-edit-receipt.png")
    assert_no_axe_violations(
        page, name="issue-editor-lost-receipt", include=['[aria-labelledby="file-metadata-title"]']
    )
    check_button.click()
    expect(dialog.get_by_role("alert")).to_contain_text("Could not check")
    expect(dialog.get_by_role("button", name="Review changes again")).to_be_hidden()
    check_button.click()
    if accepted:
        expect(dialog.get_by_role("status").filter(has_text="Queued")).to_be_visible()
        expect(dialog.get_by_text("Library and comic file saved.")).to_be_hidden()
    else:
        expect(dialog.get_by_text("No job is recorded for this edit yet.")).to_be_visible()
        dialog.get_by_role("button", name="Review changes again").click()
        expect(apply).to_be_enabled()
        assert previews[-1]["edits"] == {
            "title": {"source": "custom", "value": "Revised title", "protect": False}
        }
    assert len(writes) == 1
    assert len(writes[0]["request_id"]) == 32 and set(checks) == {writes[0]["request_id"]}


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
def test_editor_select_preview_apply_and_validation_retention(
    authed_page, seeded_server, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 740})
    job = {"job": None}
    page.route("**/api/v1/issues/1/file-metadata/job", lambda route: route.fulfill(json=job))
    page.route("**/api/v1/issues/1/file-metadata/job?*", lambda route: route.fulfill(json=job))
    writes = []
    previews = []
    fields = [
        {
            "key": "xml.Pages",
            "label": "ComicInfo page annotations",
            "current": "2 page entries",
            "editable": False,
            "differs": False,
        },
        {
            "key": "issue.web_links",
            "label": "Reference links",
            "editable": True,
            "input_type": "links",
            "xml_conflict_key": "xml.Web",
            "options": [],
            "link_draft": [{"url": "https://publisher.example/edition", "primary": True}],
            "differs": False,
        },
        {
            "key": "issue.upc",
            "label": "UPC",
            "editable": True,
            "input_type": "text",
            "xml_conflict_key": "xml.UPC",
            "options": [{"source": "MetronInfo.xml", "value": "036000291452-00311"}],
            "differs": False,
        },
        {
            "key": "issue.gtin",
            "label": "ComicInfo barcode (GTIN)",
            "editable": True,
            "input_type": "text",
            "xml_conflict_key": "xml.GTIN",
            "options": [],
            "differs": False,
        },
        {
            "key": "issue.prices",
            "label": "Cover prices",
            "editable": True,
            "input_type": "prices",
            "xml_conflict_key": "xml.Prices",
            "price_draft": [{"country": "US", "amount": "2.00"}, {"country": "CA", "amount": "0"}],
            "options": [{"source": "MetronInfo.xml", "value": "US 2.00\nCA 0"}],
            "differs": False,
        },
        {
            "key": "issue.story_titles",
            "label": "Story titles",
            "input_type": "textarea",
            "editable": True,
            "xml_conflict_key": "xml.Stories",
            "options": [{"source": "MetronInfo.xml", "value": "Opening, Part I\nBackup story"}],
            "differs": False,
        },
        {
            "key": "issue.universes",
            "label": "Universes",
            "editable": True,
            "input_type": "universes",
            "xml_conflict_key": "xml.Universes",
            "universe_draft": [
                {"name": "Earth", "designation": "616"},
                {"name": "Earth", "designation": "1610"},
            ],
            "options": [
                {
                    "source": "MetronInfo.xml",
                    "value": "Earth (616)\nEarth (1610)",
                    "rows": [
                        dict(name="Earth", designation="616"),
                        dict(name="Earth", designation="1610"),
                    ],
                }
            ],
            "differs": False,
        },
        {
            "key": "issue.series_groups",
            "label": "Series groups",
            "editable": True,
            "input_type": "textarea",
            "xml_conflict_key": "xml.SeriesGroup",
            "options": [{"source": "ComicInfo.xml", "value": "Gotham\nClassics"}],
            "differs": False,
        },
        {
            "key": "issue.manga",
            "label": "Manga",
            "editable": True,
            "input_type": "text",
            "xml_conflict_key": "xml.Manga",
            "options": [{"source": "ComicInfo.xml", "value": "Yes"}],
            "allowed_values": ["Unknown", "No", "Yes", "YesAndRightToLeft"],
            "differs": False,
        },
        {
            "key": "issue.community_rating",
            "label": "Community rating",
            "xml_conflict_key": "xml.CommunityRating",
            "current": "",
            "editable": True,
            "input_type": "text",
            "options": [{"source": "MetronInfo.xml", "value": "4.5"}],
            "reason": "MetronInfo records 12 votes for this average.",
            "differs": False,
        },
        {
            "key": "issue.notes",
            "label": "Notes",
            "xml_conflict_key": "xml.Notes",
            "current": "",
            "editable": True,
            "input_type": "textarea",
            "options": [{"source": "ComicInfo.xml", "value": "Scan note"}],
            "differs": False,
        },
        {
            "key": "issue.title",
            "label": "Title",
            "current": "Original",
            "proposed": "Original",
            "editable": True,
            "input_type": "text",
            "options": [{"source": "library", "value": "Original"}],
            "overridden": False,
            "differs": False,
            "selected": False,
            "origin": "metron_api",
            "current_source_label": "Metron",
        },
        {
            "key": "issue.description",
            "label": "Summary",
            "current": "Keep this",
            "proposed": "Keep this",
            "editable": True,
            "input_type": "textarea",
            "options": [{"source": "library", "value": "Keep this"}],
            "overridden": True,
            "differs": False,
            "selected": False,
            "origin": "Manual correction",
        },
        {
            "key": "issue.age_rating",
            "label": "Age rating",
            "current": "Everyone",
            "editable": True,
            "input_type": "text",
            "options": [
                {"source": "library", "value": "Everyone"},
                {"source": "ComicInfo.xml", "value": "PG", "selectable": False},
            ],
            "allowed_values": ["Unknown", "Everyone", "Teen"],
            "differs": False,
        },
        {
            "key": "issue.tags",
            "xml_conflict_key": "xml.Tags",
            "label": "Tags",
            "current": "",
            "editable": True,
            "input_type": "textarea",
            "options": [
                {"source": "library", "value": ""},
                {"source": "ComicInfo.xml", "value": "City\nNight"},
                {"source": "MetronInfo.xml", "value": "City\nNight"},
            ],
            "differs": False,
        },
        {
            "key": "series.title",
            "label": "Series title",
            "current": "Batman",
            "proposed": "Batman",
            "editable": False,
            "reason": "Series-wide field is protected.",
            "options": [],
            "differs": False,
            "selected": False,
        },
        {
            "key": "issue.imprint",
            "xml_conflict_key": "xml.Imprint",
            "label": "Imprint",
            "current": "",
            "editable": True,
            "input_type": "text",
            "options": [
                {"source": "library", "value": ""},
                {"source": "ComicInfo.xml", "value": "Harbor Books"},
                {"source": "MetronInfo.xml", "value": "Harbor Books"},
            ],
            "differs": False,
            "selected": False,
        },
        {
            "key": "issue.story_arcs",
            "label": "Embedded story arcs",
            "editable": True,
            "input_type": "arcs",
            "xml_conflict_key": "xml.StoryArc",
            "current": "",
            "arc_draft": [{"name": "Old arc", "position": 2}, {"name": "Keep", "position": 5}],
            "options": [{"source": "library", "value": ""}],
            "differs": False,
        },
    ]

    def preview(route):
        body = route.request.post_data_json
        previews.append(body)
        edits = body.get("edits", {})
        if edits.get("title", {}).get("value") == "Rejected":
            route.fulfill(status=409, json={"detail": "The file changed. Preview again."})
            return
        route.fulfill(
            json={
                "file_id": 1,
                "file_name": "Batman 001.cbz",
                "review_key": "a" * 64,
                "ready": True,
                "unchanged": False,
                "conflicts": [],
                "documents": ["ComicInfo.xml", "MetronInfo.xml"],
                "editor_fields": fields,
                "editor_changed": bool(edits),
                "changes": [
                    {
                        "document": "ComicInfo.xml",
                        "field": "Title",
                        "before": "Original",
                        "after": edits.get("title", {}).get("value", "Original"),
                    }
                ]
                if edits
                else [],
            }
        )

    def write(route):
        writes.append(route.request.post_data_json)
        job["job"] = {
            "id": "editor-test",
            "state": "RUNNING",
            "percent": 42,
            "message": "Verifying preserved comic pages",
            "error": None,
        }
        route.fulfill(status=202, json={"job_id": "editor-test", "state": "RUNNING"})

    def library(route):
        response = route.fetch()
        data = response.json()
        data["values"].update(
            title="Original",
            description="Keep this",
            web_links="https://publisher.example/edition (primary)",
            story_arcs="Old arc (position 2)\nKeep (position 5)",
        )
        data["structured"] = {
            row["key"].split(".")[1]: row[key]
            for row in fields
            for key in ("link_draft", "arc_draft")
            if key in row
        }
        data["source_labels"]["title"] = "Metron"
        data["protected_fields"] = ["description"]
        route.fulfill(response=response, json=data)

    page.route("**/api/v1/issues/1/metadata-editor/library", library)
    page.route("**/api/v1/issues/1/metadata-editor/preview", preview)
    page.route("**/api/v1/issues/1/metadata-editor/write", write)
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/issues/1")
    page.evaluate("theme => applyTheme(theme)", theme)
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    trigger.click()
    expect(page.get_by_role("button", name="Additional file fields", exact=True)).to_be_visible()
    page.get_by_role("button", name="Additional file fields", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata", exact=True)
    expect(dialog).to_be_visible()
    expect(dialog.get_by_role("group", name="ComicInfo page annotations")).to_have_count(0)
    expect(dialog.get_by_role("button", name="Select all eligible")).to_have_count(0)
    expect(dialog.get_by_role("group", name="Title", exact=True)).to_have_count(1)
    expect(dialog.get_by_label("New Summary", exact=True)).to_be_disabled()
    expect(dialog.get_by_text("Saved source: Metron", exact=True)).to_be_visible()
    expect(dialog.get_by_text("metron_api", exact=True)).not_to_be_visible()
    assert not writes
    dialog.get_by_label("New Title", exact=True).fill("Rejected")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("file changed")
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Rejected")
    dialog.get_by_label("New Title", exact=True).fill("My corrected title")
    expect(
        dialog.get_by_text("ComicInfo.xml: PG (no exact equivalent)", exact=True)
    ).to_be_visible()
    dialog.get_by_role("button", name="New File rating", exact=True).click()
    page.get_by_role("option", name="Teen", exact=True).click()
    dialog.get_by_role("button", name="New Manga", exact=True).click()
    page.get_by_role("option", name="Yes (right to left)", exact=True).click(timeout=4000)

    def copy(label, document):
        dialog.get_by_role("button", name=f"Compare {label} sources", exact=True).click()
        dialog.get_by_role("menuitem", name=document + ":", exact=False).click()

    copy("Tags", "ComicInfo.xml")
    tags = dialog.get_by_label("New Tags", exact=True)
    expect(tags).to_have_value("City\nNight")
    tags.fill("City\nHarbor")
    copy("Series groups", "ComicInfo.xml")
    groups = dialog.get_by_label("New Series groups", exact=True)
    expect(groups).to_have_value("Gotham\nClassics")
    groups.fill("Classics\nGotham & Beyond")
    expect(dialog.get_by_role("button", name="Use Metron ISBN", exact=True)).to_have_count(0)
    dialog.get_by_role("button", name="Use Metron UPC", exact=True).click()
    expect(dialog.get_by_label("Primary link 1", exact=True)).to_be_checked()
    dialog.get_by_role("button", name="Add link entry", exact=True).click()
    dialog.get_by_label("Reference URL 2", exact=True).fill("https://writer.example/interview")
    dialog.get_by_label("Primary link 2", exact=True).check()
    expect(dialog.get_by_label("Primary link 1", exact=True)).not_to_be_checked()
    dialog.get_by_role("button", name="Move link 2 up", exact=True).click()
    expect(dialog.get_by_label("Primary link 1", exact=True)).to_be_checked()
    copy("Cover prices", "MetronInfo.xml")
    prices = dialog.get_by_label("New Cover prices", exact=True)
    expect(prices).to_have_value("US 2.00\nCA 0")
    prices.fill("CA 0\nUS 4.990\nGB 0.123456789012345678")
    copy("Story titles", "MetronInfo.xml")
    stories = dialog.get_by_label("New Story titles", exact=True)
    expect(stories).to_have_value("Opening, Part I\nBackup story")
    stories.fill("Backup story\nCorrected opening")
    copy("Universes", "MetronInfo.xml")
    expect(dialog.get_by_label("Universe designation 1", exact=True)).to_have_value("616")
    dialog.get_by_role("button", name="Move universe 2 up", exact=True).click()
    expect(dialog.get_by_label("Universe designation 1", exact=True)).to_have_value("1610")
    dialog.get_by_role("button", name="Remove universe 2", exact=True).click()
    dialog.get_by_role("button", name="Add universe entry", exact=True).click()
    dialog.get_by_label("Universe name 2", exact=True).fill("Elsewhere, too")
    expect(dialog.get_by_text("MetronInfo records 12 votes for this average.")).to_be_visible()
    score = dialog.get_by_label("New Community rating", exact=True)
    expect(score).to_have_attribute("inputmode", "decimal")
    score.fill("0")
    copy("Notes", "ComicInfo.xml")
    copy("Imprint", "MetronInfo.xml")
    imprint = dialog.get_by_label("New Imprint", exact=True)
    expect(imprint).to_have_value("Harbor Books")
    imprint.fill("Harbor Noir")
    expect(dialog.get_by_label("Arc name 1", exact=True)).to_have_value("Old arc")
    dialog.get_by_role("button", name="Remove arc 1", exact=True).click()
    expect(dialog.get_by_label("Arc name 1", exact=True)).to_have_value("Keep")
    dialog.get_by_label("Arc position 1", exact=True).fill("6")
    dialog.get_by_role("button", name="Add arc entry").click()
    assert_no_axe_violations(
        page, name=f"additional-fields-{theme}", include=['[aria-labelledby="issue-editor-title"]']
    )
    before_invalid = len(previews)
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("Each arc needs a name")
    assert len(previews) == before_invalid
    expect(dialog.get_by_label("Arc position 1", exact=True)).to_have_value("6")
    dialog.get_by_label("Arc name 2", exact=True).fill("New | Arc")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("button", name="Apply selected changes", exact=True)).to_be_enabled()
    selected = {
        "web_links": {
            "source": "custom",
            "value": [
                {"url": "https://writer.example/interview", "primary": True},
                {"url": "https://publisher.example/edition", "primary": False},
            ],
        },
        "gtin": {"source": "upc"},
        "prices": {
            "source": "custom",
            "value": "CA 0\nUS 4.990\nGB 0.123456789012345678",
            "protect": False,
        },
        "story_titles": {"source": "custom", "value": "Backup story\nCorrected opening"},
        "universes": {
            "source": "custom",
            "value": [
                {"name": "Earth", "designation": "1610"},
                {"name": "Elsewhere, too", "designation": None},
            ],
        },
        "series_groups": {"source": "custom", "value": "Classics\nGotham & Beyond"},
        "manga": {"source": "custom", "value": "YesAndRightToLeft"},
        "community_rating": {"source": "custom", "value": "0"},
        "notes": {"source": "custom", "value": "Scan note"},
        "title": {"source": "custom", "value": "My corrected title"},
        "age_rating": {"source": "custom", "value": "Teen"},
        "tags": {"source": "custom", "value": "City\nHarbor"},
        "imprint": {"source": "custom", "value": "Harbor Noir"},
        "story_arcs": {
            "source": "custom",
            "value": [{"name": "Keep", "position": 6}, {"name": "New | Arc", "position": None}],
        },
    }
    for key in selected.keys() - {"gtin"}:
        selected[key]["protect"] = False
    assert previews[-1] == {"edits": selected, "library_revision": previews[0]["library_revision"]}
    assert_no_axe_violations(
        page, name=f"issue-editor-{theme}", include=['[aria-labelledby="issue-editor-title"]']
    )
    bounds = dialog.bounding_box()
    assert bounds and bounds["y"] >= 0 and bounds["y"] + bounds["height"] <= 740
    page.screenshot(
        path=str(Path(__file__).resolve().parents[2] / f"test-results/issue-editor/{theme}.png")
    )
    dialog.get_by_role("button", name="Apply selected changes", exact=True).click()
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "42")
    assert len(writes) == 1 and len(writes[0].pop("request_id")) == 32
    assert writes == [
        {
            "edits": selected,
            "library_revision": previews[0]["library_revision"],
            "review_key": "a" * 64,
        }
    ]
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(trigger).to_be_focused()
    assert not errors
