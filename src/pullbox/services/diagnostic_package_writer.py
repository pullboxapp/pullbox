"""Diagnostic package ZIP writing helpers."""

from __future__ import annotations

import io
import json
import zipfile
from typing import TYPE_CHECKING

from pullbox.services.diagnostic_sanitizer import sanitize_package

if TYPE_CHECKING:
    from collections.abc import Iterable, Mapping


def build_diagnostic_zip(
    *,
    prefix: str,
    json_artifacts: Mapping[str, object],
    config_xml: tuple[str, bytes] | None,
    log_files: Iterable[tuple[str, bytes]],
) -> bytes:
    """Build the diagnostic ZIP bytes from collected artifacts."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, payload in json_artifacts.items():
            zf.writestr(
                f"{prefix}/{name}",
                json.dumps(sanitize_package(payload), indent=2),
            )

        if config_xml is not None:
            zf.writestr(f"{prefix}/config_xml.xml", config_xml[1])

        # Always create the logs/ directory entry, even if no log files were found.
        zf.mkdir(f"{prefix}/logs")
        for log_name, log_content in log_files:
            zf.writestr(f"{prefix}/logs/{log_name}", log_content)

    return buf.getvalue()
