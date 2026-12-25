from unittest.mock import AsyncMock

import pytest

from pullbox.core.metadata_identity import MetadataSource as Source
from pullbox.schemas.metadata_arc_catalog import ArcCatalogSelection
from pullbox.schemas.metadata_sources import SourceStatus
from pullbox.services.metadata_arc_catalog import GcdLocalRevalidationError, StoryArcSourceError
from pullbox.services.story_arc_catalog_types import StoryArcCatalogError
from pullbox.services.story_arc_link_compare import ChapterKeys, compare_keys
from pullbox.services.story_arc_linked_sources import fetch_first
from tests.unit.test_source_arc_catalog_fetch import CatalogAdapter, fetch


async def test_rejected_local_dump_still_allows_independently_linked_source(monkeypatch):
    preview = await fetch(CatalogAdapter(2))
    options = [
        ArcCatalogSelection(source=source, external_id="42", source_revision=3)
        for source in (Source.GCD_LOCAL, Source.GCD_API_V2, Source.METRON_API)
    ]
    read = AsyncMock(
        side_effect=[
            GcdLocalRevalidationError(3),
            StoryArcSourceError(SourceStatus.UNAVAILABLE),
            preview,
        ]
    )
    monkeypatch.setattr("pullbox.services.story_arc_linked_sources.fetch_current_arc_catalog", read)
    assert await fetch_first(None, options, origin=Source.GCD_LOCAL) == (
        preview,
        [Source.GCD_LOCAL, Source.GCD_API_V2],
    )
    assert [call.args[1].source for call in read.await_args_list] == [
        Source.GCD_LOCAL,
        Source.GCD_API_V2,
        Source.METRON_API,
    ]


async def test_rejected_local_dump_allows_only_the_same_gcd_arc(monkeypatch):
    from dataclasses import replace

    preview = replace(await fetch(CatalogAdapter(2)), source=Source.GCD_API_V2)
    options = [
        ArcCatalogSelection(source=source, external_id="42", source_revision=3)
        for source in (Source.GCD_LOCAL, Source.GCD_API_V2)
    ]
    read = AsyncMock(side_effect=[GcdLocalRevalidationError(3), preview])
    monkeypatch.setattr("pullbox.services.story_arc_linked_sources.fetch_current_arc_catalog", read)
    assert await fetch_first(None, options, origin=Source.GCD_LOCAL) == (
        preview,
        [Source.GCD_LOCAL],
    )
    read.side_effect = [GcdLocalRevalidationError(3)]
    with pytest.raises(StoryArcCatalogError):
        await fetch_first(
            None,
            [options[0], options[1].model_copy(update={"external_id": "43"})],
            origin=Source.GCD_LOCAL,
        )


@pytest.mark.parametrize("api_fails_identity", [False, True])
async def test_api_failure_does_not_imply_local_revalidation(monkeypatch, api_fails_identity):
    api = ArcCatalogSelection(source=Source.GCD_API_V2, external_id="42", source_revision=2)
    local = api.model_copy(update={"source": Source.GCD_LOCAL})
    failure = (
        StoryArcCatalogError("identity_conflict", "Different arc.")
        if api_fails_identity
        else StoryArcSourceError(SourceStatus.UNAVAILABLE)
    )
    read = AsyncMock(side_effect=[failure])
    monkeypatch.setattr("pullbox.services.story_arc_linked_sources.fetch_current_arc_catalog", read)
    with pytest.raises(StoryArcCatalogError) as error:
        await fetch_first(None, [api], origin=Source.GCD_API_V2)
    assert error.value is failure
    rejected = GcdLocalRevalidationError(2)
    read.side_effect = [rejected, failure]
    with pytest.raises(StoryArcCatalogError) as error:
        await fetch_first(None, [local, api], origin=Source.GCD_API_V2)
    assert error.value is (failure if api_fails_identity else rejected)


def test_compare_by_namespaced_issue_and_parent_not_number_or_position():
    first = ChapterKeys(1, "First", {"metron": ("10", "50"), "comicvine": ("2", "19")})
    second = ChapterKeys(2, "Second", {"metron": ("11", "50"), "comicvine": ("1", "19")})
    incoming = [
        ChapterKeys(0, label, {"comicvine": (key, "19")})
        for label, key in [("Second", "1"), ("First", "2")]
    ]
    delta = compare_keys([first, second], incoming, "comicvine")
    assert delta.order == [2, 1] and not delta.uncertain and not delta.added
    first.keys.pop("comicvine")
    delta = compare_keys([first, second], incoming, "comicvine")
    assert delta.uncertain and not delta.order and not delta.added
    first.keys["comicvine"] = ("2", "99")
    assert compare_keys([first, second], incoming, "comicvine").uncertain


def test_missing_and_new_are_distinct_from_ambiguity():
    local = ChapterKeys(1, "Preserve me", {"comicvine": ("1", "19")})
    remote = ChapterKeys(0, "New issue", {"comicvine": ("2", "19")})
    result = compare_keys([local], [remote], "comicvine")
    assert result.added == ["New issue"] and result.removed == ["Preserve me"]
    assert not result.order
    duplicate = ChapterKeys(2, "Duplicate", local.keys.copy())
    assert compare_keys([local, duplicate], [local], "comicvine").uncertain


def test_partial_parent_claim_vetoes_a_different_verified_parent():
    local = ChapterKeys(
        1, "Stored", {"metron": ("8", "90")}, constraints={"comicvine": (None, "2")}
    )
    remote = ChapterKeys(0, "Listed", {"metron": ("8", "90"), "comicvine": ("70", "3")})
    delta = compare_keys([local], [remote], "comicvine")
    assert delta.uncertain == ["Stored"] and not delta.order
