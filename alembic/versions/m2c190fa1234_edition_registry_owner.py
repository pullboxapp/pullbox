"""Bind standalone registry evidence to its confirmation and allow collected casts."""

import sqlalchemy as sa

from alembic import op

revision = "m2c190fa1234"
down_revision = "l1b089ef0123"
branch_labels = None
depends_on = None

TABLES = (("character_occurrences", "character"), ("creator_credits", "creator"))


def upgrade():
    with op.batch_alter_table("issue_appearances") as batch:
        batch.drop_constraint("ck_issue_appearance_position", type_="check")
        batch.create_check_constraint(
            "ck_issue_appearance_position",
            "position BETWEEN 0 AND 127 OR (kind = 'characters' AND position BETWEEN 128 AND 511)",
        )
    for table, kind in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.alter_column("parent_id", existing_type=sa.Integer(), nullable=True)
            batch.add_column(sa.Column("edition_event_id", sa.Integer()))
            batch.add_column(sa.Column("edition_series_id", sa.Integer()))
            batch.add_column(sa.Column("edition_revision", sa.Integer()))
            batch.add_column(sa.Column("edition_parent_external_id", sa.String(32)))
            batch.create_foreign_key(
                f"fk_{kind}_edition_event",
                "issue_identity_events",
                ["edition_event_id"],
                ["id"],
                ondelete="CASCADE",
            )
            batch.create_foreign_key(
                f"fk_{kind}_edition_series",
                "series",
                ["edition_series_id"],
                ["id"],
                ondelete="CASCADE",
            )
            batch.create_check_constraint(
                f"ck_{kind}_registry_owner",
                "(parent_id IS NOT NULL AND edition_event_id IS NULL AND edition_series_id IS NULL "
                "AND edition_revision IS NULL AND edition_parent_external_id IS NULL) OR "
                "(parent_id IS NULL AND edition_event_id IS NOT NULL "
                "AND edition_series_id IS NOT NULL "
                "AND edition_revision IS NOT NULL AND edition_parent_external_id IS NOT NULL)",
            )


def downgrade():
    if op.get_bind().scalar(
        sa.text("SELECT 1 FROM issue_appearances WHERE position >= 128 LIMIT 1")
    ):
        raise RuntimeError("Downgrade would discard characters. Restore the backup.")
    for table, _ in TABLES:
        if op.get_bind().scalar(sa.text(f"SELECT 1 FROM {table} WHERE parent_id IS NULL LIMIT 1")):
            raise RuntimeError(
                "Downgrade would discard standalone edition evidence. Restore the backup."
            )
    for table, kind in TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(f"ck_{kind}_registry_owner", type_="check")
            batch.drop_constraint(f"fk_{kind}_edition_event", type_="foreignkey")
            batch.drop_constraint(f"fk_{kind}_edition_series", type_="foreignkey")
            batch.drop_column("edition_event_id")
            batch.drop_column("edition_series_id")
            batch.drop_column("edition_revision")
            batch.drop_column("edition_parent_external_id")
            batch.alter_column("parent_id", existing_type=sa.Integer(), nullable=False)
    with op.batch_alter_table("issue_appearances") as batch:
        batch.drop_constraint("ck_issue_appearance_position", type_="check")
        batch.create_check_constraint("ck_issue_appearance_position", "position BETWEEN 0 AND 127")
