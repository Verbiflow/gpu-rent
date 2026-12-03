"""Basic unit tests for gpu-rent CLI (offline, no API calls)."""
from __future__ import annotations

import unittest
from unittest import mock

from gpu_rent import cli


class TestGpuRent(unittest.TestCase):
    def test_lambda_live_filters_out_sold_out_by_default(self):
        fake = {
            "data": {
                "gpu_1x_rtx6000": {
                    "instance_type": {
                        "price_cents_per_hour": 69,
                        "gpu_description": "RTX 6000 (24 GB)",
                        "specs": {"vcpus": 14, "memory_gib": 46},
                    },
                    "regions_with_capacity_available": [{"name": "us-south-2"}],
                },
                "gpu_1x_h100_pcie": {
                    "instance_type": {
                        "price_cents_per_hour": 379,
                        "gpu_description": "H100 (80 GB PCIe)",
                        "specs": {"vcpus": 26, "memory_gib": 200},
                    },
                    "regions_with_capacity_available": [],
                },
            }
        }
        with mock.patch.object(cli, "read_lambda_key", return_value="dummy"), \
             mock.patch.object(cli, "lambda_req", return_value=fake):
            live = cli.fetch_lambda_live(show_all=False)
            self.assertEqual([r["id"] for r in live], ["gpu_1x_rtx6000"])
            self.assertTrue(live[0]["live_checked"])
            self.assertIn("LIVE", live[0]["availability"])

            all_rows = cli.fetch_lambda_live(show_all=True)
            self.assertEqual(len(all_rows), 2)

    def test_match_lambda_type_alias(self):
        live = [
            {"id": "gpu_1x_rtx6000", "gpu": "RTX 6000 (24 GB)", "regions": ["us-south-2"], "price": 0.69},
            {"id": "gpu_1x_a10", "gpu": "A10 (24 GB PCIe)", "regions": ["us-west-1"], "price": 1.29},
        ]
        with mock.patch.object(cli, "fetch_lambda_live", return_value=live):
            itype, regs, price = cli.match_lambda_type("rtx6000")
            self.assertEqual(itype, "gpu_1x_rtx6000")
            self.assertEqual(regs, ["us-south-2"])
            self.assertAlmostEqual(price, 0.69)


if __name__ == "__main__":
    unittest.main()
