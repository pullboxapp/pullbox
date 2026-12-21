"""Only structured front-cover billing is evidence of who made a cover."""

import sqlite3
from contextlib import closing

from tests.unit.test_gcd_local_credits import credited_dump


def test_gcd_matches_the_exact_front_cover_and_active_person(tmp_path):
    from pullbox.providers.metadata.gcd_variant_facts import read_front_credits

    with closing(sqlite3.connect(credited_dump(tmp_path / "gcd.db"))) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            CREATE TABLE gcd_creator(
                id INTEGER PRIMARY KEY, gcd_official_name TEXT, deleted INTEGER);
            INSERT INTO gcd_creator VALUES (9002,'Dave Gibbons',0),(9003,'John Higgins',0),
                (9004,'Len Wein',0),(9001,'Alan Moore',1);
            ALTER TABLE gcd_story ADD COLUMN sequence_number INTEGER DEFAULT 0;
            ALTER TABLE gcd_story_credit ADD COLUMN credited_as TEXT;
            UPDATE gcd_story_credit SET credited_as='Dave' WHERE id=1;
            INSERT INTO gcd_story VALUES (206,13,7,0,0),(207,13,6,0,3);
            INSERT INTO gcd_story_credit VALUES
                (20,206,102,2,'',0,0,NULL),(21,207,103,4,'',0,0,NULL),
                (22,204,103,2,'',1,0,NULL),(23,204,101,3,'',0,0,NULL);
        """)
        credits = read_front_credits(db, [10, 13])
        assert [(c.person_id, c.credited_as, c.role) for c in credits[10]] == [
            ("9002", "Dave", "penciller"),
            ("9002", "Dave Gibbons", "inker"),
            ("9003", "John Higgins", "colorist"),
        ]
        assert [(c.person_id, c.role, c.content_external_id) for c in credits[13]] == [
            ("9004", "writer", "204")
        ]
        db.execute("INSERT INTO gcd_story VALUES (208,13,6,0,0)")
        assert not read_front_credits(db, [13])


def test_historical_codes_require_same_edition_not_a_cover_credit(tmp_path):
    from pullbox.providers.metadata.gcd_variant_facts import confirmed_fronts

    with closing(sqlite3.connect(credited_dump(tmp_path / "gcd.db"))) as db:
        db.row_factory = sqlite3.Row
        db.executescript("""
            ALTER TABLE gcd_issue ADD COLUMN barcode TEXT;
            ALTER TABLE gcd_issue ADD COLUMN isbn TEXT;
            ALTER TABLE gcd_issue ADD COLUMN no_isbn INTEGER DEFAULT 0;
            UPDATE gcd_issue SET barcode='75960620427400141', isbn='9780306406157',
                no_isbn=1 WHERE id=13;
        """)
        assert not confirmed_fronts(db, {13: (2999, None)})
        assert not confirmed_fronts(db, {13: (2998, 10)})
        assert not confirmed_fronts(db, {13: (2999, 11)})
        front = confirmed_fronts(db, {13: (2999, 10)})[13]
        assert front.barcode == "75960620427400141" and not front.isbn and not front.credits


def test_untagged_or_invalid_values_do_not_establish_a_cover_identity():
    from pullbox.services.variant_facts import codes

    assert not codes("75960620427000141", None, None)
    assert not codes("a description", None, None)
    assert codes("759606204274 00141", "978-0-306-40615-7", "SEP250982") == {
        "upc": ("759606204274 00141", "759606204274", "00141"),
        "isbn": ("978-0-306-40615-7", "9780306406157", None),
        "sku": ("SEP250982", "SEP250982", None),
    }
    assert codes("759606204274", None, None)["upc"][-1] is None
