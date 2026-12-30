"""Classify saved catalogs consistently for the worker, import receipt and Activity."""

from sqlalchemy import ColumnElement, case, or_

from pullbox.models.series import IssueCatalogState, Series

RETRYABLE_ERROR_PREFIX = "Retryable ComicVine hydration failure: "
MANUAL_CATALOG_OUTCOMES = ("partial", "failed")


def retryable_catalog_error_filter() -> ColumnElement[bool]:
    return or_(
        Series.issue_catalog_error.startswith(RETRYABLE_ERROR_PREFIX),
        Series.issue_catalog_error.ilike("%HTTP 420%"),
        Series.issue_catalog_error.ilike("%HTTP 429%"),
        Series.issue_catalog_error.ilike("%rate limit%"),
    )


def catalog_outcome() -> ColumnElement[str]:
    state = Series.issue_catalog_state
    return case(
        (state == IssueCatalogState.PARTIAL, "partial"),
        (
            state.in_([IssueCatalogState.HYDRATING, IssueCatalogState.FAILED])
            & Series.comicvine_id.is_not(None)
            & retryable_catalog_error_filter(),
            "retry",
        ),
        (state == IssueCatalogState.FAILED, "failed"),
        (state == IssueCatalogState.HYDRATING, "pending"),
        else_="complete",
    )
