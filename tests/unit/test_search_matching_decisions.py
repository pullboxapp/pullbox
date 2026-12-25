"""Replay the approved search decisions without contacting any providers."""

import json
from pathlib import Path

import pytest

from pullbox.core.acquisition import AcquisitionProtocol
from pullbox.models.issue import IssueType
from pullbox.providers.base import ReleaseResult
from pullbox.providers.direct.contract import DirectCandidate, DirectParsedCandidate
from pullbox.schemas.publication import PublicationRead
from pullbox.services.direct_search_coordinator import _validate_direct_candidate
from pullbox.services.release_validator import ReleaseValidator
from pullbox.services.search_evaluation import _select_best_validation
from pullbox.services.search_runtime import should_auto_grab
from pullbox.services.search_scoring import build_eval_kwargs, series_scoring_options
from pullbox.services.search_targets import IssueSearchTarget

_REVIEW = json.loads((Path(__file__).parents[1] / "fixtures/search_matching_v2.json").read_text())
_THRESHOLDS = _REVIEW["policy"]["thresholds"]


def _target(data, **kwargs):
    return IssueSearchTarget(
        issue_id=1,
        series_id=1,
        **(
            data
            | kwargs
            | {
                "issue_type": IssueType(data["issue_type"]),
                "publication": PublicationRead(**data.get("publication", {})),
            }
        ),
    )


def _validate(target, case):
    validator = ReleaseValidator()
    release = ReleaseResult(
        title=case["title"],
        indexer_name=case["id"],
        download_url=f"https://example.invalid/{case['id']}",
        size_bytes=100 * 1024**2,
        age_days=5,
        seeders=None,
        leechers=None,
        grabs=None,
        protocol=AcquisitionProtocol(case["source"]),
        file_count=case.get("file_count"),
    )
    if case["source"] == "direct":
        candidate = DirectCandidate(
            provider_candidate_id=case["id"],
            source_reference=case["id"],
            raw_title=release.title,
            display_title=release.title,
            provider_confidence=1,
            parsed=DirectParsedCandidate(
                series_title=target.series_title,
                language=case.get("language"),
                **case.get("parsed", {}),
            ),
        )
        return _validate_direct_candidate(
            validator, release=release, candidate=candidate, target=target
        )

    matched, rejected = validator.validate_all_results(
        [release],
        target=target,
        wanted_series=target.series_title,
        wanted_issue=target.issue_number,
        wanted_issue_number_text=target.effective_issue_number_text,
        wanted_year=target.search_year,
        year_context=target.year_context,
        wanted_issue_type=target.issue_type,
        alternate_names=target.alternate_names,
        wanted_series_issue_count=target.series_issue_count,
        generic_fallback=case.get("used_fallback", False)
        and case["source"] in {"usenet", "torrent"},
    )
    (result,) = matched + rejected
    return result


@pytest.mark.parametrize(
    "data,case",
    [
        pytest.param(group["target"], case, id=case["id"])
        for group in _REVIEW["groups"]
        for case in group["cases"]
    ],
)
def test_approved_search_decision(data, case):
    target = _target(data)
    result = _validate(target, case)
    thresholds = _THRESHOLDS | case.get("thresholds", {})
    if not result.is_match:
        decision = "rejection"
    elif should_auto_grab(result.confidence, target.issue_type, thresholds, validation=result):
        decision = "automatic_download"
    else:
        decision = "intervention"
    assert decision == case["expected"], case["why"]


@pytest.mark.parametrize("pair", _REVIEW["ranking"], ids=lambda pair: pair["id"])
def test_approved_search_ranking(pair):
    base = _REVIEW["ranking_base"]
    target = _target(base["target"], language=pair.get("series_language"))
    settings = dict(pair["settings"])
    priority = settings.pop("source_priority", None)
    options = build_eval_kwargs({k: str(v) for k, v in settings.items()})
    results = [
        _validate(target, dict(case, title=base["title"], id=name))
        for name, case in pair["candidates"].items()
    ]
    for result in results:
        assert result.is_match and should_auto_grab(
            result.confidence, target.issue_type, _THRESHOLDS, validation=result
        )
    winner = _select_best_validation(
        results, source_priority=priority, **series_scoring_options(options, target.language)
    )
    assert winner and winner.release.indexer_name == pair["preferred"], pair["why"]
