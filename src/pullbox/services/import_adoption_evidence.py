"""Source evidence for Clean Library copies and their reversal."""

from __future__ import annotations

import asyncio
import hashlib
import json
from typing import TYPE_CHECKING

from pullbox.core.exceptions import ConfigurationError
from pullbox.core.library_file_ownership import (
    build_file_identity_signature,
    build_managed_placement_signature,
    validate_file_identity_signature,
)

if TYPE_CHECKING:
    from pathlib import Path


def originals_digest(documents: dict[str, str] | None) -> str | None:
    """Bind the original documents without publishing their contents in the journal."""
    if documents is None:
        return None
    return hashlib.sha256(json.dumps(documents, sort_keys=True).encode()).hexdigest()


async def verify_adoption_source(
    path: Path, signature: dict[str, object], *checksums: object
) -> str:
    """Require both the referenced file identity and every available content proof."""

    def verify() -> str:
        validate_file_identity_signature(signature, build_file_identity_signature(path))
        current = build_managed_placement_signature(path)
        validate_file_identity_signature(signature, current)
        digest = str(current["content_digest"])
        if any(
            value is not None and value != digest
            for value in (*checksums, signature.get("content_digest"))
        ):
            raise ConfigurationError(
                "The original file checksum changed. Review the source before retrying."
            )
        return digest

    return await asyncio.to_thread(verify)
