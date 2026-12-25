from __future__ import annotations

import os
import unittest
from unittest import mock

from app.settings import Settings


class GapProposalLimitSettingsTests(unittest.TestCase):
    def test_default_is_five(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("AIC_GAP_PROPOSAL_DAILY_LIMIT", None)
            self.assertEqual(Settings.from_env().gap_proposal_daily_limit, 5)

    def test_env_overrides_and_bounds(self) -> None:
        with mock.patch.dict(os.environ, {"AIC_GAP_PROPOSAL_DAILY_LIMIT": "8"}, clear=False):
            self.assertEqual(Settings.from_env().gap_proposal_daily_limit, 8)
        for value in ("0", "51", "много"):
            with self.subTest(value=value), mock.patch.dict(
                os.environ, {"AIC_GAP_PROPOSAL_DAILY_LIMIT": value}, clear=False
            ):
                with self.assertRaises(ValueError):
                    Settings.from_env()


if __name__ == "__main__":
    unittest.main()
