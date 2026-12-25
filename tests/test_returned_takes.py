import copy
import json
from pathlib import Path
import shutil
import subprocess
from threading import Event
from unittest.mock import patch

from shortdrama.core import production as media
from shortdrama.orchestration import pipeline as pipe
from shortdrama.core import workflow as core
from tests.test_canvas_assets import CanvasFixture


class ReturnedTakeTests(CanvasFixture):
    def setUp(self):
        super().setUp()
        self.submit("art-director", "art.json")
        self.sheet = self.camera_sheet(self.cli("role-task")["canvas_assets"])
        base = self.sheet["shots"][0]
        self.shots = {}
        for name in ("A", "B", "C", "D", "E"):
            shot = dict(copy.deepcopy(base), shot_id=name)
            if name in ("C", "D"):
                parent = "A" if name == "C" else "B"
                shot["references"] = []
                shot["video_request"]["references"] = []
                shot["schedule"]["after"] = [{"kind":"frame", "shot":parent+"@v01", "check":"从实际剪点接续"}]
            self.shots[name] = shot
        self.sheet.update(shots=list(self.shots.values()), edit_order=[k+"@v01" for k in self.shots],
                          timing_note="测试五镜接续")
        media.write_json(self.root/"camera.json", self.sheet)
        self.submit("cinematographer", "camera.json")
        self.approve_previews()
        self.project.update(max_in_flight=2, generation_authorization={
            "approved":True, "approval_ref":"offline fixture", "scope":self.sheet["edit_order"], "credit_cap":40})
        self.save()
        self.clip = self.root/"original.mp4"
        media.execute([media.tool("ffmpeg"), "-v","error","-f","lavfi","-i",
                       "color=black:s=64x96:r=24:d=1,drawbox=color=lime:t=fill:enable='eq(n,8)'",
                       "-f","lavfi","-i","sine=frequency=650:duration=1","-c:v","libx264","-c:a","aac",str(self.clip)])
        self.results = []
        self.finish_e = False
        self.change_run = False
        self.bad_media = False
        self.unsettled = False
        self.bill_queries = 0
        mock = patch("shortdrama.platform.novel_batch.invoke", side_effect=self.platform)
        mock.start()
        self.addCleanup(mock.stop)

    def ledger(self):
        return core.load_state(self.root, self.project)

    def authorize(self, cap, keys):
        self.project["generation_authorization"].update(credit_cap=cap, scope=keys)
        self.save()

    def platform(self, directory, args, partial=False):
        def option(name):
            return args[args.index(name)+1]
        command = " ".join(args[:2])
        if args[0] == "query-result":
            self.assertIn("--no-canvas", args)
            self.assertNotIn("--out", args)
            self.bill_queries += 1
            return {"context":{"command":"query-result","teamId":"0","projectId":None},"status":"success",
                    "data":{"run_id":option("--run-id"),"thread_id":option("--thread-id"),
                            "nodeId":option("--run-id").split("-")[-1],"projectId":"123","status":"succeeded",
                            "credits":{"deducted":7,"returned":0,"settlementStatus":4}}}
        if command != "node result":
            response = self.remote(directory, args, partial)
            if command == "node run":
                for item in response["data"]["items"]:
                    node = next(n for n in self.remote.nodes.values() if n["nodeId"] == item["nodeId"])
                    node["state"].update(status="running",runId=item["runId"],threadId=item["threadId"])
            return response
        node = next(n for n in self.remote.nodes.values() if n["nodeId"] == option("--node-id"))
        key = node["name"]
        row = {"nodeId":node["nodeId"], "key":node["key"], "type":"video",
               "runId":node["state"]["runId"], "threadId":node["state"]["threadId"]}
        if key == "E@v01" and not self.finish_e:
            row["status"] = "running"
        else:
            dst = Path(option("--out"))/"take.mp4"
            self.results.append(key)
            if self.bad_media:
                dst.write_bytes(b"incomplete download")
            else:
                shutil.copyfile(self.clip, dst)
            if self.change_run:
                row["runId"] = "different"
            row.update(status="succeeded", assetIds=["asset-"+node["nodeId"]], localPath=str(dst),
                       credits={"deducted":7, "returned":0, "settlementStatus":1 if self.unsettled else 4})
        return self.remote_envelope(row)

    @staticmethod
    def remote_envelope(row):
        return {"context":{"command":"node result","teamId":"0","projectId":"123"},
                "status":"success","data":{"items":[row],"team_id":"0"}}

    def repair_sheet(self):
        sheet = copy.deepcopy(self.sheet)
        sheet["shots"].append(dict(copy.deepcopy(self.shots["A"]),revision="v02"))
        c = next(s for s in sheet["shots"] if s["shot_id"] == "C")
        c["schedule"]["after"][0]["shot"] = "A@v02"
        sheet["edit_order"][0] = "A@v02"
        return sheet

    def test_download_review_release_and_targeted_rework_in_one_watch(self):
        seen = []
        def director(directory, packet):
            seen.append(packet["stage"])
            if packet["stage"] == "shot_rework":
                fix = packet["rework"]
                self.assertEqual(fix["affected_shots"], ["A@v01","C@v01"])
                finding = fix["findings"][0]
                self.assertEqual((finding["location"], finding["source_frames"]), ("A@v01",[4,10]))
                self.assertEqual(finding["sha256"],core.sha256(self.clip))
                self.assertTrue(Path(finding["file"]).is_file())
                self.assertIn("E@v01", self.ledger()["operations"])
                self.finish_e = True
                data = self.repair_sheet()
            elif packet["stage"] == "previs_review":
                data = {"shot":packet["shot"], "decision":"approve"}
            elif packet["stage"] == "shot_review":
                candidate = packet["candidates"][0]
                key = candidate["shot"]
                self.assertTrue(Path(candidate["file"]).is_file())
                self.assertEqual(candidate["sha256"],core.sha256(self.clip))
                self.assertEqual(candidate["video_frames"],24)
                audit = candidate["visual_audit"]
                self.assertEqual(audit["video_sha256"], candidate["sha256"])
                self.assertEqual(audit["status"], "review")
                self.assertIn("jump", [issue["code"] for issue in audit["findings"]])
                self.assertEqual(core.sha256(Path(audit["report"]["file"])), audit["report"]["sha256"])
                self.assertTrue(candidate["generation_id"].startswith("run-"))
                data = ({"shot":key,"decision":"revise","start_frame":4,"end_frame":10} if key == "A@v01"
                        else {"shot":key,"decision":"approve","start_frame":2,"end_frame":9})
            else:
                self.fail("Unexpected work: " + repr(packet["stage"]))
            return {"status":"ready","content":json.dumps(data),"note":"受控审片回执"}
        with patch("shortdrama.orchestration.role_flow.run_codex",side_effect=director), patch("shortdrama.orchestration.pipeline.time.sleep") as sleep:
            def bounded_wait(_):
                self.assertLess(sleep.call_count, 8, "watch failed to progress")
            sleep.side_effect = bounded_wait
            result = self.cli("advance","--watch","--run-roles","--poll-seconds","1")
        self.assertEqual(result["next_action"],"authorize_ready")
        self.assertEqual(result["awaiting_authorization"],["A@v02"])
        st = self.ledger()
        self.assertCountEqual(self.results, ["A@v01","B@v01","D@v01","E@v01"])
        self.assertNotIn("tail",st["reviews"]["A@v01"])
        self.assertNotIn("A",st["selected"])
        self.assertNotIn("C@v01",st["operations"])
        good = st["reviews"]["B@v01"]
        binding = st["operations"]["D@v01"]["video_node"]["bindings"]["references"][0]
        self.assertEqual((binding["usage"],binding["sha256"]),("firstFrame",good["tail_sha256"]))
        pixel = subprocess.check_output([media.tool("ffmpeg"),"-v","error","-i",good["tail"],"-vf","scale=1:1,format=rgb24",
                                         "-frames:v","1","-f","rawvideo","-"])
        self.assertGreater(pixel[1],200)  # Only decoded frame 8 is green; the source ends at frame 23.
        self.assertEqual(len(set(r["generation_id"] for r in st["operations"].values())),4)
        self.assertEqual(seen.count("shot_review"),4)
        self.assertEqual(seen.count("shot_rework"),1)
        self.assertEqual(self.cli("plan")["ready"],["A@v02"])

    def test_download_error_or_wrong_run_never_reaches_review_or_resubmits(self):
        self.project["generation_authorization"]["scope"]=["A@v01"]
        self.save()
        self.cli("dispatch")
        self.change_run = True
        st=self.ledger()
        self.assertTrue(pipe.recover(self.root,self.project,st)["errors"])
        self.assertNotIn("file", self.ledger()["operations"]["A@v01"])
        self.change_run = False
        self.bad_media = True
        self.assertTrue(pipe.recover(self.root,self.project,st)["errors"])
        self.assertNotIn("file", self.ledger()["operations"]["A@v01"])
        self.bad_media = False
        self.assertEqual(self.cli("advance")["role_task"]["candidates"][0]["shot"],"A@v01")
        self.assertEqual(self.remote.calls.count("node run"),1)

    def test_pending_settlement_keeps_original_media_and_review_available(self):
        self.project["generation_authorization"]["scope"]=["A@v01"]
        self.save()
        self.cli("dispatch")
        self.unsettled = True
        first = self.cli("advance")["role_task"]["candidates"][0]
        self.assertTrue(self.ledger()["operations"]["A@v01"]["settlement_pending"])
        second = self.cli("advance")["role_task"]["candidates"][0]
        self.assertEqual(first,second)
        self.assertEqual(self.results,["A@v01"])
        self.assertEqual(self.bill_queries,1)
        self.assertFalse(self.ledger()["operations"]["A@v01"]["settlement_pending"])

    def test_rework_cannot_edit_an_independent_unsubmitted_shot(self):
        self.authorize(7, ["A@v01"])
        self.cli("advance")
        self.assertEqual(self.cli("advance")["next_action"], "review_shots")
        self.cli("review","--shot","A@v01","--decision","revise","--start-frame","2","--end-frame","12","--note","需修杯沿")
        sheet = self.repair_sheet()
        sheet["shots"][1]["action"] = "改无关镜头"
        media.write_json(self.root/"repair.json",sheet)
        job = self.cli("advance")["role_task"]
        self.assertEqual(job["rework"]["affected_shots"],["A@v01","C@v01"])
        self.cli("role-submit","cinematographer","--task-id",job["task_id"],"--file","repair.json","--note","test",
                 fail="independent shot")
        self.assertEqual(core.read_json(self.root/"shots/E01.json"),self.sheet)
        self.assertEqual(set(self.ledger()["operations"]), {"A@v01"})
        receipt = self.ledger()["video_nodes"]["B@v01"]["receipt_sha256"]
        media.write_json(self.root/"repair.json", self.repair_sheet())
        self.cli("role-submit","cinematographer","--task-id",job["task_id"],"--file","repair.json","--note","仅修改退回镜头及接续引用")
        self.assertEqual(self.ledger()["video_nodes"]["B@v01"]["receipt_sha256"], receipt)

    def test_slow_blocked_shot_rework_does_not_stop_downloads_or_other_reviews(self):
        self.authorize(40, ["A@v01","B@v01","D@v01","E@v01"])
        got_e = Event()
        original = self.platform
        def platform(directory,args,partial=False):
            result = original(directory,args,partial)
            if args[:2] == ["node","result"] and self.finish_e and result["data"]["items"][0]["key"].endswith("/E@v01"):
                got_e.set()
            return result
        def director(directory, packet):
            if packet["stage"] == "shot_review":
                key = packet["candidates"][0]["shot"]
                verdict = "revise" if key == "A@v01" else "approve"
                return {"status":"ready","note":"fixture","content":json.dumps(
                    {"shot":key,"decision":verdict,"start_frame":0,"end_frame":9})}
            if packet["stage"] == "previs_review":
                return {"status":"ready","note":"已核实实片接点","content":json.dumps(
                    {"shot":packet["shot"],"decision":"approve"})}
            self.assertEqual(packet["stage"],"shot_rework")
            self.finish_e = True
            self.assertTrue(got_e.wait(15), "independent download stalled while the director handled rework")
            return {"status":"blocked","content":"","note":"需补 A 镜的参考图"}
        with patch("shortdrama.platform.novel_batch.invoke",side_effect=platform), patch("shortdrama.orchestration.role_flow.run_codex",side_effect=director):
            result = self.cli("advance","--watch","--run-roles","--poll-seconds","1")
        self.assertEqual(result["next_action"], "role_blocked")
        self.assertEqual(result["note"], "需补 A 镜的参考图")
        self.assertEqual(set(self.ledger()["selected"]), {"B","D","E"})
        self.assertEqual(self.cli("role-task")["blocked"]["note"],result["note"])

    def test_more_than_six_distinct_takes_are_reviewed_in_one_watch(self):
        self.cli("sync-video-nodes", "--revise", "七个独立镜头连续审片")
        extra = [dict(copy.deepcopy(self.shots["B"]), shot_id="S"+str(i), audio={}, subtitle="")
                 for i in range(7)]
        sheet = copy.deepcopy(self.sheet)
        sheet["shots"].extend(extra)
        sheet["edit_order"] = [core.shot_key(s) for s in extra]
        media.write_json(self.root / "more.json", sheet)
        self.submit("cinematographer", "more.json")
        self.approve_previews()
        self.authorize(49, sheet["edit_order"])
        reviewed = []
        def director(directory, packet):
            if packet["role"] == "film-editor":
                return {"status":"blocked","content":"","note":"整集实片已到剪辑交接"}
            self.assertEqual(packet["stage"], "shot_review")
            key = packet["candidates"][0]["shot"]
            self.assertNotIn(key, reviewed)
            reviewed.append(key)
            return {"status":"ready","note":"fixture","content":json.dumps(
                {"shot":key,"decision":"approve","start_frame":0,"end_frame":9})}
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=director), patch("shortdrama.orchestration.pipeline.time.sleep"):
            result = self.cli("advance","--watch","--run-roles","--size","64x96","--poll-seconds","1")
        self.assertCountEqual(reviewed, sheet["edit_order"])
        self.assertEqual((result["next_action"], result["role"]), ("role_blocked","film-editor"))

    def test_new_candidate_arriving_during_review_does_not_invalidate_the_first_take(self):
        self.authorize(7, ["A@v01"])
        self.cli("dispatch")
        self.assertEqual(self.cli("advance")["role_task"]["candidates"][0]["shot"], "A@v01")
        def reviewer(directory, packet):
            with core.project_lock(directory):
                state = self.ledger()
                media.import_media(directory, self.sheet, state, self.shots["B"], self.clip, "video", "second candidate")
            return {"status":"ready","note":"单镜回放","content":json.dumps(
                {"shot":"A@v01","decision":"approve","start_frame":2,"end_frame":9})}
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=reviewer):
            result = self.cli("role-run")
        self.assertEqual(result["record"]["shot"], "A@v01")
        self.assertEqual([c["shot"] for c in self.cli("role-task")["candidates"]], ["B@v01"])
