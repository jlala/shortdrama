import copy
import tempfile
import unittest
from pathlib import Path

from shortdrama.core import workflow as core
from shortdrama.core import production as media
from shortdrama.orchestration import pipeline
from shortdrama.orchestration import episode_handoff as handoffs
from shortdrama.orchestration import role_flow as roles


class CrossEpisodeTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = core.read_json(media.ROOT/"tests/fixtures/project.json")
        self.project["episode_target_seconds"] = 2
        media.write_json(self.root/"project.json",self.project)
        self.state = core.load_state(self.root,self.project)
        try:
            self.ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))

    def pin(self, version, color):
        video = self.root/"current.mp4" # The export path itself can be reused.
        media.execute([self.ffmpeg,"-v","error","-y","-f","lavfi","-i",f"color={color}:s=64x96:r=24:d=1",
                       "-c:v","libx264",str(video)])
        return pipeline.final_record(self.root,self.state,"E0005",version,video,"approved")

    def sheet(self, pinned):
        base = core.read_json(media.ROOT/"tests/fixtures/shots.json")["shots"][0]
        shots = []
        for name in ("A","B","C","D","I"):
            shot = dict(copy.deepcopy(base), shot_id=name, references=[],video_request={
                "mode":"m2v","model":"test","prompt":"test","duration":2,"ratio":"9:16","resolution":"720p"})
            shot["schedule"] = {"assets_ready":True, "after":[]}
            if name in ("A","B"):
                shot["schedule"]["from_final"]={"episode":"E0005","version":"v01","kind":"state" if name=="A" else "frame","check":"核对门口"}
            if name=="B":
                shot["references"]=[{"file":pinned["tail"], "usage":"firstFrame"}]
            if name=="C":
                shot["schedule"]["after"]=[{"shot":"A@v01","kind":"state","check":"拿杯"}]
            if name=="D":
                shot["schedule"]["after"]=[{"shot":"C@v01","kind":"state","check":"放杯"}]
            shots.append(shot)
        keys=[core.shot_key(s) for s in shots]
        shots.append(dict(copy.deepcopy(shots[0]),shot_id="unused"))
        return {"schema_version":"0.2","project_id":self.project["project_id"],"episode_id":"E0006","shots":shots,"edit_order":keys}

    def test_repin_marks_only_current_direct_and_transitive_shots_and_preserves_writer(self):
        old=self.pin("v01","red")
        (self.root/"brief.md").write_text("接前集")
        roles.start(self.root,self.project,self.state,"E0006","brief.md")
        writer=roles.task(self.root,self.project,self.state,"E0006")
        (self.root/"script.md").write_text("## [1] 开门\n分镜节拍：1 开门\n")
        roles.submit(self.root,self.project,self.state,"E0006","screenwriter",writer["task_id"],"script.md","核过上集",pipeline.build_plan)
        director=roles.task(self.root,self.project,self.state,"E0006")
        sheet=self.sheet(old)
        path=core.episode_path(self.root,"E0006")
        path.parent.mkdir(exist_ok=True)
        media.write_json(path,sheet)
        new=self.pin("v02","blue")
        fresh=roles.task(self.root,self.project,self.state,"E0006")
        self.assertEqual(fresh["role"],"director")
        self.assertEqual((fresh["previous_handoff"]["version"],fresh["updated_previous_handoff"]["version"]),("v01","v02"))
        self.assertNotEqual(fresh["task_id"],director["task_id"])
        self.assertEqual(new["opening_updates"][0]["opening_version"],"v01")
        impacted=new["downstream_reviews"][0]["shots"]
        self.assertEqual([(r["shot"],r["relation"]) for r in impacted],
                         [("A@v01","direct"),("B@v01","direct"),("C@v01","dependent"),("D@v01","dependent")])
        plan=pipeline.build_plan(self.root,self.project,sheet,self.state)
        self.assertEqual(plan["ready"],["I@v01"])
        self.assertEqual(plan["shot_rework"]["affected_shots"],["A@v01","B@v01","C@v01","D@v01"])
        def confirm(k,token):
            return handoffs.confirm(self.root,self.state,sheet,k,"E0005","v02",token,"已核对新片状态")
        a=impacted[0]["references"][0]["token"]
        b=impacted[1]["references"][0]["token"]
        with self.assertRaisesRegex(core.WorkflowError,"last frame changed"):
            confirm("B@v01",b)
        self.assertEqual(confirm("A@v01",a),confirm("A@v01",a))
        plan=pipeline.build_plan(self.root,self.project,sheet,self.state)
        self.assertEqual([r["shot"] for r in plan["handoff_reviews"]], ["B@v01"])
        self.assertEqual(plan["ready"],["A@v01","I@v01"])
        self.assertIn("continuity_checks",plan["items"][0])
        self.assertEqual(sheet,core.read_json(path))
        self.pin("v03","red")
        with self.assertRaisesRegex(core.WorkflowError,"stale"):
            confirm("A@v01",a)
        ref=handoffs.stale_shots(self.root,self.state,sheet)[1]["references"][0]
        handoffs.confirm(self.root,self.state,sheet,"B@v01","E0005","v03",ref["token"],"两版实帧一致")
        self.assertIn("B@v01",pipeline.build_plan(self.root,self.project,sheet,self.state)["ready"])

    def test_raw_tail_copy_and_archive_evidence_are_bound_to_a_specific_master(self):
        old=self.pin("v01","red")
        (self.root/"brief.md").write_text("接前集")
        roles.start(self.root,self.project,self.state,"E0006","brief.md")
        flow=self.state["role_workflows"]["E0006"]
        self.assertFalse(flow["history"])
        sheet=self.sheet(old)
        copy_frame=self.root/"first.png"
        copy_frame.write_bytes(Path(old["tail"]).read_bytes())
        shot=sheet["shots"][1]
        del shot["schedule"]["from_final"]
        shot["references"]=[{"file":copy_frame.name,"usage":"firstFrame"}]
        evidence={"episode_id":"E0005","version":"v01","video_sha256":old["sha256"],
                  "ending_state":[{"name":"印","kind":"prop","state":"在案上","frame":23}]}
        with self.assertRaisesRegex(core.WorkflowError,"exact episode"):
            handoffs.materialize(self.root,self.project,self.state,"E0005","v01",evidence=dict(evidence,video_sha256="bad"))
        upgraded=handoffs.materialize(self.root,self.project,self.state,"E0005","v01",evidence=evidence)
        self.assertEqual(handoffs.read(upgraded)["ending_state"][0]["name"],"印")
        flow["history"].append({"role":"screenwriter"}) # Already-started creative work keeps its opening version.
        self.pin("v02","blue")
        rows=handoffs.stale_shots(self.root,self.state,sheet)
        self.assertIn("副本",rows[1]["references"][0]["check"])
        with self.assertRaisesRegex(core.WorkflowError,"different handoff"):
            handoffs.materialize(self.root,self.project,self.state,"E0005","v01",evidence=dict(evidence,ending_state=[]))
