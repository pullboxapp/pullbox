"""Tests for diagnostic package ZIP writer helpers."""

from __future__ import annotations

import io
import json
import zipfile

from pullbox.services.diagnostic_package_writer import build_diagnostic_zip


def test_build_diagnostic_zip_writes_json_artifacts_and_logs_directory() -> None:
    zip_bytes = build_diagnostic_zip(
        prefix="pullbox-diagnostic-test",
        json_artifacts={
            "system_info.json": {"python_version": "3.14.0"},
            "config.json": [{"key": "log_level", "value": "info"}],
        },
        config_xml=None,
        log_files=[],
    )

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        names = zf.namelist()
        assert "pullbox-diagnostic-test/system_info.json" in names
        assert "pullbox-diagnostic-test/config.json" in names
        assert "pullbox-diagnostic-test/logs/" in names
        assert json.loads(zf.read("pullbox-diagnostic-test/system_info.json")) == {
            "python_version": "3.14.0"
        }


def test_build_diagnostic_zip_sanitizes_json_without_database_snapshot() -> None:
    zip_bytes = build_diagnostic_zip(
        prefix="pullbox-diagnostic-test",
        json_artifacts={"system_info.json": {"ok": True, "password": "not-for-export"}},
        config_xml=("config_xml.xml", b"<Config />\n"),
        log_files=[("pullbox.log", b'{"event":"ready"}\n')],
    )

    with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
        assert zf.read("pullbox-diagnostic-test/config_xml.xml") == b"<Config />\n"
        assert zf.read("pullbox-diagnostic-test/logs/pullbox.log") == b'{"event":"ready"}\n'
        assert b"not-for-export" not in zf.read("pullbox-diagnostic-test/system_info.json")
        assert "pullbox-diagnostic-test/pullbox.db" not in zf.namelist()
