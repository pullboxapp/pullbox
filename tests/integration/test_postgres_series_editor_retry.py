"""Keep series sidecar and comic metadata retry boundaries on both PostgreSQL majors."""

from tests.api import test_series_editor_recovery as recovery
from tests.api import test_series_metadata_editor as editor
from tests.api import test_series_metadata_propagation as selected_files
from tests.api import test_series_propagation_retries as propagation
from tests.integration.test_postgres_gcd_series import sec_db as sec_db
from tests.integration.test_postgres_mylar import db_session as db_session
from tests.integration.test_postgres_mylar import migrated_database as migrated_database

pytest_plugins = ["conftest_security"]
metadata_queue = editor.metadata_queue
queue = selected_files.queue
sidecar_target = editor.sidecar_target
test_split_retry = recovery.test_split_folder_retry_does_not_rewrite_completed_targets
test_blocked_folder = editor.test_blocked_sidecar_is_visible_but_never_automatically_retryable
test_comic_retry_pages = (
    propagation.test_repeated_retries_keep_every_selected_issue_on_exactly_one_results_page
)
test_changed_publication = (
    selected_files.test_changed_publication_requires_review_before_retry_without_replaying
)
test_held_batch = propagation.test_unverified_file_blocks_old_batch_retry_without_blaming_siblings
test_cancelled_before_dispatch = (
    propagation.test_cancel_before_dispatch_lists_the_scope_but_only_retries_approved_writes
)
