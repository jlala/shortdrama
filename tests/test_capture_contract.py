import tempfile
import unittest
from pathlib import Path

from shortdrama.core import workflow as core
from shortdrama.media import entrance, shot_previs
from shortdrama.orchestration import pipeline


class CaptureContractTests(unittest.TestCase):
    def test_reframe_needs_two_hashes_while_continuous_uses_exact_cut(self):
        link = {"shot": "A@v1", "kind": "state", "cut": "reframe", "check": "angle",
                "derivation": {"source_sha256": "old", "file_sha256": "new", "note": "camera B"}}
        shot = {"shot_id": "B", "revision": "v1", "references": [{"file": "b.png"}],
                "schedule": {"assets_ready": True, "after": [link]}}
        pipeline.dependencies(shot)
        self.assertTrue(pipeline.matches_frame(shot, link, "old", lambda _: "new"))
        self.assertFalse(pipeline.matches_frame(shot, link, "old", lambda _: "old"))
        self.assertFalse(pipeline.matches_frame(shot, link, "other", lambda _: "new"))
        link.update(cut="continuous", kind="frame")
        with self.assertRaises(core.WorkflowError):
            pipeline.dependencies(shot)
        link.pop("derivation")
        pipeline.dependencies(shot)
        self.assertTrue(pipeline.matches_frame(shot, link, "old", lambda _: "old"))

    def test_entrance_requires_distinct_bound_poses_and_art(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets = {k: [{"type": kind, "resource_id": str(i)}]
                      for i, (k, kind) in enumerate([("a@1", "role"), ("b@1", "role"), ("room@1", "scene")])}
            files = ["head.png", "enter.png", "both.png", "end.png"]
            for name in files:
                (root / name).write_bytes(name.encode())
            spec = {"still": files[0], "poses": files[1:3],
                    "entrance": {"initial": "a@1", "visible": ["a@1", "b@1"], "end": files[3]}}
            shot = {"shot_id": "A", "revision": "v1", "asset_ids": list(assets), "planned_edit_seconds": 2,
                    "previs": spec, "references": [{"file": f, "novel_resource_id": str(i+10)}
                                                   for i, f in enumerate(files)],
                    "video_request": {"references": [{"usage": "reference", "ref": "resource:"+str(i+10)}
                                                     for i in range(4)]}}
            view = shot_previs.inputs(root, shot, {}, assets, None)
            self.assertFalse(view["issues"])
            self.assertEqual(len(view["entrance_frames"]), 4)
            entrance.check_local(root, shot)
            spec["poses"] = files[1:2]
            self.assertTrue(shot_previs.inputs(root, shot, {}, assets, None)["issues"])
            spec["poses"] = files[:2]
            with self.assertRaisesRegex(core.WorkflowError, "重复"):
                entrance.check_local(root, shot)
            spec["poses"] = files[1:3]
            shot["references"].pop()
            with self.assertRaisesRegex(core.WorkflowError, "实附"):
                entrance.check_local(root, shot)
