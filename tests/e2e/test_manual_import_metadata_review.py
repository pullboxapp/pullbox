"""Manual import offers choices before starting background file work."""

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.conftest import _run_async_blocking

pytestmark = pytest.mark.e2e


@pytest.fixture(autouse=True)
def enable_manual_metadata(seeded_server, monkeypatch, request):
    from pullbox.config import get_settings
    from pullbox.database import get_session_factory
    from pullbox.models.config import SystemConfig

    # A second in-process server would replace the shared database engine.
    enabled = getattr(request, "param", True)
    value = str(enabled).lower()
    monkeypatch.setenv("PULLBOX_METADATA_PAIRED_IMPORT_WRITER_ENABLED", value)
    get_settings.cache_clear()

    async def configure(value):
        async with get_session_factory().begin() as session:
            key = "update_embedded_comicinfo_from_match_on_import"
            row = await session.get(SystemConfig, key)
            previous = row.value if row is not None else None
            if value is None:
                if row is not None:
                    await session.delete(row)
            elif row is not None:
                row.value = value
            else:
                session.add(SystemConfig(key=key, value=value, value_type="bool"))
            return previous

    previous = _run_async_blocking(configure(value))
    try:
        yield enabled
    finally:
        _run_async_blocking(configure(previous))
        get_settings.cache_clear()


@pytest.mark.parametrize(
    ("namespace", "kind", "enable_manual_metadata", "refusal"),
    [
        ("gcd", "issue", True, "preview"),
        ("metron", "series", True, "preview"),
        ("metron", "issue", False, "preview"),
        ("gcd", "issue", True, "worker"),
        ("metron", "series", False, "worker"),
    ],
    indirect=["enable_manual_metadata"],
)
def test_linked_issue_wrong_file_can_choose_a_correct_copy(
    authed_page,
    seeded_server,
    tmp_path,
    browser_name,
    namespace,
    kind,
    enable_manual_metadata,
    refusal,
):
    from pathlib import Path
    from zipfile import ZipFile

    from sqlalchemy import select

    from pullbox.database import get_session_factory
    from pullbox.models.issue import Issue
    from pullbox.models.library import LibraryFile
    from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
    from tests.integration.test_metron_folder_import import _archive
    from tests.integration.test_mylar_recorded_native_identity import seed_ordinary_mylar_followup

    base = (
        93400000
        + 1000 * (namespace == "gcd")
        + 10000 * (browser_name == "firefox")
        + 20000 * (not enable_manual_metadata)
        + 50000 * (refusal == "worker")
    )

    async def seed():
        async with get_session_factory()() as session:
            job, group, file, issue = await seed_ordinary_mylar_followup(
                session, tmp_path, namespace, base
            )
            session.add(
                SeriesExternalIdentity(
                    series_id=issue.series_id,
                    identity_namespace="comicvine",
                    external_id=str(base + 900),
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
            other = Issue(series_id=issue.series_id, issue_number=4)
            session.add(other)
            await session.flush()
            session.add(
                IssueExternalIdentity(
                    issue_id=other.id,
                    identity_namespace=namespace,
                    external_id=str(base + 999),
                    verification_state="verified",
                    evidence_kind="provider_result",
                )
            )
            await session.commit()
            return job.id, group.id, file.id, issue.id, other.id

    job, group, file, issue, other = _run_async_blocking(seed())
    correct = tmp_path / "source" / "002.cbz"
    original = correct.read_bytes()
    if namespace == "gcd":
        # An alternate source may be a ZIP comic with a RAR filename.
        correct = correct.with_name("another copy.cbr")
        correct.write_bytes(original)
    wrong = correct.with_name("other.cbz")
    provider = "GCD" if namespace == "gcd" else "Metron"
    wrong_id = base + 999
    expected_id = base + (101 if kind == "issue" else 21)
    with ZipFile(correct) as z:
        pages = tuple(z.read(name) for name in ("page001.jpg", "page002.jpg"))
    rejected = _archive(
        wrong,
        primary=provider,
        issue_id=str(wrong_id if kind == "issue" else base + 101),
        series_id=str(wrong_id if kind == "series" else base + 21),
        pages=pages,
    )
    page = authed_page
    if enable_manual_metadata:
        page.goto(f"{seeded_server}/import?tab=follow-up&job_id={job}")
        page.get_by_test_id(f"import-orphaned-recover-{group}").click()
        row = page.get_by_test_id(f"orphaned-recovery-file-{file}")
        with page.expect_popup() as opened:
            row.get_by_role("link", name=f"Open {provider} issue").click()
        detail = opened.value
    else:
        detail = page
        detail.goto(f"{seeded_server}/issues/{issue}")
    starts = []
    detail.on(
        "request",
        lambda req: starts.append(req.url) if req.url.endswith("/import-file/start") else None,
    )
    detail.get_by_test_id("issue-action-import").click()
    picker = detail.get_by_test_id("file-browser-modal")
    for folder in correct.parent.resolve().parts[1:]:
        picker.get_by_test_id("file-browser-directory-entry").get_by_text(
            folder, exact=True
        ).click()
    if refusal == "worker":
        wrong.write_bytes(original)

        def replace_after_preview(route):
            wrong.write_bytes(rejected)
            route.continue_()

        detail.route(f"**/issues/{issue}/import-file/start", replace_after_preview, times=1)
    with detail.expect_response(f"**/issues/{issue}/import-file/metadata-preview") as preview:
        picker.get_by_test_id("file-browser-file-entry").get_by_text(wrong.name, exact=True).click()
    dialog = detail.get_by_test_id("issue-import-modal")
    if refusal == "worker":
        assert preview.value.status == 200
        expect(
            dialog.get_by_text(f"This file has {provider} {kind} ID", exact=False)
        ).to_be_visible()
        progress = detail.request.get(
            f"{seeded_server}/api/v1/issues/{issue}/import-file/progress"
        ).json()
        assert progress["state"] == "failed"
        assert progress.get("can_choose_another_file") is True
        assert progress["linked_issue_id"] == (other if kind == "issue" else None)
        message = progress["error_message"]
    else:
        assert preview.value.status == 409
        message = preview.value.json()["detail"]
    assert f"{provider} {kind} ID {wrong_id}" in message and str(expected_id) in message
    expect(dialog.get_by_text(message, exact=True)).to_be_visible()
    expect(dialog.get_by_role("alert")).to_contain_text(message)
    expect(dialog.get_by_role("progressbar")).to_have_count(0)
    expect(dialog.get_by_role("button", name="Allow once and retry import")).to_have_count(0)
    destination = dialog.get_by_role("link", name="View issue linked to this ID")
    if kind == "issue":
        expect(destination).to_have_attribute("href", f"/issues/{other}?import_source=copy")
        with detail.expect_popup() as tab:
            destination.click()
        alternative = tab.value
        expect(alternative).to_have_url(f"{seeded_server}/issues/{other}?import_source=copy")
        expect(alternative.get_by_test_id("issue-action-import")).to_be_visible()
        expect(alternative.get_by_test_id("file-browser-modal")).to_be_hidden()
        alternative.close()
        expect(dialog).to_be_visible()
    else:
        # A series ID is not an issue ID even when the numeric IDs coincide.
        expect(destination).to_have_count(0)
    assert_no_axe_violations(
        detail,
        name=f"manual-import-wrong-{namespace}-{kind}",
        include=['[data-testid="issue-import-modal"]'],
    )
    expected_starts = int(refusal == "worker")
    assert len(starts) == expected_starts and wrong.read_bytes() == rejected

    async def no_import():
        async with get_session_factory()() as session:
            return await session.scalar(
                select(LibraryFile.id).where(LibraryFile.issue_id.in_([issue, other]))
            )

    assert _run_async_blocking(no_import()) is None
    dialog.get_by_role("button", name="Choose another file").click()
    expect(dialog).to_be_hidden()
    with detail.expect_response(f"**/issues/{issue}/import-file/start") as started:
        picker.get_by_test_id("file-browser-file-entry").get_by_text(
            correct.name, exact=True
        ).click()
    assert started.value.status == 202 and len(starts) == expected_starts + 1
    expect(detail.get_by_test_id("issue-detail-status-row")).to_contain_text("Owned", timeout=15000)
    if enable_manual_metadata:
        detail.close()
        expect(row.get_by_test_id(f"orphaned-recovery-issue-input-{file}")).to_have_value("")

    async def registered():
        async with get_session_factory()() as session:
            return (
                await session.scalars(
                    select(LibraryFile.file_path).where(LibraryFile.issue_id == issue)
                )
            ).one()

    dest = Path(_run_async_blocking(registered())).resolve(strict=True)
    assert dest.is_relative_to((tmp_path / "library").resolve())
    with ZipFile(dest) as z:
        if enable_manual_metadata:
            assert {"ComicInfo.xml", "MetronInfo.xml"} <= set(z.namelist())
        else:
            assert dest.read_bytes() == original
        assert tuple(z.read(name) for name in ("page001.jpg", "page002.jpg")) == pages
    if enable_manual_metadata:
        assert correct.read_bytes() == original
    assert wrong.read_bytes() == rejected


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("tron", 1280)])
def test_manual_editor_requires_updated_preview_and_replacement_consent(
    authed_page, seeded_server, theme, width
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 780})
    endpoint = "**/api/v1/issues/2/import-file"
    starts = []

    def preview(route):
        body = route.request.post_data_json
        editor = body.get("editor")
        title = (editor or {}).get("edits", {}).get("title", {}).get("value")
        route.fulfill(
            headers={"X-Pullbox-Import-Target": "c" * 64},
            json={
                "ready": bool(title),
                "review_key": ("b" if title else "a") * 64,
                "context_key": "c" * 64,
                "editor_available": True,
                "existing_file_id": 18,
                "changes": [
                    {
                        "document": "ComicInfo.xml",
                        "field": "Title",
                        "before": "Original",
                        "after": title,
                    }
                ]
                if title
                else [],
                "conflicts": []
                if editor is not None
                else [{"key": "issue.title", "label": "Issue title", "options": []}],
                "editor_fields": [
                    {
                        "key": "issue.title",
                        "label": "Title",
                        "current": "Original",
                        "editable": True,
                        "differs": True,
                        "input_type": "text",
                        "selected": bool(title),
                        "proposed": title,
                        "options": [{"source": "library", "value": "Original"}],
                    },
                    {
                        "key": "issue.tags",
                        "label": "Tags",
                        "current": "",
                        "editable": True,
                        "differs": True,
                        "input_type": "textarea",
                        "options": [{"source": "ComicInfo.xml", "value": "Noir"}],
                    },
                ]
                if editor is not None
                else [],
            },
        )

    def start(route):
        starts.append(route.request.post_data_json)
        route.fulfill(status=202, json={"issue_id": 2, "state": "running", "message": "Importing"})

    page.route(endpoint + "/metadata-preview", preview)
    page.route(endpoint + "/start", start)
    page.route(
        endpoint + "/progress",
        lambda route: route.fulfill(
            json={"issue_id": 2, "state": "running", "current_file_progress_pct": 40}
        ),
    )
    page.goto(f"{seeded_server}/issues/2")
    page.evaluate("theme => applyTheme(theme)", theme)
    page.evaluate(
        """() => Alpine.$data(document.querySelector('[data-testid="issue-detail-page"]')).applyImportFileSelection({path:'/imports/manual-editor.cbz',name:'manual-editor.cbz',size:100})"""
    )
    dialog = page.get_by_test_id("issue-import-modal")
    dialog.get_by_role("button", name="Edit issue fields").click()
    dialog.get_by_role("checkbox", name="Update Title", exact=True).check()
    dialog.get_by_role("button", name="Value source for Title", exact=True).click()
    page.get_by_role("option", name="Enter correction", exact=True).click()
    dialog.get_by_label("New Title", exact=True).fill("My correction")
    dialog.get_by_role("checkbox", name="Update Tags", exact=True).check()
    dialog.get_by_role("button", name="Use ComicInfo.xml", exact=True).click()
    submit = dialog.get_by_role("button", name="Import reviewed file")
    expect(submit).to_be_disabled()
    dialog.get_by_role("button", name="Update preview").click()
    expect(dialog.get_by_text("Approved preview: My correction", exact=True)).to_be_visible()
    expect(submit).to_be_enabled()
    dialog.get_by_text("Changes to the XML documents").click()
    expect(dialog.get_by_text("Proposed: My correction", exact=True)).to_be_visible()
    assert not starts
    assert_no_axe_violations(
        page, name=f"manual-import-editor-{theme}", include=['[data-testid="issue-import-modal"]']
    )
    submit.click()
    confirm = page.get_by_role("dialog", name="Replace Issue File")
    confirm.get_by_role("button", name="Cancel").click()
    expect(submit).to_be_enabled()
    assert not starts
    submit.click()
    page.get_by_role("button", name="Replace File", exact=True).click()
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "40")
    assert starts[0]["metadata_approval"] == {
        "review_key": "b" * 64,
        "choices": {},
        "replace_file_id": 18,
        "editor": {
            "edits": {
                "title": {"source": "custom", "value": "My correction"},
                "tags": {"source": "ComicInfo.xml"},
            }
        },
    }


@pytest.mark.parametrize("theme,width", [("light", 1280), ("dark", 390), ("dark", 1280)])
def test_manual_import_reviews_fields_before_start(
    authed_page, seeded_server, theme, width, tmp_path
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": 1000})
    starts = []
    endpoint = "**/api/v1/issues/2/import-file"

    def preview(route):
        selected = route.request.post_data_json.get("choices", {}).get("issue.page_count")
        route.fulfill(
            headers={"X-Pullbox-Import-Target": "unowned"},
            json={
                "ready": bool(selected),
                "review_key": ("b" if selected else "a") * 64,
                "context_key": "c" * 64,
                "conflicts": [
                    {
                        "key": "issue.page_count",
                        "label": "Issue page count",
                        "selected": selected,
                        "note": "Archive page counts can include covers and extras.",
                        "options": [
                            {"source": "library", "value": "48", "selectable": True},
                            {"source": "ComicInfo.xml", "value": "54", "selectable": True},
                        ],
                    }
                ],
            },
        )

    def start(route):
        starts.append(route.request.post_data_json)
        route.fulfill(status=202, json={"issue_id": 2, "state": "running", "message": "Importing"})

    page.route(endpoint + "/metadata-preview", preview)
    page.route(endpoint + "/start", start)
    page.route(
        endpoint + "/progress",
        lambda route: route.fulfill(
            json={
                "issue_id": 2,
                "state": "running",
                "current_file_progress_pct": 40,
            }
        ),
    )
    page.goto(f"{seeded_server}/issues/2")
    page.evaluate("theme => applyTheme(theme)", theme)
    expect(page.locator("html")).to_have_attribute("data-theme", theme)
    page.evaluate("""() => Alpine.$data(document.querySelector('[data-testid="issue-detail-page"]'))
        .applyImportFileSelection({path:'/imports/fixture.cbz', name:'fixture.cbz', size:100})""")
    dialog = page.get_by_test_id("issue-import-modal")
    expect(dialog.get_by_text("Issue page count", exact=True)).to_be_visible()
    assert not starts
    button = dialog.get_by_role("button", name="Import reviewed file", exact=True)
    expect(button).to_be_disabled()
    dialog.get_by_role("radio", name="ComicInfo.xml: 54", exact=True).check()
    expect(button).to_be_enabled()
    button.focus()
    page.keyboard.press("Tab")
    assert dialog.evaluate("el => el.contains(document.activeElement)")
    assert_no_axe_violations(
        page, name=f"manual-import-review-{theme}", include=['[data-testid="issue-import-modal"]']
    )
    page.screenshot(path=tmp_path / f"bug8-review-{theme}-{width}.png")
    button.click()
    expect(dialog.get_by_role("progressbar")).to_have_attribute("aria-valuenow", "40")
    assert starts == [
        {
            "file_path": "/imports/fixture.cbz",
            "reviewed_target": "unowned",
            "move_to_library": True,
            "allow_resource_safety_exception": False,
            "metadata_approval": {
                "review_key": "b" * 64,
                "choices": {"issue.page_count": "ComicInfo.xml"},
            },
        }
    ]


@pytest.mark.parametrize(
    "theme,width,height", [("light", 1280, 720), ("dark", 390, 844), ("light", 844, 390)]
)
def test_long_manual_review_scrolls_between_visible_header_and_actions(
    authed_page, seeded_server, theme, width, height, tmp_path
):
    page = authed_page
    page.set_viewport_size({"width": width, "height": height})
    conflicts = [
        {
            "key": "issue.cover_date",
            "label": "Issue cover date",
            "options": [
                {"source": "library", "value": "2025-02-01", "selectable": True},
                {"source": "ComicInfo.xml", "value": "2024-12-?", "selectable": False},
            ],
        },
        {
            "key": "issue.page_count",
            "label": "Issue page count",
            "options": [
                {"source": "library", "value": "48", "selectable": True},
                {"source": "ComicInfo.xml", "value": "54", "selectable": True},
            ],
        },
        {
            "key": "issue.credits",
            "label": "Issue credits",
            "options": [
                {
                    "source": "library",
                    "value": "\n".join(f"Catalog creator {index} (artist)" for index in range(13)),
                    "selectable": True,
                },
                {"source": "ComicInfo.xml", "value": "Rafael Grampa (writer)", "selectable": True},
            ],
        },
    ]
    page.route(
        "**/api/v1/issues/2/import-file/metadata-preview",
        lambda route: route.fulfill(
            headers={"X-Pullbox-Import-Target": "unowned"},
            json={
                "ready": False,
                "review_key": "a" * 64,
                "context_key": "b" * 64,
                "conflicts": conflicts,
            },
        ),
    )
    page.goto(f"{seeded_server}/issues/2")
    page.evaluate("theme => applyTheme(theme)", theme)
    shell_scroll = page.locator("#content").evaluate("el => el.scrollTop")
    page.evaluate("""() => Alpine.$data(document.querySelector('[data-testid="issue-detail-page"]'))
        .applyImportFileSelection({path:'/imports/gargoyle-003.cbz', name:'gargoyle-003.cbz', size:183465435})""")
    modal = page.get_by_test_id("issue-import-modal")
    expect(modal.get_by_text("Issue credits", exact=True)).to_be_visible()
    panel = modal.get_by_role("dialog")
    expect(panel).to_be_in_viewport(ratio=1)
    header = panel.locator(":scope > .modal-header")
    footer = panel.locator(":scope > .modal-footer")
    body = panel.locator(":scope > .modal-body")
    expect(header).to_be_in_viewport(ratio=1)
    expect(footer).to_be_in_viewport(ratio=1)
    assert body.evaluate("el => el.scrollHeight > el.clientHeight && el.clientHeight > 40")
    header_before, footer_before = header.bounding_box(), footer.bounding_box()
    modal.get_by_role("radio", name="library: 2025-02-01", exact=True).check()
    modal.get_by_role("radio", name="ComicInfo.xml: 54", exact=True).check()
    modal.get_by_role("radio", name="library: Catalog creator 0", exact=False).check()
    assert body.evaluate("el => el.scrollTop > 0")
    assert header.bounding_box() == header_before
    assert footer.bounding_box() == footer_before
    assert page.locator("#content").evaluate("el => el.scrollTop") == shell_scroll
    button = footer.get_by_role("button", name="Import reviewed file", exact=True)
    expect(button).to_be_enabled()
    expect(button).to_be_in_viewport(ratio=1)
    page.screenshot(path=tmp_path / f"bug8-scroll-{theme}-{width}x{height}.png")
    footer.get_by_role("button", name="Close", exact=True).click()
    expect(modal).not_to_be_visible()
