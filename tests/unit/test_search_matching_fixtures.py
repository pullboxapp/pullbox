"""Check the review data independently of the release parser and matcher."""

import json
from pathlib import Path

_FIXTURES = Path(__file__).parents[1] / "fixtures"
_SOURCES = {"usenet", "torrent", "direct", "dc"}


def test_matching_review_has_distinct_cases_and_explicit_decisions() -> None:
    review = json.loads((_FIXTURES / "search_matching_v2.json").read_text())
    assert review["version"] == 2 and review["status"] in {"proposed", "approved"}
    thresholds = review["policy"]["thresholds"]
    assert {g["target"]["issue_type"] for g in review["groups"]} == thresholds.keys()
    ids = set()
    inputs = set()
    decisions = set()
    sources = set()
    for group in review["groups"]:
        target = group["target"]
        assert target["series_title"] and target["issue_type"] and group["cases"]
        assert isinstance(target["issue_number"], (int, float))
        for case in group["cases"]:
            assert case["id"] not in ids
            ids.add(case["id"])
            assert case["title"].strip() and case["why"].strip()
            sources.add(case["source"])
            for kind, level in case.get("thresholds", {}).items():
                assert kind in thresholds and level in {"low", "medium", "high", "never"}
            # The same inputs must not get two decisions under different case names.
            candidate = {
                k: v for k, v in case.items() if k not in {"id", "why", "origin", "expected"}
            }
            key = json.dumps([target, candidate], sort_keys=True)
            assert key not in inputs, case["id"]
            inputs.add(key)
            decisions.add(case["expected"])
    assert sources == _SOURCES
    assert decisions == {"automatic_download", "intervention", "rejection"}
    assert review["ranking"]
    for comparison in review["ranking"]:
        assert comparison["id"] not in ids
        ids.add(comparison["id"])
        assert len(comparison["candidates"]) >= 2
        assert all(c["source"] in _SOURCES for c in comparison["candidates"].values())
        assert comparison["preferred"] in comparison["candidates"]
        assert comparison["why"].strip()


def test_historical_examples_match_both_original_captures() -> None:
    review = json.loads((_FIXTURES / "search_matching_v2.json").read_text())
    captures = {
        name: json.loads((_FIXTURES / f"{name}_test_fixtures.json").read_text())
        for name in ("nzbgeek", "prowlarr")
    }
    covered = set()
    for group in review["groups"]:
        for case in group["cases"]:
            if case["origin"] == "synthetic":
                continue
            name, bucket, index = case["origin"].split(":")
            assert bucket in {"issue_results", "non_issue_results"} and int(index) >= 0
            row = captures[name][bucket][int(index)]
            assert row["title"] == case["title"], case["id"]
            assert row.get("protocol", "usenet") == case["source"], case["id"]
            covered.add((name, bucket))
    assert covered == {
        (name, bucket) for name in captures for bucket in ("issue_results", "non_issue_results")
    }
