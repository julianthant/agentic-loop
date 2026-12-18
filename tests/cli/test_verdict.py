import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fleet.cli.track import TrackingError
from fleet.github.client import GitHubError
from fleet.loop.run.questions import relay_late_answers
from fleet.orca import Orca, OrcaError
from fleet.orca.fake import FakeOrca as RecordingOrca
from fleet.post_signature import signed
from fleet.store import LeaseSession, open_project
from tests.cli.test_review import CODER, REPO, SESSION, SHA, CommandCase, FakeOrca, comment, lease_row
from tests.loop.run.support import drain_relays
from tests.orca.support import ok

REVIEWER = {"dispatch": "ctx_reviewer", "terminal": "pane-reviewer", "host": "mac", "account": "cl1",
            "route": "claude/claude-sonnet-5-5/medium", "tier": "normal"}


class FakeGitHub:
    def __init__(self, tracking):
        self.tracking, self.posted = tracking, []

    def __call__(self):
        return self

    def comment(self, repo, number, body, *, by):
        self.posted.append((repo, number, signed(body, by)))
        self.tracking.comments.append(comment(signed(body, by)) | {"html_url": "https://github.test/c/1"})
        return "https://github.test/c/1"


def record_verdicts(tracking, *, legacy=False):
    write, canonical = tracking.write, {}

    def recorded(body):
        owner = (body.get("dispatch"), body.get("terminal"))
        if body["action"] not in ("verdict", "verdict_receipt"):
            if "verdict_url" in body:
                canonical[owner] = {"url": body["verdict_url"]}
            return write(body)
        if owner in canonical:
            return canonical[owner]
        row = tracking.lease("reviewer")
        if row is None:
            raise TrackingError("leases: HTTP 404 Unknown lease")
        if (row["session"]["dispatch"], row["session"]["terminal"]) != owner:
            raise PermissionError("Current session does not own the reviewer lease")
        if legacy:
            return {"legacy": True}
        row["stage"] = "Verdict"
        canonical[owner] = {"accepted": True, "verdict": body["verdict"], "sha": body["commit"], "url": None,
                            "findings": body["findings"], "tier": row["session"]["tier"], "routed": False}
        return canonical[owner]
    tracking.write = recorded


class VerdictCommandTest(CommandCase):
    def setUp(self):
        super().setUp()
        self.tracking.leases.append(lease_row("reviewer", REVIEWER, commit=SHA))
        record_verdicts(self.tracking, legacy=True)
        self.github = FakeGitHub(self.tracking)
        findings = tempfile.NamedTemporaryFile("w", suffix=".md", delete=False)
        findings.write("1. Rename the helper.\n")
        findings.close()
        self.findings = findings.name
        self.addCleanup(Path(self.findings).unlink)

    def deliver(self, kind="FIX", *, round_no=None, **session):
        session = {"dispatch": "ctx_reviewer", "terminal": "pane-reviewer"} | session
        options = ("--round", str(round_no)) if round_no is not None else ()
        machine = {"accounts": {"local_host": "mac"}, "hosts": {"build": {"environment": "Paired Build"}}}
        with (patch("fleet.cli.verdict.GitHub", self.github), patch.dict(SESSION, {"FLEET_DB": str(self.database)}),
              patch("fleet.cli.verdict.load_machine", return_value=machine)):
            return self.invoke("verdict", kind, "--body-file", self.findings, *options, **session)

    def test_legacy_verdict_posts_the_result_reports_once_and_deletes_the_row(self):
        self.assertEqual(self.deliver(), (0, "https://github.test/c/1\n"))
        expected = f"REVIEW VERDICT: FIX {SHA}\nTier: normal\n\n1. Rename the helper.\n\nPosted by Claude (reviewer)"
        self.assertEqual(self.github.posted, [("team/project", 14, expected)])
        self.assertEqual(self.orca.sent, [("pane-coder", f"REVIEW VERDICT: FIX {SHA} for #14: https://github.test/c/1")])
        self.assertIsNone(self.tracking.lease("reviewer"))
        self.assertEqual(self.deliver(), (0, "https://github.test/c/1\n"))
        self.assertEqual(self.deliver(terminal="wrong")[0], 1)
        self.assertEqual((len(self.github.posted), len(self.orca.sent)), (1, 1))

    @property
    def database(self):
        return Path(self.config) / "project.sqlite3"

    def bind_coder(self, dispatch="ctx_coder", terminal="pane-coder", host="mac"):
        with open_project(self.database) as store:
            store.open_lease(14, "coder", repository=REPO, stage="Coding",
                             session=LeaseSession(**CODER | {"dispatch": dispatch, "terminal": terminal, "host": host}))

    def release_coder(self):
        with open_project(self.database) as store:
            store.delete_lease(14, "coder")

    def replace_coder(self, **session):
        with open_project(self.database) as store:
            [coder] = [row for row in store.list_leases() if row.role == "coder"]
            store.restart_session(coder, replace(coder.session, dispatch="ctx_next", terminal="pane-next", **session))

    def relay(self, orcas):
        logs = []
        with patch("fleet.orca.custody.Path.home", return_value=Path(self.config)):
            relay_late_answers([SimpleNamespace(repository=REPO, database=self.database)], orcas, logs.append,
                               Path(self.config) / "accounts.sqlite3")
            drain_relays()
        return logs

    def diagnose(self, orca):
        self.orca = lambda **_: orca
        if self.tracking.lease("advisor") is None:
            self.advisor()
            self.ask("stuck")
        code, output = self.deliver("DIAGNOSIS", round_no=1)
        self.assertEqual(code, 0, output)
        return output

    def advisor(self):
        advisor = REVIEWER | {"tier": "top"}
        self.tracking.leases.append(lease_row("advisor", advisor, commit=SHA) | {"stage": "Advising"})
        with open_project(self.database) as store:
            store.open_lease(14, "advisor", repository=REPO, stage="Advising", session=LeaseSession(**advisor))

    def ask(self, *reasons):
        self.tracking.comments += [comment(f"Escalation {i}: {reason}") for i, reason in enumerate(reasons, 1)]

    def test_a_diagnosis_answers_the_escalation_and_keeps_the_advisor_lease(self):
        self.bind_coder()
        self.advisor()
        self.ask("stuck")
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1, role="advisor")[0], 0)
        [(_, _, body)] = self.github.posted
        self.assertTrue(body.startswith("Diagnosis: round 1\nTier: top"))
        [message] = self.orca.mail.values()
        self.assertIn("fleet escalate 14 --reason", message["body"])
        self.assertIsNotNone(self.tracking.lease("advisor"))
        self.assertIsNotNone(self.tracking.lease("reviewer"))
        self.assertIsNotNone(self.tracking.lease("coder"))

    def test_a_diagnosis_wakes_the_coder_instead_of_becoming_a_passive_note(self):
        sends = []

        def orca_runtime(argv, timeout):
            sends.append(argv)
            if argv[argv.index("--type") + 1] == "status":
                return ok({"recordedOnTask": "task_1", "next": "NOT delivered as mail"})
            return ok({"messageId": "msg_1"})

        self.orca = lambda **_: Orca(orca_runtime)
        self.bind_coder()
        self.advisor()
        self.ask("stuck")
        code, output = self.deliver("DIAGNOSIS", round_no=1)
        self.assertEqual(code, 0, output)
        [sent] = sends
        self.assertEqual((sent[sent.index("--to") + 1], sent[sent.index("--type") + 1]), ("pane-coder", "handoff"))

    def test_a_diagnosis_with_no_coder_reaches_the_next_one_once(self):
        orca = RecordingOrca()
        self.assertIn("kept", self.diagnose(orca))
        self.relay({"mac": orca})
        self.assertEqual(orca.woken, {})
        self.bind_coder("ctx_fresh", "pane-fresh")
        logs = self.relay({"mac": orca})
        self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-fresh"], logs)
        [sent] = [fields for method, fields in orca.calls if method == "send_mail"]
        self.assertIn("Diagnosis: round 1 for #14", sent["body"])
        self.assertIn("https://github.test/c/1", sent["body"])

    def test_a_kept_diagnosis_survives_a_released_and_recreated_coder(self):
        self.bind_coder()
        orca = RecordingOrca()
        orca.fail_next("send_mail")
        self.diagnose(orca)
        self.release_coder()
        self.bind_coder("ctx_fresh", "pane-fresh")
        logs = self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-fresh"], logs)

    def test_a_coder_released_during_the_send_keeps_the_diagnosis(self):
        self.bind_coder()
        orca = RecordingOrca()

        def released(**_):
            self.release_coder()
            raise OrcaError("terminal gone", "terminal_not_found")

        with patch.object(orca, "send_mail", released):
            self.assertIn("kept", self.diagnose(orca))
        self.bind_coder("ctx_fresh", "pane-fresh")
        logs = self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-fresh"], logs)

    def test_a_coder_on_a_paired_host_is_woken_there(self):
        self.bind_coder(host="build")
        local, paired = RecordingOrca(), RecordingOrca()
        self.orca = lambda **target: paired if target.get("environment") == "Paired Build" else local
        self.advisor()
        self.ask("stuck")
        code, output = self.deliver("DIAGNOSIS", round_no=1)
        self.assertEqual(code, 0, output)
        self.assertEqual((local.woken, list(paired.woken.values())), ({}, ["pane-coder"]), output)

    def test_a_temporary_send_failure_never_asks_for_a_restart(self):
        self.bind_coder()
        orca = RecordingOrca()
        orca.fail_next("send_mail")
        self.assertIn("send_mail failed", self.diagnose(orca))
        with open_project(self.database) as store:
            self.assertEqual(store.answered_leases(), frozenset())
        logs = self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-coder"], logs)

    def test_a_successful_retry_settles_the_kept_diagnosis(self):
        self.bind_coder()
        orca = RecordingOrca()
        orca.fail_next("send_mail")
        self.diagnose(orca)
        self.diagnose(orca)
        self.replace_coder()
        self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-coder"])

    def test_a_retry_after_successor_delivery_sends_nothing(self):
        self.bind_coder()
        orca = RecordingOrca()
        orca.fail_next("send_mail")
        self.diagnose(orca)
        self.replace_coder()
        self.relay({"mac": orca})
        self.diagnose(orca)
        self.assertEqual(list(orca.woken.values()), ["pane-next"])

    def test_a_send_that_lost_its_reply_is_not_repeated_to_the_successor(self):
        self.bind_coder()
        orca = RecordingOrca()
        deliver = orca.send_mail

        def lost(**message):
            deliver(**message)
            raise OrcaError("reply lost")

        with patch.object(orca, "send_mail", lost):
            self.diagnose(orca)
        self.replace_coder()
        self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-coder"])

    def test_a_replacement_cannot_take_a_diagnosis_while_the_direct_send_is_outstanding(self):
        self.bind_coder()
        orca = RecordingOrca()
        send = orca.send_mail

        def during_send(**message):
            if message["to"] == "pane-coder":
                self.replace_coder()
                self.relay({"mac": orca})
            return send(**message)

        with patch.object(orca, "send_mail", during_send):
            self.diagnose(orca)
        self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-coder"])

    def test_a_paired_lost_reply_is_reconciled_on_the_send_server(self):
        self.bind_coder(host="build")
        calls, delivered = [], {}

        def runtime(argv, *, env=None, **_):
            verb = argv[2]
            flags = dict(zip(argv[3:], argv[4:]))
            self.assertTrue({"ORCA_TERMINAL_HANDLE", "ORCA_AGENT_SESSION_ID"}.isdisjoint(env or {}))
            calls.append((verb, flags))
            server = flags.get("--environment")
            if verb == "send":
                delivered[server, flags["--retry-request"]] = flags["--to"]
                code, out = (1, "") if flags["--to"] == "pane-coder" else ok({"messageId": "msg_duplicate"})
            else:
                receipt = {"state": "completed", "receipt": {"message": {"id": "msg_original"}}}
                code, out = ok(receipt if (server, flags["--request"]) in delivered else {"state": "absent"})
            return SimpleNamespace(returncode=code, stdout=out, stderr="lost reply" if code else "")

        paired = Orca(environment="Paired Build")
        with patch("fleet.orca.adapter.subprocess.run", side_effect=runtime):
            self.diagnose(paired)
            self.replace_coder(host="mac")
            self.relay({"mac": Orca(environment="local"), "build": paired})
        self.assertEqual(list(delivered.values()), ["pane-coder"], calls)
        self.assertEqual([verb for verb, _ in calls], ["send", "request-show"])

    def test_a_coder_on_an_unconfigured_host_does_not_strand_the_diagnosis(self):
        self.bind_coder(host="missing")
        orca = RecordingOrca()
        self.assertIn("kept", self.diagnose(orca))
        self.release_coder()
        self.bind_coder("ctx_next", "pane-next")
        logs = self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-next"], logs)

    def test_a_completed_zero_recipient_send_releases_the_diagnosis(self):
        self.bind_coder()
        orca = RecordingOrca()
        with patch.object(orca, "send_mail", side_effect=OrcaError("reply lost")):
            self.diagnose(orca)
        self.replace_coder()
        with patch.object(orca, "mail_receipt", return_value={"state": "completed",
                          "receipt": {"recipients": 0, "messages": []}}):
            logs = self.relay({"mac": orca})
        self.assertEqual(list(orca.woken.values()), ["pane-next"], logs)

    def test_a_published_diagnosis_survives_an_interrupted_advisor_command(self):
        orca = RecordingOrca()
        self.orca = lambda **_: orca
        self.advisor()
        self.ask("stuck")

        def lost(*args, by):
            FakeGitHub.comment(self.github, *args, by=by)
            raise GitHubError("comment reply lost")

        with patch.object(self.github, "comment", lost):
            self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 1)
        self.bind_coder("ctx_next", "pane-next")
        logs = self.relay({"mac": orca})
        self.assertEqual(len(self.github.posted), 1)
        self.assertEqual(list(orca.woken.values()), ["pane-next"], logs)

    def test_a_diagnosis_does_not_renew_the_coder_or_clear_its_prompt(self):
        self.bind_coder()
        with open_project(self.database, clock=lambda: 20) as store:
            store.mark_prompted(14, "coder")
            [before] = store.list_leases()
        self.diagnose(RecordingOrca())
        with open_project(self.database) as store:
            [after] = [row for row in store.list_leases() if row.role == "coder"]
        self.assertEqual((after.updated_at, after.prompted_at), (before.updated_at, before.prompted_at))

    def test_two_outstanding_requests_keep_their_rounds_even_if_the_older_answer_retries(self):
        self.bind_coder()
        self.advisor()
        self.ask("first", "second")
        Path(self.findings).write_text("First cause.", encoding="utf-8")
        self.orca.fail_send = True
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 0)
        self.orca.fail_send = False
        Path(self.findings).write_text("Second cause.", encoding="utf-8")
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=2)[0], 0)
        Path(self.findings).write_text("First cause.", encoding="utf-8")
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 0)
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 0)
        self.assertEqual([(body.splitlines()[0], body.splitlines()[-3:]) for _, _, body in self.github.posted],
                         [(f"Diagnosis: round {n}", [f"{c} cause.", "", "Posted by Claude (advisor)"]) for n, c in ((1, "First"), (2, "Second"))])
        self.assertEqual([message["subject"] for message in self.orca.mail.values()],
                         ["Diagnosis: round 2 for #14", "Diagnosis: round 1 for #14"])

    def test_a_diagnosis_needs_an_advisor_lease_and_an_escalation(self):
        code, output = self.deliver("DIAGNOSIS", round_no=1)
        self.assertEqual(code, 1, output)
        self.assertIn("no advisor lease", output)
        self.advisor()
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=1)[0], 1)
        self.ask("stuck")
        self.assertEqual(self.deliver("DIAGNOSIS")[0], 1)
        self.assertEqual(self.deliver("DIAGNOSIS", round_no=2)[0], 1)
        self.assertEqual(self.github.posted, [])

    def test_a_failed_legacy_report_keeps_the_row_and_a_rerun_does_not_post_again(self):
        self.orca = FakeOrca(fail_send=True)
        code, output = self.deliver("PUSH")
        self.assertEqual(code, 1, output)
        self.assertIsNotNone(self.tracking.lease("reviewer"))
        self.orca = FakeOrca()
        self.assertEqual(self.deliver("PUSH")[0], 0)
        self.assertEqual((len(self.github.posted), len(self.orca.sent)), (1, 1))
        self.assertIsNone(self.tracking.lease("reviewer"))

    def test_a_comment_that_landed_with_a_lost_reply_is_reused(self):
        def lost(*args, by):
            FakeGitHub.comment(self.github, *args, by=by)
            raise GitHubError("comment reply lost")
        self.github.comment = lost
        self.assertNotEqual(self.deliver()[0], 0)
        del self.github.comment
        self.assertEqual(self.deliver()[0], 0)
        self.assertEqual(len(self.github.posted), 1)

    def test_another_session_cannot_deliver_the_verdict(self):
        code, output = self.deliver(dispatch="ctx_other")
        self.assertEqual(code, 1)
        self.assertIn("reviewer lease", output)
        self.assertEqual((self.github.posted, self.orca.sent), ([], []))
        self.assertIsNotNone(self.tracking.lease("reviewer"))
