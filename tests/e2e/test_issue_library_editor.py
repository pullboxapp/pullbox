"""The shared issue editor keeps the library and reviewed archive destinations distinct."""

import pytest
from playwright.sync_api import expect

from tests.e2e.accessibility import assert_no_axe_violations
from tests.e2e.test_issue_credit_editor import credit_issue as credit_issue

pytestmark = pytest.mark.e2e


def test_unowned_issue_edits_use_the_shared_controls_without_file_access(
    authed_page, seeded_server
):
    page = authed_page
    errors, archive, saves = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on(
        "request",
        lambda request: (
            archive.append(request.url) if "/metadata-editor/preview" in request.url else None
        ),
    )

    def library(route):
        if route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "a" * 64,
                "values": {"title": "Saved title"},
                "inherited_values": {"keywords": "Monsters\nNew York, NY"},
                "inherited_keyword_source": "stories",
                "source_labels": {"title": "Custom", "keywords": "Stories"},
                "protected_fields": ["title"],
            }
        )

    page.route("**/issues/2/metadata-editor/library", library)
    page.goto(f"{seeded_server}/issues/2")
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    expect(trigger).to_be_visible()
    trigger.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text("Library and comic file")).to_have_count(0)
    expect(dialog.get_by_text("Saved source: Stories", exact=True)).to_be_visible()
    keywords = dialog.get_by_label("New Keywords", exact=True)
    expect(keywords).to_have_value("Monsters\nNew York, NY")
    keywords.fill("History")
    dialog.get_by_role("button", name="Undo Keywords value change").click()
    expect(keywords).to_have_value("Monsters\nNew York, NY")
    title = dialog.get_by_label("New Title", exact=True)
    expect(title).to_be_disabled()
    expect(dialog.get_by_text("Saved source: Custom")).to_be_visible()
    dialog.get_by_role("button", name="Protect Title from refresh").click()
    title.fill("Draft title")
    dialog.get_by_role("button", name="Undo Title value change").click()
    expect(title).to_have_value("Saved title")
    title.fill("Revised title")
    expect(dialog.get_by_text("1 unsaved change", exact=True)).to_be_visible()
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Keep editing").click()
    expect(title).to_have_value("Revised title")
    dialog.get_by_role("button", name="Close editor").click()
    page.get_by_role("button", name="Discard changes").click()
    trigger.click()
    expect(title).to_be_disabled()
    expect(title).to_have_value("Saved title")
    dialog.get_by_role("button", name="Protect Title from refresh").click()
    title.fill("Saved without a comic")
    teams = dialog.get_by_label("Team name 1", exact=True)
    teams.fill("Titans")
    dialog.get_by_role("button", name="Protect Teams from refresh").click()
    dialog.get_by_role("button", name="Undo Teams value change").click()
    expect(teams).to_be_disabled()
    expect(teams).to_have_value("")
    dialog.get_by_label("Universe name 1", exact=True).fill("Earth")
    dialog.get_by_label("Universe designation 1", exact=True).fill("616")
    expect(dialog.get_by_text("3 unsaved changes", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).to_be_hidden()
    assert saves == [
        {
            "library_revision": "a" * 64,
            "edits": {
                "title": {"source": "custom", "value": "Saved without a comic", "protect": False},
                "teams": {"source": "clear", "protect": True},
                "universes": {
                    "source": "custom",
                    "value": [{"name": "Earth", "designation": "616"}],
                    "protect": False,
                },
            },
        }
    ]
    assert not archive and not errors


@pytest.mark.usefixtures("sync_disabled")
def test_hidden_featured_name_does_not_replace_character_choices(authed_page, seeded_server):
    page = authed_page
    remote = []

    def option(source, kind, name, proof):
        return {"kind": kind, "value": name, "selection": {"source": source, "proof": proof * 64}}

    def sources(route):
        if route.request.method == "POST":
            remote.append(True)
            row = {
                "source": "metron_api",
                "label": "Metron",
                "values": {"characters": "Logan\nStorm"},
                "proofs": {"characters": "9" * 64},
                "resource_ids": {"characters": ["73", "91"]},
                "featured_choices": [option("metron_api", "character", "Wolverine", "b")],
            }
        else:
            row = {
                "source": "gcd_local",
                "label": "GCD Local",
                "values": {},
                "featured_choices": [
                    option("gcd_local", "appearance", "Wolverine", "a"),
                    option("gcd_local", "appearance", "Skaar", "c"),
                ],
            }
        route.fulfill(json={"sources": [row], "can_fetch": True})

    page.route("**/issues/1/metadata-editor/sources", sources)
    page.route(
        "**/issues/1/metadata-editor/library",
        lambda r: r.fulfill(
            json={
                "revision": "a" * 64,
                "values": {},
                "source_labels": {},
                "protected_fields": [],
            }
        ),
    )
    page.route(
        "**/issues/1/metadata-editor/preview",
        lambda r: r.fulfill(
            json={
                "file_id": 1,
                "ready": True,
                "editor_fields": [
                    {
                        "key": "issue.main_character_or_team",
                        "options": [
                            {"source": "ComicInfo.xml", "value": "Saved lead", "proof": "f" * 64}
                        ],
                        "featured_choices": [
                            option("ComicInfo.xml", "team", "X-Men", "d"),
                            option("MetronInfo.xml", "character", "Logan", "e"),
                        ],
                    }
                ],
            }
        ),
    )
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    field = dialog.get_by_label("New Main character or team", exact=True)
    expect(dialog.get_by_role("button", name="Add character", exact=True)).to_be_visible()
    expect(field).to_have_count(0)
    assert not remote
    dialog.get_by_role("button", name="Fetch provider values").click()
    expect(dialog.get_by_text("Provider comparison finished.")).to_be_visible()
    expect(field).to_have_count(0)
    expect(
        dialog.get_by_role("button", name="Compare Main character or team sources")
    ).to_have_count(0)
    dialog.get_by_role("button", name="Compare Characters sources").click()
    dialog.get_by_role("menuitem", name="Metron: Logan Storm").click()
    cast = dialog.get_by_role("list", name="Issue characters")
    expect(cast.get_by_role("listitem")).to_have_count(2)
    expect(cast.locator("li > div > span")).to_have_text(["Logan", "Storm"])
    expect(field).to_have_count(0)
    with page.expect_request(
        lambda req: req.method == "PATCH" and req.url.endswith("/metadata-editor/library")
    ) as sent:
        dialog.get_by_role("button", name="Save changes").click()
    # Wait for the post-save page before the fixture restores sync settings.
    expect(dialog).to_be_hidden()
    page.wait_for_function("typeof readCsrfTokenFromBody === 'function'")
    assert sent.value.post_data_json["edits"] == {
        "characters": dict(
            source="custom",
            value="Logan\nStorm",
            protect=False,
            selection={"source": "metron_api", "proof": "9" * 64, "resource_ids": ["73", "91"]},
        ),
    }
    assert remote == [True]


def test_unowned_issue_review_preserves_summary(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    summary = dialog.get_by_label("New Summary", exact=True)
    original = summary.input_value()
    name = dialog.get_by_label("New Main character or team", exact=True)
    review = dialog.get_by_label("New Review", exact=True)
    expect(name).to_have_count(0)
    expect(dialog.locator("#issue-editor-value-description_kind")).to_have_count(0)
    review.fill("Fantastic art.\n\nA slow start.")
    lock = dialog.get_by_role("button", name="Protect Review from refresh")
    lock.click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(summary).to_have_value(original)
    expect(name).to_have_count(0)
    expect(review).to_have_value("Fantastic art.\n\nA slow start.")
    expect(review).to_be_disabled()
    lock.click()
    review.clear()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()


@pytest.mark.usefixtures("sync_disabled")
def test_library_flags_keep_color_without_manga_choices(authed_page, seeded_server):
    page = authed_page
    choice = {"source": "ComicInfo.xml", "value": "YesAndRightToLeft", "proof": "b" * 64}
    page.route(
        "**/issues/1/metadata-editor/preview",
        lambda r: r.fulfill(
            json={
                "file_id": 1,
                "ready": True,
                "editor_fields": [
                    {"key": "issue.manga", "options": [choice]},
                    {
                        "key": "issue.black_and_white",
                        "editable": True,
                        "options": [{**choice, "value": "No", "proof": "a" * 64}],
                    },
                ],
            }
        ),
    )
    page.route(
        "**/issues/1/metadata-editor/library",
        lambda r: r.continue_() if r.request.method == "GET" else r.fulfill(json={}),
    )
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_role("button", name="Compare Manga sources")).to_have_count(0)
    expect(dialog.locator("#issue-editor-value-manga")).to_have_count(0)
    dialog.get_by_role("button", name="Physical publication details").click()
    dialog.get_by_role("button", name="Compare Interior color sources").click()
    dialog.get_by_role("menuitem", name="ComicInfo.xml: Color (unspecified)").click()
    expect(dialog.locator("#issue-editor-value-interior_color")).to_contain_text(
        "Color (unspecified)"
    )
    # The save reloads the issue. Don't let teardown read the new page mid-navigation.
    with (
        page.expect_event("load"),
        page.expect_request(
            lambda req: req.method == "PATCH" and req.url.endswith("/metadata-editor/library")
        ) as sent,
    ):
        dialog.get_by_role("button", name="Save changes").click()
    assert sent.value.post_data_json["edits"] == {
        "interior_color": {
            "source": "custom",
            "value": "not_black_and_white",
            "protect": False,
            "selection": {"source": "ComicInfo.xml", "proof": "a" * 64},
        },
    }


def test_library_flags_save_reopen_and_clear_without_a_file(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    manga = dialog.locator("#issue-editor-value-manga")
    expect(dialog.locator("#issue-editor-value-black_and_white")).to_have_count(0)
    physical = dialog.get_by_role("button", name="Physical publication details", exact=True)
    expect(physical).to_have_attribute("aria-expanded", "false")
    color = dialog.locator("#issue-editor-value-interior_color")
    cover = dialog.locator("#issue-editor-value-cover_color")
    expect(manga).to_have_count(0)
    physical.click()
    cover.click()
    page.get_by_role("searchbox", name="Search options").fill("full")
    page.get_by_role("option", name="Full Color", exact=True).click()
    color.click()
    page.get_by_role("option", name="Black and White", exact=True).click()
    protect = dialog.get_by_role("button", name="Protect Interior color from refresh", exact=True)
    protect.click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(manga).to_have_count(0)
    expect(physical).to_have_attribute("aria-expanded", "false")
    physical.click()
    expect(color).to_contain_text("Black and White")
    expect(color).to_be_disabled()
    expect(cover).to_contain_text("Full Color")
    protect.click()
    for field in (color, cover):
        field.click()
        page.get_by_role("option", name="No value", exact=True).click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    physical.click()
    expect(color).to_contain_text("Choose a value")
    expect(cover).to_contain_text("Choose a value")
    expect(manga).to_have_count(0)


def test_unowned_issue_has_one_title_without_manga_volume(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    title = dialog.get_by_label("New Title", exact=True)
    original = title.input_value()
    expect(dialog.get_by_label("New Collection title", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Manga volume", exact=True)).to_have_count(0)
    title.fill("Vol. 2: The City & Beyond")
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(title).to_have_value("Vol. 2: The City & Beyond")
    expect(title).to_be_enabled()
    expect(dialog.get_by_label("New Manga volume", exact=True)).to_have_count(0)
    title.fill(original)
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()


@pytest.mark.usefixtures("sync_disabled")
def test_community_rating_only_displays_votes_for_selected_score(
    authed_page, seeded_server, credit_issue, browser_name
):
    from pullbox.database import get_session_factory
    from tests.e2e.conftest import _run_async_blocking
    from tests.integration.metadata_identity.test_issue_community_rating_editor import rated

    path, plan = credit_issue
    issue = plan.target.binding.metadata.issues[0].local_id
    count = 1 if browser_name == "chromium" else 12
    _run_async_blocking(rated(get_session_factory(), plan, path, count=count))
    before = path.read_bytes()
    page = authed_page
    page.goto(f"{seeded_server}/issues/{issue}")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    extra = dialog.get_by_role("button", name="Additional file fields", exact=True)
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    score = dialog.get_by_label("New Community rating", exact=True)
    edit.click()
    extra.click()
    dialog.get_by_role("button", name="Compare Community rating sources").click()
    dialog.get_by_role("menuitem", name="MetronInfo.xml: 4.5").click()
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    extra.click()
    votes = "1 vote" if count == 1 else "12 votes"
    saved = dialog.get_by_text(f"Saved source: MetronInfo.xml ({votes})", exact=True)
    expect(saved).to_be_visible()
    expect(score).to_have_value("4.5")
    score.fill("0")
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    extra.click()
    expect(saved).not_to_be_visible()
    expect(score).to_have_value("0")
    assert path.read_bytes() == before


def test_issue_story_and_reprint_lists_are_independent_of_title(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    extra = dialog.get_by_role("button", name="Additional file fields", exact=True)
    edit.click()
    title = dialog.get_by_label("New Title", exact=True)
    original = title.input_value()
    extra.click()
    stories = dialog.get_by_label("New Story titles", exact=True)
    reprints = dialog.get_by_label("New Reprints", exact=True)
    original_stories, original_reprints = stories.input_value(), reprints.input_value()
    stories.fill("Opening, Part I\nFinale")
    reprints.fill("Book, Vol. 1 #3\nFinale")
    lock = dialog.get_by_role("button", name="Protect Story titles from refresh")
    lock.click()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()
    edit.click()
    expect(title).to_have_value(original)
    extra.click()
    expect(stories).to_have_value("Opening, Part I\nFinale")
    expect(stories).to_be_disabled()
    expect(reprints).to_have_value("Book, Vol. 1 #3\nFinale")
    expect(reprints).to_be_editable()
    lock.click()
    stories.fill(original_stories)
    reprints.fill(original_reprints)
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()


def test_embedded_arcs_reopen_with_optional_positions_and_lock(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    edit.click()
    expect(dialog.get_by_label("New Crossover series", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Crossover position", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Crossover total", exact=True)).to_have_count(0)
    first = dialog.get_by_label("Arc name 1", exact=True)
    first.fill("Main event")
    dialog.get_by_label("Arc position 1", exact=True).fill("14")
    dialog.get_by_role("button", name="Add arc entry", exact=True).click()
    second = dialog.get_by_label("Arc name 2", exact=True)
    second.fill("Side story")
    dialog.get_by_role("button", name="Protect Story arcs from refresh").click()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()
    edit.click()
    expect(first).to_have_value("Main event")
    expect(first).to_be_disabled()
    expect(dialog.get_by_label("Arc position 1", exact=True)).to_have_value("14")
    expect(second).to_have_value("Side story")
    expect(dialog.get_by_label("Arc position 2", exact=True)).to_have_value("")
    # Both browsers use this seeded issue.
    dialog.get_by_role("button", name="Protect Story arcs from refresh").click()
    dialog.get_by_role("button", name="Remove arc 2", exact=True).click()
    dialog.get_by_role("button", name="Remove arc 1", exact=True).click()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()


def test_issue_verified_pages_are_separate_from_custom_links(authed_page, seeded_server):
    page = authed_page
    comicvine = "https://comicvine.gamespot.com/issue/4000-1181743/"
    metron = "https://metron.cloud/issue/absolute-superman-2025-21/"
    saved = []

    def library(route):
        if route.request.method == "PATCH":
            saved.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "c" * 64,
                "values": {},
                "protected_fields": [],
                "source_labels": {},
                "provider_links": [
                    {"namespace": "comicvine", "url": comicvine, "primary": True},
                    {"namespace": "metron", "url": metron, "primary": False},
                ],
            }
        )

    page.route("**/issues/2/metadata-editor/library", library)
    page.goto(f"{seeded_server}/issues/2")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    links = dialog.get_by_role("region", name="Reference links")
    expect(links.get_by_text("Saved source: Verified providers", exact=True)).to_be_visible()
    expect(links.get_by_role("link", name=metron)).to_have_attribute("href", metron)
    expect(links.get_by_label("Reference URL 1", exact=True)).to_have_value("")
    cv = links.get_by_label("Primary link: Comic Vine")
    expect(cv).to_be_checked()
    links.get_by_label("Primary link: Metron").check()
    expect(cv).not_to_be_checked()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()
    assert saved[0]["edits"] == {
        "web_links": {"source": "library", "protect": False, "primary_provider": "metron"}
    }


def test_issue_primary_link_follows_url_and_can_be_unset(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    extra = dialog.get_by_role("button", name="Additional file fields", exact=True)
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    lock = dialog.get_by_role("button", name="Protect Reference links from refresh")
    first = dialog.get_by_label("Primary link 1", exact=True)
    second = dialog.get_by_label("Primary link 2", exact=True)
    url = dialog.get_by_label("Reference URL 1", exact=True)

    def save_and_reopen():
        save.click()
        expect(dialog).to_be_hidden()
        edit.click()
        expect(extra).to_have_attribute("aria-expanded", "false")

    edit.click()
    expect(extra).to_have_attribute("aria-expanded", "false")
    expect(
        dialog.get_by_role("region", name="Reference links").get_by_label(
            "Reference URL 1", exact=True
        )
    ).to_be_visible()
    url.fill("https://publisher.example/edition")
    first.check()
    dialog.get_by_role("button", name="Add link entry", exact=True).click()
    dialog.get_by_label("Reference URL 2", exact=True).fill("https://writer.example/interview")
    second.check()
    expect(first).not_to_be_checked()
    dialog.get_by_role("button", name="Move link 2 up", exact=True).click()
    lock.click()
    save_and_reopen()
    expect(url).to_have_value("https://writer.example/interview")
    expect(first).to_be_checked()
    expect(first).to_be_disabled()
    expect(second).not_to_be_checked()
    lock.click()
    first.uncheck()
    save_and_reopen()
    expect(first).not_to_be_checked()
    expect(second).not_to_be_checked()
    dialog.get_by_role("button", name="Remove link 2", exact=True).click()
    dialog.get_by_role("button", name="Remove link 1", exact=True).click()
    save_and_reopen()
    expect(url).to_have_value("")
    expect(first).not_to_be_checked()


def test_issue_universe_pairs_reopen_in_order_without_a_file(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    extra = dialog.get_by_role("button", name="Additional file fields", exact=True)
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    lock = dialog.get_by_role("button", name="Protect Universes from refresh")
    first = dialog.get_by_label("Universe designation 1", exact=True)
    second = dialog.get_by_label("Universe designation 2", exact=True)
    edit.click()
    expect(extra).to_have_attribute("aria-expanded", "false")
    dialog.get_by_label("Universe name 1", exact=True).fill("Earth")
    first.fill("001")
    dialog.get_by_role("button", name="Add universe entry", exact=True).click()
    dialog.get_by_label("Universe name 2", exact=True).fill("Earth")
    second.fill("Prime")
    dialog.get_by_role("button", name="Move universe 2 up", exact=True).click()
    expect(first).to_have_value("Prime")
    lock.click()
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    expect(extra).to_have_attribute("aria-expanded", "false")
    expect(first).to_be_disabled()
    expect(first).to_have_value("Prime")
    expect(second).to_have_value("001")
    lock.click()
    dialog.get_by_role("button", name="Remove universe 1", exact=True).click()
    expect(first).to_have_value("001")
    dialog.get_by_role("button", name="Remove universe 1", exact=True).click()
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    expect(extra).to_have_attribute("aria-expanded", "false")
    expect(first).to_be_enabled()
    expect(first).to_have_value("")
    expect(dialog.get_by_label("Universe name 1", exact=True)).to_have_value("")


def test_library_labels_can_be_saved_and_locked_independently(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    tags = dialog.get_by_label("New Tags", exact=True)
    genres = dialog.get_by_label("New Genres", exact=True)
    keywords = dialog.get_by_label("New Keywords", exact=True)
    expect(tags).to_have_count(0)
    for name in ("Crime", "Noir"):
        genres.click()
        page.get_by_role("option", name=name, exact=True).click()
    genres.click()
    search = page.get_by_role("searchbox", name="Search or add a genre")
    search.fill("sci-fi")
    search.press("Enter")
    dialog.get_by_role("button", name="Remove Science Fiction", exact=True).click()
    genres.click()
    search.fill("Cozy mystery")
    page.get_by_role("option", name="Add Cozy mystery", exact=True).click()
    keywords.fill("Noir\nNew York, NY")
    dialog.get_by_role("button", name="Protect Keywords from refresh").click()
    dialog.get_by_role("button", name="Protect Genres from refresh").click()
    save = dialog.get_by_role("button", name="Save changes")
    save.click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(tags).to_have_count(0)
    expect(keywords).to_have_value("Noir\nNew York, NY")
    expect(keywords).to_be_disabled()
    expect(genres).to_be_disabled()
    for name in ("Crime", "Noir", "Cozy mystery"):
        expect(dialog.get_by_role("button", name=f"Remove {name}", exact=True)).to_be_disabled()
    expect(genres).to_be_disabled()
    dialog.get_by_role("button", name="Protect Keywords from refresh").click()
    keywords.clear()
    dialog.get_by_role("button", name="Protect Genres from refresh").click()
    for name in ("Crime", "Noir", "Cozy mystery"):
        dialog.get_by_role("button", name=f"Remove {name}", exact=True).click()
    save.click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(genres).to_be_enabled()
    expect(dialog.get_by_role("button", name="Remove Cozy mystery", exact=True)).to_have_count(0)
    expect(keywords).to_be_enabled()
    expect(keywords).to_have_value("")


def test_hidden_issue_fields_do_not_enter_library_edits(authed_page, seeded_server):
    page = authed_page
    saves = []
    hidden = {
        "series_groups": "Ultimate Universe Trades\nEvent books",
        "collection_title": "File edition",
        "tags": "Signed",
        "manga": "YesAndRightToLeft",
        "manga_volume": "007-B",
        "main_character_or_team": "Robin",
        "description_kind": "synopsis",
    }

    def library(route):
        if route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "a" * 64,
                "source_labels": {"series_groups": "ComicInfo.xml"},
                "protected_fields": list(hidden),
                "values": hidden,
            }
        )

    page.route("**/issues/2/metadata-editor/library", library)
    page.goto(f"{seeded_server}/issues/2")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    title = dialog.get_by_label("New Title", exact=True)
    expect(title).to_be_visible()
    for key in hidden:
        expect(dialog.locator(f"#issue-editor-value-{key}")).to_have_count(0)
    for label in (
        "Tags",
        "Manga",
        "Manga volume",
        "Main character or team",
        "Summary type",
        "Collection title",
        "Series groups",
    ):
        expect(dialog.get_by_label("New " + label, exact=True)).to_have_count(0)
        expect(dialog.get_by_role("button", name=f"Protect {label} from refresh")).to_have_count(0)
    title.fill("Volume 2: All Power to the People")
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()
    assert saves[0]["edits"] == {
        "title": {
            "source": "custom",
            "value": "Volume 2: All Power to the People",
            "protect": False,
        }
    }


def test_summary_legacy_number_requires_explicit_choice(authed_page, seeded_server):
    page = authed_page
    saves = []
    summary = "A complete synopsis.\n\nLEGACY #281"

    def library(route):
        if route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "a" * 64,
                "source_labels": {"description": "LOCG"},
                "protected_fields": [],
                "values": {"description": summary},
                "summary_legacy_number": "281",
            }
        )

    page.route("**/issues/2/metadata-editor/library", library)
    page.goto(f"{seeded_server}/issues/2")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    field = dialog.get_by_label("New Alternative issue number", exact=True)
    expect(field).to_have_value("")
    compare = dialog.get_by_role("button", name="Compare Alternative issue number sources")
    expect(compare).to_be_visible()
    description = dialog.get_by_label("New Summary", exact=True)
    description.fill("New text")
    expect(compare).to_be_hidden()
    dialog.get_by_role("button", name="Undo Summary value change").click()
    compare.click()
    dialog.get_by_role("menuitem", name="Legacy number from Summary: 281").click()
    expect(field).to_have_value("281")
    expect(description).to_have_value(summary)
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()
    assert saves[0]["edits"] == {
        "alternative_number": {"source": "custom", "value": "281", "protect": False}
    }


@pytest.mark.parametrize("legacy_position", ["003-B", "3"])
def test_story_arcs_inherit_confirmed_chapters_without_crossover_controls(
    authed_page, seeded_server, legacy_position
):
    page = authed_page
    errors, saves = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def library(route):
        if route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "a" * 64,
                "source_labels": {"story_arcs": "Tracked story arcs"},
                "protected_fields": [],
                "inherited_arcs": True,
                "arc_totals": {"Seven The Hard Way": 5},
                "structured": {"story_arcs": [{"name": "Seven The Hard Way", "position": 1}]},
                "values": {
                    "story_arcs": "Seven The Hard Way (position 1)",
                    "alternative_number": "0150-X",
                    "alternate_series": "Event",
                    "alternate_number": legacy_position,
                    "alternate_count": "18",
                },
            }
        )

    page.route("**/issues/2/metadata-editor/library", library)
    page.goto(f"{seeded_server}/issues/2")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_label("Arc name 1", exact=True)).to_have_value("Seven The Hard Way")
    expect(dialog.get_by_label("Arc position 1", exact=True)).to_have_value("1")
    expect(dialog.get_by_text("of 5", exact=True)).to_be_visible()
    expect(
        dialog.get_by_text(f"Library crossover (preserved): Event #{legacy_position} of 18")
    ).to_be_visible()
    compare = dialog.get_by_role("button", name="Compare Story arcs sources")
    if legacy_position == "3":
        compare.click()
        dialog.get_by_role("menuitem", name="Library crossover: Event #3 of 18").click()
        expect(dialog.get_by_label("Arc name 1", exact=True)).to_have_value("Event")
        expect(dialog.get_by_label("Arc position 1", exact=True)).to_have_value("3")
        expect(dialog.get_by_text("of 5", exact=True)).to_be_hidden()
    else:
        expect(compare).to_have_count(0)
    expect(dialog.get_by_label("New Alternative issue number", exact=True)).to_have_value("0150-X")
    dialog.get_by_role("button", name="Protect Story arcs from refresh").click()
    dialog.get_by_role("button", name="Save changes", exact=True).click()
    expect(dialog).to_be_hidden()
    assert saves[0]["edits"] == {
        "story_arcs": {
            "source": "custom",
            "value": [{"name": "Event", "position": 3}]
            if legacy_position == "3"
            else [{"name": "Seven The Hard Way", "position": 1}],
            "protect": True,
        }
    }
    assert not errors


def test_alternative_issue_number_keeps_suffix_and_zeros(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    field = dialog.get_by_label("New Alternative issue number", exact=True)
    field.fill("0150-X")
    undo = dialog.get_by_role("button", name="Undo Alternative issue number value change")
    undo.click()
    expect(field).to_have_value("")
    field.fill("0150-X")
    lock = dialog.get_by_role("button", name="Protect Alternative issue number from refresh")
    lock.click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(field).to_have_value("0150-X")
    expect(field).to_be_disabled()
    lock.click()
    field.clear()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()


def test_issue_notes_save_and_lock_without_changing_summary(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    summary = dialog.get_by_label("New Summary", exact=True)
    before = summary.input_value()
    notes = dialog.get_by_label("New Notes", exact=True)
    text = "Issue is a flip book.\n\nSee the back cover."
    notes.fill(text)
    lock = dialog.get_by_role("button", name="Protect Notes from refresh")
    lock.click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(notes).to_have_value(text)
    expect(notes).to_be_disabled()
    expect(summary).to_have_value(before)
    lock.click()
    notes.clear()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()


def test_inherited_physical_details_show_normal_choices_and_lock_independently(
    authed_page, seeded_server
):
    from pullbox.database import get_session_factory
    from pullbox.models import Issue, Series

    async def seed():
        async with get_session_factory().begin() as db:
            series = Series(
                title="Physical defaults",
                sort_title="Physical defaults",
                color="Color cover; black and white interior",
                paper_stock="glossy cover; matte paper interiors",
                dimensions='6.88" x 10.44"',
            )
            db.add(series)
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=1)
            db.add(issue)
            await db.flush()
            return issue.id

    iid = seeded_server.run_on_server(seed())
    page = authed_page
    page.goto(f"{seeded_server}/issues/{iid}")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    physical = dialog.get_by_role("button", name="Physical publication details")
    physical.click()
    save = dialog.get_by_role("button", name="Save changes")
    expect(save).to_be_disabled()
    for name, value in (
        ("Cover color", "Full Color"),
        ("Interior color", "Black and White"),
        ("Cover type", "Glossy"),
        ("Paper stock", "Matte"),
        ("Dimensions", "6.88 x 10.44 in"),
    ):
        expect(dialog.get_by_role("button", name=f"New {name}", exact=True)).to_have_text(value)
        expect(
            dialog.get_by_role("group", name=name, exact=True).get_by_text(
                "Saved source: Series", exact=True
            )
        ).to_be_visible()
    expect(dialog.get_by_text("Series suggests:", exact=False)).to_have_count(0)
    for name, source in (
        ("Issue designation", "Derived from library classification"),
        ("Publication type", "Series (derived from library classification)"),
    ):
        expect(
            dialog.get_by_role("group", name=name, exact=True).get_by_text(
                f"Saved source: {source}", exact=True
            )
        ).to_be_visible()
    dialog.get_by_role("button", name="Protect Interior color from refresh").click()
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    physical.click()
    interior = dialog.get_by_role("button", name="New Interior color", exact=True)
    expect(interior).to_be_disabled()
    expect(interior).to_have_text("Black and White")
    expect(dialog.get_by_role("button", name="New Cover color", exact=True)).to_be_enabled()
    expect(save).to_be_disabled()


def test_inherited_imprint_tracks_the_saved_issue_lock(authed_page, seeded_server):
    from pullbox.database import get_session_factory
    from pullbox.models import Imprint, Issue, Publisher, Series

    async def seed():
        async with get_session_factory().begin() as db:
            publisher = Publisher(name="DC Comics")
            db.add(publisher)
            await db.flush()
            label = Imprint(publisher_id=publisher.id, name="Vertigo Comics")
            db.add(label)
            await db.flush()
            series = Series(
                title="Inheritance",
                sort_title="Inheritance",
                binding="squarebound; trade paperback",
                publisher_id=publisher.id,
                imprint_id=label.id,
            )
            db.add(series)
            await db.flush()
            issue = Issue(series_id=series.id, issue_number=1)
            db.add(issue)
            await db.flush()
            return issue.id

    iid = seeded_server.run_on_server(seed())
    page = authed_page
    page.goto(f"{seeded_server}/issues/{iid}")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    imprint = dialog.get_by_label("New Imprint", exact=True)
    physical = dialog.get_by_role("button", name="Physical publication details")
    physical.click()
    binding = dialog.get_by_role("button", name="New Binding", exact=True)
    expect(binding).to_have_text("Trade Paperback")
    expect(dialog.get_by_role("button", name="New Construction", exact=True)).to_have_text(
        "Squarebound"
    )
    expect(
        dialog.get_by_role("group", name="Binding", exact=True).get_by_text(
            "Saved source: Series", exact=True
        )
    ).to_be_visible()
    binding.click()
    expect(page.get_by_role("option", name="Trade Paperback", exact=True)).to_have_count(1)
    expect(page.get_by_role("option", name="Series: Trade Paperback")).to_have_count(0)
    page.get_by_role("option", name="Hardcover", exact=True).click()
    dialog.get_by_role("button", name="Undo Binding value change").click()
    expect(binding).to_have_text("Trade Paperback")
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    dialog.get_by_role("button", name="Protect Binding from refresh").click()
    expect(binding).to_have_text("Trade Paperback")
    expect(binding).to_be_disabled()
    exceptions = dialog.get_by_role("button", name="Series overrides", exact=True)
    expect(imprint).to_be_hidden()
    exceptions.click()
    expect(imprint).to_have_value("Vertigo")
    expect(dialog.get_by_text("Inherited from series:", exact=False)).to_have_count(0)
    imprint.fill("A different imprint")
    imprint.clear()
    for locked in (True, False):
        dialog.get_by_role("button", name="Protect Imprint from refresh").click()
        dialog.get_by_role("button", name="Save changes").click()
        expect(dialog).not_to_be_visible()
        edit.click()
        exceptions.click()
        expect(imprint).to_have_value("" if locked else "Vertigo")
        expect(imprint).to_be_enabled(enabled=not locked)
        physical.click()
        expect(binding).to_have_text("Trade Paperback")
        expect(binding).to_be_disabled()


def test_issue_imprint_and_frequency_save_separately(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    imprint = dialog.get_by_label("New Imprint", exact=True)
    frequency = dialog.get_by_role("button", name="New Publication frequency", exact=True)
    wording = dialog.get_by_label("Printed frequency", exact=True)
    exceptions = dialog.get_by_role("button", name="Series overrides", exact=True)
    physical = dialog.get_by_role("button", name="Physical publication details", exact=True)
    exceptions.click()
    expect(dialog.get_by_label("New Publication frequency", exact=True)).to_have_count(0)
    imprint.fill("Night Line")
    physical.click()
    frequency.click()
    search = page.get_by_role("searchbox", name="Search options")
    search.fill("Month")
    page.get_by_role("option", name="Monthly", exact=True).click()
    expect(frequency).to_have_text("Monthly")
    frequency.click()
    page.get_by_role("option", name="Custom wording", exact=True).click()
    expect(wording).to_be_focused()
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    wording.fill("Monthly except July")
    lock = dialog.get_by_role("button", name="Protect Imprint from refresh")
    lock.click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    exceptions.click()
    expect(imprint).to_have_value("Night Line")
    expect(imprint).to_be_disabled()
    physical.click()
    expect(frequency).to_have_text("Custom wording")
    expect(wording).to_have_value("Monthly except July")
    expect(frequency).to_be_enabled()
    frequency.click()
    page.get_by_role("option", name="Quarterly", exact=True).click()
    expect(wording).to_have_count(0)
    dialog.get_by_role("button", name="Undo Publication frequency value change").click()
    expect(wording).to_have_value("Monthly except July")
    protect = dialog.get_by_role("button", name="Protect Publication frequency from refresh")
    protect.click()
    expect(frequency).to_be_disabled()
    expect(wording).to_be_disabled()
    protect.click()
    lock.click()
    imprint.clear()
    frequency.click()
    page.get_by_role("option", name="No value", exact=True).click()
    expect(wording).to_have_count(0)
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()


def test_indicia_and_brands_reopen_as_independent_library_fields(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    publisher = dialog.get_by_label("New Indicia publisher", exact=True)
    brands = dialog.get_by_label("New Cover brands", exact=True)
    publisher.fill("Marvel Publishing Inc.")
    brands.fill("Marvel [in horizontal box]\nSecond, Inc.")
    protect = dialog.get_by_role("button", name="Protect Cover brands from refresh")
    protect.click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()
    edit.click()
    expect(publisher).to_have_value("Marvel Publishing Inc.")
    expect(brands).to_have_value("Marvel [in horizontal box]\nSecond, Inc.")
    expect(brands).to_be_disabled()
    protect.click()
    brands.clear()
    publisher.clear()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).not_to_be_visible()


def test_catalog_pages_display_uncertainty_and_reopen(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    field = dialog.get_by_label("New Catalog page count", exact=True)
    field.fill("32.125?")
    dialog.get_by_role("button", name="Protect Catalog page count from refresh").click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(page.get_by_test_id("issue-catalog-pages")).to_have_text("32.125 (uncertain)")
    edit.click()
    expect(field).to_have_value("32.125?")
    expect(field).to_be_disabled()
    dialog.get_by_role("button", name="Protect Catalog page count from refresh").click()
    field.clear()
    dialog.get_by_role("button", name="Save changes").click()
    expect(page.get_by_test_id("issue-catalog-pages")).to_have_text("Unknown")


def test_publication_date_saved_label_survives_reopening(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    printed = dialog.get_by_label("New Publication date", exact=True)
    printed.fill("December 2009")
    dialog.get_by_role("button", name="Save changes").click()
    expect(page.get_by_test_id("issue-publication-date")).to_have_text("Publication date: Dec 2009")
    edit.click()
    expect(printed).to_have_value("December 2009")
    printed.clear()
    dialog.get_by_role("button", name="Save changes").click()
    expect(page.get_by_test_id("issue-publication-date")).to_have_count(0)


def test_book_number_and_distribution_override(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    physical = dialog.get_by_role("button", name="Physical publication details", exact=True)
    overrides = dialog.get_by_role("button", name="Series overrides", exact=True)
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    designation = dialog.get_by_role("button", name="New Volume designation", exact=True)
    number = dialog.get_by_label("New Volume number", exact=True)
    distribution = dialog.get_by_role("button", name="New Distribution", exact=True)
    lock = dialog.get_by_role("button", name="Protect Volume number from refresh", exact=True)
    edit.click()
    physical.click()
    expect(dialog.get_by_label("New Series volume", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Total volumes", exact=True)).to_have_count(0)
    designation.click()
    page.get_by_role("searchbox", name="Search options").fill("book")
    page.get_by_role("option", name="Book", exact=True).click()
    expect(save).to_be_disabled()
    number.fill("0")
    expect(save).to_be_disabled()
    number.fill("2")
    lock.click()
    expect(designation).to_be_disabled()
    overrides.click()
    distribution.click()
    page.get_by_role("option", name="Promotional", exact=True).click()
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    physical.click()
    expect(designation).to_have_text("Book")
    expect(number).to_have_value("2")
    expect(number).to_be_disabled()
    lock.click()
    number.fill("3")
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    physical.click()
    expect(number).to_have_value("3")
    expect(designation).to_have_text("Book")
    expect(designation).to_be_enabled()
    designation.click()
    page.get_by_role("option", name="No value", exact=True).click()
    number.clear()
    overrides.click()
    expect(distribution).to_have_text("Promotional")
    distribution.click()
    page.get_by_role("option", name="No value", exact=True).click()
    save.click()
    expect(dialog).to_be_hidden()


def test_issue_edition_fields_save_without_an_archive(authed_page, seeded_server):
    page = authed_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    values = {
        "Cover prices": "3.99 USD\n4.99 CAD",
        "Distributor SKU": "001a-A/13",
        "ISBN": "0-306-40615-2",
        "UPC": "036000291452 00111",
        "GTIN": "036000291452",
    }
    physical = dialog.get_by_role("button", name="Physical publication details", exact=True)
    expect(dialog.get_by_role("button", name="New Publishing format", exact=True)).to_have_count(0)
    expect(dialog.get_by_label("New Dimensions", exact=True)).to_be_hidden()
    physical.click()
    for label in ("Variant name", "Printing"):
        expect(dialog.get_by_label(f"New {label}", exact=True)).to_have_count(0)
        expect(dialog.get_by_role("button", name=f"Protect {label} from refresh")).to_have_count(0)
    size = dialog.get_by_role("button", name="New Dimensions", exact=True)
    size.click()
    page.get_by_role("option", name="Custom measurements", exact=True).click()
    measurement = dialog.get_by_label("Width and height", exact=True)
    expect(measurement).to_be_visible()
    measurement.fill('6 5/8" by 10 3/16"')
    size_lock = dialog.get_by_role("button", name="Protect Dimensions from refresh")
    size_lock.click()
    for name, value in values.items():
        dialog.get_by_label("New " + name, exact=True).fill(value)
    materials = {"Paper stock": "Glossy", "Cover type": "Foil", "Issue designation": "Annual"}
    for name, value in materials.items():
        dialog.get_by_role("button", name="New " + name, exact=True).click()
        page.get_by_role("searchbox", name="Search options").fill(value[:4])
        page.get_by_role("option", name=value, exact=True).click()
        dialog.get_by_role("button", name=f"Protect {name} from refresh").click()
    dialog.get_by_role("button", name="Protect UPC from refresh").click()
    expect(dialog.get_by_text("Edition format", exact=True)).to_have_count(0)
    for name in ("Type", "Issue type", "Series type"):
        expect(dialog.get_by_role("button", name="New " + name, exact=True)).to_have_count(0)
    binding = dialog.get_by_role("button", name="New Binding", exact=True)
    binding.click(timeout=4000)
    page.get_by_role("searchbox", name="Search options").fill("trade")
    page.get_by_role("option", name="Trade Paperback", exact=True).click()
    dialog.get_by_role("button", name="Protect Binding from refresh").click()
    dialog.get_by_role("button", name="Protect Distributor SKU from refresh").click()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).to_be_hidden()
    edit.click()
    physical.click()
    for name, value in values.items():
        expect(dialog.get_by_label("New " + name, exact=True)).to_have_value(value)
    expect(measurement).to_have_value("6 5/8 x 10 3/16 in")
    expect(measurement).to_be_disabled()
    expect(size).to_be_disabled()
    size_lock.click()
    size.click()
    page.get_by_role("option", name="Digest", exact=True).click()
    expect(measurement).to_be_hidden()
    dialog.get_by_role("button", name="Undo Dimensions value change").click()
    expect(measurement).to_have_value("6 5/8 x 10 3/16 in")
    measurement.clear()
    expect(dialog.get_by_role("button", name="Save changes")).to_be_disabled()
    size.click()
    page.get_by_role("option", name="No value", exact=True).click()
    for name, value in materials.items():
        picker = dialog.get_by_role("button", name="New " + name, exact=True)
        expect(picker).to_have_text(value)
        expect(picker).to_be_disabled()
        dialog.get_by_role("button", name=f"Protect {name} from refresh").click()
        picker.click()
        page.get_by_role("option", name="No value", exact=True).click()
    expect(dialog.get_by_label("New UPC", exact=True)).to_be_disabled()
    expect(binding).to_be_disabled()
    expect(binding).to_have_text("Trade Paperback")
    dialog.get_by_role("button", name="Protect Binding from refresh").click()
    binding.click()
    page.get_by_role("option", name="No value", exact=True).click()
    expect(dialog.get_by_label("New Distributor SKU", exact=True)).to_be_disabled()
    dialog.get_by_role("button", name="Protect Distributor SKU from refresh").click()
    dialog.get_by_role("button", name="Protect UPC from refresh").click()
    for name in values:
        dialog.get_by_label("New " + name, exact=True).clear()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).to_be_hidden()
    assert not errors


@pytest.mark.parametrize(
    "label,value",
    [
        ("Distributor SKU", "001a-B/2026.12-Variant"),
        ("Binding", "Hardcover"),
        ("Publication type", "Graphic Novel"),
        ("Dimensions", "Standard Modern Age US"),
        ("Paper stock", "Glossy"),
        ("Cover type", "Glossy Cardstock"),
        ("Edition", "Omnibus"),
        ("Construction", "Case Bound"),
        ("Cover color", "Grayscale"),
    ],
)
def test_library_only_edit_uses_library_save_even_for_a_comic_with_a_file(
    authed_page, seeded_server, label, value
):
    page = authed_page
    page.route(
        "**/issues/1/metadata-editor/preview",
        lambda route: route.fulfill(json={"file_id": 1, "ready": True, "editor_fields": []}),
    )
    page.goto(f"{seeded_server}/issues/1")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    physical = dialog.get_by_role("button", name="Physical publication details", exact=True)
    dropdown = label != "Distributor SKU"
    if dropdown:
        physical.click()
    field = (
        dialog.get_by_role("button", name=f"New {label}", exact=True)
        if dropdown
        else dialog.get_by_label(f"New {label}", exact=True)
    )
    if label == "Publication type":
        expect(field).to_contain_text("Single Issue")
    elif dropdown:
        expect(field).to_contain_text("Choose a value")
    else:
        expect(field).to_have_value("")
    actions = []

    def record_action(req):
        if "/issues/1/metadata-editor/" in req.url and req.method != "GET":
            actions.append((req.method, req.url.split("/")[-1]))

    page.on("request", record_action)
    if dropdown:
        field.click()
        page.get_by_role("searchbox", name="Search options").fill(value[:5])
        page.get_by_role("option", name=value, exact=True).click()
    else:
        field.fill(value)
    save = dialog.get_by_role("button", name="Save changes")
    save.click()
    expect(dialog).to_be_hidden()
    assert actions == [("PATCH", "library")]
    edit.click()
    if dropdown:
        physical.click()
    if dropdown:
        expect(field).to_contain_text(value)
    else:
        expect(field).to_have_value(value)
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    assert actions == [("PATCH", "library"), ("POST", "preview")]
    actions.clear()
    if dropdown:
        field.click()
        page.get_by_role("option", name="No value", exact=True).click()
    else:
        field.clear()
    save.click()
    expect(dialog).to_be_hidden()
    assert actions == [("PATCH", "library")]


def test_alternative_number_conflict_requires_an_explicit_library_choice(
    authed_page, seeded_server
):
    page = authed_page
    saves, other, errors = [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def library(route):
        if route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "a" * 64,
                "values": {"alternative_number": "688"},
                "source_labels": {},
                "protected_fields": [],
                "number_conflict": {
                    "alternative": "688",
                    "legacy": "0688",
                    "alternative_locked": False,
                    "legacy_locked": True,
                    "legacy_selectable": True,
                },
            }
        )

    page.on(
        "request",
        lambda r: (
            other.append(r.url)
            if "/metadata-editor/" in r.url and not r.url.endswith("/library")
            else None
        ),
    )
    page.route("**/issues/1/metadata-editor/library", library)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_role("radio", name="Alternative issue number: 688")).to_be_visible()
    expect(dialog.get_by_label("New Alternative issue number", exact=True)).to_be_hidden()
    save = dialog.get_by_role("button", name="Save changes")
    expect(save).to_be_disabled()
    dialog.get_by_role("radio", name="Previous legacy number: 0688 (protected)").check()
    save.click()
    expect(dialog).to_be_hidden()
    assert saves == [{"library_revision": "a" * 64, "number_choice": "legacy"}]
    assert not errors and not other


def test_alternative_number_and_cutoff_reopen_with_independent_locks(authed_page, seeded_server):
    page = authed_page
    page.goto(f"{seeded_server}/issues/2")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    number = dialog.get_by_label("New Alternative issue number", exact=True)
    expect(dialog.get_by_label("New Legacy number", exact=True)).to_have_count(0)
    cutoff = dialog.get_by_label("New Final order cutoff", exact=True)
    expect(cutoff).to_have_attribute("type", "date")
    number.fill("007-B")
    cutoff.fill("2024-02-29")
    dialog.get_by_role("button", name="Protect Alternative issue number from refresh").click()
    save = dialog.get_by_role("button", name="Save changes")
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    expect(number).to_have_value("007-B")
    expect(number).to_be_disabled()
    expect(cutoff).to_have_value("2024-02-29")
    cutoff.clear()
    dialog.get_by_role("button", name="Protect Final order cutoff from refresh").click()
    dialog.get_by_role("button", name="Protect Alternative issue number from refresh").click()
    number.clear()
    save.click()
    expect(dialog).to_be_hidden()
    edit.click()
    expect(number).to_have_value("")
    expect(number).to_be_enabled()
    expect(cutoff).to_have_value("")
    expect(cutoff).to_be_disabled()
    # The seeded library is shared by both browsers in this module.
    dialog.get_by_role("button", name="Protect Final order cutoff from refresh").click()
    save.click()
    expect(dialog).to_be_hidden()


def test_publication_date_only_saves_to_library_and_preserves_both_dates(
    authed_page, seeded_server
):
    page = authed_page
    proof = "c" * 64
    saves = []

    def library(route):
        if route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "a" * 64,
                "values": {"cover_date": "2009-12-01", "store_date": "2009-10-21"},
                "source_labels": {},
                "protected_fields": [],
            }
        )

    page.route("**/issues/1/metadata-editor/library", library)
    page.route(
        "**/issues/1/metadata-editor/sources",
        lambda route: route.fulfill(
            json={
                "sources": [
                    {
                        "source": "gcd_local",
                        "label": "GCD Local",
                        "values": {"publication_date": "December 2009"},
                        "proofs": {"publication_date": proof},
                    }
                ],
                "can_fetch": False,
            }
        ),
    )
    page.route(
        "**/issues/1/metadata-editor/preview",
        lambda route: route.fulfill(json={"file_id": 1, "ready": True, "editor_fields": []}),
    )
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    dialog.get_by_role("button", name="Compare Publication date sources").click(timeout=4000)
    dialog.get_by_role("menuitem", name="GCD Local: December 2009").click()
    expect(dialog.get_by_label("New Publication date", exact=True)).to_have_value("December 2009")
    expect(dialog.get_by_label("New Cover date", exact=True)).to_have_value("2009-12-01")
    expect(dialog.get_by_label("New Store date", exact=True)).to_have_value("2009-10-21")
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).to_be_hidden()
    assert saves[0]["edits"] == {
        "publication_date": {
            "source": "custom",
            "value": "December 2009",
            "protect": False,
            "selection": {"source": "gcd_local", "proof": proof},
        }
    }


@pytest.mark.parametrize("frequency", ["Monthly", "monthly except semi-monthly in July and August"])
def test_issue_edition_choices_label_only_edition_fields_and_sign_the_selection(
    authed_page, seeded_server, frequency
):
    page = authed_page
    label = "GCD Local (Direct Edition)"
    proof = "c" * 64
    page.route(
        "**/issues/2/metadata-editor/sources",
        lambda route: route.fulfill(
            json={
                "sources": [
                    {
                        "source": "gcd_local",
                        "label": "GCD Local",
                        "field_labels": {"prices": label, "upc": label},
                        "values": {
                            "prices": "2.99 USD",
                            "upc": "75960605963804111",
                            "content_rating": "Parental Advisory",
                            "indicia_publisher": "Marvel Publishing Inc.",
                            "publication_frequency": frequency,
                            "cover_brands": "Marvel [in horizontal box]",
                            "keywords": "New York, NY",
                            "variant_name": "Direct Edition",
                        },
                        "proofs": {
                            "prices": proof,
                            "upc": "b" * 64,
                            "content_rating": "d" * 64,
                            "indicia_publisher": "e" * 64,
                            "publication_frequency": "a" * 64,
                            "cover_brands": "f" * 64,
                            "keywords": "7" * 64,
                            "variant_name": "8" * 64,
                        },
                    }
                ],
                "can_fetch": False,
            }
        ),
    )
    page.route(
        "**/issues/2/metadata-editor/library",
        lambda route: route.fulfill(
            json={
                "revision": "a" * 64,
                "values": {},
                "source_labels": {},
                "protected_fields": [],
                "publication_options": {"publication_frequency": {"Monthly": "Monthly"}},
            }
        ),
    )
    page.goto(f"{seeded_server}/issues/2")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_role("button", name="Physical publication details", exact=True).click()
    expect(dialog.get_by_role("button", name="Compare Variant name sources")).to_have_count(0)
    for name, prefix, value in (
        ("Content rating", "GCD Local", "Parental Advisory"),
        ("Indicia publisher", "GCD Local", "Marvel Publishing Inc."),
        ("Publication frequency", "GCD Local", frequency),
        ("Cover brands", "GCD Local", "Marvel [in horizontal box]"),
        ("Keywords", "GCD Local", "New York, NY"),
        ("UPC", label, "75960605963804111"),
        ("Cover prices", label, "2.99 USD"),
    ):
        dialog.get_by_role("button", name=f"Compare {name} sources").click()
        option = dialog.get_by_role("menuitem", name=f"{prefix}: {value}", exact=True)
        expect(option).to_be_visible()
        option.click()
        control = dialog.get_by_label(f"New {name}", exact=True)
        if name == "Publication frequency":
            expect(control).to_have_text(value if value == "Monthly" else "Custom wording")
            if value != "Monthly":
                expect(dialog.get_by_label("Printed frequency", exact=True)).to_have_value(value)
        else:
            expect(control).to_have_value(value)
    dialog.get_by_label("New UPC", exact=True).fill("036000291452")
    with page.expect_request(
        lambda req: req.method == "PATCH" and req.url.endswith("/metadata-editor/library")
    ) as sent:
        dialog.get_by_role("button", name="Save changes").click()
    edits = sent.value.post_data_json["edits"]
    assert edits["prices"]["selection"] == {"source": "gcd_local", "proof": proof}
    assert edits["indicia_publisher"]["selection"] == {"source": "gcd_local", "proof": "e" * 64}
    assert edits["publication_frequency"]["value"] == frequency
    assert edits["publication_frequency"]["selection"] == {"source": "gcd_local", "proof": "a" * 64}
    assert edits["cover_brands"]["selection"] == {"source": "gcd_local", "proof": "f" * 64}
    assert edits["keywords"]["selection"] == {"source": "gcd_local", "proof": "7" * 64}
    assert not {"variant_name", "printing"} & edits.keys()
    assert "selection" not in edits["upc"]


def test_reselecting_identical_locked_credits_corrects_the_source(authed_page, seeded_server):
    page = authed_page
    saves = []
    value = "Daniel Way | writer\nSteve Dillon | artist"

    def library(route):
        if route.request.method == "PATCH":
            saves.append(route.request.post_data_json)
        route.fulfill(
            json={
                "revision": "a" * 64,
                "values": {"credits": value},
                "creator_options": {
                    "roles": {"issue": {"writer": "Writer"}},
                    "profiles": [],
                    "assigned": {},
                    "revision": "f" * 64,
                },
                "source_labels": {"credits": "GCD Local" if saves else "Custom"},
                "protected_fields": ["credits"],
            }
        )

    page.route("**/issues/2/metadata-editor/library", library)
    page.route(
        "**/issues/2/metadata-editor/sources",
        lambda route: route.fulfill(
            json={
                "sources": [
                    {
                        "source": "gcd_local",
                        "label": "GCD Local",
                        "values": {"credits": value},
                        "proofs": {"credits": "e" * 64},
                    }
                ],
                "can_fetch": False,
            }
        ),
    )
    page.goto(f"{seeded_server}/issues/2")
    trigger = page.get_by_role("button", name="Edit metadata", exact=True)
    trigger.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    lock = dialog.get_by_role("button", name="Protect Creator credits from refresh")
    compare = dialog.get_by_role("button", name="Compare Creator credits sources")
    option = dialog.get_by_role("menuitem", name="GCD Local: Daniel Way")
    credits = dialog.get_by_role("button", name="Edit credit: Daniel Way")
    expect(credits).to_be_disabled()
    lock.click()
    compare.click()
    option.click()
    expect(dialog.get_by_text("Selected source: GCD Local")).to_be_visible()
    credits.click()
    dialog.get_by_label("Credited as").fill("A manual correction")
    dialog.get_by_role("button", name="Apply credit").click()
    expect(dialog.get_by_text("Selected source: GCD Local")).to_have_count(0)
    dialog.get_by_role("button", name="Undo Creator credits value change").click()
    expect(dialog.get_by_text("Saved source: Custom")).to_be_visible()
    compare.click()
    option.click()
    lock.click()
    expect(credits).to_be_disabled()
    expect(dialog.get_by_role("button", name="Edit credit: Steve Dillon")).to_be_visible()
    expect(dialog.get_by_text("1 unsaved change", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog).to_be_hidden()
    assert saves[0]["edits"] == {
        "credits": {
            "source": "custom",
            "value": value,
            "protect": True,
            "selection": {"source": "gcd_local", "proof": "e" * 64},
        }
    }
    trigger.click()
    expect(dialog.get_by_text("Saved source: GCD Local")).to_be_visible()
    expect(credits).to_be_disabled()


def test_single_content_rating_preserves_provider_wording(authed_page, seeded_server):
    page = authed_page
    errors, previews = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.route(
        "**/issues/1/metadata-editor/sources",
        lambda route: route.fulfill(
            json={
                "sources": [
                    {
                        "source": "gcd_local",
                        "label": "GCD Local",
                        "values": {"content_rating": "Rated T+ (Teen Plus)"},
                        "proofs": {"content_rating": "a" * 64},
                    }
                ],
                "can_fetch": False,
            }
        ),
    )

    def preview(route):
        edits = route.request.post_data_json["edits"]
        previews.append(edits)
        route.fulfill(
            json={
                "file_id": 1,
                "file_name": "Rating.cbz",
                "ready": True,
                "editor_changed": bool(edits),
                "editor_file_revision": "a" * 64,
                "changes": [],
                "editor_fields": [],
                "conflicts": [],
            }
        )

    page.route("**/issues/1/metadata-editor/preview", preview)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_role("button", name="Compare Content rating sources").click(timeout=5000)
    dialog.get_by_role("menuitem", name="GCD Local: Rated T+ (Teen Plus)").click()
    expect(dialog.get_by_label("New Content rating", exact=True)).to_have_value("Teen Plus")
    expect(dialog.locator("#issue-age-classification")).to_have_count(0)
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    expect(dialog.locator("#issue-xml-rating")).to_have_count(0)
    dialog.get_by_role("button", name="Save changes").click()
    expect(dialog.get_by_role("button", name="Back", exact=True)).to_be_visible()
    assert previews[-1] == {
        "content_rating": {
            "source": "custom",
            "value": "Rated T+ (Teen Plus)",
            "protect": False,
            "selection": {"source": "gcd_local", "proof": "a" * 64},
        },
    }
    dialog.get_by_role("button", name="Back", exact=True).click()
    dialog.get_by_label("New Content rating", exact=True).fill("Ages 13+")
    expect(dialog.get_by_text("File ratings will stay unchanged.", exact=False)).to_be_visible()
    assert not errors


def test_adult_rating_confirmation_is_explicit_and_back_discards_it(authed_page, seeded_server):
    page = authed_page
    writes = []

    def preview(route):
        changed = bool(route.request.post_data_json["edits"])
        route.fulfill(
            json={
                "file_id": 1,
                "file_name": "Rating.cbz",
                "ready": True,
                "editor_changed": changed,
                "editor_file_revision": "a" * 64,
                "review_key": "b" * 64,
                "changes": [],
                "editor_fields": [],
                "conflicts": [],
                "rating_confirmation": "Adults Only" if changed else None,
                "editor_direct_save": False,
            }
        )

    def write(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=409, json={"detail": "Stopped after confirming"})

    page.route("**/issues/1/metadata-editor/preview", preview)
    page.route("**/issues/1/metadata-editor/write", write)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    dialog.get_by_label("New Content rating", exact=True).fill("Adults Only")
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    save = dialog.get_by_role("button", name="Save changes")
    save.click()
    confirm = dialog.get_by_role("button", name="Confirm adult ratings and apply")
    expect(confirm).to_be_visible()
    expect(dialog.get_by_text("ComicInfo.xml: Adults Only 18+")).to_be_visible()
    expect(dialog.get_by_text("MetronInfo.xml: Adult", exact=True)).to_be_visible()
    dialog.get_by_role("button", name="Back", exact=True).click()
    assert not writes
    save.click()
    with page.expect_request("**/metadata-editor/write"):
        confirm.click()
    assert writes[0]["confirmed_rating"] == "Adults Only"


def test_closing_during_issue_file_check_cannot_submit_the_edit(authed_page, seeded_server):
    page = authed_page
    pending, writes = [], []
    plan = {
        "file_id": 1,
        "file_name": "Batman.cbz",
        "ready": True,
        "editor_file_revision": "a" * 64,
        "review_key": "b" * 64,
        "changes": [],
        "editor_fields": [],
    }

    def check(route):
        if route.request.post_data_json["edits"]:
            pending.append(route)
        else:
            route.fulfill(json=plan)

    def write(route):
        writes.append(route.request.post_data_json)
        route.abort()

    page.route("**/issues/1/metadata-editor/preview", check)
    page.route("**/issues/1/metadata-editor/write", write)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    dialog.get_by_label("New Title", exact=True).fill("Draft title")
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    with page.expect_request("**/metadata-editor/preview"):
        save.click()
    page.keyboard.press("Escape")
    page.get_by_role("button", name="Keep editing").click()
    pending.pop().fulfill(json={**plan, "editor_changed": True, "editor_direct_save": True})
    expect(save).to_be_enabled()
    expect(dialog.get_by_label("New Title", exact=True)).to_have_value("Draft title")
    assert not writes


def test_publisher_id_removal_requires_a_fresh_confirmation(authed_page, seeded_server):
    page = authed_page
    writes = []

    def preview(route):
        selected = route.request.post_data_json.get("series_choices", {}).get("series.publisher")
        route.fulfill(
            json={
                "file_id": 1,
                "file_name": "Example.cbz",
                "editor_file_revision": "a" * 64,
                "review_key": "b" * 64,
                "ready": bool(selected),
                "editor_changed": bool(selected),
                "editor_fields": [],
                "changes": [],
                "unchanged": False,
                "publisher_id_removal": {"id": "18", "brand": "Skybound", "publisher": "Image"}
                if selected
                else None,
                "conflicts": [
                    {
                        "key": "series.publisher",
                        "label": "Series publisher",
                        "recommended_source": "library",
                        "selected": selected,
                        "options": [
                            {"source": "library", "value": "Image"},
                            {
                                "source": "ComicInfo.xml",
                                "value": "Image Comics",
                                "equivalent_to": "library",
                                "selectable": False,
                            },
                            {"source": "MetronInfo.xml", "value": "Skybound"},
                        ],
                    }
                ],
            }
        )

    def write(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=202, json={"job_id": "publisher", "state": "QUEUED"})

    page.route("**/issues/1/metadata-editor/preview", preview)
    page.route("**/issues/1/metadata-editor/write", write)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    choices = dialog.locator('input[name="resolve-series.publisher"]')
    expect(choices).to_have_count(2)
    recommended = dialog.get_by_role(
        "radio", name="Library, ComicInfo.xml (Image Comics) Recommended Image"
    )
    expect(recommended).not_to_be_checked()
    recommended.check()
    save = dialog.get_by_role("button", name="Preview file changes")
    save.click()
    apply = dialog.get_by_role("button", name="Apply selected changes")
    confirmation = dialog.get_by_role("checkbox", name="Remove Skybound publisher ID 18")
    expect(apply).to_be_disabled()
    expect(dialog.get_by_text("Image will be the publisher", exact=False)).to_be_visible()
    confirmation.check()
    expect(apply).to_be_enabled()
    dialog.get_by_role("button", name="Back", exact=True).click()
    save.click()
    expect(confirmation).not_to_be_checked()
    expect(apply).to_be_disabled()
    assert not writes
    confirmation.check()
    assert_no_axe_violations(
        page, name="publisher-removal", include=['[aria-labelledby="issue-editor-title"]']
    )
    with page.expect_response("**/metadata-editor/write"):
        apply.click()
    assert writes[0]["confirmed_publisher_id"] == "18"


def test_issue_editor_reviews_series_and_issue_together(authed_page, seeded_server):
    page = authed_page
    errors, writes = [], []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def preview(route):
        body = route.request.post_data_json
        fields = [
            {
                "key": "series.series_type",
                "label": "Embedded format",
                "options": [
                    {"source": "library", "value": "standard", "selectable": True},
                    {"source": "ComicInfo.xml", "value": "Limited Series", "selectable": True},
                ],
                "selected": body.get("series_choices", {}).get("series.series_type"),
            },
            {
                "key": "issue.cover_date",
                "label": "Issue cover date",
                "recommended_source": "library",
                "options": [
                    {"source": "library", "value": "2026-02-11", "selectable": True},
                    {"source": "ComicInfo.xml", "value": "2026-02-11", "selectable": True},
                    {"source": "MetronInfo.xml", "value": "2026-02-01", "selectable": True},
                ],
            },
        ]
        if "cover_date" in body["edits"]:
            fields.pop()
        route.fulfill(
            json={
                "file_id": 1,
                "file_name": "Example.cbz",
                "editor_file_revision": "a" * 64,
                "editor_changed": bool(body["edits"]),
                "review_key": "b" * 64,
                "ready": all(c.get("selected") for c in fields),
                "conflicts": fields,
                "editor_fields": [
                    {
                        "key": "issue.cover_date",
                        "editable": True,
                        "differs": True,
                        "options": [
                            {"source": "library", "value": "2026-02-11"},
                            {"source": "MetronInfo.xml", "value": "2026-02-01", "proof": "c" * 64},
                        ],
                    }
                ],
                "changes": [],
            }
        )

    def write(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=202, json={"job_id": "one-write", "state": "QUEUED"})

    page.route("**/issues/1/metadata-editor/preview", preview)
    page.route("**/issues/1/metadata-editor/write", write)
    page.goto(f"{seeded_server}/issues/1")
    expect(page.get_by_role("button", name="Write file metadata", exact=True)).to_have_count(0)
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    for name in ("Historical", "Thriller"):
        dialog.get_by_label("New Genres", exact=True).click()
        page.get_by_role("option", name=name, exact=True).click()
    expect(dialog.get_by_role("radio", name="Library and comic file")).to_have_count(0)
    expect(dialog.get_by_role("radio", name="This comic only", exact=True)).to_have_count(0)
    dialog.get_by_role("radio", name="ComicInfo.xml Limited Series").check()
    expect(dialog.locator('input[name="resolve-issue.cover_date"]')).to_have_count(2)
    expect(
        dialog.get_by_role("radio", name="Library, ComicInfo.xml Recommended 2026-02-11")
    ).not_to_be_checked()
    dialog.get_by_role("radio", name="MetronInfo.xml 2026-02-01").check()
    expect(dialog.get_by_label("New Cover date", exact=True)).to_have_value("2026-02-01")
    expect(dialog.get_by_role("radio", name="Also update the series")).to_have_count(0)
    assert_no_axe_violations(
        page, name="unified-editor", include=['[aria-labelledby="issue-editor-title"]']
    )
    dialog.get_by_role("button", name="Save changes").click()
    expect(
        dialog.get_by_text(
            "Shared series will stay unchanged.",
            exact=False,
        )
    ).to_be_visible()
    dialog.get_by_role("button", name="Back", exact=True).click()
    for name in ("Historical", "Thriller"):
        expect(dialog.get_by_role("button", name=f"Remove {name}", exact=True)).to_be_visible()
    expect(dialog.get_by_role("radio", name="ComicInfo.xml Limited Series")).to_be_checked()
    dialog.get_by_role("button", name="Save changes").click()
    assert not writes
    with page.expect_response("**/issues/1/metadata-editor/write"):
        dialog.get_by_role("button", name="Apply selected changes").click()
    assert len(writes) == 1 and not errors
    assert writes[0]["series_choices"] == {"series.series_type": "ComicInfo.xml"}
    assert "update_series" not in writes[0]
    assert writes[0]["edits"]["genres"]["value"] == "Historical\nThriller"
    assert writes[0]["edits"]["cover_date"]["selection"]["source"] == "MetronInfo.xml"


@pytest.mark.parametrize("scenario", ["clean", "extra", "changed", "conflict"])
def test_issue_save_reviews_only_conflicts_and_unexpected_changes(
    authed_page, seeded_server, scenario
):
    page = authed_page
    errors, writes, remote, previews = [], [], [], []
    page.on("pageerror", lambda error: errors.append(str(error)))

    def sources(route):
        rows = []
        if route.request.method == "POST":
            remote.append(True)
            rows = [
                {
                    "source": "metron_api",
                    "label": "Metron",
                    "values": {"title": "From Metron"},
                    "proofs": {"title": "f" * 64},
                }
            ]
        route.fulfill(json={"sources": rows, "can_fetch": True})

    def preview(route):
        edits = route.request.post_data_json["edits"]
        previews.append(edits)
        conflict = scenario == "conflict"
        route.fulfill(
            json={
                "file_id": 1,
                "file_name": "Batman.cbz",
                "ready": not conflict,
                "unchanged": not edits and not conflict,
                "conflicts": [{"key": "series.issue_count", "label": "Series issue count"}]
                if conflict
                else [],
                "editor_changed": bool(edits),
                "editor_direct_save": bool(edits) and scenario in {"clean", "changed"},
                "editor_file_revision": ("d" if edits and scenario == "changed" else "c") * 64,
                "review_key": "b" * 64,
                "changes": []
                if conflict or not edits
                else [
                    {
                        "document": "ComicInfo.xml",
                        "field": "Title",
                        "before": "Same title",
                        "after": "From Metron",
                    }
                ],
                "editor_fields": [
                    {
                        "key": "issue.title",
                        "options": [
                            {"source": source, "value": "Same title", "selectable": True}
                            for source in ("ComicInfo.xml", "MetronInfo.xml")
                        ],
                    }
                ],
            }
        )

    def write(route):
        writes.append(route.request.post_data_json)
        route.fulfill(status=202, json={"job_id": "owned", "state": "QUEUED"})

    page.route("**/issues/1/metadata-editor/sources", sources)
    page.route("**/issues/1/metadata-editor/preview", preview)
    page.route("**/issues/1/metadata-editor/write", write)

    def status(route):
        job = {"id": "owned", "state": "COMPLETED", "percent": 100}
        route.fulfill(json={"job": job if writes else None})

    page.route("**/issues/1/file-metadata/job*", status)
    page.goto(f"{seeded_server}/issues/1")
    page.get_by_role("button", name="Edit metadata", exact=True).click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    compare = dialog.get_by_role("button", name="Compare Title sources")
    compare.click()
    expect(dialog.get_by_role("menuitem")).to_have_count(2)
    dialog.get_by_role("menuitem", name="ComicInfo.xml", exact=False).click()
    title = dialog.get_by_label("New Title", exact=True)
    expect(title).to_have_value("Same title")
    assert not remote
    dialog.get_by_role("button", name="Fetch provider values").click()
    expect(dialog.get_by_text("Provider comparison finished.")).to_be_visible()
    expect(title).to_have_value("Same title")
    compare.click()
    dialog.get_by_role("menuitem", name="Metron: From Metron").click()
    expect(title).to_have_value("From Metron")
    assert_no_axe_violations(
        page, name="issue-library-editor", include=['[aria-labelledby="issue-editor-title"]']
    )
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    expect(save).to_be_enabled()
    save.click()
    if scenario == "conflict":
        expect(dialog.get_by_text("The file still has conflicts.", exact=False)).to_be_visible()
        expect(dialog.locator("p").filter(has_text="Series issue count")).to_be_visible()
        expect(dialog.get_by_text("Go back to choose", exact=False)).to_be_visible()
        expect(dialog.get_by_role("button", name="Apply selected changes")).to_be_disabled()
        dialog.get_by_role("button", name="Back", exact=True).click()
        expect(title).to_have_value("From Metron")
        assert not writes and not errors
        return
    if scenario != "clean":
        expect(dialog.get_by_text("Proposed: From Metron")).to_be_visible()
        assert not writes
        dialog.get_by_role("button", name="Back", exact=True).click()
        expect(title).to_have_value("From Metron")
        save.click()
        dialog.get_by_role("button", name="Apply selected changes").click()
    expect(dialog.get_by_text("Library and comic file saved.")).to_be_visible()
    assert len(previews) == (2 if scenario == "clean" else 3)
    assert previews[-1] == writes[0]["edits"]
    assert len(writes) == 1 and writes[0]["review_key"] == "b" * 64
    assert writes[0]["edits"] == {
        "title": {
            "source": "custom",
            "value": "From Metron",
            "protect": False,
            "selection": {"source": "metron_api", "proof": "f" * 64},
        }
    }
    assert writes[0]["library_revision"] and writes[0]["request_id"]
    dialog.get_by_role("button", name="Back", exact=True).click()
    expect(dialog.get_by_text("Changes sync to ComicInfo.xml", exact=False)).to_be_visible()
    expect(save).to_be_disabled()
    dialog.get_by_role("button", name="Close", exact=True).click()
    expect(dialog).not_to_be_visible()
    assert not errors
