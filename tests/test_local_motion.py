"""Replay local, hash-pinned motion regressions without writing to production directories."""
import json
import os
from pathlib import Path
import tempfile
import unittest

from shortdrama.media import visual_audit


@unittest.skipUnless(os.environ.get("SHORTDRAMA_MOTION_CASES"), "optional local motion manifest")
class LocalMotionTests(unittest.TestCase):
    def test_motion_cases(self):
        cases = json.loads(Path(os.environ["SHORTDRAMA_MOTION_CASES"]).read_text(encoding="utf-8"))
        self.assertTrue(cases)
        with tempfile.TemporaryDirectory() as tmp:
            for case in cases:
                with self.subTest(name=case["name"]):
                    result = visual_audit.audit(Path(tmp), case["file"], case["sha256"],
                                                {"visual_audit": case["settings"]})
                    codes = {issue["code"] for issue in result["findings"]}
                    self.assertTrue(set(case["expected"]) <= codes, codes)
                    self.assertFalse(set(case.get("forbidden", [])) & codes, codes)
                    self.assertEqual(result["status"], case["status"])
