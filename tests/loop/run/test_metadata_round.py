from .test_metadata_recheck import FAILED_AT, MetadataCase, check, landing


class MetadataRoundTest(MetadataCase):
    def test_failed_check_briefs_one_coder_with_only_its_errors(self):
        self.approve()
        head = self.remote_sha()
        self.runs(landing(head, FAILED_AT))
        self.required = [check()]
        self.tracking.ci_errors = lambda repo, sha, cursor: {"jobs": [
            {"run_id": 102, "name": "PR metadata", "errors": ["Missing docs impact"]},
            {"run_id": 102, "name": "other", "errors": ["wrong job"]},
            {"run_id": 101, "name": "PR metadata", "errors": ["old failure"]},
        ]}
        self.polls(5)
        [coder] = self.coders()
        brief = coder["brief"]
        self.assertIn("Missing docs impact", brief)
        self.assertNotIn("wrong job", brief)
        self.assertNotIn("old failure", brief)
        self.assertIn("roadmap/tickets/1/pr-body.md", brief)
        self.assertIn("do not commit or push", brief)
        self.assertIn(f"fleet done --pushed {head}", brief)
        self.assertEqual((self.ticket().source, self.ticket().ci_rounds, self.merges()), ("landing", 1, []))
