import contextlib
import copy
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from shortdrama.orchestration import pipeline as pipe
from shortdrama.core import production as media
from shortdrama.core import workflow as core


class Canvas:
    """In-memory responses using the node-list and resource-upload CLI envelopes."""
    def __init__(self):
        self.resources = {}
        self.nodes = {}
        self.calls = []
        self.processing = False
        self.lose_create = False
        self.wrong_space = False
        self.lose_video_batch = False
        self.price = 7
        self.video_calls = []

    def __call__(self, directory, args, partial=False):
        command = " ".join(args[:2])
        self.calls.append(command)
        def option(name):
            return args[args.index(name) + 1]
        canvas = option("--project-id") if "--project-id" in args else None
        team = option("--team-id") if "--team-id" in args else "0"
        if command == "model describe":
            data = dict(type="video", modelId=args[2], resolutions=["720p"], ratios=["9:16"],
                        durations=dict(min=1, max=30), usages=["firstFrame", "lastFrame", "reference"],
                        referenceLimits=dict(total=20, image=10))
        elif command == "node list":
            canvas = canvas or "123"
            assert "--node-id" not in args
            keys = [args[i+1] for i, flag in enumerate(args) if flag == "--key"]
            rows = [copy.deepcopy(row) for k,row in self.nodes.items() if (not keys or k in keys)
                    and ("--type" not in args or row["type"] == option("--type"))]
            data = {"items": rows, "total": len(rows), "nextCursor": None}
        elif command == "node batch":
            nodes = core.read_json(Path(option("--input-file")))["nodes"]
            created = []
            for node in nodes:
                key = node["key"]
                assert key not in self.nodes
                node_id = str(100 + len(self.nodes))
                cfg = {k:v for k,v in node.items() if k != "key"}
                if node["type"] == "video":
                    assert set(node) == {"key", "type", "name", "generation"}
                rid = cfg.get("assetId")
                if node["type"] == "role":
                    cfg["appearance"]["assetId"] = cfg.pop("assetId")
                self.nodes[key] = {"key":key, "nodeId":node_id, "type":node["type"], "name":node["name"],
                                   "config":copy.deepcopy(cfg), "status":"ready", "selectedAssetId":rid,
                                   "state":{"status":"ready", "runId":None, "outputs":[], "selectedAssetId":rid}}
                created.append({"key":key,"nodeId":node_id,"type":node["type"],"created":True,"changed":True})
            if self.lose_create:
                self.lose_create = False
                raise core.WorkflowError("simulated lost create response")
            if self.lose_video_batch:
                self.lose_video_batch = False
                raise core.WorkflowError("lost video batch receipt")
            data = {"nodes":created}
        elif command in ("credit estimate", "node run"):
            ids = [args[i+1] for i, flag in enumerate(args) if flag == "--node-id"]
            targets = [r for r in self.nodes.values() if r["nodeId"] in ids]
            self.video_calls.append((command, ids))
            if command == "credit estimate":
                assert self.calls[-2] == "node list"
                data = {"items":[{"nodeId":r["nodeId"], "type":"video","priceStatus":"available",
                                  "modelId":r["config"]["generation"]["modelId"], "estimatedCredits":self.price} for r in targets],
                        "unknownCount":0,"total":self.price*len(ids),"balance":200}
            else:
                data = {"items":[{"nodeId":r["nodeId"],"runId":"run-"+r["nodeId"],"threadId":"thread-"+r["nodeId"]}
                                 for r in targets]}
        elif command == "resource upload":
            assert "--project-id" not in args
            checksum = core.sha256(Path(option("--file")))
            rid = str(int(checksum[:12], 16))
            self.resources[rid] = checksum
            data = {"assetId":rid, "type":"image", "status":"processing" if self.processing else "ready"}
        elif command == "resource get":
            rid = option("--asset-id")
            assert rid in self.resources
            data = {"assetId":rid, "type":"image", "status":"processing" if self.processing else "ready"}
        else:
            raise AssertionError(command)
        ctx = {"command":command, "teamId":"8" if self.wrong_space else team, "projectId":canvas}
        return {"status":"success", "error":None, "context":ctx, "data":dict(data, team_id=team)}


class CanvasFixture(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = {"project_id":"demo","schema_version":"0.2","episode_target_seconds":2,
                        "generator":"jimeng-novel","canvas_project_id":"123","team_id":"0",
                        "generation_authorization":{"approved":False}}
        self.save()
        (self.root/"brief.md").write_text("在窗前认出杯子")
        (self.root/"script.md").write_text("## [1] 窗前\n看见杯沿。\n分镜节拍：1 窗前的杯子\n")
        media.write_json(self.root/"direction.json",{"scenes":[{"scene":1,"purpose":"认出杯子","blocking":"杯在窗下",
                                                               "sound":"静默","handoff":"杯停稳",
                                                               "av_beats":[{"weight":1,"picture":"手松开杯耳",
                                                                            "sound":"静默","dialogue":[]}]}]})
        try:
            ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        for name in ("red","blue"):
            media.execute([ffmpeg,"-v","error","-f","lavfi","-i","color="+name+":s=16x16","-frames:v","1",
                           "-update","1",str(self.root/(name+".png"))])
        self.art = {"assets":[{"id":"茶客@v01","kind":"character","look":"红衣","files":["red.png","blue.png"]},
                              {"id":"窗@v02","kind":"environment","look":"蓝窗","files":["blue.png"]}]}
        media.write_json(self.root/"art.json",self.art)
        self.remote = Canvas()
        mocked = patch("shortdrama.platform.novel_batch.invoke",side_effect=self.remote)
        mocked.start()
        self.addCleanup(mocked.stop)
        self.cli("role-start","--brief","brief.md")
        self.submit("screenwriter","script.md")
        self.submit("director","direction.json")
        self.art_task = self.cli("role-task")["task_id"]

    def save(self):
        media.write_json(self.root/"project.json",self.project)

    def cli(self,*args,fail=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pipe.main(["--project-dir",str(self.root),"--episode","E01",*args])
        if fail:
            self.assertEqual(code,2)
            self.assertIn(fail,err.getvalue())
            return
        self.assertEqual(code,0,err.getvalue())
        return json.loads(out.getvalue())

    def submit(self,role,file,task=None,fail=None):
        token = task or self.cli("role-task")["task_id"]
        return self.cli("role-submit",role,"--task-id",token,"--file",file,"--note","已检查本版",fail=fail)

    def approve_previews(self, fail=None):
        result = None
        for item in self.cli("plan")["items"]:
            if item["status"] not in ("prepare_previs", "previs_review"):
                continue
            job = self.cli("role-task", "--shot", item["shot"])
            self.assertEqual(job["stage"], "previs_review")
            vote = {"shot": item["shot"], "decision": "approve"}
            if job.get("scene_check"):
                vote["scene_note"] = "已对照本镜测试空景和端帧"
            media.write_json(self.root/"previs-vote.json", vote)
            result = self.submit("director", "previs-vote.json", job["task_id"], fail=fail)
        return result

    def camera_sheet(self, receipt):
        shot = core.read_json(media.ROOT/"tests/fixtures/shots.json")["shots"][0]
        asset = receipt["assets"]["茶客@v01"][0]
        rid = asset["resource_id"]
        shot.update(shot_id="E01-S01", revision="v01", asset_ids=["茶客@v01"], planned_edit_seconds=2,
                    references=[{"file":"red.png","novel_resource_id":rid}],
                    video_request={"modelId":"test","prompt":"看见杯沿","duration":4,"resolution":"720p",
                                   "references":[{"usage":"reference","ref":"resource:"+rid}]},
                    schedule={"assets_ready":True,"after":[]})
        return {"project_id":"demo","schema_version":"0.2","episode_id":"E01","shots":[shot],"edit_order":["E01-S01@v01"]}


class CanvasAssetsTests(CanvasFixture):
    def test_accepted_art_round_trips_all_files_and_camera_uses_only_confirmed_versions(self):
        rec = self.submit("art-director","art.json",self.art_task)
        self.assertEqual(rec["canvas_sync"]["status"], "verified")
        job = self.cli("role-task")
        self.assertEqual(job["role"], "cinematographer")
        receipt = core.read_json(Path(job["canvas_receipt"]))
        self.assertEqual(job["canvas_assets"],receipt)
        self.assertEqual((receipt["project_id"],receipt["team_id"],receipt["art_id"]),("123","0",rec["id"]))
        files = [ref for group in receipt["assets"].values() for ref in group]
        self.assertEqual([r["type"] for r in files],["role","image","scene"])
        for ref in files:
            self.assertEqual(ref["sha256"], self.remote.resources[ref["readback"]["selected_resource_id"]])
            self.assertEqual(ref["node_id"],self.remote.nodes[ref["key"]]["nodeId"])
        self.assertEqual(core.sha256(Path(job["canvas_receipt"])),rec["canvas_sync"]["sha256"])
        self.assertEqual(self.remote.calls.count("resource upload"), 2)
        sheet = self.camera_sheet(receipt)
        bad = copy.deepcopy(sheet)
        bad["shots"][0]["references"][0]["novel_resource_id"] = "9999999"
        media.write_json(self.root/"camera.json",bad)
        self.submit("cinematographer","camera.json",fail="verified canvas version")
        media.write_json(self.root/"camera.json",sheet)
        self.submit("cinematographer","camera.json")
        self.assertEqual(self.cli("plan")["ready"], [])
        self.approve_previews()
        self.assertEqual(self.cli("plan")["ready"],["E01-S01@v01"])
        self.assertEqual(core.load_state(self.root,self.project)["operations"],{})

    def test_processing_restart_and_lost_creation_reply_never_release_partial_set(self):
        self.remote.processing = True
        rec = self.submit("art-director","art.json")
        self.assertEqual(rec["canvas_sync"]["status"],"pending")
        self.assertEqual(self.cli("role-task")["stage"],"asset_sync")
        self.assertEqual(self.cli("advance")["next_action"],"poll")
        self.assertEqual(self.remote.calls.count("node batch"),0)
        self.remote.processing = False
        self.remote.lose_create = True
        self.cli("advance",fail="lost create response")
        self.assertEqual(self.cli("role-task")["stage"],"asset_sync")
        self.submit("cinematographer","art.json",task="premature",fail="out of order")
        self.assertFalse(core.episode_path(self.root,"E01").exists())
        resumed = self.cli("advance")["role_task"]
        self.assertEqual(resumed["role"],"cinematographer")
        writes = self.remote.calls.count("node batch")
        self.assertEqual(writes,1)
        self.submit("art-director","art.json",self.art_task)
        self.cli("sync-assets")
        self.assertEqual(self.remote.calls.count("node batch"),writes)
        self.assertEqual(self.cli("role-task")["task_id"],resumed["task_id"])

    def test_remote_conflict_preserves_card_and_prevents_camera(self):
        self.submit("art-director","art.json")
        job = self.cli("role-task")
        row = next(iter(self.remote.nodes.values()))
        row["state"]["selectedAssetId"] = "999"
        self.cli("sync-assets",fail="selected resource conflict")
        self.assertEqual(self.remote.calls.count("node batch"),1)
        self.assertEqual(row["state"]["selectedAssetId"],"999")
        self.assertEqual(self.cli("role-task")["stage"],"asset_sync")
        self.submit("cinematographer","art.json",task=job["task_id"],fail="out of order")
        self.assertTrue(Path(job["canvas_receipt"]).exists())

    def test_modified_art_requires_reapproval_and_new_version(self):
        self.submit("art-director","art.json")
        (self.root/"red.png").write_bytes((self.root/"blue.png").read_bytes())
        self.assertEqual(self.cli("role-task")["role"],"art-director")
        self.submit("art-director","art.json",fail="use a new version")
        self.art["assets"][0]["id"]="茶客@v02"
        media.write_json(self.root/"art.json",self.art)
        self.submit("art-director","art.json")
        self.assertEqual(len(self.remote.nodes),5)
        self.assertEqual(set(self.cli("role-task")["canvas_assets"]["assets"]),{"茶客@v02","窗@v02"})

    def test_bound_directory_discovers_space_and_mismatches_block_writes(self):
        self.project.pop("canvas_project_id")
        self.project.pop("team_id")
        self.save()
        (self.root/".jimeng").mkdir()
        media.write_json(self.root/".jimeng/config.json",{"projectId":"123"})
        self.remote.wrong_space=True
        self.submit("art-director","art.json",fail="another space")
        self.assertEqual(self.remote.calls.count("resource upload"),0)
        self.remote.wrong_space=False
        # No mutation was performed. Explicitly select the verified space for the retry.
        self.project["team_id"]="0"
        self.save()
        self.assertEqual(self.cli("advance")["role_task"]["canvas_assets"]["team_id"],"0")

    def test_external_edit_during_camera_work_is_observed_before_sheet_install(self):
        self.submit("art-director", "art.json")
        job = self.cli("role-task")
        sheet = self.camera_sheet(job["canvas_assets"])
        media.write_json(self.root/"camera.json", sheet)
        key = job["canvas_assets"]["assets"]["茶客@v01"][0]["key"]
        self.remote.nodes[key]["config"]["appearance"]["assetId"] = "222"
        self.submit("cinematographer", "camera.json", job["task_id"], fail="Camera handoff paused")
        self.assertFalse(core.episode_path(self.root, "E01").exists())
        self.assertEqual(self.cli("role-task")["stage"], "asset_sync")
        art = self.cli("sync-assets", "--revise", "旧卡保持现状，重审后登记新版本")
        self.assertEqual(art["role"], "art-director")
        self.assertIn("conflict", art["rework"]["issue"])

    def test_missing_canvas_fails_closed_but_empty_or_offline_art_needs_no_network(self):
        self.project.pop("canvas_project_id")
        self.save()
        self.submit("art-director", "art.json", fail="bind the project first")
        self.assertEqual(self.cli("role-task")["stage"], "asset_sync")
        self.assertEqual(self.remote.calls, [])
        media.write_json(self.root/"art.json", {"assets":[], "no_assets_reason":"纯文字画面"})
        rec = self.submit("art-director", "art.json")
        self.assertEqual(rec["canvas_sync"]["status"], "not_required")
        self.assertEqual(self.cli("role-task")["role"], "cinematographer")
        media.write_json(self.root/"art.json", self.art)
        self.project["asset_sync"] = "local"
        self.save()
        rec = self.submit("art-director", "art.json")
        self.assertEqual(rec["canvas_sync"]["status"], "not_required")
        self.assertNotIn("canvas_assets", self.cli("role-task"))
        self.assertEqual(self.remote.calls, [])

    def test_existing_versioned_card_reused_without_overwriting_its_web_config(self):
        aid = "杯@v03"
        key = "cast/杯.造型-v03"
        rid = str(int(core.sha256(self.root/"red.png")[:12], 16))
        self.remote.nodes[key] = {"key":key, "nodeId":"731", "type":"image", "name":"已审杯子 v03",
                                  "config":{"type":"image","name":"已审杯子 v03","assetId":rid},
                                  "status":"ready","selectedAssetId":rid,"state":{"status":"ready","selectedAssetId":rid}}
        before = copy.deepcopy(self.remote.nodes)
        data = {"assets":[{"id":aid,"kind":"prop","look":"红色","files":["red.png"],"canvas_keys":[key]}]}
        media.write_json(self.root/"art.json",data)
        self.submit("art-director","art.json")
        file = self.cli("role-task")["canvas_assets"]["assets"][aid][0]
        self.assertEqual((file["node_id"],file["resource_id"]),("731",rid))
        self.assertEqual(self.remote.nodes,before)
        self.assertNotIn("node batch",self.remote.calls)

    def test_replacing_binding_invalidates_old_camera_handoff_before_any_write(self):
        self.submit("art-director","art.json")
        job = self.cli("role-task")
        self.project["canvas_project_id"] = "456"
        self.save()
        self.assertEqual(self.cli("role-task")["stage"], "asset_sync")
        self.submit("cinematographer", "art.json", job["task_id"], fail="out of order")
        self.assertEqual(self.remote.calls.count("node batch"),1)

    def test_automatic_director_hands_camera_the_verified_mapping(self):
        seen = []
        def worker(directory, packet):
            seen.append(packet["role"])
            if packet["role"] == "art-director":
                return {"status":"ready", "content":json.dumps(self.art,ensure_ascii=False), "note":"已审定稿"}
            self.assertEqual(packet["role"], "cinematographer")
            self.assertEqual(len(packet["canvas_assets"]["assets"]), 2)
            self.assertTrue(Path(packet["canvas_receipt"]).is_file())
            return {"status":"blocked", "content":"", "note":"已收到同步资产，等待机位决定"}
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=worker):
            self.assertEqual(self.cli("advance","--run-roles")["next_action"], "role_blocked")
        self.assertEqual(seen, ["art-director","cinematographer"])

    def test_across_episodes_reuses_canvas_versions_but_verifies_the_next_handoff(self):
        self.submit("art-director", "art.json")
        first = self.cli("role-task")["canvas_assets"]
        self.cli("--episode","E02","role-start","--brief","brief.md")
        counts = (self.remote.calls.count("node batch"), self.remote.calls.count("resource upload"))
        for role, file in (("screenwriter","script.md"),("director","direction.json"),("art-director","art.json")):
            task = self.cli("--episode","E02","role-task")
            self.cli("--episode","E02","role-submit",role,"--file",file,"--task-id",task["task_id"],"--note","第二集复用")
        second = self.cli("--episode","E02","advance")["role_task"]["canvas_assets"]
        self.assertEqual(first["assets"], second["assets"])
        self.assertNotEqual(first["art_id"], second["art_id"])
        self.assertEqual((self.remote.calls.count("node batch"), self.remote.calls.count("resource upload")),counts)


if __name__ == "__main__":
    unittest.main()
