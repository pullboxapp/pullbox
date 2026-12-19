"""Keep explicit creator references without merging credited people."""

import sqlalchemy as sa

from alembic import op

revision = "k0a978de9012"
down_revision = "j9f867cd8901"
branch_labels = None
depends_on = None

_TABLE = "creator_profiles"
_IDS = ("metron_cv_id", "metron_gcd_id")


def upgrade():
    op.add_column(_TABLE, sa.Column("checked_at", sa.DateTime(timezone=True)))
    for name in _IDS:
        op.add_column(_TABLE, sa.Column(name, sa.String(32)))
        op.create_index(f"ix_creator_profiles_{name}", _TABLE, [name])


def downgrade():
    for name in reversed(_IDS):
        op.drop_index(f"ix_creator_profiles_{name}", table_name=_TABLE)
        op.drop_column(_TABLE, name)
    op.drop_column(_TABLE, "checked_at")
