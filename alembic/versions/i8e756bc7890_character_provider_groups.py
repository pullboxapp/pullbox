"""Keep independent LOCG reviews per provider and preserve earlier decisions."""

import sqlalchemy as sa

from alembic import op

revision = "i8e756bc7890"
down_revision = "h7d645ab6789"
branch_labels = None
depends_on = None


def _confirmed_index(name: str, columns: list[str]) -> None:
    confirmed = sa.text("decision = 'confirmed'")
    op.create_index(
        name,
        "character_matches",
        columns,
        unique=True,
        sqlite_where=confirmed,
        postgresql_where=confirmed,
    )


def upgrade() -> None:
    op.add_column("character_matches", sa.Column("target_source", sa.String(50)))
    op.execute(
        "UPDATE character_matches SET target_source = "
        "(SELECT source FROM library_characters WHERE id = character_matches.target_id)"
    )
    op.drop_index("uq_character_match_locg_id", table_name="character_matches")
    with op.batch_alter_table("character_matches") as batch:
        batch.alter_column("target_source", existing_type=sa.String(50), nullable=False)
        batch.create_check_constraint(
            "ck_character_match_source",
            "target_source IN ('comicvine_api','gcd_local','metron_api')",
        )
    _confirmed_index("uq_character_match_provider", ["locg_id", "target_source"])


def downgrade() -> None:
    if op.get_bind().scalar(
        sa.text(
            "SELECT 1 FROM character_matches WHERE decision = 'confirmed' "
            "GROUP BY locg_id HAVING count(*) > 1 LIMIT 1"
        )
    ):
        raise RuntimeError("Undo additional character matches before downgrading.")
    op.drop_index("uq_character_match_provider", table_name="character_matches")
    with op.batch_alter_table("character_matches") as batch:
        batch.drop_constraint("ck_character_match_source", type_="check")
        batch.drop_column("target_source")
    _confirmed_index("uq_character_match_locg_id", ["locg_id"])
