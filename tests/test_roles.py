import contextlib
import copy
import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from shortdrama.orchestration import pipeline as pipe
from shortdrama.core import production as media
from shortdrama.orchestration import role_flow as roles
from shortdrama.core import workflow as core


class RoleFlowTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = core.read_json(media.ROOT / "tests/fixtures/project.json")
        self.project["episode_target_seconds"] = 2
        media.write_json(self.root / "project.json", self.project)
        (self.root / "brief.md").write_text("晨光中的杯沿，收在手停稳之后。", encoding="utf-8")
        self.script = "## [1] 窗边\n\n晨光点亮杯沿，手松开。\n\n分镜节拍：1 窗前静物\n"
        self.direction = {"scenes": [{"scene": 1, "purpose": "看清杯沿", "blocking": "杯在窗下", "sound": "静默",
                                      "handoff": "杯子停稳",
                                      "av_beats": [{"weight": 1, "picture": "手离开杯沿", "sound": "静默",
                                                    "dialogue": []}]}]}
        self.start = self.cli("role-start", "--brief", "brief.md")

    def cli(self, *args, fail=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pipe.main(["--project-dir", str(self.root), "--episode", "E01", *args])
        if fail:
            self.assertEqual(code, 2)
            self.assertIn(fail, err.getvalue())
            return
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def submit(self, role, body, *, packet=None, fail=None, note="已按本阶段依据复核"):
        packet = packet or self.cli("role-task")
        self.assertEqual(packet["role"], role)
        content = body if isinstance(body, str) else json.dumps(body, ensure_ascii=False)
        path = roles.stage_result(self.root, "E01", role, content.encode())
        return self.cli("role-submit", role, "--task-id", packet["task_id"], "--file", str(path), "--note", note, fail=fail)

    def preproduce(self, still=True, with_alternate=False, continuity_assets=False):
        self.submit("screenwriter", self.script)
        self.submit("director", self.direction)
        try:
            ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        media.execute([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=white:s=64x96", "-frames:v", "1",
                       "-update", "1", str(self.root / "window.png")])
        art = [{"id":"window@v1", "kind":"environment", "look":"白色窗框", "files":["window.png"]}]
        if continuity_assets:
            art += [{"id":"客人@v02","kind":"character","look":"测试角色","files":["window.png"]},
                    {"id":"杯@v03","kind":"prop","look":"测试杯子","files":["window.png"]}]
        self.submit("art-director", {"assets":art})
        template = core.read_json(media.ROOT / "tests/fixtures/shots.json")["shots"][0]
        template.update(shot_id="E01-S01", revision="v01", planned_edit_seconds=2,
                        asset_ids=["window@v1"], schedule={"assets_ready": True, "after":[]},
                        references=[{"file":"window.png"}], audio={}, subtitle="",
                        video_request={"mode":"m2v","model":"test","prompt":"杯沿保持在窗下","duration":2,
                                       "ratio":"9:16", "resolution":"720p"})
        if still:
            template["render_mode"] = "still"
        episode = {"project_id":self.project["project_id"], "schema_version":"0.2", "episode_id":"E01",
                   "shots":[template], "edit_order":["E01-S01@v01"]}
        if with_alternate:
            episode["shots"].append(dict(copy.deepcopy(template), revision="v02"))
        bad = copy.deepcopy(episode)
        bad["shots"][0]["asset_ids"] = ["unregistered@v01"]
        self.submit("cinematographer", bad, fail="approved art")
        self.assertFalse(core.episode_path(self.root, "E01").exists())
        self.submit("cinematographer", episode)
        return episode

    def test_early_roles_gate_generation_and_reject_wrong_or_stale_outputs(self):
        packet = self.cli("advance")["role_task"]
        self.assertEqual(packet["role"], "screenwriter")
        self.assertIn("分镜节拍", packet["instructions"])
        with patch("shortdrama.core.workflow.execute_step", side_effect=AssertionError("preproduction contacted provider")):
            self.cli("advance")
        self.submit("screenwriter", "## 没有时码", fail="scene headings")
        self.submit("screenwriter", self.script)
        director = self.cli("role-task")
        self.assertTrue(Path(director["upstream"]["screenwriter"]["file"]).is_file())
        self.submit("director", {"scenes": []}, fail="object list")
        self.submit("director", self.direction)
        (self.root / "brief.md").write_text("切换为接上集的夜景", encoding="utf-8")
        self.assertEqual(self.cli("advance")["role_task"]["role"], "screenwriter")
        self.submit("screenwriter", self.script, packet=packet, note="stale", fail="stale")
        self.assertFalse((self.root / "shots/E01.json").exists())

    def test_av_script_dialogue_order_timing_and_handoff(self):
        script = ("## [1] 窗边\n分镜节拍：1 回望\n甲：是谁？是你吗？\n乙：是我。\n"
                  "## [1] 门口\n分镜节拍：1 开门\n**甲**　请进。\n")
        self.submit("screenwriter", script)
        task = self.cli("role-task")
        self.assertEqual(task["av_cues"]["3"], {"scene": 1, "speaker": "甲", "text": "是谁？是你吗？"})
        direction = copy.deepcopy(self.direction)
        scene = direction["scenes"][0]
        scene["av_beats"] = [
            {"weight": 1, "picture": "抬头 | 回望", "sound": "风停", "dialogue": [3]},
            {"weight": 2, "picture": "窗外人影停住", "sound": "隔门回答", "dialogue": [4]},
        ]
        direction["scenes"].append(dict(scene, scene=2, av_beats=[
            {"weight": 1, "picture": "让开门口", "sound": "门轴响", "dialogue": [7]}]))
        for ids in ([], [3, 3], [7], [4], [True], "3"):
            bad = copy.deepcopy(direction)
            bad["scenes"][0]["av_beats"][0]["dialogue"] = ids
            self.submit("director", bad, fail="dialogue")
        self.assertFalse((self.root / "role-work/E01/av-script").exists())
        rec = self.submit("director", direction)
        ref = rec["details"]["av_script"]
        self.assertEqual(rec["details"]["beat_count"], 3)
        self.assertEqual(rec["references"], [ref])
        self.assertEqual(self.cli("role-task", "--brief-output")["av_script"], ref)
        md = Path(ref["file"])
        self.assertEqual(core.sha256(md), ref["sha256"])
        text = md.read_text()
        self.assertIn("对白估算超出", text)
        self.assertEqual(rec["details"]["dialogue_overruns"][0]["available"], 8)
        from shortdrama.orchestration import av_script
        measured = copy.deepcopy(direction)
        measured["scenes"][0]["av_beats"][0]["dialogue_frames"] = 7
        _, details = av_script.render(self.project, "E01", script, measured)
        self.assertFalse(details["dialogue_overruns"])
        self.assertIn("00:00:08–00:01:00", text)
        self.assertIn("00:01:00–00:02:00", text)
        self.assertIn("抬头 &#124; 回望", text)
        self.assertEqual(text.count("是谁？是你吗？"), 1)
        self.assertLess(text.index("是我。"), text.index("请进。"))
        self.assertEqual(self.submit("director", direction, packet=task)["id"], rec["id"])
        md.write_text("changed")
        self.assertEqual(self.cli("role-task")["role"], "director")
        self.assertEqual(self.submit("director", direction)["details"]["av_script"], ref)
        self.assertEqual(md.read_text(), text)

    def test_av_script_long_take_warnings_for_seedance_26_flash(self):
        from shortdrama.orchestration import av_script
        script = "## [1] 方丈\n分镜节拍：1 议事\n甲：好。\n"
        project = dict(self.project, default_video_model="Seedance_2.6_flash")
        risky = {
            "scenes": [{
                "scene": 1,
                "purpose": "test",
                "blocking": " indoor",
                "sound": "calm",
                "handoff": "next",
                "av_beats": [{
                    "weight": 1,
                    "picture": "香烟渐细，换上袈裟后给度牒特写。",
                    "sound": "停半拍",
                    "dialogue": [3],
                }],
            }]
        }
        md, details = av_script.render(project, "E01", script, risky)
        warnings = "\n".join(details.get("long_take_warnings", []))
        self.assertIn("香烟渐细", warnings)
        self.assertIn("停半拍", warnings)
        self.assertIn("汉字特写", warnings)
        self.assertIn("换装", warnings)
        self.assertIn("Seedance_2.6_flash", md)
        clean = copy.deepcopy(risky)
        clean["scenes"][0]["av_beats"][0]["picture"] = "绝不变暗，硬切新首帧换上袈裟，度牒特写改用本地静态图（0 积分）。"
        clean["scenes"][0]["av_beats"][0]["sound"] = "入画即开口，无长停顿"
        _, clean_details = av_script.render(project, "E01", script, clean)
        self.assertNotIn("long_take_warnings", clean_details)

    def test_av_export_is_local_and_legacy_receipt_remains_valid(self):
        self.submit("screenwriter", self.script)
        for change, error in (({"weight": 0}, "weight"), ({"sound": " "}, "sound"),
                              ({"picture": ""}, "picture")):
            bad = copy.deepcopy(self.direction)
            bad["scenes"][0]["av_beats"][0].update(change)
            self.submit("director", bad, fail=error)
        bad = copy.deepcopy(self.direction)
        del bad["scenes"][0]["av_beats"]
        self.submit("director", bad, fail="av_beats")
        self.submit("director", self.direction)
        state = core.load_state(self.root, self.project)
        director = state["role_workflows"]["E01"]["accepted"]["director"]
        director.update(details={"scene_count": 1}, references=[])
        core.write_state(self.root, state)
        packet = self.cli("role-task")
        self.assertEqual(packet["role"], "art-director")
        self.assertNotIn("av_script", packet)
        before = (self.root / "state.json").read_bytes()
        (self.root / "preview.md").write_text(self.script)
        media.write_json(self.root / "av.json", dict(self.direction, duration_seconds=1))
        result = self.cli("av-script", "--script", "preview.md", "--direction", "av.json")
        self.assertEqual(result["frames"], 24)
        self.assertIn("静默", Path(result["av_script"]["file"]).read_text())
        self.assertEqual((self.root / "state.json").read_bytes(), before)

    def test_changed_art_and_live_shot_sheet_require_new_handoffs(self):
        self.preproduce()
        (self.root/"window.png").write_bytes(b"changed art")
        self.assertEqual(self.cli("advance")["role_task"]["role"], "art-director")
        self.cli("dispatch", fail="creative role")
        self.assertEqual(core.load_state(self.root, self.project)["operations"], {})

    def test_six_roles_real_media_rework_and_exact_final(self):
        self.preproduce()
        result = self.cli("advance", "--size", "64x96")
        packet = result["role_task"]
        self.assertEqual(packet["role"], "film-editor")
        av = packet["av_script"]
        self.assertEqual(core.sha256(Path(av["file"])), av["sha256"])
        d = Path(packet["review_package"]["directory"])
        edit = {"base_manifest_sha256": packet["review_package"]["manifest_sha256"], "video": str(d/"video.mp4"),
                "timeline": str(d/"render.json"), "subtitles": str(d/"subtitles.srt"), "edit_notes": "静音静物镜，保留杯沿停顿"}
        self.submit("film-editor", edit)
        self.assertEqual(self.cli("role-task")["av_script"], av)
        self.cli("pin-final", "--file", str(d/"video.mp4"), "--version", "v01", "--note", "before QC", fail="quality-reviewer")
        video_hash = core.sha256(d/"video.mp4")
        checks = {k: {"status":"pass", "evidence":"本地测试审片记录，0–2 秒检查 " + k} for k in
                  ("story","picture","sound","continuity","delivery")}
        qc = {"video_sha256": video_hash, "decision":"pass", "checks":checks, "findings":[]}
        blocked = copy.deepcopy(qc)
        blocked["checks"]["sound"]["status"] = "pending"
        self.submit("quality-reviewer", blocked, fail="all five")
        reject = dict(qc, decision="revise", findings=[{"owner":"film-editor","location":"0–2s",
                                                        "issue":"需说明静默处理","fix":"复听并在交接说明注明确认依据"}])
        self.submit("quality-reviewer", reject)
        redo = self.cli("advance")["role_task"]
        self.assertEqual(redo["role"], "film-editor")
        self.assertEqual(redo["rework"]["findings"][0]["location"], "0–2s")
        edit["edit_notes"] += "；复听区间 0–2 秒，静默符合导演台本"
        self.submit("film-editor", edit)
        self.submit("quality-reviewer", qc)
        self.assertEqual(self.cli("advance")["next_action"], "creator_approval")
        impostor = self.root/"impostor.mp4"
        impostor.write_bytes(b"not the approved cut")
        self.cli("pin-final","--file",str(impostor),"--version","v01","--note","wrong",fail="exact episode candidate")
        self.cli("pin-final","--file",str(d/"video.mp4"),"--version","v01","--note","创作者确认该版本")
        self.assertEqual(self.cli("advance")["next_action"], "complete")
        self.assertEqual(len(core.load_state(self.root, self.project)["role_workflows"]["E01"]["history"]), 8)
        (d/"subtitles.srt").write_text("modified",encoding="utf-8")
        self.assertNotEqual(self.cli("advance", "--size", "64x96")["next_action"], "complete")

    def test_external_picture_timeline_checks_each_cut_and_blocks_incomplete_historical_lock(self):
        sheet = self.preproduce()
        delivery = self.cli("advance", "--size", "64x96")["role_task"]["review_package"]
        folder = Path(delivery["directory"])
        master = folder / "video.mp4"
        sha = core.sha256(master)
        key = core.shot_key(sheet["shots"][0])
        cut = {"shot": key, "source_file": "window.png", "source_frames": [0, 48], "output_frames": [0, 48]}
        timeline = {"episode_id": "E01", "project_id": self.project["project_id"], "fps": 24, "frames": 48,
                    "video_sha256": sha, "cuts": [cut]}
        path = self.root / "timeline.json"
        edit = {"video": str(master), "subtitles": str(folder / "subtitles.srt"), "timeline": str(path),
                "base_manifest_sha256": delivery["manifest_sha256"], "edit_notes": "确认画面源件与帧段"}
        for changes, error in [
            ({"shot": "E01-S01@v02"}, "outside edit_order"),
            ({"source_file": None}, "Missing source_file"),
            ({"source_file": "."}, "Source file is missing"),
            ({"source_file": str(master)}, "no matching approved file SHA-256"),
            ({"source_frames": None}, "source_frames must be"),
            ({"source_frames": [0, 49]}, "exceed the approved interval"),
            ({"output_frames": [1, 48]}, "without gaps or overlaps"),
        ]:
            with self.subTest(changes=changes):
                media.write_json(path, dict(timeline, cuts=[dict(cut, **changes)]))
                self.submit("film-editor", edit, fail=error)
        media.write_json(path, timeline)
        self.submit("film-editor", edit)
        self.submit("quality-reviewer", {"video_sha256": sha, "decision": "pass", "findings": [],
                    "checks": {k: {"status": "pass", "evidence": "核对用例"} for k in
                               ("story", "picture", "sound", "continuity", "delivery")}})

        # A candidate signed before the new gate can have a valid checksum and an incomplete timeline.
        state_path = self.root / "state.json"
        saved = state_path.read_bytes()
        state = core.load_state(self.root, self.project)
        editor = state["role_workflows"]["E01"]["accepted"]["film-editor"]
        bad = self.root / "historical-timeline.json"
        media.write_json(bad, dict(timeline, cuts=[dict(cut, source_frames=None)]))
        editor["details"]["timeline"] = str(bad)
        editor["references"] = [roles.file_ref(bad) if r["file"] == str(path) else r for r in editor["references"]]
        core.write_state(self.root, state)
        self.cli("pin-final", "--version", "v01", "--file", str(master), "--note", "确认", fail="source_frames")
        self.assertFalse(core.load_state(self.root, self.project).get("current_final"))
        self.assertFalse((self.root / "media/finals").exists())

        state_path.write_bytes(saved)
        self.cli("pin-final", "--version", "v01", "--file", str(master), "--note", "确认")
        before = state_path.read_bytes()
        result = self.cli("verify-final")
        self.assertTrue(result["passed_checks"])
        self.assertEqual(result["cuts"][0]["source_frames"], [0, 48])
        self.assertEqual(state_path.read_bytes(), before)

    def test_executable_fine_cut_through_editor_qc_and_pin(self):
        episode = self.preproduce(still=False, with_alternate=True)
        primary, alternate = episode["shots"]
        for shot, color, frequency in ((primary, "red", 440), (alternate, "blue", 880)):
            file = self.root / (shot["revision"] + ".mp4")
            media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
                           f"color={color}:s=64x96:r=24:d=2", "-f", "lavfi", "-i",
                           f"sine=frequency={frequency}:duration=2", "-c:v", "libx264", "-c:a", "aac", str(file)])
            media.import_media(self.root, episode, core.load_state(self.root, self.project), shot,
                               file, "video", "review fixture")
        key = core.shot_key(primary)
        self.cli("review", "--shot", key, "--decision", "approve", "--start-frame", "4",
                 "--end-frame", "40", "--note", "主条可用段", "--scene-note", "核对窗边测试背景")
        before = self.cli("advance","--size","64x96")["role_task"]
        audio = self.cli("review-track", "--shot", core.shot_key(alternate), "--track", "audio",
                         "--start-frame", "12", "--end-frame", "36", "--note", "只选本段原声")["source"]
        self.assertEqual(self.cli("role-task")["edit_sources"][audio]["tracks"], ["audio"])
        edit = {"base_manifest_sha256":before["review_package"]["manifest_sha256"], "edit_notes":"反应镜分两段，首段借另一条原声",
                "timeline":{"episode_id":"E01", "cuts":[
                    {"video":{"source":key,"frames":[20,32]}, "audio":{"source":audio,"frames":[12,24]}, "subtitle":"等一等"},
                    {"video":{"source":key,"frames":[4,16]}, "audio":"original"}]}}
        self.submit("film-editor",edit,packet=before,fail="stale")
        invalid = copy.deepcopy(edit)
        invalid["timeline"]["cuts"][0]["video"] = {"source":audio,"frames":[12,24]}
        self.submit("film-editor",invalid,fail="Unapproved source")
        invalid = copy.deepcopy(edit)
        invalid["timeline"]["cuts"][0]["audio"]["frames"] = [0,12]
        self.submit("film-editor",invalid,fail="approved frames")
        def editor(directory, packet):
            self.assertEqual(packet["role"], "film-editor")
            return {"status":"ready","note":"已核对取段和对白","content":json.dumps(edit)}
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=editor), patch("shortdrama.media.dialogue_audit.recognize",return_value=[]):
            result = self.cli("role-run")
        candidate = result["record"]["details"]
        self.assertEqual((candidate["cuts"],candidate["frames"]),(2,24))
        self.assertEqual(self.cli("role-task")["candidate"],candidate)
        timeline = core.read_json(Path(candidate["timeline"]))
        self.assertEqual([c["output_frames"] for c in timeline["cuts"]],[[0,12],[12,24]])
        self.assertEqual(timeline["sources"][audio]["shot"],core.shot_key(alternate))
        self.assertIn("00:00:00,000 --> 00:00:00,500", Path(candidate["subtitles"]).read_text())
        # Recover the actual tone frequencies on both sides of the output cut.
        import array
        raw = subprocess.check_output([media.tool("ffmpeg"), "-v", "error", "-i", candidate["video"],
                                       "-map", "0:a:0", "-ac", "1", "-ar", "8000", "-f", "s16le", "-"])
        samples = array.array("h", raw)
        for offset, expected in ((500,880),(4500,440)):
            window = samples[offset:offset+2400]
            hz = sum(a <= 0 < b for a,b in zip(window,window[1:])) / .3
            self.assertAlmostEqual(hz,expected,delta=6)
        rgb = subprocess.check_output([media.tool("ffmpeg"), "-v", "error", "-i", candidate["video"],
                                      "-vf", "scale=1:1,format=rgb24", "-f", "rawvideo", "-"])
        self.assertTrue(all(rgb[i]>200 and rgb[i+2]<30 for i in range(0,len(rgb),3)))
        path=self.root/"edit.json"
        media.write_json(path,edit)
        again = self.cli("assemble","--size","64x96","--timeline",str(path))
        self.assertEqual(again,candidate)
        self.assertEqual(self.cli("assemble","--timeline",candidate["timeline"]),candidate)
        report = {"video_sha256":candidate["video_sha256"],"decision":"pass",
                  "checks":{k:{"status":"pass","evidence":"核对两个实际剪点"} for k in
                            ("story","picture","sound","continuity","delivery")},"findings":[]}
        self.submit("quality-reviewer",report)
        self.assertEqual(self.cli("pin-final","--file",candidate["video"],"--version","v01","--note","选用精剪")["frames"],24)
        self.assertEqual(core.load_state(self.root,self.project)["selected"][primary["shot_id"]]["revision"],"v01")
        # Rebuild from the saved timeline after a candidate was modified outside the workflow.
        Path(candidate["video"]).write_bytes(b"modified export")
        rebuilt = self.cli("assemble","--timeline",candidate["timeline"])
        self.assertNotEqual(rebuilt["video"],candidate["video"])
        self.assertEqual(rebuilt["video_sha256"],candidate["video_sha256"])
        self.assertEqual(Path(candidate["video"]).read_bytes(),b"modified export")
        Path(timeline["sources"][audio]["file"]).write_bytes(b"different take")
        self.cli("assemble","--size","64x96","--timeline",str(path),fail="removed or changed")

    def test_cut_dialogue_comparison_blocks_unresolved_qc_and_pins_corrected_srt(self):
        self.script = "## [1] 门口\n出场：林青、小二\n小二：林青进门！\n分镜节拍：1 问话\n"
        self.direction["scenes"][0]["av_beats"] = [
            {"weight": 1, "picture": "小二转向门外", "sound": "门响", "dialogue": [3]}]
        sheet = self.preproduce(still=False)
        video=self.root/"test.mp4"
        media.execute([media.tool("ffmpeg"),"-v","error","-f","lavfi","-i","color=red:s=64x96:r=24:d=2",
                       "-f","lavfi","-i","sine=frequency=750:duration=2","-c:v","libx264","-c:a","aac",str(video)])
        media.import_media(self.root,sheet,core.load_state(self.root,self.project),sheet["shots"][0],video,"video","test")
        self.cli("review","--shot","E01-S01@v01","--decision","approve","--end-frame","48","--note","已审","--scene-note","核对窗边测试背景")
        packet=self.cli("advance","--size","64x96")["role_task"]
        base=Path(packet["review_package"]["directory"])
        edit={"base_manifest_sha256":packet["review_package"]["manifest_sha256"],"video":str(base/"video.mp4"),
              "timeline":str(base/"render.json"),"subtitles":str(base/"subtitles.srt"),"edit_notes":"核对原声"}
        heard=[{"text":"林清进门","start":.3,"end":1.1,"words":[]}]
        with patch("shortdrama.media.dialogue_audit.recognize",side_effect=core.WorkflowError("local ASR unavailable")):
            self.submit("film-editor",edit,fail="ASR unavailable")
        self.assertIn("film-editor",core.load_state(self.root,self.project)["role_workflows"]["E01"]["accepted"])
        with patch("shortdrama.media.dialogue_audit.recognize",return_value=heard) as worker:
            job=self.cli("advance")["role_task"]
            self.assertEqual(worker.call_count,1)
        stamp=job["dialogue_audit"]
        self.assertEqual(stamp["issues"][0]["flags"],["wrong_words","name_mismatch"])
        self.assertEqual(stamp["issues"][0]["time_ms"],[300,1100])
        qc={"decision":"pass","video_sha256":job["candidate"]["video_sha256"],"findings":[],
            "checks":{k:{"status":"pass","evidence":"回听源片"} for k in ("story","sound","picture","continuity","delivery")}}
        self.submit("quality-reviewer",qc,fail="flagged dialogue")
        qc["dialogue_review"]={"report_sha256":"old","items":[{"id":"L001","decision":"correct_caption",
                "evidence":"0.3 秒听到林青","cues":[{"start_ms":300,"end_ms":1100,"text":"林青进门！"}]}]}
        self.submit("quality-reviewer",qc,fail="current report")
        qc["dialogue_review"]["report_sha256"]=stamp["report"]["sha256"]
        self.submit("quality-reviewer",qc)
        candidate=self.cli("advance")["candidate"]
        self.assertIn("林青进门",Path(candidate["subtitles"]).read_text())
        pinned=self.cli("pin-final","--version","v01","--file",candidate["video"],"--note","选用")
        self.assertEqual(pinned["dialogue"]["subtitles"]["file"],candidate["subtitles"])
        self.assertEqual(self.cli("advance")["next_action"],"complete")
        self.assertTrue(self.cli("overview")["finals"]["E01"]["verified"])
        Path(candidate["subtitles"]).write_text("changed after review")
        self.assertFalse(self.cli("overview")["finals"]["E01"]["verified"])

    def test_pin_automatically_delivers_verified_visual_state_and_assets_to_both_next_roles(self):
        self.preproduce(continuity_assets=True)
        job=self.cli("advance","--size","64x96")["role_task"]
        base=Path(job["review_package"]["directory"])
        edit={"video":str(base/"video.mp4"),"subtitles":str(base/"subtitles.srt"),"timeline":str(base/"render.json"),
              "base_manifest_sha256":job["review_package"]["manifest_sha256"],"edit_notes":"静帧测试"}
        self.submit("film-editor",edit)
        job=self.cli("role-task")
        self.assertEqual(job["ending_state_request"]["assets"]["杯@v03"],"prop")
        qc={"decision":"pass","video_sha256":job["candidate"]["video_sha256"],"findings":[],
            "checks":{k:{"status":"pass","evidence":"核对用例候选"} for k in ("story","picture","sound","continuity","delivery")}}
        self.submit("quality-reviewer",qc,fail="ending_state")
        qc["ending_state"]=[{"kind":"prop","name":"杯","asset_id":"杯@v03","state":"杯在窗边","frame":48}]
        self.submit("quality-reviewer",qc,fail="frame of the edited candidate")
        qc["ending_state"][0]["frame"]=47
        qc["ending_state"].append({"kind":"character","name":"客人","asset_id":"客人@v02","state":"手已松开","frame":40})
        self.submit("quality-reviewer",qc)
        args=("pin-final","--file",edit["video"],"--version","v01","--note","确认选用")
        lock=self.cli(*args)
        self.assertEqual(self.cli(*args)["handoff"],lock["handoff"])
        world=self.cli("handoff")
        self.assertEqual(world["tail"]["frame"],47)
        self.assertEqual(world["ending_state"][0]["frame"],47)
        self.assertEqual(len(world["assets"]),3)
        frozen=Path(world["assets"][0]["files"][0]["file"])
        self.assertNotEqual(frozen,self.root/"window.png")
        (self.root/"window.png").write_bytes(b"another art revision")
        self.assertEqual(core.sha256(frozen),world["assets"][0]["files"][0]["sha256"])
        writer=self.cli("--episode","E02","role-start","--brief","brief.md")
        self.assertEqual(writer["previous_handoff"]["receipt"],lock["handoff"])
        (self.root/"E02.md").write_text(self.script)
        self.cli("--episode","E02","role-submit","screenwriter","--file","E02.md","--task-id",writer["task_id"],"--note","读过交接")
        director=self.cli("--episode","E02","role-task")
        self.assertEqual(director["role"],"director")
        self.assertEqual(director["previous_handoff"],writer["previous_handoff"])
        self.assertNotIn("previous_handoff",self.cli("--episode","E03","role-start","--standalone","--brief","brief.md"))
        frozen.write_bytes(b"changed archived copy")
        self.cli("--episode","E02","role-task",fail="removed or changed")

    def test_worker_returns_artifact_and_stops_on_missing_evidence(self):
        replies = [{"status":"ready","content":self.script,"note":"已朗读并核对节拍"},
                   {"status":"blocked","content":"","note":"等导演判断视点"}]
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=replies) as worker:
            result = self.cli("advance", "--run-roles")
        self.assertEqual(result["next_action"], "role_blocked")
        self.assertEqual([c.args[1]["role"] for c in worker.call_args_list], ["screenwriter","director"])
        env = dict(os.environ, PYTHONPATH=str(media.ROOT / "src"))
        task = json.loads(subprocess.check_output([sys.executable, "-m", "shortdrama", "pipeline",
                              "--project-dir", str(self.root), "--episode", "E01", "role-task"], text=True, env=env))
        self.assertEqual(task["role"], "director")
        blocker = task["blocked"]
        self.assertEqual((blocker["task_id"], blocker["role"], blocker["note"]),
                         (task["task_id"], "director", "等导演判断视点"))
        flow = core.load_state(self.root, self.project)["role_workflows"]["E01"]
        self.assertEqual(flow["blocked"], blocker)
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=AssertionError("unchanged automatic retry")):
            self.assertEqual(self.cli("advance", "--watch", "--run-roles")["note"], blocker["note"])
        ready = {"status": "ready", "content": json.dumps(self.direction), "note": "视点已补齐"}
        with patch("shortdrama.orchestration.role_flow.run_codex", return_value=ready) as retry:
            self.cli("role-run")
        self.assertEqual(retry.call_args.args[1]["blocked"], blocker)
        self.assertNotIn("blocked", self.cli("role-task"))
        self.assertNotIn("blocked", core.load_state(self.root, self.project)["role_workflows"]["E01"])

    def test_old_blocked_reply_cannot_block_the_changed_task(self):
        def late(directory, packet):
            (self.root/"brief.md").write_text("changed during model execution", encoding="utf-8")
            return {"status":"blocked","content":"","note":"old missing input"}
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=late):
            self.cli("role-run", fail="changed while")
        self.assertNotIn("blocked", self.cli("role-task"))

    def test_worker_reply_for_changed_brief_is_not_adopted(self):
        def late(directory, packet):
            (self.root / "brief.md").write_text("new brief")
            return {"status":"ready","content":self.script,"note":"old brief"}
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=late):
            self.cli("role-run", fail="changed while")
        self.assertFalse(core.load_state(self.root, self.project)["role_workflows"]["E01"]["accepted"])

    def test_newly_available_tail_is_handed_to_camera_after_other_ready_work(self):
        flow = core.load_state(self.root, self.project)["role_workflows"]["E01"]
        state = {"role_workflows":{"E01":flow}, "operations":{}, "selected":{},
                 "reviews":{"A@v01":{"tail":"cuts/a.png", "tail_sha256":"actual_tail"}}}
        shot = {"shot_id":"B","revision":"v01","schedule":{"after":[{"shot":"A@v01","kind":"frame"}]}}
        episode = {"shots":[shot], "edit_order":["B@v01"]}
        item = {"shot":"B@v01","status":"waiting","reasons":["待绑定源帧"], "source_reviews":{"A@v01":"review-a"}}
        self.assertFalse(roles.route_shot_rework(self.root, state, "E01", {"items":[item, {"status":"ready"}]}, episode))
        self.assertTrue(roles.route_shot_rework(self.root, state, "E01", {"items":[item]}, episode))
        fix = flow["rework"]["cinematographer"]["findings"][0]
        self.assertEqual((fix["upstream"],fix["tail_sha256"]), ("A@v01","actual_tail"))
        self.assertFalse(roles.route_shot_rework(self.root, state, "E01", {"items":[item]}, episode))

    def test_codex_cli_transport_supplies_full_skill_and_adopts_only_returned_document(self):
        # Exercise subprocess, stdin, output schema and output file without a model/network call.
        fake = self.root / "codex"
        fake.write_text("#!" + sys.executable + "\n" +
                        "import json, pathlib, sys\n"
                        "args = sys.argv[1:]\n"
                        "assert args[0] == 'exec' and args[args.index('--sandbox') + 1] == 'read-only'\n"
                        "assert '--ephemeral' not in args and '--json' in args and '--last' not in args\n"
                        "prompt = sys.stdin.read()\n"
                        "job = json.loads(prompt.split('\\n', 1)[1])\n"
                        "assert job['coordinator'] == '总导演' and job['route'] == 'new_episode'\n"
                        "session = '81ae82aa-e37a-4d49-a410-e408103dcf4a'\n"
                        "assert 'resume' not in args and job['instructions'] and job['inputs']['brief']['sha256']\n"
                        "if job['role'] == 'director': assert pathlib.Path(job['upstream']['screenwriter']['snapshot']).is_file()\n"
                        "print(json.dumps({'type':'thread.started','thread_id':session}))\n"
                        "spec = json.loads(pathlib.Path(args[args.index('--output-schema')+1]).read_text())\n"
                        "assert set(spec['required']) == {'status', 'content', 'note'}\n"
                        "result = {'status':'ready','content':" + repr(self.script) + ",'note':'已核对剧本'}\n"
                        "if job['role'] == 'director': result = {'status':'blocked','content':'','note':'需要补充视点'}\n"
                        "pathlib.Path(args[args.index('--output-last-message')+1]).write_text(json.dumps(result))\n",
                        encoding="utf-8")
        fake.chmod(0o755)
        legacy = self.root / "role-work/director-session.json"
        legacy.parent.mkdir(parents=True, exist_ok=True)
        media.write_json(legacy, {"project_dir":str(self.root), "thread_id":"78216330-394e-479c-9223-e104239ca12c"})
        old_identity = legacy.read_bytes()
        with patch.dict(os.environ, {"PATH": str(self.root) + os.pathsep + os.environ["PATH"]}):
            self.assertEqual(self.cli("role-run")["next_action"], "role_completed")
            self.assertEqual(self.cli("role-run")["next_action"], "role_blocked")
            self.cli("--episode", "E02", "role-start", "--brief", "brief.md")
            self.assertEqual(self.cli("--episode", "E02", "role-run")["role"], "screenwriter")
        self.assertEqual(self.cli("role-task")["role"], "director")
        self.assertEqual(legacy.read_bytes(), old_identity)

    def test_compact_status_and_worker_evidence_are_lossless(self):
        packet = self.cli("role-task")
        brief = self.cli("role-task", "--brief-output")
        self.assertEqual(brief["task_id"], packet["task_id"])
        self.assertNotIn("instructions", brief)
        ref = brief["full_result"]
        self.assertEqual(core.sha256(Path(ref["file"])), ref["sha256"])
        self.assertEqual(core.read_json(Path(ref["file"])), packet)
        evidence = {"assets": [{"id": f"item{i}@v01", "look": "同一条案"} for i in range(150)]}
        packet.update(previous_handoff=evidence, rework={"note": "先托稳再松手"})
        worker = roles.worker_packet(self.root, packet)
        self.assertEqual(worker["task_id"], packet["task_id"])
        self.assertEqual(worker["rework"], packet["rework"])
        self.assertIn("previous_handoff", packet)
        self.assertNotIn("previous_handoff", worker)
        handoff = worker["source_files"]["previous_handoff"]
        self.assertEqual(core.sha256(Path(handoff["file"])), handoff["sha256"])
        self.assertEqual(core.read_json(Path(handoff["file"])), evidence)

    def test_meter_separates_missing_counters_and_counts_each_cli_session_once(self):
        packet = self.cli("role-task")
        def report(sid, usage=None):
            events = [{"type": "thread.started", "thread_id": sid}]
            if usage is not None:
                events.append({"type": "turn.completed", "usage": usage})
            roles.record_worker(self.root, packet, "\n".join(map(json.dumps, events)))
        self.assertIsNone(self.cli("usage")["tokens"])
        for _ in range(2):
            report("81ae82aa-e37a-4d49-a410-e408103dcf4a",
                   {"input_tokens": 100, "cached_input_tokens": 70, "output_tokens": 24})
        report("78216330-394e-479c-9223-e104239ca12c")
        result = self.cli("usage")
        self.assertEqual((result["recorded_calls"], result["reported_calls"]), (2, 1))
        self.assertEqual(result["tokens"], {"input_tokens": 100, "cached_input_tokens": 70,
                                            "output_tokens": 24, "total_tokens": 124})
        self.assertIsNone(self.cli("--episode", "E02", "usage")["tokens"])

    def test_rejected_shot_goes_back_with_evidence_and_requires_new_active_revision(self):
        sheet = self.preproduce(still=False)
        file = self.root / "bad.mp4"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color=black:s=64x96:r=24:d=1",
                       "-c:v", "libx264", str(file)])
        state = core.load_state(self.root, self.project)
        media.import_media(self.root, sheet, state, sheet["shots"][0], file, "video", "candidate")
        self.cli("review", "--shot", "E01-S01@v01", "--decision", "revise", "--end-frame", "24", "--note", "杯沿消失")
        repair = self.cli("advance")["role_task"]
        self.assertEqual(repair["role"], "cinematographer")
        finding = repair["rework"]["findings"][0]
        self.assertEqual((finding["location"], finding["source_frames"]), ("E01-S01@v01", [0, 24]))
        self.submit("cinematographer", sheet, fail="new revision")
        revised = dict(sheet["shots"][0], revision="v02")
        sheet["shots"].append(revised)
        sheet["edit_order"] = [core.shot_key(revised)]
        self.submit("cinematographer", sheet)
        self.assertEqual(self.cli("plan")["ready"], ["E01-S01@v02"])

    def test_shot_qc_loads_reviewer_and_uses_existing_review_gate(self):
        self.preproduce(still=False)
        media.execute([media.tool("ffmpeg"), "-v","error","-f","lavfi","-i","color=white:s=64x96:r=24:d=2",
                       "-c:v","libx264","-pix_fmt","yuv420p",str(self.root/"take.mp4")])
        project, sheet = core.load_inputs(self.root, "E01")
        state = core.load_state(self.root, project)
        media.import_media(self.root, sheet, state, sheet["shots"][0], self.root/"take.mp4", "video", "test source")
        job = self.cli("advance")["role_task"]
        self.assertEqual((job["role"], job["stage"]), ("quality-reviewer", "shot_review"))
        self.assertEqual(job["candidates"][0]["sha256"], core.sha256(self.root/"take.mp4"))
        with patch("shortdrama.orchestration.role_flow.run_codex", return_value={"status": "blocked", "note": "待核对镜头原声"}):
            self.cli("role-run")
        waiting = self.cli("advance")
        self.assertEqual(waiting["next_action"], "role_blocked")
        self.assertEqual(waiting["role_task"]["blocked"]["candidates"], ["E01-S01@v01"])
        reply = {"status":"ready","note":"已核对候选版本及帧区间","content":json.dumps(
            {"shot":"E01-S01@v01","decision":"approve","start_frame":0,"end_frame":48,"scene_note":"窗边位置一致"})}
        with patch("shortdrama.orchestration.role_flow.run_codex", return_value=reply):
            self.cli("role-run")
        self.assertNotIn("blocked", core.load_state(self.root, self.project)["role_workflows"]["E01"])
        self.assertEqual(self.cli("advance", "--size", "64x96")["role_task"]["role"], "film-editor")

    def test_shot_rejection_can_release_only_the_reviewed_sound_interval(self):
        ep = self.preproduce(still=False)
        file = self.root/"take.mp4"
        media.execute([media.tool("ffmpeg"), "-v","error","-f","lavfi","-i","color=white:s=64x96:r=24:d=2",
                       "-f","lavfi","-i","sine=frequency=650:duration=2","-c:v","libx264","-c:a","aac",str(file)])
        key = core.shot_key(ep["shots"][0])
        media.import_media(self.root,ep,core.load_state(self.root,self.project),ep["shots"][0],file,"video","test")
        track = {"track":"audio","start_frame":10,"end_frame":22,"note":"保留独立原声"}
        verdict = {"shot":key,"decision":"revise","start_frame":0,"end_frame":24}
        for tracks, fail in (([track,dict(track,end_frame=99)],"range"),([track],None)):
            reply = {"status":"ready","note":"画面需要返修","content":json.dumps(dict(verdict,usable_tracks=tracks))}
            with patch("shortdrama.orchestration.role_flow.run_codex",return_value=reply):
                self.cli("role-run",fail=fail)
            st = core.load_state(self.root,self.project)
            if fail:
                self.assertNotIn(key,st.get("reviews",{}))
                self.assertFalse(st.get("edit_tracks"))
        self.assertFalse(st["selected"])
        self.assertEqual(st["reviews"][key]["decision"],"revise")
        name, = st["reviews"][key]["edit_tracks"]
        rec = st["edit_tracks"]["E01"][name]
        self.assertEqual((rec["tracks"],rec["frames"]),(["audio"],[10,22]))


class DialogueRoutingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.project = {"project_id": "demo", "episode_target_seconds": 90, "fps": 24}
        media.write_json(self.root / "project.json", self.project)
        try:
            ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        # These repair fixtures contain pure tones. Speech recognition has a real-media replay separately.
        asr = patch("shortdrama.media.dialogue_audit.recognize", return_value=[])
        asr.start()
        self.addCleanup(asr.stop)
        self.base = self.root / "base.mp4"
        self.line = self.root / "line.wav"
        media.execute([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=64x96:rate=24:duration=2",
                       "-f", "lavfi", "-i", "sine=frequency=400:sample_rate=48000:duration=2",
                       "-c:v", "libx264", "-c:a", "aac", str(self.base)])
        media.execute([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "sine=frequency=800:sample_rate=48000:duration=0.5",
                       str(self.line)])
        (self.root / "brief.md").write_text("只改第 12–23 帧的对白，检查称呼和接点。", encoding="utf-8")
        self.cli("pin-final", "--file", "base.mp4", "--version", "v01", "--note", "test base")
        self.edit = {"base_video_sha256": core.sha256(self.base), "frame_range": [12, 24],
                     "replacement_audio": "line.wav", "edit_notes": "替换半秒混音并检查原声接点"}
        self.prefix = ("--repair", "line-1")

    def cli(self, *args, fail=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pipe.main(["--project-dir", str(self.root), "--episode", "E01", *args])
        if fail:
            self.assertEqual(code, 2)
            self.assertIn(fail, err.getvalue())
            return
        self.assertEqual(code, 0, err.getvalue())
        return json.loads(out.getvalue())

    def start(self, *extra):
        return self.cli(*self.prefix, "role-start", "--brief", "brief.md", "--start-frame", "12", "--end-frame", "24", *extra)

    def submit(self, role, data, fail=None):
        job = self.cli(*self.prefix, "role-task")
        path = roles.stage_result(self.root, "E01", role, json.dumps(data).encode())
        return self.cli(*self.prefix, "role-submit", role, "--task-id", job["task_id"], "--file", str(path),
                        "--note", "已按工单实测", fail=fail)

    def qc(self, edit):
        return {"video_sha256": edit["details"]["video_sha256"], "decision": "pass", "findings": [],
                "checks": {area: {"status": "pass", "evidence": "测试片目标帧段和两个接点已复核"}
                           for area in ("line", "seams", "picture")}}

    def test_new_episode_and_two_role_repair_are_independent(self):
        new = self.cli("role-start", "--brief", "brief.md")
        self.assertEqual(new["selected_skills"], list(roles.ROLES))
        job = self.start("--replacement-audio", "line.wav")
        self.assertEqual(job["selected_skills"], ["film-editor", "quality-reviewer"])
        self.assertEqual(job["inputs"]["dialogue_fix"]["base"]["sha256"], self.edit["base_video_sha256"])
        with patch("shortdrama.orchestration.pipeline.recover", side_effect=AssertionError("repair entered production")), \
                patch("shortdrama.orchestration.pipeline.dispatch", side_effect=AssertionError("repair dispatched a shot")):
            self.assertEqual(self.cli(*self.prefix, "advance")["role_task"]["role"], "film-editor")
        edit = self.submit("film-editor", self.edit)
        self.assertEqual(self.cli(*self.prefix,"role-task")["dialogue_audit"]["reference_kind"],"brief_only")
        details = edit["details"]
        self.assertEqual(details["sample_range"], [24000, 48000])
        self.assertTrue(details["preserved_outside_audio"] and details["preserved_video"])
        self.assertEqual(details["frames"], 48)
        self.cli(*self.prefix, "pin-final", "--file", details["video"], "--version", "v02", "--note", "early",
                 fail="quality-reviewer")
        self.cli("pin-final", "--file", details["video"], "--version", "v02", "--note", "wrong order", fail="--repair line-1")
        qc = self.qc(edit)
        reject = dict(qc, decision="revise", findings=[{"owner":"director", "location":"f12–24",
                                                       "issue":"接点过硬","fix":"重听交接处"}])
        self.submit("quality-reviewer", reject, fail="only to film-editor")
        reject["findings"][0]["owner"] = "film-editor"
        self.submit("quality-reviewer", reject)
        self.assertEqual(self.cli(*self.prefix, "advance")["role_task"]["role"], "film-editor")
        self.submit("film-editor", dict(self.edit, edit_notes="复查出点"))
        self.submit("quality-reviewer", qc)
        self.assertEqual(self.cli(*self.prefix, "advance")["next_action"], "creator_approval")
        self.assertEqual(self.cli("overview")["finals"]["E01"]["version"], "v01")
        self.cli(*self.prefix, "pin-final", "--file", details["video"], "--version", "v02", "--note", "创作者确认")
        self.assertEqual(self.cli(*self.prefix, "advance")["next_action"], "complete")
        self.assertEqual(self.cli("role-task")["task_id"], new["task_id"])
        self.assertFalse((self.root / "shots/E01.json").exists())
        self.assertEqual(self.cli("overview")["operations"], {})

    def test_audio_only_pin_inherits_states_from_the_verified_picture_master(self):
        observed = [{"name":"纸","kind":"prop","state":"合在案上","frame":47}]
        evidence = {"episode_id":"E01","version":"v01","video_sha256":core.sha256(self.base),"ending_state":observed}
        media.write_json(self.root/"observations.json",evidence)
        prior = self.cli("handoff","--evidence","observations.json")
        self.start()
        edit = self.submit("film-editor",self.edit)
        self.submit("quality-reviewer",self.qc(edit))
        new = self.cli(*self.prefix,"pin-final","--file",edit["details"]["video"],"--version","v02","--note","确认修音")
        current = self.cli("handoff")
        self.assertEqual(current["mode"],"picture_preserved")
        self.assertEqual(current["inherited_from"],prior["receipt"])
        self.assertEqual(current["ending_state"],prior["ending_state"])
        self.assertEqual(new["tail_sha256"],prior["tail"]["sha256"])
        self.assertNotEqual(current["video"]["sha256"],prior["video"]["sha256"])

    def test_repair_transcribes_target_and_exposes_neighboring_sound_at_master_times(self):
        (self.root/"brief.md").write_text("只修半秒，保留接点。\n目标对白：小二：请进！")
        self.start()
        segments = [{"text":word,"start":a,"end":b,"words":[]}
                    for a,b,word in [(0,.45,"慢点"),(.5,.98,"请进"),(1.05,1.6,"坐下")]]
        with patch("shortdrama.media.dialogue_audit.recognize",return_value=segments):
            edit=self.submit("film-editor",self.edit)
        job=self.cli(*self.prefix,"role-task")
        stamp=job["dialogue_audit"]
        self.assertEqual(stamp["scope_ms"],[500,1000])
        self.assertEqual(stamp["window_ms"],[0,2000])
        self.assertEqual([c["text"] for c in stamp["context"]],["慢点","坐下"])
        self.assertEqual(stamp["issues"],[])
        self.assertIn("00:00:00,500 --> 00:00:00,980",Path(stamp["subtitles"]["file"]).read_text())
        qc=self.submit("quality-reviewer",self.qc(edit))
        self.assertEqual(qc["details"]["dialogue"]["scope_ms"],[500,1000])

    def test_out_of_range_audio_picture_and_stale_base_are_rejected(self):
        self.start()
        base_edit = {"base_video_sha256": self.edit["base_video_sha256"], "frame_range":[12,24], "edit_notes":"外部候选"}
        self.submit("film-editor", dict(base_edit, video="base.mp4"), fail="separately from the base")
        self.cli("--repair", "earlier", "role-start", "--brief", "brief.md", "--start-frame", "0", "--end-frame", "12")
        packet = self.cli("--repair", "earlier", "role-task")
        tmp = self.root/"earlier.json"
        media.write_json(tmp, dict(self.edit, frame_range=[0,12]))
        result = self.cli("--repair", "earlier", "role-submit", "film-editor", "--task-id", packet["task_id"],
                          "--file", str(tmp), "--note", "different window")
        self.submit("film-editor", dict(base_edit, video=result["details"]["video"]), fail="outside the requested")
        other = self.root / "other.mp4"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-i", str(self.base), "-vf", "negate", "-c:a", "copy", str(other)])
        self.submit("film-editor", dict(base_edit, video=str(other)), fail="changed the picture")
        self.base.write_bytes(b"changed")
        self.cli(*self.prefix, "advance", fail="bound repair input changed")

    def test_competing_final_and_explicit_unpinned_base(self):
        self.cli("--episode","E02","--repair","before-pin","role-start","--brief","brief.md","--base-file","base.mp4",
                 "--start-frame","12","--end-frame","24")
        self.start()
        edit = self.submit("film-editor", self.edit)
        self.submit("quality-reviewer", self.qc(edit))
        self.cli("pin-final", "--file", "base.mp4", "--version", "v03", "--note", "另一次确认")
        self.assertEqual(self.cli(*self.prefix,"advance")["next_action"], "rebase_repair")
        self.cli(*self.prefix, "pin-final", "--file", edit["details"]["video"], "--version", "v04",
                 "--note", "不能覆盖另一轮定稿", fail="final changed")
        self.cli(*self.prefix, "dispatch", fail="Dialogue repair supports")
        self.cli(*self.prefix, "role-start", "--brief", "brief.md", "--start-frame", "11", "--end-frame", "24",
                 fail="already bound")
        self.cli("--repair", "bad", "role-start", "--brief","brief.md","--start-frame","45","--end-frame","90",
                 fail="valid [--start-frame")

    def test_repair_blocker_is_scoped_to_its_task_and_inputs(self):
        self.cli("role-start", "--brief", "brief.md")
        self.start()
        with patch("shortdrama.orchestration.role_flow.run_codex", return_value={"status": "blocked", "note": "缺替换混音"}):
            self.cli(*self.prefix, "role-run")
        self.assertEqual(self.cli(*self.prefix, "advance")["note"], "缺替换混音")
        self.assertNotIn("blocked", self.cli("role-task"))
        self.cli("--repair", "other", "role-start", "--brief", "brief.md", "--start-frame", "0", "--end-frame", "12")
        self.assertNotIn("blocked", self.cli("--repair", "other", "role-task"))
        (self.root / "brief.md").write_text("已指定新混音来源", encoding="utf-8")
        refreshed = self.cli(*self.prefix, "advance")
        self.assertEqual(refreshed["next_action"], "role_task")
        self.assertNotIn("blocked", refreshed["role_task"])

    def test_automatic_director_loads_exactly_two_skills_and_can_take_an_excerpt(self):
        self.start()
        longer = self.root / "alternate.wav"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i",
                       "sine=frequency=700:sample_rate=48000:duration=1", str(longer)])
        def director(directory, packet):
            if packet["role"] == "film-editor":
                data = dict(self.edit, replacement_audio=str(longer), replacement_start_sample=12000)
            else:
                data = self.qc({"details": packet["candidate"]})
            return {"status": "ready", "content": json.dumps(data), "note": "技术测试回执"}
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=director) as worker:
            result = self.cli(*self.prefix, "advance", "--run-roles")
        self.assertEqual(result["next_action"], "creator_approval")
        self.assertEqual([c.args[1]["role"] for c in worker.call_args_list], ["film-editor", "quality-reviewer"])
        self.assertTrue(all(c.args[1]["coordinator"] == "总导演" for c in worker.call_args_list))
        self.assertEqual(self.cli("overview")["finals"]["E01"]["version"], "v01")


if __name__ == "__main__":
    unittest.main()
