from tests.tracking.supervise.test_supervise import SupervisorCase, run


class NoWakeTest(SupervisorCase):
    def setUp(self):
        super().setUp()
        self.loop_checked(10**9)
        self.orca.titles["term_orch"] = "orchestrator"
        self.accounts.record_check("orchestrator", {"terminal": "term_orch", "checked_at": 1})

    def test_a_red_release_run_is_recorded_for_health_and_wakes_no_session(self):
        self.poller.runs = {1: run(1, "staging", "failure", "2026-01-01T00:00:00Z")}
        self.tick()
        self.tick()
        self.assertEqual(self.calls("send_text"), [])
        self.assertEqual(self.calls("send_mail"), [])
        [listed] = self.accounts.check_state("release_ci")["result"]["red"]
        self.assertEqual((listed["run"], listed["branch"], listed["url"]), (1, "staging", "https://ci/1"))
        self.assertNotIn("woken", listed)
