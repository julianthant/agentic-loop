import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from fleet.cli.done import transcript_context


class DoneContextTest(unittest.TestCase):
    def test_claude_counts_cached_input_and_ignores_sidechains(self):
        with tempfile.TemporaryDirectory() as root, patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": root}):
            transcript = Path(root) / "projects" / "ticket" / "provider-session.jsonl"
            transcript.parent.mkdir(parents=True)
            record = {"type": "assistant", "message": {"usage": {
                "input_tokens": 15, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 25,
            }}}
            sidechain = {"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 999}}}
            transcript.write_text(json.dumps(record) + "\n" + json.dumps(sidechain) + "\n", encoding="utf-8")
            self.assertEqual(transcript_context("claude", "provider-session"), 120)
