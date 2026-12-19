import copy
import json
import tempfile
from pathlib import Path
import unittest

from shortdrama.core import continuity
from shortdrama.core import workflow as core
from shortdrama.platform import canvas_video


class ContinuityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        plate = self.root / "plate.png"
        plate.write_bytes(b"empty plate")
        self.plate_sha = core.sha256(plate)
        state = {
            "characters": {"actor_a": {"x": -0.66, "y": -1.38, "yaw_deg": 72},
                           "actor_b": {"x": 0.06, "y": -1.32, "yaw_deg": -32}},
            "props": {"hairpin": {"holder": "actor_b", "x": 0.0, "y": -1.3, "z": 1.2}},
            "camera": {"position": [0.0, -5.6, 1.28], "target": [0.05, 0.9, 1.02], "lens_mm": 32},
        }
        self.first = {"schema_version": "1", "group": "SC02-wall", "stage": "courtyard-wall",
                      "empty_plate": {"asset": "env-courtyard-wall@v01", "file": "plate.png", "sha256": self.plate_sha},
                      "wardrobe": "day", "time_of_day": "afternoon",
                      "start": copy.deepcopy(state), "end": copy.deepcopy(state)}
        self.second = copy.deepcopy(self.first)
        self.first["shot"], self.second["shot"] = "A@v01", "B@v01"
        closer = {"position": [0.04, -4.05, 1.44], "target": [0.0, 0.0, 1.42], "lens_mm": 65}
        self.second["start"]["camera"] = closer
        self.second["end"]["camera"] = copy.deepcopy(closer)
        self.write("a.json", self.first)
        self.write("b.json", self.second)
        self.episode = {
            "schema_version": "0.2", "project_id": "p", "episode_id": "E01",
            "shots": [self.shot("A", "a.json"),
                      self.shot("B", "b.json", [{"shot": "A@v01", "kind": "frame", "check": "tail pose"}])],
            "edit_order": ["A@v01", "B@v01"],
        }

    def write(self, name, data):
        (self.root / name).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    def shot(self, name, snapshot, after=None):
        return {"shot_id": name, "revision": "v01",
                "schedule": {"assets_ready": True, "after": after or [], "group": "SC02-wall",
                             "stage_snapshot": snapshot}}

    def save_and_load(self):
        self.write("a.json", self.first)
        self.write("b.json", self.second)

    def test_valid_shared_baseline_and_same_axis_cut_passes(self):
        self.assertEqual({"SC02-wall": ["A@v01", "B@v01"]}, continuity.validate_groups(self.root, self.episode))

    def test_small_motion_within_tolerance_is_allowed(self):
        self.second["start"]["characters"]["actor_a"]["x"] += 0.03
        self.second["end"]["characters"]["actor_a"]["x"] += 0.03
        continuity.validate_groups(self.root, self.episode)

    def test_group_requires_chain_to_previous_member(self):
        self.episode["shots"][1]["schedule"]["after"] = []
        with self.assertRaisesRegex(core.WorkflowError, "must declare schedule.after"):
            continuity.validate_groups(self.root, self.episode)

    def test_group_dependency_needs_frame_or_state_kind(self):
        self.episode["shots"][1]["schedule"]["after"][0]["kind"] = "reference"
        with self.assertRaisesRegex(core.WorkflowError, "kind frame or state"):
            continuity.validate_groups(self.root, self.episode)

    def test_snapshot_must_name_this_revision(self):
        del self.second["shot"]
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "shot differs"):
            continuity.validate_groups(self.root, self.episode)

    def test_missing_stage_snapshot_rejected(self):
        self.episode["shots"][1]["schedule"].pop("stage_snapshot")
        with self.assertRaisesRegex(core.WorkflowError, "requires schedule.stage_snapshot"):
            continuity.validate_groups(self.root, self.episode)

    def test_empty_plate_hash_must_match_file(self):
        self.first["empty_plate"]["sha256"] = "0" * 64
        self.write("a.json", self.first)
        with self.assertRaisesRegex(core.WorkflowError, "empty plate file differs"):
            continuity.validate_groups(self.root, self.episode)

    def test_character_position_must_match_across_cut(self):
        self.second["start"]["characters"]["actor_a"]["x"] += 0.2
        self.second["end"]["characters"]["actor_a"]["x"] += 0.2
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "actor_a moved"):
            continuity.validate_groups(self.root, self.episode)

    def test_character_yaw_turn_rejected(self):
        self.second["start"]["characters"]["actor_b"]["yaw_deg"] += 30
        self.second["end"]["characters"]["actor_b"]["yaw_deg"] += 30
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "actor_b turned"):
            continuity.validate_groups(self.root, self.episode)

    def test_prop_holder_or_position_change_rejected(self):
        self.second["start"]["props"]["hairpin"]["holder"] = "actor_a"
        self.second["end"]["props"]["hairpin"]["holder"] = "actor_a"
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "changed holder"):
            continuity.validate_groups(self.root, self.episode)
        self.second["start"]["props"]["hairpin"]["holder"] = "actor_b"
        self.second["end"]["props"]["hairpin"]["holder"] = "actor_b"
        self.second["start"]["props"]["hairpin"]["z"] += 0.2
        self.second["end"]["props"]["hairpin"]["z"] += 0.2
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "hairpin moved"):
            continuity.validate_groups(self.root, self.episode)

    def test_stage_wardrobe_and_plate_must_match(self):
        self.second["wardrobe"] = "night"
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "wardrobe differs"):
            continuity.validate_groups(self.root, self.episode)

    def test_camera_crossing_180_degree_axis_rejected(self):
        crossed = {"position": [0.0, 3.0, 1.5], "target": [0.0, 0.0, 1.4], "lens_mm": 65}
        self.second["start"]["camera"] = crossed
        self.second["end"]["camera"] = copy.deepcopy(crossed)
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "crossed the 180-degree axis"):
            continuity.validate_groups(self.root, self.episode)

    def test_camera_must_face_characters(self):
        away = {"position": [0.0, -4.05, 1.44], "target": [0.0, -9.0, 1.42], "lens_mm": 65}
        self.second["start"]["camera"] = away
        self.second["end"]["camera"] = copy.deepcopy(away)
        self.save_and_load()
        with self.assertRaisesRegex(core.WorkflowError, "does not face the characters"):
            continuity.validate_groups(self.root, self.episode)

    def test_quote_preparation_runs_continuity_gate(self):
        self.second["wardrobe"] = "night"
        self.save_and_load()
        project = {"generator": "jimeng-novel", "canvas_project_id": "123"}
        state = {"role_workflows": {"E01": {"accepted": {"cinematographer": {"id": "cam"}}}}}
        with self.assertRaisesRegex(core.WorkflowError, "wardrobe differs"):
            canvas_video.prepare_quotes(self.root, project, self.episode, state, {"items": []}, False)


if __name__ == "__main__":
    unittest.main()
