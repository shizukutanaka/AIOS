"""Pass 236: SDK quota accounting must save atomically.

`cmd/quota.py` already writes quotas.json through atomic_write_text, but the
SDK's per-call team accounting kept a second writer for the same file using
plain write_text. A failure after that writer opened the file truncated the
quota database; because _update_team_quota is deliberately best-effort and
swallows exceptions, the next quota load silently reset every team's usage.
The SDK writer now uses the same crash-safe replace as the command path.
"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


class TestSDKQuotaSaveAtomic(unittest.TestCase):
    def _seed_quota(self, state_dir: Path) -> Path:
        path = state_dir / "quotas.json"
        path.write_text(json.dumps({
            "teams": {
                "eng": {
                    "tokens_per_month": 100,
                    "used_tokens": 40,
                    "priority": "normal",
                },
            },
            "updated_at": 1,
        }))
        return path

    def test_sdk_quota_update_uses_atomic_writer(self):
        from aictl.sdk import _update_team_quota

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            self._seed_quota(state_dir)
            env = {"AIOS_STATE_DIR": td, "AICTL_TEAM": "eng"}
            with patch.dict(os.environ, env), \
                    patch("aictl.sdk.atomic_write_text") as atomic_writer:
                _update_team_quota(10)
            atomic_writer.assert_called_once()

    def test_failed_write_preserves_existing_quota_store(self):
        from aictl.sdk import _update_team_quota

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            path = self._seed_quota(state_dir)
            env = {"AIOS_STATE_DIR": td, "AICTL_TEAM": "eng"}
            with patch.dict(os.environ, env), \
                    patch("os.fsync", side_effect=OSError("disk full")):
                _update_team_quota(10)

            data = json.loads(path.read_text())
            self.assertEqual(data["teams"]["eng"]["used_tokens"], 40)
            self.assertEqual(list(state_dir.glob(".quotas.json.*.tmp")), [])


if __name__ == "__main__":
    unittest.main()
