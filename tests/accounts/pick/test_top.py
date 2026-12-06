import unittest

from fleet.accounts.pick import pick_seat
from fleet.config.machine import DEFAULT_TIERS


class TopTierTests(unittest.TestCase):
    def test_no_coder_starts_on_the_top_tier(self):
        pick = pick_seat("top", "backend", "coder", DEFAULT_TIERS, [], [], now=1_000)
        self.assertEqual((pick.route, pick.wait_reasons), (None, ("the top tier only advises: no coder starts on it",)))


if __name__ == "__main__":
    unittest.main()
