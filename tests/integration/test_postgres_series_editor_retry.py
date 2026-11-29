"""Keep the same series-sidecar retry boundary on both supported PostgreSQL majors."""

from tests.api import test_series_editor_recovery as recovery
from tests.api import test_series_metadata_editor as editor
from tests.integration.test_postgres_gcd_series import sec_db as sec_db
from tests.integration.test_postgres_mylar import db_session as db_session
from tests.integration.test_postgres_mylar import migrated_database as migrated_database

pytest_plugins = ["conftest_security"]
metadata_queue = editor.metadata_queue
sidecar_target = editor.sidecar_target
test_split_retry = recovery.test_split_folder_retry_does_not_rewrite_completed_targets
test_blocked_folder = editor.test_blocked_sidecar_is_visible_but_never_automatically_retryable
