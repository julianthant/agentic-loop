import unittest

from fleet.loop.decide.workflow_trigger import dispatchable, dispatch_ready

READY = """name: Package
run-name: Package proof ${{ inputs.fleet_batch }}
"on":
  push:
    branches: [main]
  workflow_dispatch:
    inputs:
      fleet_batch:
        description: Fleet batch correlation key
        required: true
jobs:
  package:
    runs-on: ubuntu-latest
    steps:
      - run: echo ok
"""


class DispatchReadyTest(unittest.TestCase):
    def test_top_level_dispatch_trigger_with_the_correlation_input_and_run_name(self):
        self.assertTrue(dispatch_ready(READY))
        self.assertTrue(dispatch_ready("---\n" + READY.replace('"on":', "on:  # triggers")))

    def test_mentions_outside_the_trigger_are_not_a_trigger(self):
        for text in (
            "run-name: x ${{ inputs.fleet_batch }}\non:\n  push:\n  # workflow_dispatch:\n  #   inputs:\n"
            "  #     fleet_batch:\njobs:\n  a:\n    if: github.event_name == 'workflow_dispatch'\n",
            "run-name: x ${{ inputs.fleet_batch }}\non: push  # workflow_dispatch\n",
            "run-name: x ${{ inputs.fleet_batch }}\non:\n  push:\n    branches: [workflow_dispatch]\n",
            "run-name: x ${{ inputs.fleet_batch }}\non:\n  push:\nenv:\n  workflow_dispatch: 1\n",
            "run-name: x ${{ inputs.fleet_batch }}\non:\n  push:\njobs:\n  workflow_dispatch:\n    runs-on: x\n",
        ):
            with self.subTest(text=text):
                self.assertFalse(dispatch_ready(text))

    def test_missing_input_or_run_name_cannot_correlate(self):
        for text in (READY.replace("fleet_batch:", "other:"), READY.replace("run-name: Package proof ${{ inputs.fleet_batch }}\n", ""),
                     READY.replace("${{ inputs.fleet_batch }}", "fixed"), "on: workflow_dispatch\n",
                     "run-name: ${{ inputs.fleet_batch }}\non: [push, workflow_dispatch]\n"):
            with self.subTest(text=text):
                self.assertFalse(dispatch_ready(text))

    def test_definitions_that_cannot_return_the_sent_key_are_rejected(self):
        self.assertTrue(dispatch_ready(READY.replace("${{ inputs.fleet_batch }}", "${{inputs.fleet_batch}}")))
        self.assertTrue(dispatch_ready(READY.replace("        required: true\n", "        required: true\n"
                                                     "      label:\n        required: true\n        default: x\n"
                                                     "      note:\n        required: false\n")))
        for text in (READY.replace("${{ inputs.fleet_batch }}", "inputs.fleet_batch"),
                     READY.replace("${{ inputs.fleet_batch }}", "${{ inputs.fleet_batch_suffix }}"),
                     READY.replace("${{ inputs.fleet_batch }}", "${{ github.event.inputs.fleet_batch || 'x' }}"),
                     READY.replace("        required: true\n", "        required: true\n      label:\n        required: true\n"),
                     READY.replace("        required: true\n", "        required: true\n      label: {}\n"),
                     READY.replace("        required: true\n", "        required: true\n        type: boolean\n"),
                     READY.replace("      fleet_batch:\n        description: Fleet batch correlation key\n        required: true\n",
                                   "      fleet_batch: x\n")):
            with self.subTest(text=text):
                self.assertFalse(dispatch_ready(text))

    def test_uncertain_definitions_are_rejected(self):
        for text in (READY.replace("  workflow_dispatch:", "\tworkflow_dispatch:"), READY + "on:\n  push:\n",
                     READY.replace('"on":\n', "on: &triggers\n"), READY.replace("  push:\n    branches: [main]\n", "- push\n"),
                     READY.replace("jobs:", "<<: *base\njobs:"), "%YAML 1.2\n" + READY, READY.replace('"on":', "on: {}"),
                     READY.replace('"on":', "'on' :"), "", "jobs: [\n"):
            with self.subTest(text=text):
                self.assertFalse(dispatch_ready(text))

    def test_dispatchable_needs_an_active_workflow_at_its_own_path(self):
        good = {"state": "active", "path": ".github/workflows/package.yml", "default_branch": "main", "text": READY}
        self.assertTrue(dispatchable(good, "package.yml"))
        for change in ({"state": "disabled_manually"}, {"path": ".github/workflows/other.yml"}, {"text": None},
                       {"text": READY.replace("workflow_dispatch", "pull_request")}):
            with self.subTest(change=change):
                self.assertFalse(dispatchable(good | change, "package.yml"))
        self.assertFalse(dispatchable(None, "package.yml"))
