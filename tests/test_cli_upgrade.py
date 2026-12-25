import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shortdrama.core import production as media, workflow as core
from shortdrama.media import conform, mastering
from shortdrama.orchestration import pipeline
from shortdrama.platform import canvas_ledger, dreamina_canvas as canvas, video_models


class UpgradeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = dict(project_id="test", schema_version="0.2", fps=24, episode_target_seconds=1,
                            generation_authorization=dict(approved=True, approval_ref="test", scope=["*"], credit_cap=20))
        media.write_json(self.root / "project.json", self.project)
        self.state = core.load_state(self.root, self.project)
        self.batch = dict(canvas_project_id="c", submit_ids={"a": "s1", "b": "s2"}, node_ids=["a", "b"],
                          reserved_credits="20", phase="accepted", quote_items=[
                              dict(nodeId="a", maxCredits=10), dict(nodeId="b", maxCredits=10)])
        self.state["dreamina_canvas_operations"] = {"batch": self.batch}

    def test_old_precharge_refund_and_mirrored_shot(self):
        self.batch.update(actual_credits="12", items=[{"creditsAmount": 12}], versions={"a": "A@v01"})
        self.state["operations"]["A@v01"] = dict(submit_id="s1", project_id="c", node_id="a", phase="submitted",
                                                  reserved_credits="10")
        with self.assertRaises(core.WorkflowError):
            core.check_generation_budget(self.project, self.state, [], 1)
        def overview():
            return pipeline.overview(self.root, self.project, self.state)["cost_by_generator"]["dreamina-canvas"]
        self.assertEqual(overview()["reserved"], "20")
        path = self.root / "bill.json"
        data = dict(canvas_project_id="c", items=[
            dict(status="settled", node_id="a", submit_id="s1", deducted=10, returned=4),
            dict(status="settled", node_id="b", submit_id="s2", deducted=10, returned=10)])
        media.write_json(path, data)
        for _ in range(2):
            self.assertEqual(canvas_ledger.settle(self.root, self.state, "batch", path)["net"], "6")
        self.assertEqual(overview()["settled"], "6")
        self.assertEqual(core.check_generation_budget(self.project, self.state, [], 14), 14)
        data["items"][0]["returned"] = 5
        media.write_json(path, data)
        with self.assertRaisesRegex(core.WorkflowError, "Conflicting"):
            canvas_ledger.settle(self.root, self.state, "batch", path)

    def test_mixed_recovery_never_runs_again(self):
        ff = media.tool("ffmpeg")
        rid = "resource_14"
        calls = []

        def remote(directory, argv):
            calls.append(argv[:2])
            if argv[:2] == ["operation", "status"]:
                if argv[2] == "s2":
                    return dict(operationRef="s2", state="running")
                self.assertEqual(argv[2], "s1")
                return dict(operationRef="s1", state="succeeded", resources=[
                    dict(resourceId=rid, state="success", format="mp4")])
            if argv[:2] == ["resource", "get"]:
                return dict(resourceId=rid, status="success", type="video")
            self.assertEqual(argv[:2], ["resource", "download"])
            path = Path(argv[-1])
            media.execute([ff, "-v", "error", "-f", "lavfi", "-i", "color=s=96x64:d=0.5:r=24",
                           "-c:v", "libx264", str(path)])
            return dict(resourceId=rid, path=str(path), size=path.stat().st_size, sha256=core.sha256(path))

        with patch.object(core, "call_cli", side_effect=remote):
            for _ in range(2):
                result = pipeline.recover(self.root, self.project, self.state)
                self.assertFalse(result["errors"])
                self.assertEqual([item["phase"] for item in result["items"]], ["downloaded", "submitted"])
                self.assertTrue(result["items"][0]["visual_audit"])
        self.assertEqual(calls.count(["resource", "download"]), 1)
        self.assertEqual(calls.count(["operation", "status"]), 3)

    def test_changed_preset_and_upstream_selection(self):
        record = {"generation": core.generation({"generation": {"mode": "m2v"}}),
                  "references": [dict(node_id="up", resource_id="resource_42")]}
        with patch.object(core, "read_node", return_value={"generation": {"mode": "m2v", "toolSelections": ["pan"]}}):
            with self.assertRaisesRegex(core.WorkflowError, "settings"):
                core.verify_live(self.root, record)
        with patch.object(core, "read_node", side_effect=[{"generation": {"mode": "m2v"}},
                                                       {"currentResourceId": "resource_43"}]):
            with self.assertRaisesRegex(core.WorkflowError, "Upstream"):
                core.verify_live(self.root, record)
        self.assertEqual(canvas._timeout("1h3m2s"), 3782)

    def test_catalogues_are_not_interchangeable(self):
        self.assertEqual(video_models.native_name("Seedance_2.6_flash"), "seedance_2.6_flash")
        self.assertEqual(video_models.native_name("seedance2.6_flash", novel=True), "Seedance_2.6_flash")
        spec = dict(type="video", modelId="Seedance_2.6_flash", durations=dict(min=4, max=30, step=1),
                    ratios=["9:16"], resolutions=["720p"], usages=["firstFrame", "lastFrame"])
        req = dict(modelId=spec["modelId"], ratio="9:16", resolution="720p", duration=19)
        video_models.novel(spec, req)
        for delta in (dict(duration=19.5), dict(duration=31), dict(resolution="4K"),
                      dict(references=[{"usage": "lastFrame"}])):
            with self.assertRaises(core.WorkflowError):
                video_models.novel(spec, dict(req, **delta))

    def test_conform_and_review_local_master(self):
        source = self.root / "local.mp4"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=96x64:d=1:r=24",
                       "-f", "lavfi", "-i", "sine=frequency=700:duration=1", "-c:v", "libx264", "-c:a", "aac", str(source)])
        plan = dict(episode_id="E02", file="local.mp4", sha256=core.sha256(source), cuts=[
            dict(shot="E02-A@v01", source_frames=[0, 11], action="start"),
            dict(shot="E02-B@v01", source_frames=[12, 24], action="finish")])
        with self.assertRaisesRegex(core.WorkflowError, "contiguous"):
            conform.import_cut(self.root, self.project, self.state, "E02", plan)
        plan["cuts"][1]["source_frames"][0] = 11
        media.write_json(self.root / "input.json", plan)
        from contextlib import redirect_stdout
        from io import StringIO
        with redirect_stdout(StringIO()):
            self.assertEqual(pipeline.main(["--project-dir", str(self.root), "--episode", "E02", "conform",
                                            "--manifest", "input.json", "--approval-note", "confirmed"]), 0)
        state = core.load_state(self.root, self.project)
        sheet = core.load_inputs(self.root, "E02")[1]
        self.assertEqual(len(state["reviews"]), 2)
        base = pipeline.assemble(self.root, self.project, sheet, state, "96x64")
        rough = core.read_json(Path(base["directory"]) / "render.json")
        self.assertEqual([r["cut_frames"] for r in rough["sources"]], [[0,11],[0,13]])
        if "ass" in media.video_filters(media.tool("ffmpeg")):
            cards = self.root / "cards.ass"
            cards.write_text("[Script Info]\nScriptType: v4.00+\n[Events]\n"
                             "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
                             "Dialogue: 0,0:00:00.00,0:00:00.70,Default,,0,0,0,,A\n")
            result = mastering.render(self.root, sheet, state, base, cards, source=source, style="Default")
            self.assertEqual(media.packet_track(Path(result["video"]), "audio"), media.packet_track(source, "audio"))

    def test_signed_master_through_roles_and_handoff(self):
        from tests.test_roles import RoleFlowTests

        fixture = RoleFlowTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        if "ass" not in media.video_filters(media.tool("ffmpeg")):
            self.skipTest("FFmpeg lacks libass")
        sheet = fixture.preproduce(still=False)
        shot = sheet["shots"][0]
        key = core.shot_key(shot)
        take = fixture.root / "take.mp4"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color=white:s=64x96:r=24:d=2",
                       "-f", "lavfi", "-i", "sine=frequency=600:duration=2", "-c:v", "libx264", "-c:a", "aac", str(take)])
        media.import_media(fixture.root, sheet, core.load_state(fixture.root, fixture.project), shot,
                           take, "video", "test")
        fixture.cli("review", "--shot", key, "--decision", "approve", "--end-frame", "48",
                    "--note", "review", "--scene-note", "white background")
        packet = fixture.cli("advance", "--size", "64x96")["role_task"]
        (fixture.root / "titles.ass").write_text("[Script Info]\nScriptType: v4.00+\n[Events]\n"
            "Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text\n"
            "Dialogue: 0,0:00:00.00,0:00:00.50,Default,,0,0,0,,A\n")
        edit = dict(base_manifest_sha256=packet["review_package"]["manifest_sha256"], edit_notes="test titles",
                    cards="titles.ass", dialogue_style="Default", timeline=dict(episode_id="E01", cuts=[
                        dict(video=dict(source=key, frames=[0, 35]), audio="original")]))
        with patch("shortdrama.media.dialogue_audit.recognize", return_value=[]):
            fixture.submit("film-editor", edit)
        candidate = fixture.cli("role-task")["candidate"]
        report = dict(video_sha256=candidate["video_sha256"], decision="pass", findings=[],
                      checks={k: dict(status="pass", evidence="test reviewed") for k in
                              ("story", "picture", "sound", "continuity", "delivery")})
        fixture.submit("quality-reviewer", report)
        final = fixture.cli("pin-final", "--file", candidate["video"], "--version", "v02", "--note", "approved")
        self.assertEqual(final["last_frame"], 34)
        self.assertEqual(final["handoff"]["mode"], "reviewed")
        self.assertTrue(fixture.cli("verify-final")["passed_checks"])
        self.assertEqual(fixture.cli("episode-report")["final_track_usage"]["by_shot_frames"][key]["video"], 35)

    def test_preset_order_and_quota(self):
        req = dict(style="ink", palette_preset="warm", camera_motion=["lead", "zoom"])
        directory = dict(items=[dict(kind=kind, presetKey=value) for kind, value in
                              [("style","ink"), ("palette","warm"), ("camera_motion","lead"), ("camera_motion","zoom")]])
        self.assertEqual(video_models.preset_args(req, directory),
                         ["--style", "ink", "--palette-preset", "warm", "--camera-motion", "lead", "--camera-motion", "zoom"])
        with self.assertRaises(core.WorkflowError):
            video_models.preset_args(dict(req, palette_id="other"), directory)
        with self.assertRaises(core.WorkflowError):
            video_models.preset_args(dict(req, style="missing"), directory)
        spec = dict(mode="m2v", model="seedance_2.6_flash", duration=4, resolution="720p", ratio="9:16")
        mode = dict(name="m2v", flags=[dict(flag="--ratio", values=["9:16"]), dict(flag="--duration", min=4,max=30),
                                       dict(flag="--resolution", values=["720p"])],
                    references=dict(min=1,max=20,types=[dict(mediaType="image",max=10)]))
        catalogue = dict(items=[dict(model=spec["model"], modes=[mode])])
        self.assertEqual(video_models.canvas(catalogue, spec, ["image"]*10), spec["model"])
        with self.assertRaises(core.WorkflowError):
            video_models.canvas(catalogue, spec, ["image"]*11)

    def test_read_only_legacy_index_keeps_execution_strict(self):
        from shortdrama.orchestration import progress
        path = self.root / "shots/E01.json"
        path.parent.mkdir()
        media.write_json(path, dict(schema_version="0.2", project_id="test", episode_id="E01",
                                    shots=[{"id": "E01-A@v01"}], edit_order=["E01-A@v01"]))
        before = path.read_bytes()
        report = progress.summary(self.root, self.project, self.state, "E01", pipeline.plan_final_status)
        self.assertEqual(report["episodes"]["E01"]["shots"][0]["status"], "legacy")
        self.assertEqual(report["episodes"]["E01"]["ready"], [])
        with self.assertRaises(core.WorkflowError):
            core.load_inputs(self.root, "E01")
        self.assertEqual(before, path.read_bytes())

    def test_batch_rejects_same_cost_changed_reference(self):
        import subprocess
        project = "11111111-1111-4111-8111-111111111111"
        media.write_json(self.root/"project.json",dict(self.project, canvas_project_id=project))
        confirmed = False

        def fake(cmd, **kwargs):
            nonlocal confirmed
            action = cmd[2]
            if action == "show":
                nid = cmd[cmd.index("--node-id")+1]
                if nid == "up":
                    node = dict(nodeId=nid, currentResourceId="second" if confirmed else "first")
                else:
                    node = dict(nodeId=nid, type="video", generation={"references":[dict(kind="node", id="up")]})
                data = dict(nodes=[dict(result="FOUND",node=node)])
            elif action == "quote":
                data = dict(items=[dict(nodeId="n",maxCredits=10)],totalMaxCredits=10,confirmable=True)
            elif action == "confirm":
                data = dict(creditConfirmationToken="sample",creditCeiling=10)
                confirmed = True
            else:
                self.fail("Must stop before submission")
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(dict(ok=True,data=data)))
        with self.assertRaisesRegex(core.WorkflowError, "inputs changed"):
            canvas.confirm_and_run_batch(self.root, project, ["n"], credit_ceiling=10, runner=fake, cli_bin="mock")
        self.assertTrue(confirmed)
        self.assertFalse((self.root/"state.json").exists())

    def test_single_settlement_and_reject_wrong_identity(self):
        self.state["operations"]["take@v01"] = dict(project_id="c",node_id="node",submit_id="sid",
                                                   phase="downloaded",reserved_credits="10")
        path = self.root/"bill.json"
        line = dict(status="settled",node_id="node",submit_id="other",deducted=10,returned=3)
        media.write_json(path,dict(canvas_project_id="c",items=[line]))
        with self.assertRaises(core.WorkflowError):
            canvas_ledger.settle(self.root,self.state,None,path,shot="take@v01")
        line["submit_id"] = "sid"
        media.write_json(path,dict(canvas_project_id="c",items=[line]))
        outcome = canvas_ledger.settle(self.root,self.state,None,path,shot="take@v01")
        self.assertEqual(outcome["net"], "7")
