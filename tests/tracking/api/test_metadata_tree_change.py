from fleet.github.checkout import git

from tests.loop.run.support import REPO
from tests.loop.run.test_metadata_recheck import check, landing
from tests.loop.run.test_metadata_round import CorrectionCase
from tests.loop.run.test_rounds import BRANCH


class MetadataTreeChangeTest(CorrectionCase):
    def setUp(self):
        super().setUp()
        self.compares = []

    def github_rest(self, method, path, fields):
        prefix = f"repos/{REPO}/compare/"
        if method == "GET" and path.startswith(prefix):
            base, head = path.removeprefix(prefix).split("...")
            self.compares.append((base, head))
            ancestor = git(self.remote, "merge-base", "--is-ancestor", base, head)[0] == 0
            files = [{"filename": name} for name in
                     self.command("diff", "--name-only", base, head, path=self.remote).splitlines() if name]
            status = "identical" if base == head else "ahead" if ancestor else "diverged"
            return {"status": status, "files": files}
        return super().github_rest(method, path, fields)

    def tree_fix(self):
        head = self.commit_file("tests.txt", "test-only fix\n")
        self.command("push", "origin", BRANCH)
        self.assertEqual(self.remote_sha(), head)
        return head

    def test_descendant_tree_change_hands_off_a_fresh_ci_and_review_round(self):
        failed, owner = self.failed_metadata()
        reviewers = len(self.reviewers())
        head = self.tree_fix()
        self.push(head, owner=owner)
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha, ticket.source, ticket.failure, ticket.reviewed_sha,
                          ticket.landing_base, self.leases()), ("ci_pending", head, None, None, None, None, []))
        self.assertIn((failed, head), self.compares)
        self.runs(landing(head, number=104))
        self.required = [check(bucket="pass", run=104)]
        self.polls()
        self.assertEqual(len(self.reviewers()), reviewers + 1)
        self.assertIn(head, self.reviewers()[-1]["brief"])
        self.assertEqual(self.merges(), [])

    def test_tree_change_that_does_not_descend_from_the_failed_head_is_refused(self):
        failed, owner = self.failed_metadata()
        self.command("switch", "-c", "detour", f"{failed}~1")
        head = self.commit_file("tests.txt", "test-only fix\n")
        self.command("push", "--force", "origin", f"detour:{BRANCH}")
        self.progress.write_text(f"Pushed `{head}`.\n", encoding="utf-8")
        code, output = self.invoke("--pushed", head, owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("--prepare-metadata", output)
        self.assertEqual((self.owner(), self.ticket().source, self.ticket().head_sha), (owner, "landing", failed))

    def test_tree_change_that_is_not_the_remote_head_is_refused(self):
        failed, owner = self.failed_metadata()
        head = self.commit_file("tests.txt", "test-only fix\n")
        self.progress.write_text(f"Pushed `{head}`.\n", encoding="utf-8")
        code, output = self.invoke("--pushed", head, owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("not the remote task branch head", output)
        self.assertEqual((self.ticket().source, self.ticket().head_sha), ("landing", failed))
        self.assertEqual(self.leases()[0].session.dispatch, owner[0])

    def test_unprepared_empty_commit_is_still_refused(self):
        failed, owner = self.failed_metadata()
        head = self.empty_commit()
        code, output = self.invoke("--pushed", head, owner=owner)
        self.assertEqual(code, 1, output)
        self.assertIn("--prepare-metadata", output)
        self.assertEqual((self.ticket().source, self.ticket().head_sha), ("landing", failed))

    def test_prepared_empty_commit_keeps_the_landing_round(self):
        _, owner = self.failed_metadata()
        self.body.write_text("Title: Updated task\n\nCorrection.\n", encoding="utf-8")
        reviewed = self.ticket().reviewed_sha
        head = self.correct(owner)
        ticket = self.ticket()
        self.assertEqual((ticket.state, ticket.head_sha, ticket.reviewed_sha), ("landing_check", head, reviewed))
        self.assertTrue(ticket.failure)
