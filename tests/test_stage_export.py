"""Optional integration test with Blender's bpy. No production scenes are opened."""
import importlib.util
import json
from pathlib import Path
import tempfile
import unittest

from shortdrama import stage_export
from shortdrama.core import continuity, workflow


@unittest.skipUnless(importlib.util.find_spec("bpy"), "requires optional Blender bpy")
class StageExportTests(unittest.TestCase):
    def test_evaluated_animation_and_source_version(self):
        import bpy
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bpy.ops.wm.read_factory_settings(use_empty=True)
            bpy.ops.object.camera_add(location=(0, -6, 2))
            camera = bpy.context.object
            camera.rotation_euler = (1.35, 0, 0)
            bpy.ops.object.empty_add()
            actor = bpy.context.object
            actor.keyframe_insert(data_path="location", frame=1)
            actor.location.x = 2
            actor.keyframe_insert(data_path="location", frame=12)
            bpy.ops.object.empty_add(location=(1, 0, 1))
            prop = bpy.context.object
            prop["holder"] = "actor"
            bpy.ops.wm.save_as_mainfile(filepath=str(root / "scene.blend"))
            plate = root / "plate.png"
            plate.write_bytes(b"plate")
            config = {"blend": "scene.blend", "group": "g", "stage": "room", "wardrobe": "coat",
                      "time_of_day": "day", "characters": {"actor": actor.name},
                      "props": {"key": {"object": prop.name}},
                      "empty_plate": {"asset": "room@v1", "file": plate.name, "sha256": workflow.sha256(plate)},
                      "shots": [{"shot": "A@v1", "frames": [1, 13], "camera": camera.name}]}
            stage_export.export(root, config, "stages")
            shot = {"shot_id": "A", "revision": "v1", "schedule": {
                "stage_snapshot": "stages/A@v1.json", "group": "g", "after": []}}
            episode = {"shots": [shot]}
            continuity.validate_groups(root, episode)
            data = json.loads((root / "stages/A@v1.json").read_text())
            self.assertEqual(data["start"]["characters"]["actor"]["x"], 0)
            self.assertEqual(data["end"]["characters"]["actor"]["x"], 2)
            self.assertEqual(data["end"]["props"]["key"]["holder"], "actor")
            with self.assertRaises(ValueError):
                stage_export.export(root, config, "stages")
            (root / "scene.blend").write_bytes(b"changed")
            with self.assertRaisesRegex(workflow.WorkflowError, "changed source scene"):
                continuity.validate_groups(root, episode)
