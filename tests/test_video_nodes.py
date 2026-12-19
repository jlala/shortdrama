import copy
import json
from pathlib import Path
from unittest.mock import patch

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.platform import novel_batch
from tests.test_canvas_assets import CanvasFixture


class VideoNodeTests(CanvasFixture):
    def setUp(self):
        super().setUp()
        self.submit("art-director", "art.json")
        self.mapping = self.cli("role-task")["canvas_assets"]
        self.remote.calls.clear()
        self.sheet = self.camera_sheet(self.mapping)
        self.shot = self.sheet["shots"][0]
        self.key = core.shot_key(self.shot)
        self.shot.update(references=[], asset_ids=["茶客@v01", "窗@v02"])
        self.shot["video_request"].update(references=[], generateAudio=True, ratio="9:16")

    def accept(self, fail=None, quote_error=None):
        media.write_json(self.root/"camera.json", self.sheet)
        result = self.submit("cinematographer", "camera.json", fail=fail)
        if result:
            self.assertFalse(result["video_nodes"]["quotes"])
            return self.approve_previews(fail=quote_error)

    def ledger(self):
        return core.load_state(self.root, self.project)

    def authorize(self, cap, keys):
        self.project["generation_authorization"] = {"approved": True, "scope": keys, "approval_ref": "fixture", "credit_cap": cap}
        self.save()

    def picture(self, name, color):
        path = self.root/name
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color="+color+":s=36x64",
                       "-frames:v", "1", "-update", "1", str(path)])
        return path

    def test_confirmed_sheet_creates_asset_bound_node_and_quotes_without_generation(self):
        submitted = self.accept()
        record = self.ledger()["video_nodes"][self.key]
        self.assertEqual(submitted["video_nodes"]["quotes"][self.key]["quote_credits"], "7")
        report = core.read_json(Path(record["receipt"]))
        self.assertEqual(report["total_credits"], "7")
        self.assertEqual(report["shots"][self.key]["readback"], record["readback"])
        self.assertEqual(record["readback"]["generation"]["references"], [
            {"usage": "reference", "ref": "resource:"+self.mapping["assets"][aid][0]["resource_id"], "name": aid}
            for aid in self.shot["asset_ids"]])
        self.assertEqual(self.remote.calls.count("node batch"), 1)
        self.assertEqual(self.cli("advance")["next_action"], "authorize_ready")
        self.assertEqual(self.remote.calls.count("credit estimate"), 1)
        self.assertNotIn("node run", self.remote.calls)
        self.assertEqual(core.read_json(self.root/"shots/E01.json"), self.sheet)
        self.assertFalse(self.ledger()["operations"])
        self.authorize(7, [self.key])
        self.remote.price = 8
        self.cli("dispatch", fail="cap exceeded")
        self.assertFalse(self.ledger()["operations"])
        self.assertEqual(self.ledger()["video_nodes"][self.key]["quote_credits"], "8")
        self.authorize(8, [self.key])
        result = self.cli("dispatch")
        self.assertEqual(result["submitted"], [self.key])
        self.assertEqual(self.cli("dispatch")["submitted"], [])
        self.assertEqual(self.remote.calls.count("node run"), 1)
        op = self.ledger()["operations"][self.key]
        self.assertEqual((op["node_id"], op["reserved_credits"], op["authorization_ref"]),
                         (record["node_id"], "8", "fixture"))
        self.assertEqual(op["input"]["video_request"], self.shot["video_request"])
        self.assertEqual(op["video_node"]["generation"], record["generation"])

    def test_frozen_asset_and_model_reference_must_match(self):
        self.accept()
        record = self.ledger()["video_nodes"][self.key]
        bad = copy.deepcopy(record)
        bad["generation"]["references"][0]["ref"] = "resource:99999999"
        with self.assertRaisesRegex(core.WorkflowError, "frozen bindings"):
            novel_batch.verify_previs(self.key, bad)
        record["bindings"]["art"][self.shot["asset_ids"][0]][0]["sha256"] = "0" * 64
        with self.assertRaisesRegex(core.WorkflowError, "asset version"):
            novel_batch.verify_previs(self.key, record)

    def test_migration_keeps_preview_signed_and_detects_later_change(self):
        from tempfile import TemporaryDirectory
        from shortdrama.orchestration import migration, scheduling
        self.accept()
        with TemporaryDirectory() as tmp:
            dest = Path(tmp).resolve() / "copy"
            migration.migrate(self.root, dest, False)
            project, episode = core.load_inputs(dest, "E01")
            state = core.load_state(dest, project)
            self.assertFalse(project["generation_authorization"]["approved"])
            def stage():
                return scheduling.build_plan(dest, project, episode, state)["items"][0]["status"]
            self.assertEqual(stage(), "ready")
            (dest / "red.png").write_bytes(b"replacement")
            self.assertNotEqual(stage(), "ready")

    def test_resource_only_reference_reaches_submission_and_local_selection(self):
        aid = self.shot["asset_ids"][0]
        rid = self.mapping["assets"][aid][0]["resource_id"]
        self.shot["references"] = [{"novel_resource_id": rid, "name": aid}]
        self.accept()
        self.authorize(7, [self.key])
        self.assertEqual(self.cli("dispatch")["submitted"], [self.key])
        state = self.ledger()
        record = state["operations"][self.key]
        self.assertEqual(record["input"]["references"], self.shot["references"])
        self.assertEqual(record["video_node"]["generation"]["references"][0]["ref"], "resource:" + rid)
        candidate = self.root / "result.mp4"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
                       "color=white:s=36x64:r=24", "-t", "1", str(candidate)])
        record.update(phase="downloaded", file=str(candidate), sha256=core.sha256(candidate))
        self.assertEqual(media.select(self.root, state, self.shot, "tested original")["sha256"], record["sha256"])

    def test_first_last_order_upload_processing_and_readback_conflict(self):
        start = self.picture("start.png", "white")
        self.shot["references"] = [{"file": start.name, "usage": "firstFrame"}, {"file": "blue.png", "usage": "lastFrame"}]
        self.remote.processing = True
        r = self.accept()["video_nodes"]
        self.assertEqual(r["processing"], [self.key])
        self.assertNotIn("node batch", self.remote.calls)
        self.assertNotIn("credit estimate", self.remote.calls)
        self.remote.processing = False
        self.assertEqual(self.cli("advance")["next_action"], "authorize_ready")
        record = self.ledger()["video_nodes"][self.key]
        self.assertEqual([v["usage"] for v in record["generation"]["references"]], ["firstFrame", "lastFrame"])
        bindings = record["bindings"]
        self.assertEqual([r["sha256"] for r in bindings["references"]], [core.sha256(start), core.sha256(self.root/"blue.png")])
        self.assertEqual(set(bindings["art"]), set(self.shot["asset_ids"]))
        self.remote.nodes[record["key"]]["config"]["generation"]["references"].reverse()
        self.authorize(10, [self.key])
        self.cli("dispatch", fail="differs")
        self.assertEqual(self.remote.calls.count("credit estimate"), 1)
        self.assertNotIn("node run", self.remote.calls)
        self.cli("sync-video-nodes", fail="conflicts")
        self.assertEqual(self.remote.calls.count("node batch"), 1)

    def test_lost_batch_reply_reuses_same_keys_and_skips_stills(self):
        another = copy.deepcopy(self.shot)
        another.update(shot_id="E01-S02", render_mode="still", references=[{"file": "red.png"}],
                       planned_edit_seconds=1)
        self.shot["planned_edit_seconds"]=1
        self.sheet["shots"].append(another)
        self.sheet["edit_order"].append(core.shot_key(another))
        self.remote.lose_video_batch = True
        self.accept(quote_error="lost video batch")
        self.assertNotIn("credit estimate", self.remote.calls)
        self.assertEqual(self.cli("advance")["next_action"], "authorize_ready")
        rec = self.ledger()["video_nodes"]
        self.assertEqual(set(rec), {self.key})
        self.assertEqual(self.remote.calls.count("node batch"), 1)
        self.cli("sync-video-nodes")
        self.assertEqual(self.remote.calls.count("node batch"), 1)
        self.assertNotIn("node run", self.remote.calls)

    def test_approved_predecessor_supplies_actual_cut_without_rewriting_sheet(self):
        second = copy.deepcopy(self.shot)
        second.update(shot_id="E01-S02", asset_ids=["窗@v02"], planned_edit_seconds=1,
                      references=[{"file": "blue.png", "usage": "lastFrame"}],
                      schedule={"assets_ready": True, "after": [{"shot": self.key, "kind": "frame", "check": "接杯子落稳"}]})
        self.shot["planned_edit_seconds"]=1
        self.sheet["shots"].append(second)
        self.sheet["edit_order"].append(core.shot_key(second))
        self.accept()
        self.assertEqual(set(self.ledger()["video_nodes"]), {self.key})
        file = self.root/"take.mp4"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x96:r=24:d=1",
                       "-c:v", "libx264", str(file)])
        state=self.ledger()
        media.import_media(self.root, self.sheet, state, self.shot, file, "video", "local fixture")
        self.assertEqual(self.cli("advance")["next_action"], "review_shots")
        self.assertNotIn(core.shot_key(second), self.ledger()["video_nodes"])
        args = ("review", "--shot", self.key, "--decision", "approve", "--start-frame", "0",
                "--end-frame", "12", "--note", "选第11帧")
        self.cli(*args, fail="--scene-note")
        self.assertNotIn(self.key, self.ledger().get("reviews", {}))
        self.assertNotIn(core.shot_key(second), self.ledger()["video_nodes"])
        review = self.cli(*args, "--scene-note", "测试剪点与指定空景已对照")
        proof = review["scene_check"]
        self.assertEqual(proof["labels"][-1], "f11")
        self.assertEqual(proof["plates"][0]["id"], "窗@v02")
        self.assertEqual(proof["image_hashes"]["f11"], review["tail_sha256"])
        task = self.cli("role-task", "--shot", core.shot_key(second))
        self.assertEqual(task["scene_check"]["image_hashes"]["firstFrame"], review["tail_sha256"])
        media.write_json(self.root/"vote.json", {"shot": core.shot_key(second), "decision":"approve"})
        self.submit("director", "vote.json", task["task_id"], fail="scene_note")
        self.approve_previews()
        self.assertEqual(self.cli("advance")["next_action"], "authorize_ready")
        rec=self.ledger()["video_nodes"][core.shot_key(second)]
        refs=rec["bindings"]["references"]
        self.assertEqual([r["usage"] for r in refs], ["firstFrame", "lastFrame"])
        self.assertEqual((refs[0]["file"], refs[0]["sha256"]), (review["tail"], review["tail_sha256"]))
        self.assertEqual(rec["source_reviews"], {self.key:review["id"]})
        self.assertEqual(core.read_json(self.root/"shots/E01.json"), self.sheet)

    def test_mixed_alias_and_frame_and_tail_only_rejected_before_canvas_write(self):
        self.shot["references"]=[{"file": "red.png", "usage": "reference", "name": "客人"},
                                 {"file": "blue.png", "usage": "firstFrame"}]
        self.accept(fail="ordered firstFrame")
        self.shot["references"]=[{"file": "blue.png", "usage": "lastFrame"}]
        self.accept(fail="ordered firstFrame")
        self.assertNotIn("node batch", self.remote.calls)
        self.assertFalse(self.ledger()["operations"])

    def test_adopt_existing_id_or_refuse_a_node_with_output(self):
        self.shot["asset_ids"]=[]
        self.shot["novel_node_id"]="9000"
        self.shot["previs"]={"still":"red.png"}
        key="archive/existing"
        self.remote.nodes[key]={"key": key, "nodeId": "9000", "type": "video", "name": "已有镜头", "status": "ready",
                                "config": {"generation": self.shot["video_request"]},
                                "state": {"status": "ready", "runId": None, "outputs": []}}
        self.accept()
        self.assertEqual(self.ledger()["video_nodes"][self.key]["key"], key)
        self.assertNotIn("node batch", self.remote.calls)
        self.remote.nodes[key]["state"]["runId"]="another-run"
        self.cli("sync-video-nodes", fail="already has a task")
        self.assertEqual(self.remote.calls.count("credit estimate"), 1)
        self.assertNotIn("node run", self.remote.calls)

    def test_final_handoff_and_scope_limit_multiple_independent_nodes(self):
        base = self.root/"previous.mp4"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "testsrc2=s=64x96:r=24:d=1",
                       "-c:v", "libx264", str(base)])
        pinned = self.cli("--episode", "E00", "pin-final", "--file", str(base), "--version", "v03", "--note", "fixture")
        self.shot["schedule"]["from_final"] = {"episode": "E00", "version": "v03", "kind": "frame", "check": "交接末帧"}
        self.shot["planned_edit_seconds"] = 1
        second = copy.deepcopy(self.shot)
        second.update(shot_id="E01-S02", schedule={"assets_ready": True, "after": []})
        self.sheet["shots"].append(second)
        second_key = core.shot_key(second)
        self.sheet["edit_order"].append(second_key)
        report = self.accept()["video_nodes"]
        self.assertEqual(report["total_credits"], "14")
        first = self.ledger()["video_nodes"][self.key]
        self.assertEqual(first["bindings"]["references"][0]["sha256"], pinned["tail_sha256"])
        self.assertEqual([r["usage"] for r in first["generation"]["references"]], ["firstFrame"])
        self.authorize(7, [second_key])
        self.assertEqual(self.cli("advance", "--max-in-flight", "1")["submitted"], [second_key])
        self.assertNotIn(self.key, self.ledger()["operations"])

    def test_new_final_equivalent_frame_review_releases_existing_node_without_requote(self):
        master = self.root/"prior.mp4"
        media.execute([media.tool("ffmpeg"), "-v","error","-f","lavfi","-i","testsrc2=s=64x96:r=24:d=1",
                       "-c:v","libx264",str(master)])
        self.cli("--episode","E00","pin-final","--file",str(master),"--version","v01","--note","初版")
        self.shot["schedule"]["from_final"] = {"episode":"E00","version":"v01","kind":"frame","check":"取实际末帧"}
        self.accept()
        before = self.ledger()["video_nodes"][self.key]
        self.cli("--episode","E00","pin-final","--file",str(master),"--version","v02","--note","换版")
        self.assertEqual(self.cli("dispatch")["submitted"],[])
        packet = self.cli("advance")["role_task"]
        self.assertEqual(packet["stage"],"shot_rework")
        handle = packet["rework"]["findings"][0]["references"][0]
        self.assertEqual(handle["current_version"],"v02")
        response = {"confirm_handoff":{"shot":self.key,"episode":"E00","version":"v02","token":handle["token"]}}
        with patch("shortdrama.orchestration.role_flow.run_codex",return_value={"status":"ready","note":"核对两版末帧和人物姿势一致",
                                                     "content":json.dumps(response)}):
            self.cli("role-run")
        self.assertEqual(self.cli("plan")["ready"],[self.key])
        self.assertEqual(self.ledger()["video_nodes"][self.key]["receipt_sha256"],before["receipt_sha256"])
        self.assertEqual(self.remote.calls.count("credit estimate"),1)
        self.assertNotIn("node run",self.remote.calls)

    def test_new_final_changed_frame_routes_camera_revision_only_for_the_affected_shot(self):
        for v, color in (("v01","red"),("v02","blue")):
            path=self.root/(v+".mp4")
            media.execute([media.tool("ffmpeg"),"-v","error","-f","lavfi","-i",f"color={color}:s=64x96:r=24:d=1",
                           "-c:v","libx264",str(path)])
        self.cli("--episode","E00","pin-final","--file","v01.mp4","--version","v01","--note","上集初版")
        independent=dict(copy.deepcopy(self.shot),shot_id="I",planned_edit_seconds=1)
        self.shot.update(planned_edit_seconds=1)
        self.shot["schedule"]["from_final"]={"episode":"E00","version":"v01","kind":"frame","check":"接上集站姿"}
        self.sheet["shots"].append(independent)
        self.sheet["edit_order"].append(core.shot_key(independent))
        self.accept()
        old=self.ledger()["video_nodes"]
        repin=self.cli("--episode","E00","pin-final","--file","v02.mp4","--version","v02","--note","上集新版")
        self.assertEqual([r["shot"] for r in repin["downstream_reviews"][0]["shots"]],[self.key])
        packet=self.cli("advance")["role_task"]
        self.assertEqual(packet["rework"]["affected_shots"],[self.key])
        newer=copy.deepcopy(self.shot)
        newer["revision"]="v02"
        newer["schedule"]["from_final"]["version"]="v02"
        self.sheet["shots"].append(newer)
        self.sheet["edit_order"][0]=core.shot_key(newer)
        media.write_json(self.root/"new-camera.json",self.sheet)
        self.submit("cinematographer","new-camera.json",packet["task_id"])
        self.approve_previews()
        nodes=self.ledger()["video_nodes"]
        self.assertEqual(nodes["I@v01"]["receipt_sha256"],old["I@v01"]["receipt_sha256"])
        self.assertEqual(nodes[core.shot_key(newer)]["bindings"]["references"][0]["sha256"],repin["tail_sha256"])
        self.assertEqual(self.cli("plan")["handoff_reviews"],[])
        self.assertNotIn("node run",self.remote.calls)

    def test_same_version_conflict_can_be_returned_and_revised_without_overwriting_the_old_node(self):
        self.accept()
        old = self.ledger()["video_nodes"][self.key]
        self.remote.nodes[old["key"]]["config"]["generation"]["prompt"]="网页新提示词"
        self.cli("sync-video-nodes", fail="conflicts")
        job = self.cli("sync-video-nodes", "--revise", "另建 v02，保留线上编辑")
        self.assertEqual(job["role"], "cinematographer")
        revised = dict(self.shot, revision="v02")
        self.sheet["shots"].append(revised)
        self.sheet["edit_order"] = [core.shot_key(revised)]
        new = self.accept()["video_nodes"]["quotes"][core.shot_key(revised)]
        self.assertNotEqual(old["node_id"], new["node_id"])
        self.assertEqual(self.remote.nodes[old["key"]]["config"]["generation"]["prompt"], "网页新提示词")
        self.assertEqual(len(self.ledger()["video_nodes"]), 2)

    def test_legacy_id_only_readback_paginates_without_polling_or_updating_nodes(self):
        args_seen = []
        def read(directory, canvas, team, args):
            args_seen.append(args)
            self.assertNotIn("--node-id", args)
            node = "901" if "--cursor" in args else "900"
            return {"context": {"command": "node list"}, "data": {"items": [{"nodeId": node, "key": "old/"+node}],
                    "nextCursor": None if node=="901" else "more"}}
        with patch("shortdrama.platform.novel_batch.call", side_effect=read):
            observed = novel_batch.read_video_nodes(self.root, "123", "0", ["901"])
        self.assertEqual(observed["901"]["key"], "old/901")
        self.assertEqual(len(args_seen), 2)

    def test_generation_permission_revoked_during_latest_quote(self):
        self.accept()
        self.authorize(10, [self.key])
        def change_grant(directory, args, partial=False):
            reply = self.remote(directory, args, partial)
            if args[:2] == ["credit", "estimate"]:
                self.project["generation_authorization"]["approved"] = False
                self.save()
            return reply
        with patch("shortdrama.platform.novel_batch.invoke", side_effect=change_grant):
            self.cli("dispatch", fail="authorization")
        self.assertFalse(self.ledger()["operations"])
        self.assertNotIn("node run", self.remote.calls)

    def test_advanced_generation_parameters_survive_batch_and_readback(self):
        self.shot["video_request"]["seed"] = 42
        creates = self.remote.calls.count("node create")
        self.accept()
        self.assertEqual(self.remote.calls.count("node create"), creates)
        self.assertEqual(self.remote.calls.count("node batch"), 1)
        rec = self.ledger()["video_nodes"][self.key]
        self.assertEqual(rec["readback"]["generation"]["seed"], 42)
        self.assertNotIn("node run", self.remote.calls)

    def test_lost_paid_receipt_never_triggers_a_second_node_or_generation(self):
        self.accept()
        self.authorize(9, [self.key])
        def lose_reply(directory, args, partial=False):
            reply = self.remote(directory, args, partial)
            if args[:2] == ["node", "run"]:
                raise core.WorkflowError("submitted but response unavailable")
            return reply
        with patch("shortdrama.platform.novel_batch.invoke", side_effect=lose_reply):
            self.cli("dispatch", fail="response unavailable")
        record = self.ledger()["operations"][self.key]
        self.assertEqual((record["phase"], record["reserved_credits"]), ("submitting", "7"))
        self.assertEqual(self.cli("dispatch")["submitted"], [])
        self.assertEqual(self.cli("sync-video-nodes")["quotes"], {})
        self.assertEqual(self.remote.calls.count("node batch"), 1)
        self.assertEqual(self.remote.calls.count("node run"), 1)
