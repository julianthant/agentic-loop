from .support import LoopCase


class CoderSplitTest(LoopCase):
    def test_a_start_record_shows_the_live_coder_split_across_the_tier(self):
        result = self.check()
        [start] = result["actions"]
        self.assertEqual((start["kind"], start["state"], start["coders"]), ("start", "started", "codex 1"))
