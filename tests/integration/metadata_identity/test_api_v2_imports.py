"""Review existing import jobs against disposable databases without running imports."""

import sys
from pathlib import Path

import pytest
from sqlalchemy import select

from pullbox.core.api_keys import ApiScope
from pullbox.models.import_job import (
    ImportControlRequest,
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportJob,
    ImportJobStatus,
    ImportSeriesStatus,
)
from pullbox.models.story_arc import StoryArcSourceKind
from pullbox.models.story_arc_import import ImportedStoryArc
from pullbox.services.auth_service import AuthService
from tests.integration.metadata_identity.test_import_history_scope import add_file, finished

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
pytest_plugins = ["conftest_security"]


@pytest.fixture
def sec_db(identity_probe_db):
    return identity_probe_db[1]


@pytest.fixture
async def api(sec_db, sec_user, unauthenticated_client):
    keys = {}
    read = ApiScope.READ
    write = ApiScope.LIBRARY
    execution = [read, write, ApiScope.METADATA]
    async with sec_db.begin() as s:
        for name, scopes in (
            ("read", [read]),
            ("write", [write]),
            ("both", [read, write]),
            ("other", [read, write]),
            ("execution", execution),
            ("acquire", [*execution, ApiScope.ACQUISITION]),
        ):
            raw, _ = await AuthService.generate_api_key(s, sec_user.id, name, scopes=scopes)
            keys[name] = {"X-API-Key": raw}

    async def request(path, body=None, *, key="both", status=200):
        response = await unauthenticated_client.request(
            "GET" if body is None else "POST",
            "/api/v2/imports" + path,
            headers=keys[key],
            json=body,
        )
        assert response.status_code == status, (path, response.text[:200])
        for private in (
            "/incoming",
            "private-source",
            "secret-data",
            "error_message",
            "diagnostics",
            "source_signature",
            "file_path",
            "source_path",
            "source_key",
        ):
            assert private not in response.text
        if path.endswith("/preview") and status == 200:
            assert "no-store" in response.headers["cache-control"].split(", ")
        return response.json()

    return request


async def seed(factory, *, completed=False, unmatched=False):
    async with factory.begin() as s:
        job, series = await finished(
            s, total_files_failed=55, series_found=999, error_message="secret-data"
        )
        if not completed:
            job.status = ImportJobStatus.REVIEW
            series.status = ImportSeriesStatus.MATCHED
            series.files_matched = 1
        series.diagnostics = {"private": "secret-data"}
        series.files_no_match = int(unmatched)
        status = (
            ImportedFileStatus.NO_MATCH
            if unmatched
            else ImportedFileStatus.IMPORTED
            if completed
            else ImportedFileStatus.MATCHED
        )
        await add_file(s, series, "100%_Day.cbz", status)
        file = await s.scalar(select(ImportedFile).where(ImportedFile.import_job_id == job.id))
        file.issue_number_raw = "50-X"
        file.parsed_issue_number = 50
        file.source_signature = {"hidden": "secret-data"}
        return job.id, series.id, file.id


def confirm(action, review):
    return {**action, "confirmation": review["confirmation"], "confirm": True}


async def test_three_views_and_safe_details(api, sec_db):
    j, s, f = await seed(sec_db)
    done, _, _ = await seed(sec_db, completed=True, unmatched=True)
    active = await api("/collection", key="read")
    assert active["total"] == 1 and active["items"][0]["id"] == j
    detail = await api(f"/{j}")
    assert detail == active["items"][0] and detail["status"] == "review"
    assert detail["series_counts"] == {"matched": 1} and detail["file_counts"] == {"matched": 1}
    assert not detail["follow_up"]
    history = await api("/history?limit=1&q=100%25_day")
    assert history["total"] == 2 and history["has_more"]
    assert (await api("/history?status=completed"))["total"] == 1
    assert (await api("/history?q=secret-data"))["total"] == 0
    assert (await api("/history?q=100ABday"))["total"] == 0
    assert (await api("/history?handling=in_place"))["total"] == 0
    assert (await api(f"/history?q=%23{done}"))["items"][0]["id"] == done
    follow = await api("/follow-up")
    assert follow["total"] == 1 and follow["items"][0]["id"] == done
    assert follow["items"][0]["follow_up"]
    assert (await api(f"/{j}/series"))["items"][0]["id"] == s
    row = (await api(f"/{j}/files?series_id={s}"))["items"][0]
    assert row["id"] == f and row["issue_number_text"] == "50-X" and row["selected"]
    assert (await api(f"/{done}/files?series_id={s}"))["total"] == 0
    await api("/history?limit=201", status=422)
    await api("/collection", key="write", status=403)
    await api("/99999/files", status=404)
    await api("/history?status=made_up", status=422)


@pytest.mark.parametrize("kind", ["series", "file"])
async def test_selection_bound_to_key_job_and_target(api, sec_db, kind):
    j, s, f = await seed(sec_db)
    other, _, _ = await seed(sec_db)
    action = (
        {"action": "select_series", "series_id": s, "selected": True}
        if kind == "series"
        else {"action": "select_file", "file_id": f, "selected": False}
    )
    path = f"/{j}"
    await api(path + "/preview", action, key="read", status=403)
    await api(path + "/preview", action, key="write", status=403)
    await api(f"/{other}/preview", action, status=409)
    await api(path + "/preview", action | {"selected": 1}, status=422)
    preview = await api(path + "/preview", action)
    assert preview["affected_files"] == 1 and preview["series"]["id"] == s
    body = confirm(action, preview)
    await api(path + "/confirm", body | {"confirm": False}, status=422)
    await api(path + "/confirm", body | {"source_path": "private-source"}, status=422)
    await api(path + "/confirm", body, key="other", status=409)
    await api(path + "/confirm", body, key="read", status=403)
    await api(path + "/confirm", body | {"selected": not action["selected"]}, status=409)
    assert (await api(path + "/files"))["items"][0]["selected"]
    assert not (await api(path + "/series"))["items"][0]["selected"]
    await api(path + "/confirm", body)
    await api(path + "/confirm", body, status=409)
    assert (await api(path + "/files"))["items"][0]["selected"] == (kind == "series")
    assert (await api(path + "/series"))["items"][0]["selected"] == (kind == "series")
    assert (await api(path))["status"] == "review"


@pytest.mark.parametrize("change", ["control", "match", "signature", "job", "additional", "safety"])
async def test_changed_selection_fails_closed(api, sec_db, change):
    j, s, f = await seed(sec_db)
    action = {"action": "select_series", "series_id": s, "selected": True}
    preview = await api(f"/{j}/preview", action)
    async with sec_db.begin() as db:
        job = await db.get(ImportJob, j)
        series = await db.get(ImportedSeries, s)
        file = await db.get(ImportedFile, f)
        if change == "control":
            job.control_request = ImportControlRequest.CANCEL
        if change == "match":
            file.matched_issue_cv_id = 480
        if change == "signature":
            file.source_signature = {"different": True}
        if change == "job":
            job.status = ImportJobStatus.IMPORTING
        if change == "additional":
            await add_file(db, series, "later.cbz", ImportedFileStatus.MATCHED)
        if change == "safety":
            file.status = ImportedFileStatus.SAFETY_BLOCKED
    await api(f"/{j}/confirm", confirm(action, preview), status=409)
    assert not (await api(f"/{j}/series"))["items"][0]["selected"]
    if change == "safety":
        await api(
            f"/{j}/preview", {"action": "select_file", "file_id": f, "selected": True}, status=409
        )


async def test_dismiss_only_an_exact_follow_up(api, sec_db):
    j, s, f = await seed(sec_db, completed=True, unmatched=True)
    async with sec_db.begin() as db:
        parent = await db.get(ImportedSeries, s)
        await add_file(db, parent, "kept.cbz")
        await add_file(db, parent, "unsafe.cbz", ImportedFileStatus.SAFETY_BLOCKED)
    action = {"action": "dismiss", "series_id": s}
    url = f"/{j}"
    await api(url + "/preview", {"action": "archive"}, status=409)
    preview = await api(url + "/preview", action)
    assert preview["affected_files"] == 1
    await api(url + "/confirm", confirm(action, preview))
    await api(url + "/confirm", confirm(action, preview), status=409)
    async with sec_db() as db:
        assert (await db.get(ImportedSeries, s)).status == ImportSeriesStatus.IMPORTED
        assert (await db.get(ImportedFile, f)).status == ImportedFileStatus.SKIPPED
    result = await api(url)
    assert result["follow_up"] and result["file_counts"] == {
        "skipped": 1,
        "safety_blocked": 1,
        "imported": 1,
    }
    assert (await api(url + "/files?follow_up_only=true"))["total"] == 1
    await api(url + "/preview", {"action": "archive"}, status=409)


async def test_archive_and_restore_preserve_records(api, sec_db):
    j, s, f = await seed(sec_db, completed=True)
    url = f"/{j}"
    await api(url + "/preview", {"action": "dismiss", "series_id": s}, status=409)
    for action in ("archive", "restore"):
        req = {"action": action}
        preview = await api(url + "/preview", req)
        body = confirm(req, preview)
        await api(url + "/confirm", body)
        await api(url + "/confirm", body, status=409)
        assert (await api("/history?archived=true"))["total"] == int(action == "archive")
        assert (await api("/history"))["total"] == int(action == "restore")
        assert (await api(url + "/files"))["items"][0]["id"] == f
    for action in ("rollback", "clear", "execute", "allow_size", "start", "retry_metadata"):
        await api(url + "/preview", {"action": action}, status=422)


async def test_archive_rechecks_child_follow_up(api, sec_db):
    j, _s, _ = await seed(sec_db, completed=True)
    action = {"action": "archive"}
    preview = await api(f"/{j}/preview", action)
    async with sec_db.begin() as db:
        db.add(
            ImportedStoryArc(
                import_job_id=j,
                source_kind=StoryArcSourceKind.FOLDER,
                source_key="private-source",
                source_ordinal=1,
                name="Two Worlds",
            )
        )
    await api(f"/{j}/confirm", confirm(action, preview), status=409)
    assert (await api(f"/{j}/story-arcs"))["items"][0]["name"] == "Two Worlds"
    assert (await api("/follow-up"))["total"] == 1


async def test_arc_review_changes_only_staged_entries(api, sec_db):
    from pullbox.models.story_arc import StoryArcResolutionState
    from pullbox.models.story_arc_import import ImportedStoryArcEntry

    j, _, f = await seed(sec_db)
    async with sec_db.begin() as db:
        arc = ImportedStoryArc(
            import_job_id=j,
            source_kind=StoryArcSourceKind.FOLDER,
            source_key="private-source",
            source_ordinal=1,
            name="Two Worlds",
        )
        db.add(arc)
        await db.flush()
        entry = ImportedStoryArcEntry(
            imported_story_arc_id=arc.id,
            source_ordinal=1,
            source_kind=StoryArcSourceKind.FOLDER,
            import_file_id=f,
            resolution_state=StoryArcResolutionState.CONFLICT,
        )
        db.add(entry)
        await db.flush()
    action = {"action": "select_arc", "arc_id": arc.id, "selected": True}
    url = f"/{j}"
    await api(url + "/preview", action, status=409)
    async with sec_db.begin() as db:
        (
            await db.get(ImportedStoryArcEntry, entry.id)
        ).resolution_state = StoryArcResolutionState.MISSING
    preview = await api(url + "/preview", action)
    assert preview["arc"]["entry_counts"] == {"missing": 1}
    async with sec_db.begin() as db:
        (await db.get(ImportedFile, f)).status = ImportedFileStatus.SAFETY_BLOCKED
    await api(url + "/confirm", confirm(action, preview), status=409)
    async with sec_db.begin() as db:
        (await db.get(ImportedFile, f)).status = ImportedFileStatus.MATCHED
    preview = await api(url + "/preview", action)
    await api(url + "/confirm", confirm(action, preview))
    result = (await api(url + "/story-arcs"))["items"][0]
    assert result["selected"] and result["library_story_arc_id"] is None
    async with sec_db() as db:
        chapter = await db.get(ImportedStoryArcEntry, entry.id)
        assert chapter.selected_for_import and not chapter.materialized_membership_id


async def test_dismiss_one_unmatched_file_under_a_matched_group(api, sec_db, tmp_path):
    j, s, f = await seed(sec_db, completed=True, unmatched=True)
    source = tmp_path / "original.cbz"
    source.write_bytes(b"untouched")
    async with sec_db.begin() as db:
        group = await db.get(ImportedSeries, s)
        group.status = ImportSeriesStatus.MATCHED
        (await db.get(ImportedFile, f)).file_path = str(source)
        await add_file(db, group, "other.cbz", ImportedFileStatus.NO_MATCH)
    url = f"/{j}"
    action = {"action": "dismiss_file", "file_id": f}
    review = await api(url + "/preview", action)
    assert review["file"]["id"] == f and review["affected_files"] == 1
    assert not review["series"]["actions"]
    await api(url + "/confirm", confirm(action, review))
    await api(url + "/confirm", confirm(action, review), status=409)
    open_files = await api(url + "/files?follow_up_only=true")
    assert open_files["total"] == 1 and open_files["items"][0]["file_name"] == "other.cbz"
    assert (await api(url + "/series"))["items"][0]["status"] == "matched"
    assert source.read_bytes() == b"untouched"


async def test_dismiss_unmatched_series_keeps_job_and_other_work(api, sec_db):
    async with sec_db.begin() as db:
        job, group = await finished(db)
        group.status = ImportSeriesStatus.NO_MATCH
    action = {"action": "dismiss", "series_id": group.id}
    url = f"/{job.id}"
    review = await api(url + "/preview", action)
    await api(url + "/confirm", confirm(action, review))
    assert (await api(url + "/series"))["items"][0]["status"] == "skipped"
    assert not (await api(url))["follow_up"]


async def test_previews_cannot_be_reused_after_restoring_history(api, sec_db):
    j, _, _ = await seed(sec_db, completed=True)
    url = f"/{j}"
    action = {"action": "archive"}
    old = await api(url + "/preview", action)
    await api(url + "/confirm", confirm(action, old))
    restore = {"action": "restore"}
    review = await api(url + "/preview", restore)
    await api(url + "/confirm", confirm(restore, review))
    await api(url + "/confirm", confirm(action, old), status=409)


async def test_history_preview_explains_scope_and_expires(api, sec_db, monkeypatch):
    from itsdangerous import TimestampSigner

    j, _, _ = await seed(sec_db, completed=True)
    url = f"/{j}"
    action = {"action": "archive"}
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 10000)
    preview = await api(url + "/preview", action)
    assert preview["job"] == await api(url)
    monkeypatch.setattr(TimestampSigner, "get_timestamp", lambda self: 10601)
    await api(url + "/confirm", confirm(action, preview), status=409)
    assert (await api(url))["archived_at"] is None


async def test_recovery_scope_does_not_reopen_unrelated_selections(api, sec_db):
    j, s, f = await seed(sec_db)
    async with sec_db.begin() as db:
        job = await db.get(ImportJob, j)
        job.progress_snapshot = {"deferred_recovery": {"state": "prepared", "series_ids": [s + 1]}}
    assert not (await api(f"/{j}/series"))["items"][0]["actions"]
    assert not (await api(f"/{j}/files"))["items"][0]["actions"]
    await api(
        f"/{j}/preview", {"action": "select_file", "file_id": f, "selected": False}, status=409
    )
    await api(
        f"/{j}/preview", {"action": "select_series", "series_id": s, "selected": True}, status=409
    )
