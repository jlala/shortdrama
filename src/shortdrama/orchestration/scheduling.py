"""Read-only shot graph, dependency evidence, and readiness decisions."""
import hashlib
import json
from graphlib import CycleError, TopologicalSorter

from shortdrama.core import continuity, portable, production as media, workflow as core
from shortdrama.media import entrance, shot_previs as previs
from shortdrama.orchestration import episode_handoff as handoffs, policy, role_flow as roles
from shortdrama.platform import canvas_assets, canvas_video

Error = core.WorkflowError
ACTIVE = {"submitting", "submitted", "needs_check", "ready"}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode("utf-8")).hexdigest()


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
    previews = state.get("role_workflows", {}).get(episode.get("episode_id"), {}).get("previs", {})
    by_key = {core.shot_key(s): s for s in shots}
    rules = policy.resolve(state, episode)
    issues, snapshots = ({}, {}) if rules["visual"] == "2d" else continuity.inspect_groups(directory, episode)
    issues.update(policy.problems(shots, rules))
    # Invalid groups cannot be scheduled. Leave incoming edges from downstream
    # shots intact so that independent work remains visible and descendants wait.
    links = {}
    for key, shot in by_key.items():
        if key in issues:
            links[key] = []
            continue
        try:
            links[key] = dependencies(shot)
            entrance.validate_cast(shot, mandatory=rules["version"] == "3")
            final = (shot.get("schedule") or {}).get("from_final")
            if final is not None and (
                    not isinstance(final, dict) or final.get("kind") not in ("state", "frame")
                    or not all(isinstance(final.get(k), str) and final[k].strip() for k in ("episode", "version", "check"))):
                raise Error(key + ": from_final requires episode, version, kind and check")
        except Error as exc:
            issues[key] = str(exc)
            links[key] = []
    graph = {key: [link["shot"] for link in deps if link["shot"] in by_key] for key, deps in links.items()}
    while True:
        try:
            order = list(TopologicalSorter(graph).static_order())
            break
        except CycleError as exc:
            cycle = exc.args[1]
            for key in set(cycle):
                issues[key] = "Cyclic shooting dependencies: " + " -> ".join(cycle)
                links[key] = []
                graph[key] = []
    # Keep broken rows out of downstream graph consumers without mutating the signed sheet.
    safe_shots = [dict(s, schedule={"assets_ready": False, "after": []}) if core.shot_key(s) in issues else s
                  for s in shots]
    safe_episode = dict(episode, shots=safe_shots)
    visual = previs.views(directory, project, safe_episode, state) if art_accepted else {}
    items = {}
    handoff_reviews = handoffs.stale_shots(directory, state, safe_episode)
    checks = {}
    if state.get("handoff_checks", {}).get(episode.get("episode_id")):
        for row in handoffs.stale_shots(directory, state, safe_episode, include_confirmed=True):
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
                sources["final:" + ep] = fingerprint(portable.identity(directory, base))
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
        identity = fingerprint({"shot": portable.identity(directory, shot), "sources": sources,
                                "files": [file_hash(r["file"]) for r in shot["references"]
                                          if isinstance(r, dict) and isinstance(r.get("file"), str) and r["file"]]})
        if rules != policy.LEGACY:
            identity = fingerprint({"inputs": identity, "production_policy": rules})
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
            valid = (review["inputs"] == identity and core.approved_selection(directory, state, shot, review, file_hash)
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
                elif (visual_stage := previs.stage(previews.get(key, {}), visual[key], directory)) != "approved":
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
    return {"production_policy": rules, "project_id": project["project_id"], "episode_id": episode.get("episode_id"), "storyboard_issues": storyboard_issues,
            "handoff_reviews":handoff_reviews,
            "shot_rework": roles.rejected_shots(safe_shots, state, episode.get("episode_id"), node_revisions),
            "episode_target_seconds": project.get("episode_target_seconds"), "items": [items[key] for key in by_key],
            "ready": [key for key in by_key if items[key]["status"] == "ready"]}
