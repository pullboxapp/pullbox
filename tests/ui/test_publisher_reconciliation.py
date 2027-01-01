"""Preview and apply require an interactive user and a current selection."""

import re
import sys
from pathlib import Path

from pullbox.models import Imprint, Issue, Publisher, Series
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from tests.fixtures.publisher_reconciliation import entry, imprint_snapshot

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]

URL = "/utilities/reconcile-metadata"


async def test_reconcile_landing_and_other_previews_do_not_scan_publishers(
    authenticated_client, monkeypatch
):
    from pullbox.ui import utilities_routes as routes

    async def unexpected(*args, **kwargs):
        raise AssertionError("Unrequested library scan")

    for service in (
        routes.publisher_reconciliation,
        routes.publisher_relationships,
        routes.imprint_reconciliation,
    ):
        monkeypatch.setattr(service, "preview", unexpected)
    for params in ({"preview": "languages"}, {"publication_page": 1}):
        assert (await authenticated_client.get(URL, params=params)).status_code == 200
    monkeypatch.setattr(routes.language_reconciliation, "preview", unexpected)
    page = await authenticated_client.get(URL)
    assert page.status_code == 200
    assert "Preview publishers and imprints" in page.text
    assert "Preview series languages" in page.text


async def test_shared_locked_publisher_separate_confirmation(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        source = Publisher(name="Image")
        db.add(source)
        await db.flush()
        await entry(db, source, "Protected <title>", locked=True)
        await entry(db, source, "Shared arc", arc=True)
        key = f"rename:{source.id}"
    page = await authenticated_client.get(URL, params={"preview": "publishers"})
    assert "Standardize Image to Image Comics?" in page.text
    assert "Protected &lt;title&gt;" in page.text
    assert "1 series and 1 Story Arc" in page.text
    assert "1 locked" in page.text
    assert 'name="confirmed_spelling"' in page.text
    proof = re.search(r'name="preview_token" value="([^"]+)"', page.text).group(1)
    headers = {
        "HX-Request": "true",
        "Origin": "http://testserver",
        "X-CSRF-Token": AuthService.get_csrf_token_from_session(
            authenticated_client.cookies.get(SESSION_COOKIE_NAME)
        ),
    }
    data = {"preview_token": proof, "selected": key}
    refused = await authenticated_client.post(URL, data=data, headers=headers)
    assert "Nothing was changed" in refused.text
    saved = await authenticated_client.post(
        URL, data={**data, "confirmed_spelling": key}, headers=headers
    )
    assert "Updated 2 records." in saved.text


async def test_held_imprints_are_read_only_and_link_to_explicit_records(
    authenticated_client, sec_db
):
    async with sec_db.begin() as db:
        owner = Publisher(name="DC Comics")
        db.add(owner)
        await db.flush()
        label = Imprint(publisher_id=owner.id, name="Vertigo Comics")
        db.add(label)
        await db.flush()
        series = await entry(db, owner, "Bleeding <Hearts>")
        series.imprint_id = label.id
        issue = Issue(series_id=series.id, issue_number=1, imprint_id=label.id)
        db.add(issue)
        await db.flush()
        sid, iid = series.id, issue.id
    page = await authenticated_client.get(URL, params={"preview": "publishers"})
    assert page.status_code == 200
    assert 'id="imprint-preview"' in page.text
    panel = page.text.split('id="imprint-preview"', 1)[1].split("</section>", 1)[0]
    assert "Needs review" in panel and "Vertigo Comics" in panel
    assert "Bleeding &lt;Hearts&gt; #1" in panel
    assert f'href="/issues/{iid}"' in panel and f'href="/series/{sid}"' in panel
    assert "<form" not in panel and "<button" not in panel and "<input" not in panel


async def test_imprint_action_requires_its_own_preview_and_csrf(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        owner = Publisher(name="DC Comics")
        db.add(owner)
        await db.flush()
        label = Imprint(publisher_id=owner.id, name="Vertigo Comics")
        db.add(label)
        await db.flush()
        series = Series(
            title="Hearts", sort_title="Hearts", publisher_id=owner.id, imprint_id=label.id
        )
        db.add(series)
        await db.flush()
        await imprint_snapshot(db, series, label.name)
        sid, original = series.id, label.id
    page = await authenticated_client.get(URL, params={"preview": "publishers"})
    action = URL + "/imprints"
    form = re.search(rf'<form method="post" action="{action}".*?</form>', page.text, re.S)
    assert form and "Apply selected imprints" in form.group()
    proof = re.search(r'name="preview_token" value="([^"]+)"', form.group()).group(1)
    headers = {"HX-Request": "true", "Origin": "http://testserver"}
    data = {"preview_token": proof, "selected": f"series:{sid}"}
    assert (await authenticated_client.post(action, data=data, headers=headers)).status_code == 403
    token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers["X-CSRF-Token"] = AuthService.get_csrf_token_from_session(token)
    invalid = dict(data, preview_token=proof + "x")
    assert (
        "Nothing was changed"
        in (await authenticated_client.post(action, data=invalid, headers=headers)).text
    )
    async with sec_db() as db:
        assert (await db.get(Series, sid)).imprint_id == original
    response = await authenticated_client.post(action, data=data, headers=headers)
    assert "Updated 1 imprint." in response.text and "No files were changed." in response.text
    assert "Apply selected imprints" not in response.text
    retry = await authenticated_client.post(action, data=data, headers=headers)
    assert "Nothing was changed" in retry.text


async def test_relationship_preview_is_outside_the_publisher_form(
    authenticated_client, sec_db, monkeypatch
):
    from pullbox.services import publisher_relationships as relationships

    async with sec_db.begin() as db:
        source = Publisher(name="Marvel")
        db.add(source)
        await db.flush()
        await entry(db, source, "Ready Series")

    async def preview(session):
        return relationships.Report(
            2,
            (
                relationships.Relationship(
                    61,
                    "One <two>",
                    "Archaia",
                    "Archaia",
                    "Boom! Studios",
                    "BOOM! Studios",
                    "Archaia",
                ),
                relationships.Relationship(
                    62,
                    "Another",
                    "Top Shelf",
                    "Top Shelf",
                    "IDW",
                    "IDW Publishing",
                    None,
                    "Check this label.",
                ),
            ),
        )

    monkeypatch.setattr(relationships, "preview", preview)
    page = await authenticated_client.get(URL, params={"preview": "publishers"})
    assert page.status_code == 200
    assert "Publisher relationships" in page.text
    assert "One &lt;two&gt;" in page.text and "Check this label." in page.text
    assert 'href="/series/61"' in page.text
    form = re.search(
        r'<form method="post" action="/utilities/reconcile-metadata".*?</form>', page.text, re.S
    ).group()
    assert "One &lt;two&gt;" not in form and "Check this label." not in form
    action = URL + "/relationships"
    relation_form = re.search(rf'<form method="post" action="{action}".*?</form>', page.text, re.S)
    assert relation_form
    assert 'name="selected" value="61"' in relation_form.group()
    assert 'value="62"' not in relation_form.group()
    assert "Apply selected relationships" in relation_form.group()
    proof = re.search(r'name="preview_token" value="([^"]+)"', relation_form.group()).group(1)
    headers = {"HX-Request": "true", "Origin": "http://testserver"}
    data = {"preview_token": proof, "selected": "61"}
    assert (await authenticated_client.post(action, data=data, headers=headers)).status_code == 403
    token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers["X-CSRF-Token"] = AuthService.get_csrf_token_from_session(token)
    assert (
        "Nothing was changed"
        in (await authenticated_client.post(URL, data=data, headers=headers)).text
    )
    assert (
        "Nothing was changed"
        in (await authenticated_client.post(action, data=data, headers=headers)).text
    )

    async def apply(session, user_id, confirmation, selected):
        assert confirmation == proof and selected == [61]
        return 1

    monkeypatch.setattr(relationships, "apply", apply)
    response = await authenticated_client.post(action, data=data, headers=headers)
    assert "Updated 1 publisher relationship." in response.text
    assert "No files were changed." in response.text


async def test_preview_apply_and_stale_selection(authenticated_client, sec_db):
    async with sec_db.begin() as db:
        source, target = Publisher(name="Marvel"), Publisher(name="Marvel Comics")
        db.add_all([source, target])
        await db.flush()
        series = await entry(db, source, "Ready Series")
        await entry(db, source, "Locked Arc", arc=True, locked=True)
        sid, old, new = series.id, source.id, target.id
    page = await authenticated_client.get(URL, params={"preview": "publishers"})
    assert page.status_code == 200
    assert "Ready Series" in page.text and "Locked Arc" in page.text
    assert "Publisher is locked" in page.text
    assert "no-store" in page.headers["Cache-Control"]
    overview = (await authenticated_client.get("/utilities")).text
    assert URL in overview
    cards = overview.count('class="utility-launch-card group"')
    assert f"{cards} available" in overview
    proof = re.search(r'name="preview_token" value="([^"]+)"', page.text).group(1)
    headers = {"HX-Request": "true", "Origin": "http://testserver"}
    data = {"preview_token": proof, "selected": f"series:{old}"}
    assert (await authenticated_client.post(URL, data=data, headers=headers)).status_code == 403
    token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers["X-CSRF-Token"] = AuthService.get_csrf_token_from_session(token)
    async with sec_db() as db:
        assert (await db.get(Series, sid)).publisher_id == old
    response = await authenticated_client.post(URL, data=data, headers=headers)
    assert response.status_code == 200
    assert "Updated 1 record." in response.text
    retry = await authenticated_client.post(URL, data=data, headers=headers)
    assert "Nothing was changed" in retry.text
    async with sec_db() as db:
        assert (await db.get(Series, sid)).publisher_id == new
        assert (await db.get(Publisher, old)).name == "Marvel"
