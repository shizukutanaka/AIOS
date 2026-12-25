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

try:
    import fcntl
except ImportError:  # pragma: no cover - aios targets POSIX/Linux
    fcntl = None


def _lock_is_held(lock_path: Path) -> bool:
    fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o644)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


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

    def test_sdk_quota_update_is_atomic_and_serialized(self):
        from aictl.sdk import _update_team_quota

        with tempfile.TemporaryDirectory() as td:
            state_dir = Path(td)
            path = self._seed_quota(state_dir)
            env = {"AIOS_STATE_DIR": td, "AICTL_TEAM": "eng"}
            with patch.dict(os.environ, env):
                with patch("aictl.sdk.atomic_write_text") as atomic_writer:
                    _update_team_quota(10)
                atomic_writer.assert_called_once()

                # Put another committed update between this update's read and
                # write. If the quota lock is already held at the read, that
                # interposition cannot happen, so the second update is applied
                # afterwards instead; either linearizable outcome is 40+5+10.
                if fcntl is not None:
                    real_read_text = Path.read_text
                    first_read = True
                    interposed = False

                    def read_with_interposition(read_path, *args, **kwargs):
                        nonlocal first_read, interposed
                        content = real_read_text(read_path, *args, **kwargs)
                        if read_path == path and first_read:
                            first_read = False
                            lock_path = Path(str(read_path) + ".lock")
                            if not _lock_is_held(lock_path):
                                interposed = True
                                _update_team_quota(10)
                        return content

                    with patch.object(Path, "read_text", read_with_interposition):
                        _update_team_quota(5)
                    if not interposed:
                        _update_team_quota(10)
                    data = json.loads(path.read_text())
                    self.assertEqual(data["teams"]["eng"]["used_tokens"], 55)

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
