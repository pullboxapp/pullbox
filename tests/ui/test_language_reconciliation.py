"""Legacy Series languages: verified spelling changes, never guesses or unlocks."""

import re
import sys
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import select

from pullbox.core.metadata_identity import MetadataEntityKind as Kind
from pullbox.models import Series
from pullbox.models.metadata_baseline import SeriesMetadataBaseline
from pullbox.schemas.metadata_snapshot import (
    FieldOrigin,
    MetadataSnapshot,
    MetadataValues,
    field_domain,
)
from pullbox.services.auth_service import SESSION_COOKIE_NAME, AuthService
from pullbox.services.metadata_baselines import MetadataBaselineWrite, save_metadata_baselines

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
pytest_plugins = ["conftest_security"]

URL = "/utilities/reconcile-metadata"


async def test_language_reconciliation_requires_verified_unlocked_selection(
    authenticated_client, sec_db
):
    async with sec_db.begin() as db:
        ids = []
        for title, value, saved in [
            ("Ready", "en-US", "English"),
            ("Locked", "FR", "FR"),
            ("Disagreement", "English", "French"),
            ("Uncertain", "mul", "mul"),
            ("Unselected", "fre", "fre"),
            ("Unverified", "pt-BR", None),
        ]:
            row = Series(title=title, sort_title=title, language=value)
            db.add(row)
            await db.flush()
            ids.append(row.id)
            if saved:
                snapshot = MetadataSnapshot(
                    entity_kind=Kind.SERIES,
                    identities=(),
                    values=MetadataValues(language=saved),
                    origins=(
                        FieldOrigin(
                            field="language",
                            domain=field_domain(Kind.SERIES, "language"),
                            user_override=title == "Locked",
                            observed_at=datetime.now(UTC),
                        ),
                    ),
                )
                await save_metadata_baselines(db, [MetadataBaselineWrite(row.id, snapshot)])

    preview = await authenticated_client.get(URL, params={"preview": "languages"})
    action = URL + "/languages"
    form = re.search(rf'<form method="post" action="{action}".*?</form>', preview.text, re.S)
    assert form and "en - English" in form.group() and "fr - French" in form.group()
    assert "2 ready to update" in form.group() and "4 held for review" in form.group()
    proof = re.search(r'name="preview_token" value="([^"]+)"', form.group()).group(1)
    headers = {"HX-Request": "true", "Origin": "http://testserver"}
    data = {"preview_token": proof, "selected": str(ids[0])}
    assert (await authenticated_client.post(action, data=data, headers=headers)).status_code == 403
    token = authenticated_client.cookies.get(SESSION_COOKIE_NAME)
    headers["X-CSRF-Token"] = AuthService.get_csrf_token_from_session(token)
    for held in ids[1:4] + ids[5:]:
        denied = await authenticated_client.post(
            action, data=dict(data, selected=str(held)), headers=headers
        )
        assert "Nothing was changed" in denied.text
    async with sec_db() as db:
        assert (await db.get(Series, ids[0])).language == "en-US"
    result = await authenticated_client.post(action, data=data, headers=headers)
    assert "Updated 1 series language." in result.text and "No files were changed." in result.text
    retry = await authenticated_client.post(action, data=data, headers=headers)
    assert "Nothing was changed" in retry.text
    async with sec_db() as db:
        assert list(
            await db.scalars(select(Series.language).where(Series.id.in_(ids)).order_by(Series.id))
        ) == ["en", "FR", "English", "mul", "fre", "pt-BR"]
        baseline = await db.scalar(
            select(SeriesMetadataBaseline).where(SeriesMetadataBaseline.series_id == ids[0])
        )
        updated = MetadataSnapshot.model_validate_json(baseline.snapshot_json)
        assert updated.values.language == "en"
        assert not updated.origins[0].user_override
