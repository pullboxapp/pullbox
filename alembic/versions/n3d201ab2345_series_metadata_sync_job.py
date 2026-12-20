"""Track series provider synchronization in the utility queue and history."""

from sqlalchemy import text

from alembic import op

revision = "n3d201ab2345"
down_revision = "m2c190fa1234"
branch_labels = None
depends_on = None

_PREVIOUS = (
    "file_convert",
    "mass_convert_pipeline",
    "mass_rename",
    "db_check_cleanup",
    "series_rescan",
    "export_library",
    "integrity_check",
    "library_permissions",
    "rollback",
    "file_metadata",
    "story_arc_cleanup",
    "metadata_enrichment",
)


def _replace(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("utility_jobs") as batch:
        batch.drop_constraint("ck_utility_jobs_job_type", type_="check")
        batch.create_check_constraint(
            "ck_utility_jobs_job_type", "job_type IN (" + ", ".join(repr(v) for v in values) + ")"
        )


def upgrade() -> None:
    _replace((*_PREVIOUS, "series_metadata_sync"))


def downgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT count(*) FROM utility_jobs WHERE job_type = 'series_metadata_sync'")
    ):
        raise RuntimeError("Remove series metadata synchronization jobs before downgrading.")
    _replace(_PREVIOUS)
