import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
import unittest

from shortdrama.core import portable, production as media, workflow as core
from shortdrama.orchestration import migration, pipeline, policy, role_flow, scheduling


class ProjectMaintenanceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "source"
        self.root.mkdir()
        self.dest = self.root.parent / "copy"
        self.project = core.read_json(media.ROOT / "tests/fixtures/project.json")
        self.project.update(episode_target_seconds=2, generation_authorization={
            "approved": True, "scope": ["*"], "approval_ref": "test", "credit_cap": 5})
        media.write_json(self.root / "project.json", self.project)
        self.state = core.load_state(self.root, self.project)
        (self.root / "brief.md").write_text("test")
        self.file = self.root / "media" / "video.mp4"
        self.file.parent.mkdir()
        self.file.write_bytes(b"archived picture")
        self.ref = role_flow.file_ref(self.file)

    def run_cli(self, *args):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(pipeline.main(["--project-dir", str(self.root), *args]), 0)
        return out.getvalue()

    def test_relative_opt_in_does_not_modify_existing_ledger_or_notes(self):
        self.assertNotIn("path_storage", self.state)
        state = core.load_state(self.root, dict(self.project, path_storage=portable.FORMAT))
        state["selected"]["A"] = dict(self.ref, note=str(self.file), revision="v1")
        core.write_state(self.root, state)
        stored = json.loads((self.root / "state.json").read_text())["selected"]["A"]
        self.assertEqual(stored["file"], "project://media/video.mp4")
        self.assertEqual(stored["note"], str(self.file))
        self.assertEqual(state, core.load_state(self.root, self.project))
        stored["file"] = "project://../outside"
        media.write_json(self.root / "state.json", dict(state, selected={"A": stored}))
        with self.assertRaisesRegex(core.WorkflowError, "Unsafe"):
            core.load_state(self.root, self.project)

    def test_migration_relocates_receipt_without_changing_signed_bytes(self):
        receipt = self.root / "media" / "receipt.json"
        media.write_json(receipt, {"video": self.ref, "note": str(self.file)})
        original = receipt.read_bytes()
        self.state["selected"]["A"] = dict(self.ref, revision="v1")
        self.state["finals"] = {"E01": {"v1": dict(self.ref, tail=str(self.file), tail_sha256=self.ref["sha256"])}}
        core.write_state(self.root, self.state)
        before = (self.root / "state.json").read_bytes()
        (self.root / ".private").write_text("omit")
        self.run_cli("migrate", "--to", str(self.dest), "--dry-run")
        self.assertFalse(self.dest.exists())
        self.run_cli("migrate", "--to", str(self.dest))
        self.assertEqual(before, (self.root / "state.json").read_bytes())
        self.assertFalse((self.dest / ".private").exists())
        self.assertFalse(core.read_json(self.dest / "project.json")["generation_authorization"]["approved"])
        self.root.rename(self.root.parent / "offline")
        new = self.dest.rename(self.root.parent / "renamed")
        moved = new / "media/receipt.json"
        self.assertEqual(original, moved.read_bytes())
        selected = core.load_state(new, self.project)["selected"]["A"]
        self.assertEqual(media.verified(selected), new / "media/video.mp4")
        self.assertEqual(media.verified(core.read_json(moved)["video"]), new / "media/video.mp4")
        self.assertEqual(portable.identity(new, core.read_json(moved)["video"]), self.ref)
        self.assertEqual(core.read_json(moved)["note"], str(self.file))
        with self.assertRaisesRegex(core.WorkflowError, "new destination"):
            migration.migrate(new, new, False)

    def test_unsettled_or_damaged_master_blocks_copy(self):
        self.state["operations"]["A@v1"] = {"phase": "needs_check"}
        core.write_state(self.root, self.state)
        with self.assertRaisesRegex(core.WorkflowError, "Reconcile"):
            migration.migrate(self.root, self.dest, False)
        self.state["operations"].clear()
        self.state["finals"] = {"E01": {"v1": dict(self.ref, sha256="invalid")}}
        core.write_state(self.root, self.state)
        with redirect_stdout(io.StringIO()) as output:
            result = pipeline.main(["--project-dir", str(self.root), "migrate", "--to", str(self.dest), "--dry-run"])
        report = json.loads(output.getvalue())
        self.assertEqual(result, 2)
        self.assertEqual(report["verified_finals"], 0)
        self.assertEqual(len(report["errors"]), 2)
        self.assertIn("E01@v1", report["errors"][0])
        self.assertIn("external_paths", report)
        self.assertFalse(self.dest.exists())
        with self.assertRaisesRegex(core.WorkflowError, "unverifiable"):
            migration.migrate(self.root, self.dest, False)
        self.assertFalse(self.dest.exists())

    def test_dry_run_reports_external_sources_and_blocks_pending_image(self):
        self.state["selected"]["B"] = {"file": str(self.dest / "take.mp4")}
        core.write_state(self.root, self.state)
        report = migration.migrate(self.root, self.dest, True)
        self.assertEqual(report["external_paths"], [str(self.dest / "take.mp4")])
        self.state["role_workflows"] = {"E01": {"image_jobs": {"batch": {"job": {"status": "started"}}}}}
        core.write_state(self.root, self.state)
        with self.assertRaisesRegex(core.WorkflowError, "E01/job"):
            migration.migrate(self.root, self.dest, False)
        self.assertFalse(self.dest.exists())

    def test_hidden_relative_reference_prevents_incomplete_copy(self):
        hidden = self.root / ".local/t.png"
        hidden.parent.mkdir()
        hidden.write_bytes(b"image")
        media.write_json(self.root / "shots.json", {"shots": [{"references": [
            {"file": ".local/t.png"}, {"file": "../outside.png"}]}]})
        report = migration.migrate(self.root, self.dest, True)
        self.assertEqual(report["excluded_paths"], [".local/t.png"])
        self.assertEqual(report["external_paths"], ["../outside.png"])
        with self.assertRaisesRegex(core.WorkflowError, "excluded"):
            migration.migrate(self.root, self.dest, False)
        self.assertFalse(self.dest.exists())

    def test_rules_bound_at_start_and_legacy_unchanged(self):
        rules = {"version": "2", "visual": "2d"}
        self.project["production_policy"] = rules
        role_flow.start(self.root, self.project, self.state, "E01", "brief.md")
        self.project["production_policy"] = {"version": "2", "visual": "3d"}
        sheet = {"episode_id": "E01"}
        self.assertEqual(policy.resolve(self.state, sheet), rules)
        self.assertEqual(policy.resolve(self.state, {"episode_id": "E02"}), policy.LEGACY)
        with self.assertRaises(core.WorkflowError):
            policy.resolve(self.state, dict(sheet, production_policy=self.project["production_policy"]))
        shot = {"shot_id": "B", "revision": "v1", "schedule": {"after": [{"shot": "A@v1"}]}}
        self.assertIn("B@v1", policy.problems([shot], rules))
        shot["schedule"]["after"][0]["cut"] = "continuous"
        self.assertFalse(policy.problems([shot], rules))
        self.assertIn("B@v1", policy.problems([shot], self.project["production_policy"]))
        self.assertIs(pipeline.build_plan, scheduling.build_plan)

    def test_progress_shows_old_selection_without_approval(self):
        sheet = core.read_json(media.ROOT / "tests/fixtures/shots.json")
        shot = sheet["shots"][0]
        sheet.update(episode_id="E01", shots=[shot], edit_order=[core.shot_key(shot)])
        media.write_json(self.root / "shots.json", sheet)
        self.state["selected"][shot["shot_id"]] = dict(self.ref, revision="old")
        core.write_state(self.root, self.state)
        before = (self.root / "state.json").read_bytes()
        row = json.loads(self.run_cli("summary"))["episodes"]["E01"]
        self.assertEqual(row["progress"]["approved"], 0)
        self.assertEqual(len(row["shots"]), 2)
        self.assertFalse(next(s for s in row["shots"] if s["selected"])["in_edit_order"])
        self.assertIn("@old", self.run_cli("summary", "--markdown"))
        self.assertEqual(before, (self.root / "state.json").read_bytes())
