import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest

from shortdrama.orchestration import pipeline
from shortdrama.core import production as media
from shortdrama.media import shot_edits
from shortdrama.core import workflow as core


class ShotEditTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / "shots").mkdir()
        self.project = core.read_json(media.ROOT / "tests/fixtures/project.json")
        self.project.update(project_id="demo", episode_target_seconds=2, generator="kling")
        template = core.read_json(media.ROOT / "tests/fixtures/shots.json")["shots"][0]
        shots = []
        for name in ("A", "B", "C"):
            shot = copy.deepcopy(template)
            shot.update(
                shot_id=name,
                references=[],
                planned_edit_seconds=1,
                render_mode="video",
                schedule={"assets_ready": True, "after": []},
            )
            if shots:
                shot["schedule"]["after"].append(
                    {"shot": core.shot_key(shots[-1]), "kind": "state", "check": "姿势衔接"}
                )
            shots.append(shot)
        self.sheet = {"schema_version": "0.2", "project_id": "demo", "episode_id": "E01", "shots": shots}
        media.write_json(self.root / "project.json", self.project)
        media.write_json(self.root / "shots/E01.json", self.sheet)
        self.base = self.root / "base.mp4"
        ff = media.tool("ffmpeg")
        media.execute(
            [
                ff,
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "color=black:s=48x64:r=12:d=1",
                "-f",
                "lavfi",
                "-i",
                "sine=f=500:d=1",
                "-c:v",
                "libx264",
                "-qp",
                "0",
                "-c:a",
                "aac",
                str(self.base),
            ]
        )
        self.candidate = self.root / "picture.mp4"
        media.execute(
            [
                ff,
                "-v",
                "error",
                "-i",
                str(self.base),
                "-vf",
                "drawbox=color=white:t=fill:enable='between(n,5,8)'",
                "-c:v",
                "libx264",
                "-qp",
                "0",
                "-c:a",
                "copy",
                str(self.candidate),
            ]
        )
        state = core.load_state(self.root, self.project)
        media.import_media(self.root, self.sheet, state, shots[0], self.base, "video", "test source")

    def cli(self, *args, fail=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            rc = pipeline.main(["--project-dir", str(self.root), "--episode", "E01", *args])
        if fail:
            self.assertEqual(rc, 2)
            self.assertIn(fail, err.getvalue())
            return
        self.assertEqual(rc, 0, err.getvalue())
        return json.loads(out.getvalue())

    def test_picture_order_comparison_adoption_and_next_shot(self):
        job = self.cli(
            "--repair", "window", "produce", "--shot", "A@v01", "--open-only", "只修画面第5至9帧的窗格"
        )
        self.assertEqual(job["route"], "picture_fix")
        editor = self.cli("--repair", "window", "role-task")
        self.assertEqual(editor["inputs"]["picture_fix"]["frame_range"], [5, 9])
        data = {
            "base_video_sha256": core.sha256(self.base),
            "frame_range": [5, 9],
            "video": "picture.mp4",
            "edit_notes": "固定窗格",
        }
        media.write_json(self.root / "edit.json", data)
        self.cli(
            "--repair",
            "window",
            "role-submit",
            "film-editor",
            "--task-id",
            editor["task_id"],
            "--file",
            "edit.json",
            "--note",
            "已核帧",
        )
        key = "A@v01"
        row = self.cli("review-queue", "--shot", key, "--preview", "window")
        self.assertEqual(row["candidates"][0]["downstream_shots"], ["B@v01", "C@v01"])
        self.assertEqual(row["candidates"][0]["repairs"][0]["stage"], "quality-reviewer")
        audit = row["candidates"][0]["repairs"][0]["visual_audit"]
        self.assertEqual(audit["video_sha256"], core.sha256(self.candidate))
        self.assertIn("jump", [issue["code"] for issue in audit["findings"]])
        self.assertEqual(row["candidates"][0]["visual_audit"]["video_sha256"], core.sha256(self.base))
        self.assertTrue(Path(row["preview"]["file"]).is_file())
        self.assertEqual([r["section"] for r in row["preview"]["sections"]], ["original", "repair"])
        review = [
            "review",
            "--shot",
            key,
            "--decision",
            "approve",
            "--end-frame",
            "12",
            "--note",
            "看过修订片",
        ]
        self.cli(*review, fail="explicitly")
        self.cli(
            *review,
            "--use-repair",
            "window",
            "--candidate-sha256",
            core.sha256(self.candidate),
            fail="passed QC",
        )
        qc = self.cli("--repair", "window", "role-task")
        vote = {
            "decision": "pass",
            "video_sha256": core.sha256(self.candidate),
            "findings": [],
            "checks": {
                k: {"status": "pass", "evidence": "已检查原声及两个接点"}
                for k in ("picture", "seams", "sound")
            },
        }
        media.write_json(self.root / "vote.json", vote)
        self.cli(
            "--repair",
            "window",
            "role-submit",
            "quality-reviewer",
            "--task-id",
            qc["task_id"],
            "--file",
            "vote.json",
            "--note",
            "复看通过",
        )
        self.cli(
            "--repair",
            "window",
            "pin-final",
            "--file",
            "picture.mp4",
            "--version",
            "v01",
            "--note",
            "test",
            fail="single-shot",
        )
        self.cli(
            *review,
            "--use-repair",
            "window",
            "--candidate-sha256",
            core.sha256(self.base),
            fail="exact reviewed",
        )
        args = [*review, "--use-repair", "window", "--candidate-sha256", core.sha256(self.candidate)]
        rec = self.cli(*args)
        self.assertEqual(self.cli(*args)["id"], rec["id"])
        self.assertEqual(rec["sha256"], core.sha256(self.candidate))
        self.assertIn("B@v01", self.cli("plan")["ready"])
        self.assertEqual(self.cli("--repair", "window", "advance")["next_action"], "complete")
        local = core.load_state(self.root, self.project)["local_results"][key]
        self.assertEqual(local["base_take"]["sha256"], core.sha256(self.base))
        self.assertEqual(self.cli("episode-report")["accepted_ranges"][0]["accepted_seconds"], 1.0)

    def test_episode_costs_respect_origin_and_final_track_ranges(self):
        state = core.load_state(self.root, self.project)
        state["operations"] = {
            "A@v01": {
                "generator": "jimeng-novel",
                "episode_id": "E01",
                "phase": "downloaded",
                "actual_credits": "3",
            },
            "B@v01": {
                "generator": "jimeng-novel",
                "episode_id": "E02",
                "phase": "downloaded",
                "actual_credits": "99",
            },
            "C@v01": {"generator": "jimeng-novel", "phase": "submitted", "reserved_credits": "10"},
        }
        timeline = self.root / "timeline.json"
        media.write_json(
            timeline,
            {
                "episode_id": "E01",
                "frames": 12,
                "fps": 12,
                "sources": {"a": {"shot": "A@v01"}, "b": {"shot": "B@v01"}},
                "cuts": [{"output_frames": [0, 12], "video": {"source": "a"}, "audio": {"source": "b"}}],
            },
        )
        final_hash = core.sha256(self.base)
        state["current_final"] = {"E01": "v01"}
        state["finals"] = {
            "E01": {"v01": {"file": str(self.base), "sha256": final_hash, "frames": 12, "seconds": 1}}
        }
        state["role_workflows"] = {
            "E01": {
                "history": [
                    {
                        "role": "film-editor",
                        "details": {"video_sha256": final_hash, "timeline": str(timeline)},
                        "references": [{"file": str(timeline), "sha256": core.sha256(timeline)}],
                    }
                ]
            }
        }
        core.write_state(self.root, state)
        report = self.cli("episode-report")
        ledger = report["accounts"]["jimeng-novel"]
        self.assertEqual(
            (ledger["settled"], ledger["reserved"], ledger["credits_per_final_minute"]), ("3", "10", None)
        )
        self.assertEqual(
            report["final_track_usage"]["by_shot_frames"],
            {"A@v01": {"video": 12, "audio": 0}, "B@v01": {"video": 0, "audio": 12}},
        )
        state["operations"]["C@v01"].update(phase="failed", actual_credits="0")
        core.write_state(self.root, state)
        self.assertEqual(
            self.cli("episode-report")["accounts"]["jimeng-novel"]["credits_per_final_minute"], "180.00"
        )
        # Shared historical shot keys with no episode receipt must stay unattributed.
        media.write_json(self.root / "shots/E02.json", dict(self.sheet, episode_id="E02"))
        self.assertIn("C@v01", self.cli("episode-report")["unattributed_runs"])

    def test_picture_edit_rejects_changed_pixels_outside_range_and_wrong_audio(self):
        change = {
            "base": {"file": str(self.base), "sha256": core.sha256(self.base), "frames": 12},
            "frame_range": [6, 9],
        }
        with self.assertRaisesRegex(core.WorkflowError, "outside"):
            shot_edits.verify_picture(change, self.candidate)
        other = self.root / "wrong-audio.mp4"
        media.execute(
            [
                media.tool("ffmpeg"),
                "-v",
                "error",
                "-i",
                str(self.candidate),
                "-af",
                "volume=0.2",
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                str(other),
            ]
        )
        with self.assertRaisesRegex(core.WorkflowError, "track"):
            shot_edits.verify_picture(change, other)
