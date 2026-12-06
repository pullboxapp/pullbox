"""Contracts for the release workflow's stable Discord handoff."""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from scripts import submit_stable_release_handoff as handoff

TAG = "v1.3.0"
RELEASE_ID = 24
SHA = "a" * 40
DIGEST = f"sha256:{'b' * 64}"
CHANGELOG = "### Added\n\n- A new reader.\n- Integrity checks for exported files."
PUBLISHED = "2026-12-05T21:29:35Z"
TOKEN = "synthetic-GitHub-token"
SECRET = "s" * 32
GITHUB = "api.github.com"
NOTIFIER = "notifier-production-a0071f00.up.railway.app"


def _release(**overrides: object) -> dict[str, object]:
    return {
        "id": RELEASE_ID,
        "url": f"https://{GITHUB}/repos/pullboxapp/pullbox/releases/{RELEASE_ID}",
        "html_url": f"https://github.com/pullboxapp/pullbox/releases/tag/{TAG}",
        "tag_name": TAG,
        "draft": False,
        "prerelease": False,
        "published_at": PUBLISHED,
        "body": (
            f"## What's Changed\n\n{CHANGELOG}\n\n"
            "## Commit Details\n\n### ✨ Features\n\n- Implement reader\n\n"
            "## 🐳 Docker Images\n\n```bash\ndocker pull pullbox/pullbox:1.3.0\n```\n\n"
            f"**Digest:** `{DIGEST}`\n\n"
            "## 🔐 Image Verification\n\nRelease images are signed.\n"
        ),
        **overrides,
    }


class StableHandoffTests(unittest.TestCase):
    def _submit(self, **overrides: object) -> str:
        options = {
            "tag": TAG,
            "release_id": RELEASE_ID,
            "commit_sha": SHA,
            "image_digest": DIGEST,
            "changelog": f"\n{CHANGELOG}\n",
            "github_token": TOKEN,
            "secret": SECRET,
            "cutover_at": PUBLISHED,
            **overrides,
        }
        return handoff.submit_stable_release_handoff(**options)  # type: ignore[arg-type]

    def test_canonical_release_queues_exact_signed_handoff(self) -> None:
        with patch.object(handoff, "_request_json") as request:
            request.side_effect = [(200, _release()), (202, {"status": "queued", "tag": TAG})]

            self.assertEqual(self._submit(), "queued")

        get_call, post_call = request.call_args_list
        self.assertEqual(get_call.args, (GITHUB, f"/repos/pullboxapp/pullbox/releases/tags/{TAG}"))
        self.assertEqual(get_call.kwargs["method"], "GET")
        self.assertEqual(get_call.kwargs["headers"]["Authorization"], f"Bearer {TOKEN}")
        self.assertNotIn("body", get_call.kwargs)
        self.assertEqual(post_call.args, (NOTIFIER, "/stable-release"))
        self.assertEqual(post_call.kwargs["method"], "POST")
        self.assertNotIn("Authorization", post_call.kwargs["headers"])
        body = post_call.kwargs["body"]
        self.assertEqual(
            json.loads(body),
            {
                "schema_version": 1,
                "repository_id": 1264638089,
                "repository": "pullboxapp/pullbox",
                "tag": TAG,
                "release_id": RELEASE_ID,
                "commit_sha": SHA,
                "image_digest": DIGEST,
                "changelog": CHANGELOG,
                "published_at": PUBLISHED,
            },
        )
        expected = hmac.new(
            SECRET.encode(), b"pullbox-stable-handoff-v1\n" + body, hashlib.sha256
        ).hexdigest()
        self.assertEqual(
            post_call.kwargs["headers"]["X-Pullbox-Signature-256"], f"sha256={expected}"
        )

    def test_pre_cutover_release_skips_without_post_or_secret(self) -> None:
        with patch.object(handoff, "_request_json", return_value=(200, _release())) as request:
            self.assertEqual(self._submit(cutover_at="2026-12-05T21:29:36Z", secret=""), "skipped")
        self.assertEqual(request.call_count, 1)

    def test_refuses_releases_other_than_exact_canonical_published_final(self) -> None:
        for field, value in (
            ("url", f"https://{GITHUB}/repos/other/pullbox/releases/{RELEASE_ID}"),
            ("html_url", f"https://github.com/pullboxapp/other/releases/tag/{TAG}"),
            ("id", RELEASE_ID + 1),
            ("id", float(RELEASE_ID)),
            ("tag_name", "v1.2.0"),
            ("draft", True),
            ("draft", 0),
            ("prerelease", True),
            ("published_at", None),
            ("published_at", "2026-12-05T21:29:35+00:00"),
            ("published_at", "2026-12-32T21:29:35Z"),
        ):
            release = _release(**{field: value})
            with (
                self.subTest(field=field, value=value),
                patch.object(handoff, "_request_json", return_value=(200, release)) as request,
            ):
                with self.assertRaises(handoff.HandoffError):
                    self._submit()
                self.assertEqual(request.call_count, 1)

    def test_refuses_altered_or_ambiguous_notes_or_digest(self) -> None:
        body = str(_release()["body"])
        digest_line = f"**Digest:** `{DIGEST}`"
        for altered in (
            body.replace(CHANGELOG, CHANGELOG.replace("A new reader.", "A different reader.")),
            body.replace(CHANGELOG, CHANGELOG.replace("- A new", "  - A new")),
            body.replace("## Commit Details", "## Other Details"),
            body.replace("## Commit Details", "## Commit Details\n\n## Commit Details"),
            body.replace("## 🐳 Docker Images", "## Untrusted Docker Images"),
            body.replace(digest_line, f"**Digest:** `sha256:{'c' * 64}`"),
            body.replace(digest_line, f"{digest_line}\n{digest_line}"),
            body.replace(digest_line, "") + digest_line,
        ):
            with (
                patch.object(
                    handoff, "_request_json", return_value=(200, _release(body=altered))
                ) as request,
                self.assertRaises(handoff.HandoffError),
            ):
                self._submit()
            self.assertEqual(request.call_count, 1)

    def test_only_expected_response_pairs_successful(self) -> None:
        response = (200, {"status": "already-queued", "tag": TAG})
        with patch.object(handoff, "_request_json", side_effect=[(200, _release()), response]):
            self.assertEqual(self._submit(), "already-queued")

        for status, receipt in (
            (200, {"status": "queued", "tag": TAG}),
            (202, {"status": "already-queued", "tag": TAG}),
            (202, {"status": "queued", "tag": "v1.3.1"}),
            (202, {"status": "queued"}),
            (202, [TAG, "queued"]),
            (302, {"status": "queued", "tag": TAG}),
        ):
            with (
                self.subTest(status=status, receipt=receipt),
                patch.object(
                    handoff, "_request_json", side_effect=[(200, _release()), (status, receipt)]
                ) as request,
            ):
                with self.assertRaises(handoff.HandoffError):
                    self._submit()
                self.assertEqual(request.call_count, 2)

    def test_invalid_workflow_values_never_use_transport(self) -> None:
        for overrides in (
            {"tag": "v1.3.0-edge"},
            {"tag": "v01.3.0"},
            {"tag": "v12345678901.3.0"},
            {"release_id": True},
            {"release_id": 2**63},
            {"commit_sha": SHA.upper()},
            {"image_digest": DIGEST.upper()},
            {"changelog": "é" * 32769},
            {"changelog": "\n  "},
            {"cutover_at": "2026-12-05T21:29:35.00Z"},
            {"github_token": ""},
        ):
            with (
                self.subTest(field=next(iter(overrides))),
                patch.object(handoff, "_request_json") as request,
            ):
                with self.assertRaises(handoff.HandoffError):
                    self._submit(**overrides)
                request.assert_not_called()

    def test_invalid_secret_does_not_send_post(self) -> None:
        with (
            patch.object(handoff, "_request_json", return_value=(200, _release())) as request,
            self.assertRaises(handoff.HandoffError),
        ):
            self._submit(secret="short")
        self.assertEqual(request.call_count, 1)

    def test_redirect_and_error_details_are_not_used_or_disclosed(self) -> None:
        with (
            patch.object(
                handoff, "_request_json", return_value=(307, {"message": f"{TOKEN} {SECRET}"})
            ) as request,
            self.assertRaises(handoff.HandoffError) as captured,
        ):
            self._submit()
        self.assertNotIn(TOKEN, str(captured.exception))
        self.assertNotIn(SECRET, str(captured.exception))
        self.assertEqual(request.call_count, 1)

    def test_https_transport_does_not_follow_redirect_or_read_its_body(self) -> None:
        with patch.object(handoff.http.client, "HTTPSConnection") as connect:
            connection = connect.return_value
            response = connection.getresponse.return_value.__enter__.return_value
            response.status = 307
            response.getheader.return_value = "https://elsewhere.invalid/collect"

            self.assertEqual(
                handoff._request_json(NOTIFIER, "/stable-release", method="POST", headers={}),
                (307, None),
            )

        connect.assert_called_once_with(NOTIFIER, timeout=15)
        connection.request.assert_called_once_with("POST", "/stable-release", body=None, headers={})
        connection.close.assert_called_once_with()
        response.getheader.assert_not_called()
        response.read.assert_not_called()

    def test_https_transport_timeout_does_not_retry_or_leak_details(self) -> None:
        with (
            patch.object(handoff.http.client, "HTTPSConnection") as connect,
            self.assertRaises(handoff.HandoffError) as captured,
        ):
            connection = connect.return_value
            connection.getresponse.side_effect = TimeoutError(SECRET)
            handoff._request_json(NOTIFIER, "/stable-release", method="POST", headers={})

        self.assertNotIn(SECRET, str(captured.exception))
        connection.request.assert_called_once()
        connection.close.assert_called_once_with()

    def test_cli_reads_environment_credentials_and_prints_only_skip_outcome(self) -> None:
        argv = [
            "--tag",
            TAG,
            "--release-id",
            str(RELEASE_ID),
            "--commit-sha",
            SHA,
            "--image-digest",
            DIGEST,
            "--changelog",
            "curated_changelog.md",
        ]
        stdout = io.StringIO()
        with (
            patch.dict(
                "os.environ",
                {
                    "GITHUB_TOKEN": TOKEN,
                    "STABLE_RELEASE_CUTOVER_AT": "2026-12-05T21:29:36Z",
                    "STABLE_RELEASE_HANDOFF_SECRET": SECRET,
                },
                clear=True,
            ),
            patch.object(Path, "read_bytes", return_value=CHANGELOG.encode()),
            patch.object(handoff, "_request_json", return_value=(200, _release())) as request,
            redirect_stdout(stdout),
        ):
            self.assertEqual(handoff.main(argv), 0)

        request.assert_called_once()
        self.assertEqual(stdout.getvalue(), "Stable handoff: skipped.\n")


if __name__ == "__main__":
    unittest.main()
