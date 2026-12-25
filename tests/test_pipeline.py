import copy
import io
import json
from contextlib import redirect_stdout
from pathlib import Path
import tempfile
from concurrent.futures import ThreadPoolExecutor
from threading import Event
import unittest
from unittest.mock import patch

from shortdrama.platform import novel_batch
from shortdrama.orchestration import pipeline as pipe
from shortdrama.core import production as media
from shortdrama.core import workflow as core


class PipelineTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.project = {"schema_version": "0.2", "project_id": "test", "episode_target_seconds": 2,
                        "generator": "jimeng-novel", "canvas_project_id": "123", "team_id": "0",
                        "generation_authorization": {"approved": True, "scope": ["*"],
                        "approval_ref": "test batch", "credit_cap": 8}}
        shot = core.read_json(media.ROOT / "tests/fixtures/shots.json")["shots"][0]
        self.shots = []
        for index, name in enumerate(("A", "B", "C"), 1):
            current = copy.deepcopy(shot)
            current.update(shot_id=name, novel_node_id=str(index), references=[], audio={}, planned_edit_seconds=1,
                           video_request={"prompt": name, "modelId": "model", "duration": 4, "resolution": "720p",
                                          "references": []}, schedule={"assets_ready": True, "after": []})
            self.shots.append(current)
        self.shots[1]["schedule"]["after"] = [{"shot": "A@v01", "kind": "state", "check": "hand position"}]
        self.ep = {"schema_version": "0.2", "project_id": "test", "episode_id": "E01", "shots": self.shots}
        self.save()
        self.state = core.load_state(self.root, self.project)
        self.calls = []

    def save(self):
        media.write_json(self.root / "project.json", self.project)
        media.write_json(self.root / "shots.json", self.ep)

    def cli(self, *args):
        with redirect_stdout(io.StringIO()) as output:
            self.assertEqual(pipe.main(["--project-dir", str(self.root), *args]), 0)
        return json.loads(output.getvalue())

    def envelope(self, command, items, **fields):
        return {"context": {"projectId": "123", "teamId": "0", "command": command},
                "status": "success", "data": dict(items=items, **fields)}

    def platform(self, directory, project_id, team_id, args, partial=False):
        ids = [args[i + 1] for i, arg in enumerate(args) if arg == "--node-id"]
        cmd = " ".join(args[:2])
        if cmd == "model describe":
            return self.envelope(cmd, [], type="video", modelId=args[2], durations={"min": 1, "max": 30},
                                 resolutions=["720p"], usages=["reference", "firstFrame", "lastFrame"], referenceLimits={"total": 10})
        self.calls.append((cmd, ids))
        if cmd == "node list":
            assert "--node-id" not in args
            ids = [s["novel_node_id"] for s in self.shots]
            return self.envelope(cmd, [{"nodeId": n, "type": "video", "state": {"status": "ready"},
                                        "config": {"generation": self.shots[int(n)-1]["video_request"]}} for n in ids])
        if cmd == "credit estimate":
            return self.envelope(cmd, [{"nodeId": n, "type": "video", "modelId": "model",
                                       "estimatedCredits": 4, "priceStatus": "available"} for n in ids],
                                 unknownCount=0, total=4*len(ids), balance=20)
        if cmd == "node run":
            disk = core.load_state(self.root, self.project)
            self.assertEqual(sum(core.credits(r["reserved_credits"]) for r in disk["operations"].values()), 4*len(ids))
            return self.envelope(cmd, [{"nodeId": n, "threadId": "t"+n, "runId": "r"+n} for n in ids])
        raise AssertionError(cmd)

    def test_plans_only_explicit_independent_shots_and_validates_graph(self):
        self.ep["edit_order"] = ["B@v01", "C@v01", "A@v01"]
        self.save()
        self.assertEqual(self.cli("plan")["ready"], ["C@v01", "A@v01"])
        self.assertFalse((self.root / "state.json").exists())
        self.shots[1]["schedule"]["after"][0]["shot"] = "A@old"
        self.assertIn("A@old", pipe.build_plan(self.root, self.project, self.ep, self.state)["items"][0]["reasons"][0])
        self.shots[1]["schedule"]["after"][0]["shot"] = "A@v01"
        self.shots[0]["schedule"]["after"] = [{"shot": "B@v01", "kind": "frame", "check": "pose"}]
        cyclic = pipe.build_plan(self.root, self.project, self.ep, self.state)
        self.assertEqual(cyclic["ready"], ["C@v01"])
        for key in ("A@v01", "B@v01"):
            self.assertIn("Cyclic", cyclic["storyboard_issues"][key])
        del self.shots[0]["schedule"]
        self.assertNotIn("A@v01", pipe.build_plan(self.root, self.project, self.ep, self.state)["ready"])

    def test_continuity_group_requires_prior_frame_or_state_link(self):
        (self.root / "plate.png").write_bytes(b"empty plate")
        snapshot = {"schema_version": "1", "group": "SC02-wall", "stage": "wall",
                    "empty_plate": {"asset": "wall@v01", "file": "plate.png", "sha256": core.sha256(self.root / "plate.png")},
                    "wardrobe": "day", "time_of_day": "afternoon",
                    "start": {"characters": {"actor_a": {"x": 0.0, "y": 0.0, "yaw_deg": 0}}, "props": {},
                              "camera": {"position": [0.0, -4.0, 1.4], "target": [0.0, 0.0, 1.4], "lens_mm": 32}},
                    "end": {"characters": {"actor_a": {"x": 0.0, "y": 0.0, "yaw_deg": 0}}, "props": {},
                            "camera": {"position": [0.0, -4.0, 1.4], "target": [0.0, 0.0, 1.4], "lens_mm": 32}}}
        def plan():
            return pipe.build_plan(self.root, self.project, self.ep, self.state)

        for shot in self.shots[:2]:
            path = shot["shot_id"] + ".json"
            media.write_json(self.root / path, dict(snapshot, shot=core.shot_key(shot)))
            shot["schedule"].update(group="SC02-wall", stage_snapshot=path)
        original = plan()["items"][0]["inputs"]
        snapshot["end"]["camera"]["lens_mm"] = 60
        media.write_json(self.root / "A.json", dict(snapshot, shot="A@v01"))
        self.assertNotEqual(original, plan()["items"][0]["inputs"])
        with self.assertRaisesRegex(core.WorkflowError, "inputs changed"):
            core.check_targets(self.root, self.project, self.ep, self.state, [self.shots[0]], {"A@v01": original})
        self.shots[1]["schedule"]["after"][0]["kind"] = "state"
        current = plan()["items"][0]["inputs"]
        tail = self.root / "tail.png"
        tail.write_bytes(b"reviewed tail")
        take = self.root / "take.mp4"
        take.write_bytes(b"reviewed video")
        self.state["selected"]["A"] = {"revision": "v01", "sha256": core.sha256(take), "file": str(take)}
        self.state["reviews"] = {"A@v01": dict(self.state["selected"]["A"], decision="approve", id="review",
                                                 tail=str(tail), tail_sha256=core.sha256(tail), inputs=current)}
        self.assertEqual(plan()["items"][1]["status"], "waiting")
        self.shots[1]["references"] = [{"file": str(tail), "novel_resource_id": "123"}]
        self.shots[1]["video_request"]["references"] = [{"usage": "reference", "ref": "resource:123"}]
        self.assertIn("B@v01", plan()["ready"])
        self.shots[1]["video_request"]["references"][0]["usage"] = "lastFrame"
        self.assertNotIn("B@v01", plan()["ready"])
        self.shots[1]["schedule"]["after"] = []
        self.assertIn("Continuity group SC02-wall", plan()["storyboard_issues"]["B@v01"])
        self.assertEqual(plan()["ready"], ["C@v01"])
        core.check_targets(self.root, self.project, self.ep, self.state, [self.shots[2]])
        with self.assertRaisesRegex(core.WorkflowError, "not ready"):
            core.check_targets(self.root, self.project, self.ep, self.state, [self.shots[0]])
        self.shots[1]["schedule"]["group"] = "  "
        self.assertIn("schedule.group", plan()["storyboard_issues"]["B@v01"])

    def test_plan_checks_canvas_and_exact_final_handoff_without_writing_state(self):
        video = self.root / "final.mp4"
        video.write_bytes(b"test final")
        tail = self.root / "tail.png"
        tail.write_bytes(b"test tail")
        final = {
            "file": str(video), "sha256": core.sha256(video), "frames": 48, "seconds": 2,
            "tail": str(tail), "tail_sha256": core.sha256(tail), "last_frame": 47,
        }
        handoff = self.root / "handoff.json"
        media.write_json(handoff, {
            "episode_id": "E01", "version": "v03", "frames": 48,
            "video": {"file": str(video), "sha256": final["sha256"]},
            "tail": {"file": str(tail), "sha256": final["tail_sha256"], "frame": 47},
        })
        self.state["current_final"] = {"E01": "v03"}
        self.state["finals"] = {"E01": {"v03": final}}
        self.state["episode_handoffs"] = {"E01": {"v03": {
            "episode_id": "E01", "version": "v03", "file": str(handoff), "sha256": core.sha256(handoff),
        }}}
        binding = {"project_id": "123", "team_id": "0"}
        self.state["video_nodes"] = {
            "A@v00": dict(binding, episode_id="E01", node_id="41", key="E01/A-old"),
            "A@v01": dict(binding, episode_id="E01", node_id="42", key="E01/A"),
            "B@v00": dict(binding, episode_id="E02", node_id="43", key="E02/B-old"),
        }
        core.write_state(self.root, self.state)
        saved = (self.root / "state.json").read_bytes()
        rows = [
            {"nodeId": "41", "key": "E01/A-old", "type": "video", "status": "ready", "state": {"status": "ready"}},
            {"nodeId": "42", "key": "E01/A", "type": "video", "status": "succeeded",
             "state": {"status": "succeeded", "runId": "run", "selectedAssetId": "asset"}},
        ]
        with patch("shortdrama.platform.novel_batch.call", return_value=self.envelope("node list", rows)) as call:
            local = self.cli("plan")
            call.assert_not_called()
            live = self.cli("plan", "--check-canvas")
            call.assert_called_once_with(self.root, "123", "0", [
                "node", "list", "--type", "video", "--config", "--limit", "100",
                "--key", "E01/A-old", "--key", "E01/A",
            ])
        self.assertNotIn("canvas_readback", local)
        self.assertEqual(live["superseded_nodes"], [
            {"shot": "A@v00", "replacement": "A@v01", "has_local_operation": False},
        ])
        self.assertEqual([(row["shot"], row["status"], row["in_edit_order"], row["has_run"])
                          for row in live["canvas_readback"]],
                         [("A@v00", "ready", False, False), ("A@v01", "succeeded", True, True)])
        self.assertEqual(live["ready"], local["ready"])
        self.assertTrue(live["final"]["verified"])
        self.assertEqual(live["final"]["handoff"]["status"], "verified")
        handoff.write_text("{}")
        self.assertEqual(self.cli("plan")["final"]["handoff"]["status"], "needs_check")
        self.assertEqual((self.root / "state.json").read_bytes(), saved)

    def test_missing_cli_dependency_reports_repair_on_partial_calls(self):
        payload = {"status":"error", "error":{"code":"DEPENDENCY_MISSING"}}
        with patch("shortdrama.platform.novel_batch.subprocess.run") as run:
            run.return_value.stdout = json.dumps(payload)
            run.return_value.returncode = 1
            with self.assertRaisesRegex(core.WorkflowError, "DEPENDENCY_MISSING.*JIMENG_NOVEL_NODE"):
                novel_batch.invoke(self.root, ["node", "run"], partial=True)
            run.assert_called_once()

    def test_audit_credits_pages_in_original_space_without_touching_the_ledger(self):
        key = "A@v01"
        self.state["operations"][key] = {"generator":"jimeng-novel", "project_id":"123", "team_id":"8",
                "thread_id":"t", "generation_id":"r", "submitted_at":"2026-12-01T18:00:00+00:00",
                "reserved_credits":"7", "actual_credits":None}
        core.write_state(self.root, self.state)
        saved = (self.root / "state.json").read_bytes()
        row = {"projectId":"123", "threadId":"t", "runId":"r", "status":"deducted",
               "preDeducted":0, "deducted":7, "returned":0}

        def page(items, more=False):
            return {"context":{"command":"credit runs", "projectId":None, "teamId":"8"},
                    "status":"success", "data":{"items":items, "hasMore":more, "team_id":"8",
                                               "nextCursor":"p2" if more else None}}

        with patch("shortdrama.platform.novel_batch.invoke", side_effect=[page([dict(row, projectId="555")],True),
                                                     page([row])]) as cli:
            report = self.cli("audit-credits", "--shot", key)
            self.assertEqual(report["status"], "found")
            self.assertEqual(report["billing"]["deducted"], "7")
            self.assertEqual(report["date"], "2026-12-02")
            self.assertEqual(cli.call_args.args[1][-4:], ["--cursor","p2","--team-id","8"])
        with patch("shortdrama.platform.novel_batch.invoke", return_value=page([dict(row,threadId="other")])):
            self.assertEqual(self.cli("audit-credits","--shot",key)["status"], "not_found")
        with patch("shortdrama.platform.novel_batch.invoke", return_value=page([row,row])), self.assertRaisesRegex(core.WorkflowError, "Ambiguous"):
            novel_batch.audit_credits(self.root, self.state, key)
        with patch("shortdrama.platform.novel_batch.invoke", return_value=page([],True)), self.assertRaisesRegex(core.WorkflowError, "cursor"):
            novel_batch.audit_credits(self.root, self.state, key)
        self.assertEqual((self.root / "state.json").read_bytes(), saved)

    def test_mixed_scheduled_batch_only_prices_ready_shots(self):
        for name in ("D", "E", "F"):
            self.shots.append(dict(copy.deepcopy(self.shots[0]), shot_id=name))
        self.ep["production_policy"] = {"version": "3", "visual": "2d"}
        for shot in self.shots:
            shot["cast"] = {"initial": [], "visible": []}
        self.shots[1]["schedule"]["after"][0]["cut"] = "scene_change"
        self.shots[3].update(render_mode="still", references=[{"file": "plate.png"}])
        (self.root / "plate.png").write_bytes(b"plate")
        self.save()
        take = self.root / "take.mp4"
        take.write_bytes(b"fixture")
        ref = {"file": str(take), "sha256": core.sha256(take)}
        self.state["operations"] = {"A@v01": {"phase": "submitted", "submit_id": "original"},
                                    "C@v01": {"phase": "quoted"}}
        self.state["local_results"] = {"E@v01": ref, "F@v01": ref}
        self.state["selected"]["E"] = dict(ref, revision="v01")
        identity = pipe.build_plan(self.root, self.project, self.ep, self.state)["items"][4]["inputs"]
        self.state["reviews"] = {"E@v01": dict(ref, decision="approve", inputs=identity, id="approved",
                                              tail=str(take), tail_sha256=ref["sha256"])}
        core.write_state(self.root, self.state)
        for command in ("quote", "run"):
            with self.subTest(command=command), patch.object(core, "execute_step", return_value={"phase": "quoted"}) as step:
                if command == "quote":
                    with redirect_stdout(io.StringIO()) as out:
                        self.assertEqual(core.main(["--project-dir", str(self.root), "quote", "--all"]), 0)
                    result = json.loads(out.getvalue())
                else:
                    result = core.execute_batch(command, self.root, self.project, self.ep, self.state)
                step.assert_called_once()
                self.assertEqual(step.call_args.args[-1]["shot_id"], "C")
                self.assertEqual([r["status"] for r in result["items"]],
                                 ["skipped", "skipped", "processed", "skipped", "skipped", "skipped"])
                self.assertEqual([r["plan_status"] for r in result["items"] if "plan_status" in r],
                                 ["waiting", "local_still", "approved", "await_review"])
                self.assertEqual(self.state["operations"]["A@v01"]["submit_id"], "original")
        with self.assertRaisesRegex(core.WorkflowError, "not ready"):
            core.check_targets(self.root, self.project, self.ep, self.state, [self.shots[1]])

    def test_direct_batch_rechecks_after_pricing(self):
        from shortdrama.orchestration import pipeline
        for change in ("revoke", "scope", "cap", "prompt", "reference", "canvas"):
            with self.subTest(change=change):
                self.calls.clear()
                ref = self.root / "frame.png"
                ref.write_bytes(b"first")
                self.shots[0]["references"] = [{"file": ref.name, "novel_resource_id": "12"}]
                self.shots[0]["video_request"]["references"] = [{"ref": "resource:12", "usage": "firstFrame"}]
                self.save()

                def during_quote(*args, **kwargs):
                    reply = self.platform(*args, **kwargs)
                    if args[3][:2] == ["credit", "estimate"]:
                        config, sheet = copy.deepcopy((self.project, self.ep))
                        auth = config["generation_authorization"]
                        if change == "revoke":
                            auth["approved"] = False
                        elif change == "scope":
                            auth["scope"] = ["A@v01"]
                        elif change == "cap":
                            auth["credit_cap"] = 7
                        elif change == "canvas":
                            config["canvas_project_id"] = "456"
                        elif change == "reference":
                            ref.write_bytes(b"changed")
                        else:
                            sheet["shots"][0]["video_request"]["prompt"] = "changed"
                        media.write_json(self.root / "project.json", config)
                        media.write_json(self.root / "shots.json", sheet)
                    return reply

                with patch("shortdrama.platform.novel_batch.call", side_effect=during_quote):
                    with self.assertRaises(core.WorkflowError):
                        pipeline.dispatch(self.root, self.project, self.ep, self.state, 2)
                self.assertTrue(any(c == "credit estimate" for c, _ in self.calls))
                self.assertFalse(any(c == "node run" for c, _ in self.calls))
                self.assertFalse(self.state["operations"])
                self.assertFalse(core.load_state(self.root, self.project)["operations"])

    def test_missing_selection_blocks_only_descendants(self):
        path = self.root / "review.mp4"
        path.write_bytes(b"reviewed")
        ref = {"file": str(path), "sha256": core.sha256(path), "revision": "v01"}
        identity = self.cli("plan")["items"][0]["inputs"]
        self.state["selected"]["A"] = dict(ref, file="missing.mp4")
        self.state["reviews"] = {"A@v01": dict(ref, decision="approve", id="ok", inputs=identity,
                                              tail=str(path), tail_sha256=ref["sha256"])}
        plan = pipe.build_plan(self.root, self.project, self.ep, self.state)
        self.assertEqual([r["status"] for r in plan["items"]], ["recheck", "waiting", "ready"])
        self.state["selected"]["A"]["file"] = "review.mp4"
        self.assertIn("B@v01", pipe.build_plan(self.root, self.project, self.ep, self.state)["ready"])

    def test_invalid_dependency_is_local(self):
        self.shots[1]["schedule"]["after"][0]["cut"] = "continuous"
        self.shots.append(dict(self.shots[0], shot_id="D", schedule={"after": [
            {"shot": "B@v01", "kind": "state", "check": "pose"}], "assets_ready": True}))
        plan = pipe.build_plan(self.root, self.project, self.ep, self.state)
        self.assertIn("inconsistent cut", plan["storyboard_issues"]["B@v01"])
        self.assertEqual(plan["ready"], ["A@v01", "C@v01"])
        self.assertEqual(plan["items"][3]["status"], "waiting")

    def test_declared_cast_and_legacy(self):
        self.ep["production_policy"] = {"version": "3", "visual": "2d"}
        self.shots[2]["cast"] = {"initial": [], "visible": []}
        a = self.shots[0]
        a.update(asset_ids=["a@1", "b@1"])
        def plan():
            return pipe.build_plan(self.root, self.project, self.ep, self.state)
        self.assertEqual(plan()["ready"], ["C@v01"])
        a["cast"] = {"initial": ["a@1"], "visible": ["a@1", "b@1"]}
        self.assertIn("entrance", plan()["storyboard_issues"]["A@v01"])
        a["cast"]["initial"].append("b@1")
        self.assertIn("A@v01", plan()["ready"])
        del a["cast"]
        self.ep["production_policy"]["version"] = "2"
        self.assertIn("A@v01", plan()["ready"])

    def test_batch_reserves_total_once_and_honors_scope_before_slot_limit(self):
        self.project["generation_authorization"]["scope"] = ["C@v01"]
        self.save()
        with patch("shortdrama.platform.novel_batch.call", side_effect=self.platform):
            self.assertEqual(self.cli("dispatch", "--max-in-flight", "1")["submitted"], ["C@v01"])
            self.assertEqual(self.cli("dispatch", "--max-in-flight", "1")["submitted"], [])
        self.assertEqual([c for c in self.calls if c[0] == "node run"], [("node run", ["3"])])

    def test_insufficient_aggregate_budget_and_unapproved_never_submit(self):
        self.project["generation_authorization"]["credit_cap"] = 7
        with patch("shortdrama.platform.novel_batch.call", side_effect=self.platform):
            with self.assertRaisesRegex(core.WorkflowError, "cap exceeded"):
                pipe.dispatch(self.root, self.project, self.ep, self.state, 3)
            self.assertFalse(self.state["operations"])
            self.project["generation_authorization"]["approved"] = False
            self.save()
            self.assertEqual(self.cli("advance")["next_action"], "authorize_ready")
        self.assertFalse(any(c[0] == "node run" for c in self.calls))

    def test_watch_recovers_other_episode_then_uses_freed_slot_once(self):
        self.project.update(max_in_flight=1)
        self.project["generation_authorization"]["scope"] = ["A@v01"]
        self.ep["edit_order"] = ["A@v01"]
        self.save()
        foreign = "OTHER-S01@v03"
        self.state["operations"][foreign] = {"generator": "jimeng-novel", "phase": "submitted",
                                             "generation_id": "original", "reserved_credits": "4"}
        core.write_state(self.root, self.state)
        polls, submissions = [], []

        def resume(directory, state, key):
            record = state["operations"][key]
            polls.append((key, record["generation_id"]))
            if polls.count((key, record["generation_id"])) > 1 or key != foreign:
                file = directory / (key + ".mp4")
                file.write_bytes(b"fixed download response")
                record.update(phase="downloaded", actual_credits="4", file=str(file), sha256=core.sha256(file))
                core.write_state(directory, state)
            return record

        def submit(directory, project, state, shots, identities, **kwargs):
            self.assertEqual(state["operations"][foreign]["phase"], "downloaded")
            keys = [core.shot_key(shot) for shot in shots]
            self.assertEqual(keys, ["A@v01"])
            submissions.extend(keys)
            state["operations"][keys[0]] = {"generator": "jimeng-novel", "phase": "submitted", "generation_id": "new",
                                            "reserved_credits": "4"}
            core.write_state(directory, state)
            return {"submitted": keys}

        def poll_interval(_):
            # Other workers can read and mutate project state between watch ticks.
            with core.project_lock(self.root):
                self.assertLess(len(polls), 4)

        with patch("shortdrama.platform.novel_batch.resume", side_effect=resume), patch("shortdrama.platform.novel_batch.submit", side_effect=submit), \
                patch("shortdrama.orchestration.pipeline.time.sleep", side_effect=poll_interval) as sleep:
            result = self.cli("advance", "--watch", "--poll-seconds", "1")
        self.assertEqual(result["next_action"], "review_shots")
        self.assertEqual(polls, [(foreign, "original"), (foreign, "original"), ("A@v01", "new")])
        self.assertEqual(submissions, ["A@v01"])
        self.assertEqual(sleep.call_count, 2)

    def test_foreign_unknown_submission_requires_original_receipt_instead_of_waiting(self):
        self.state["operations"]["OTHER@v01"] = {"generator": "jimeng-novel", "phase": "needs_check",
                                                 "batch_id": "uncertain", "node_id": "8", "reserved_credits": "4"}
        core.write_state(self.root, self.state)
        with patch("shortdrama.orchestration.pipeline.time.sleep", side_effect=AssertionError("unrecoverable wait")), \
                patch("shortdrama.platform.novel_batch.call", side_effect=AssertionError("unexpected platform call")):
            with redirect_stdout(io.StringIO()) as out:
                status = pipe.main(["--project-dir", str(self.root), "advance", "--watch", "--max-in-flight", "1"])
            self.assertEqual(status, 2)
            result = json.loads(out.getvalue())
        self.assertEqual(result["next_action"], "check_original")
        self.assertEqual(result["errors"][0]["shot"], "OTHER@v01")
        self.assertEqual(result["capacity_blockers"], ["OTHER@v01"])
        self.assertEqual(core.load_state(self.root, self.project)["operations"]["OTHER@v01"]["reserved_credits"], "4")

    def test_foreign_capacity_poll_uses_original_provider_and_requires_ready_authorized_work(self):
        key = "OLD@v02"
        self.state["operations"][key] = {"generator": "kling", "phase": "submitted", "generation_id": "k-1",
                                         "reserved_credits": "4"}
        core.write_state(self.root, self.state)
        with patch("shortdrama.core.workflow.execute_step", return_value={"phase": "submitted"}) as step:
            result = self.cli("advance", "--max-in-flight", "1")
            self.assertEqual((result["next_action"], result["capacity_blockers"]), ("poll", [key]))
            command, _, origin, state, shot = step.call_args.args
            self.assertEqual((command, origin["generator"], core.shot_key(shot)), ("resume", "kling", key))
            self.assertEqual(state["operations"][key]["generation_id"], "k-1")
            self.project["generation_authorization"]["approved"] = False
            self.save()
            self.assertEqual(self.cli("advance", "--max-in-flight", "1")["next_action"], "authorize_ready")
            step.assert_called_once()

    def test_watch_waits_for_the_project_lock_and_reads_updated_authorization(self):
        attempted = Event()
        flock = core.fcntl.flock

        def observed_flock(fd, flags):
            if flags & core.fcntl.LOCK_EX:
                attempted.set()
                self.assertFalse(flags & core.fcntl.LOCK_NB)
            return flock(fd, flags)

        with ThreadPoolExecutor(max_workers=1) as pool:
            with core.project_lock(self.root):
                with patch("shortdrama.core.workflow.fcntl.flock", side_effect=observed_flock):
                    pending = pool.submit(self.cli, "advance", "--watch")
                    self.assertTrue(attempted.wait(5))
                    self.project["generation_authorization"]["approved"] = False
                    self.save()
            self.assertEqual(pending.result(timeout=5)["next_action"], "authorize_ready")

    def test_active_shot_outside_edit_order_counts_as_blocker_and_is_polled_once(self):
        self.ep["edit_order"] = ["C@v01"]
        self.save()
        self.state["operations"]["A@v01"] = {"generator": "jimeng-novel", "phase": "submitted",
                                              "generation_id": "old-run", "reserved_credits": "4"}
        core.write_state(self.root, self.state)
        with patch("shortdrama.platform.novel_batch.resume", return_value={"phase": "submitted"}) as resume:
            result = self.cli("advance", "--max-in-flight", "1")
        self.assertEqual(result["next_action"], "poll")
        self.assertEqual(result["capacity_blockers"], ["A@v01"])
        resume.assert_called_once()

    def test_partial_acceptance_restart_and_late_original_receipt(self):
        def partial(directory, project, team, args, **kwargs):
            payload = self.platform(directory, project, team, args, **kwargs)
            if args[:2] == ["node", "run"]:
                payload["data"]["items"].pop()
            return payload
        with patch("shortdrama.platform.novel_batch.call", side_effect=partial):
            result = pipe.dispatch(self.root, self.project, self.ep, self.state, 2)
        self.assertEqual(result["submitted"], ["A@v01"])
        original = core.load_state(self.root, self.project)
        self.assertEqual(original["operations"]["C@v01"]["phase"], "needs_check")
        self.assertEqual(original["operations"]["C@v01"]["reserved_credits"], "4")
        with patch("shortdrama.platform.novel_batch.call", side_effect=AssertionError("duplicate network call")):
            self.assertEqual(pipe.dispatch(self.root, self.project, self.ep, original, 2)["submitted"], [])
        response = self.envelope("node run", [{"nodeId":"3", "threadId":"t3", "runId":"r3"}])
        novel_batch.attach_receipt(self.root, original, result["batch_id"], response)
        novel_batch.attach_receipt(self.root, original, result["batch_id"], response)
        self.assertEqual(original["operations"]["C@v01"]["generation_id"], "r3")
        self.assertEqual(len(original["operations"]), 2)
        with self.assertRaisesRegex(core.WorkflowError, "no original run ID"):
            novel_batch.reconcile_unsent(self.root, original, "C@v01", "checked")

    def test_lost_response_keeps_occupancy_and_node_drift_prevents_a_new_run(self):
        def timeout(directory, project, team, args, **kwargs):
            if args[:2] == ["node", "run"]:
                raise core.WorkflowError("timeout")
            return self.platform(directory, project, team, args, **kwargs)
        with patch("shortdrama.platform.novel_batch.call", side_effect=timeout), self.assertRaisesRegex(core.WorkflowError, "timeout"):
            pipe.dispatch(self.root, self.project, self.ep, self.state, 2)
        stored = core.load_state(self.root, self.project)
        self.assertEqual(set(r["phase"] for r in stored["operations"].values()), {"submitting"})
        with patch("shortdrama.platform.novel_batch.call", side_effect=AssertionError("must check original")):
            self.assertEqual(len(pipe.recover(self.root, self.project, stored)["errors"]), 2)
        row = {"nodeId":"1", "state":{"runId":"another","threadId":"t"}}
        stored["operations"]["A@v01"].update(generation_id="old",thread_id="t")
        with patch("shortdrama.platform.novel_batch.call", return_value=self.envelope("node list", [row])):
            with self.assertRaisesRegex(core.WorkflowError, "another run"):
                novel_batch.resume(self.root, stored, "A@v01")
        with patch("shortdrama.platform.novel_batch.call", side_effect=self.platform):
            result = novel_batch.reconcile_unsent(self.root, stored, "C@v01", "checked account history and charges")
        self.assertEqual(result["released_credits"], "4")
        self.assertNotIn("C@v01", stored["operations"])
        self.assertEqual(stored["unsent_history"][0]["operation"]["node_id"], "3")

    def test_historical_candidate_adoption(self):
        try:
            ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        video = self.root / "local.mp4"
        media.execute([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=red:s=96x64:r=24:d=1",
                       "-f", "lavfi", "-i", "sine=frequency=300:duration=1", "-c:v", "libx264", str(video)])
        ref = {"revision": "v01", "file": str(video), "sha256": core.sha256(video)}
        self.state["selected"].update(A=ref, B=dict(ref, revision="old"))
        core.write_state(self.root, self.state)
        state_file = self.root / "state.json"
        before = state_file.read_bytes()
        report = self.cli("doctor")
        self.assertEqual(report["items"][0]["downstream"], ["B@v01"])
        self.assertNotIn("A@v01", report["ready"])
        preview = self.cli("adopt", "--dry-run")
        self.assertEqual(preview["skipped"]["B@v01"], "different_revision")
        self.assertEqual(preview["candidates"]["A@v01"]["video_frames"], 24)
        self.assertFalse((self.root / "media").exists())
        self.assertEqual(before, state_file.read_bytes())
        self.cli("adopt")
        after = state_file.read_bytes()
        self.assertEqual(self.cli("adopt")["candidates"], {})
        self.assertEqual(after, state_file.read_bytes())
        self.assertFalse(core.read_json(state_file).get("reviews"))
        self.assertEqual([i["status"] for i in self.cli("plan")["items"]], ["await_review", "waiting", "ready"])
        self.cli("review", "--shot", "A@v01", "--decision", "approve", "--end-frame", "22", "--note", "played")
        self.assertIn("B@v01", self.cli("plan")["ready"])
        sound = self.root / "sound.mp4"
        media.execute([ffmpeg, "-v", "error", "-i", str(video), "-f", "lavfi", "-i",
                       "sine=frequency=600:duration=1", "-map", "0:v", "-map", "1:a", "-c:v", "copy", str(sound)])
        args = ["review-track", "--shot", "A@v01", "--track", "audio", "--start-frame", "1",
                "--end-frame", "22", "--note", "played", "--audio-repair", "sound.mp4"]
        receipt = self.cli(*args)
        self.assertEqual(receipt["parent_sha256"], ref["sha256"])
        self.assertEqual(receipt["tracks"], ["audio", "video"])
        self.assertEqual(receipt, self.cli(*args))
        self.assertIn("parent_sha256", self.cli("doctor")["items"][0]["track_receipts"][receipt["source"]])
        from shortdrama.media import finecut
        from shortdrama.orchestration import recovery
        state = core.read_json(state_file)
        bank = {"A@v01": dict(ref, shot="A@v01", tracks=["video"], frames=[0, 22], kind="video")}
        cut = {"shot": "A@v01", "source_file": "sound.mp4", "source_frames": [0, 22], "output_frames": [0, 22]}
        timeline = {"cuts": [cut], "fps": 24, "frames": 22}
        def audit(historical):
            return finecut.external_picture_cuts(self.root, dict(self.ep, edit_order=["A@v01"]), timeline,
                                                 bank, 24, {"sha256": "master", "video_frames": 22},
                                                 historical=historical)
        self.assertEqual(len(audit(False)[1]), 2)
        cuts, problems = audit(True)
        self.assertFalse(problems)
        self.assertEqual(cuts[0]["audio_review"], "unverified")
        timeline["video_sha256"] = "wrong"
        self.assertTrue(audit(True)[1])
        timeline["video_sha256"] = "master"
        bank[receipt["source"]] = receipt
        self.assertIn("approved interval", audit(False)[1][0])
        cut.update(source_frames=[1, 22], output_frames=[0, 22])
        self.assertFalse(audit(False)[1])
        with self.assertRaisesRegex(core.WorkflowError, "replace an approved"):
            core.register_selection(state, self.shots[0], dict(ref, sha256="bad"))
        for delay, duration in (("0", "0.1"), ("0.2", "1")):
            short = self.root / ("audio-" + delay + ".mp4")
            media.execute([ffmpeg, "-v", "error", "-i", str(video), "-itsoffset", delay, "-f", "lavfi", "-i",
                           "sine=frequency=600:duration="+duration, "-map", "0:v", "-map", "1:a",
                           "-c:v", "copy", str(short)])
            with self.assertRaisesRegex(core.WorkflowError, "Decoded audio"):
                finecut.review_track(self.root, state, self.ep, self.shots[0], "audio", 1, 22, "test", short)
        state["current_final"] = {"E01": "v01"}
        with self.assertRaisesRegex(core.WorkflowError, "unlocked"):
            recovery.adopt(self.root, state, self.ep, dry_run=False)
        state.pop("current_final")
        wrong = self.root / "wrong.mp4"
        media.execute([ffmpeg, "-v", "error", "-f", "lavfi", "-i", "color=blue:s=96x64:r=24:d=1", str(wrong)])
        with self.assertRaisesRegex(core.WorkflowError, "changed picture"):
            finecut.review_track(self.root, state, self.ep, self.shots[0], "audio", 1, 22, "played", wrong)

    def test_adoption_conflict_is_atomic(self):
        from shortdrama.orchestration import recovery
        candidate = self.root / "take.mp4"
        candidate.write_bytes(b"unverified")
        ref = {"file": "take.mp4", "sha256": core.sha256(candidate)}
        manifest = {"project_id": "test", "episode_id": "E01", "candidates": {"A@v01": ref}}
        self.state["operations"]["A@v01"] = {"phase": "needs_check"}
        with self.assertRaisesRegex(core.WorkflowError, "reconcile"):
            recovery.adopt(self.root, self.state, self.ep, manifest, dry_run=False)
        self.state["operations"].clear()
        ref["sha256"] = "0" * 64
        with self.assertRaisesRegex(core.WorkflowError, "changed"):
            recovery.adopt(self.root, self.state, self.ep, manifest, dry_run=False)
        self.assertFalse((self.root / "state.json").exists())

    def test_full_local_entry_points_review_dependency_render_and_pin(self):
        try:
            ffmpeg = media.tool("ffmpeg")
            media.tool("ffprobe")
        except core.WorkflowError as exc:
            self.skipTest(str(exc))
        script = self.root / "episode.md"
        script.write_text("## [1] 门前\n分镜节拍：1 开门｜1 停步\n", encoding="utf-8")
        first = self.cli("--episode", "E02", "prepare", "--script", "episode.md")
        self.assertEqual(first, self.cli("--episode", "E02", "prepare", "--script", "episode.md"))
        path = Path(first["file"])
        sheet = core.read_json(path)
        for original, shot in zip(self.shots, sheet["shots"]):
            planned = shot["shot_id"]
            shot.update(copy.deepcopy(original), shot_id=planned)
        first, second = sheet["shots"]
        firstkey = core.shot_key(first)
        second["schedule"]["after"] = [{"shot":firstkey,"kind":"frame","check":"选用帧"}]
        media.write_json(path, sheet)
        src = self.root / "candidate.mp4"
        pattern = ("color=black:s=96x64:r=24:d=1,"
                   "drawbox=color=red:t=fill:enable='eq(n,12)',drawbox=color=lime:t=fill:enable='eq(n,15)'")
        media.execute([ffmpeg, "-v", "error", "-f", "lavfi", "-i", pattern, "-f", "lavfi", "-i",
                       "sine=frequency=600:duration=1", "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", str(src)])
        def import_clip(shot):
            with redirect_stdout(io.StringIO()):
                self.assertEqual(media.main(["--project-dir",str(self.root),"--episode","E02","import",
                    "--kind","video","--source","test candidate","--file",str(src),"--shot",shot["shot_id"]]),0)
        import_clip(first)
        a = self.cli("--episode","E02","review","--shot",firstkey,"--decision","approve","--note","played",
                     "--start-frame","1","--end-frame","13")
        self.assertEqual(self.cli("--episode","E02","plan")["ready"], [])
        second["references"] = [{"file":a["tail"]}]
        media.write_json(path,sheet)
        self.assertEqual(self.cli("--episode","E02","plan")["ready"], [core.shot_key(second)])
        import_clip(second)
        self.cli("--episode","E02","review","--shot",core.shot_key(second),"--decision","approve","--note","matched",
                 "--start-frame","4","--end-frame","16")
        result = self.cli("--episode","E02","advance","--size","96x64")
        self.assertEqual(result["next_action"],"review_episode")
        delivery = Path(result["delivery"]["directory"])
        info = media.inspect_export(delivery/"video.mp4", exact_duration=1, expected_frames=24)
        self.assertTrue(info["passed_checks"], info["problems"])
        import subprocess
        samples = subprocess.check_output([ffmpeg, "-v", "error", "-i", str(delivery/"video.mp4"), "-an",
                                           "-vf", "scale=1:1,format=rgb24", "-f", "rawvideo", "-"])
        self.assertEqual([i for i in range(24) if samples[3*i] > 200], [11, 20])
        self.assertEqual([i for i in range(24) if samples[3*i+1] > 200], [23])
        self.assertEqual(core.read_json(delivery/"shots.json")["shots"][0]["approved_source"]["start_frame"], 1)
        self.assertTrue(self.cli("--episode","E02","advance","--size","96x64")["delivery"]["reused"])
        self.cli("--episode","E02","pin-final","--file",str(delivery/"video.mp4"),"--version","v01","--note","approved")
        self.assertEqual(self.cli("overview")["finals"]["E02"]["last_frame"], 23)
        self.shots[0]["schedule"]["from_final"] = {"episode": "E02", "version": "v01", "kind": "state",
                                                   "check": "carry outfit"}
        self.save()
        self.assertIn("A@v01", self.cli("plan")["ready"])
        self.cli("--episode","E02","pin-final","--file",str(delivery/"video.mp4"),"--version","v02","--note","new cut")
        self.assertNotIn("A@v01", self.cli("plan")["ready"])
        self.assertEqual(core.read_json(self.root/"shots.json")["episode_id"], "E01")
        if "ass" in media.video_filters(ffmpeg):
            self.check_lettered(delivery)

        first["action"] = "changed upstream"
        media.write_json(path,sheet)
        plan = self.cli("--episode","E02","plan")
        self.assertEqual([i["status"] for i in plan["items"]], ["recheck","waiting"])

    def check_lettered(self, delivery):
        cards = self.root / "cards.ass"
        cards.write_text("""[Script Info]
ScriptType: v4.00+
PlayResX: 96
PlayResY: 64
[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Sub,Source Han Sans SC,18,&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,1,0,2,0,0,0,1
[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:00.75,Sub,,0,0,0,,HELLO
""")
        args = ("--episode", "E02", "assemble", "--size", "96x64", "--cards", "cards.ass")
        item = self.cli(*args)
        self.assertEqual(item, self.cli(*args))
        self.assertIn("HELLO", Path(item["subtitles"]).read_text())
        video = Path(item["video"])
        self.assertEqual(media.packet_track(delivery/"video.mp4", "audio"), media.packet_track(video, "audio"))
        self.assertNotEqual(media.packet_track(delivery/"video.mp4", "video"), media.packet_track(video, "video"))
        pin = ("--episode", "E02", "pin-final", "--file", str(video), "--version", "v03", "--note", "approved")
        result = self.cli(*pin)
        self.assertEqual(self.cli(*pin)["sha256"], result["sha256"])
        self.assertTrue(self.cli("--episode", "E02", "verify-final")["passed_checks"])
        archive = Path(result["file"]).parent
        self.assertEqual(core.sha256(archive/"tail.png"), result["tail_sha256"])
        self.assertEqual(core.read_json(archive/"handoff.json")["video"]["sha256"], item["video_sha256"])
        (archive/"cards.ass").write_text("changed")
        self.assertFalse(self.cli("overview")["finals"]["E02"]["verified"])

    def test_native_settlement_keeps_reserve_until_final_refund_and_ignores_repeats(self):
        with patch("shortdrama.platform.novel_batch.call", side_effect=self.platform):
            pipe.dispatch(self.root, self.project, self.ep, self.state, 1)
        node = {"nodeId": "1", "state": {"runId": "r1", "threadId": "t1"}}
        task = {"nodeId": "1", "runId": "r1", "threadId": "t1", "status": "failed", "credits": {}}

        def reply(directory, project, team, args):
            row = node if args[:2] == ["node", "list"] else task
            return self.envelope(" ".join(args[:2]), [row])

        with patch("shortdrama.platform.novel_batch.call", side_effect=reply):
            first = pipe.recover(self.root, self.project, self.state)
            self.assertEqual(first["items"][0]["phase"], "failed")
            self.assertTrue(self.state["operations"]["A@v01"]["settlement_pending"])
            task["credits"] = {"settlementStatus": 4, "deducted": 4, "returned": 4}
            self.assertFalse(pipe.recover(self.root, self.project, self.state)["errors"])
            self.assertEqual(pipe.recover(self.root, self.project, self.state)["items"], [])
        totals = pipe.overview(self.root, self.project, self.state)["cost_by_generator"]["jimeng-novel"]
        self.assertEqual(totals, {"settled": "0", "reserved": "0", "unresolved": []})

    def test_frame_derivation_requires_both_hashes_and_an_explanation(self):
        shot = {"references": [{"file": "crop.png"}]}
        link = {"derivation": {"source_sha256": "tail", "file_sha256": "crop", "note": "same-side crop"}}
        self.assertTrue(pipe.matches_frame(shot, link, "tail", lambda path: "crop"))
        self.assertFalse(pipe.matches_frame(shot, link, "new-tail", lambda path: "crop"))
        self.assertFalse(pipe.matches_frame(shot, link, "tail", lambda path: "different-image"))
        self.assertFalse(pipe.matches_frame(shot, link, "tail", lambda path: None))

    def test_frame_window_uses_real_timestamps_with_variable_rate_and_offset(self):
        probe = {"format": {"start_time": "1"}, "streams": [{"time_base": "1/1000", "start_pts": 1000, "duration_ts": 200}],
                 "frames": [{"best_effort_timestamp": t} for t in (1000, 1040, 1120)]}
        with patch("shortdrama.core.production.probe_json", return_value=probe):
            self.assertEqual(pipe.frame_window(Path("clip"), 1, 3), (0.04, 0.16))
            self.assertEqual(pipe.frame_window(Path("clip"), 0, 2), (0.0, 0.12))


if __name__ == "__main__":
    unittest.main()
