"""Provider-scoped creator profiles and individual billing occurrences."""

import sqlalchemy as sa

from alembic import op

revision = "j9f867cd8901"
down_revision = "i8e756bc7890"
branch_labels = None
depends_on = None


def _timestamps():
    return [
        sa.Column(name, sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now())
        for name in ("created_at", "updated_at")
    ]


def upgrade():
    op.create_table(
        "creator_profiles",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("namespace", sa.String(24), nullable=False),
        sa.Column("external_id", sa.String(32), nullable=False),
        sa.Column("creator_id", sa.Integer, sa.ForeignKey("creators.id", ondelete="SET NULL")),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("aliases", sa.JSON),
        sa.Column("biography", sa.Text),
        sa.Column("resource_url", sa.String(2048)),
        sa.Column("image_url", sa.String(2048)),
        *_timestamps(),
        sa.UniqueConstraint("namespace", "external_id", name="uq_creator_profile_identity"),
        sa.CheckConstraint(
            "namespace IN ('comicvine','metron','locg','gcd')", name="ck_creator_profile_namespace"
        ),
    )
    op.create_index("ix_creator_profiles_creator_id", "creator_profiles", ["creator_id"])
    op.create_table(
        "creator_credits",
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column(
            "identity_id",
            sa.Integer,
            sa.ForeignKey("issue_external_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "parent_id",
            sa.Integer,
            sa.ForeignKey("series_external_identities.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "profile_id",
            sa.Integer,
            sa.ForeignKey("creator_profiles.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("source", sa.String(32), nullable=False),
        sa.Column("credit_key", sa.String(64), nullable=False),
        sa.Column("position", sa.Integer, nullable=False),
        sa.Column("scope", sa.String(16), nullable=False),
        sa.Column("content_external_id", sa.String(255)),
        sa.Column("credit_id", sa.String(32)),
        sa.Column("name_id", sa.String(32)),
        sa.Column("role_id", sa.String(32)),
        sa.Column("role", sa.String(100), nullable=False),
        sa.Column("raw_role", sa.String(100), nullable=False),
        sa.Column("credited_as", sa.String(255), nullable=False),
        *_timestamps(),
        sa.UniqueConstraint(
            "identity_id", "source", "credit_key", name="uq_creator_credit_observation"
        ),
        sa.CheckConstraint(
            "scope IN ('issue','story','cover','preview','supplement','production')",
            name="ck_creator_credit_scope",
        ),
    )
    for key in ("parent_id", "profile_id"):
        op.create_index(f"ix_creator_credits_{key}", "creator_credits", [key])


def downgrade():
    if op.get_bind().scalar(sa.text("SELECT 1 FROM creator_profiles LIMIT 1")):
        raise RuntimeError("Downgrade would discard creator profiles. Restore the backup.")
    op.drop_table("creator_credits")
    op.drop_table("creator_profiles")
