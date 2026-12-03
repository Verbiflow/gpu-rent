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

    def test_fetch_all_running_aggregates_configured_providers(self):
        lam = [{"provider": "lambda", "name": "box1", "id": "l1", "status": "active", "type": "gpu_1x_rtx6000", "price": 0.69, "ip": "1.2.3.4", "region": "us-south-2"}]
        rp = [{"provider": "runpod", "name": "pod1", "id": "r1", "status": "running", "type": "RTX 4090", "price": 0.44, "ip": "5.6.7.8", "region": "US"}]
        with mock.patch.object(cli, "read_lambda_key", return_value="k1"), \
             mock.patch.object(cli, "read_runpod_key", return_value="k2"), \
             mock.patch.object(cli, "read_vast_key", return_value=None), \
             mock.patch.object(cli, "has_modal", return_value=False), \
             mock.patch.object(cli, "fetch_lambda_running", return_value=lam), \
             mock.patch.object(cli, "fetch_runpod_running", return_value=rp):
            rows, checked = cli.fetch_all_running()
            self.assertEqual(checked, ["lambda", "runpod"])
            self.assertEqual(len(rows), 2)
            self.assertAlmostEqual(sum(r["price"] for r in rows), 1.13)


if __name__ == "__main__":
    unittest.main()
