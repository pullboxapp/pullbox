"""Exercise the same GCD Add and signed Follow-up HTTP flows on PostgreSQL."""

import pytest

from pullbox import database
from tests.api import test_gcd_api_series_add as gcd
from tests.api import test_gcd_local_catalog_status as catalogs
from tests.api import test_gcd_local_restore as restore
from tests.integration.test_postgres_mylar import db_session as db_session
from tests.integration.test_postgres_mylar import migrated_database as migrated_database

pytest_plugins = ["conftest_security"]
gcd_add_setup = gcd.gcd_add_setup
test_gcd_add = gcd.test_real_gcd_shape_previews_and_adds_two_canonical_issues
test_exact_follow_up = gcd.test_exact_gcd_follow_up_add_recover_and_rollback
test_local_catalog_restore = (
    restore.test_restore_swaps_catalogs_and_search_without_touching_dump_files
)
test_restore_races = restore.test_restore_preflight_is_not_authority_to_overwrite_later_changes
test_retained_restore_choice = restore.test_replacement_keeps_the_last_usable_restore_choice
test_concurrent_replacement = restore.test_mount_check_cannot_overwrite_a_more_recent_replacement
test_interrupted_candidate = (
    restore.test_candidate_must_still_be_valid_when_the_settings_lock_is_acquired
)
test_local_catalog_rotation = (
    catalogs.test_rechecking_or_replacing_same_path_preserves_last_distinct_catalog
)
test_local_catalog_status = (
    catalogs.test_catalog_status_distinguishes_saved_evidence_from_current_file
)


@pytest.fixture
def sec_db(db_session):
    assert db_session.get_bind().dialect.name == "postgresql"
    return database.get_session_factory()
