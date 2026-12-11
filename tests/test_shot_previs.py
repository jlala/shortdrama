import copy
import json
from pathlib import Path
from unittest.mock import patch

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from tests.test_canvas_assets import CanvasFixture


class ShotPrevisTests(CanvasFixture):
    def setUp(self):
        super().setUp()
        self.submit("art-director", "art.json")
        self.remote.calls.clear()
        self.sheet = self.camera_sheet(self.cli("role-task")["canvas_assets"])
        self.base = self.sheet["shots"][0]

    def camera(self, keys, after=None):
        shots = []
        for key in keys:
            shot = dict(copy.deepcopy(self.base), shot_id=key)
            if after and key in after:
                shot["schedule"]["after"] = [{"shot": after[key]+"@v01", "kind":"state","check":"等前镜落点"}]
            shots.append(shot)
        self.sheet.update(shots=shots, edit_order=[core.shot_key(s) for s in shots], timing_note="测试不同分组")
        media.write_json(self.root/"camera.json", self.sheet)
        return self.submit("cinematographer", "camera.json")

    def deliver(self, job, data, reason="逐格核对位置和选定端帧", fail=None):
        doc = dict(data, shot=job["shot"])
        media.write_json(self.root/"handoff.json", doc)
        return self.cli("role-submit", job["role"], "--task-id", job["task_id"],
                        "--file", "handoff.json", "--note", reason, fail=fail)

    def test_independent_quote_while_motion_returns_and_restarts(self):
        rec = self.camera(["A","C","B"], {"C":"A"})
        self.assertEqual(rec["previs_boards"][0]["shots"], ["A@v01","C@v01","B@v01"])
        self.assertEqual(rec["previs_boards"][0]["capacity"], 9)
        self.assertEqual(self.cli("sync-video-nodes")["quotes"], {})
        self.assertEqual(self.cli("dispatch")["submitted"], [])
        self.assertNotIn("node batch", self.remote.calls)
        a = self.cli("role-task")
        self.assertEqual((a["stage"], a["shot"], a["material"]["cell"]), ("previs_review","A@v01",1))
        self.deliver(a, {"decision":"revise", "motion_check":"看三个位置"}, "遮挡时杯子轨迹不清，补三个姿态")
        b = self.cli("advance")["role_task"]
        self.assertEqual(b["shot"], "B@v01")
        self.deliver(b, {"decision":"approve"})
        repair = self.cli("advance")["role_task"]
        self.assertEqual((repair["role"],repair["shot"]), ("cinematographer","A@v01"))
        self.assertIn("遮挡", repair["feedback"])
        self.assertEqual(self.cli("plan")["ready"], ["B@v01"])
        self.assertEqual(self.remote.calls.count("credit estimate"), 1)
        self.assertEqual(self.cli("advance")["role_task"]["task_id"], repair["task_id"])
        sketches = [[{"label":"cup", "x":x, "y":0.4}] for x in (0.2, 0.4, 0.8)]
        self.deliver(repair, {"still":"blue.png"}, fail="起势")
        self.deliver(repair, {"sketches": sketches})
        a2 = self.cli("role-task")
        board = a2["motion_board"]
        self.assertTrue(Path(board["image"]["file"]).is_file())
        self.assertEqual([c["label"] for c in board["cells"] if c["label"].startswith("pose")],
                         ["pose 1", "pose 2", "pose 3"])
        self.assertNotEqual(a2["task_id"], a["task_id"])
        movie = media.inspect_media(a2["material"]["motion"]["file"], decode=True,count_frames=True)
        self.assertEqual(movie["video_codec"],"gif")
        self.assertAlmostEqual(movie["duration"],2,delta=.15)
        self.assertEqual(self.cli("plan")["ready"], ["B@v01"])
        self.deliver(a, {"decision":"approve"}, fail="stale")
        self.deliver(a2, {"decision":"approve"})
        state = core.load_state(self.root,self.project)
        report = core.read_json(Path(state["video_nodes"]["A@v01"]["receipt"]))["shots"]["A@v01"]
        self.assertEqual(core.sha256(Path(report["previs_receipt"]["file"])),report["previs_receipt"]["sha256"])
        self.assertEqual(set(self.cli("plan")["ready"]), {"A@v01","B@v01"})
        self.assertNotIn("C@v01", state["video_nodes"])
        self.assertNotIn("node run", self.remote.calls)

    def test_changed_preview_or_endpoint_invalidates_only_current_evidence(self):
        still = self.root/"preview.png"
        still.write_bytes((self.root/"red.png").read_bytes())
        self.base.update(previs={"still":still.name}, asset_ids=["茶客@v01"],
                         references=[{"file":"red.png","usage":"firstFrame"},{"file":"blue.png","usage":"lastFrame"}])
        self.base["video_request"]["references"] = []
        self.camera(["A"])
        prior = self.cli("role-task")
        self.assertEqual([r["usage"] for r in prior["material"]["view"]["endpoints"]], ["firstFrame","lastFrame"])
        self.deliver(prior, {"decision":"approve"})
        still.write_bytes((self.root/"blue.png").read_bytes())
        self.assertEqual(self.cli("sync-video-nodes")["quotes"],{})
        self.assertEqual(self.cli("dispatch")["submitted"],[])
        fresh = self.cli("role-task")
        self.assertNotEqual(fresh["task_id"],prior["task_id"])
        self.assertEqual(self.remote.calls.count("credit estimate"),1)
        self.deliver(fresh, {"decision":"approve"})
        self.assertEqual(self.remote.calls.count("node batch"),1)
        self.assertEqual(self.remote.calls.count("credit estimate"),2)

    def test_revise_design_targets_camera_and_requires_new_version(self):
        self.camera(["A","B","C"],{"C":"A"})
        self.deliver(self.cli("role-task"), {"decision":"revise", "revise_shot":True})
        self.approve_previews()
        rework = self.cli("role-task")
        self.assertEqual(rework["stage"],"shot_rework")
        self.assertEqual(rework["rework"]["affected_shots"],["A@v01","C@v01"])
        old = core.load_state(self.root,self.project)["video_nodes"]["B@v01"]["receipt"]
        revised = copy.deepcopy(self.sheet)
        revised["shots"].append(dict(revised["shots"][0],revision="v02",action="停在杯沿前"))
        revised["edit_order"][0]="A@v02"
        revised["shots"][2]["schedule"]["after"][0]["shot"]="A@v02"
        media.write_json(self.root/"revised.json",revised)
        self.submit("cinematographer","revised.json",rework["task_id"])
        self.assertEqual(self.cli("role-task")["shot"],"A@v02")
        self.assertEqual(core.load_state(self.root,self.project)["video_nodes"]["B@v01"]["receipt"], old)

    def test_eighteen_cells_and_automatic_role_loop_skips_one_blocker(self):
        keys = ["S%02d" % n for n in range(10)]
        rec = self.camera(keys)
        board = rec["previs_boards"][0]
        info = media.inspect_media(board["file"],"image",decode=True)
        self.assertEqual((board["capacity"],info["width"],info["height"]),(18,1110,972))
        seen = []
        def worker(directory, job):
            seen.append(job["shot"])
            if job["shot"]=="S00@v01":
                return {"status":"blocked","content":"","note":"需核对遮挡"}
            return {"status":"ready","content":json.dumps({"shot":job["shot"],"decision":"approve"}),"note":"已看本格"}
        with patch("shortdrama.orchestration.role_flow.run_codex",side_effect=worker):
            result=self.cli("advance","--run-roles")
        self.assertEqual(seen,[k+"@v01" for k in keys])
        self.assertEqual(len(result["plan"]["ready"]),9)
        self.assertNotIn("node run",self.remote.calls)

    def test_changed_files_during_paid_requote_stop_before_reservation(self):
        still = self.root/"check.png"
        still.write_bytes((self.root/"red.png").read_bytes())
        self.base["previs"] = {"still":still.name}
        self.camera(["A"])
        self.approve_previews()
        self.project["generation_authorization"] = {"approved":True,"approval_ref":"fixture",
                                                     "scope":["A@v01"],"credit_cap":7}
        self.save()
        def change(directory,args,partial=False):
            response = self.remote(directory,args,partial)
            if args[:2] == ["credit","estimate"]:
                still.write_bytes((self.root/"blue.png").read_bytes())
            return response
        with patch("shortdrama.platform.novel_batch.invoke",side_effect=change):
            self.cli("dispatch",fail="removed or changed")
        self.assertNotIn("node run",self.remote.calls)
        self.assertEqual(core.load_state(self.root,self.project)["operations"],{})

    def test_frozen_endpoint_returns_only_its_chain_for_a_new_version(self):
        start = self.root/"formal.png"
        start.write_bytes((self.root/"red.png").read_bytes())
        self.base.update(asset_ids=["茶客@v01"], references=[{"file":start.name,"usage":"firstFrame"}])
        self.base["video_request"]["references"] = []
        self.camera(["A","B","C"],{"C":"A"})
        # Give the independent shot a different formal file before the first approval.
        sheet = copy.deepcopy(self.sheet)
        sheet["shots"][1]["references"] = [{"file":"red.png","usage":"firstFrame"}]
        self.cli("sync-video-nodes","--revise","独立镜使用自己的正式帧")
        media.write_json(self.root/"independent.json",sheet)
        self.submit("cinematographer","independent.json")
        self.approve_previews()
        start.write_bytes((self.root/"blue.png").read_bytes())
        job = self.cli("advance")["role_task"]
        self.assertEqual(job["stage"],"shot_rework")
        self.assertEqual(job["rework"]["affected_shots"],["A@v01","C@v01"])
        self.assertEqual(self.cli("plan")["ready"],["B@v01"])
        self.assertEqual(self.remote.calls.count("credit estimate"),2)
