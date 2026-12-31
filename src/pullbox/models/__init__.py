"""
Pullbox ORM models — imports all models so Alembic autogenerate discovers them.

Import Base from here for migration target_metadata.
"""

from pullbox.models.airdcpp import AirDcppAcquisition, AirDcppClientSettings
from pullbox.models.archive_metadata_publication import ArchiveMetadataPublication
from pullbox.models.audit_log import AuditEventType, AuditLog
from pullbox.models.base import Base, IdentityMixin, TimestampMixin
from pullbox.models.blocklist import BlocklistEntry, BlocklistReason
from pullbox.models.character import (
    CharacterMatch,
    CharacterOccurrence,
    CharacterRelation,
    CharacterTeam,
    IssueCharacterDecision,
    LibraryCharacter,
)
from pullbox.models.client import DownloadClientConfig
from pullbox.models.config import SystemConfig
from pullbox.models.content_attribution import ContentAppearance, ContentCredit, ContentLabel
from pullbox.models.content_references import ContentArcReference, ContentReprint
from pullbox.models.creator import (
    Creator,
    CreatorCredit,
    CreatorMatch,
    CreatorProfile,
    IssueCreator,
    IssueCreatorDecision,
)
from pullbox.models.dashboard import DashboardMetricRollup, DashboardStorageSnapshot
from pullbox.models.direct_acquisition import (
    DirectAcquisitionAttempt,
    DirectAcquisitionState,
    DirectArtifactAttempt,
    DirectArtifactFailureClass,
    DirectArtifactHostKind,
    DirectArtifactRouteKind,
    DirectArtifactState,
    DirectHostAccountState,
    DirectHostConfig,
    DirectHostOperationalResult,
    DirectHostReachabilityState,
    DirectProviderConfig,
    DirectProviderState,
    DirectProviderTrustLevel,
    DirectResolverConfig,
    DirectResolverKind,
    DirectResolverState,
)
from pullbox.models.download import DownloadClientType, DownloadHistory, DownloadState
from pullbox.models.health import (
    HealthCheckResult,
    HealthCurrentStatus,
    HealthIncident,
    HealthStatus,
)
from pullbox.models.import_job import (
    ImportedFile,
    ImportedFileStatus,
    ImportedSeries,
    ImportFileHandlingMode,
    ImportJob,
    ImportJobLog,
    ImportJobStatus,
    ImportSeriesStatus,
    ImportSourceType,
)
from pullbox.models.indexer import IndexerConfig, IndexerSource, IndexerType
from pullbox.models.issue import (
    Issue,
    IssueAppearance,
    IssueArcReference,
    IssueContent,
    IssueCoverBrand,
    IssueLabel,
    IssueLabelName,
    IssueRating,
    IssueReferenceLink,
    IssueSeriesGroup,
    IssueStatus,
    IssueTitleEntry,
    IssueType,
    IssueUniverse,
)
from pullbox.models.issue_edition import (
    IssueCoverListing,
    IssueEdition,
    IssueEditionIdentifier,
    IssueEditionPrice,
)
from pullbox.models.issue_variant import (
    IssueCoverRecovery,
    IssueVariant,
    IssueVariantCredit,
    IssueVariantIdentifier,
    IssueVariantSource,
    LibraryFileVariant,
)
from pullbox.models.library import (
    FileFormat,
    LibraryFile,
    LibraryRoot,
    LibraryRootPolicy,
    LibraryRootPolicySource,
    MatchConfidence,
)
from pullbox.models.library_conversion import LibraryConversion
from pullbox.models.library_removal import LibraryRemoval
from pullbox.models.locg_edition_parent import LocgEditionParent
from pullbox.models.matching_suggestion import MatchingSuggestion, SuggestionStatus
from pullbox.models.metadata_baseline import (
    IssueMetadataBaseline,
    SeriesMetadataBaseline,
    StoryArcMetadataBaseline,
)
from pullbox.models.metadata_catalog_checkpoint import SeriesCatalogCheckpoint
from pullbox.models.metadata_identity import (
    IssueExternalIdentity,
    IssueIdentityEvent,
    SeriesExternalIdentity,
    SeriesIdentityEvent,
    StoryArcIdentityEvent,
)
from pullbox.models.metadata_series_retry import MetadataSeriesRetry
from pullbox.models.metadata_source import MetadataSourceConfig
from pullbox.models.metadata_source_account import MetadataSourceAccount
from pullbox.models.operation_progress import (
    OperationProgress,
    OperationProgressState,
    OperationProgressTone,
    OperationProgressType,
    OperationProgressVisibility,
)
from pullbox.models.pending_match import InterventionDecision, PendingMatch, PendingMatchStatus
from pullbox.models.provider_cache import MetadataProviderCacheEntry
from pullbox.models.publication import PublicationClassification
from pullbox.models.publisher import Imprint, Publisher
from pullbox.models.reader import IssueReaderState, SeriesReaderBookmark, StoryArcReaderBookmark
from pullbox.models.scheduler_task_stat import ScheduledTaskStat
from pullbox.models.search_log import SearchLog, SearchType
from pullbox.models.series import (
    IssueCatalogState,
    Series,
    SeriesLabel,
    SeriesStatus,
    SeriesStatusOverride,
    SeriesType,
)
from pullbox.models.series_interest import SeriesInterest, SeriesInterestState
from pullbox.models.story_arc import (
    ImportedStoryArcStatus,
    IssueStoryArc,
    StoryArc,
    StoryArcExternalIdentity,
    StoryArcLifecycle,
    StoryArcPlacement,
    StoryArcPlacementMode,
    StoryArcPlacementOwnership,
    StoryArcPlacementState,
    StoryArcResolutionState,
    StoryArcSourceKind,
    StoryArcSymlinkStyle,
)
from pullbox.models.story_arc_import import ImportedStoryArc, ImportedStoryArcEntry
from pullbox.models.story_arc_sync import (
    StoryArcSyncReason,
    StoryArcSyncWork,
    StoryArcSyncWorkState,
)
from pullbox.models.subject import LibrarySubject, SubjectMembership
from pullbox.models.user import APIKey, User
from pullbox.models.whats_new import WhatsNewCacheKind, WhatsNewReleaseCache
from pullbox.utilities.models import (
    ItemState,
    JobState,
    JobType,
    LogLevel,
    UtilityJob,
    UtilityJobItem,
    UtilityJobLog,
)

__all__ = [
    "APIKey",
    "AirDcppAcquisition",
    "AirDcppClientSettings",
    "ArchiveMetadataPublication",
    "AuditEventType",
    "AuditLog",
    "Base",
    "BlocklistEntry",
    "BlocklistReason",
    "CharacterMatch",
    "CharacterOccurrence",
    "CharacterRelation",
    "CharacterTeam",
    "ContentAppearance",
    "ContentArcReference",
    "ContentCredit",
    "ContentLabel",
    "ContentReprint",
    "Creator",
    "CreatorCredit",
    "CreatorMatch",
    "CreatorProfile",
    "DashboardMetricRollup",
    "DashboardStorageSnapshot",
    "DirectAcquisitionAttempt",
    "DirectAcquisitionState",
    "DirectArtifactAttempt",
    "DirectArtifactFailureClass",
    "DirectArtifactHostKind",
    "DirectArtifactRouteKind",
    "DirectArtifactState",
    "DirectHostAccountState",
    "DirectHostConfig",
    "DirectHostOperationalResult",
    "DirectHostReachabilityState",
    "DirectProviderConfig",
    "DirectProviderState",
    "DirectProviderTrustLevel",
    "DirectResolverConfig",
    "DirectResolverKind",
    "DirectResolverState",
    "DownloadClientConfig",
    "DownloadClientType",
    "DownloadHistory",
    "DownloadState",
    "FileFormat",
    "HealthCheckResult",
    "HealthCurrentStatus",
    "HealthIncident",
    "HealthStatus",
    "IdentityMixin",
    "ImportFileHandlingMode",
    "ImportJob",
    "ImportJobLog",
    "ImportJobStatus",
    "ImportSeriesStatus",
    "ImportSourceType",
    "ImportedFile",
    "ImportedFileStatus",
    "ImportedSeries",
    "ImportedStoryArc",
    "ImportedStoryArcEntry",
    "ImportedStoryArcStatus",
    "Imprint",
    "IndexerConfig",
    "IndexerSource",
    "IndexerType",
    "InterventionDecision",
    "Issue",
    "IssueAppearance",
    "IssueArcReference",
    "IssueCatalogState",
    "IssueCharacterDecision",
    "IssueContent",
    "IssueCoverBrand",
    "IssueCoverListing",
    "IssueCoverRecovery",
    "IssueCreator",
    "IssueCreatorDecision",
    "IssueEdition",
    "IssueEditionIdentifier",
    "IssueEditionPrice",
    "IssueExternalIdentity",
    "IssueIdentityEvent",
    "IssueLabel",
    "IssueLabelName",
    "IssueMetadataBaseline",
    "IssueRating",
    "IssueReaderState",
    "IssueReferenceLink",
    "IssueSeriesGroup",
    "IssueStatus",
    "IssueStoryArc",
    "IssueTitleEntry",
    "IssueType",
    "IssueUniverse",
    "IssueVariant",
    "IssueVariantCredit",
    "IssueVariantIdentifier",
    "IssueVariantSource",
    "ItemState",
    "JobState",
    "JobType",
    "LibraryCharacter",
    "LibraryConversion",
    "LibraryFile",
    "LibraryFileVariant",
    "LibraryRemoval",
    "LibraryRoot",
    "LibraryRootPolicy",
    "LibraryRootPolicySource",
    "LibrarySubject",
    "LocgEditionParent",
    "LogLevel",
    "MatchConfidence",
    "MatchingSuggestion",
    "MetadataProviderCacheEntry",
    "MetadataSeriesRetry",
    "MetadataSourceAccount",
    "MetadataSourceConfig",
    "OperationProgress",
    "OperationProgressState",
    "OperationProgressTone",
    "OperationProgressType",
    "OperationProgressVisibility",
    "PendingMatch",
    "PendingMatchStatus",
    "PublicationClassification",
    "Publisher",
    "ScheduledTaskStat",
    "SearchLog",
    "SearchType",
    "Series",
    "SeriesCatalogCheckpoint",
    "SeriesExternalIdentity",
    "SeriesIdentityEvent",
    "SeriesInterest",
    "SeriesInterestState",
    "SeriesLabel",
    "SeriesMetadataBaseline",
    "SeriesReaderBookmark",
    "SeriesStatus",
    "SeriesStatusOverride",
    "SeriesType",
    "StoryArc",
    "StoryArcExternalIdentity",
    "StoryArcIdentityEvent",
    "StoryArcLifecycle",
    "StoryArcMetadataBaseline",
    "StoryArcPlacement",
    "StoryArcPlacementMode",
    "StoryArcPlacementOwnership",
    "StoryArcPlacementState",
    "StoryArcReaderBookmark",
    "StoryArcResolutionState",
    "StoryArcSourceKind",
    "StoryArcSymlinkStyle",
    "StoryArcSyncReason",
    "StoryArcSyncWork",
    "StoryArcSyncWorkState",
    "SubjectMembership",
    "SuggestionStatus",
    "SystemConfig",
    "TimestampMixin",
    "User",
    "UtilityJob",
    "UtilityJobItem",
    "UtilityJobLog",
    "WhatsNewCacheKind",
    "WhatsNewReleaseCache",
]
