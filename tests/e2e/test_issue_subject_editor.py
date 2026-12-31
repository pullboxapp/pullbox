"""Issue rows are editable without replacing provider names or story evidence."""

from datetime import UTC, datetime

import pytest
from playwright.sync_api import expect

from pullbox.database import get_session_factory
from pullbox.models import Issue, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import ProviderIssueRead
from pullbox.services import editor_observations
from tests.e2e.accessibility import assert_no_axe_violations

pytestmark = pytest.mark.e2e


def test_subject_issue_confirmation_reorder_and_local_names(authed_page, seeded_server):
    async def seed():
        async with get_session_factory().begin() as db:
            series = Series(title="Subject test", sort_title="Subject test")
            db.add(series)
            await db.flush()
            sid = series.id
            issue = Issue(series_id=sid, issue_number=1, issue_number_text="1")
            db.add(issue)
            await db.flush()
            iid = issue.id
            attrs = dict(
                identity_namespace="metron",
                verification_state="verified",
                evidence_kind="user_selection",
            )
            parent = str(720000 + sid)
            external = str(730000 + iid)
            db.add(SeriesExternalIdentity(series_id=sid, external_id=parent, **attrs))
            db.add(IssueExternalIdentity(issue_id=iid, external_id=external, **attrs))
            await db.flush()
            bindings = await editor_observations.issue_bindings(db, iid, sid)
            await editor_observations.remember(
                db,
                bindings,
                ProviderIssueRead.model_validate(
                    dict(
                        source="metron_api",
                        identity_namespace="metron",
                        external_id=external,
                        series_external_id=parent,
                        issue_number_text="1",
                        list_choices={"teams": ["Capes, Inc"], "locations": ["Denver, Colorado"]},
                        universe_choices=[dict(name="Earth", designation="01")],
                        resource_ids=dict(teams=["17"], locations=["18"], universes=["19"]),
                    )
                ),
                datetime.now(UTC),
            )
            return iid

    iid = seeded_server.run_on_server(seed())
    page = authed_page
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.set_viewport_size({"width": 390, "height": 844})
    page.goto(f"{seeded_server}/issues/{iid}")
    edit = page.get_by_role("button", name="Edit metadata", exact=True)
    edit.click()
    dialog = page.get_by_role("dialog", name="Edit issue metadata")
    save = dialog.get_by_role("button", name="Save changes", exact=True)
    for field, name in (
        ("Team", "Capes, Inc"),
        ("Location", "Denver, Colorado"),
        ("Universe", "Earth"),
    ):
        dialog.get_by_label(f"{field} identity 1", exact=True).click(timeout=6000)
        page.get_by_role("option", name=name).click()
        expect(dialog.get_by_label(f"{field} name 1", exact=True)).to_have_value(name)
    expect(dialog.get_by_label("Universe designation 1")).to_have_value("01")
    dialog.get_by_label("Team name 1").fill("Capes, Incorporated")
    dialog.get_by_role("button", name="Add team entry").click()
    second = dialog.get_by_label("Team name 2")
    second.fill("Capes, Incorporated")
    expect(save).to_be_disabled()
    second.fill("Local team")
    dialog.get_by_role("button", name="Move team 2 up").click()
    expect(second).to_have_value("Capes, Incorporated")
    assert dialog.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(
        page, name="issue-subjects", include=['[aria-labelledby="issue-editor-title"]']
    )
    save.click()
    expect(dialog).to_be_hidden()
    team = page.get_by_role("button", name="View issues for Capes, Incorporated", exact=True)
    expect(team).to_be_visible()
    expect(page.locator("#issue-teams")).to_contain_text("Local team")
    expect(page.get_by_role("button", name="View issues for Denver, Colorado")).to_be_visible()
    expect(page.get_by_role("button", name="View issues for Earth (01)")).to_be_visible()
    team.click()
    related = page.get_by_role("dialog", name="Related issues")
    expect(related.get_by_role("link", name="Subject test #1")).to_be_visible()
    expect(related).to_contain_text("Team: Capes, Incorporated")
    expect(related).to_contain_text("1 library issue")
    assert related.evaluate("el => el.scrollWidth <= el.clientWidth")
    assert_no_axe_violations(page, name="subject-issues", include=["#subject-issues"])
    related.get_by_role("button", name="Close", exact=True).click()
    expect(team).to_be_focused()
    for kind, label in (("Location", "Denver, Colorado"), ("Universe", "Earth (01)")):
        trigger = page.get_by_role("button", name=f"View issues for {label}", exact=True)
        trigger.press("Enter")
        expect(related).to_contain_text(f"{kind}: {label}")
        expect(related).not_to_contain_text("Capes, Incorporated")
        expect(related.get_by_role("link", name="Subject test #1")).to_have_attribute(
            "href", f"/issues/{iid}"
        )
        page.keyboard.press("Escape")
        expect(trigger).to_be_focused()
    edit.click()
    expect(second).to_have_value("Capes, Incorporated")
    trigger = dialog.get_by_label("Team identity 2", exact=True)
    expect(trigger).to_contain_text("Metron #17")
    trigger.click()
    page.get_by_role("option", name="Keep local", exact=True).click()
    save.click()
    expect(dialog).to_be_hidden()
    expect(team).to_have_count(0)
    expect(page.locator("#issue-teams")).to_contain_text("Capes, Incorporated")
    page.reload()
    expect(page.locator("#issue-teams")).to_contain_text("Capes, Incorporated")
    expect(team).to_have_count(0)
    expect(page.get_by_role("button", name="View issues for Denver, Colorado")).to_be_visible()
    expect(page.get_by_role("button", name="View issues for Earth (01)")).to_be_visible()
    edit.click()
    expect(trigger).to_contain_text("Keep local")
    expect(second).to_have_value("Capes, Incorporated")
    assert not errors
