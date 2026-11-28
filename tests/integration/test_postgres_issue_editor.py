"""Exercise the issue editor against a migrated PostgreSQL library."""

from tests.api import test_issue_metadata_editor as editor
from tests.integration.test_postgres_gcd_series import sec_db as sec_db
from tests.integration.test_postgres_mylar import db_session as db_session
from tests.integration.test_postgres_mylar import migrated_database as migrated_database

pytest_plugins = ["conftest_security"]
test_edit_identified_credits = editor.test_editor_adds_a_credit_beside_an_identified_creator
