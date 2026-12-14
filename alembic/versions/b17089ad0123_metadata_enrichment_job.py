"""Admit library-only metadata enrichment to the utility queue."""

from sqlalchemy import text

from alembic import op

revision = "b17089ad0123"
down_revision = "a06f789c9012"
branch_labels = None
depends_on = None

_OLD = (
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
)


def _replace(values: tuple[str, ...]) -> None:
    with op.batch_alter_table("utility_jobs") as batch:
        batch.drop_constraint("ck_utility_jobs_job_type", type_="check")
        batch.create_check_constraint(
            "ck_utility_jobs_job_type", "job_type IN (" + ", ".join(repr(v) for v in values) + ")"
        )


def upgrade() -> None:
    _replace((*_OLD, "metadata_enrichment"))


def downgrade() -> None:
    if op.get_bind().scalar(
        text("SELECT count(*) FROM utility_jobs WHERE job_type = 'metadata_enrichment'")
    ):
        raise RuntimeError("Remove saved metadata enrichment jobs before downgrading.")
    _replace(_OLD)
