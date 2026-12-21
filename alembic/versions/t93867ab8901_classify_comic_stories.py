"""Separate supplemental billing from the main comic without removing any entries."""

import hashlib

import sqlalchemy as sa

from alembic import op

revision = "t93867ab8901"
down_revision = "s82756fa7890"
branch_labels = None
depends_on = None


def upgrade() -> None:
    db = op.get_bind()
    # Keep previous preview decisions. Never promote an unclassified entry by title.
    db.execute(
        sa.text("""
        UPDATE issue_contents SET content_kind = 'supplement'
        WHERE content_kind = 'story' AND (
            (source = 'locg' AND lower(trim(content_type))
                NOT IN ('story', 'story (recolor / remaster)'))
            OR (source IN ('gcd_local', 'gcd_api_v2') AND lower(trim(content_type))
                NOT IN ('story', 'comic story'))
        )
    """)
    )
    db.execute(
        sa.text("""
        UPDATE issue_contents SET content_kind = 'preview'
        WHERE source IN ('gcd_local', 'gcd_api_v2') AND content_kind = 'supplement'
            AND lower(trim(content_type)) IN
                ('preview', 'preview (from the publisher)', 'story excerpt')
    """)
    )

    # The credit key includes scope. Update the same observation in place so a
    # later complete roster can be recognized without replacing the evidence.
    rows = db.execute(
        sa.text("""
        SELECT c.id, c.content_external_id, e.content_kind, p.external_id AS person,
               c.credit_id, c.role_id, c.role
        FROM creator_credits c
        JOIN creator_profiles p ON p.id = c.profile_id
        JOIN issue_external_identities i ON i.id = c.identity_id
        LEFT JOIN series_external_identities s ON s.id = c.parent_id
        JOIN issue_contents e ON e.issue_id = i.issue_id AND e.source = c.source
            AND e.external_id = c.content_external_id AND e.issue_external_id = i.external_id
            AND e.series_external_id = coalesce(s.external_id, c.edition_parent_external_id)
        WHERE c.source IN ('locg','gcd_local','gcd_api_v2')
          AND (c.scope = 'story' AND e.content_kind IN ('supplement','preview')
            OR c.scope = 'supplement' AND e.content_kind = 'preview')
        ORDER BY c.id
    """)
    ).mappings()
    for batch in rows.partitions(500):
        updates = []
        for row in batch:
            key = (
                row["content_external_id"],
                row["content_kind"],
                row["person"],
                row["credit_id"],
                row["role_id"],
                row["role"],
            )
            updates.append(
                {
                    "id": row["id"],
                    "scope": row["content_kind"],
                    "key": hashlib.sha256(repr(key).encode()).hexdigest(),
                }
            )
        db.execute(
            sa.text("""
            UPDATE creator_credits SET scope = :scope, credit_key = :key WHERE id = :id
        """),
            updates,
        )


def downgrade() -> None:
    # The previous layout accepts these values. Reversing them would also
    # reclassify correctly indexed entries collected after the upgrade.
    pass
