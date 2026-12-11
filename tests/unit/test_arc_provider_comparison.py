from pullbox.services.story_arc_link_compare import ChapterKeys, compare_keys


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
