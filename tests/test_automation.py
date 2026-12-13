import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from shortdrama.platform import image_jobs
from shortdrama.orchestration import intake
from shortdrama.orchestration import pipeline
from shortdrama.core import production as media
from shortdrama.orchestration import role_flow as roles
from shortdrama.core import workflow as core
from tests import test_roles


class ProductionRequestTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.project = core.read_json(media.ROOT / "tests/fixtures/project.json")
        self.project["episode_target_seconds"] = 2
        media.write_json(self.root / "project.json", self.project)

    def cli(self, *args, fail=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = pipeline.main(["--project-dir", str(self.root), *args])
        self.assertEqual(code, 2 if fail else 0, err.getvalue())
        if fail:
            self.assertIn(fail, err.getvalue())
            return
        return json.loads(out.getvalue())

    def pin(self, ep="E0005"):
        try:
            ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        base = self.root / "base.mp4"
        media.execute(
            [
                ffmpeg,
                "-v",
                "error",
                "-y",
                "-f",
                "lavfi",
                "-i",
                "testsrc2=s=64x96:r=24:d=2",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=700:duration=2",
                "-c:v",
                "libx264",
                "-c:a",
                "aac",
                str(base),
            ]
        )
        self.cli("--episode", ep, "pin-final", "--file", str(base), "--version", "v01", "--note", "测试")
        return base

    def test_next_episode_request_resumes_same_brief_and_uses_pinned_handoff(self):
        self.pin()
        request = "承接第5集，制作第六集，保留已有分集节拍。"
        (self.root / "story").mkdir()
        (self.root / "story/E0006.md").write_text("已有草稿")
        result = self.cli("produce", request, "--open-only")
        self.assertEqual(result["episode"], "E0006")
        self.assertEqual(result["role_task"]["previous_handoff"]["version"], "v01")
        self.assertEqual(result["role_task"]["role"], "screenwriter")
        self.assertIn("story/E0006.md", Path(result["brief"]).read_text())
        self.assertTrue(self.cli("produce", request, "--open-only")["reused"])
        self.assertTrue(self.cli("produce", "继续", "--open-only")["reused"])
        self.assertEqual(
            self.cli("produce", "做第六集，换一个不同故事", "--open-only")["next_action"], "needs_input"
        )
        self.assertEqual(self.cli("produce", "做第六集及第七集", "--open-only")["next_action"], "needs_input")
        self.assertEqual(core.load_state(self.root, self.project)["operations"], {})

    def test_dialogue_fix_uses_unique_checked_cue_and_rejects_ambiguous_range(self):
        self.pin()
        srt = self.root / "checked.srt"
        srt.write_text(
            "1\n00:00:00,250 --> 00:00:00,500\n老李来了。\n\n2\n00:00:00,750 --> 00:00:01,000\n走吧。\n\n3\n00:00:01,250 --> 00:00:01,500\n走吧。\n"
        )
        state = core.load_state(self.root, self.project)
        state["finals"]["E0005"]["v01"]["dialogue"] = {
            "scope_ms": None,
            "subtitles": {"file": str(srt), "sha256": core.sha256(srt)},
        }
        core.write_state(self.root, state)
        request = "只把第五集的台词“老李来了”改成“老李到了”"
        result = self.cli("produce", request, "--open-only")
        self.assertEqual(result["role_task"]["selected_skills"], ["film-editor", "quality-reviewer"])
        self.assertEqual(result["role_task"]["inputs"]["dialogue_fix"]["frame_range"], [6, 12])
        self.assertIn("目标对白：老李到了", Path(result["brief"]).read_text())
        ambiguous = self.cli("produce", "只修第五集对白“走吧”的读音", "--open-only")
        self.assertEqual(ambiguous["next_action"], "needs_input")
        self.assertEqual(len(ambiguous["matches"]), 2)
        explicit = self.cli("produce", "把第五集0.75到1.0秒的台词改成“请走”", "--open-only")
        self.assertEqual(explicit["role_task"]["inputs"]["dialogue_fix"]["frame_range"], [18, 24])
        self.assertNotIn("E0006", core.load_state(self.root, self.project).get("role_workflows", {}))

    def test_archived_audio_word_clock_and_replacement_mix_open_the_scoped_order(self):
        self.pin()
        clip = self.root / "replacement.wav"
        media.execute(
            [
                media.tool("ffmpeg"),
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=300:duration=0.5",
                str(clip),
            ]
        )
        words = [
            {"text": text, "start": a, "end": b}
            for text, a, b in [("他", 0, 0.2), ("来", 0.25, 0.5), ("了", 0.5, 0.75), ("吗", 0.8, 1)]
        ]
        seg = [{"text": "他来了吗", "start": 0, "end": 1, "words": words}]
        with patch("shortdrama.media.dialogue_audit.extract", return_value=(2000, [0, 2000], seg, "fixture")):
            result = self.cli(
                "produce", "把第五集对白“来了”改成“走了”", "--replacement-audio", str(clip), "--open-only"
            )
        change = result["role_task"]["inputs"]["dialogue_fix"]
        self.assertEqual(change["frame_range"], [6, 18])
        self.assertEqual(change["replacement_audio"]["sha256"], core.sha256(clip))

    def test_free_form_director_routing_cannot_invent_target_words(self):
        reply = {
            "status": "ready",
            "note": "意图测试",
            "content": json.dumps({"route": "dialogue_fix", "target": "凭空编的台词"}),
        }
        with patch("shortdrama.orchestration.role_flow.run_codex", return_value=reply):
            self.cli(
                "produce", "帮演员处理那一处念得太快的地方", "--open-only", fail="quote the user's request"
            )
        self.assertFalse(core.load_state(self.root, self.project).get("role_workflows"))

    def art_stage(self):
        self.cli("produce", "做第一集，窗边有个杯子", "--open-only")
        for role, name, content in [
            ("screenwriter", "fixture.md", "## [1] 窗边\n分镜节拍：1 看到杯子\n"),
            (
                "director",
                "fixture.json",
                json.dumps(
                    {
                        "scenes": [
                            {
                                "scene": 1,
                                "purpose": "看到杯子",
                                "blocking": "窗边",
                                "sound": "静默",
                                "handoff": "杯沿",
                                "av_beats": [{"weight": 1, "picture": "杯沿亮起", "sound": "静默", "dialogue": []}],
                            }
                        ]
                    }
                ),
            ),
        ]:
            job = self.cli("--episode", "E01", "role-task")
            (self.root / name).write_text(content)
            self.cli(
                "--episode",
                "E01",
                "role-submit",
                role,
                "--task-id",
                job["task_id"],
                "--file",
                name,
                "--note",
                "fixture",
            )
        return self.cli("--episode", "E01", "role-task")

    def request_image(self, packet, refs=None):
        path = self.root / "requests.json"
        media.write_json(
            path,
            {
                "image_requests": [
                    {"asset": "杯@v01", "kind": "prop", "prompt": "白底蓝杯", "references": refs or []}
                ]
            },
        )
        self.cli(
            "--episode",
            "E01",
            "role-submit",
            "art-director",
            "--task-id",
            packet["task_id"],
            "--file",
            str(path),
            "--note",
            "需新道具",
        )
        return self.cli("--episode", "E01", "role-task")

    def test_generation_review_and_sync_are_separate_and_restart_recovers_durable_reply(self):
        first = self.art_stage()
        generated = self.root / "generated"
        session = "81ae82aa-e37a-4d49-a410-e408103dcf4a"
        reference = self.root / "style.png"
        reference.write_bytes((media.ROOT / "tests/fixtures/sample-frame.png").read_bytes())
        with patch("shortdrama.platform.image_jobs.generated_root", return_value=generated):
            req = self.request_image(first, ["style.png"])
            self.assertEqual(req["stage"], "image_generation")
            ledger = core.load_state(self.root, self.project)
            job = image_jobs.find(ledger, "E01", req["job_id"])
            image_jobs.reserve(self.root, ledger, "E01", job)
            (generated / session).mkdir(parents=True)
            path = generated / session / "new.png"
            path.write_bytes(reference.read_bytes())
            receipt = image_jobs.result_path(self.root, "E01", job)
            receipt.parent.mkdir(parents=True, exist_ok=True)
            image_jobs.bind_session(self.root, receipt, session)
            media.write_json(
                receipt, {"status": "ready", "content": json.dumps({"file": str(path)}), "note": "已生成"}
            )
            with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=AssertionError("duplicate generation")):
                self.cli("--episode", "E01", "role-run")
            next_job = self.cli("--episode", "E01", "role-task")
            self.assertEqual((next_job["role"], next_job["stage"]), ("art-director", "role"))
            c = next_job["image_candidates"][0]
            self.assertTrue(Path(c["image"]["file"]).is_file())
            self.assertEqual(c["references"][0]["sha256"], core.sha256(reference))
            self.assertNotIn(
                "art-director", core.load_state(self.root, self.project)["role_workflows"]["E01"]["accepted"]
            )
            manifest = self.root / "art.json"
            media.write_json(
                manifest,
                {"assets": [{"id": "杯@v01", "kind": "prop", "look": "蓝杯", "files": [c["image"]["file"]]}]},
            )
            self.cli(
                "--episode",
                "E01",
                "role-submit",
                "art-director",
                "--task-id",
                first["task_id"],
                "--file",
                str(manifest),
                "--note",
                "stale",
                fail="stale",
            )
            self.cli(
                "--episode",
                "E01",
                "role-submit",
                "art-director",
                "--task-id",
                next_job["task_id"],
                "--file",
                str(manifest),
                "--note",
                "杯沿缸体正确",
            )
            self.assertEqual(self.cli("--episode", "E01", "role-task")["role"], "cinematographer")

    def test_new_image_attempt_rejects_old_session_but_legacy_inflight_recovers(self):
        first = self.art_stage()
        req = self.request_image(first)
        ledger = core.load_state(self.root, self.project)
        job = image_jobs.find(ledger, "E01", req["job_id"])
        sid = "81ae82aa-e37a-4d49-a410-e408103dcf4a"
        generated = self.root / "generated"
        (generated / sid).mkdir(parents=True)
        old_output = generated / sid / "output.png"
        old_output.write_bytes((media.ROOT / "tests/fixtures/sample-frame.png").read_bytes())
        receipt = image_jobs.result_path(self.root, "E01", job)
        with patch("shortdrama.platform.image_jobs.generated_root", return_value=generated):
            image_jobs.reserve(self.root, ledger, "E01", job)
            media.write_json(receipt, {"status": "ready", "content": json.dumps({"file": str(old_output)})})
            image_jobs.bind_session(self.root, receipt, sid)
            with self.assertRaisesRegex(core.WorkflowError, "pre-existing"):
                image_jobs.collect(self.root, ledger, "E01", job)
            del job["session_scope"]
            job.update(session=sid, existing=["another.png"])
            media.write_json(self.root / "role-work/director-session.json",
                             {"project_dir": str(self.root), "thread_id": sid})
            with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=AssertionError("duplicate generation")):
                file = image_jobs.collect(self.root, ledger, "E01", job)
            self.assertEqual(file["sha256"], core.sha256(old_output))

    def test_one_request_drives_all_roles_image_review_and_final_rework(self):
        seen = []
        session = "81ae82aa-e37a-4d49-a410-e408103dcf4a"
        generated = self.root / "generated"
        source = media.ROOT / "tests/fixtures/sample-frame.png"
        candidate = None

        def director(directory, packet):
            nonlocal candidate
            role = packet["role"]
            seen.append((role, packet["stage"]))
            if role == "screenwriter":
                data = "## [1] 清晨\n分镜节拍：1 咖啡杯\n"
            elif role == "director":
                data = {
                    "scenes": [
                        {
                            "scene": 1,
                            "purpose": "看见杯子",
                            "blocking": "桌面",
                            "sound": "静默",
                            "handoff": "杯沿",
                            "av_beats": [{"weight": 1, "picture": "杯沿亮起", "sound": "静默", "dialogue": []}],
                        }
                    ]
                }
            elif packet["stage"] == "image_generation":
                image_jobs.bind_session(directory, Path(packet["reply_file"]), session)
                (generated / session).mkdir(parents=True)
                image = generated / session / "new.png"
                image.write_bytes(source.read_bytes())
                data = {"file": str(image)}
            elif role == "art-director" and not packet.get("image_candidates"):
                data = {"image_requests": [{"asset": "杯@v01", "kind": "prop", "prompt": "咖啡杯"}]}
            elif role == "art-director":
                candidate = packet["image_candidates"][0]
                data = {
                    "assets": [
                        {
                            "id": "杯@v01",
                            "kind": "prop",
                            "look": "定稿咖啡杯",
                            "files": [candidate["image"]["file"]],
                        }
                    ]
                }
            elif role == "cinematographer":
                shot = core.read_json(media.ROOT / "tests/fixtures/shots.json")["shots"][0]
                shot.update(
                    asset_ids=["杯@v01"],
                    schedule={"after": [], "assets_ready": True},
                    planned_edit_seconds=2,
                    references=[{"file": candidate["image"]["file"]}],
                    render_mode="still",
                    audio={},
                    subtitle="",
                )
                data = {
                    "schema_version": "0.2",
                    "episode_id": "E01",
                    "project_id": self.project["project_id"],
                    "shots": [shot],
                    "edit_order": [core.shot_key(shot)],
                }
            elif role == "film-editor":
                delivery = packet["review_package"]
                folder = Path(delivery["directory"])
                data = {
                    "base_manifest_sha256": delivery["manifest_sha256"],
                    "video": str(folder / "video.mp4"),
                    "subtitles": str(folder / "subtitles.srt"),
                    "timeline": str(folder / "render.json"),
                    "edit_notes": "回放 " + str(len(seen)),
                }
            else:
                revise = seen.count((role, "role")) == 1
                data = {
                    "video_sha256": packet["candidate"]["video_sha256"],
                    "decision": "revise" if revise else "pass",
                    "checks": {
                        k: {
                            "status": "fail" if revise and k == "delivery" else "pass",
                            "evidence": "回放已检",
                        }
                        for k in ("story", "picture", "sound", "continuity", "delivery")
                    },
                    "findings": [
                        {"owner": "film-editor", "location": "片尾", "issue": "复看", "fix": "核对尾部"}
                    ]
                    if revise
                    else [],
                    "ending_state": [{"kind": "prop", "name": "杯", "frame": 47, "state": "在桌上"}],
                }
            return {
                "status": "ready",
                "content": data if isinstance(data, str) else json.dumps(data),
                "note": "测试交接",
            }

        with (
            patch("shortdrama.orchestration.role_flow.run_codex", side_effect=director),
            patch("shortdrama.platform.image_jobs.generated_root", return_value=generated),
        ):
            result = self.cli("produce", "做第一集，静物咖啡杯", "--size", "64x96")
        self.assertEqual(result["next_action"], "creator_approval")
        self.assertEqual(seen.count(("art-director", "image_generation")), 1)
        self.assertEqual(seen.count(("film-editor", "role")), 2)
        ledger = core.load_state(self.root, self.project)
        self.assertEqual(
            ledger["role_workflows"]["E01"]["accepted"]["art-director"]["details"]["selected_image_jobs"],
            [candidate["job_id"]],
        )
        self.assertEqual(ledger["operations"], {})
        self.assertFalse(ledger.get("current_final"))

    def test_uncertain_image_never_resubmitted_by_watch_and_external_result_rejoins_owner(self):
        req = self.request_image(self.art_stage())
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=core.WorkflowError("lost receipt")) as provider:
            result = self.cli("--episode", "E01", "advance", "--watch", "--run-roles")
            self.assertEqual(result["next_action"], "role_blocked")
            self.assertEqual(provider.call_count, 1)
            self.cli("--episode", "E01", "role-run")
            self.assertEqual(provider.call_count, 1)
        src = media.ROOT / "tests/fixtures/sample-frame.png"
        self.cli(
            "--episode",
            "E01",
            "image-result",
            "--job",
            req["job_id"],
            "--file",
            str(src),
            "--note",
            "已找回原始文件",
        )
        self.assertEqual(self.cli("--episode", "E01", "role-task")["stage"], "role")

    def test_provider_resolution_and_gemini_host_image_handoff(self):
        with patch.dict("os.environ", {"ANTIGRAVITY_AGENT": "1"}, clear=True):
            self.assertEqual(roles.resolve_provider(self.root), "gemini")
            self.assertEqual(roles.resolve_provider(self.root, explicit="codex"), "codex")
        with patch.dict("os.environ", {"CODEX_HOME": "/tmp/codex"}, clear=True):
            self.assertEqual(roles.resolve_provider(self.root), "codex")
            self.assertEqual(roles.resolve_provider(self.root, explicit="gemini"), "gemini")
        with patch.dict("os.environ", {"SHORTDRAMA_PROVIDER": "gemini", "CODEX_HOME": "/tmp/codex"}, clear=True):
            self.assertEqual(roles.resolve_provider(self.root, for_subprocess=True), "gemini")

        req = self.request_image(self.art_stage())
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=AssertionError("should not invoke codex under gemini")):
            handed = self.cli("--provider", "gemini", "--episode", "E01", "advance", "--run-roles")
        self.assertEqual(handed["next_action"], "role_task")
        self.assertEqual(handed["provider"], "gemini")
        self.assertEqual(handed["role_task"]["stage"], "image_generation")

        src = media.ROOT / "tests/fixtures/sample-frame.png"
        job = self.cli(
            "--episode",
            "E01",
            "image-result",
            "--job",
            req["job_id"],
            "--file",
            str(src),
            "--provider",
            "gemini",
            "--note",
            "Antigravity Gemini 内置生图交付",
        )
        self.assertEqual(job["origin"], "gemini_image_gen")
        self.assertEqual(job["provider"], "gemini")
        receipt = core.read_json(Path(job["receipt"]["file"]))
        self.assertEqual(receipt["source"], "gemini_image_gen")
        self.assertEqual(receipt["provider"], "gemini")
        resumed = self.cli("--provider", "gemini", "--episode", "E01", "role-task")
        self.assertEqual(resumed["stage"], "role")
        self.assertEqual(resumed["provider"], "gemini")
        self.assertEqual(len(resumed["image_candidates"]), 1)

        # 普通角色工单（stage == "role"）通过 project.json 的 director_provider 交接给 Gemini 宿主，不调用 codex
        self.project["director_provider"] = "gemini"
        media.write_json(self.root / "project.json", self.project)
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=AssertionError("should not invoke codex under project gemini")):
            role_handed = self.cli("--episode", "E01", "advance", "--run-roles")
        self.assertEqual(role_handed["next_action"], "role_task")
        self.assertEqual(role_handed["provider"], "gemini")
        self.assertEqual(role_handed["role_task"]["stage"], "role")
        self.assertEqual(role_handed["role_task"]["role"], "art-director")

        # intake.classify 在 gemini 下：明确请求仍走本地规则，模糊请求直接 clarify 不调用 codex
        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=AssertionError("should not invoke codex for gemini intake")):
            self.assertEqual(intake.classify(self.root, "做第一集，静物咖啡杯", project=self.project)["route"], "new_episode")
            ambiguous = intake.classify(self.root, "看看这段怎么处理比较好", project=self.project)
            self.assertEqual(ambiguous["route"], "clarify")

        # 非法 director_provider 必须报错
        with self.assertRaises(core.WorkflowError):
            roles.resolve_provider(self.root, explicit="unknown_backend")
        with self.assertRaises(core.WorkflowError):
            roles.resolve_provider(self.root, project={"director_provider": "invalid"})

    def test_image_result_without_provider_does_not_misattribute_from_host_env(self):
        req = self.request_image(self.art_stage())
        src = media.ROOT / "tests/fixtures/sample-frame.png"
        # 即使运行在 ANTIGRAVITY_AGENT=1 环境下，未传 --provider 也不应误标为 gemini_image_gen
        with patch.dict("os.environ", {"ANTIGRAVITY_AGENT": "1"}):
            job = self.cli(
                "--episode",
                "E01",
                "image-result",
                "--job",
                req["job_id"],
                "--file",
                str(src),
                "--note",
                "找回外部原图",
            )
        self.assertEqual(job["origin"], "supplied_image_result")
        self.assertNotIn("provider", job)
        receipt = core.read_json(Path(job["receipt"]["file"]))
        self.assertEqual(receipt["source"], "supplied_image_result")
        self.assertIsNone(receipt["provider"])


class ReworkTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_roles.RoleFlowTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.fixture.preproduce()

    def drive(self, limit, repeat=False):
        calls = []

        def director(directory, job):
            calls.append(job["role"])
            if job["role"] == "film-editor":
                base = Path(job["review_package"]["directory"])
                content = {
                    "base_manifest_sha256": job["review_package"]["manifest_sha256"],
                    "video": str(base / "video.mp4"),
                    "subtitles": str(base / "subtitles.srt"),
                    "timeline": str(base / "render.json"),
                    "edit_notes": "回看停顿 " + str(len(calls)),
                }
            else:
                revise = repeat or len(calls) == 2
                content = {
                    "video_sha256": job["candidate"]["video_sha256"],
                    "decision": "revise" if revise else "pass",
                    "checks": {
                        k: {
                            "status": "fail" if k == "continuity" and revise else "pass",
                            "evidence": "核对结尾",
                        }
                        for k in ("story", "picture", "sound", "continuity", "delivery")
                    },
                    "findings": [
                        {"owner": "film-editor", "location": "片尾", "issue": "停顿", "fix": "复看收音"}
                    ]
                    if revise
                    else [],
                }
            return {"status": "ready", "content": json.dumps(content), "note": "核对工单"}

        with patch("shortdrama.orchestration.role_flow.run_codex", side_effect=director):
            result = self.fixture.cli(
                "advance",
                "--watch",
                "--run-roles",
                "--poll-seconds",
                "1",
                "--max-reworks",
                str(limit),
                "--size",
                "64x96",
            )
        return calls, result

    def test_revise_runs_the_editor_and_reviewer_again_in_same_watch(self):
        calls, result = self.drive(3)
        self.assertEqual(calls, ["film-editor", "quality-reviewer"] * 2)
        self.assertEqual(result["next_action"], "creator_approval")
        self.assertFalse(core.load_state(self.fixture.root, self.fixture.project).get("current_final"))

    def test_manual_effort_at_a_stop_is_explicit_and_repolling_does_not_double_count(self):
        _, result = self.drive(3)
        again = self.fixture.cli("advance", "--watch", "--run-roles", "--size", "64x96")
        self.assertEqual(result["stop_id"], again["stop_id"])
        stops = self.fixture.cli("overview")["production_stops"]["E01"]["episode"]
        self.assertEqual(len(stops), 1)
        self.assertIsNone(stops[0]["manual_minutes"])
        self.fixture.cli("work-log", "--stop", result["stop_id"], "--minutes", "4", "--note", "实看精剪片尾")
        self.fixture.cli(
            "pin-final", "--version", "v01", "--file", result["candidate"]["video"], "--note", "确认"
        )
        stop = self.fixture.cli("overview")["production_stops"]["E01"]["episode"][0]
        self.assertEqual(stop["manual_minutes"], 4)
        self.assertIn("closed_at", stop)

    def test_repeated_unchanged_failure_stops_with_pending_owner(self):
        calls, result = self.drive(3, repeat=True)
        self.assertEqual(len(calls), 4)
        self.assertEqual(result["next_action"], "rework_needs_attention")
        self.assertEqual(self.fixture.cli("role-task")["role"], "film-editor")
