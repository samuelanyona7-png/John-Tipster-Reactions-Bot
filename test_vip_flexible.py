import unittest

from vip_flexible import (
    flexible_vip_duration,
    format_vip_duration,
    validate_flexible_vip_amount,
)


class FlexibleVipPricingTests(unittest.TestCase):
    def test_weekly_basis_produces_precise_durations(self):
        examples = {
            100: (8, 24),
            200: (16, 48),
            300: (25, 12),
            500: (42, 0),
            1000: (84, 0),
            1500: (126, 0),
            2000: (168, 0),
            4000: (336, 0),
        }
        for amount, (hours, minutes) in examples.items():
            with self.subTest(amount=amount):
                duration = flexible_vip_duration(amount, 2000)
                self.assertEqual(duration.total_seconds(), hours * 3600 + minutes * 60)

        self.assertEqual(format_vip_duration(flexible_vip_duration(300, 2000)),
                         "1 day 1 hour 12 minutes")
        self.assertEqual(format_vip_duration(flexible_vip_duration(500, 2000)),
                         "1 day 18 hours")

    def test_amount_validation_enforces_minimum_and_integer_kes(self):
        self.assertEqual(validate_flexible_vip_amount("100", 100), 100)
        for invalid in ("99", "100.50", "abc", ""):
            with self.subTest(invalid=invalid):
                with self.assertRaises(ValueError):
                    validate_flexible_vip_amount(invalid, 100)

    def test_duration_uses_configured_weekly_basis(self):
        self.assertEqual(flexible_vip_duration(500, 1000).total_seconds(),
                         3.5 * 24 * 60 * 60)


if __name__ == "__main__":
    unittest.main()
