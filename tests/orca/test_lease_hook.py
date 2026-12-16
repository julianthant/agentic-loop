import json
import tempfile
import unittest
from pathlib import Path

from fleet.orca.lease_hook import lifecycle_event


class ContextHookTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.transcript = Path(folder.name) / "session.jsonl"
        self.payload = {"hook_event_name": "PreToolUse", "tool_use_id": "tool", "session_id": "provider-session",
                        "transcript_path": str(self.transcript)}

    def write_records(self, *records):
        self.transcript.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")

    def test_context_is_the_latest_codex_input_count(self):
        def token_event(input_tokens):
            return {"type": "event_msg", "payload": {"type": "token_count", "info": {
                "last_token_usage": {"input_tokens": input_tokens, "cached_input_tokens": 100},
                "total_token_usage": {"input_tokens": 500_000},
            }}}

        self.write_records(token_event(12_000), token_event(32_000), {"type": "turn_context", "payload": {}})
        event = lifecycle_event(self.payload)
        self.assertEqual((event["session_id"], event["context_tokens"]), ("provider-session", 32_000))

    def test_claude_counts_cached_input_and_ignores_sidechains(self):
        record = {"type": "assistant", "message": {"usage": {
            "input_tokens": 15, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 25,
        }}}
        sidechain = {"type": "assistant", "isSidechain": True, "message": {"usage": {"input_tokens": 999}}}
        self.write_records(record, sidechain)
        self.assertEqual(lifecycle_event(self.payload)["context_tokens"], 120)

    def test_unavailable_and_nested_transcripts_cannot_supply_context(self):
        self.assertIsNone(lifecycle_event(self.payload)["context_tokens"])
        self.write_records({"type": "assistant", "message": {"usage": {"input_tokens": 1}}})
        self.assertNotIn("context_tokens", lifecycle_event(self.payload | {"agent_id": "nested"}))

    def test_only_complete_lead_result_blocks_supply_completion_evidence(self):
        block = {"type": "tool_result", "tool_use_id": "call", "content": "private"}
        message = {"role": "user", "content": [block]}
        row = {"type": "user", "sessionId": "provider-session", "isSidechain": False, "message": message}
        self.write_records(
            row | {"sessionId": "other"}, row | {"isSidechain": True}, row | {"agentId": "other"},
            row | {"type": "assistant"}, row | {"isSidechain": None}, row | {"message": None},
            row | {"message": message | {"role": "assistant"}},
            row | {"message": message | {"content": [json.dumps(row), {"type": "text", "text": json.dumps(row)},
                                                      {"type": "tool_result", "content": [block]},
                                                      {"type": "tool_result", "tool_use_id": "call"},
                                                      block | {"is_error": "yes"}, block | {"tool_use_id": ["call"]}]}},
        )
        with self.transcript.open("a") as stream:
            stream.write('{"tool_result":bad}\n' + json.dumps(row))
        self.assertNotIn("completed", lifecycle_event(self.payload))
        self.write_records(row, {"padding": "x" * 1_000_000})
        self.assertNotIn("completed", lifecycle_event(self.payload))
        self.write_records(row)
        self.assertNotIn("completed", lifecycle_event(self.payload | {"agent_id": "nested"}))
        self.assertIn("completed", lifecycle_event(self.payload))

    def test_completion_metadata_is_bounded_and_session_bound(self):
        from fleet.store import validate_lease_event

        event = {"kind": "tool-end", "id": "call", "session_id": "lead", "model": None, "context_tokens": None}
        for invalid in ("call", None, [], ["private output"], [False], ["a" * 64] * 1000):
            with self.subTest(invalid=str(invalid)[:20]), self.assertRaises(ValueError):
                validate_lease_event(event | {"completed": invalid})
        with self.assertRaises(ValueError):
            validate_lease_event({"kind": "tool-end", "id": "call", "completed": ["a" * 64]})
