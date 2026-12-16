import base64
from unittest import TestCase

from fleet.tracking.poller import Response

from .test_ci_reads import REPO, ROOT, RUN, SHA, CIReadsTest

FILE = base64.b64encode(b"on:\n  workflow_dispatch:\n").decode()


class ProofReadsTest(TestCase):
    request = CIReadsTest.request
    setUp = CIReadsTest.setUp

    def test_workflow_route_reads_state_and_default_branch_file(self):
        self.rest.side_effect = [Response(200, {}, {"state": "active", "path": ".github/workflows/package.yml"}),
                                 Response(200, {}, {"default_branch": "trunk"}),
                                 Response(200, {}, {"encoding": "base64", "content": FILE})]
        status, sample = self.request(f"/api/workflow?repo={REPO}&name=package.yml")
        self.assertEqual(status, 200)
        self.assertEqual(sample["data"], {"state": "active", "path": ".github/workflows/package.yml",
                                          "default_branch": "trunk", "text": "on:\n  workflow_dispatch:\n"})
        self.assertEqual([call.args[0] for call in self.rest.call_args_list], [
            f"{ROOT}/actions/workflows/package.yml", ROOT, f"{ROOT}/contents/.github/workflows/package.yml?ref=trunk"])
        for name in ("../x.yml", "x.txt", ""):
            with self.subTest(name=name):
                self.assertEqual(self.request(f"/api/workflow?repo={REPO}&name={name}")[0], 400)

    def test_fresh_runs_bypass_a_reusable_completed_sample(self):
        self.rest.side_effect = [Response(200, {}, {"workflow_runs": [RUN]})] * 3
        for path in ("", "", "&fresh=1"):
            self.assertEqual(self.request(f"/api/runs?repo={REPO}&sha={SHA}{path}")[0], 200)
        self.assertEqual(self.rest.call_count, 2)
