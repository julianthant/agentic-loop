from unittest import TestCase

from fleet.accounts.usage.sources import OrcaUsage
from fleet.store.accounts import Unreachable, UsageFailure, UsageReading, UsageWindow
from tests.orca.support import PairedRunner, ok


class OrcaUsageTest(TestCase):
    def test_reads_active_inactive_and_host_level_usage_without_switching(self):
        data = {
            "codex": {"activeAccountId": "active"},
            "antigravity": {"activeAccountId": None},
            "rateLimits": {
                "codex": {
                    "status": "ok", "updatedAt": 13000,
                    "session": {"usedPercent": 5, "resetsAt": 49000},
                },
                "inactiveCodexAccounts": [
                    {"accountId": "inactive", "rateLimits": {
                        "status": "ok", "updatedAt": 15000,
                        "weekly": {"usedPercent": 100, "resetsAt": 99000},
                    }},
                    {"accountId": "unreadable", "rateLimits": {
                        "status": "error", "updatedAt": 15000,
                        "weekly": {"usedPercent": 0, "resetsAt": 99000},
                    }},
                ],
                "antigravity": {
                    "status": "ok", "updatedAt": 11000,
                    "session": {"usedPercent": 50, "resetsAt": None},
                },
            },
        }

        runner = PairedRunner(ok(data), ok(data))
        machine = {"accounts": {"local_host": "this-machine"},
                   "hosts": {"build-host": {"environment": "Paired Build"}}}
        read_host = OrcaUsage(machine, runner=runner)
        expected = {
            ("codex", "active"): UsageReading(13, (UsageWindow("session", 5, 49),)),
            ("codex", "inactive"): UsageReading(15, (UsageWindow("weekly", 100, 99),)),
            ("codex", "unreadable"): UsageFailure("error"),
            ("antigravity", "system"): UsageReading(11, (UsageWindow("session", 50, None),)),
        }
        self.assertEqual(expected, read_host("this-machine"))
        self.assertEqual(expected, read_host("build-host"))
        self.assertEqual(runner.commands, [["orca", "account", "list", "--json"]])
        self.assertEqual(runner.calls[0], ["orca", "account", "list", "--json"])
        for argv in runner.calls[1:]:
            self.assertEqual(argv[-3:], ["--environment", "Paired Build", "--json"])

    def test_reads_antigravity_buckets_and_per_account_list_without_switching(self):
        buckets_a = [
            {"name": "Gemini Models · Weekly", "group": "Gemini Models", "usedPercent": 0, "resetsAt": 90000},
            {"name": "Gemini Models · Five Hour", "group": "Gemini Models", "usedPercent": 15, "resetsAt": 50000},
            {"name": "Claude and GPT models · Weekly", "group": "Claude and GPT models",
             "usedPercent": 93, "resetsAt": 70000},
            {"name": "Claude and GPT models · Five Hour", "group": "Claude and GPT models",
             "usedPercent": 0, "resetsAt": 0},
        ]
        buckets_b = [
            {"name": "Gemini Models · Weekly", "group": "Gemini Models", "usedPercent": 20, "resetsAt": 91000},
            {"name": "Claude and GPT models · Weekly", "group": "Claude and GPT models",
             "usedPercent": 100, "resetsAt": 71000},
        ]
        data = {
            "antigravity": {
                "activeAccountId": None,
                "selectedAccountId": "acct-a",
                "accounts": [{"id": "acct-a"}, {"id": "acct-b"}, {"id": "acct-c"}],
            },
            "rateLimits": {
                "antigravity": {
                    "status": "ok",
                    "updatedAt": 20000,
                    "session": {"usedPercent": 0, "resetsAt": 50000},
                    "weekly": {"usedPercent": 93, "resetsAt": 70000},
                    "buckets": buckets_a,
                    "usageMetadata": {"account": {"id": None, "email": None}},
                },
                "antigravityAccounts": [
                    {
                        "accountId": "acct-a",
                        "active": False,
                        "selected": True,
                        "rateLimits": {
                            "status": "ok", "updatedAt": 10000,
                            "buckets": [{"name": "Gemini Models · Weekly", "usedPercent": 99, "resetsAt": 90000}],
                        },
                    },
                    {
                        "accountId": "acct-b",
                        "active": False,
                        "rateLimits": {"status": "ok", "updatedAt": 18000, "buckets": buckets_b},
                    },
                    {
                        "accountId": "acct-c",
                        "active": False,
                        "rateLimits": None,
                    },
                ],
            },
        }
        runner = PairedRunner(ok(data))
        machine = {"accounts": {"local_host": "this-machine"}}
        readings = OrcaUsage(machine, runner=runner)("this-machine")
        self.assertEqual(readings, {
            ("antigravity", "acct-a"): UsageReading(20, (
                UsageWindow("Gemini Models · Weekly", 0, 90),
                UsageWindow("Gemini Models · Five Hour", 15, 50),
                UsageWindow("Claude and GPT models · Weekly", 93, 70),
                UsageWindow("Claude and GPT models · Five Hour", 0, None),
            )),
            ("antigravity", "acct-b"): UsageReading(18, (
                UsageWindow("Gemini Models · Weekly", 20, 91),
                UsageWindow("Claude and GPT models · Weekly", 100, 71),
            )),
        })
        self.assertEqual(runner.calls, [["orca", "account", "list", "--json"]])

    def test_attributes_unattributed_antigravity_reading_from_current_selected_or_account_list(self):
        reading_row = {
            "status": "ok", "updatedAt": 12000,
            "buckets": [{"name": "Gemini Models · Weekly", "usedPercent": 5, "resetsAt": 60000}],
            "usageMetadata": {"account": {"id": None, "email": None}},
        }
        cases = (
            ("current_subject", {
                "antigravity": {
                    "activeAccountId": None,
                    "selectedAccountId": "acct-b",
                    "currentAccount": {"subject": "sub-a", "identityKnown": True},
                    "accounts": [{"id": "acct-a", "subject": "sub-a"}, {"id": "acct-b", "subject": "sub-b"}],
                },
                "rateLimits": {"antigravity": reading_row},
            }, "acct-a"),
            ("current_unknown_falls_back_to_selected", {
                "antigravity": {
                    "activeAccountId": None,
                    "selectedAccountId": "acct-b",
                    "currentAccount": {"subject": "sub-a", "identityKnown": False},
                    "accounts": [{"id": "acct-a", "subject": "sub-a"}, {"id": "acct-b", "subject": "sub-b"}],
                },
                "rateLimits": {"antigravity": reading_row},
            }, "acct-b"),
            ("current_email", {
                "antigravity": {
                    "activeAccountId": None,
                    "currentAccount": {"email": "User@Test"},
                    "accounts": [{"id": "acct-a", "email": "user@test"}],
                },
                "rateLimits": {"antigravity": reading_row},
            }, "acct-a"),
            ("list_selected_flag", {
                "antigravity": {"activeAccountId": None},
                "rateLimits": {
                    "antigravity": reading_row,
                    "antigravityAccounts": [
                        {"accountId": "acct-a", "active": False, "selected": True, "rateLimits": None},
                        {"accountId": "acct-b", "active": False, "rateLimits": None},
                    ],
                },
            }, "acct-a"),
        )
        machine = {"accounts": {"local_host": "this-machine"}}
        for label, data, expected_id in cases:
            with self.subTest(case=label):
                readings = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")
                self.assertEqual(list(readings), [("antigravity", expected_id)])

    def test_malformed_bucket_discards_the_reading(self):
        data = {
            "antigravity": {"activeAccountId": "acct-a"},
            "rateLimits": {
                "antigravity": {
                    "status": "ok", "updatedAt": 12000,
                    "buckets": [
                        {"name": "Gemini Models · Weekly", "usedPercent": 5, "resetsAt": 60000},
                        {"name": "Claude and GPT models · Weekly", "usedPercent": "bad", "resetsAt": 60000},
                    ],
                },
            },
        }
        machine = {"accounts": {"local_host": "this-machine"}}
        self.assertEqual({("antigravity", "acct-a"): UsageFailure("error")},
                         OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine"))

    def test_idle_claude_account_keeps_its_last_windows_and_other_errors_fail(self):
        def idle(failure_kind, provider="claude"):
            return {
                "provider": provider, "status": "error", "updatedAt": 15000,
                "error": "Claude usage updates the next time Claude runs.",
                "weekly": {"usedPercent": 40, "resetsAt": 99000},
                "usageMetadata": {"failureKind": failure_kind},
            }

        data = {
            "claude": {"activeAccountId": "active"},
            "rateLimits": {
                "claude": {
                    "provider": "claude", "status": "ok", "updatedAt": 20000,
                    "session": {"usedPercent": 74, "resetsAt": 49000},
                },
                "inactiveClaudeAccounts": [
                    {"accountId": "idle", "rateLimits": idle("stale-token")},
                    {"accountId": "broken", "rateLimits": idle("auth")},
                    {"accountId": "empty", "rateLimits": {**idle("stale-token"), "weekly": None}},
                ],
                "inactiveCodexAccounts": [
                    {"accountId": "codex-idle", "rateLimits": idle("stale-token", provider="codex")},
                ],
            },
        }
        machine = {"accounts": {"local_host": "this-machine"}}
        readings = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")
        self.assertEqual({("claude", "active"), ("claude", "idle"), ("claude", "broken"), ("claude", "empty"),
                          ("codex", "codex-idle")}, set(readings))
        self.assertEqual(UsageFailure("auth"), readings["claude", "broken"])
        self.assertEqual(UsageFailure("stale-token"), readings["claude", "empty"])
        self.assertEqual(UsageFailure("stale-token"), readings["codex", "codex-idle"])
        self.assertFalse(readings["claude", "active"].idle)
        self.assertEqual(UsageReading(15, (UsageWindow("weekly", 40, 99),), idle=True), readings["claude", "idle"])

    def test_real_claude_reading_wins_over_an_idle_one_for_the_same_account(self):
        def row(status, updated, used):
            return {
                "provider": "claude", "status": status, "updatedAt": updated,
                "weekly": {"usedPercent": used, "resetsAt": 99000},
                "usageMetadata": {"failureKind": "stale-token", "readingAccount": {"accountId": "acct"}},
            }

        machine = {"accounts": {"local_host": "this-machine"}}
        for label, top, listed in (
            ("same time", row("ok", 15000, 10), row("error", 15000, 40)),
            ("idle newer", row("ok", 15000, 10), row("error", 16000, 40)),
            ("idle first", row("error", 16000, 40), row("ok", 15000, 10)),
        ):
            with self.subTest(case=label):
                data = {"claude": {}, "rateLimits": {
                    "claude": top, "inactiveClaudeAccounts": [{"accountId": "acct", "rateLimits": listed}],
                }}
                reading = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")["claude", "acct"]
                self.assertEqual(UsageReading(15, (UsageWindow("weekly", 10, 99),)), reading)

    def test_a_genuine_failure_blocks_the_idle_fallback_for_its_account(self):
        def row(failure_kind, updated, status="error"):
            return {
                "provider": "claude", "status": status, "updatedAt": updated,
                "weekly": {"usedPercent": 40, "resetsAt": 99000},
                "usageMetadata": {"failureKind": failure_kind, "readingAccount": {"accountId": "acct"}},
            }

        machine = {"accounts": {"local_host": "this-machine"}}
        for label, top, listed, expected in (
            ("top fails", row("auth", 16000), row("stale-token", 15000), UsageFailure("auth")),
            ("listed fails", row("stale-token", 15000), row("auth", 16000), UsageFailure("auth")),
            ("newer failure beats older success", row(None, 15000, "ok"), row("auth", 16000),
             UsageFailure("auth")),
            ("newer failure beats listed older success", row("auth", 16000), row(None, 15000, "ok"),
             UsageFailure("auth")),
            ("unsafe kind", row("Bad Kind!", 16000), row(None, 15000, "ok"), UsageFailure("error")),
            ("newer success beats older failure", row(None, 16000, "ok"), row("auth", 15000),
             UsageReading(16, (UsageWindow("weekly", 40, 99),))),
            ("success wins a tie", row("auth", 15000), row(None, 15000, "ok"),
             UsageReading(15, (UsageWindow("weekly", 40, 99),))),
        ):
            with self.subTest(case=label):
                data = {"claude": {}, "rateLimits": {
                    "claude": top, "inactiveClaudeAccounts": [{"accountId": "acct", "rateLimits": listed}],
                }}
                readings = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")
                self.assertEqual(expected, readings["claude", "acct"])

    def test_a_failure_with_no_usable_time_beats_a_success_and_idle_stays_lowest(self):
        def row(status, updated, failure_kind=None, used=40):
            data = {"provider": "claude", "status": status,
                    "weekly": {"usedPercent": used, "resetsAt": 99000},
                    "usageMetadata": {"failureKind": failure_kind, "readingAccount": {"accountId": "acct"}}}
            if updated is not None:
                data["updatedAt"] = updated
            return data

        success = row("ok", 15000)
        reading = UsageReading(15, (UsageWindow("weekly", 40, 99),))
        cases = [(f"auth {updated!r}", row("error", updated, "auth"), success, UsageFailure("auth"))
                 for updated in (0, None, "x")]
        cases.append(("malformed stale-token", row("error", 16000, "stale-token", used="x"), success, reading))
        machine = {"accounts": {"local_host": "this-machine"}}
        for label, other, ok_row, expected in cases:
            for top, listed in ((other, ok_row), (ok_row, other)):
                with self.subTest(case=label, top_first=top is other):
                    data = {"claude": {}, "rateLimits": {
                        "claude": top, "inactiveClaudeAccounts": [{"accountId": "acct", "rateLimits": listed}],
                    }}
                    readings = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")
                    self.assertEqual(expected, readings["claude", "acct"])

    def test_a_network_failure_reads_as_unreachable_and_the_newest_observation_wins(self):
        def failed(at):
            return {"status": "error", "updatedAt": at,
                    "error": "account/read failed: workspace routing discovery timed out"}

        def good(at):
            return {"status": "ok", "updatedAt": at, "session": {"usedPercent": 5, "resetsAt": None}}

        data = {"rateLimits": {"inactiveCodexAccounts": [
            {"accountId": "down", "rateLimits": failed(15000)},
            {"accountId": "healthy", "rateLimits": good(15000)},
            {"accountId": "signed-out", "rateLimits": {"status": "error", "updatedAt": 15000,
                                                       "error": "Not signed in"}},
            {"accountId": "cached-ok", "rateLimits": failed(15000)},
            {"accountId": "cached-ok", "rateLimits": good(12000)},
            {"accountId": "recovered", "rateLimits": failed(15000)},
            {"accountId": "recovered", "rateLimits": good(16000)},
        ]}}
        machine = {"accounts": {"local_host": "this-machine"}}
        readings = OrcaUsage(machine, runner=PairedRunner(ok(data)))("this-machine")
        self.assertEqual(readings[("codex", "down")], Unreachable(15))
        self.assertEqual(readings[("codex", "healthy")], UsageReading(15, (UsageWindow("session", 5, None),)))
        self.assertEqual(readings[("codex", "signed-out")], UsageFailure("sign-in"))
        self.assertEqual(readings[("codex", "signed-out")].observed_at, 15)
        self.assertEqual(readings[("codex", "cached-ok")], Unreachable(15))
        self.assertEqual(readings[("codex", "recovered")], UsageReading(16, (UsageWindow("session", 5, None),)))
