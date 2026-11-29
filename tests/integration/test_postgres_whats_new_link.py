"""Exercise Find & Add's existing-series and Watch intent at PostgreSQL migration head."""

from tests.api import test_whats_new_exact_add as direct
from tests.api import test_whats_new_find_add_api as links
from tests.api import test_whats_new_watch_api as watches
from tests.integration.test_postgres_gcd_series import sec_db as sec_db
from tests.integration.test_postgres_mylar import db_session as db_session
from tests.integration.test_postgres_mylar import migrated_database as migrated_database

pytest_plugins = ["conftest_security"]
actions_enabled = links.actions_enabled
release_cache = links.release_cache
published = direct.published
source_add_setup = links.source_add_setup
future_release = watches.future_release
test_changed_owner = links.test_link_only_never_creates_or_substitutes_a_series
test_native_identity = links.test_link_rechecks_the_selected_native_identity
test_watch_intent = watches.test_existing_release_link_requires_the_reviewed_watch
test_catalog_failure = direct.test_exact_add_reports_temporary_source_failures_not_invalid_catalogs
