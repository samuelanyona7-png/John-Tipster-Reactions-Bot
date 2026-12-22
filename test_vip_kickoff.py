import unittest
from datetime import datetime, timezone

from vip_kickoff import parse_match_kickoff


class VipKickoffTests(unittest.TestCase):
    def test_unmarked_kickoff_uses_nairobi_time(self):
        self.assertEqual(
            parse_match_kickoff("2026-12-22", "19:45"),
            datetime(2026, 12, 22, 16, 45, tzinfo=timezone.utc),
        )

    def test_explicit_utc_kickoff_is_not_shifted(self):
        self.assertEqual(
            parse_match_kickoff("2026-12-22", "19:45 UTC"),
            datetime(2026, 12, 22, 19, 45, tzinfo=timezone.utc),
        )

    def test_invalid_kickoff_is_skipped(self):
        self.assertIsNone(parse_match_kickoff("not-a-date", "25:90"))


if __name__ == "__main__":
    unittest.main()
