"""Scheduling and handoff for local short-drama projects. See README for the CLI."""
import argparse
import copy
import hashlib
import json
import sys
import tempfile
import time
import subprocess
from concurrent.futures import ThreadPoolExecutor, wait
from graphlib import CycleError, TopologicalSorter
from pathlib import Path

from shortdrama.core import continuity
from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.media import dialogue_audit as dialogue
from shortdrama.media import entrance, finecut, scene_audit, shot_edits, visual_audit
from shortdrama.media import shot_previs as previs
from shortdrama.orchestration import episode_handoff as handoffs
from shortdrama.orchestration import intake, recovery, review_queue
from shortdrama.orchestration import role_flow as roles
from shortdrama.platform import canvas_assets, canvas_video, image_jobs, novel_batch

Error = core.WorkflowError
ACTIVE = {"submitting", "submitted", "needs_check", "ready"}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


def prepare(directory, project, episode_id, script):
    if not episode_id:
        raise Error("prepare requires --episode")
    timing = media.timing_plan(project, script.read_text(encoding="utf-8"))
    shots = []
    for i, scene in enumerate(timing["scenes"], 1):
        if not scene["shots"]:
            raise Error("Add shot beats to scene: " + scene["title"])
        for j, beat in enumerate(scene["shots"], 1):
            shots.append({"shot_id": "{}-SC{:02}-SH{:03}".format(episode_id, i, j), "revision": "v01",
                          "narrative_goal": scene["title"], "action": beat["title"],
                          "framing": "", "camera": "", "image_prompt": "",
                          "planned_edit_seconds": beat["planned_edit_seconds"], "references": [],
                          "video_request": {"prompt": ""}, "acceptance": []})
    episode = {"schema_version": "0.2", "project_id": project["project_id"], "episode_id": episode_id,
               "edit_order": [core.shot_key(s) for s in shots], "shots": shots}
    path = core.episode_path(directory, episode_id)
    if path.exists():
        if core.read_json(path) != episode:
            raise Error("Existing shot sheet differs; keep authored work and revise it explicitly")
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        media.write_json(path, episode)
    return {"file": str(path), "shots": len(shots), "frames": timing["total_frames"], "fps": timing["fps"]}


def dependencies(shot):
    setup = shot.get("schedule")
    if setup is None:
        return []
    if not isinstance(setup, dict) or type(setup.get("assets_ready")) is not bool or not isinstance(setup.get("after"), list):
        raise Error(core.shot_key(shot) + ": schedule requires assets_ready and after")
    group = setup.get("group")
    if group is not None and (not isinstance(group, str) or not group.strip()):
        raise Error(core.shot_key(shot) + ": schedule.group must be a non-empty string")
    links = setup["after"]
    for link in links:
        if (not isinstance(link, dict) or not isinstance(link.get("shot"), str)
                or link.get("kind") not in ("frame", "state")
                or not isinstance(link.get("check"), str) or not link["check"].strip()):
            raise Error(core.shot_key(shot) + ": each dependency needs shot@revision, kind and check")
        if "cut" in link:
            cut = link["cut"]
            if cut == "continuous" and link["kind"] == "frame" and "derivation" not in link:
                continue
            if cut == "reframe" and link["kind"] == "state" and isinstance(link.get("derivation"), dict):
                continue
            if cut == "scene_change" and link["kind"] == "state":
                continue
            raise Error(core.shot_key(shot) + ": inconsistent cut, dependency kind or derivation")
    return links


def matches_frame(shot, link, source_hash, file_hash):
    refs = shot["references"]
    first = refs[0] if refs and isinstance(refs[0], dict) else {}
    actual = file_hash(first["file"]) if isinstance(first.get("file"), str) else None
    if actual and actual == source_hash:
        return link.get("cut") != "reframe"
    derived = link.get("derivation")
    return bool(actual and isinstance(derived, dict) and derived.get("source_sha256") == source_hash
                and derived.get("file_sha256") == actual and isinstance(derived.get("note"), str)
                and derived["note"].strip())


def build_plan(directory, project, episode, state):
    shots = core.batch_shots(episode)
    managed_video = (episode.get("episode_id") in state.get("role_workflows", {})
                     and canvas_video.enabled(directory, project))
    binding = canvas_assets.target(directory, project) if managed_video else None
    camera_id, retained = None, {}
    if managed_video:
        camera = state["role_workflows"][episode["episode_id"]]["accepted"].get("cinematographer", {})
        camera_id = camera.get("id")
        retained = camera.get("details", {}).get("retained_video_receipts", {})
    art_accepted = managed_video and "art-director" in state["role_workflows"][episode["episode_id"]]["accepted"]
    visual = previs.views(directory, project, episode, state) if art_accepted else {}
    previews = state.get("role_workflows", {}).get(episode.get("episode_id"), {}).get("previs", {})
    by_key = {core.shot_key(s): s for s in shots}
    issues, snapshots = continuity.inspect_groups(directory, episode)
    # Invalid groups cannot be scheduled. Leave incoming edges from downstream
    # shots intact so that independent work remains visible and descendants wait.
    links = {key: [] if key in issues else dependencies(shot) for key, shot in by_key.items()}
    graph = {key: [link["shot"] for link in deps if link["shot"] in by_key] for key, deps in links.items()}
    try:
        order = list(TopologicalSorter(graph).static_order())
    except CycleError as exc:
        raise Error("Cyclic shooting dependencies: " + " -> ".join(exc.args[1])) from None
    items = {}
    handoff_reviews = handoffs.stale_shots(directory, state, episode)
    checks = {}
    if state.get("handoff_checks", {}).get(episode.get("episode_id")):
        for row in handoffs.stale_shots(directory, state, episode, include_confirmed=True):
            checks[row["shot"]] = [r for r in row["references"] if r["confirmed"]]
    impact = {r["shot"]:r for r in handoff_reviews}
    node_revisions = []
    hashes = {}

    def file_hash(name):
        path = (directory / name).resolve()
        if path not in hashes:
            hashes[path] = core.sha256(path) if path.is_file() else None
        return hashes[path]

    for key in order:
        shot = by_key[key]
        record = state["operations"].get(key, {})
        review = state.get("reviews", {}).get(key)
        needs, sources = [], {}
        setup = shot.get("schedule")
        if key in issues:
            needs.append(issues[key])
            setup = None
        if key in impact:
            row = impact[key]
            if row["relation"] == "direct":
                needs.append("前集已换版，复核本镜的旧定稿引用")
                node_revisions.append({"owner":"cinematographer", "location":key, "issue":needs[-1],
                                       "references":row["references"], "fix":"对照新交接单，新建镜头版本并更新接续引用"})
            else:
                needs.append("等待接续复核：" + ", ".join(row["roots"]))
        if setup is None and key not in issues:
            needs.append("未登记排拍依赖")
        elif setup and not setup["assets_ready"]:
            needs.append("本镜素材待审")
        final = setup.get("from_final") if setup else None
        if final is not None:
            if (not isinstance(final, dict) or final.get("kind") not in ("state", "frame")
                    or not all(isinstance(final.get(k), str) and final[k].strip() for k in ("episode", "version", "check"))):
                raise Error(key + ": from_final requires episode, version, kind and check")
            ep, version = final["episode"], final["version"]
            base = state.get("finals", {}).get(ep, {}).get(version)
            checked = any(r["episode"] == ep and r["old_version"] == version for r in checks.get(key, []))
            master = base.get("file") if base else None
            if checked and state.get("episode_handoffs", {}).get(ep, {}).get(version):
                old = handoffs.read(state["episode_handoffs"][ep][version], verify_assets=False)
                master = old["video"]["file"]
            if (not base or (state.get("current_final", {}).get(ep) != version and not checked)
                    or file_hash(master) != base["sha256"] or file_hash(base["tail"]) != base["tail_sha256"]):
                needs.append("核对前集定稿 {}@{} · {}".format(ep, version, final["check"]))
            else:
                sources["final:" + ep] = fingerprint(base)
                if (final["kind"] == "frame" and not (managed_video and canvas_video.automatic_head(shot, final))
                        and not matches_frame(shot, final, base["tail_sha256"], file_hash)):
                    needs.append("首帧须绑定前集定稿末帧")
        for link in links[key]:
            source = items.get(link["shot"])
            if not source or source["status"] != "approved":
                needs.append("等待 {} · {}".format(link["shot"], link["check"]))
                continue
            prior = state["reviews"][link["shot"]]
            sources[link["shot"]] = prior["id"]
            same_group = setup and setup.get("group") and setup["group"] == by_key[link["shot"]]["schedule"].get("group")
            if same_group and link.get("cut") == "scene_change":
                needs.append("换场须另起镜组")
            if same_group or link.get("cut") in ("continuous", "reframe"):
                if link["kind"] == "state" and not matches_frame(shot, link, prior["tail_sha256"], file_hash):
                    needs.append("换机位须绑定实际剪点或登记接续首帧来源 " + link["shot"])
                if project.get("generator") == "jimeng-novel" or managed_video:
                    try:
                        canvas_video.check_continuation(shot, link, managed_video)
                    except Error as exc:
                        needs.append(str(exc))
            if (link["kind"] == "frame" and not (managed_video and canvas_video.automatic_head(shot, link))
                    and not matches_frame(shot, link, prior["tail_sha256"], file_hash)):
                needs.append("首帧须绑定 {} 的选用剪点".format(link["shot"]))
        for index, ref in enumerate(shot["references"]):
            if (isinstance(ref, dict) and not ref.get("file")
                    and (managed_video or project.get("generator") == "jimeng-novel")
                    and core.novel_reference_id(shot, index)):
                continue
            if not isinstance(ref, dict) or not (ref.get("resource_id") or
                    (isinstance(ref.get("file"), str) and file_hash(ref["file"]))):
                needs.append("镜头参考文件或资源缺失")
                break
        identity = fingerprint({"shot": shot, "sources": sources,
                                "files": [file_hash(r["file"]) for r in shot["references"]
                                          if isinstance(r, dict) and isinstance(r.get("file"), str) and r["file"]]})
        if key in snapshots:
            identity = fingerprint({"inputs": identity, "stage_snapshot_sha256": snapshots[key]})
        video = state.get("video_nodes", {}).get(key, {}) if managed_video else {}
        phase = record.get("phase")
        if phase in ACTIVE:
            status = "in_flight" if phase not in ("needs_check", "submitting") else "check_original"
        elif phase == "failed":
            status = "failed"
        elif review and review["decision"] == "revise":
            status = "revise"
        elif needs:
            status = "waiting" if setup is not None else "unplanned"
        elif review:
            chosen = state["selected"].get(shot["shot_id"], {})
            valid = (review["inputs"] == identity and chosen.get("revision") == shot["revision"]
                     and chosen.get("sha256") == review["sha256"] and file_hash(review["file"]) == review["sha256"]
                     and file_hash(review["tail"]) == review["tail_sha256"])
            proof = review.get("scene_check")
            if proof:
                valid = valid and (
                    proof.get("video_sha256") == review["sha256"]
                    and proof.get("frame_range") == [review["start_frame"], review["end_frame"]]
                    and proof.get("tail_sha256") == review["tail_sha256"]
                    and all(file_hash(ref["file"]) == ref["sha256"] for ref in proof["plates"])
                )
                if not valid:
                    needs.append("空景或实际剪点与验收证据不符，暂停后镜接续")
            status = "approved" if valid else "recheck"
            if not valid:
                needs.append("选用、引用、媒体或实际剪点已变")
        elif key in state.get("local_results", {}) or phase == "downloaded":
            candidate = state.get("local_results", {}).get(key) or record
            if (not candidate.get("file") or not candidate.get("sha256")
                    or file_hash(candidate["file"]) != candidate["sha256"]):
                status = "check_original"
                needs.append("待审源片缺失或校验值已变")
            else:
                status = "await_review"
        elif state["selected"].get(shot["shot_id"], {}).get("revision") == shot["revision"]:
            status = "check_original"
            needs.append("已有选用记录，先通过 adopt 核对来源并补审")
        elif shot.get("render_mode") == "still":
            status = "local_still" if any(r.get("file") for r in shot["references"]) else "waiting"
            if status == "waiting":
                needs.append("静帧镜头待导入本地图")
        else:
            generator = "jimeng-novel" if managed_video else project.get("generator", "dreamina")
            if not managed_video:
                try:
                    entrance.check_local(directory, shot)
                except Error as exc:
                    needs.append(str(exc))
            request = shot["video_request"]
            required = {"dreamina": ("mode", "model", "prompt", "duration", "ratio", "resolution"),
                        "jimeng-novel": ("modelId", "prompt", "duration", "resolution"),
                        "kling": ("mode", "prompt"), "jimeng": ("mode", "prompt")}
            if generator not in required:
                needs.append("未知生成入口 " + str(generator))
            else:
                missing = [k for k in required[generator] if not request.get(k)]
                if missing:
                    needs.append("待填生成设置 " + ", ".join(missing))
                if generator == "jimeng-novel" and not managed_video and not shot.get("novel_node_id"):
                    needs.append("待绑定短剧画布视频节点")
            status = "waiting" if needs else "ready"
            if status == "ready" and managed_video:
                if camera_id is None:
                    status = "await_camera"
                elif video and video.get("inputs") != identity:
                    status = "previs_rework"
                    reason = "原节点已冻结镜头输入，换端帧或接续来源须新增镜头版本"
                    needs.append(reason)
                    node_revisions.append({"owner": "cinematographer", "location": key, "issue": reason,
                                           "node": video["key"], "fix": "保留原节点，提交新版分镜并重新预演"})
                elif (visual_stage := previs.stage(previews.get(key, {}), visual[key])) != "approved":
                    status = visual_stage
                    entry = previews.get(key, {})
                    needs.extend(entry.get("material", {}).get("issues", []))
                    needs.append(entry.get("decision", {}).get("note") if status == "previs_rework" else
                                 "等待本镜预演材料或导演验收")
                elif (video.get("previs_id") != previews[key]["decision"]["id"]
                        or video.get("status") != "quoted" or video.get("inputs") != identity or video.get("binding") != binding
                        or (video.get("camera_id") != camera_id and retained.get(key) != video.get("receipt_sha256"))
                        or not video.get("receipt") or not video.get("receipt_sha256")
                        or file_hash(video["receipt"]) != video["receipt_sha256"]):
                    status = "prepare_node"
        items[key] = {"shot": key, "status": status, "reasons": needs, "inputs": identity,
                      "source_reviews": sources, "phase": phase, "task": record.get("generation_id") or record.get("submit_id")}
        if status == "await_review" and candidate.get("visual_audit"):
            items[key]["visual_audit"] = candidate["visual_audit"]
        if checks.get(key):
            items[key]["continuity_checks"] = [r["confirmed"] for r in checks[key]]
        if key in previews and previews[key].get("decision"):
            d = previews[key]["decision"]
            items[key]["previs_decision"] = {k: d[k] for k in ("id", "decision", "note", "receipt")}
        if video:
            items[key]["video_node"] = {k: video.get(k) for k in ("key", "node_id", "status", "quote_credits", "quoted_at", "receipt", "error")}
    storyboard_issues = dict(issues)
    for key, shot in by_key.items():
        try:
            media.validate_story_shot(shot)
        except Error as exc:
            storyboard_issues.setdefault(key, str(exc))
    return {"project_id": project["project_id"], "episode_id": episode.get("episode_id"), "storyboard_issues": storyboard_issues,
            "handoff_reviews":handoff_reviews,
            "shot_rework": roles.rejected_shots(shots, state, episode.get("episode_id"), node_revisions),
            "episode_target_seconds": project.get("episode_target_seconds"), "items": [items[key] for key in by_key],
            "ready": [key for key in by_key if items[key]["status"] == "ready"]}


def extract_frame(folder, path, checksum, frame):
    folder.mkdir(parents=True, exist_ok=True)
    target = folder / ("{}-f{}.png".format(checksum, frame))
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        output = Path(temp) / "tail.png"
        media.execute([media.tool("ffmpeg"), "-v", "error", "-xerror", "-i", str(path), "-map", "0:V:0",
                       "-vf", "select=eq(n\\,{})".format(frame), "-frames:v", "1", "-update", "1", str(output)])
        if not output.is_file():
            raise Error("Could not extract source frame " + str(frame))
        output.replace(target)
    return {"tail": str(target), "tail_sha256": core.sha256(target)}


def frame_window(path, start, end):
    first, last = media.frame_interval(media.frame_positions(path), start, end)
    return float(first), float(last - first)


def review_shot(directory, project, episode, state, shot, decision, note, start, end,
                usable_tracks=None, repair_choice=None, candidate_sha256=None, scene_note=None):
    if not note.strip() or type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise Error("Review needs a note and a nonempty source-frame range [start, end)")
    key = core.shot_key(shot)
    item = next((i for i in build_plan(directory, project, episode, state)["items"] if i["shot"] == key), None)
    if not item:
        raise Error("Review a revision in edit_order")
    previous = state.get("reviews", {}).get(key)
    if previous and previous["decision"] == decision and previous["inputs"] == item["inputs"] and (
            previous["start_frame"], previous["end_frame"], previous["note"]) == (start, end, note):
        if repair_choice != previous.get("repair") or candidate_sha256 not in (None, previous["sha256"]):
            raise Error("This review already selected a different candidate")
        if item["status"] in ("approved", "revise"):
            return previous
    if previous:
        raise Error("This version already has a review; revise the shot for a new decision")
    if decision == "approve" and item["status"] != "await_review":
        raise Error("Approval requires reviewed prerequisites and a local candidate: " + key)
    record = media.local_result(directory, state, shot)
    original = record
    options = shot_edits.matching_repairs(state, episode, shot, original)
    if repair_choice:
        flow = options.get(repair_choice)
        if not flow or roles.cursor(directory, project, state, episode["episode_id"], repair_choice)[0] != "creator":
            raise Error("Select a current repair of this shot that passed QC")
        edit = flow["accepted"]["film-editor"]["details"]
        if (decision != "approve" or candidate_sha256 != edit["video_sha256"]
                or flow["accepted"]["quality-reviewer"]["details"]["decision"] != "pass"):
            raise Error("Approval must identify the exact reviewed repair candidate and hash")
        record = {"file":edit["video"], "sha256":edit["video_sha256"], "source":"local_repair",
                  "input":media.content_snapshot(directory,shot), "base_take":original,
                  "repair":repair_choice, "generation_id":original.get("generation_id")}
    elif candidate_sha256 is not None and candidate_sha256 != original["sha256"]:
        raise Error("Candidate hash differs from the current original")
    elif candidate_sha256 is None and any(f["accepted"].get("film-editor") for f in options.values()):
        raise Error("Choose the original or a repaired candidate explicitly with candidate_sha256")
    frozen = state["operations"].get(key, {}).get("schedule_inputs")
    if decision == "approve" and frozen is not None and frozen != item["inputs"]:
        raise Error("Inputs changed after dispatch; review a new revision")
    path = Path(record["file"])
    info = media.inspect_media(path, "video", decode=True, count_frames=True)
    if info["sha256"] != record["sha256"]:
        raise Error("Candidate changed during review")
    if not info["video_frames"] or end > info["video_frames"]:
        raise Error("Review range exceeds source frames")
    tracks = {}
    if usable_tracks is not None:
        if not isinstance(usable_tracks, list) or any(not isinstance(t, dict) for t in usable_tracks):
            raise Error("usable_tracks must list scoped track approvals with evidence")
        for t in usable_tracks:
            name, receipt = finecut.track_record(episode, shot, info, t.get("track"), t.get("start_frame"),
                                                  t.get("end_frame"), t.get("note"))
            tracks[name] = receipt
    review = {"decision": decision, "note": note, "has_audio": bool(info["audio_codec"]),
              "start_frame": start, "end_frame": end, "file": str(path),
              "shot": key, "sha256": info["sha256"], "inputs": item["inputs"], "source_reviews": item["source_reviews"]}
    if record.get("generation_id"):
        review["generation_id"] = record["generation_id"]
    if decision == "revise":
        review["rework_owner"] = "cinematographer"
    if decision == "approve":
        plates = scene_audit.references(directory, state, episode.get("episode_id"), shot)
        if plates:
            mask = visual_audit.settings(shot).get("occlusion")
            evidence = scene_audit.inspect_range(directory, path, info["sha256"], plates, start, end, occlusion=mask)
            if not isinstance(scene_note, str) or not scene_note.strip():
                raise Error("Check the approved scene and retained tail f{} before approval; "
                            "provide --scene-note or revise: {}".format(end-1, evidence["board"]["file"]))
            review["scene_check"] = dict(evidence, note=scene_note.strip())
        review.update(extract_frame(directory / "media" / key / "review", path, info["sha256"], end - 1))
        if plates:
            if evidence["image_hashes"][f"f{end-1}"] != review["tail_sha256"]:
                raise Error("Extracted tail differs from scene evidence")
            review["scene_check"]["tail_sha256"] = review["tail_sha256"]
        core.register_selection(state, shot, {"revision": shot["revision"], "file": str(path),
            "resource_id": record.get("resource_id"), "sha256": info["sha256"], "note": note, "selected_at": core.timestamp()}, reviewed=True)
    if repair_choice:
        review.update(repair=repair_choice, base_sha256=original["sha256"])
        state.setdefault("local_results", {})[key] = record
    if decision == "approve":
        for name, order in options.items():
            order["shot_selection"] = {"shot":key, "sha256":record["sha256"], "adopted":name == repair_choice}
            stops = order.get("production_stops", [])
            if stops and not stops[-1].get("closed_at"):
                stops[-1]["closed_at"] = core.timestamp()
    if tracks:
        collection = state.setdefault("edit_tracks", {}).setdefault(episode["episode_id"], {})
        for name, receipt in tracks.items():
            collection.setdefault(name, dict(receipt, at=core.timestamp()))
        review["edit_tracks"] = list(tracks)
    review.update(id=fingerprint(review), at=core.timestamp())
    state.setdefault("reviews", {})[key] = review
    flow = roles.order(state, episode.get("episode_id"))
    if flow and key in flow.get("blocked", {}).get("candidates", []):
        flow.pop("blocked")
    core.write_state(directory, state)
    return review


def generation_capacity(project, state, limit):
    if type(limit) is not int or limit < 1:
        raise Error("max_in_flight must be positive")
    if "max_in_flight" in project:
        configured = project["max_in_flight"]
        if type(configured) is not int or configured <= 0:
            raise Error("Project max_in_flight must be positive")
        limit = min(limit, configured)
    active = {key for key, record in state["operations"].items() if record.get("phase") in ACTIVE}
    return max(0, limit - len(active)), active


def dispatch(directory, project, episode, state, limit, *, prepare_nodes=True):
    ep = episode.get("episode_id")
    if ep in state.get("role_workflows", {}):
        stage = roles.cursor(directory, project, state, ep)[0]
        if stage in (*roles.ROLES[:4], "asset_sync") or episode != core.read_json(core.episode_path(directory, ep)):
            raise Error("Complete the current creative role on the named episode before dispatch")
    slots, active = generation_capacity(project, state, limit)
    plan = build_plan(directory, project, episode, state)
    managed_video = ep in state.get("role_workflows", {}) and canvas_video.enabled(directory, project)
    if managed_video or project.get("generator") == "jimeng-novel":
        slots = min(slots, 100)
    if prepare_nodes and managed_video and any(i["status"] == "prepare_node" for i in plan["items"]):
        canvas_video.synchronize(directory, project, episode, state, plan)
        plan = build_plan(directory, project, episode, state)
    ready = plan["ready"]
    if not ready or not slots:
        return {"submitted": [], "in_flight": len(active), "plan": plan}
    # Free node setup may already exist; restrict the paid batch to the authorized versions.
    shots = {core.shot_key(s): s for s in episode["shots"]}
    auth = project["generation_authorization"]
    scope = auth.get("scope")
    scoped = [key for key in ready if isinstance(scope, list) and (key in scope or "*" in scope)][:slots]
    if not scoped:
        raise Error("No ready shot in the authorized scope")
    batch = [shots[k] for k in scoped]
    for shot in batch:
        core.check_budget(project, state, shot, 0)
    identities = {i["shot"]: i["inputs"] for i in plan["items"]}
    if managed_video:
        receipt = state["video_nodes"][scoped[0]]
        canvas, team = canvas_assets.resolve_space(directory, canvas_assets.target(directory, project))
        if (canvas, team) != (receipt["project_id"], receipt["team_id"]):
            raise Error("Video node receipt belongs to another canvas or space")
        return novel_batch.submit(directory, dict(project, canvas_project_id=canvas, team_id=team), state, batch,
                                  identities, prepared=state["video_nodes"], episode_id=ep)
    if project.get("generator") == "jimeng-novel":
        return novel_batch.submit(directory, project, state, batch, identities, episode_id=ep)
    for shot in batch:
        core.execute_step("save", directory, project, state, shot)
        state["operations"][core.shot_key(shot)]["episode_id"] = ep
        core.execute_step("quote", directory, project, state, shot)
    total = sum(core.credits(state["operations"][k]["quote_credits"]) for k in scoped)
    core.check_budget(project, state, batch[0], total)
    done = []
    for shot in batch:
        key = core.shot_key(shot)
        state["operations"][key]["schedule_inputs"] = identities[key]
        core.write_state(directory, state)
        if continuity.requires_recheck(shot):
            core.check_targets(directory, project, episode, state, [shot], identities)
        core.execute_step("run", directory, project, state, shot)
        done.append(key)
    return {"submitted": done}


def recover(directory, project, state, keys=None):
    items, errors = [], []
    for key, record in state["operations"].items():
        if keys is not None and key not in keys:
            continue
        if (record.get("phase") == "downloaded" and record.get("visual_audit", {}).get("status") == "pending"
                and Path(record["file"]).is_file() and core.sha256(Path(record["file"])) == record["sha256"]):
            core.audit_download(directory, state, record)
            if not record.get("settlement_pending"):
                items.append({"shot": key, "phase": record["phase"], "visual_audit": record["visual_audit"]})
                continue
        if not record.get("settlement_pending") and record.get("phase") not in ACTIVE and not (record.get("phase") == "downloaded" and
                (not Path(record["file"]).is_file() or core.sha256(Path(record["file"])) != record.get("sha256"))):
            continue
        try:
            if record.get("generator") == "jimeng-novel":
                result = novel_batch.resume(directory, state, key)
            else:
                shot_id, revision = key.rsplit("@", 1)
                # Resume follows the original provider even if project configuration has changed.
                origin = dict(project, generator=record.get("generator", "dreamina"))
                result = core.execute_step("resume", directory, origin, state, {"shot_id": shot_id, "revision": revision})
            items.append({"shot": key, "phase": result["phase"]})
            if result.get("visual_audit"):
                items[-1]["visual_audit"] = result["visual_audit"]
        except (OSError, Error) as exc:
            errors.append({"shot": key, "error": str(exc)})
    return {"items": items, "errors": errors}


def audit_final_pictures(directory, state, ep, info, flow, *, historical=False):
    sheet_path = core.episode_path(directory, ep)
    if sheet_path.is_file():
        _, sheet = core.load_inputs(directory, ep)
    else:
        root_sheet = directory / "shots.json"
        sheet = core.read_json(root_sheet) if root_sheet.is_file() else {}
        if sheet.get("episode_id") != ep:
            if flow:
                raise Error("Missing shot sheet for " + ep)
            return None  # Historical master imports without a production sheet.
        core.validate_inputs(core.read_json(directory / "project.json"), sheet, ep)

    if flow:
        editor = flow["accepted"].get("film-editor", {})
        details = editor.get("details", {})
        delivery = flow.get("delivery")
        if not delivery or not details.get("timeline") or details.get("video_sha256") != info["sha256"]:
            raise Error("Missing exact editor timeline or review package for this candidate")
        timeline = (directory / details["timeline"]).resolve()
        ref = next((r for r in editor.get("references", []) if (directory / r["file"]).resolve() == timeline), None)
        if not ref:
            raise Error("Editor timeline has no signed file reference")
        signed = {"file": str(timeline), "sha256": ref["sha256"]}
        media.verified(signed)
        report = finecut.audit_candidate(directory, sheet, state, delivery, timeline, info, historical=historical)
        media.verified(signed)
        return report

    for delivery in state.get("assemblies", {}).values():
        if delivery.get("episode_id") != ep:
            continue
        folder = Path(delivery["directory"])
        manifest = folder / "manifest.json"
        if (manifest.is_file() and core.sha256(manifest) == delivery["manifest_sha256"]
                and core.read_json(manifest)["files"].get("video.mp4") == info["sha256"]):
            return finecut.audit_candidate(directory, sheet, state, delivery, folder / "render.json", info)
    raise Error("Candidate has no approved picture timeline or exact registered rough-cut package")


def final_record(directory, state, episode_id, version, file, note, repair=None):
    core.identifier(episode_id, "episode")
    core.identifier(version, "version")
    if not note.strip():
        raise Error("Record the creator's approval")
    flow = roles.order(state, episode_id, repair)
    if repair and flow and shot_edits.bound_shot(state, episode_id, flow):
        raise Error("Use shot review to select a single-shot repair; pin-final requires an episode master")
    if repair and flow is None:
        raise Error("Unknown dialogue repair")
    if repair is None:
        for name, other in state.get("dialogue_repairs", {}).get(episode_id, {}).items():
            editorial = other.get("accepted", {}).get("film-editor", {}).get("details", {})
            if editorial and core.sha256(file) == editorial["video_sha256"]:
                raise Error("Use --repair {} to pin its exact reviewed candidate".format(name))
    if flow is not None:
        project = core.read_json(directory / "project.json")
        if repair is None:
            refresh_role_delivery(directory, project, state, episode_id)
        stage = roles.cursor(directory, project, state, episode_id, repair)[0]
        if stage != "creator":
            raise Error("The creative workflow still requires " + stage)
        accepted = flow["accepted"]["quality-reviewer"]["details"]
        if accepted["decision"] != "pass" or core.sha256(file) != accepted["video_sha256"]:
            raise Error("Pin the exact episode candidate that passed final QC")
        if repair:
            current = state.get("current_final", {}).get(episode_id)
            repeated = current == version and flow.get("pinned", {}).get("sha256") == accepted["video_sha256"]
            if current != flow["change"]["pinned_at_start"] and not repeated:
                raise Error("Episode final changed since this repair started; rebase on the new final")
    info = media.inspect_media(file, "video", decode=True, count_frames=True)
    if not info.get("video_frames"):
        raise Error("Cannot locate the final frame")
    if repair is None:
        picture_audit = audit_final_pictures(directory, state, episode_id, info, flow)
        if picture_audit is not None:
            finecut.require_approved_cut(picture_audit)
    entry = {"version": version, "file": str(file.resolve()), "sha256": info["sha256"],
             "frames": info["video_frames"], "last_frame": info["video_frames"] - 1, "seconds": info["duration"], "note": note}
    if flow is not None and accepted.get("dialogue"):
        entry["dialogue"] = {k:accepted["dialogue"][k] for k in ("report","subtitles","scope_ms")}
    history = state.setdefault("finals", {}).setdefault(episode_id, {})
    if version in history and any(history[version].get(k) != v for k, v in entry.items()):
        raise Error("A different file or decision already occupies this final version")
    entry.update(extract_frame(directory / "media" / "finals" / episode_id / version, file, info["sha256"], entry["last_frame"]))
    if core.sha256(file) != entry["sha256"]:
        raise Error("Master changed while extracting its final frame")
    history[version] = entry
    project = core.read_json(directory / "project.json")
    stamp = handoffs.materialize(directory, project, state, episode_id, version, flow=flow, repair=bool(repair))
    old_version = state.get("current_final", {}).get(episode_id)
    if old_version and old_version != version:
        legacy = any(f.get("previous") == episode_id and not f.get("opening_handoff")
                     for f in state.get("role_workflows", {}).values())
        if legacy and old_version not in state.get("episode_handoffs", {}).get(episode_id, {}):
            old = history[old_version]
            if all((directory/old[k]).is_file() and core.sha256(directory/old[k]) == old[h]
                   for k,h in (("file","sha256"),("tail","tail_sha256"))):
                handoffs.materialize(directory, project, state, episode_id, old_version)
        for child_ep, child in state.get("role_workflows", {}).items():
            if child.get("previous") != episode_id:
                continue
            if child["history"] or core.episode_path(directory,child_ep).is_file():
                # Existing work keeps the version used by its first creative handoff.
                opened = child.setdefault("previous_version", old_version)
                original = state.get("episode_handoffs", {}).get(episode_id, {}).get(opened)
                if not child.get("opening_handoff") and original:
                    child.update(opening_handoff=original, legacy_previous_path=True)
            else:
                child.update(previous_version=version, opening_handoff=stamp)
    state.setdefault("current_final", {})[episode_id] = version
    if flow is not None:
        flow["pinned"] = {"version": version, "sha256": entry["sha256"]}
        stops = flow.get("production_stops",[])
        if stops and not stops[-1].get("closed_at"):
            stops[-1]["closed_at"] = core.timestamp()
    core.write_state(directory, state)
    return dict(entry, handoff=stamp, downstream_reviews=handoffs.downstream(directory,state,episode_id),
                opening_updates=handoffs.opening_updates(state,episode_id))


def final_files_match(directory, entry):
    refs = [
        {"file": entry["file"], "sha256": entry["sha256"]},
        {"file": entry["tail"], "sha256": entry["tail_sha256"]},
    ]
    attachments = entry.get("dialogue", {})
    refs.extend(attachments[k] for k in ("report", "subtitles") if k in attachments)
    for ref in refs:
        path = directory / ref["file"]
        if not path.is_file() or core.sha256(path) != ref["sha256"]:
            return False
    return True


def plan_final_status(directory, state, ep):
    version = state.get("current_final", {}).get(ep)
    if version is None:
        return None
    entry = state["finals"][ep][version]
    final = {k: entry[k] for k in ("file", "frames", "seconds", "last_frame")}
    final.update(version=version, verified=final_files_match(directory, entry))
    stamp = state.get("episode_handoffs", {}).get(ep, {}).get(version)
    if not stamp:
        final["handoff"] = {"status": "missing"}
        return final
    handoff = {"file": stamp["file"], "status": "needs_check"}
    if stamp.get("summary"):
        handoff["summary"] = stamp["summary"]
    try:
        package = handoffs.read(stamp, verify_assets=False)
        if ((package["episode_id"], package["version"]) != (ep, version)
                or package["video"]["sha256"] != entry["sha256"]
                or (package["tail"]["sha256"], package["tail"]["frame"]) != (entry["tail_sha256"], entry["last_frame"])
                or package["frames"] != entry["frames"]):
            raise Error("交接单与当前定稿或实际末帧不一致")
    except (Error, OSError, KeyError, TypeError) as exc:
        handoff["reason"] = str(exc)
    else:
        handoff["status"] = "verified"
    final["handoff"] = handoff
    return final


def add_plan_status(directory, state, plan, *, check_canvas=False):
    ep = plan["episode_id"]
    active = {row["shot"].rsplit("@", 1)[0]: row["shot"] for row in plan["items"]}
    registered = {key: node for key, node in state.get("video_nodes", {}).items()
                  if node.get("episode_id") == ep and node.get("node_id")}
    plan["final"] = plan_final_status(directory, state, ep)
    plan["superseded_nodes"] = []
    for key in sorted(registered):
        replacement = active.get(key.rsplit("@", 1)[0])
        if replacement and replacement != key:
            plan["superseded_nodes"].append({
                "shot": key, "replacement": replacement,
                "has_local_operation": key in state["operations"],
            })
    if check_canvas:
        readback = canvas_video.read_plan_nodes(directory, registered)
        plan["canvas_readback"] = [
            dict(readback[key], shot=key, in_edit_order=key in active.values()) for key in sorted(readback)
        ]
    return plan


def overview(directory, project, state):
    finals = {}
    for ep, version in state.get("current_final", {}).items():
        entry = state["finals"][ep][version]
        finals[ep] = dict(entry, verified=final_files_match(directory, entry))
    accounts = {}
    for key, record in state["operations"].items():
        unit = record.get("generator", "dreamina")
        totals = accounts.setdefault(unit, {"settled": 0, "reserved": 0, "unresolved": []})
        if record.get("actual_credits") is not None:
            totals["settled"] += core.credits(record["actual_credits"])
        elif record.get("reserved_credits") is not None:
            totals["reserved"] += core.credits(record["reserved_credits"])
        elif record.get("phase") in ACTIVE | {"failed", "downloaded"}:
            totals["unresolved"].append(key)
    for totals in accounts.values():
        totals.update(settled=str(totals["settled"]), reserved=str(totals["reserved"]))
    return {"project_id": project["project_id"], "episode_target_seconds": project.get("episode_target_seconds"),
            "production_stops": {ep:{"episode":state.get("role_workflows",{}).get(ep,{}).get("production_stops",[]),
                                     "repairs":{k:v["production_stops"] for k,v in state.get("dialogue_repairs",{}).get(ep,{}).items()
                                                if v.get("production_stops")}}
                                 for ep in sorted(set(state.get("role_workflows",{})) | set(state.get("dialogue_repairs",{})))},
            "episode_handoffs":state.get("episode_handoffs", {}),
            "downstream_reviews":handoffs.downstream(directory,state), "opening_updates":handoffs.opening_updates(state),
            "dialogue_repairs": {ep: {name: {"base": f["change"]["base"], "frame_range": f["change"]["frame_range"],
                                             "accepted_roles": list(f["accepted"]), "pinned": f.get("pinned")}
                                      for name, f in orders.items()} for ep, orders in state.get("dialogue_repairs", {}).items()},
            "finals": finals, "cost_by_generator": accounts,
            "review_packages": [{"episode_id": v.get("episode_id"), "directory": v["directory"]}
                                for v in state.get("assemblies", {}).values()],
            "operations": {key: {k: r.get(k) for k in (
                "phase", "batch_id", "submit_id", "generation_id", "thread_id", "reserved_credits",
                "actual_credits")} for key, r in state["operations"].items()}}


def assemble(directory, project, episode, state, size):
    plan = build_plan(directory, project, episode, state)
    pending = [i["shot"] for i in plan["items"] if i["status"] not in ("approved", "local_still")]
    if pending:
        raise Error("Shots still require approval: " + ", ".join(pending))
    cut = copy.deepcopy(episode)
    versions = []
    for shot in media.plan_shots(cut):
        audio = shot.get("audio", {}).get("file")
        if audio:
            versions.append(core.sha256(directory / audio))
        if shot.get("render_mode") == "still":
            versions.append(media.reference_image(directory, state, shot)["sha256"])
            continue
        review = state["reviews"][core.shot_key(shot)]
        shot["approved_source"] = dict(review)
        shot["edit_in_seconds"], shot["planned_edit_seconds"] = frame_window(
            Path(review["file"]), review["start_frame"], review["end_frame"])
    signature = fingerprint({"cut": cut, "extra_media": versions, "size": size, "fps": media.planning_fps(project),
                             "project_name": project.get("name"), "target": project.get("episode_target_seconds")})
    cached = state.get("assemblies", {}).get(signature)
    if cached:
        manifest = Path(cached["directory"]) / "manifest.json"
        if manifest.is_file() and core.sha256(manifest) == cached["manifest_sha256"]:
            files = core.read_json(manifest)["files"]
            if all((manifest.parent / k).is_file() and core.sha256(manifest.parent / k) == v for k, v in files.items()):
                return dict(cached, reused=True)
    rendered = media.render(directory, project, cut, state, "rough-cut", size, media.planning_fps(project))
    packaged = media.package(directory, project, Path(rendered["directory"]))
    packaged["episode_id"] = episode.get("episode_id")
    packaged["manifest_sha256"] = core.sha256(Path(packaged["directory"]) / "manifest.json")
    state.setdefault("assemblies", {})[signature] = packaged
    core.write_state(directory, state)
    return dict(packaged, reused=False)


def role_source(directory, project, episode, state):
    plan = build_plan(directory, project, episode, state)
    sources = []
    for item, shot in zip(plan["items"], core.batch_shots(episode)):
        audio = shot.get("audio", {}).get("file")
        audio_path = directory / audio if audio else None
        sources.append((item["shot"], item["status"], item["inputs"],
                        state.get("reviews", {}).get(item["shot"], {}).get("id"),
                        core.sha256(audio_path) if audio_path and audio_path.is_file() else None))
    return fingerprint(sources)


def refresh_role_delivery(directory, project, state, ep):
    flow = state["role_workflows"][ep]
    delivery = flow.get("delivery")
    if not delivery:
        return
    manifest = Path(delivery["directory"]) / "manifest.json"
    valid = manifest.is_file() and core.sha256(manifest) == delivery["manifest_sha256"]
    if valid:
        valid = all((manifest.parent / name).is_file() and core.sha256(manifest.parent / name) == checksum
                    for name, checksum in core.read_json(manifest)["files"].items())
    sheet = core.episode_path(directory, ep)
    if (not valid or not sheet.is_file() or
            role_source(directory, project, core.read_json(sheet), state) != delivery["source"]):
        roles.invalidate_delivery(directory, state, ep)


def shot_review_task(directory, project, state, episode, plan):
    candidates = review_queue.candidates(directory, project, state, episode, plan)
    flow, facts = roles.context(directory, project, state, episode["episode_id"])
    packet = dict(roles.skill("quality-reviewer"), stage="shot_review", candidates=candidates, coordinator="总导演",
                route="new_episode", selected_skills=list(roles.ROLES),
                inputs=facts, upstream={key: dict(flow["accepted"][key]["artifact"], receipt_id=flow["accepted"][key]["id"])
                                        for key in roles.ROLES[:4]},
                project_dir=str(directory), episode=episode["episode_id"],
                task_id=fingerprint([facts, [flow["accepted"][k]["id"] for k in roles.ROLES[:4]], candidates]),
                shot_sheet=str(core.episode_path(directory, episode["episode_id"])),
                output="单镜 JSON：shot、decision（approve/revise）、start_frame、end_frame。若采用修订版，附 repair 与 candidate_sha256；有修订候选而采用原片时明确原片哈希。note 写实际审片证据。可在 usable_tracks 单独签收另一用途的音轨或画面范围。")
    return roles.with_blocker(flow, packet)


def previs_task(directory, episode, state, plan, *, shot=None, token=None):
    first_blocked = None
    for status in previs.STAGES:
        for item in plan["items"]:
            if item["status"] != status or (shot and item["shot"] != shot):
                continue
            job = previs.packet(directory, episode, state, item)
            if token and job["task_id"] != token:
                continue
            if "blocked" not in job or shot or token:
                return job
            first_blocked = first_blocked or job
    return first_blocked


def prepare_previs(directory, project, state, episode):
    if canvas_video.enabled(directory, project):
        return previs.prepare(directory, project, episode, state)
    return []


def ensure_dialogue_audit(directory, ep, repair=None):
    # ASR can take longer than a platform poll. Work outside the project lock, then check the inputs again.
    if not ep:
        return None
    project = core.read_json(directory / "project.json")
    state = core.load_state(directory, project)
    flow = roles.order(state, ep, repair)
    if not flow or flow.get("shot_selection") or "film-editor" not in flow["accepted"]:
        return None
    if roles.cursor(directory, project, state, ep, repair)[0] != "dialogue_audit":
        return flow.get("dialogue_audit")
    spec = dialogue.request(project, state, ep, repair, flow)
    stamp = dialogue.audit(directory, spec)
    with core.project_lock(directory, wait=True):
        project = core.read_json(directory / "project.json")
        state = core.load_state(directory, project)
        flow = roles.order(state, ep, repair)
        if (not flow or "film-editor" not in flow["accepted"]
                or dialogue.request(project, state, ep, repair, flow) != spec
                or roles.cursor(directory, project, state, ep, repair)[0] not in ("dialogue_audit","quality-reviewer","creator")):
            raise Error("Edited candidate or dialogue reference changed during recognition; resume the current version")
        flow["dialogue_audit"] = stamp
        core.write_state(directory, state)
    return stamp


def current_role_task(directory, project, state, ep, repair=None, *, focus=None, shot=None, provider=None):
    active_provider = roles.resolve_provider(directory, explicit=provider, project=project, for_subprocess=False)
    flow = roles.order(state, ep, repair)
    if repair and flow and flow.get("shot_selection"):
        return {"stage":"complete", "selection":flow["shot_selection"], "provider":active_provider}
    if flow is None:
        raise Error("Start a role workflow for this episode with role-start --brief")
    if repair is None:
        refresh_role_delivery(directory, project, state, ep)
    packet = roles.task(directory, project, state, ep, repair)
    if packet["stage"] == "production":
        _, episode = core.load_inputs(directory, ep)
        plan = build_plan(directory, project, episode, state)
        if any(i["status"] == "prepare_previs" for i in plan["items"]):
            prepare_previs(directory, project, state, episode)
            plan = build_plan(directory, project, episode, state)
        preview = previs_task(directory, episode, state, plan, shot=shot)
        if shot:
            if preview:
                return dict(preview, provider=active_provider)
            raise Error("No pending previs task for " + shot)
        fixes = plan["shot_rework"]
        if fixes and focus == "shot_rework":
            return dict(roles.task(directory, project, state, ep, shot_rework=fixes), provider=active_provider)
        if any(i["status"] == "await_review" for i in plan["items"]):
            return dict(shot_review_task(directory, project, state, episode, plan), provider=active_provider)
        if preview and "blocked" not in preview:
            return dict(preview, provider=active_provider)
        if fixes:
            return dict(roles.task(directory, project, state, ep, shot_rework=fixes), provider=active_provider)
        if preview:
            return dict(preview, provider=active_provider)
        if roles.route_shot_rework(directory, state, ep, plan, episode):
            return dict(roles.task(directory, project, state, ep), provider=active_provider)
    return dict(packet, provider=active_provider)


def submit_role(directory, project, state, ep, role, token, file, note, repair=None):
    if not repair and role in ("art-director","cinematographer"):
        content = core.read_json(roles.project_file(directory,str(file)))
        if "image_requests" in content:
            if set(content)!={"image_requests"}:
                raise Error("Submit image requests separately from an accepted deliverable")
            flow = roles.order(state,ep)
            if not flow:
                raise Error("Image requests require an active role order")
            order_key = image_jobs.digest([role,token,content["image_requests"]])
            submitted = flow.get("image_orders",{}).get(order_key)
            if submitted:
                return dict(submitted,reused=True)
            packet = current_role_task(directory,project,state,ep,focus="shot_rework")
            if packet.get("task_id")!=token or packet.get("role")!=role:
                packet = None
                if core.episode_path(directory,ep).is_file() and roles.cursor(directory,project,state,ep)[0]=="production":
                    _, episode = core.load_inputs(directory,ep)
                    packet = previs_task(directory,episode,state,build_plan(directory,project,episode,state),token=token)
            if not packet or packet.get("role")!=role or packet.get("task_id")!=token or packet["stage"] not in ("role","shot_rework","previs_materials"):
                raise Error("Image request belongs to a stale or different role task")
            return image_jobs.enqueue(directory,state,ep,packet,content["image_requests"])
    if (repair is None and role in ("director", "cinematographer") and roles.order(state, ep)
            and roles.cursor(directory, project, state, ep)[0] == "production" and canvas_video.enabled(directory, project)):
        _, episode = core.load_inputs(directory, ep)
        plan = build_plan(directory, project, episode, state)
        packet = previs_task(directory, episode, state, plan, token=token)
        if packet and packet["role"] == role:
            if packet["stage"] == image_jobs.STAGE:
                raise Error("Finish or reconcile the image job before approving its materials")
            rec = previs.submit(directory, state, packet, core.read_json(roles.project_file(directory, str(file))), note)
            prepare_previs(directory, project, state, episode)
            plan = build_plan(directory, project, episode, state)
            return dict(rec, video_nodes=canvas_video.synchronize(directory, project, episode, state, plan))
    if role == "cinematographer" and repair is None:
        packet = current_role_task(directory, project, state, ep, focus="shot_rework")
        if packet.get("task_id") == token and packet["stage"] == "shot_rework":
            submission = core.read_json(roles.project_file(directory, str(file)))
            check = submission.get("confirm_handoff")
            if check is not None:
                if not isinstance(check, dict):
                    raise Error("Expected a confirm_handoff object")
                _, episode = core.load_inputs(directory, ep)
                return handoffs.confirm(directory,state,episode,check.get("shot"),check.get("episode"),
                                        check.get("version"),check.get("token"),note)
        if packet.get("task_id") == token and "canvas_assets" in packet:
            canvas_assets.recheck(directory, project, state, ep, packet["canvas_assets"])
    record = roles.submit(directory, project, state, ep, role, token, file, note, build_plan, repair)
    if role == "art-director" and repair is None:
        return dict(record, canvas_sync=canvas_assets.synchronize(directory, project, state, ep))
    if role == "cinematographer" and repair is None and canvas_video.enabled(directory, project):
        _, episode = core.load_inputs(directory, ep)
        boards = prepare_previs(directory, project, state, episode)
        plan = build_plan(directory, project, episode, state)
        return dict(record, previs_boards=boards, video_nodes=canvas_video.synchronize(directory, project, episode, state, plan))
    return record


def run_role(directory, ep, repair=None, *, retry_blocked=True, provider=None):
    ensure_dialogue_audit(directory, ep, repair)
    core.identifier(ep, "episode")
    with roles.director_lock(directory):
        return execute_role(directory, ep, repair, retry_blocked=retry_blocked, provider=provider)


def generate_role_image(directory, ep, packet, provider=None):
    key = packet["job_id"]
    with core.project_lock(directory,wait=True):
        project = core.read_json(directory/"project.json")
        active = roles.resolve_provider(directory, explicit=provider, project=project, for_subprocess=True)
        state = core.load_state(directory,project)
        current = current_role_task(directory,project,state,ep,focus=packet["owner_stage"],shot=packet.get("shot"),provider=active)
        if current.get("job_id") != key or current.get("task_id") != packet["task_id"]:
            raise Error("Image task changed before generation")
        job = image_jobs.find(state,ep,key)
        if active == "gemini":
            return role_handoff(
                {"provider": "gemini", "note": "当前后端为 gemini，请使用内置生图工具生成后通过 image-result --provider gemini 提交。"},
                current,
            )
        reply_path = image_jobs.result_path(directory,ep,job)
        launch = job["status"]=="pending"
        if not launch and ("blocked" in current or job["status"]!="started" or not reply_path.is_file()):
            return role_handoff({},current)
        if launch:
            image_jobs.reserve(directory,state,ep,job,provider=active)
    error = None
    if launch:
        try:
            reply = roles.run_codex(directory,dict(packet,reply_file=str(reply_path)))
            # Also accept transports that return the receipt directly.
            if not reply_path.is_file():
                reply_path.parent.mkdir(parents=True,exist_ok=True)
                media.write_json(reply_path,reply)
        except (Error,OSError,ValueError,subprocess.TimeoutExpired) as exc:
            error=str(exc)
    with core.project_lock(directory,wait=True):
        state=core.load_state(directory,project)
        job=image_jobs.find(state,ep,key)
        try:
            if error and not reply_path.is_file():
                raise Error(error)
            image=image_jobs.collect(directory,state,ep,job,provider=active)
        except (Error,OSError,ValueError,KeyError,TypeError) as exc:
            note="需核对原生图任务：" + str(exc)
            job.update(status="needs_check",error=note)
            core.write_state(directory,state)
            return {"next_action":"role_blocked","role":packet["role"],"stage":image_jobs.STAGE,
                    "job_id":key,"note":note}
        return {"next_action":"role_completed","role":packet["role"],"stage":image_jobs.STAGE,
                "record":{"job_id":key,"image":image}}


def execute_role(directory, ep, repair=None, *, retry_blocked=True, provider=None):
    with core.project_lock(directory):
        project = core.read_json(directory / "project.json")
        active = roles.resolve_provider(directory, explicit=provider, project=project, for_subprocess=True)
        state = core.load_state(directory, project)
        packet = current_role_task(directory, project, state, ep, repair, provider=active)
    if packet["stage"] == image_jobs.STAGE:
        return generate_role_image(directory,ep,packet,provider=provider)
    if packet["stage"] not in ("role", "shot_review", "shot_rework", *previs.STAGES):
        return {"next_action": packet["stage"]}
    if "blocked" in packet and not retry_blocked:
        return role_handoff({}, packet)
    if active == "gemini":
        return role_handoff(
            {"provider": "gemini", "note": "当前后端为 gemini，请由当前总导演直接完成该工单并通过 role-submit 提交。"},
            packet,
        )
    # Creative work is outside the lock. Recheck the handoff before adopting anything.
    reply = roles.run_codex(directory, packet)
    note = roles.required_text(reply.get("note"), "worker note")
    if reply.get("status") not in ("ready", "blocked"):
        raise Error("Invalid role worker status")
    with core.project_lock(directory, wait=True):
        project = core.read_json(directory / "project.json")
        state = core.load_state(directory, project)
        current = current_role_task(directory, project, state, ep, repair, focus=packet["stage"],
                                    shot=packet.get("shot") if packet["stage"] in previs.STAGES else None)
        data = None
        if packet["stage"] == "shot_review" and reply["status"] == "ready":
            data = json.loads(roles.required_text(reply.get("content"), "worker content"))
            if (not isinstance(data, dict) or data.get("decision") not in ("approve", "revise")
                    or data.get("shot") not in {i["shot"] for i in packet["candidates"]}):
                raise Error("Worker must identify one of the pending candidates")
        if current.get("task_id") != packet["task_id"]:
            # Another result may have arrived while the reviewer watched this source.
            selected = next((c for c in packet.get("candidates", []) if data and c["shot"] == data["shot"]), None)
            if (not selected or current["stage"] != "shot_review" or packet["inputs"] != current["inputs"]
                    or packet["upstream"] != current["upstream"] or selected not in current["candidates"]):
                raise Error("Role task changed while the worker was running")
        if reply["status"] == "blocked":
            blocked = {"task_id": packet["task_id"], "stage": packet["stage"], "role": packet["role"],
                       "note": note, "at": core.timestamp()}
            if packet["stage"] == "shot_review":
                blocked["candidates"] = [item["shot"] for item in packet["candidates"]]
            field = "shot_rework_blocked" if packet["stage"] == "shot_rework" else "blocked"
            if packet["stage"] in previs.STAGES:
                roles.order(state, ep)["previs"][packet["shot"]]["blocked"] = blocked
            else:
                roles.order(state, ep, repair)[field] = blocked
            core.write_state(directory, state)
            return {"next_action": "role_blocked", "role": packet["role"], "note": note, "blocked": blocked}
        if data is not None:
            _, episode = core.load_inputs(directory, ep)
            shot = next(s for s in episode["shots"] if core.shot_key(s) == data["shot"])
            rec = review_shot(directory, project, episode, state, shot, data["decision"], note,
                              data.get("start_frame"), data.get("end_frame"), data.get("usable_tracks"),
                              data.get("repair"), data.get("candidate_sha256"), data.get("scene_note"))
        else:
            content = roles.required_text(reply.get("content"), "worker content")
            path = roles.stage_result(directory, ep, packet["role"], content.encode("utf-8"))
            rec = submit_role(directory, project, state, ep, packet["role"], packet["task_id"], path, note, repair)
    return {"next_action": "role_completed", "role": packet["role"], "stage": packet["stage"], "record": rec}


def role_handoff(result, packet, action="role_task"):
    result = dict(result, next_action=action, role_task=packet)
    if "blocked" in packet:
        result.update(next_action="role_blocked", role=packet["role"], note=packet["blocked"]["note"])
    return result


def brief_output(directory, ep, result):
    """A desktop status update plus the exact full payload for on-demand inspection."""
    keys = ("next_action", "background_next_action", "episode", "episode_id", "repair", "route",
            "provider", "stage", "role", "task_id", "shot", "job_id", "note", "stop_id", "errors",
            "awaiting_authorization", "capacity_blockers")
    brief = {k: result[k] for k in keys if k in result}
    packet = result.get("role_task", result)
    for k in ("provider", "stage", "role", "task_id", "shot", "job_id", "blocked", "av_script", "scene_check"):
        if k in packet:
            brief[k] = packet[k]
    if packet.get("stage") == "shot_review" and packet.get("candidates"):
        first = packet["candidates"][0]
        brief["first_review"] = {k:first[k] for k in ("shot","file","downstream_shots","repairs")}
        if first.get("visual_audit"):
            brief["first_review"]["visual_audit"] = first["visual_audit"]
    if "order" in result:
        brief["order"] = {k: v for k, v in result["order"].items() if k in keys}
    plan = result.get("plan", result)
    if "items" in plan and "ready" in plan:
        by_status = {}
        for item in plan["items"]:
            by_status.setdefault(item["status"], []).append(item["shot"])
        brief["shots"] = by_status
        audits = {item["shot"]: item["visual_audit"] for item in plan["items"] if item.get("visual_audit")}
        if audits:
            brief["visual_audits"] = audits
        for field in ("final", "superseded_nodes", "canvas_readback"):
            if field in plan:
                brief[field] = plan[field]
    scope = ep or result.get("episode_id") or packet.get("inputs", {}).get("episode") or "_project"
    brief["full_result"] = roles.context_ref(directory, scope, result)
    return brief


def advance(directory, episode_id, limit, size, repair=None, *, wait_for_lock=False):
    ensure_dialogue_audit(directory, episode_id, repair)
    with core.project_lock(directory, wait=wait_for_lock):
        project = core.read_json(directory / "project.json")
        state = core.load_state(directory, project)
        flow = roles.order(state, episode_id, repair)
        if repair and flow is None:
            raise Error("Unknown dialogue repair; open the work order with role-start")
        managed = flow is not None
        if repair and flow and flow.get("shot_selection"):
            return {"next_action":"complete", "repair":repair, "selection":flow["shot_selection"]}
        if managed:
            if repair is None:
                refresh_role_delivery(directory, project, state, episode_id)
            packet = roles.task(directory, project, state, episode_id, repair)
            if packet["stage"] == "dialogue_audit":
                return {"next_action":"dialogue_audit"}
            if packet["stage"] == "asset_sync":
                sync = canvas_assets.synchronize(directory, project, state, episode_id)
                if sync["status"] == "pending":
                    return {"next_action": "poll", "asset_sync": sync}
                packet = roles.task(directory, project, state, episode_id)
            if packet["stage"] in ("role",image_jobs.STAGE):
                recovery = {"items": [], "errors": []}
                last = next((r for r in reversed(flow["history"])
                             if r["role"] == "cinematographer"), None)
                if last:
                    prior = core.read_json(Path(last["snapshot"]))
                    recovery = recover(directory, project, state, {core.shot_key(s) for s in prior["shots"]})
                return role_handoff({"recovered": recovery["items"], "errors": recovery["errors"]}, packet)
            if packet["stage"] == "creator":
                candidate = flow["accepted"]["film-editor"]["details"]
                shot_key = shot_edits.bound_shot(state, episode_id, flow) if repair else None
                if shot_key:
                    return {"next_action":"complete" if flow.get("shot_selection") else "review_shots", "shot":shot_key,
                            "repair": repair, "candidate":candidate}
                pinned = state.get("current_final", {}).get(episode_id)
                approved = state.get("finals", {}).get(episode_id, {}).get(pinned, {})
                qc = flow["accepted"]["quality-reviewer"]["details"]
                def matches(record):
                    return (candidate["video_sha256"] == record.get("sha256") and
                            (not qc.get("dialogue") or record.get("dialogue", {}).get("subtitles") == qc["dialogue"]["subtitles"]))
                complete = matches(approved) or any(matches(v) for v in state.get("finals", {}).get(episode_id, {}).values())
                if qc.get("dialogue"):
                    candidate = dict(candidate, dialogue=qc["dialogue"])
                    if qc["dialogue"]["scope_ms"] is None:
                        candidate.update(edit_subtitles=candidate.get("subtitles"), subtitles=qc["dialogue"]["subtitles"]["file"])
                action = "complete" if complete else "creator_approval"
                if repair and not complete and flow["change"]["pinned_at_start"] != pinned:
                    action = "rebase_repair"
                return {"next_action": action,
                        "candidate": candidate}
        project, episode = core.load_inputs(directory, episode_id)
        if not managed and episode.get("episode_id") in state.get("role_workflows", {}):
            raise Error("Select the named role-managed episode with --episode")
        episode_keys = {core.shot_key(s) for s in episode["shots"]}
        recovered = recover(directory, project, state, episode_keys)
        plan = build_plan(directory, project, episode, state)
        if managed and any(i["status"] == "prepare_previs" for i in plan["items"]):
            prepare_previs(directory, project, state, episode)
            plan = build_plan(directory, project, episode, state)
        video_sync = None
        if managed and any(i["status"] == "prepare_node" for i in plan["items"]):
            video_sync = canvas_video.synchronize(directory, project, episode, state, plan)
            plan = build_plan(directory, project, episode, state)
        errors = list(recovered["errors"])
        result = {"plan": plan, "recovered": recovered["items"], "submitted": [], "errors": errors}
        if video_sync is not None:
            result["video_nodes"] = video_sync
        statuses = {item["status"] for item in plan["items"]}
        if statuses <= {"approved", "local_still"}:
            if plan["storyboard_issues"]:
                return dict(result, next_action="complete_storyboard")
            delivery = assemble(directory, project, episode, state, size)
            if managed:
                roles.remember_delivery(directory, state, episode_id, delivery, role_source(directory, project, episode, state))
                return role_handoff(dict(result, delivery=delivery), roles.task(directory, project, state, episode_id))
            return dict(result, next_action="review_episode", delivery=delivery)
        if plan["ready"]:
            auth = project["generation_authorization"]
            scope = auth.get("scope")
            covered = isinstance(scope, list) and ("*" in scope or any(k in scope for k in plan["ready"]))
            if auth["approved"] and auth.get("approval_ref") and covered and not project.get("example_only"):
                limit = project.get("max_in_flight", 3) if limit is None else limit
                slots, active = generation_capacity(project, state, limit)
                foreign = active - episode_keys
                if not slots and foreign:
                    recovery = recover(directory, project, state, foreign)
                    result["recovered"].extend(recovery["items"])
                    errors.extend(recovery["errors"])
                    slots, active = generation_capacity(project, state, limit)
                if slots:
                    batch = dispatch(directory, project, episode, state, limit, prepare_nodes=False)
                    result["submitted"] = batch["submitted"]
                    errors.extend(batch.get("errors", []))
                    result["plan"] = build_plan(directory, project, episode, state)
                else:
                    result["capacity_blockers"] = sorted(active)
            else:
                result["awaiting_authorization"] = plan["ready"]
        statuses = {item["status"] for item in result["plan"]["items"]}
        blockers = result.get("capacity_blockers", [])
        error_keys = {item["shot"] for item in errors}
        uncertain = {key for key in blockers if state["operations"][key]["phase"] in ("needs_check", "submitting")}
        running = {i["shot"] for i in result["plan"]["items"] if i["status"] == "in_flight"}
        polling = bool((running | set(blockers)) - error_keys - uncertain) or bool(video_sync and video_sync["processing"])
        if "await_review" in statuses:
            action = "review_shots"
        elif polling:
            action = "poll"
        elif errors or "check_original" in statuses or uncertain:
            action = "check_original"
        elif result.get("awaiting_authorization"):
            action = "authorize_ready"
        else:
            action = "inspect_plan"
        fixes = result["plan"]["shot_rework"] if managed else None
        if fixes:
            result["shot_rework"] = fixes
        if polling and action != "check_original":
            result["background_next_action"] = "poll"
        if action == "review_shots" and managed:
            return role_handoff(result, shot_review_task(directory, project, state, episode, result["plan"]), action)
        preview = previs_task(directory, episode, state, result["plan"]) if managed else None
        if preview and "blocked" not in preview and action != "check_original":
            return role_handoff(result, preview)
        if fixes and action != "check_original":
            return role_handoff(result, roles.task(directory, project, state, episode_id, shot_rework=fixes))
        if preview and action not in ("check_original", "authorize_ready"):
            return role_handoff(result, preview)
        if action == "inspect_plan" and managed and roles.route_shot_rework(directory, state, episode_id, result["plan"], episode):
            return role_handoff(result, roles.task(directory, project, state, episode_id))
        return dict(result, next_action=action)


def run_next_role(directory, args, result):
    """Keep technical polling and slot refill running while the single director examines footage."""
    provider = getattr(args, "provider", None)
    if not (args.watch and result.get("background_next_action") == "poll"
            and result["role_task"]["stage"] in ("shot_review", "shot_rework", image_jobs.STAGE, *previs.STAGES)):
        return run_role(directory, args.episode, args.repair, retry_blocked=False, provider=provider)
    with ThreadPoolExecutor(max_workers=1) as executor:
        worker = executor.submit(run_role, directory, args.episode, args.repair, retry_blocked=False, provider=provider)
        while not wait([worker], timeout=args.poll_seconds).done:
            progress = advance(directory, args.episode, args.max_in_flight, args.size, args.repair, wait_for_lock=True)
            if progress.get("errors") or progress.get("background_next_action") != "poll":
                break
        return worker.result()


def record_stop(directory, args, result):
    """One visit per unresolved stop, including across invocations. Human effort is supplied separately."""
    action = result["next_action"]
    labels = {"role_blocked":"角色缺项", "creator_approval":"等待创作者锁版", "authorize_ready":"等待镜头生成授权",
              "check_original":"核对平台原单", "rebase_repair":"局修底版已换版", "inspect_plan":"排拍条件待核对",
              "complete_storyboard":"分镜待补齐", "rework_needs_attention":"整集返修待核对",
              "image_rework_needs_attention":"补图返修待核对", "no_progress":"相同工单未取得进展"}
    if not args.run_roles or action not in labels:
        return result
    packet = result.get("role_task", {})
    block = result.get("blocked") or packet.get("blocked", {})
    token = packet.get("task_id") or block.get("task_id") or result.get("job_id")
    subject = (token or result.get("candidate", {}).get("video_sha256") or result.get("record",{}).get("id")
               or result.get("awaiting_authorization") or result.get("plan",{}).get("items", []))
    identity = fingerprint([action,subject])
    with core.project_lock(directory,wait=True):
        project = core.read_json(directory/"project.json")
        state = core.load_state(directory,project)
        flow = roles.order(state,args.episode,args.repair)
        if not flow:
            return result
        stops = flow.setdefault("production_stops", [])
        if not stops or stops[-1]["identity"]!=identity or stops[-1].get("closed_at"):
            now = core.timestamp()
            if stops and not stops[-1].get("closed_at"):
                stops[-1]["closed_at"]=now
            stops.append({"id":str(len(stops)+1), "identity":identity, "action":action, "at":now,
                          "role":packet.get("role") or result.get("role"),"task_id":token,
                          "note":result.get("note") or labels[action], "manual_minutes":None})
            core.write_state(directory,state)
        return dict(result,stop_id=stops[-1]["id"])


def drive(directory, args, *, retry_blocked_once=False):
    if (args.poll_seconds <= 0 or args.max_reworks < 0 or
            (args.max_in_flight is not None and args.max_in_flight <= 0)):
        raise Error("Invalid poll interval, rework limit or concurrency")
    seen_tasks, rejected, image_rounds = set(), set(), {}
    while True:
        result = advance(directory,args.episode,args.max_in_flight,args.size,args.repair,wait_for_lock=args.watch)
        packet = result.get("role_task") or {}
        if (retry_blocked_once and args.run_roles and result["next_action"]=="role_blocked"
                and packet.get("stage")!="image_generation"):
            retry_blocked_once = False
            work = run_role(directory,args.episode,args.repair,retry_blocked=True,provider=getattr(args,"provider",None))
            if work["next_action"]=="role_completed":
                continue
            return work
        if (args.run_roles and packet and result["next_action"]!="role_blocked" and
                (not result.get("errors") or packet["stage"]=="shot_review")):
            token = packet["task_id"]
            if packet["stage"]==image_jobs.STAGE:
                image = packet["image_request"]
                view = (packet["image_basis"],image["kind"],image["asset"])
                count = image_rounds.get(view,0)
                if count > args.max_reworks:
                    return dict(result,next_action="image_rework_needs_attention",note="同一素材的本次自动出图轮数已用完。")
                image_rounds[view]=count+1
            if token in seen_tasks:
                return dict(result,next_action="no_progress",note="相同输入再次回到同一工单，请核对上次交付和缺项。")
            seen_tasks.add(token)
            work = run_next_role(directory,args,result)
            if work["next_action"]=="role_task":
                return work
            if work["next_action"]=="role_blocked":
                if packet["stage"] in (*previs.STAGES,image_jobs.STAGE) or (args.watch and result.get("background_next_action")=="poll"):
                    continue
                return work
            record = work.get("record",{})
            verdict = record.get("details",{})
            if verdict.get("decision")=="revise":
                candidate = packet.get("candidate",{})
                sidecars = [core.sha256(Path(candidate[k])) for k in ("subtitles","timeline")
                            if candidate.get(k) and Path(candidate[k]).is_file()]
                issue = fingerprint([verdict["video_sha256"],sidecars,verdict["findings"]])
                if issue in rejected or len(rejected)>=args.max_reworks:
                    return {"next_action":"rework_needs_attention","record":record,"reworks":len(rejected),
                            "note":"同版同问题再次退回，或已达到本次自动返修轮数；责任工单和证据已保存。"}
                rejected.add(issue)
            continue
        if not args.watch or (result["next_action"]!="poll" and not
                              (args.run_roles and result.get("background_next_action")=="poll")):
            return result
        time.sleep(args.poll_seconds)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="shortdrama pipeline", description="Operate a short-drama production project")
    parser.add_argument("--project-dir", type=Path, required=True)
    parser.add_argument("--episode", help="Use shots/EPISODE.json; default is shots.json")
    parser.add_argument("--repair", help="Operate a named dialogue correction independently of the full episode")
    parser.add_argument("--provider", choices=roles.PROVIDER_OPTIONS, default=None, help="Director/image backend: auto, codex, or gemini")
    sub = parser.add_subparsers(dest="command", required=True)
    catalog = sub.add_parser("roles", help="List the six repository skills and their outputs")
    catalog.add_argument("--role", choices=roles.ROLES, help="Read one complete skill")
    av = sub.add_parser("av-script", help="Validate and export a director AV script without changing production")
    av.add_argument("--script", required=True, help="Episode Markdown")
    av.add_argument("--direction", required=True, help="Director JSON containing av_beats")
    produce = sub.add_parser("produce", help="Open and run a production order from one natural-language request")
    produce.add_argument("request")
    produce.add_argument("--open-only",action="store_true",help="Create or locate the order without running roles")
    produce.add_argument("--shot", help="Single-shot repair target (shot@revision)")
    produce.add_argument("--base-file",type=Path)
    produce.add_argument("--replacement-audio",type=Path)
    produce.add_argument("--start-frame",type=int)
    produce.add_argument("--end-frame",type=int)
    image = sub.add_parser("image-result",help="Reconcile a specific missing or uncertain image job")
    image.add_argument("--job",required=True)
    image_action = image.add_mutually_exclusive_group(required=True)
    image_action.add_argument("--file",type=Path,help="Actual generated image for this job")
    image_action.add_argument("--retry",action="store_true",help="Retry after verifying the original produced no usable image")
    image.add_argument("--provider",dest="image_provider",choices=roles.PROVIDERS,default=None,help="Record which image backend produced the file")
    image.add_argument("--note",required=True)
    begin = sub.add_parser("role-start", help="Use creative-role handoffs for this episode")
    begin.add_argument("--brief", required=True)
    origin = begin.add_mutually_exclusive_group()
    origin.add_argument("--from-episode", help="Use this pinned predecessor instead of the preceding numbered episode")
    origin.add_argument("--standalone", action="store_true", help="Start without a preceding episode handoff")
    begin.add_argument("--kind", choices=("dialogue_fix","picture_fix"), default="dialogue_fix")
    begin.add_argument("--shot", help="Bind the repair to a single active take")
    begin.add_argument("--base-file", help="Repair baseline MP4 (default: this episode's pinned final)")
    begin.add_argument("--start-frame", type=int, help="First affected frame of the repair baseline")
    begin.add_argument("--end-frame", type=int, help="Exclusive end frame of the repair")
    begin.add_argument("--replacement-audio", help="Optional local ready-mixed audio for the repair interval")
    role_task = sub.add_parser("role-task", help="Load the current skill, inputs, expected output and task ID")
    role_task.add_argument("--shot", help="Read a specific pending visual rehearsal handoff")
    video = sub.add_parser("sync-video-nodes", help="Prepare and re-quote the accepted episode's eligible short-drama nodes")
    video.add_argument("--revise", metavar="NOTE", help="Return the confirmed sheet to camera for a new revision")
    sync = sub.add_parser("sync-assets", help="Resume or reverify the accepted art against its short-drama canvas")
    sync.add_argument("--revise", metavar="NOTE", help="Return a conflicting sync to art direction for a new asset version")
    audit = sub.add_parser("dialogue-audit", help="Transcribe the actual cut and compare with approved dialogue")
    audit.add_argument("--file", type=Path, help="Standalone candidate MP4")
    audit.add_argument("--script", type=Path, help="Approved dialogue script for the standalone candidate")
    audit.add_argument("--name", action="append", default=[], help="Additional proper name for standalone comparison")
    sub.add_parser("role-run", help="Run one pending role with the selected director backend (codex or gemini)")
    done = sub.add_parser("role-submit", help="Validate and hand off a locally authored role deliverable")
    done.add_argument("role", choices=roles.ROLES)
    done.add_argument("--task-id", required=True)
    done.add_argument("--file", type=Path, required=True)
    done.add_argument("--note", required=True)
    check = sub.add_parser("review-handoff", help="Record a shot-level continuity recheck against the new final")
    for option in ("shot","from-episode","version","token","note"):
        check.add_argument("--"+option, required=True)
    hand = sub.add_parser("handoff", help="Read or backfill the selected final version’s continuity handoff")
    hand.add_argument("--version", help="Defaults to the current final version")
    hand.add_argument("--evidence", type=Path, help="Attach version-bound continuity evidence to a historical master")
    work_log = sub.add_parser("work-log", help="Record actual human minutes against a production stop")
    work_log.add_argument("--stop",required=True)
    work_log.add_argument("--minutes",type=int,required=True)
    work_log.add_argument("--note",required=True)
    sub.add_parser("overview", help="Read pinned finals and original tasks across episodes")
    sub.add_parser("usage", help="Read token counts reported by CLI role calls for --episode")
    sub.add_parser("doctor", help="Diagnose current versions, candidates, dependencies and track approvals offline")
    adopt = sub.add_parser("adopt", help="Register verified historical candidates without approving or dispatching")
    adopt.add_argument("--dry-run", action="store_true")
    adopt.add_argument("--manifest", type=Path, help="Project-relative candidate manifest, defaults to exact selections")
    plan_cmd = sub.add_parser("plan", help="Read shooting readiness without submitting")
    plan_cmd.add_argument("--check-canvas", action="store_true", help="Read live status for registered short-drama video nodes")
    sub.add_parser("verify-final", help="Read-only check of the pinned episode's picture sources and frame ranges")
    sub.add_parser("resume", help="Recover original tasks across the project")
    audit = sub.add_parser("audit-credits", help="Read billing history for one original short-drama run")
    audit.add_argument("--shot", required=True, help="shot@revision")
    audit.add_argument("--date", help="Billing date in UTC+8 (defaults to the original submission date)")
    queue = sub.add_parser("review-queue", help="List pending cuts, local alternatives and downstream shots")
    queue.add_argument("--shot", help="Limit to one pending shot revision")
    queue.add_argument("--preview", metavar="REPAIR", help="Render original and repair in cut context")
    sub.add_parser("episode-report", help="Show this episode's recorded costs, adopted ranges and stop times")
    receipt = sub.add_parser("attach-receipt", help="Restore a missing native batch receipt")
    receipt.add_argument("--batch", required=True)
    receipt.add_argument("--file", required=True, type=Path)
    unsent = sub.add_parser("reconcile-unsent", help="Release an uncertain native item verified absent from task and billing history")
    unsent.add_argument("--shot", required=True, help="shot@revision")
    unsent.add_argument("--evidence", required=True)
    sub.add_parser("prepare").add_argument("--script", type=Path, required=True)
    sub.add_parser("dispatch").add_argument("--max-in-flight", type=int)
    a = sub.add_parser("advance", help="Resume, schedule authorized shots, or assemble after review")
    a.add_argument("--watch", action="store_true", help="Poll until work needs a decision or the episode is assembled")
    a.add_argument("--run-roles", action="store_true", help="Invoke the selected director backend for successive ready role tasks")
    for command in (role_task, plan_cmd, a, produce):
        command.add_argument("--brief-output", action="store_true", help="Show actionable status and a local reference to the full JSON")
    for command in (a,produce):
        command.add_argument("--poll-seconds",type=int,default=20)
        command.add_argument("--max-in-flight",type=int)
        command.add_argument("--size",default="720x1280")
        command.add_argument("--max-reworks",type=int,default=3,help="Maximum automatic final-QC returns in this invocation")
    assembly = sub.add_parser("assemble")
    assembly.add_argument("--size", help="WIDTHxHEIGHT (defaults to the referenced package, or 720x1280)")
    assembly.add_argument("--timeline", type=Path, help="Render an editor handoff JSON against this review package")
    track = sub.add_parser("review-track", help="Approve a limited sound or picture interval of a registered take for editing")
    track.add_argument("--audio-repair", type=Path, help="Reviewed replacement with identical decoded pictures")
    track.add_argument("--shot", required=True)
    track.add_argument("--track", choices=("audio", "video"), required=True)
    track.add_argument("--start-frame", type=int, required=True)
    track.add_argument("--end-frame", type=int, required=True)
    track.add_argument("--note", required=True)
    r = sub.add_parser("review")
    r.add_argument("--shot", required=True, help="shot@revision")
    r.add_argument("--scene-note", help="Evidence comparing the retained cut to its approved environment")
    r.add_argument("--use-repair", help="Adopt an exact QC-approved local shot repair")
    r.add_argument("--candidate-sha256", help="Identify the original or repaired file reviewed")
    r.add_argument("--decision", choices=("approve", "revise"), required=True)
    r.add_argument("--start-frame", type=int, default=0)
    r.add_argument("--end-frame", type=int, required=True, help="Exclusive source frame")
    r.add_argument("--note", required=True)
    f = sub.add_parser("pin-final")
    f.add_argument("--file", type=Path, required=True)
    f.add_argument("--version", required=True)
    f.add_argument("--note", required=True)
    args = parser.parse_args(argv)
    directory = args.project_dir.resolve()
    try:
        if args.repair is not None:
            core.identifier(args.repair, "repair")
            if args.command != "produce" or args.episode:
                core.identifier(args.episode, "episode")
            if args.command not in ("work-log","produce","role-start", "role-task", "role-submit", "role-run", "advance", "pin-final","dialogue-audit"):
                raise Error("Dialogue repair supports role handoff, advance and pin-final only")
        if args.command == "roles":
            catalog = (roles.skill(args.role) if args.role else
                       [{k: v for k, v in roles.skill(role).items() if k != "instructions"} for role in roles.ROLES])
            print(json.dumps(catalog, ensure_ascii=False, indent=2))
            return 0
        project = core.read_json(directory / "project.json")
        if args.command in ("role-task","pin-final") or (args.command=="role-submit" and args.role=="quality-reviewer"):
            ensure_dialogue_audit(directory, args.episode, args.repair)
        if args.command == "dialogue-audit":
            core.identifier(args.episode, "episode")
            if args.file or args.script or args.name:
                if not args.file or not args.script or args.repair:
                    raise Error("Standalone dialogue audit requires --file and --script for a named episode")
                script = roles.project_file(directory, str(args.script))
                video = roles.project_file(directory, str(args.file))
                lines, names = dialogue.parse_script(script.read_text(encoding="utf-8-sig"))
                vocabulary, model = dialogue.settings(project)
                spec = dialogue.specification(args.episode, {"video":str(video), "video_sha256":core.sha256(video)},
                                              script, lines, names + vocabulary + args.name, model)
                result = dialogue.audit(directory, spec)
            else:
                result = ensure_dialogue_audit(directory, args.episode, args.repair)
                if not result:
                    raise Error("No edited candidate with an approved dialogue reference for this order")
        elif args.command == "produce":
            if args.poll_seconds<=0 or args.max_reworks<0 or (args.max_in_flight is not None and args.max_in_flight<=0):
                raise Error("Invalid poll interval, rework limit or concurrency")
            request = roles.required_text(args.request,"production request")
            span = None
            if args.start_frame is not None or args.end_frame is not None:
                if args.start_frame is None or args.end_frame is None or not 0<=args.start_frame<args.end_frame:
                    raise Error("Supply a complete half-open frame range")
                span=[args.start_frame,args.end_frame]
            else:
                match=intake.FRAMES.search(intake.QUOTED.sub("",request))
                if match:
                    span=list(map(int,match.groups()))
            intent=intake.classify(directory,request,provider=args.provider,project=project)
            order=intake.open_request(directory,args,request,intent,span,frame_window)
            result=order
            if order["next_action"]=="opened":
                args.episode,args.repair=order["episode"],order["repair"]
                if args.open_only:
                    with core.project_lock(directory):
                        state=core.load_state(directory,project)
                        result=dict(order,role_task=current_role_task(directory,project,state,args.episode,args.repair,provider=args.provider))
                else:
                    args.watch=args.run_roles=True
                    outcome=drive(directory,args,retry_blocked_once=order["route"]=="resume")
                    result=dict(record_stop(directory,args,outcome),order=order)
        elif args.command == "image-result":
            core.identifier(args.episode,"episode")
            with roles.director_lock(directory), core.project_lock(directory):
                state=core.load_state(directory,project)
                job=image_jobs.find(state,args.episode,args.job)
                note=roles.required_text(args.note,"image reconciliation evidence")
                if args.retry:
                    if job["status"] not in ("needs_check","started"):
                        raise Error("Retry only an unresolved original image request")
                    receipt_path=image_jobs.result_path(directory,args.episode,job)
                    recovered=False
                    if receipt_path.is_file():
                        try:
                            image_jobs.collect(directory,state,args.episode,job)
                            recovered=True
                        except (Error,OSError,ValueError,TypeError,KeyError):
                            pass  # The operator supplied evidence for retrying this unusable receipt.
                    if not recovered:
                        previous={k:job[k] for k in ("status","attempt","session","error","started_at") if k in job}
                        job.setdefault("reconciliation",[]).append(dict(previous,note=note,at=core.timestamp()))
                        job.update(status="pending",attempt=job.get("attempt",1)+1)
                else:
                    img_provider = args.image_provider or (args.provider if args.provider in roles.PROVIDERS else None)
                    image_jobs.collect(directory,state,args.episode,job,roles.project_file(directory,str(args.file)),provider=img_provider)
                    job["reconciliation_note"]=note
                core.write_state(directory,state)
                result=job
        elif args.command == "advance":
            result = record_stop(directory,args,drive(directory,args))
        elif args.command == "role-run":
            result = run_role(directory, args.episode, args.repair, provider=args.provider)
        elif args.command == "overview":
            result = overview(directory, project, core.load_state(directory, project))
        elif args.command == "verify-final":
            core.identifier(args.episode, "episode")
            state = core.load_state(directory, project)
            version = state.get("current_final", {}).get(args.episode)
            final = state.get("finals", {}).get(args.episode, {}).get(version)
            if not final:
                raise Error("No pinned final for " + args.episode)
            info = media.inspect_media(directory / final["file"], "video", decode=True, count_frames=True)
            if (info["sha256"], info["video_frames"]) != (final["sha256"], final["frames"]):
                raise Error("Pinned master differs from its recorded file or frame count")
            result = audit_final_pictures(directory, state, args.episode, info, roles.order(state, args.episode), historical=True)
            if result is None:
                raise Error("Archived master has no production shot sheet")
            result["version"] = version
        elif args.command == "audit-credits":
            result = novel_batch.audit_credits(directory, core.load_state(directory, project), args.shot, args.date)
        elif args.command in ("review-queue", "episode-report"):
            project, episode = core.load_inputs(directory, args.episode)
            state = core.load_state(directory, project)
            if args.command == "episode-report":
                result = review_queue.episode_report(directory,state,episode)
            else:
                plan = build_plan(directory, project, episode, state)
                rows = review_queue.candidates(directory, project, state, episode, plan)
                if args.shot:
                    rows = [row for row in rows if row["shot"] == args.shot]
                    if not rows:
                        raise Error("No pending review for that shot revision")
                result = {"episode":episode["episode_id"], "candidates":rows}
                if args.preview:
                    if not args.shot:
                        raise Error("Choose --shot for a comparison preview")
                    result["preview"] = review_queue.comparison(directory,episode["episode_id"],rows[0],args.preview)
        elif args.command == "usage":
            result = roles.episode_usage(directory, args.episode)
        elif args.command == "doctor":
            state = core.load_state(directory, project)
            result = recovery.doctor(directory, project, state, args.episode, build_plan)
        elif args.command == "adopt":
            def adopt_candidates():
                config, episode = core.load_inputs(directory, args.episode)
                state = core.load_state(directory, config)
                manifest = core.read_json(roles.project_file(directory, str(args.manifest))) if args.manifest else None
                return recovery.adopt(directory, state, episode, manifest, dry_run=args.dry_run)

            if args.dry_run:
                result = adopt_candidates()
            else:
                with core.project_lock(directory):
                    result = adopt_candidates()
        elif args.command == "plan":
            project, episode = core.load_inputs(directory, args.episode)
            state = core.load_state(directory, project)
            result = add_plan_status(directory, state, build_plan(directory, project, episode, state),
                                     check_canvas=args.check_canvas)
        else:
            with core.project_lock(directory):
                project = core.read_json(directory / "project.json")
                state = core.load_state(directory, project)
                if args.command == "av-script":
                    result = roles.export_av_script(
                        directory, project, args.episode, roles.project_file(directory, args.script),
                        core.read_json(roles.project_file(directory, args.direction)),
                    )
                elif args.command == "role-start":
                    if args.repair:
                        if args.from_episode or args.standalone:
                            raise Error("Use the same episode's --base-file for a dialogue repair")
                        roles.start_repair(directory, state, args.episode, args.repair, args.brief, args.base_file,
                                           args.start_frame, args.end_frame, frame_window, args.replacement_audio,
                                           kind=args.kind, shot=args.shot)
                    else:
                        if args.kind != "dialogue_fix" or any(v is not None for v in (args.shot, args.base_file, args.start_frame, args.end_frame, args.replacement_audio)):
                            raise Error("Use --repair NAME for a local dialogue correction")
                        roles.start(directory, project, state, args.episode, args.brief, args.from_episode, standalone=args.standalone)
                    result = current_role_task(directory, project, state, args.episode, args.repair)
                elif args.command == "work-log":
                    flow = roles.order(state,args.episode,args.repair) or {}
                    stop = next((r for r in flow.get("production_stops",[]) if r["id"]==args.stop),None)
                    if not stop or args.minutes<0:
                        raise Error("Choose an existing work-order stop and nonnegative actual minutes")
                    stop.update(manual_minutes=args.minutes, work_note=roles.required_text(args.note,"work note"))
                    core.write_state(directory,state)
                    result=stop
                elif args.command == "role-task":
                    result = current_role_task(directory, project, state, args.episode, args.repair, shot=args.shot, provider=args.provider)
                elif args.command == "role-submit":
                    current_role_task(directory, project, state, args.episode, args.repair)
                    result = submit_role(directory, project, state, args.episode, args.role, args.task_id,
                                         args.file, args.note, args.repair)
                elif args.command == "sync-assets":
                    flow = roles.order(state, args.episode)
                    if not flow or roles.cursor(directory, project, state, args.episode)[0] in roles.ROLES[:3]:
                        raise Error("Sync requires currently accepted art for the named episode")
                    if args.revise is not None:
                        note = roles.required_text(args.revise, "revision note")
                        stamp = flow.get("asset_sync", {})
                        if stamp.get("status") != "failed":
                            raise Error("Return art for revision after a failed sync")
                        flow.setdefault("rework", {})["art-director"] = {
                            "id": fingerprint([flow["accepted"]["art-director"]["id"], note, stamp["error"]]),
                            "issue": stamp["error"], "fix": note}
                        for later in roles.ROLES[2:]:
                            flow["accepted"].pop(later, None)
                        flow.pop("delivery", None)
                        flow.pop("blocked", None)
                        core.write_state(directory, state)
                        result = roles.task(directory, project, state, args.episode)
                    else:
                        result = canvas_assets.synchronize(directory, project, state, args.episode, force=True)
                elif args.command == "prepare":
                    result = prepare(directory, project, args.episode, directory / args.script)
                elif args.command == "resume":
                    result = recover(directory, project, state)
                elif args.command == "attach-receipt":
                    result = novel_batch.attach_receipt(directory, state, args.batch, core.read_json(directory / args.file))
                elif args.command == "reconcile-unsent":
                    result = novel_batch.reconcile_unsent(directory, state, args.shot, args.evidence)
                elif args.command == "handoff":
                    core.identifier(args.episode, "episode")
                    version = args.version or state.get("current_final", {}).get(args.episode)
                    evidence = core.read_json(directory / args.evidence) if args.evidence else None
                    prior = state.get("episode_handoffs", {}).get(args.episode, {}).get(version)
                    stamp = handoffs.materialize(directory, project, state, args.episode, version, evidence=evidence)
                    result = dict(handoffs.read(stamp), receipt=stamp,
                                  downstream_reviews=handoffs.downstream(directory,state,args.episode),
                                  opening_updates=handoffs.opening_updates(state,args.episode))
                    if prior != stamp:
                        core.write_state(directory,state)
                elif args.command == "pin-final":
                    result = final_record(directory, state, args.episode, args.version, directory / args.file, args.note, args.repair)
                else:
                    project, episode = core.load_inputs(directory, args.episode)
                    if args.command == "sync-video-nodes":
                        if not roles.order(state, args.episode) or roles.cursor(directory, project, state, args.episode)[0] in (*roles.ROLES[:4], "asset_sync"):
                            raise Error("Confirm the cinematographer's current shot sheet first")
                        if args.revise is not None:
                            note = roles.required_text(args.revise, "revision note")
                            roles.request_camera_revision(directory, state, args.episode,
                                [{"owner": "cinematographer", "location": args.episode, "issue": note,
                                  "fix": "保留已绑节点版本，用新 revision 修订受影响镜头"}])
                            result = roles.task(directory, project, state, args.episode)
                        else:
                            result = canvas_video.synchronize(directory, project, episode, state,
                                                              build_plan(directory, project, episode, state), force=True)
                    elif args.command == "review-handoff":
                        result = handoffs.confirm(directory,state,episode,args.shot,args.from_episode,args.version,args.token,args.note)
                    elif args.command == "dispatch":
                        limit = project.get("max_in_flight", 3) if args.max_in_flight is None else args.max_in_flight
                        result = dispatch(directory, project, episode, state, limit)
                    elif args.command in ("review", "review-track"):
                        shot = next((s for s in episode["shots"] if core.shot_key(s) == args.shot), None)
                        if shot is None:
                            raise Error("Unknown shot version: " + args.shot)
                        if args.command == "review-track":
                            result = finecut.review_track(directory, state, episode, shot, args.track,
                                                         args.start_frame, args.end_frame, args.note, args.audio_repair)
                        else:
                            result = review_shot(directory, project, episode, state, shot, args.decision,
                                                 args.note, args.start_frame, args.end_frame, repair_choice=args.use_repair,
                                                 candidate_sha256=args.candidate_sha256, scene_note=args.scene_note)
                    else:
                        edit = core.read_json(directory / args.timeline) if args.timeline else None
                        size = args.size
                        if args.timeline and not isinstance(edit, dict):
                            raise Error("An editor handoff must be a JSON object")
                        if edit and not size:
                            base = next((pkg for pkg in state.get("assemblies", {}).values()
                                         if pkg.get("manifest_sha256") == edit.get("base_manifest_sha256") and
                                         pkg.get("episode_id") == episode.get("episode_id")), None)
                            if base is None:
                                raise Error("Unknown base review package; assemble and use its manifest hash")
                            _, rough = finecut.sources(episode, state, base)
                            size = "{width}x{height}".format(**rough["video"])
                        result = assemble(directory, project, episode, state, size or "720x1280")
                        if args.timeline:
                            result, _ = finecut.render(directory, project, episode, state, result, edit)
        if ((args.command == "role-submit" and args.role == "film-editor") or
                (args.command == "role-run" and result.get("role") == "film-editor" and result.get("record"))):
            stamp = ensure_dialogue_audit(directory, args.episode, args.repair)
            if stamp:
                result["dialogue_audit"] = stamp
        display = brief_output(directory, args.episode, result) if getattr(args, "brief_output", False) else result
        print(json.dumps(display, ensure_ascii=False, indent=2))
        return 2 if result.get("errors") or (args.command == "verify-final" and not result["passed_checks"]) else 0
    except (Error, OSError, ValueError, subprocess.TimeoutExpired) as exc:
        print("pipeline: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
