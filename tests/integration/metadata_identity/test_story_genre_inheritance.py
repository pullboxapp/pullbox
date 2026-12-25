"""Story genre fallback requires one verified, unambiguous classification."""

from uuid import uuid4
from zipfile import ZipFile

import pytest
from defusedxml.ElementTree import fromstring

from pullbox.models.metadata_identity import IssueExternalIdentity, SeriesExternalIdentity
from pullbox.schemas.metadata_sources import IndexedContent
from pullbox.services.issue_file_metadata import prepare_file_metadata, write_file_metadata
from pullbox.services.issue_library_editor import issue_editor_state, library_read
from pullbox.services.metadata_issue_contents import save_index
from tests.integration.metadata_identity.test_archive_metadata_publication import prepared
from tests.integration.metadata_identity.test_issue_content_rating import review
from tests.integration.metadata_identity.test_issue_metadata_editor import no_control, no_progress
from tests.integration.metadata_identity.test_issue_tag_editor import source


def entry(key, labels, kind="comic story"):
    return IndexedContent(
        external_id=str(key),
        sequence_number=key,
        content_type=kind,
        genres=labels,
        title=None,
        title_inferred=False,
        feature=None,
        synopsis=None,
        first_line=None,
        job_number=None,
        notes=None,
        page_count_thousandths=None,
        page_count_uncertain=False,
    )


@pytest.mark.parametrize(
    "case", ["agree", "missing", "disagree", "wrong_issue", "wrong_series", "duplicate_conflict"]
)
async def test_story_genres_only_follow_verified_consensus(identity_probe_db, tmp_path, case):
    _, factory, _ = identity_probe_db
    async with prepared(factory, tmp_path) as (path, _, plan):
        await source(factory, plan, path, "", "")
        sid = plan.target.binding.metadata.series.local_id
        iid = plan.target.binding.metadata.issues[0].local_id
        claim = dict(
            identity_namespace="gcd", verification_state="verified", evidence_kind="provider_result"
        )
        async with factory.begin() as session:
            session.add(SeriesExternalIdentity(series_id=sid, external_id="33", **claim))
            session.add(IssueExternalIdentity(issue_id=iid, external_id="77", **claim))
            second = {"missing": (), "disagree": ("Crime",)}.get(
                case, ("Science Fiction", "Horror")
            )
            await save_index(
                session,
                iid,
                "gcd_local",
                "77",
                "33",
                (
                    entry(1, ("Horror", "Sci-Fi")),
                    entry(2, second),
                    entry(3, ("Teen",), "story excerpt"),
                    entry(4, ("Comedy",), "text story"),
                ),
            )
            await save_index(
                session,
                iid,
                "gcd_api_v2",
                "77",
                "33",
                (
                    entry(
                        1,
                        ("Crime",)
                        if case == "duplicate_conflict"
                        else ("Horror", "Science Fiction"),
                    ),
                ),
            )
        async with factory.begin() as session:
            from sqlalchemy import update

            from pullbox.models import IssueContent

            if case in {"wrong_issue", "wrong_series"}:
                field = "issue_external_id" if case == "wrong_issue" else "series_external_id"
                await session.execute(
                    update(IssueContent).where(IssueContent.issue_id == iid).values({field: "90"})
                )
        async with factory() as session:
            read = library_read(await issue_editor_state(session, iid))
            assert not read.values["genres"]
            if case != "agree":
                assert "genres" not in read.inherited_values
                return
            assert read.inherited_values["genres"] == "Horror\nScience Fiction"
            assert read.inherited_genre_source == "stories"
            assert read.source_labels["genres"] == "Stories"
            result = await prepare_file_metadata(
                session, iid, propagation_fields=frozenset({"genres"})
            )
            assert result.genre_projection.source == "stories"
        await write_file_metadata(
            factory,
            iid,
            result.preview.review_key,
            uuid4(),
            limit=1000000,
            propagation_fields=frozenset({"genres"}),
            check_control=no_control,
            progress=no_progress,
        )
        with ZipFile(path) as archive:
            assert (
                fromstring(archive.read("ComicInfo.xml")).findtext("Genre")
                == "Horror, Science Fiction"
            )
            assert [
                n.text for n in fromstring(archive.read("MetronInfo.xml")).findall("Genres/Genre")
            ] == ["Horror", "Science Fiction"]
        async with factory() as session:
            assert not (await issue_editor_state(session, iid)).issues[0].values.genres
            current = library_read(await issue_editor_state(session, iid))
            pin = review(
                current,
                genres={
                    "source": "custom",
                    "protect": True,
                    "pin_inherited": True,
                    "value": current.inherited_values["genres"],
                },
            )
            preview = (await prepare_file_metadata(session, iid, editor=pin)).preview
            assert preview.ready
        await write_file_metadata(
            factory,
            iid,
            preview.review_key,
            uuid4(),
            limit=1000000,
            editor=pin,
            check_control=no_control,
            progress=no_progress,
        )
        async with factory() as session:
            saved = library_read(await issue_editor_state(session, iid))
            assert saved.values["genres"] == current.inherited_values["genres"]
            assert saved.source_labels["genres"] == "Stories"
            assert "genres" in saved.protected_fields
            assert "genres" not in saved.inherited_values
