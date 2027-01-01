"""Keep v1 credentials unchanged; scope v2 grants explicitly."""

import sqlalchemy as sa

from alembic import op

revision = "e26b901cb234"
down_revision = "d15a890ba123"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("api_keys", sa.Column("scopes", sa.JSON(none_as_null=True), nullable=True))


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT 1 FROM api_keys WHERE scopes IS NOT NULL LIMIT 1")):
        raise RuntimeError("Downgrade would discard API key scopes. Restore the backup.")
    op.drop_column("api_keys", "scopes")
