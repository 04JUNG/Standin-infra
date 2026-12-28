import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import discord_health as health


class HealthTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "status.json"
        sender = patch.object(health, "fetch")
        self.send = sender.start()
        self.addCleanup(sender.stop)

    def probe(self, **checks):
        health.run_once(self.path, "mock://discord", True, checks)

    def test_short_blip_does_not_page_and_outage_sends_one_then_recovers(self):
        for value in [False, False, True, False, False]:
            self.probe(INFERENCE=value)
        self.send.assert_not_called()
        for _ in range(5):
            self.probe(INFERENCE=False)
        self.send.assert_called_once()
        outage = self.send.call_args.args[1]
        self.assertIn("INFERENCE_DOWN", outage["embeds"][0]["title"])
        self.assertEqual(outage["content"], "@here")
        self.probe(INFERENCE=None)
        self.send.assert_called_once()
        for _ in range(2):
            self.probe(INFERENCE=True)
        self.assertEqual(self.send.call_count, 2)
        recovery = self.send.call_args.args[1]
        self.assertIn("INFERENCE_RECOVERED", recovery["embeds"][0]["title"])
        self.assertNotIn("content", recovery)
        self.assertEqual(recovery["allowed_mentions"]["parse"], [])

    def test_failed_discord_delivery_retries_without_losing_an_incident(self):
        for _ in range(2):
            self.probe(SERVICE=False)
        self.send.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.probe(SERVICE=False)
        self.assertFalse(json.loads(self.path.read_text())["services"]["SERVICE"]["down"])
        self.send.side_effect = None
        self.probe(SERVICE=False)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("SERVICE_UNREACHABLE", self.send.call_args.args[1]["embeds"][0]["title"])

    def test_api_failure_does_not_invent_inference_or_container_failures(self):
        self.send.side_effect = TimeoutError()
        with patch.object(health.subprocess, "run", side_effect=subprocess.TimeoutExpired("docker", 5)):
            results = health.check_services()
        self.assertFalse(results["SERVICE"])
        self.assertFalse(results["DOCKER"])
        for key in ("INFERENCE", "POSTGRES", "CONVERTER"):
            self.assertIsNone(results[key])

    def test_http_200_with_failed_inference_and_unhealthy_converter(self):
        self.send.return_value = {"ok": True, "inference": False}
        output = "/standin-vps-postgres-1 true healthy\n/standin-vps-converter-1 true unhealthy\n"
        with patch.object(health.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)):
            checks = health.check_services()
        self.assertEqual(checks, {"SERVICE": True, "INFERENCE": False, "DOCKER": True,
                                  "POSTGRES": True, "CONVERTER": False})
        self.send.reset_mock()
        for _ in range(3):
            self.probe(**checks)
        self.send.assert_called_once()
        self.assertEqual(len(self.send.call_args.args[1]["embeds"]), 2)


if __name__ == "__main__":
    unittest.main()
