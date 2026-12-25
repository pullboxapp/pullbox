"""Keywords are library labels. Inherited values never become issue tags or credits."""

from dataclasses import replace
from datetime import UTC, datetime

import pytest
from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataEntityKind, MetadataSource
from pullbox.models import Issue, IssueLabel, IssueLabelName, Series
from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import ContentKeyword, LocgPriority, ProviderSeriesRead
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.issue_metadata_editor import custom_issue_value, issue_library_revision
from pullbox.services.metadata_assembly import assemble_metadata, supplement
from pullbox.services.metadata_issue_contents import save_index
from pullbox.services.metadata_series_refresh_state import read_series_refresh_state
from pullbox.services.series_metadata_editor import _validated
from pullbox.services.series_metadata_propagation_preview import stable_propagation_evidence
from tests.integration.metadata_identity.test_story_genre_inheritance import entry
from tests.ui.test_enrichment_jobs import seed_cached_details


@pytest.mark.parametrize("parse", [_validated, custom_issue_value])
def test_keyword_case_and_spacing_dont_use_genre_aliases(parse):
    assert parse("keywords", " monsters  \nNew   York, NY\nDC K.O.\neBay\nsci-fi") == (
        "Monsters",
        "New York, NY",
        "DC K.O.",
        "eBay",
        "Sci-fi",
    )
    for text in ["New York\nnew   york", "Cafe\u0301\nCaf\u00e9", "one\ntwo\tthree"]:
        with pytest.raises(ValueError):
            parse("keywords", text)


async def test_standalone_parent_keywords_follow_priority(identity_probe_db, monkeypatch):
    _, factory, _ = identity_probe_db
    source = MetadataSource.GCD_API_V2
    sid, _ = await seed_cached_details(factory, source, priority=5)
    async with factory() as db:
        state = await read_series_refresh_state(db, sid, include_issues=False)
    monkeypatch.setattr("pullbox.services.metadata_assembly.locg_enabled", lambda: True)
    now = datetime.now(UTC)
    base = assemble_metadata(
        MetadataEntityKind.SERIES, state.series.identities, (), state.policies, now=now
    )
    saved = supplement(base, {"keywords": ("Pixel Age",)}, now)
    gcd = ProviderSeriesRead(
        source=source,
        identity_namespace=source.identity_namespace,
        external_id="42",
        title="Example",
        keyword_choices=("time   travel",),
    )
    for rank, linked, expected in [
        (0, True, "Pixel Age"),
        (1000, True, "Time travel"),
        (0, False, "Time travel"),
    ]:
        priority = LocgPriority(priority=rank, domain_priorities={})
        policies = [p.model_copy(update={"locg_priority": priority}) for p in state.policies]
        refreshed = assemble_metadata(
            saved.entity_kind,
            saved.identities,
            [gcd],
            policies,
            now=now,
            previous=saved,
            replace_managed=True,
            fields=frozenset({"keywords"}),
            verified_edition_parent=linked,
        )
        assert refreshed.values.keywords == (expected,)
        origin = next(o for o in refreshed.origins if o.field == "keywords")
        assert origin.copied_from == ("locg" if expected == "Pixel Age" else source)


def story(number, names, kind="comic story"):
    labels = tuple(ContentKeyword(external_id=str(i), name=n) for i, n in enumerate(names, 1))
    return entry(number, (), kind).model_copy(update={"keywords": labels})


@pytest.mark.parametrize(
    "case", ["agree", "missing", "disagree", "wrong_issue", "wrong_series", "conflicting_copy"]
)
async def test_verified_story_keywords_are_dynamic_and_never_become_tags(identity_probe_db, case):
    _, factory, _ = identity_probe_db
    claim = dict(
        identity_namespace="gcd", verification_state="verified", evidence_kind="user_selection"
    )
    async with factory.begin() as db:
        series = Series(title="Library", sort_title="Library")
        db.add(series)
        await db.flush()
        issue = Issue(series_id=series.id, issue_number=1, issue_number_text="1")
        db.add(issue)
        await db.flush()
        iid = issue.id
        db.add(SeriesExternalIdentity(series_id=series.id, external_id="33", **claim))
        db.add(IssueExternalIdentity(issue_id=iid, external_id="77", **claim))
        await db.flush()
        before = await issue_editor_state(db, iid)
        second = {"missing": (), "disagree": ("Monsters",)}.get(case, ("New York, NY", "Monsters"))
        await save_index(
            db,
            iid,
            "gcd_local",
            "77",
            "33",
            (
                story(1, ("monsters", "New  York, NY")),
                story(2, second),
                story(3, ("Preview",), "story excerpt"),
                story(4, ("Introduction",), "text story"),
            ),
        )
        await save_index(
            db,
            iid,
            "gcd_api_v2",
            "77",
            "33",
            (story(1, ("Other",) if case == "conflicting_copy" else ()),),
        )
        if case in {"wrong_issue", "wrong_series"}:
            model = IssueExternalIdentity if case == "wrong_issue" else SeriesExternalIdentity
            link = await db.scalar(select(model))
            link.external_id = "999"

    async with factory() as db:
        state = await issue_editor_state(db, iid)
        read = library_read(state)
        assert not read.values["keywords"] and not read.values["tags"]
        assert not await db.scalar(select(IssueLabel))
        assert "monsters" in await db.scalars(select(IssueLabelName.name))
        if case != "agree":
            assert "keywords" not in read.inherited_values
            return
        assert read.inherited_values["keywords"] == "Monsters\nNew York, NY"
        assert read.inherited_keyword_source == "stories"
        assert read.source_labels["keywords"] == "Stories"
        assert issue_library_revision(before) != issue_library_revision(state)
        assert stable_propagation_evidence(before.issues[0]) == stable_propagation_evidence(
            state.issues[0]
        )
        parent = replace(
            state.series,
            values=state.series.values.model_copy(update={"keywords": ("space   travel",)}),
        )
        inherited = replace(state, series=parent)
        series_read = library_read(inherited)
        assert series_read.inherited_values["keywords"] == "Space travel"
        assert series_read.inherited_keyword_source == "series"
        assert issue_library_revision(inherited) != issue_library_revision(state)
        member = state.issues[0]
        for local in [
            replace(member, overrides=frozenset({"keywords"})),
            replace(member, values=member.values.model_copy(update={"keywords": ("Personal",)})),
        ]:
            own = library_read(replace(inherited, issues=(local,)))
            assert "keywords" not in own.inherited_values
            assert own.inherited_keyword_source is None
