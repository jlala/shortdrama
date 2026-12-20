import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.media import visual_audit as va
from shortdrama.orchestration import pipeline


def codes(report):
    return {item["code"] for item in report["findings"]}


def rows(scales, offsets=None):
    offsets = offsets or [0] * len(scales)
    return [[scale, shift, 0, 0, 20] for scale, shift in zip(scales, offsets)]


def evaluate(mode, bg, subject, **kwargs):
    return va.evaluate({"mode": mode, **kwargs}, {"background": bg, "subject": subject}, [1]*(len(bg)-1))


class MotionTests(unittest.TestCase):
    def test_unknown_camera_never_clears(self):
        motion = rows([1.] * 6)
        result = evaluate("auto", motion, motion)
        self.assertEqual(result["status"], "limited")
        self.assertIn("camera_intent", result["missing"])
        self.assertEqual(evaluate("fixed", motion, motion)["status"], "clear")

    def test_camera_intent_and_regions(self):
        for text, expected in (("缓慢退镜", "pull"), ("推近", "push"), ("定机", "fixed"),
                               ("向右摇", "pan_right"), ("侧跟", "track"), ("推近再拉远", "mixed")):
            self.assertEqual(va.settings({"camera": text})["mode"], expected)
        self.assertEqual(va.settings({"video_request": {"prompt": "中景退至全景"}})["mode"], "pull")
        for invalid in ({"mode": "wrong"}, {"background": [0, 0, 2, 1]}, {"foot": [0, 0, .4, .3]}):
            with self.assertRaises(core.WorkflowError):
                va.settings({"visual_audit": invalid})

    def test_pull_negative_controls_and_true_parallax(self):
        actor = rows([1, .9, .8, .72])
        bg = rows([1, .95, .9, .83])
        bad = evaluate("pull", rows([1, 1.1, 1.2, 1.28]), actor)
        self.assertTrue({"reverse_zoom", "opposed_scale"} <= codes(bad))
        self.assertIn("locked_background", codes(evaluate("pull", rows([1]*4), actor)))
        self.assertEqual(evaluate("pull", bg, actor)["status"], "clear")
        self.assertIn("reverse_zoom", codes(evaluate("push", bg, actor)))
        self.assertEqual(evaluate("push", [None]*4, actor)["status"], "limited")

    def test_fixed_pan_follow_and_reversal(self):
        smooth = rows([1]*8, [-i/100 for i in range(8)])
        self.assertIn("fixed_drift", codes(evaluate("fixed", smooth, smooth)))
        self.assertIn("pan_direction", codes(evaluate("pan_left", smooth, smooth)))
        for mode in ("track", "pan_right", "mixed"):
            self.assertFalse(codes(evaluate(mode, smooth, smooth)))
        jitter = rows([1]*8, [0, 0, .016, 0, .012, 0, 0, 0])
        report = evaluate("fixed", jitter, smooth)
        self.assertEqual(report["findings"][0]["frames"], [1, 6])
        self.assertNotIn("jitter", codes(evaluate("handheld", jitter, smooth)))

    def test_explicit_foot_contact_and_prop(self):
        bg = rows([1]*5)
        motion = {"background": bg, "subject": bg, "prop": rows([1, 1, 1, 1.3, 1.3]),
                  "foot": rows([1]*5, [0, 0, .06, .06, .06])}
        config = {"mode": "fixed", "contact": [1, 4]}
        self.assertEqual(codes(va.evaluate(config, motion, [1]*4)), {"prop_scale", "foot_slide"})
        config["contact"] = [2, 5]
        self.assertNotIn("foot_slide", codes(va.evaluate(config, motion, [1]*4)))

    def test_interrupted_scan_resumes_locally_and_failure_keeps_download(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            file = root / "v.mp4"
            file.write_bytes(b"invalid"*20)
            rec = {"phase": "downloaded", "file": str(file), "sha256": core.sha256(file),
                   "generation_id": "run", "actual_credits": "9"}
            state = {"operations": {"a@v01": rec}}
            with patch.object(va, "decode", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                core.audit_download(root, state, rec, fresh=True)
            state = core.read_json(root / "state.json")
            rec = state["operations"]["a@v01"]
            self.assertEqual(rec["visual_audit"]["status"], "pending")
            with patch.object(core, "execute_step", side_effect=AssertionError("unexpected platform action")), \
                    patch.object(va, "decode", side_effect=core.WorkflowError("decoder unavailable")) as scan:
                pipeline.recover(root, {}, state)
                pipeline.recover(root, {}, state)
                self.assertEqual(scan.call_count, 1)
            self.assertEqual(rec["visual_audit"]["status"], "error")
            self.assertEqual((rec["phase"], rec["generation_id"], rec["actual_credits"]), ("downloaded", "run", "9"))

    def test_missing_eave_then_pop_and_continuous_reveal(self):
        old = {"左上": [.03] + [0]*9 + [.05, .18, .36]}
        flags = va.border_findings(old, "pull")
        self.assertEqual([x["code"] for x in flags], ["edge_loss", "edge_pop"])
        self.assertEqual(flags[1]["frames"], [8, 13])
        self.assertFalse(va.border_findings({"左上": [i/50 for i in range(13)]}, "pull"))
        self.assertFalse(va.border_findings({"右侧": [.5] + [0]*12}, "pan_left"))

    def test_real_jitter_video_and_cache(self):
        try:
            ff = media.tool("ffmpeg")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            path = root / "jitter.mp4"
            media.execute([ff, "-v", "error", "-f", "lavfi", "-i",
                           "testsrc2=s=288x256:r=24:d=1,trim=end_frame=1,loop=loop=11:size=1,"
                           "crop=256:256:x='12+4*mod(n,2)':y=0", "-c:v", "libx264", "-qp", "0", str(path)])
            shot = {"camera": "固定机位"}
            sha = core.sha256(path)
            result = va.audit(root, path, sha, shot)
            self.assertEqual(result["frames"], 12)
            self.assertIn("jitter", codes(result))
            with patch.object(va, "decode", side_effect=AssertionError("should hit cache")):
                self.assertEqual(va.audit(root, path, sha, shot), result)
            report = Path(result["report"]["file"])
            self.assertEqual(result["report"]["sha256"], core.sha256(report))
            self.assertEqual(len(json.loads(report.read_text())["motion"]["subject"]), 12)
            board = Path(result["evidence"]["board"]["file"])
            board.unlink()
            restored = va.audit(root, path, sha, shot)
            self.assertEqual(core.sha256(board), restored["evidence"]["board"]["sha256"])
            self.assertEqual(core.sha256(path), sha)
            with self.assertRaises(core.WorkflowError):
                va.audit(root, path, "changed", shot)

    def test_wrong_scene_at_end_and_earlier_cut_use_different_evidence(self):
        from shortdrama.media import scene_audit
        try:
            ff = media.tool("ffmpeg")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip, plate = root / "take.mp4", root / "empty.png"
            media.execute([ff, "-v", "error", "-f", "lavfi", "-i",
                           "color=white:s=160x160:r=12:d=1,drawgrid=w=40:h=40:t=3:c=black,"
                           "drawbox=color=white:t=fill:enable='gte(n,9)'",
                           "-c:v", "libx264", "-qp", "0", str(clip)])
            media.execute([ff, "-v", "error", "-i", str(clip), "-frames:v", "1", "-update", "1", str(plate)])
            scene = {"id": "hall@v3", "file": str(plate), "sha256": core.sha256(plate)}
            shot = {"visual_audit": {"scene": scene}}
            checksum = core.sha256(clip)
            result = va.audit(root, clip, checksum, shot)
            self.assertIn("scene_unverified", codes(result))
            self.assertIn("f11", result["evidence"]["uncertain"])
            self.assertNotIn("f0", result["evidence"]["uncertain"])
            shorter = scene_audit.inspect_range(root, clip, checksum, [scene], 1, 9)
            self.assertEqual(shorter["uncertain"], [])
            self.assertTrue(shorter["reverse_coverage"]["f1"][0] > .8)
            masked = scene_audit.inspect_range(root, clip, checksum, [scene], 1, 9, occlusion=[0, 0, 1, 1])
            self.assertIn("f1", masked["uncertain"])
            self.assertEqual(masked["reverse_coverage"]["f1"], [None])
            self.assertEqual(shorter["labels"], ["hall@v3", "f1", "f4", "f8"])
            self.assertNotEqual(shorter["board"], result["evidence"]["board"])
            plate.write_bytes(b"changed")
            self.assertEqual(va.inspect_candidate(root, clip, checksum, shot)["status"], "error")

    def test_opening_frame_hook_flags_mismatch_and_passes_match(self):
        try:
            ff = media.tool("ffmpeg")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            clip, good_kf, bad_kf = root / "take.mp4", root / "good.png", root / "bad.png"
            media.execute([ff, "-y", "-v", "error", "-f", "lavfi", "-i",
                           "testsrc2=size=180x320:rate=12:d=0.5",
                           "-c:v", "libx264", "-pix_fmt", "yuv420p", str(clip)])
            media.execute([ff, "-y", "-v", "error", "-i", str(clip), "-frames:v", "1", "-update", "1", str(good_kf)])
            media.execute([ff, "-y", "-v", "error", "-i", str(good_kf),
                           "-vf", "crop=100:180:40:70,scale=180:320", "-update", "1", str(bad_kf)])
            checksum = core.sha256(clip)

            # Declared via references[slot=first_frame]
            ok = va.audit(root, clip, checksum, {"camera": "定机", "references": [{"slot": "first_frame", "file": str(good_kf)}]})
            self.assertEqual(ok["opening_frame_status"], "pass")
            self.assertNotIn("opening_frame_mismatch", codes(ok))
            self.assertTrue(Path(ok["opening_frame"]["side_by_side"]).is_file())

            # Declared via visual_audit.opening_frame with mismatch
            bad = va.audit(root, clip, checksum, {"camera": "定机", "visual_audit": {"opening_frame": str(bad_kf)}})
            self.assertEqual(bad["opening_frame_status"], "mismatch")
            self.assertEqual(bad["status"], "review")
            self.assertIn("opening_frame_mismatch", codes(bad))
            self.assertTrue(Path(bad["opening_frame"]["side_by_side"]).is_file())

            # Cache invalidates if side-by-side PNG is removed
            sbs = Path(ok["opening_frame"]["side_by_side"])
            expected = core.sha256(sbs)
            self.assertEqual(ok["opening_frame"]["side_by_side_sha256"], expected)
            sbs.write_bytes(b"corrupted")
            va.audit(root, clip, checksum, {"camera": "定机", "references": [{"slot": "first_frame", "file": str(good_kf)}]})
            self.assertEqual(core.sha256(sbs), expected)
            sbs.unlink()
            rebuilt = va.audit(root, clip, checksum, {"camera": "定机", "references": [{"slot": "first_frame", "file": str(good_kf)}]})
            self.assertTrue(Path(rebuilt["opening_frame"]["side_by_side"]).is_file())
