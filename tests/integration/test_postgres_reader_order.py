"""Exercise exact series numbering and independent arc order at PostgreSQL migration head."""

from tests.api import test_reader_api as reader
from tests.integration.test_postgres_gcd_series import sec_db as sec_db
from tests.integration.test_postgres_mylar import db_session as db_session
from tests.integration.test_postgres_mylar import migrated_database as migrated_database

pytest_plugins = ["conftest_security"]
test_lettered_numbers = reader.test_reader_navigates_exact_issue_numbers_in_series_order
test_saved_arc_order = (
    reader.test_arc_manifest_follows_saved_cross_series_order_without_skipping_gaps
)
