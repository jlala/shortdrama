"""Unit and FFmpeg integration tests for dreamina_canvas adapter and opening_frame_audit."""
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from shortdrama.core import workflow as core
from shortdrama.media import opening_frame_audit as f0_audit
from shortdrama.platform import dreamina_canvas as dc


CANVAS_ID = "11111111-1111-4111-8111-111111111111"


def _ok(data):
    return subprocess.CompletedProcess(args=[], returncode=0, stdout=json.dumps({"schemaVersion": "2", "ok": True, "data": data}), stderr="")


def _fail(code, msg):
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=json.dumps({"schemaVersion": "2", "ok": False, "error": {"message": msg}}), stderr="")


def _show(cmd):
    node = dict(nodeId=cmd[cmd.index("--node-id")+1], type="video", generation={"mode": "t2v"})
    return _ok({"nodes": [{"result": "FOUND", "node": node}]})


class TestDreaminaCanvasAdapter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "project.json").write_text(json.dumps({
            "schema_version": "0.2",
            "project_id": "demo-proj", "canvas_project_id": CANVAS_ID,
            "generation_authorization": {"approved": True, "approval_ref": "ok", "credit_cap": 200, "scope": ["*"]},
        }), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def test_create_video_node_validates_modes_and_refs(self):
        calls = []

        def runner(cmd, **_kw):
            if cmd[1:3] == ["model", "ls"]:
                return _ok({"items": [{"model": dc.DEFAULT_VIDEO_MODEL, "modes": [
                    {"name": "first_last_frame", "references": {"min": 1, "max": 2},
                     "flags": [{"flag": "--duration", "min": 4, "max": 30},
                               {"flag": "--ratio", "values": ["9:16"]},
                               {"flag": "--resolution", "values": ["720p"]}]}]}]})
            calls.append(cmd)
            return _ok({"node": {"nodeId": "node_v1"}})

        res = dc.create_video_node(
            CANVAS_ID, title="S01", prompt="test", refs=["node:a"],
            mode="first_last_frame", duration=19, runner=runner, cli_bin="dc",
        )
        self.assertEqual(res["nodeId"], "node_v1")
        self.assertIn("--mode", calls[0])
        self.assertIn("first_last_frame", calls[0])

        with self.assertRaises(dc.Error):
            dc.create_video_node(CANVAS_ID, title="bad", prompt="p", refs=[], mode="first_last_frame", runner=runner, cli_bin="dc")
        with self.assertRaises(dc.Error):
            dc.create_video_node(CANVAS_ID, title="bad", prompt="p", refs=["node:a", "node:b", "node:c"], mode="first_last_frame", runner=runner, cli_bin="dc")
        with self.assertRaises(dc.Error):
            dc.create_video_node(CANVAS_ID, title="bad", prompt="p", refs=["node:a"], mode="t2v", runner=runner, cli_bin="dc")
        with self.assertRaises(dc.Error):
            dc.create_video_node(CANVAS_ID, title="bad", prompt="p", refs=["node:a"], mode="first_last_frame", duration=31, runner=runner, cli_bin="dc")

    def test_create_audio_node_defaults_to_seed_audio_v1_omni(self):
        seen = []

        def runner(cmd, **_kw):
            seen.append(cmd)
            return _ok({"node": {"nodeId": "node_a1"}})

        res = dc.create_audio_node(
            CANVAS_ID, title="dub", prompt="提辖受礼", refs=["res:r1"], runner=runner, cli_bin="dc"
        )
        self.assertEqual(res["model"], "seed_audio_v1")
        self.assertEqual(res["scenario"], "omni-dubbing")
        self.assertIn("seed_audio_v1", seen[0])
        self.assertIn("omni-dubbing", seen[0])

        with self.assertRaises(dc.Error):
            dc.create_audio_node(CANVAS_ID, title="tts", prompt="hi", scenario="text-reading", runner=runner, cli_bin="dc")

    def test_quote_nodes_reads_real_schema(self):
        def runner(cmd, **_kw):
            return _ok({
                "totalMaxCredits": 152,
                "draftVersion": 61,
                "confirmable": True,
                "items": [
                    {"nodeId": "n1", "maxCredits": 95},
                    {"nodeId": "n2", "maxCredits": 45},
                    {"nodeId": "n3", "maxCredits": 12},
                ],
            })

        q = dc.quote_nodes(CANVAS_ID, ["n1", "n2", "n3"], runner=runner, cli_bin="dc")
        self.assertEqual(q["totalMaxCredits"], 152)
        self.assertTrue(q["confirmable"])
        self.assertEqual(len(q["items"]), 3)

    def test_budget_guard_refuses_before_confirm_or_run(self):
        calls = []

        def runner(cmd, **_kw):
            calls.append(cmd[1:3])
            if cmd[1:3] == ["node", "show"]:
                return _show(cmd)
            if cmd[1:3] == ["node", "quote"]:
                return _ok({
                    "totalMaxCredits": 152,
                    "draftVersion": 1,
                    "confirmable": True,
                    "items": [{"nodeId": "n1", "maxCredits": 152}],
                })
            raise AssertionError("Should not confirm or run when quote exceeds ceiling")

        with self.assertRaisesRegex(dc.Error, "exceeds authorized credit_ceiling"):
            dc.confirm_and_run_batch(self.dir, CANVAS_ID, ["n1"], credit_ceiling=150, op_key="op1", runner=runner, cli_bin="dc")
        self.assertEqual(calls, [["node", "show"], ["node", "quote"]])

    def test_run_batch_redacts_tokens_and_prevents_duplicate_submit(self):
        secret = "SECRET_CONFIRM_TOKEN_12345"
        calls = []

        def runner(cmd, **_kw):
            calls.append(cmd[1:3])
            if cmd[1:3] == ["node", "show"]:
                return _show(cmd)
            if cmd[1:3] == ["node", "quote"]:
                return _ok({"totalMaxCredits": 12, "draftVersion": 2, "confirmable": True, "items": [{"nodeId": "n1", "maxCredits": 12}]})
            if cmd[1:3] == ["node", "confirm"]:
                return _ok({"creditConfirmationToken": secret, "creditCeiling": 12, "expiresAtMs": 999999})
            if cmd[1:3] == ["node", "run"]:
                self.assertIn(secret, cmd)
                return _ok({
                    "items": [{"nodeId": "n1", "submitId": "s1", "state": "succeeded", "resources": [{"resourceId": "r1"}]}],
                    "creditConfirmationToken": secret,
                })
            if cmd[1:3] == ["resource", "get"]:
                return _ok({"resourceId": "r1", "status": "success", "creditsAmount": 12})
            raise AssertionError(f"Unexpected cmd: {cmd}")

        rec = dc.confirm_and_run_batch(
            self.dir, CANVAS_ID, ["n1"], credit_ceiling=20, op_key="op-dup",
            submit_ids=["s1"], runner=runner, cli_bin="dc",
        )
        self.assertEqual(rec["phase"], "succeeded")
        self.assertEqual(rec["items"][0]["creditsAmount"], 12)
        self.assertIsNone(rec["actual_credits"])
        self.assertEqual(rec["precharged_credits"], "12")
        state_text = (self.dir / "state.json").read_text(encoding="utf-8")
        self.assertNotIn(secret, state_text)
        self.assertNotIn("creditConfirmationToken", state_text)

        # Duplicate submit must fail cleanly without calling CLI again
        before = len(calls)
        with self.assertRaisesRegex(dc.Error, "already exists in phase succeeded"):
            dc.confirm_and_run_batch(self.dir, CANVAS_ID, ["n1"], credit_ceiling=20, op_key="op-dup", runner=runner, cli_bin="dc")
        self.assertEqual(len(calls), before)

    def test_run_failure_marks_needs_check_for_recovery(self):
        def runner(cmd, **_kw):
            if cmd[1:3] == ["node", "show"]:
                return _show(cmd)
            if cmd[1:3] == ["node", "quote"]:
                return _ok({"totalMaxCredits": 25, "draftVersion": 1, "confirmable": True, "items": [{"nodeId": "n1", "maxCredits": 25}]})
            if cmd[1:3] == ["node", "confirm"]:
                return _ok({"creditConfirmationToken": "tok-xyz", "creditCeiling": 25})
            if cmd[1:3] == ["node", "run"]:
                return _fail(1, "timeout waiting for remote token=tok-xyz")
            raise AssertionError(f"Unexpected cmd: {cmd}")

        with self.assertRaises(dc.Error) as caught:
            dc.confirm_and_run_batch(self.dir, CANVAS_ID, ["n1"], credit_ceiling=25, op_key="op-fail", runner=runner, cli_bin="dc")
        state = json.loads((self.dir / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["dreamina_canvas_operations"]["op-fail"]["phase"], "needs_check")
        self.assertNotIn("tok-xyz", json.dumps(state))
        self.assertNotIn("tok-xyz", str(caught.exception))

    def batch(self, ids, rows, **kwargs):
        def runner(cmd, **_kw):
            if cmd[1:3] == ["node", "show"]:
                return _show(cmd)
            if cmd[1:3] == ["node", "quote"]:
                return _ok({"totalMaxCredits": 10 * len(ids), "confirmable": True,
                            "items": [{"nodeId": nid, "maxCredits": 10} for nid in ids]})
            if cmd[1:3] == ["node", "confirm"]:
                self.assertEqual(cmd[cmd.index("--credit-ceiling") + 1], str(10 * len(ids)))
                return _ok({"creditConfirmationToken": "private-token", "creditCeiling": 10 * len(ids)})
            if cmd[1:3] == ["node", "run"]:
                return _ok({"items": rows, "message": "echo private-token"})
            if cmd[1:3] == ["resource", "get"]:
                return _ok({"resourceId": cmd[3], "status": "success", "creditsAmount": 10})
            raise AssertionError(cmd[1:3])

        return dc.confirm_and_run_batch(self.dir, CANVAS_ID, ids, credit_ceiling=100,
                                        submit_ids=["s" + nid for nid in ids], runner=runner, cli_bin="dc", **kwargs)

    def test_authorization_and_binding_before_quote(self):
        path = self.dir / "project.json"
        original = path.read_text()
        for key, value in (("approved", False), ("approval_ref", ""), ("scope", ["other@v01"]),
                           ("credit_cap", None), ("example_only", True), ("canvas_project_id", "other")):
            with self.subTest(key=key):
                project = json.loads(original)
                target = project if key in ("example_only", "canvas_project_id") else project["generation_authorization"]
                target[key] = value
                path.write_text(json.dumps(project))
                with self.assertRaises(dc.Error):
                    dc.confirm_and_run_batch(self.dir, CANVAS_ID, ["a"], credit_ceiling=10,
                                             runner=lambda *a, **kw: self.fail("unexpected CLI call"), cli_bin="dc")

    def test_scoped_batch_accounts_for_workflow_and_reserves_pending_cost(self):
        path = self.dir / "project.json"
        project = json.loads(path.read_text())
        project["generation_authorization"]["scope"] = ["shot@v01"]
        path.write_text(json.dumps(project))
        state = core.load_state(self.dir, project)
        state["operations"]["shot@v01"] = {"node_id": "a", "project_id": CANVAS_ID, "phase": "saved",
            "generation": core.generation({"generation": {"mode": "t2v"}})}
        state["operations"]["prior"] = {"actual_credits": "191"}
        core.write_state(self.dir, state)
        rows = [{"nodeId": "a", "submitId": "sa", "state": "accepted", "resources": [{"resourceId": "r"}]}]
        with self.assertRaisesRegex(dc.Error, "Credit cap exceeded"):
            self.batch(["a"], rows)
        state["operations"]["prior"]["actual_credits"] = "190"
        core.write_state(self.dir, state)
        rec = self.batch(["a"], rows)
        self.assertEqual(rec["phase"], "accepted")
        self.assertNotIn("completed_at", rec)
        self.assertNotIn("private-token", (self.dir / "state.json").read_text())
        state = core.load_state(self.dir, project)
        with self.assertRaisesRegex(dc.Error, "Credit cap exceeded"):
            core.check_budget(project, state, {"shot_id": "shot", "revision": "v01"}, 1)
        with self.assertRaisesRegex(dc.Error, "already submitted"):
            core.check_canvas_submissions(state, CANVAS_ID, ["a"])

    def test_split_or_renamed_retry_blocked_after_partial_response(self):
        rows = [{"nodeId": "a", "submitId": "sa", "state": "success", "resources": [{"resourceId": "r"}]}]
        with self.assertRaisesRegex(dc.Error, "Unverified"):
            self.batch(["a", "b"], rows, op_key="first")
        rec = json.loads((self.dir / "state.json").read_text())["dreamina_canvas_operations"]["first"]
        self.assertEqual(rec["phase"], "needs_check")
        self.assertEqual(rec["reserved_credits"], "20")
        for ids in (["b"], ["b", "a"], ["c", "a"]):
            with self.assertRaisesRegex(dc.Error, "already submitted"):
                self.batch(ids, [], label="changed", op_key="retry")

    def test_unverified_receipts(self):
        row = {"nodeId": "a", "submitId": "sa", "state": "success", "resources": [{"resourceId": "r"}]}
        for changed in ({"nodeId": "b"}, {"submitId": "wrong"}, {"state": "failed"}, {"state": "unknown"},
                        {"resources": []}, {"resources": [{"resourceId": "r", "state": "failed"}]}):
            with self.subTest(changed=changed):
                self.assertEqual(dc._batch_phase([dict(row, **changed)], {"a": "sa"}), "needs_check")
        self.assertEqual(dc._batch_phase([row, row], {"a": "sa", "b": "sb"}), "needs_check")
        self.assertEqual(dc._batch_phase([], {"a": "sa"}), "needs_check")

    def test_settled_and_legacy_canvas_costs(self):
        project = json.loads((self.dir / "project.json").read_text())
        state = core.load_state(self.dir, project)
        state["dreamina_canvas_operations"] = {"old": {"credit_ceiling": 150},
                                               "new": {"reserved_credits": "50", "actual_credits": "40"}}
        shot = {"shot_id": "shot", "revision": "v01"}
        self.assertEqual(core.check_budget(project, state, shot, 10), 10)
        with self.assertRaisesRegex(dc.Error, "Credit cap exceeded"):
            core.check_budget(project, state, shot, 11)

    def test_download_uses_positional_resource_id(self):
        target = self.dir / "sub" / "out.mp4"
        seen = []

        def runner(cmd, **_kw):
            seen.append(cmd)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"fake-video-bytes")
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        res = dc.download_resource(CANVAS_ID, "res-123", target, runner=runner, cli_bin="dc")
        self.assertEqual(seen[0][:4], ["dc", "resource", "download", "res-123"])
        self.assertEqual(res["size_bytes"], 16)
        self.assertTrue(res["sha256"])

    def test_delete_nodes_keeps_delete_token_in_memory(self):
        seen = []

        def runner(cmd, **_kw):
            seen.append(cmd)
            if "confirm" in cmd:
                return _ok({"deleteConfirmationToken": "del-tok-99", "expiresAtMs": 123})
            return _ok({"deleted": True})

        out = dc.delete_nodes(CANVAS_ID, ["n1", "n2"], update_id="u1", runner=runner, cli_bin="dc")
        self.assertEqual(out["deleted"], ["n1", "n2"])
        self.assertIn("del-tok-99", seen[1])
        self.assertNotIn("del-tok-99", json.dumps(out))


class TestOpeningFrameAudit(unittest.TestCase):
    def test_compare_opening_frame_pass_and_mismatch(self):
        try:
            ff = f0_audit.ffmpeg_path()
        except core.WorkflowError:
            self.skipTest("ffmpeg unavailable")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            keyframe = root / "kf.png"
            same_vid = root / "same.mp4"
            shifted_vid = root / "shifted.mp4"
            sbs = root / "sbs.png"
            # Generate deterministic 180x320 test pattern
            subprocess.check_call([
                ff, "-y", "-v", "error", "-f", "lavfi",
                "-i", "testsrc2=size=180x320:rate=24",
                "-frames:v", "1", str(keyframe),
            ])
            subprocess.check_call([
                ff, "-y", "-v", "error", "-loop", "1", "-i", str(keyframe),
                "-t", "0.2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(same_vid),
            ])
            # Heavily zoomed/cropped video simulating m2v framing drift
            subprocess.check_call([
                ff, "-y", "-v", "error", "-loop", "1", "-i", str(keyframe),
                "-vf", "crop=100:180:40:70,scale=180:320",
                "-t", "0.2", "-c:v", "libx264", "-pix_fmt", "yuv420p", str(shifted_vid),
            ])
            ok = f0_audit.compare_opening_frame(keyframe, same_vid, side_by_side_path=sbs)
            self.assertTrue(ok["passed"], ok)
            self.assertTrue(sbs.is_file())

            bad = f0_audit.compare_opening_frame(keyframe, shifted_vid)
            self.assertFalse(bad["passed"], bad)
            self.assertEqual(bad["status"], "mismatch")
            self.assertTrue(bad["reasons"])


if __name__ == "__main__":
    unittest.main()
