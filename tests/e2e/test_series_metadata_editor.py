"""Series corrections preserve drafts, require review, and never edit comic files."""

import re
from pathlib import Path

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


def _field(key, label, current, **kwargs):
    return {
        "key": f"series.{key}",
        "label": label,
        "current": current,
        "proposed": current,
        "editable": True,
        "input_type": "text",
        "overridden": False,
        "selected": False,
        "changed": False,
        "can_clear": True,
        "reason": "",
        "options": [],
        "sources": [{"token": "library", "label": "Library", "value": current}],
        **kwargs,
    }


@pytest.fixture
def editor_api(authed_page):
    page = authed_page
    fields = [
        _field("title", "Title", "Batman", can_clear=False, current_source_label="Metron"),
        _field(
            "sort_title",
            "Sort title",
            "Batman",
            overridden=True,
            can_clear=False,
            current_source_label="Custom",
        ),
        _field("description", "Description", "Keep this", input_type="textarea", overridden=True),
        _field("year_start", "Start year", "2016", input_type="number"),
        _field("year_end", "End year", "", input_type="number"),
        _field(
            "status",
            "Status",
            "continuing",
            input_type="select",
            can_clear=False,
            options=[
                {"value": "continuing", "label": "Continuing"},
                {"value": "ended", "label": "Ended"},
            ],
        ),
        _field(
            "issue_count",
            "Issue count",
            "3",
            editable=False,
            reason="Issue inventory is protected.",
        ),
        _field(
            "identities",
            "Provider IDs",
            "ComicVine 12345",
            editable=False,
            reason="Use Link provider to manage identities.",
        ),
    ]
    state = {"job": None, "library_saved": False, "targets": [], "retryable": False}
    calls = {
        "previews": [],
        "writes": [],
        "retries": [],
        "cancels": [],
        "state": state,
        "fields": fields,
    }

    def preview(route):
        body = route.request.post_data_json
        calls["previews"].append(body)
        edits = body["edits"]
        if edits.get("title", {}).get("value") == "Rejected":
            route.fulfill(status=409, json={"detail": "The series changed. Preview again."})
            return
        updated = []
        for field in fields:
            edit = edits.get(field["key"].removeprefix("series."))
            proposed = field["current"]
            if edit:
                proposed = "" if edit["action"] == "clear" else str(edit.get("value", proposed))
            sources = [
                source
                for source in field["sources"]
                if body["mode"] != "library_only"
                or source["token"] == "library"
                or "include_file_sources=true" in route.request.url
            ]
            updated.append(
                {
                    **field,
                    "selected": bool(edit),
                    "changed": bool(edit),
                    "proposed": proposed,
                    "sources": sources,
                }
            )
        route.fulfill(
            json={
                "series_id": 1,
                "mode": body["mode"],
                "editor_fields": updated,
                "editor_changed": bool(edits),
                "ready": bool(edits),
                "library_key": calls.get("library_key", "1" * 64),
                "destination_key": calls.get("destination_key", "2" * 64)
                if body["mode"] != "library_only"
                else None,
                "review_key": "a" * 64,
                "targets": []
                if body["mode"] == "library_only"
                else calls.get(
                    "targets",
                    [
                        {"directory": "Batman", "action": "create", "reason": "", "changes": []},
                        {
                            "directory": "Shared folder",
                            "action": "blocked",
                            "reason": "Contains another series.",
                            "changes": [],
                        },
                    ],
                ),
            }
        )

    def write(route):
        calls["writes"].append(route.request.post_data_json)
        state.update(
            {
                "job": {
                    "id": "series-editor-test",
                    "state": "RUNNING",
                    "percent": 42,
                    "message": "Library changes are saved. Updating series.json files.",
                    "error": None,
                },
                "library_saved": True,
            }
        )
        route.fulfill(
            status=202,
            json={"job_id": "series-editor-test", "state": "RUNNING", "library_saved": True},
        )

    def retry(route):
        calls["retries"].append(route.request.post_data_json)
        state.update(
            {
                "job": {
                    "id": "series-editor-retry",
                    "state": "RUNNING",
                    "percent": 10,
                    "message": "Library changes are saved. Updating series.json files.",
                    "error": None,
                },
                "retryable": False,
            }
        )
        route.fulfill(
            status=202,
            json={"job_id": "series-editor-retry", "state": "RUNNING", "library_saved": True},
        )

    def cancel(route):
        calls["cancels"].append(route.request.url)
        state["job"]["state"] = "CANCELLING"
        route.fulfill(json={})

    calls["comparisons"] = []

    def compare(route):
        method = route.request.method
        calls["comparisons"].append(method)
        remote = method == "POST"
        label = "Metron" if remote else "GCD Local"
        route.fulfill(
            json={
                "can_fetch": True,
                "sources": [
                    {
                        "source": "metron_api" if remote else "gcd_local",
                        "label": label,
                        "status": "ok",
                        "checked_at": "2026-12-10T00:00:00Z",
                        "values": {"title": label + " title"},
                    }
                ],
            }
        )

    page.route("**/api/v1/series/1/metadata-editor/sources", compare)
    page.route("**/api/v1/series/1/metadata-editor/preview*", preview)
    page.route("**/api/v1/series/1/metadata-editor/write", write)
    page.route("**/api/v1/series/1/metadata-editor/job", lambda route: route.fulfill(json=state))
    page.route("**/api/v1/series/1/metadata-editor/retry", retry)
    page.route("**/api/v1/utilities/jobs/*/cancel", cancel)
    return calls


def _open(page, base_url):
    page.goto(f"{base_url}/series/1")
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    trigger.click()
    dialog = page.get_by_role("dialog", name="Edit series metadata", exact=True)
    expect(dialog).to_be_visible()
    return dialog


def _source(page, dialog, label, choice):
    dialog.get_by_label(f"Update {label}", exact=True).check()
    dialog.get_by_role("button", name=f"Value source for {label}", exact=True).click()
    page.get_by_role("option", name=choice, exact=True).click()


@pytest.mark.parametrize("exit_action", ["Close", "Close editor", "Escape", "backdrop"])
def test_dirty_exit_confirms_but_clean_exit_does_not(
    authed_page, seeded_server, editor_api, exit_action
):
    page = authed_page
    dialog = _open(page, seeded_server)
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    title = dialog.get_by_label("New Title", exact=True)
    lock = dialog.get_by_role("button", name="Protect Title from refresh")
    prompt = page.get_by_role("alertdialog", name="Discard unsaved changes?")

    def leave():
        if exit_action == "Escape":
            page.keyboard.press("Escape")
        elif exit_action == "backdrop":
            page.mouse.click(1, 1)
        else:
            dialog.get_by_role("button", name=exit_action, exact=True).click()

    expect(title).to_have_value("Batman")
    leave()
    expect(dialog).to_be_hidden()
    expect(prompt).to_be_hidden()
    trigger.click()
    if exit_action != "Escape":
        title.fill("Temporary title")
    lock.click()
    leave()
    keep = prompt.get_by_role("button", name="Keep editing")
    expect(keep).to_be_focused()
    if exit_action == "Close":
        page.keyboard.press("Shift+Tab")
        expect(prompt.get_by_role("button", name="Discard changes")).to_be_focused()
        page.keyboard.press("Tab")
        expect(keep).to_be_focused()
        assert_no_axe_violations(
            page, name="series-discard-confirmation", include=['[role="alertdialog"]']
        )
    if exit_action == "Escape":
        page.keyboard.press("Escape")
    else:
        keep.click()
    expect(lock).to_have_attribute("aria-pressed", "true")
    expect(title).to_have_value("Batman" if exit_action == "Escape" else "Temporary title")
    leave()
    prompt.get_by_role("button", name="Discard changes").click()
    expect(trigger).to_be_focused()
    trigger.click()
    expect(title).to_have_value("Batman")
    expect(lock).to_have_attribute("aria-pressed", "false")
    title.fill("Another draft")
    dialog.get_by_role("button", name="Undo Title value change").click()
    leave()
    expect(trigger).to_be_focused()
    assert not editor_api["writes"]


def test_close_during_save_validation_cannot_write_behind_discard_prompt(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    dialog = _open(page, seeded_server)
    title = dialog.get_by_label("New Title", exact=True)
    title.fill("Draft under review")
    pending = []
    page.route("**/metadata-editor/preview", lambda route: pending.append(route))
    with page.expect_request("**/metadata-editor/preview"):
        dialog.get_by_role("button", name="Save changes").click()
    dialog.get_by_role("button", name="Close editor").click()
    page.get_by_role("alertdialog").get_by_role("button", name="Keep editing").click()
    pending[0].fulfill(
        json={
            "series_id": 1,
            "mode": "library_and_sidecars",
            "editor_fields": editor_api["fields"],
            "library_key": "1" * 64,
            "destination_key": "2" * 64,
            "review_key": "a" * 64,
            "editor_changed": True,
            "ready": True,
            "targets": [],
        }
    )
    expect(dialog.get_by_role("button", name="Save changes")).to_be_enabled()
    expect(title).to_have_value("Draft under review")
    assert not editor_api["writes"]


def test_direct_draft_and_large_viewport(authed_page, seeded_server, editor_api):
    page = authed_page
    page.set_viewport_size({"width": 1280, "height": 800})
    dialog = _open(page, seeded_server)
    title = dialog.get_by_label("New Title", exact=True)
    expect(title).to_have_value("Batman")
    for name in (
        "Value options",
        "Differences",
        "All fields",
        "Select all eligible",
        "Deselect all",
    ):
        expect(dialog.get_by_role("button", name=name, exact=True)).to_have_count(0)
    bounds = dialog.bounding_box()
    assert bounds["width"] >= 1000 and bounds["height"] >= 700
    apply = dialog.get_by_role("button", name="Save changes")
    title.fill("My title")
    expect(dialog.get_by_label("New Description", exact=True)).to_be_visible()
    expect(apply).to_be_enabled()
    assert editor_api["previews"][-1]["edits"] == {}
    title.fill("Batman")
    expect(apply).to_be_disabled()
    assert not editor_api["writes"]


def test_field_locks_are_reversible_and_do_not_discard_value_edits(
    authed_page, seeded_server, editor_api
):
    dialog = _open(authed_page, seeded_server)
    status = dialog.locator("footer").get_by_role("status")
    save = dialog.get_by_role("button", name="Save changes")
    title = dialog.get_by_label("New Title", exact=True)
    lock = dialog.get_by_role("button", name="Protect Title from refresh", exact=True)
    blank = dialog.get_by_role("button", name="Protect End year from refresh", exact=True)
    saved = dialog.get_by_role("button", name="Protect Sort title from refresh", exact=True)
    undo = dialog.get_by_role("button", name="Undo Title value change", exact=True)
    expect(undo).to_be_visible()
    expect(undo).to_be_disabled()
    value_box, lock_box = title.bounding_box(), lock.bounding_box()
    assert lock_box["x"] >= value_box["x"] + value_box["width"]
    assert undo.bounding_box()["x"] >= lock_box["x"] + lock_box["width"]
    assert abs(lock_box["y"] - value_box["y"]) < 2
    expect(lock).to_have_attribute("aria-pressed", "false")
    expect(saved).to_have_attribute("aria-pressed", "true")
    lock.press("Space")
    expect(lock).to_have_attribute("aria-pressed", "true")
    expect(lock).to_have_attribute("data-tip", "Locked: unlock to allow provider updates")
    title_row = dialog.get_by_role("group", name="Title", exact=True)
    expect(title_row).not_to_contain_text("Protect current value from refresh.")
    expect(title).to_be_disabled()
    expect(undo).to_be_disabled()
    expect(status).to_have_text("1 unsaved change")
    blank.click()
    expect(status).to_have_text("2 unsaved changes")
    lock.press("Enter")
    expect(lock).to_have_attribute("aria-pressed", "false")
    blank.click()
    saved.click()
    expect(saved).to_have_attribute("aria-pressed", "false")
    saved.click()
    expect(save).to_be_disabled()
    title.fill("")
    title.press_sequentially("My title")
    expect(lock).to_have_attribute("aria-pressed", "false")
    expect(title).to_be_editable()
    expect(lock).to_have_attribute("data-tip", "Unlocked: lock to keep this value on refresh")
    expect(title_row).not_to_contain_text("Save the value and allow provider updates.")
    expect(undo).to_be_enabled()
    expect(dialog.get_by_text("Library: Batman")).to_have_count(0)
    lock.click()
    expect(title).to_be_disabled()
    expect(title).to_have_value("My title")
    undo.click()
    expect(title).to_have_value("Batman")
    expect(title).to_be_disabled()
    expect(undo).to_be_disabled()
    expect(status).to_have_text("1 unsaved change")
    lock.click()
    expect(lock).to_have_attribute("aria-pressed", "false")
    expect(save).to_be_disabled()
    title.fill("My title")
    blank.click()
    expect(dialog.get_by_label("New End year")).to_have_value("")
    description = dialog.get_by_label("New Description")
    expect(description).to_be_disabled()
    dialog.get_by_role("button", name="Protect Description from refresh").click()
    description.fill("")
    expect(description).to_have_value("")
    expect(status).to_have_text("3 unsaved changes")
    save.click()
    expect(dialog.get_by_text("Library changes are saved.")).to_be_visible()
    assert editor_api["writes"][0]["edits"] == {
        "title": {"action": "set", "value": "My title", "protect_from_refresh": False},
        "year_end": {"action": "clear"},
        "description": {"action": "clear", "protect_from_refresh": False},
    }


def test_protecting_two_fields_takes_one_save(authed_page, seeded_server, editor_api):
    next(field for field in editor_api["fields"] if field["key"] == "series.sort_title")[
        "overridden"
    ] = False
    dialog = _open(authed_page, seeded_server)
    status = dialog.locator("footer").get_by_role("status")
    title = dialog.get_by_role("group", name="Title", exact=True)
    sort_title = dialog.get_by_role("group", name="Sort title", exact=True)
    save = dialog.get_by_role("button", name="Save changes")
    title.get_by_role("button", name="Protect Title from refresh", exact=True).click()
    expect(status).to_have_text("1 unsaved change")
    sort_title.get_by_role("button", name="Protect Sort title from refresh", exact=True).click()
    expect(status).to_have_text("2 unsaved changes")
    expect(dialog.get_by_role("button", name="Preview changes")).to_have_count(0)
    assert not editor_api["writes"]
    save.click()
    expect(dialog.get_by_text("Library changes are saved.")).to_be_visible()
    assert [body["edits"] for body in editor_api["writes"]] == [
        {"title": {"action": "library"}, "sort_title": {"action": "library"}}
    ]


def test_protect_keeps_original_title_draft_if_library_changes(
    authed_page, seeded_server, editor_api
):
    dialog = _open(authed_page, seeded_server)
    title = dialog.get_by_role("group", name="Title", exact=True)
    title.get_by_role("button", name="Protect Title from refresh", exact=True).click()
    editor_api["library_key"] = "3" * 64
    editor_api["fields"][0]["current"] = "Changed elsewhere"
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    save.click()
    dialog.get_by_role("button", name="Review latest values").click()
    expect(title.get_by_role("button", name="Undo Title value change")).to_be_enabled()
    expect(title).not_to_contain_text("Library: Changed elsewhere")
    expect(title.get_by_label("New Title")).to_have_value("Batman")
    assert not editor_api["writes"]
    save.click()
    expect(dialog.get_by_text("Library changes are saved.")).to_be_visible()
    assert editor_api["writes"][0]["edits"]["title"] == {"action": "set", "value": "Batman"}


@pytest.mark.parametrize("changed", ["library_key", "destination_key"])
def test_intervening_change_requires_review_without_losing_draft(
    authed_page, seeded_server, editor_api, changed
):
    dialog = _open(authed_page, seeded_server)
    title = dialog.get_by_label("New Title", exact=True)
    title.fill("My correction")
    editor_api[changed] = "3" * 64
    if changed == "library_key":
        editor_api["fields"][0]["current"] = "An updated title"
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    save.click()
    expect(dialog.get_by_role("alert")).to_contain_text(
        "Title" if changed == "library_key" else "series.json"
    )
    expect(save).to_be_disabled()
    expect(title).to_have_value("My correction")
    dialog.get_by_role("button", name="Review latest values").click()
    expect(title).to_have_value("My correction")
    if changed == "library_key":
        dialog.get_by_role("button", name="Undo Title value change").click()
        expect(title).to_have_value("An updated title")
        title.fill("My correction")
    expect(save).to_be_enabled()
    assert not editor_api["writes"]
    save.click()
    expect(dialog.get_by_text("Library changes are saved.")).to_be_visible()
    assert len(editor_api["writes"]) == 1


def test_clear_and_protection_are_reviewed_separately(authed_page, seeded_server, editor_api):
    dialog = _open(authed_page, seeded_server)
    title = dialog.get_by_role("group", name="Title", exact=True)
    description = dialog.get_by_role("group", name="Description", exact=True)
    sort_title = dialog.get_by_role("group", name="Sort title", exact=True)
    apply = dialog.get_by_role("button", name="Save changes")
    title.get_by_role("button", name="Protect Title from refresh", exact=True).click()
    description.get_by_role("button", name="Protect Description from refresh").click()
    description.get_by_label("New Description", exact=True).fill("")
    description.get_by_role("button", name="Protect Description from refresh").click()
    sort_title.get_by_role("button", name="Protect Sort title from refresh", exact=True).click()
    expect(apply).to_be_enabled()
    expect(description.get_by_label("New Description")).to_have_value("")
    expect(sort_title).not_to_contain_text("Allow provider updates")
    expect(title).not_to_contain_text("Protect current value")
    expect(dialog.locator("footer")).to_contain_text("3 unsaved changes")
    description.get_by_role("button", name="Undo Description value change").click()
    expect(description.get_by_label("New Description")).to_have_value("Keep this")
    expect(description.get_by_label("New Description")).to_be_disabled()
    expect(dialog.locator("footer")).to_contain_text("2 unsaved changes")
    title.get_by_role("button", name="Protect Title from refresh").click()
    title.get_by_label("New Title").fill("")
    apply.click()
    expect(dialog.get_by_role("alert")).to_contain_text("Title cannot be cleared")
    assert not editor_api["writes"]


def test_newly_locked_saved_value_requires_unlock_or_undo_after_conflict(
    authed_page, seeded_server, editor_api
):
    dialog = _open(authed_page, seeded_server)
    title = dialog.get_by_label("New Title", exact=True)
    title.fill("My correction")
    editor_api["fields"][0]["overridden"] = True
    editor_api["library_key"] = "3" * 64
    save = dialog.get_by_role("button", name="Save changes")
    save.click()
    dialog.get_by_role("button", name="Review latest values").click()
    expect(title).to_be_disabled()
    expect(save).to_be_disabled()
    expect(dialog.locator("footer")).to_contain_text("Unlock Title or undo its value change")
    dialog.get_by_role("button", name="Protect Title from refresh").click()
    expect(title).to_have_value("My correction")
    expect(save).to_be_enabled()
    assert not editor_api["writes"]


@pytest.mark.parametrize("failure", ["lost", "server", "rejected"])
def test_unconfirmed_save_checks_library_without_replaying(
    authed_page, seeded_server, editor_api, failure
):
    page = authed_page
    dialog = _open(page, seeded_server)
    dialog.get_by_label("New Title", exact=True).fill("My title")
    writes = []

    def fail(route):
        writes.append(route.request.post_data_json)
        if failure == "lost":
            editor_api["fields"][0].update(current="My title", overridden=True)
            route.abort()
        else:
            route.fulfill(
                status=409 if failure == "rejected" else 500, json={"detail": "Save rejected"}
            )

    page.route("**/metadata-editor/write", fail)
    submit = dialog.get_by_role("button", name="Save changes")
    submit.click()
    check = dialog.get_by_role("button", name="Check saved values")
    if failure == "rejected":
        expect(dialog.get_by_role("alert")).to_have_text("Save rejected")
        expect(check).to_be_hidden()
        expect(submit).to_be_disabled()
        return
    expect(dialog.get_by_role("alert")).to_contain_text("could not confirm")
    expect(check).to_be_focused()
    expect(submit).to_be_hidden()
    expect(dialog.get_by_role("link", name="View sidecar jobs")).to_be_visible()
    if failure == "server":
        page.route("**/metadata-editor/preview", lambda route: route.fulfill(status=503), times=1)
        check.click()
        expect(dialog.get_by_role("alert")).to_contain_text("Could not check")
        expect(dialog.get_by_role("button", name="Review changes again")).to_be_hidden()
        expect(submit).to_be_hidden()
    check.click()
    saved = dialog.get_by_role("region", name="Saved values")
    expect(saved.get_by_role("heading", name="Current library values")).to_be_focused()
    expect(saved.get_by_text("Reviewed: My title", exact=True)).to_be_visible()
    expect(
        saved.get_by_text("Saved: " + ("My title" if failure == "lost" else "Batman"), exact=True)
    ).to_be_visible()
    expect(saved).not_to_contain_text("Sort title")
    if failure == "server":
        assert_no_axe_violations(
            page,
            name="unconfirmed-series-save",
            include=['[aria-labelledby="series-editor-title"]'],
        )
    assert editor_api["previews"][-1] == {"mode": "library_only", "edits": {}}
    expect(submit).to_be_hidden()
    dialog.get_by_role("button", name="Review changes again").click()
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("My title")
    assert editor_api["previews"][-1]["mode"] == "library_and_sidecars"
    assert len(writes) == 1 and not editor_api["retries"]


def test_editor_is_available_on_series_without_a_conflict(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/series/1")
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    expect(trigger).to_be_visible()
    trigger.click()
    dialog = page.get_by_role("dialog", name="Edit series metadata", exact=True)
    expect(dialog).to_be_visible()
    expect(dialog).to_contain_text("Shared fields will sync to")
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(trigger).to_be_focused()


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
def test_editor_preview_exact_inputs_typed_controls_and_themes(
    authed_page, seeded_server, editor_api, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 740})
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    dialog = _open(page, seeded_server)
    page.evaluate("theme => applyTheme(theme)", theme)
    page.get_by_test_id("series-detail-hero").evaluate("node => { node.keepHero = true; }")
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Batman")
    expect(dialog.get_by_role("group", name="Save to")).to_have_count(0)
    destinations = dialog.get_by_role("group", name="File synchronization")
    expect(destinations).not_to_contain_text("Library changes save first")
    expect(destinations).to_contain_text("Managed series.json files will be updated.")
    title = dialog.get_by_role("group", name="Title", exact=True)
    expect(title.get_by_text("Saved source: Metron", exact=True)).to_be_visible()
    expect(title.get_by_label("New Title")).to_be_editable()
    expect(dialog.get_by_role("group", name="Sort title", exact=True)).to_contain_text(
        "Saved source: Custom"
    )
    for label in ("Start year", "End year"):
        group = dialog.get_by_role("group", name=label, exact=True)
        expect(group.get_by_text("Saved source: None", exact=True)).to_be_visible()
    expect(dialog.get_by_text(re.compile("^Saved source:"))).to_have_count(6)
    expect(dialog.get_by_text("Read-only fields", exact=True)).to_have_count(0)
    expect(dialog.get_by_text("Issue inventory is protected.")).to_have_count(0)
    expect(dialog.get_by_label("Update Issue count", exact=True)).to_have_count(0)
    expect(dialog.locator("footer")).to_contain_text("Edit a field to begin")
    assert not editor_api["writes"]
    dialog.get_by_label("New Title", exact=True).fill("Rejected")
    expect(title.get_by_text("Saved source: Metron", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_contain_text("series changed")
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Rejected")
    dialog.get_by_label("New Title", exact=True).fill("My corrected title")
    dialog.get_by_role("button", name="New Status", exact=True).click()
    page.get_by_role("option", name="Ended", exact=True).click()
    dialog.get_by_label("New Start year", exact=True).fill("2020")
    dialog.get_by_role("button", name="Protect Description from refresh").click()
    dialog.get_by_label("New Description", exact=True).fill("")
    dialog.get_by_role("group", name="Sort title", exact=True).get_by_role(
        "button", name="Protect Sort title from refresh", exact=True
    ).click()
    apply = dialog.get_by_role("button", name="Save changes", exact=True)
    expect(apply).to_be_enabled()
    expected_edits = {
        "title": {"action": "set", "value": "My corrected title", "protect_from_refresh": False},
        "status": {"action": "set", "value": "ended", "protect_from_refresh": False},
        "year_start": {"action": "set", "value": 2020, "protect_from_refresh": False},
        "description": {"action": "clear", "protect_from_refresh": False},
        "sort_title": {"action": "reset"},
    }
    expect(dialog.get_by_test_id("series-editor-targets")).to_be_hidden()
    expect(destinations).to_contain_text("Contains another series.")
    expect(apply).to_be_enabled()
    assert_no_axe_violations(
        page, name=f"series-editor-{theme}", include=['[aria-labelledby="series-editor-title"]']
    )
    bounds = dialog.bounding_box()
    assert bounds and bounds["y"] >= 0 and bounds["y"] + bounds["height"] <= 740
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
    assert dialog.locator(".modal-body").evaluate("node => node.scrollHeight > node.clientHeight")
    dialog.locator(".modal-body").evaluate("node => { node.scrollTop = 0; }")
    page.screenshot(
        path=str(
            Path(__file__).resolve().parents[2] / f"output/playwright/series-editor/{theme}.png"
        )
    )
    page.evaluate("window.editorShellMarker = true")
    page.get_by_test_id("series-detail-title").evaluate(
        "node => { node.textContent = 'Stale title'; }"
    )
    apply.click()
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "42")
    assert editor_api["previews"][-1] == {"mode": "library_and_sidecars", "edits": expected_edits}
    expect(dialog).to_contain_text("Library changes are saved.")
    assert editor_api["writes"] == [
        {"mode": "library_and_sidecars", "edits": expected_edits, "review_key": "a" * 64}
    ]
    assert page.get_by_test_id("series-detail-hero").evaluate("node => node.keepHero")
    expect(page.get_by_test_id("series-detail-title")).to_contain_text("BATMAN")
    assert page.evaluate("window.editorShellMarker")
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(page.get_by_role("button", name="Edit metadata", exact=True)).to_be_focused()
    expect(page.get_by_role("button", name="Write series metadata", exact=True)).to_have_count(0)
    expect(
        page.get_by_test_id("series-metadata-links").get_by_test_id("series-action-refresh")
    ).to_be_visible()
    assert not errors


@pytest.mark.parametrize("theme", ["light", "dark", "tron"])
def test_folder_warnings_match_between_editor_and_save_results(
    authed_page, seeded_server, editor_api, theme
):
    folder = "/comics/Wolverine - Origins (2006) [Unknown]"
    explanation = "or series.json is unavailable, linked, or not writable. Check its location and permissions."
    reason = "This folder " + explanation
    editor_api["targets"] = [{"directory": folder, "action": "blocked", "reason": reason}]
    editor_api["state"].update(
        job={
            "id": "last-save",
            "state": "COMPLETED",
            "message": "Library changes are saved.",
            "percent": 100,
        },
        library_saved=True,
        targets=[
            {"directory": folder, "state": "SKIPPED", "reason": reason},
            {"directory": "/comics/Other", "state": "COMPLETED", "reason": "Already current."},
        ],
    )
    dialog = _open(authed_page, seeded_server)
    authed_page.evaluate("theme => applyTheme(theme)", theme)
    style = "e => [getComputedStyle(e).color, getComputedStyle(e).fontSize, getComputedStyle(e).fontFamily]"
    warning = dialog.get_by_role("group", name="File synchronization").get_by_text(
        f"The folder {folder} {explanation}", exact=True
    )
    expect(warning).to_be_visible()
    warning_style = warning.evaluate(style)
    dialog.get_by_label("New Title", exact=True).fill("Reviewed title")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    rows = dialog.get_by_test_id("series-editor-targets")
    result_reason = rows.get_by_text(reason, exact=True)
    expect(result_reason).to_be_visible()
    assert result_reason.evaluate(style) == warning_style
    assert rows.get_by_text("Already current.").evaluate(style)[0] != warning_style[0]
    assert "JetBrains Mono" in rows.get_by_text(folder, exact=True).evaluate(style)[2]
    assert len(editor_api["writes"]) == 1


def test_editor_write_error_retains_draft_and_requires_new_preview(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    page.route(
        "**/api/v1/series/1/metadata-editor/write",
        lambda route: route.fulfill(status=409, json={"detail": "Sidecar changed. Preview again."}),
    )
    dialog = _open(page, seeded_server)
    dialog.get_by_label("New Title", exact=True).fill("My correction")
    apply = dialog.get_by_role("button", name="Save changes", exact=True)
    apply.click()
    expect(dialog.get_by_role("alert")).to_contain_text("Sidecar changed")
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("My correction")
    expect(apply).to_be_disabled()
    dialog.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("alertdialog", name="Discard unsaved changes?").get_by_role(
        "button", name="Keep editing"
    ).click()
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("My correction")
    expect(apply).to_be_disabled()
    dialog.get_by_role("button", name="Review latest values", exact=True).click()
    expect(apply).to_be_enabled()
    expect(dialog.get_by_label("New Title")).to_have_value("My correction")


def test_editor_saved_library_partial_sidecars_retry_and_cancel(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    editor_api["state"].update(
        {
            "job": {
                "id": "partial-write",
                "state": "FAILED",
                "percent": 100,
                "message": "Library changes are saved. 1 file needs a retry.",
                "error": "Folder is not writable.",
            },
            "library_saved": True,
            "retryable": True,
            "targets": [
                {"directory": "Batman", "state": "failed", "reason": "Folder is not writable."}
            ],
        }
    )
    dialog = _open(page, seeded_server)
    expect(dialog.get_by_label("New Title", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Review unfinished save").click()
    expect(dialog).to_contain_text("Library changes are saved.")
    expect(dialog.get_by_role("alert")).to_contain_text("Folder is not writable.")
    dialog.get_by_role("button", name="Retry unfinished sidecars", exact=True).click()
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "10")
    assert editor_api["retries"] == [{"job_id": "partial-write"}]
    assert not editor_api["writes"]
    assert all(not p["edits"] for p in editor_api["previews"])
    dialog.locator("footer").get_by_role("button", name="Close").click()
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog.get_by_label("New Title", exact=True).fill("Draft during write")
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    dialog.get_by_role("button", name="View save progress").click()
    dialog.get_by_role("button", name="Cancel sidecar write", exact=True).click()
    expect(dialog.get_by_role("button", name="Cancel sidecar write", exact=True)).to_be_disabled()
    assert editor_api["cancels"][0].endswith("/series-editor-retry/cancel")
    expect(dialog).to_contain_text("Library changes are saved.")


def test_editor_keyboard_escape_does_not_close_dialog_for_dropdown(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    dialog = _open(page, seeded_server)
    source = dialog.get_by_role("button", name="New Status", exact=True)
    source.press("Enter")
    page.get_by_role("option", name="Ended", exact=True).press("Escape")
    expect(dialog).to_be_visible()
    expect(source).to_be_focused()
    source.press("Escape")
    expect(dialog).to_be_hidden()
    expect(page.get_by_role("button", name="Edit metadata", exact=True)).to_be_focused()


@pytest.mark.parametrize("width", [390, 1280])
def test_fetch_updates_choices_not_the_draft(authed_page, seeded_server, editor_api, width):
    authed_page.set_viewport_size({"width": width, "height": 800})
    dialog = _open(authed_page, seeded_server)
    fetch = dialog.locator(".modal-body").get_by_role("button", name="Fetch provider values")
    checked = dialog.get_by_text("GCD Local: Checked", exact=False)
    expect(fetch).to_be_visible()
    expect(checked).to_be_visible()
    button_box, checked_box = fetch.bounding_box(), checked.bounding_box()
    assert checked_box["x"] >= button_box["x"] + button_box["width"]
    assert abs(checked_box["y"] - button_box["y"]) <= 1
    assert dialog.evaluate("node => node.scrollWidth <= node.clientWidth + 1")
    field = dialog.get_by_role("group", name="Title", exact=True)
    picker = field.get_by_role("button", name="Compare Title sources")
    picker.click()
    expect(field.get_by_role("menuitem", name="GCD Local: GCD Local title")).to_be_visible()
    assert editor_api["comparisons"] == ["GET"]
    field.get_by_label("New Title").fill("My draft")
    fetch.click()
    expect(dialog.get_by_text("Provider comparison finished.")).to_be_visible()
    picker.click()
    option = field.get_by_role("menuitem", name="Metron: Metron title")
    expect(option).to_be_visible()
    expect(field.get_by_label("New Title")).to_have_value("My draft")
    option.click()
    expect(field.get_by_label("New Title")).to_have_value("Metron title")
    expect(picker).to_have_attribute("aria-expanded", "false")
    expect(field.get_by_role("button", name="Protect Title from refresh")).to_have_attribute(
        "aria-pressed", "false"
    )
    field.get_by_role("button", name="Undo Title value change").click()
    expect(field.get_by_label("New Title")).to_have_value("Batman")
    assert not editor_api["writes"]


@pytest.mark.parametrize("width", [390, 1280])
def test_matching_sources_remain_separate_in_floating_dropdown(
    authed_page, seeded_server, editor_api, width
):
    same = "GCD Local title"
    authed_page.set_viewport_size({"width": width, "height": 800})
    editor_api["fields"][0]["sources"].append(
        {"token": "b" * 64, "label": "series.json", "value": same}
    )
    dialog = _open(authed_page, seeded_server)
    field = dialog.get_by_role("group", name="Title", exact=True)
    picker = field.get_by_role("button", name="Compare Title sources")
    expect(picker).to_be_visible()
    expect(dialog.get_by_text("GCD Local:", exact=False).first).to_be_visible()
    footer = dialog.locator("footer")
    before = field.bounding_box(), footer.bounding_box()
    picker.click()
    menu = dialog.get_by_role("menu", name="Title sources")
    expect(menu).to_be_visible()
    gcd = menu.get_by_role("menuitem", name=f"GCD Local: {same}", exact=True)
    file = menu.get_by_role("menuitem", name=f"series.json: {same}", exact=True)
    expect(gcd).to_be_visible()
    expect(file).to_be_visible()
    assert file.evaluate("""el => {
        const r = el.getBoundingClientRect();
        return el.contains(document.elementFromPoint(r.left + r.width / 2, r.top + r.height / 2));
    }""")
    assert gcd.bounding_box()["y"] + gcd.bounding_box()["height"] <= file.bounding_box()["y"] + 1
    assert (field.bounding_box(), footer.bounding_box()) == before
    assert menu.evaluate("el => getComputedStyle(el).position") == "fixed"
    gcd.press("ArrowDown")
    expect(file).to_be_focused()
    file.press("Enter")
    expect(field.get_by_label("New Title")).to_have_value(same)
    expect(menu).to_be_hidden()
    expect(picker).to_be_focused()
    picker.click()
    field.get_by_label("New Title").click()
    expect(menu).to_be_hidden()
    expect(dialog).to_be_visible()


def test_long_source_value_has_full_tooltip_only_when_truncated(
    authed_page, seeded_server, editor_api
):
    long_value = "A long publication title " * 12 + "with a distinctive ending"
    editor_api["fields"][0]["sources"].append(
        {"token": "b" * 64, "label": "series.json", "value": long_value}
    )
    dialog = _open(authed_page, seeded_server)
    dialog.get_by_role("button", name="Compare Title sources").click()
    option = dialog.get_by_role("menuitem", name="series.json: " + long_value)
    option.focus()
    expect(option).to_have_attribute("data-tip", long_value)
    short = dialog.get_by_role("menuitem", name="GCD Local: GCD Local title")
    short.focus()
    expect(short).not_to_have_attribute("data-tip", "GCD Local title")


def test_changed_destination_requires_review_but_keeps_copied_value(
    authed_page, seeded_server, editor_api
):
    source = {"token": "f" * 64, "label": "series.json", "value": "First file title"}
    editor_api["fields"][0]["sources"].append(source)
    dialog = _open(authed_page, seeded_server)
    picker = dialog.get_by_role("button", name="Compare Title sources")
    picker.click()
    dialog.get_by_role("menuitem", name="series.json: First file title").click()
    source["value"] = "Updated file title"
    editor_api["destination_key"] = "3" * 64
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    save.click()
    dialog.get_by_role("button", name="Review latest values").click()
    picker.click()
    expect(dialog.get_by_role("menuitem", name="series.json: Updated file title")).to_be_visible()
    expect(dialog.get_by_label("New Title")).to_have_value("First file title")
    expect(save).to_be_enabled()
    assert not editor_api["writes"]
    save.click()
    expect(dialog.get_by_text("Library changes are saved.")).to_be_visible()
    assert editor_api["writes"][0]["edits"] == {
        "title": {"action": "set", "value": "First file title", "protect_from_refresh": False}
    }


@pytest.mark.usefixtures("sync_disabled")
def test_library_only_copies_a_file_value_as_an_edit(authed_page, seeded_server, editor_api):
    page = authed_page
    token = "b" * 64
    editor_api["fields"][0]["sources"].append(
        {"token": token, "label": "series.json (Batman)", "value": "Saved sidecar title"}
    )
    editor_api["fields"][0]["sources"].append(
        {"token": "c" * 64, "label": "Same value", "value": "Batman"}
    )
    dialog = _open(page, seeded_server)
    expect(dialog.get_by_text("series.json synchronization is off.", exact=False)).to_be_visible()
    picker = dialog.get_by_role("button", name="Compare Title sources")
    choice = dialog.get_by_role("menuitem", name="series.json (Batman): Saved sidecar title")
    lock = dialog.get_by_role("button", name="Protect Title from refresh")
    lock.click()
    picker.click()
    expect(choice).to_be_disabled()
    lock.click()
    picker.click()
    choice.click()
    expect(dialog.get_by_label("New Title")).to_have_value("Saved sidecar title")
    assert not editor_api["writes"]
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_text("Library changes are saved.")).to_be_visible()
    assert editor_api["previews"][-1] == {
        "mode": "library_only",
        "edits": {
            "title": {
                "action": "set",
                "value": "Saved sidecar title",
                "protect_from_refresh": False,
            }
        },
    }


def test_editor_completed_job_can_start_a_fresh_review(authed_page, seeded_server, editor_api):
    page = authed_page
    editor_api["state"].update(
        {
            "job": {
                "id": "completed-write",
                "state": "COMPLETED",
                "percent": 100,
                "message": "Library and series.json files saved.",
                "error": None,
            },
            "library_saved": True,
            "retryable": False,
            "targets": [{"directory": "Batman", "state": "COMPLETED", "reason": None}],
        }
    )
    dialog = _open(page, seeded_server)
    expect(dialog.get_by_label("New Title", exact=True)).to_be_visible()
    expect(dialog.get_by_text("Written", exact=True)).to_be_hidden()
    expect(dialog.get_by_role("button", name="View last save")).to_have_count(0)
    expect(dialog.get_by_role("button", name="Review unfinished save")).to_be_hidden()
    expect(dialog.get_by_role("button", name="Save changes", exact=True)).to_be_disabled()
    assert editor_api["previews"] == [{"mode": "library_and_sidecars", "edits": {}}]


def test_reopen_before_save_acknowledgment_does_not_return_to_receipt(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    dialog = _open(page, seeded_server)
    title = dialog.get_by_label("New Title", exact=True)
    title.fill("Saved title")
    pending = []
    page.route("**/metadata-editor/write", lambda route: pending.append(route))
    with page.expect_request("**/metadata-editor/write"):
        dialog.get_by_role("button", name="Save changes").click()
    dialog.get_by_role("button", name="Close editor").click()
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    editor_api["fields"][0]["current"] = "Saved title"
    editor_api["state"].update(
        job={"id": "one", "state": "COMPLETED", "message": "Saved."}, library_saved=True
    )
    pending[0].fulfill(
        status=202, json={"job_id": "one", "state": "COMPLETED", "library_saved": True}
    )
    expect(title).to_have_value("Saved title")
    expect(dialog.get_by_role("button", name="View last save")).to_have_count(0)
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    expect(dialog.get_by_role("button", name="Back")).to_be_hidden()
    assert editor_api["previews"][-1]["edits"] == {} and len(pending) == 1


def test_paused_save_opens_editor_without_allowing_competing_write(
    authed_page, seeded_server, editor_api
):
    editor_api["state"].update(
        job={"id": "paused", "state": "PAUSED", "message": "File updates are paused."},
        library_saved=True,
    )
    dialog = _open(authed_page, seeded_server)
    title = dialog.get_by_label("New Title", exact=True)
    title.fill("Keep my draft")
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    dialog.get_by_role("button", name="View save progress").click()
    expect(dialog.get_by_role("link", name="Resume in Utilities")).to_be_visible()
    dialog.get_by_role("button", name="Back").click()
    expect(title).to_have_value("Keep my draft")
    assert not editor_api["writes"]


def test_editor_completed_job_with_partial_targets_is_not_blanket_success(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    editor_api["state"].update(
        {
            "job": {
                "id": "e" * 32,
                "state": "COMPLETED",
                "percent": 100,
                "message": "Library changes are saved. 1 file needs a retry.",
                "error": None,
            },
            "library_saved": True,
            "partial": True,
            "retryable": True,
            "targets": [
                {"directory": "Batman", "state": "COMPLETED", "reason": None},
                {
                    "directory": "Batman other root",
                    "state": "FAILED",
                    "reason": "Folder is not writable.",
                },
            ],
        }
    )
    dialog = _open(page, seeded_server)
    expect(dialog.get_by_label("New Title", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Review unfinished save").click()
    expect(dialog.get_by_text("Written", exact=True)).to_be_visible()
    expect(dialog.get_by_text("Needs attention", exact=True)).to_be_visible()
    expect(dialog.get_by_role("status").filter(has_text="1 file needs a retry")).to_be_visible()
    expect(dialog.get_by_text("Folder is not writable.", exact=True)).to_be_visible()
    expect(
        dialog.get_by_role("button", name="Retry unfinished sidecars", exact=True)
    ).to_be_enabled()


def test_editor_series_navigation_initializes_and_keyboard_focus(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/series")
    series_link = page.locator('a[href="/series/1"]').first
    expect(series_link).to_have_attribute("hx-boost", "false")
    series_link.click()
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    trigger.click()
    dialog = page.get_by_role("dialog", name="Edit series metadata", exact=True)
    expect(dialog.get_by_label("New Title", exact=True)).to_be_visible()
    dialog.focus()
    dialog.press("Shift+Tab")
    expect(dialog.get_by_role("button", name="Save changes", exact=True)).not_to_be_focused()
    expect(dialog.get_by_role("button", name="Close", exact=True)).to_be_focused()
    dialog.press("Escape")
    expect(trigger).to_be_focused()
    assert not errors


def test_editor_late_preview_cannot_approve_changed_inputs(authed_page, seeded_server, editor_api):
    page = authed_page
    dialog = _open(page, seeded_server)
    dialog.get_by_label("New Title", exact=True).fill("Reviewed text")
    pending = []
    page.route("**/api/v1/series/1/metadata-editor/preview", lambda route: pending.append(route))
    with page.expect_request("**/api/v1/series/1/metadata-editor/preview"):
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_label("New Title", exact=True)).to_be_disabled()
    page.get_by_test_id("series-metadata-editor").evaluate(
        "node => { Alpine.$data(node).drafts['series.title'].value = 'Changed while checking'; }"
    )
    pending[0].fulfill(
        json={
            "series_id": 1,
            "mode": "library_and_sidecars",
            "editor_fields": editor_api["fields"],
            "library_key": "1" * 64,
            "destination_key": "2" * 64,
            "editor_changed": True,
            "ready": True,
            "review_key": "a" * 64,
            "targets": [],
        }
    )
    expect(dialog.get_by_label("New Title", exact=True)).to_be_enabled()
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Changed while checking")
    expect(dialog.get_by_role("button", name="Save changes", exact=True)).to_be_enabled()
    assert not editor_api["writes"]


def _capture_write(page):
    # Exercise the real preview without mutating the shared seeded series.
    writes = []

    def capture(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=409, json={"detail": "Test write captured."})

    page.route("**/metadata-editor/write", capture)
    return writes


@pytest.mark.usefixtures("sync_disabled")
def test_editor_hides_operational_types_and_volume_conversion(authed_page, seeded_server):
    dialog = _open(authed_page, seeded_server)
    for label in ("Type", "Series type", "Library category", "Issue type"):
        expect(dialog.get_by_role("button", name="New " + label, exact=True)).to_have_count(0)
    expect(dialog.get_by_label("Apply Volume to eligible issues", exact=True)).to_have_count(0)
    expect(dialog.get_by_role("button", name="New Publishing format", exact=True)).to_be_visible()


def test_publication_titles_are_collapsed_last_and_keep_drafts(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    saved = [{"name": "Rivage", "language": "fr"}]
    field = _field(
        "publication_titles",
        "Alternate publication titles",
        "Rivage (fr)",
        input_type="titles",
        title_draft=saved,
    )
    field["sources"].append(
        {
            "token": "folder",
            "label": "Folder",
            "value": "Shore (en)",
            "titles": [{"name": "Shore", "language": "en"}],
        }
    )
    editor_api["fields"].insert(1, field)
    editor_api["fields"].append(
        _field(
            "language",
            "Language",
            "en",
            input_type="select",
            options=[
                {"value": "en", "label": "en - English"},
                {"value": "fr", "label": "fr - French"},
            ],
        )
    )
    dialog = _open(page, seeded_server)
    toggle = dialog.get_by_role("button", name="Alternate publication titles (1)", exact=True)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    expect(dialog.get_by_label("Publication title 1", exact=True)).to_be_hidden()
    assert toggle.evaluate("""node => Boolean(document.getElementById('series-editor-value-series.status')
        .compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING)""")
    toggle.click()
    table = dialog.get_by_role("table", name="Alternate publication titles")
    expect(table.get_by_role("columnheader")).to_have_text(["Title", "Language", "Actions"])
    expect(table.get_by_role("button", name="Title language 1")).to_have_text("fr - French")
    expect(table.get_by_label("Publication title 1", exact=True)).to_be_in_viewport(ratio=1)
    assert_no_axe_violations(
        page, name="alternate-titles", include=['[aria-labelledby="series-editor-title"]']
    )
    page.screenshot(path="test-results/series-publication-titles.png")
    dialog.get_by_role("button", name="Compare Alternate publication titles sources").click()
    dialog.get_by_role("menuitem", name="series.json: Shore (en)").click()
    title = table.get_by_label("Publication title 1", exact=True)
    expect(title).to_have_value("Shore")
    toggle.click()
    expect(table).to_be_hidden()
    toggle.click()
    expect(title).to_have_value("Shore")
    dialog.get_by_role("button", name="Undo Alternate publication titles value change").click()
    expect(title).to_have_value("Rivage")
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    page.set_viewport_size({"width": 375, "height": 720})
    expect(table).to_be_visible()
    assert table.evaluate("el => el.scrollWidth <= el.clientWidth")
    table.scroll_into_view_if_needed()
    page.screenshot(path="test-results/series-publication-titles-mobile.png")
    language = table.get_by_role("button", name="Title language 1")
    language.click()
    search = page.get_by_role("searchbox", name="Search languages")
    expect(search).to_be_focused()
    search.fill("nomatches")
    expect(page.get_by_role("status").filter(has_text="No matches")).to_be_visible()
    search.press("Escape")
    expect(language).to_be_focused()
    expect(language).to_have_text("fr - French")
    language.click()
    expect(search).to_be_focused()
    expect(search).to_have_value("")
    search.fill("en")
    search.press("Enter")
    expect(language).to_have_text("en - English")
    expect(dialog.locator("footer")).to_contain_text("1 unsaved change")
    dialog.get_by_role("button", name="Undo Alternate publication titles value change").click()
    dialog.get_by_role("button", name="Close", exact=True).click()
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    expect(toggle).to_have_attribute("aria-expanded", "false")
    assert not errors


@pytest.mark.usefixtures("sync_disabled")
def test_series_labels_compared_locked_and_saved_independently(authed_page, seeded_server):
    page = authed_page
    writes = _capture_write(page)
    page.route(
        "**/api/v1/series/1/metadata-editor/sources",
        lambda route: route.fulfill(
            json={
                "sources": [
                    {
                        "source": "gcd_local",
                        "label": "GCD Local",
                        "values": {"keywords": "video game tie-ins\nNew York, NY"},
                    }
                ],
                "can_fetch": False,
            }
        ),
    )
    dialog = _open(page, seeded_server)
    genres = dialog.get_by_label("New Genres", exact=True)
    keywords = dialog.get_by_label("New Keywords", exact=True)
    genres.click()
    page.get_by_role("searchbox", name="Search or add a genre").fill("Super-Hero")
    page.get_by_role("option", name="Superhero", exact=True).click()
    expect(dialog.get_by_role("button", name="Remove Superhero", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Undo Genres value change").click()
    expect(dialog.get_by_role("button", name="Remove Superhero", exact=True)).to_have_count(0)
    for name in ("Mystery", "Drama"):
        genres.click()
        page.get_by_role("option", name=name, exact=True).click()
    dialog.get_by_role("button", name="Protect Genres from refresh").click()
    expect(genres).to_be_disabled()
    dialog.get_by_role("button", name="Compare Keywords sources").click()
    dialog.get_by_role("menuitem", name="GCD Local: video game tie-ins", exact=False).click()
    expect(keywords).to_have_value("video game tie-ins\nNew York, NY")
    dialog.get_by_role("button", name="Undo Keywords value change").click()
    expect(keywords).to_have_value("")
    keywords.fill("History\nNew York, NY")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_have_text("Test write captured.")
    edits = writes[0]["edits"]
    assert edits["genres"]["value"] == "Mystery\nDrama" and edits["genres"].get(
        "protect_from_refresh", True
    )
    assert edits["keywords"]["value"] == "History\nNew York, NY"


@pytest.mark.usefixtures("sync_disabled")
def test_series_publication_inputs_and_certainty(authed_page, seeded_server):
    page = authed_page
    writes = _capture_write(page)
    page.route(
        "**/api/v1/series/1/metadata-editor/sources",
        lambda route: route.fulfill(
            json={
                "sources": [
                    {
                        "source": "gcd_local",
                        "label": "GCD Local",
                        "values": {"year_start": "1985", "year_start_uncertain": "Exact"},
                    }
                ],
                "can_fetch": False,
            }
        ),
    )
    dialog = _open(page, seeded_server)
    for label, value in (
        ("Publisher", "Example Press"),
        ("Imprint", "Night Line"),
        ("Publication notes", "First run.\n\nSecond run."),
        ("Start year", "1985"),
        ("End year", "1996"),
    ):
        dialog.get_by_label("New " + label, exact=True).fill(value)
    compare = dialog.get_by_role("button", name="Compare Start year certainty sources", exact=True)
    expect(compare).to_be_visible()
    dialog.get_by_label("New Start year", exact=True).fill("1986")
    expect(compare).to_be_hidden()
    dialog.get_by_label("New Start year", exact=True).fill("1985")
    expect(compare).to_be_visible()
    for label, value in (("Start year certainty", "Exact"), ("End year certainty", "Approximate")):
        select = dialog.get_by_role("button", name="New " + label, exact=True)
        select.click()
        page.get_by_role("option", name=value, exact=True).click()
        expect(select).to_contain_text(value)
    expect(dialog.get_by_text("Publication frequency", exact=True)).to_have_count(0)
    country = dialog.get_by_role("button", name="New Country", exact=True)
    country.click()
    page.get_by_role("searchbox", name="Search countries").fill("US")
    page.get_by_role("option", name="US - United States", exact=True).click()
    dialog.get_by_role("button", name="Protect Country from refresh", exact=True).click()
    expect(country).to_be_disabled()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_have_text("Test write captured.")
    edits = writes[0]["edits"]
    assert edits["year_start_uncertain"]["value"] == "Exact"
    assert edits["year_end_uncertain"]["value"] == "Approximate"
    assert edits["publication_notes"]["value"] == "First run.\n\nSecond run."
    assert edits["country"].get("protect_from_refresh", True)
    assert "publication_frequency" not in edits


@pytest.mark.usefixtures("sync_disabled")
def test_series_publication_pickers_are_searchable(authed_page, seeded_server):
    page = authed_page
    writes = _capture_write(page)
    dialog = _open(page, seeded_server)
    expect(dialog.get_by_text("Publication format", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Color", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Interior color", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Cover color", exact=True)).to_have_count(0)
    for label in (
        "Publication type",
        "Edition",
        "Binding",
        "Construction",
        "Dimensions",
        "Paper stock",
        "Cover type",
        "Printing",
    ):
        expect(dialog.get_by_label("New " + label, exact=True)).to_have_count(0)
    field = dialog.get_by_role("button", name="New Publishing format", exact=True)
    field.click(timeout=4000)
    page.get_by_role("searchbox", name="Search options").fill("Limit")
    page.get_by_role("option", name="Limited Series", exact=True).click()
    expect(field).to_have_text("Limited Series")
    expect(dialog.get_by_label("New Series volume", exact=True)).to_be_visible()
    expect(dialog.get_by_label("New Total volumes", exact=True)).to_be_visible()
    expect(dialog.get_by_label("New Volume number", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Volume designation", exact=True)).to_have_count(0)
    distribution = dialog.get_by_role("button", name="New Distribution", exact=True)
    distribution.click()
    page.get_by_role("searchbox", name="Search options").fill("dig")
    page.get_by_role("option", name="Digital Only", exact=True).click()
    expect(distribution).to_have_text("Digital Only")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_have_text("Test write captured.")
    assert {k: v["value"] for k, v in writes[0]["edits"].items()} == {
        "publishing_format": "limited_series",
        "distribution": "digital_only",
    }


@pytest.mark.usefixtures("sync_disabled")
def test_series_country_search_keeps_language_separate_and_sends_alpha2(authed_page, seeded_server):
    page = authed_page
    writes = _capture_write(page)
    dialog = _open(page, seeded_server)
    language = dialog.get_by_role("button", name="New Language", exact=True)
    original = language.inner_text()
    trigger = dialog.get_by_role("button", name="New Country", exact=True)
    search = page.get_by_role("searchbox", name="Search countries")
    trigger.click(timeout=4000)
    search.fill("USA")
    expect(page.get_by_role("option", name="US - United States", exact=True)).to_be_enabled()
    search.fill("United States")
    page.get_by_role("option", name="US - United States", exact=True).click()
    expect(trigger).to_have_text("US - United States")
    trigger.click()
    search.fill("UK")
    expect(page.get_by_role("option", name="GB - United Kingdom", exact=True)).to_be_enabled()
    search.fill("GB")
    page.get_by_role("option", name="GB - United Kingdom", exact=True).click()
    expect(trigger).to_have_text("GB - United Kingdom")
    expect(language).to_have_text(original)
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_have_text("Test write captured.")
    assert set(writes[0]["edits"]) == {"country"}
    assert writes[0]["edits"]["country"]["value"] == "GB"


@pytest.mark.usefixtures("sync_disabled")
def test_series_language_dropdown_sends_only_the_two_letter_code(authed_page, seeded_server):
    page = authed_page
    writes = _capture_write(page)
    dialog = _open(page, seeded_server)
    trigger = dialog.get_by_role("button", name="New Language", exact=True)
    search = page.get_by_role("searchbox", name="Search languages")
    trigger.click(timeout=4000)
    search.fill("French")
    page.get_by_role("option", name="fr - French", exact=True).click()
    expect(trigger).to_have_text("fr - French")
    trigger.click()
    search.fill("ja")
    page.get_by_role("option", name="ja - Japanese", exact=True).click()
    expect(trigger).to_have_text("ja - Japanese")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_role("alert")).to_have_text("Test write captured.")
    assert writes[0]["edits"]["language"]["value"] == "ja"


@pytest.mark.usefixtures("sync_disabled")
def test_editor_real_api_previews_typed_library_only_corrections(authed_page, seeded_server):
    page = authed_page
    writes = _capture_write(page)
    dialog = _open(page, seeded_server)
    expect(dialog.get_by_label("New Title", exact=True)).to_be_visible()
    expect(dialog.get_by_text("series.json synchronization is off.", exact=False)).to_be_visible()
    dialog.get_by_label("New Description", exact=True).fill("A corrected series description.")
    dialog.get_by_label("New Total volumes", exact=True).fill("7")
    toggle = dialog.get_by_role("button", name="Alternate publication titles", exact=True)
    expect(toggle).to_have_attribute("aria-expanded", "false")
    titles = dialog.get_by_role("group", name="Alternate publication titles", exact=True)
    expect(titles.get_by_text("Saved source: None", exact=True)).to_be_visible()
    toggle.click()
    dialog.get_by_label("Publication title 1", exact=True).fill("Le Port")
    expect(dialog.locator("footer")).to_contain_text("3 unsaved changes")
    language = dialog.get_by_role("button", name="Title language 1", exact=True)
    language.click()
    search = page.get_by_role("searchbox", name="Search languages")
    expect(search).to_be_focused()
    search.fill("fre")
    expect(page.get_by_role("option", name="fr - French", exact=True)).to_be_visible()
    expect(page.get_by_role("option", name="en - English", exact=True)).to_be_hidden()
    search.press("Enter")
    expect(language).to_have_text("fr - French")
    dialog.get_by_role("button", name="Add publication title").click()
    dialog.get_by_label("Publication title 2", exact=True).fill("The Harbor")
    expect(dialog.get_by_role("button", name="Title language 2", exact=True)).to_have_text(
        "en - English"
    )
    expect(dialog.get_by_role("button", name="Alternate publication titles (2)")).to_be_visible()
    for action in (
        "Move publication title 2 up",
        "Move publication title 2 down",
        "Remove publication title 2",
    ):
        button = dialog.get_by_role("button", name=action)
        expect(button).to_have_class(re.compile(r"\bicon-btn\b"))
        expect(button.locator("svg")).to_be_visible()
    dialog.get_by_role("button", name="Move publication title 2 up").click()
    expect(dialog.get_by_label("Publication title 1", exact=True)).to_have_value("The Harbor")
    expect(language).to_have_text("en - English")
    dialog.get_by_role("button", name="Move publication title 1 down").click()
    lock = dialog.get_by_role("button", name="Protect Alternate publication titles from refresh")
    lock.click()
    expect(dialog.get_by_label("Publication title 1", exact=True)).to_be_disabled()
    expect(dialog.get_by_role("button", name="Title language 2", exact=True)).to_be_disabled()
    for label in (
        "Add publication title",
        "Remove publication title 1",
        "Move publication title 1 down",
    ):
        expect(dialog.get_by_role("button", name=label, exact=True)).to_be_disabled()
    lock.click()
    dialog.get_by_role("button", name="Add publication title").click()
    dialog.get_by_role("button", name="Alternate publication titles (2)").click()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_text("Enter a title and choose a language", exact=False)).to_be_visible()
    expect(dialog.get_by_label("Publication title 3", exact=True)).to_be_focused()
    dialog.get_by_role("button", name="Remove publication title 3").click()
    dialog.get_by_role("button", name="New Status", exact=True).click()
    page.get_by_role("option", name="Ended", exact=True).click()
    with page.expect_response("**/api/v1/series/1/metadata-editor/preview") as response:
        dialog.get_by_role("button", name="Save changes", exact=True).click()
    assert response.value.status == 200
    body = response.value.json()
    assert body["mode"] == "library_only" and body["targets"] == []
    assert (
        next(f for f in body["editor_fields"] if f["key"] == "series.publication_titles")[
            "proposed"
        ]
        == "Le Port (fr)\nThe Harbor (en)"
    )
    assert (
        next(f for f in body["editor_fields"] if f["key"] == "series.volume_count")["proposed"]
        == "7"
    )
    assert (
        next(field for field in body["editor_fields"] if field["key"] == "series.description")[
            "proposed"
        ]
        == "A corrected series description."
    )
    assert (
        next(field for field in body["editor_fields"] if field["key"] == "series.status")[
            "proposed"
        ]
        == "ended"
    )
    expect(dialog.get_by_role("alert")).to_have_text("Test write captured.")
    assert len(writes) == 1 and writes[0]["review_key"] == body["review_key"]


def test_editor_empty_enum_shows_placeholder_until_a_value_is_chosen(
    authed_page, seeded_server, editor_api
):
    page = authed_page
    editor_api["fields"].append(
        _field(
            "publishing_format",
            "Publishing format",
            "",
            input_type="publication",
            options=[
                {"value": "limited_series", "label": "Limited Series"},
                {"value": "ongoing_series", "label": "Ongoing Series"},
            ],
        )
    )
    dialog = _open(page, seeded_server)
    value = dialog.get_by_role("button", name="New Publishing format", exact=True)
    expect(value).to_contain_text("Choose a value")
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    assert len(editor_api["previews"]) == 1
    value.click()
    page.get_by_role("option", name="Ongoing Series", exact=True).click()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog.get_by_text("Library changes are saved.")).to_be_visible()
    assert editor_api["previews"][-1]["edits"] == {
        "publishing_format": {
            "action": "set",
            "value": "ongoing_series",
            "protect_from_refresh": False,
        }
    }
