"""A verified occurrence owns its credits and labels, not the whole issue."""

import sqlite3
from contextlib import closing

import pytest
from sqlalchemy import select

from pullbox.models import IssueContent, IssueLabelName
from pullbox.providers.metadata.gcd_local_contents import read_contents
from pullbox.services.metadata_credits import read_issue_credits
from tests.integration.metadata_identity.test_issue_contents import catalog, refresh, registry
from tests.integration.metadata_identity.test_issue_refresh import seed_gcd_link
from tests.integration.metadata_identity.test_series_adoption import (
    configured_sources,  # noqa: F401
)


def rich_dump(path):
    catalog(path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript("""
        ALTER TABLE gcd_story ADD COLUMN genre TEXT;
        ALTER TABLE gcd_story ADD COLUMN script TEXT;
        UPDATE gcd_story SET genre='drama; humor',script='? (photograph)' WHERE id=103;
        UPDATE gcd_story SET genre='drama' WHERE id=101;
        CREATE TABLE gcd_creator_name_detail(
            id INTEGER PRIMARY KEY,name TEXT,deleted INTEGER,creator_id INTEGER);
        INSERT INTO gcd_creator_name_detail VALUES
            (10,'Sam',0,73),(11,'Sam',0,74),(12,'Wrong issue',0,75);
        CREATE TABLE gcd_credit_type(id INTEGER PRIMARY KEY,name TEXT,sort_code INTEGER);
        INSERT INTO gcd_credit_type VALUES(1,'script',10),(2,'inks',20);
        CREATE TABLE gcd_story_credit(
            id INTEGER PRIMARY KEY,story_id INTEGER,creator_id INTEGER,credit_type_id INTEGER,
            is_credited INTEGER DEFAULT 0,credited_as TEXT,is_signed INTEGER DEFAULT 0,
            signed_as TEXT,signature_id INTEGER,uncertain INTEGER DEFAULT 0,
            credit_name TEXT,is_sourced INTEGER DEFAULT 0,sourced_by TEXT,
            deleted INTEGER DEFAULT 0);
        CREATE INDEX by_story ON gcd_story_credit(story_id);
        INSERT INTO gcd_story_credit(id,story_id,creator_id,credit_type_id) VALUES
            (8,101,11,2),(9,101,10,1),(10,102,10,2),(11,105,12,1),(12,101,12,1);
        UPDATE gcd_story_credit SET is_signed=1, signed_as='S.',signature_id=22,
            credited_as='S.A.',is_credited=1,credit_name='plot',uncertain=1,
            is_sourced=1,sourced_by='editor' WHERE id=9;
        UPDATE gcd_story_credit SET deleted=1 WHERE id=12;
        CREATE TABLE django_content_type(id INTEGER PRIMARY KEY,app_label TEXT,model TEXT);
        INSERT INTO django_content_type VALUES
            (2,'gcd','issue'),(3,'gcd','series'),(5,'other','story'),(97,'gcd','story');
        CREATE TABLE taggit_tag(id INTEGER PRIMARY KEY,name TEXT);
        INSERT INTO taggit_tag VALUES(21,'rain'),(22,'New York, NY'),(23,'wrong parent');
        CREATE TABLE taggit_taggeditem(id INTEGER PRIMARY KEY,object_id INTEGER,
            content_type_id INTEGER,tag_id INTEGER);
        INSERT INTO taggit_taggeditem VALUES (1,102,97,22),(2,102,97,21),(3,102,2,23),
            (4,102,3,23),(5,102,5,23),(6,105,97,23),(7,104,97,23);
        """)
    return path


def test_reads_in_batches_without_loading_issue_or_series_keywords(tmp_path):
    path = rich_dump(tmp_path / "gcd.db")
    with closing(sqlite3.connect(path)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""WITH RECURSIVE n(x) AS (VALUES(4) UNION ALL SELECT x+1 FROM n WHERE x<103)
          INSERT INTO gcd_story(id,issue_id,sequence_number,type_id,title_inferred,
          page_count_uncertain) SELECT x+1000,9000,x,19,0,0 FROM n""")
        queries = []
        db.set_trace_callback(queries.append)
        contents = read_contents(db, 9000)
    assert len(contents) == 103
    assert [k.name for k in contents[0].keywords] == ["New York, NY", "rain"]
    assert contents[1].genres == ("drama",)
    assert contents[2].genres == ("drama", "humor")
    assert [c.creator_external_id for c in contents[1].credits] == ["73", "74"]
    assert not contents[1].keywords
    assert sum("FROM gcd_story_credit" in q for q in queries) == 1
    assert sum("JOIN taggit_taggeditem" in q for q in queries) == 1


async def stored(factory):
    from pullbox.models import ContentCredit, ContentLabel

    async with factory() as session:
        credits = (
            await session.execute(
                select(IssueContent.external_id, ContentCredit)
                .join_from(ContentCredit, IssueContent)
                .order_by(IssueContent.sequence_number, ContentCredit.position)
            )
        ).all()
        labels = (
            await session.execute(
                select(IssueContent.external_id, ContentLabel, IssueLabelName.name)
                .join_from(ContentLabel, IssueContent)
                .join_from(ContentLabel, IssueLabelName)
                .order_by(IssueContent.sequence_number, ContentLabel.kind, ContentLabel.position)
            )
        ).all()
    return credits, labels


async def test_story_details_remain_separate_idempotent_and_atomic(identity_probe_db, tmp_path):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = rich_dump(tmp_path / "gcd.db")
    from pullbox.core.metadata_identity import MetadataSource

    source = await registry(path)
    ordinary = await source.issue(MetadataSource.GCD_LOCAL, "9000")
    assert ordinary.data.indexed_contents is None
    async with factory() as db:
        before = await read_issue_credits(db, [issue_id])
    await refresh(factory, issue_id, path, commit=False)
    assert await stored(factory) == ([], [])
    await refresh(factory, issue_id, path)
    credits, labels = await stored(factory)
    assert [(story, c.external_id, c.role, c.creator_name) for story, c in credits] == [
        ("102", "10", "inks", "Sam"),
        ("101", "9", "script", "Sam"),
        ("101", "8", "inks", "Sam"),
        ("103", None, "script", None),
    ]
    script = credits[1][1]
    assert script.uncertain and script.is_signed and script.is_credited and script.is_sourced
    assert (
        script.credited_as,
        script.signed_as,
        script.signature_external_id,
        script.credit_name,
        script.sourced_by,
    ) == ("S.A.", "S.", "22", "plot", "editor")
    assert (script.name_external_id, script.creator_external_id) == ("10", "73")
    assert credits[2][1].creator_external_id == "74"
    assert credits[3][1].literal_text == "? (photograph)"
    assert credits[3][1].creator_external_id is None
    assert [(story, row.kind, row.external_id, name) for story, row, name in labels] == [
        ("102", "keywords", "22", "New York, NY"),
        ("102", "keywords", "21", "rain"),
        ("101", "genres", None, "drama"),
        ("103", "genres", None, "drama"),
        ("103", "genres", None, "humor"),
    ]
    await refresh(factory, issue_id, path)
    again = await stored(factory)
    assert [c.id for _, c in again[0]] == [c.id for _, c in credits]
    assert [row.id for _, row, _ in again[1]] == [row.id for _, row, _ in labels]
    async with factory() as db:
        assert await read_issue_credits(db, [issue_id]) == before
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE gcd_story_credit SET credited_as='New credit' WHERE id=9")
        db.execute("UPDATE taggit_tag SET name='storm' WHERE id=21")
    await refresh(factory, issue_id, path)
    changed, tags = await stored(factory)
    assert changed[1][1].credited_as == "New credit" and tags[1][2] == "storm"
    assert changed[0][1].id == credits[0][1].id and tags[2][1].id == labels[2][1].id


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM gcd_creator_name_detail WHERE id=11; DELETE FROM taggit_tag WHERE id=21;",
        "DELETE FROM gcd_story_credit WHERE id=8; DELETE FROM taggit_taggeditem WHERE id=2;",
        "UPDATE gcd_story_credit SET uncertain=7 WHERE id=8;"
        "UPDATE taggit_tag SET name='incomplete'||char(0)||'value' WHERE id=21;",
        "DROP TABLE gcd_story_credit; DROP TABLE taggit_taggeditem;",
        "UPDATE gcd_story_credit SET signed_as='' WHERE id=9;"
        "UPDATE taggit_tag SET name=' ' WHERE id=21;",
        "UPDATE gcd_story_credit SET creator_id=12 WHERE id=8;"
        "UPDATE taggit_taggeditem SET tag_id=23 WHERE id=2;",
    ],
)
async def test_incomplete_attribution_does_not_replace_saved_lists(
    identity_probe_db, tmp_path, damage
):
    _, factory, _ = identity_probe_db
    issue_id, _ = await seed_gcd_link(factory)
    path = rich_dump(tmp_path / "gcd.db")
    await refresh(factory, issue_id, path)
    with closing(sqlite3.connect(path)) as db, db:
        db.executescript(
            """UPDATE gcd_story_credit SET credited_as='Partial' WHERE id=9;
        UPDATE taggit_tag SET name='Partial' WHERE id=22;
        UPDATE gcd_story SET genre='drama; ; partial' WHERE id=103;"""
            + damage
        )
    await refresh(factory, issue_id, path)
    credits, labels = await stored(factory)
    assert credits[1][1].credited_as == "S.A."
    assert [name for _, _, name in labels] == ["New York, NY", "rain", "drama", "drama", "humor"]
