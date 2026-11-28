"""Exercise the same GCD Add and signed Follow-up HTTP flows on PostgreSQL."""

import pytest

from pullbox import database
from tests.api import test_gcd_api_series_add as gcd
from tests.integration.test_postgres_mylar import db_session as db_session
from tests.integration.test_postgres_mylar import migrated_database as migrated_database

pytest_plugins = ["conftest_security"]
gcd_add_setup = gcd.gcd_add_setup
test_gcd_add = gcd.test_real_gcd_shape_previews_and_adds_two_canonical_issues
test_exact_follow_up = gcd.test_exact_gcd_follow_up_add_recover_and_rollback


@pytest.fixture
def sec_db(db_session):
    assert db_session.get_bind().dialect.name == "postgresql"
    return database.get_session_factory()
