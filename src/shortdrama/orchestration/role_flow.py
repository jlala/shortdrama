"""Versioned creative-role handoffs for an episode. Mutating callers hold the project lock."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import uuid

from shortdrama.core import portable, production as media
from shortdrama.core import workflow as core
from shortdrama.media import dialogue_audit as dialogue
from shortdrama.media import dialogue_edit, finecut, mastering, shot_edits, visual_audit
from shortdrama.orchestration import av_script, episode_handoff as handoffs, policy
from shortdrama.paths import SKILLS_DIR
from shortdrama.platform import canvas_assets, canvas_video, image_jobs

ROLES = ("screenwriter", "director", "art-director", "cinematographer", "film-editor", "quality-reviewer")
OUTPUTS = ("分集剧本 Markdown", "导演台本 JSON（含逐段视听脚本，自动导出 Markdown）", "定稿资产清单 JSON", "生产镜头表 JSON", "剪辑交接 JSON", "整集审片报告 JSON")
SKILLS = SKILLS_DIR
Error = core.WorkflowError
DIALOGUE_ROLES = ("film-editor", "quality-reviewer")
PROVIDERS = ("codex", "gemini")
PROVIDER_OPTIONS = ("auto", "codex", "gemini")


def detect_host_provider():
    """Identify the active host environment when running inside Antigravity/Gemini or Codex."""
    if os.environ.get("ANTIGRAVITY_AGENT"):
        return "gemini"
    if os.environ.get("CODEX_THREAD_ID") or os.environ.get("CODEX_HOME"):
        return "codex"
    return None


def resolve_provider(directory=None, explicit=None, project=None, *, for_subprocess=False):
    """Resolve the active director/image backend: explicit > env > project.json > auto."""
    configured = explicit
    if not configured:
        configured = os.environ.get("SHORTDRAMA_PROVIDER", "").strip() or None
    if not configured:
        if project is None and directory is not None:
            path = Path(directory) / "project.json"
            if path.is_file():
                project = core.read_json(path)
        if isinstance(project, dict):
            raw = project.get("director_provider")
            if raw is not None:
                configured = str(raw).strip() or None
    if configured is None:
        configured = "auto"
    if configured not in PROVIDER_OPTIONS:
        raise Error("Unsupported director provider: " + str(configured))
    if configured != "auto":
        return configured
    if for_subprocess:
        return "codex"
    host = detect_host_provider()
    if host:
        return host
    return "codex" if shutil.which("codex") else "gemini"


def order(state, ep, repair=None):
    if repair is None:
        return state.get("role_workflows", {}).get(ep)
    return state.get("dialogue_repairs", {}).get(ep, {}).get(repair)


def route(flow):
    return DIALOGUE_ROLES if "change" in flow else ROLES


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def skill(role):
    path = SKILLS / role / "SKILL.md"
    return {"role": role, "skill": str(path), "instructions": path.read_text(encoding="utf-8"),
            "output": OUTPUTS[ROLES.index(role)]}


def required_text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise Error("Missing text: " + field)
    return value.strip()


def project_file(directory, name, allow_empty=False):
    path = (directory / required_text(name, "file path")).resolve()
    if not path.is_file() or (not allow_empty and not path.stat().st_size):
        raise Error("Missing or empty file: " + str(path))
    return path


def file_ref(path):
    return {"file": str(path), "sha256": core.sha256(path)}


def start(directory, project, state, ep, brief, previous=None, *, standalone=False, persist=True):
    core.identifier(ep, "episode")
    media.episode_target(project)
    media.planning_fps(project)
    path = project_file(directory, brief)
    workflows = state.setdefault("role_workflows", {})
    if previous is None and not standalone:
        previous = workflows[ep].get("previous") if ep in workflows else handoffs.preceding(ep, state)
    if previous is not None and (previous == ep or previous not in state.get("current_final", {})):
        raise Error("Choose a different episode with a pinned final")
    if ep in workflows:
        if workflows[ep]["brief"] != str(path) or workflows[ep].get("previous") != previous:
            raise Error("This episode already has a brief; revise its current file explicitly")
        flow = workflows[ep]
        if previous and not flow.get("opening_handoff"):
            version = flow.get("previous_version", state["current_final"][previous])
            stamp = handoffs.materialize(directory, project, state, previous, version)
            flow.update(previous_version=version, opening_handoff=stamp, legacy_previous_path=True)
            if persist:
                core.write_state(directory,state)
    else:
        rules = policy.normalize(project.get("production_policy"))
        workflows[ep] = {"brief": str(path), "previous": previous, "accepted": {}, "history": [],
                         "production_policy": rules}
        if previous:
            version = state["current_final"][previous]
            stamp = handoffs.materialize(directory, project, state, previous, version)
            workflows[ep].update(previous_version=version, opening_handoff=stamp)
        if persist:
            core.write_state(directory, state)
    return {"episode": ep, "brief": str(path)}


def start_repair(directory, state, ep, repair, brief, base, start_frame, end_frame, frame_window, replacement=None, *, persist=True, kind="dialogue_fix", shot=None):
    core.identifier(ep, "episode")
    core.identifier(repair, "repair")
    brief = project_file(directory, brief)
    previous = order(state, ep, repair)
    pinned = state.get("current_final", {}).get(ep)
    final = state.get("finals", {}).get(ep, {}).get(pinned)
    if kind not in ("dialogue_fix", "picture_fix") or (kind == "picture_fix" and (replacement or not shot)):
        raise Error("A picture repair needs one shot version and a protected original soundtrack")
    if shot:
        _, sheet = core.load_inputs(directory, ep)
        target = next((s for s in core.batch_shots(sheet) if core.shot_key(s) == shot), None)
        if not target:
            raise Error("Choose a shot revision in the episode edit order")
        if not previous and shot in state.get("reviews", {}):
            raise Error("This shot was already reviewed; open the repair on a new active shot revision with its base take")
        original = previous["change"]["base"] if previous else media.local_result(directory, state, target)
        if base and file_ref(project_file(directory, str(base)))["sha256"] != original["sha256"]:
            raise Error("Repair base differs from the registered shot candidate")
        base = original["file"]
    if base is None and not final and not previous:
        raise Error("Choose an existing --base-file or a pinned final for this episode")
    if base is None:
        base = previous["change"]["base"]["file"] if previous else final["file"]
    path = project_file(directory, base)
    audio = file_ref(project_file(directory, replacement)) if replacement else None
    if previous:
        change = previous["change"]
        if (change.get("kind", "dialogue_fix") != kind or change.get("shot") != shot
                or previous["brief"] != str(brief) or change["base"]["file"] != str(path)
                or change["frame_range"] != [start_frame, end_frame] or change.get("replacement_audio") != audio):
            raise Error("This repair ID is already bound to another request; use a new repair ID")
        return
    info = media.inspect_media(path, "video", decode=True, count_frames=True)
    if final and str(path) == final["file"] and info["sha256"] != final["sha256"]:
        raise Error("The pinned final file has changed")
    if ((kind == "dialogue_fix" and not info["audio_codec"]) or not info["video_frames"] or type(start_frame) is not int or type(end_frame) is not int
            or not 0 <= start_frame < end_frame <= info["video_frames"]):
        raise Error("A repair requires the appropriate tracks and a valid [--start-frame, --end-frame) range")
    start, length = frame_window(path, start_frame, end_frame)
    change = {"id": repair, "base": {"file": str(path), "sha256": info["sha256"], "frames": info["video_frames"],
                                     "seconds": info["duration"]},
              "frame_range": [start_frame, end_frame], "seconds": [start, start + length],
              "pinned_at_start": pinned, "replacement_audio": audio}
    if shot:
        change.update(kind=kind, shot=shot)
    state.setdefault("dialogue_repairs", {}).setdefault(ep, {})[repair] = {
        "brief": str(brief), "change": change, "accepted": {}, "history": []}
    if persist:
        core.write_state(directory, state)


def context(directory, project, state, ep, repair=None):
    flow = order(state, ep, repair)
    if flow is None:
        return None
    path = project_file(directory, flow["brief"])
    facts = {"brief": file_ref(path), "episode": ep, "project_id": project["project_id"]}
    if repair is not None:
        change = flow["change"]
        for ref in (change["base"], change.get("replacement_audio")):
            if ref and (not Path(ref["file"]).is_file() or core.sha256(Path(ref["file"])) != ref["sha256"]):
                raise Error("A bound repair input changed: " + ref["file"])
        return flow, {**facts, change.get("kind", "dialogue_fix"): change}
    if flow.get("production_policy", policy.LEGACY) != policy.LEGACY:
        facts["production_policy"] = policy.normalize(flow["production_policy"])
    facts.update(episode_target_seconds=media.episode_target(project), fps=media.planning_fps(project))
    previous = flow.get("previous")
    if previous:
        version = flow.get("previous_version", state["current_final"][previous])
        base = dict(state["finals"][previous][version])
        stamp = flow.get("opening_handoff")
        if stamp:
            package = handoffs.read(stamp, verify_assets=False)
            if ((package["episode_id"],package["version"]) != (previous,version)
                    or package["video"]["sha256"] != base["sha256"] or package["tail"]["sha256"] != base["tail_sha256"]):
                raise Error("Opening handoff differs from its pinned master")
            base["file"] = package["video"]["file"]
        elif not all(Path(base[k]).is_file() and core.sha256(Path(base[k])) == base[h]
                   for k, h in (("file", "sha256"), ("tail", "tail_sha256"))):
            raise Error("Previous episode final or tail changed: " + previous)
        facts["previous_final"] = {"episode": previous, "version": version, "file": base["file"],
                                   "sha256": base["sha256"], "tail": base["tail"], "last_frame": base["last_frame"]}
    return flow, facts


def current(record):
    return all(Path(r["file"]).is_file() and core.sha256(Path(r["file"])) == r["sha256"]
               for r in [record["artifact"], *record["references"]])


def cursor(directory, project, state, ep, repair=None, *, shot_rework=None):
    """Walk accepted inputs in order. Edits invalidate only their dependent suffix."""
    flow, facts = context(directory, project, state, ep, repair)
    upstream = {}
    for role in route(flow):
        canvas_version = None
        if role == "cinematographer" and flow["accepted"]["art-director"]["details"]["asset_ids"]:
            if canvas_assets.target(directory, project) is not None:
                verified = canvas_assets.confirmed(directory, project, flow)
                if verified is None:
                    return "asset_sync", None, upstream
                canvas_version = verified["mapping_id"]
        delivery = flow.get("delivery") if role in ROLES[4:] else None
        if role == "film-editor" and not delivery and repair is None:
            return "production", None, upstream
        feedback = shot_rework if role == "cinematographer" and shot_rework else flow.get("rework", {}).get(role)
        basis_facts = facts
        if flow.get("legacy_previous_path") and "previous_final" in facts:
            previous = facts["previous_final"]
            old_file = state["finals"][previous["episode"]][previous["version"]]["file"]
            basis_facts = dict(facts, previous_final=dict(previous,file=old_file))
        basis = portable.identity(directory, [role, basis_facts, upstream, delivery, feedback])
        if role == "quality-reviewer":
            rec = flow["accepted"].get(role, {})
            stamp = flow.get("dialogue_audit")
            legacy = (rec.get("details", {}).get("decision") == "pass" and not stamp
                      and "dialogue" not in rec["details"] and rec["basis"] == digest(basis) and current(rec))
            spec = None if legacy else dialogue.request(project, state, ep, repair, flow)
            if spec:
                if not dialogue.valid(stamp, dialogue.digest(portable.identity(directory, spec))):
                    return "dialogue_audit", None, upstream
                basis.append(stamp["report"]["sha256"])
        if canvas_version:
            basis.append(canvas_version)
        token = digest(basis)
        rec = flow["accepted"].get(role)
        if not rec or rec["basis"] != token or not current(rec):
            return role, token, upstream
        upstream[role] = rec["id"]
    return "creator", None, upstream


def with_blocker(flow, packet):
    blocked = flow.get("shot_rework_blocked" if packet["stage"] == "shot_rework" else "blocked")
    if blocked and blocked["task_id"] == packet["task_id"] and blocked["role"] == packet["role"]:
        packet["blocked"] = blocked
    return packet


def task(directory, project, state, ep, repair=None, *, shot_rework=None):
    flow, facts = context(directory, project, state, ep, repair)
    role, token, upstream = cursor(directory, project, state, ep, repair, shot_rework=shot_rework)
    if role == "asset_sync":
        stamp = flow.get("asset_sync", {})
        if stamp.get("art_id") != upstream["art-director"] or stamp.get("status") == "verified":
            stamp = {"status": "pending"}
        return {"stage": role, "episode": ep, "art_id": upstream["art-director"], "sync": stamp}
    if role not in ROLES:
        return {"stage": role}
    refs = {k: dict(flow["accepted"][k]["artifact"], snapshot=flow["accepted"][k]["snapshot"],
                    receipt_id=upstream[k], note=flow["accepted"][k]["note"]) for k in upstream}
    packet = dict(skill(role), stage="role", task_id=token, inputs=facts, upstream=refs,
                  project_dir=str(directory), repository_root=str(media.ROOT), rework=flow.get("rework", {}).get(role))
    packet.update(coordinator="总导演", route=flow["change"].get("kind", "dialogue_fix") if repair else "new_episode", selected_skills=list(route(flow)))
    if role == "director":
        packet["av_cues"] = av_script.cues(Path(refs["screenwriter"]["file"]).read_text(encoding="utf-8-sig"))
    if "director" in refs:
        review = flow["accepted"]["director"]["details"].get("av_script")
        if review:
            packet["av_script"] = review
    if not repair and flow.get("previous") and role in ("screenwriter","director","art-director","cinematographer"):
        parent = flow["previous"]
        latest = state["current_final"][parent]
        opening = flow.get("previous_version", latest)
        registry = state.get("episode_handoffs", {}).get(parent, {})
        stamp = registry.get(opening) or flow.get("opening_handoff")
        if stamp and flow.get("opening_handoff") and stamp["sha256"] != flow["opening_handoff"]["sha256"]:
            packet["opening_receipt"] = flow["opening_handoff"]
        if stamp:
            packet["task_id"] = digest([packet["task_id"], stamp["sha256"]])
            packet["previous_handoff"] = dict(handoffs.read(stamp), receipt=stamp)
        if latest != opening and latest in registry:
            packet["updated_previous_handoff"] = dict(handoffs.read(registry[latest]), receipt=registry[latest])
            packet["task_id"] = digest([packet["task_id"], registry[latest]["sha256"]])
    if repair:
        packet["output"] = ("对白剪辑交接 JSON，提交底版摘要、帧范围、替换混音或候选视频和剪辑说明" if role == "film-editor"
                            else "对白审片 JSON，核对目标台词、前后接点和保留画面；未通过退回剪辑师")
    if packet["route"] == "picture_fix":
        packet["output"] = ("交 JSON：base_video_sha256、frame_range、video（独立 MP4）及 edit_notes"
                            if role == "film-editor" else "交修画审片 JSON：picture、seams、sound 三项的状态与证据")
    previous = next((r for r in reversed(flow["history"]) if r["role"] == role), None)
    if previous:
        packet["previous_delivery"] = {"snapshot": previous["snapshot"], "details": previous["details"], "note": previous["note"]}
    if role == "cinematographer":
        sheet = core.episode_path(directory, ep)
        packet["shot_sheet"] = str(sheet)
        if shot_rework:
            packet.update(stage="shot_rework", rework=shot_rework,
                          output="交受影响镜头的新版镜头表。若仅需确认旧版接续仍适用，可交 confirm_handoff（shot、episode、version、token），note 写对照依据。")
        confirmed = canvas_assets.confirmed(directory, project, flow)
        if confirmed is not None:
            packet["canvas_assets"] = confirmed
            packet["canvas_receipt"] = flow["asset_sync"]["receipt"]
        packet["task_id"] = digest([packet["task_id"], core.sha256(sheet) if sheet.is_file() else None])
    if role in ROLES[4:] and repair is None:
        packet["review_package"] = flow["delivery"]
    if role == "film-editor" and repair is None:
        _, sheet = core.load_inputs(directory, ep)
        packet["edit_sources"], _ = finecut.sources(sheet, state, flow["delivery"], directory)
        packet["output"] = "交含 base_manifest_sha256、timeline（逐段音画来源和范围）、edit_notes 的精剪 JSON，或提交已有候选。可附 cards（项目内 ASS 路径）保留原声烧录，dialogue_style 默认 Sub。"
        if state.get("edit_tracks", {}).get(ep):
            packet["task_id"] = digest([token, packet["edit_sources"]])
    if role == "quality-reviewer":
        packet["candidate"] = flow["accepted"]["film-editor"]["details"]
        if repair is None:
            packet["ending_state_request"] = {"last_frame":packet["candidate"]["frames"]-1, "frames":packet["candidate"]["frames"], "assets":handoffs.asset_kinds(flow),
                "output":"在整集实片记录接续人物和道具的最后可见状态、位置及证据帧。未确定项标 needs_check。"}
        if flow.get("dialogue_audit"):
            packet["dialogue_audit"] = flow["dialogue_audit"]
    return with_blocker(flow, image_jobs.enrich(flow, packet))


def remember_delivery(directory, state, ep, delivery, source):
    flow = state["role_workflows"][ep]
    value = {"directory": delivery["directory"], "manifest_sha256": delivery["manifest_sha256"], "source": source}
    if value != flow.get("delivery"):
        flow["delivery"] = value
        core.write_state(directory, state)


def invalidate_delivery(directory, state, ep):
    flow = state["role_workflows"][ep]
    if flow.pop("delivery", None) is not None:
        core.write_state(directory, state)


def objects(data, field, empty=False):
    value = data.get(field)
    if not isinstance(value, list) or (not value and not empty) or any(not isinstance(x, dict) for x in value):
        raise Error("Expected object list: " + field)
    return value


def save_av_script(directory, ep, text):
    core.identifier(ep, "episode")
    return file_ref(stage_result(directory, ep, "av-script", text.encode("utf-8")))


def export_av_script(directory, project, ep, script, direction):
    text, details = av_script.render(project, ep, script.read_text(encoding="utf-8-sig"), direction)
    return dict(details, av_script=save_av_script(directory, ep, text))


def validate(directory, project, state, ep, role, path, graph_check, repair=None):
    flow = order(state, ep, repair)
    accepted = flow["accepted"]
    refs = []
    if role == "screenwriter":
        timing = media.timing_plan(project, path.read_text(encoding="utf-8"))
        if any(not s["shots"] for s in timing["scenes"]):
            raise Error("Each scene needs shooting beats for the director")
        return {"scene_count": len(timing["scenes"]), "frames": timing["total_frames"]}, refs
    data = core.read_json(path)
    if role == "director":
        script = Path(accepted["screenwriter"]["artifact"]["file"])
        text, details = av_script.render(project, ep, script.read_text(encoding="utf-8-sig"), data)
        return dict(details, av_markdown=text), refs
    if role == "art-director":
        assets = objects(data, "assets", empty=True)
        if not assets:
            required_text(data.get("no_assets_reason"), "no_assets_reason")
        ids = []
        for asset in assets:
            key = required_text(asset.get("id"), "asset id")
            name, _, version = key.partition("@")
            if (key in ids or not name.strip() or not version.strip() or "@" in version
                    or asset.get("kind") not in ("character", "environment", "prop", "style")):
                raise Error("Expected a distinct versioned asset id and valid kind: " + key)
            ids.append(key)
            required_text(asset.get("look"), "look")
            files = asset.get("files")
            if not isinstance(files, list) or not files:
                raise Error("Asset needs local reference images: " + key)
            for name in files:
                f = project_file(directory, name)
                info = media.inspect_media(f, "image", decode=True)
                refs.append({"file": str(f), "sha256": info["sha256"]})
        return {"asset_ids": ids}, refs
    if role == "cinematographer":
        core.validate_inputs(project, data, ep)
        shots = core.batch_shots(data)
        available = accepted["art-director"]["details"]["asset_ids"]
        confirmed = canvas_assets.confirmed(directory, project, flow)
        for shot in shots:
            media.validate_story_shot(shot)
            if state.get("reviews", {}).get(core.shot_key(shot), {}).get("decision") == "revise":
                raise Error("Select a new revision for the rejected shot: " + core.shot_key(shot))
            used = shot.get("asset_ids")
            if not isinstance(used, list) or any(key not in available for key in used):
                raise Error(core.shot_key(shot) + ": list approved art versions in asset_ids")
            if not isinstance(shot.get("schedule"), dict):
                raise Error(core.shot_key(shot) + ": declare shooting dependencies")
            for ref in shot["references"]:
                if not isinstance(ref, dict):
                    raise Error("Invalid shot reference")
                if ref.get("file"):
                    path_ref = project_file(directory, ref["file"])
                    # Native director receipts bind each shot's files independently.
                    if not canvas_video.enabled(directory, project) or shot.get("render_mode") == "still":
                        refs.append(file_ref(path_ref))
            if confirmed is not None:
                canvas_assets.validate_shot_refs(directory, shot, confirmed, canvas_video.enabled(directory, project))
            if canvas_video.enabled(directory, project) and shot.get("render_mode") != "still":
                canvas_video.validate_design(shot)
        plan = graph_check(directory, project, data, state)
        if plan.get("storyboard_issues"):
            raise Error("Invalid storyboard: " + "; ".join(plan["storyboard_issues"].values()))
        if plan["handoff_reviews"]:
            raise Error("Update old episode-final references in the active shot versions before camera handoff")
        active = {i["shot"] for i in plan["items"]}
        for shot in shots:
            if any(link["shot"] not in active for link in shot["schedule"]["after"]):
                raise Error("Shooting dependency points outside edit_order")
        fps = media.planning_fps(project)
        frames = sum(round(media.frame_duration(s, fps) * fps) for s in shots)
        if frames != accepted["director"]["details"].get("frames", accepted["screenwriter"]["details"]["frames"]):
            required_text(data.get("timing_note"), "timing_note explaining changed edit duration")
        return {"shots": len(shots), "frames": frames}, refs
    if role == "film-editor":
        if repair is not None:
            change = flow["change"]
            if data.get("base_video_sha256") != change["base"]["sha256"] or data.get("frame_range") != change["frame_range"]:
                raise Error("Editing handoff must match the dialogue repair base and frame range")
            required_text(data.get("edit_notes"), "edit_notes")
            if change.get("kind") == "picture_fix":
                if data.get("replacement_audio"):
                    raise Error("Picture repair must preserve the source audio")
                video = project_file(directory, data.get("video"))
                details = shot_edits.verify_picture(change, video)
                ref = file_ref(video)
                if ref["sha256"] != details["video_sha256"]:
                    raise Error("Picture candidate changed during verification")
                sheet = core.read_json(core.episode_path(directory, ep))
                shot = next((x for x in sheet["shots"] if core.shot_key(x) == change["shot"]), {})
                details["visual_audit"] = visual_audit.inspect_candidate(
                    directory, video, ref["sha256"], shot, state=state, episode=ep
                )
                return details, [ref]
            if bool(data.get("replacement_audio")) == bool(data.get("video")):
                raise Error("Supply either a mixed replacement_audio or an edited video candidate")
            source = candidate = None
            if data.get("replacement_audio"):
                source = project_file(directory, data["replacement_audio"])
                source_ref = file_ref(source)
                if change.get("replacement_audio") and change["replacement_audio"] != source_ref:
                    raise Error("Use the designated replacement audio")
                refs.append(source_ref)
            else:
                candidate = project_file(directory, data["video"])
                if "replacement_start_sample" in data:
                    raise Error("replacement_start_sample applies only to replacement_audio")
            output = directory / "role-work" / ep / "repairs" / repair
            details = dialogue_edit.verify_or_render(output, change, candidate, source, data.get("replacement_start_sample"))
            if source and file_ref(source) != source_ref:
                raise Error("Replacement audio changed during the edit")
            if core.sha256(Path(details["video"])) != details["video_sha256"]:
                raise Error("Edited candidate changed during inspection")
            refs.append({"file": details["video"], "sha256": details["video_sha256"]})
            return details, refs
        delivery = flow["delivery"]
        manifest = Path(delivery["directory"]) / "manifest.json"
        if data.get("base_manifest_sha256") != delivery["manifest_sha256"] or core.sha256(manifest) != delivery["manifest_sha256"]:
            raise Error("Editing candidate belongs to a different review package")
        if data.get("cards") and "video" not in data:
            _, sheet = core.load_inputs(directory, ep)
            base, refs = (finecut.render(directory, project, sheet, state, delivery, data)
                          if data.get("timeline") else (None, []))
            details = mastering.render(directory, sheet, state, delivery, data["cards"], base=base,
                                       source=data.get("source_master"), style=data.get("dialogue_style", "Sub"))
            item = state["master_candidates"][ep][details["video_sha256"]]
            return details, refs + list(item["files"].values())
        if "video" not in data or isinstance(data.get("timeline"), dict):
            _, sheet = core.load_inputs(directory, ep)
            return finecut.render(directory, project, sheet, state, delivery, data)
        video = project_file(directory, data.get("video"))
        subtitles = project_file(directory, data.get("subtitles"), allow_empty=True)
        timeline = project_file(directory, data.get("timeline"))
        if video.suffix.lower() != ".mp4" or subtitles.suffix.lower() != ".srt":
            raise Error("Editing handoff requires an MP4 candidate and SRT sidecar")
        captions = subtitles.read_text(encoding="utf-8-sig").strip()
        if captions and " --> " not in captions:
            raise Error("Subtitles must include SRT cue times")
        required_text(data.get("edit_notes"), "edit_notes")
        info = media.inspect_media(video, "video", decode=True, count_frames=True)
        refs = [file_ref(f) for f in (video, subtitles, timeline)]
        if refs[0]["sha256"] != info["sha256"]:
            raise Error("Edited video changed during technical inspection")
        _, sheet = core.load_inputs(directory, ep)
        candidate = state.get("master_candidates", {}).get(ep, {}).get(info["sha256"])
        if candidate:
            if (candidate["base_manifest_sha256"] != delivery["manifest_sha256"]
                    or candidate["files"]["timeline.json"] != refs[2]
                    or candidate["files"]["dialogue.srt"] != refs[1]):
                raise Error("Lettered candidate does not match the registered editing package")
            audit = mastering.audit(directory, sheet, state, candidate, info)
            refs.append(candidate["files"]["cards.ass"])
        else:
            audit = finecut.audit_candidate(directory, sheet, state, delivery, timeline, info)
        finecut.require_approved_cut(audit)
        media.verified(refs[2])
        existing = {(r["file"], r["sha256"]) for r in refs}
        for file, sha in sorted({(r["file"], r["sha256"]) for r in audit["cuts"]} - existing):
            refs.append({"file": file, "sha256": sha})
        return {"video": str(video), "video_sha256": info["sha256"], "frames": info["video_frames"],
                "seconds": info["duration"], "subtitles": str(subtitles), "timeline": str(timeline)}, refs
    candidate = accepted["film-editor"]["details"]
    decision = data.get("decision")
    if decision not in ("pass", "revise") or data.get("video_sha256") != candidate["video_sha256"]:
        raise Error("Final QC must identify the edited candidate and a pass/revise decision")
    checks = data.get("checks")
    if not isinstance(checks, dict):
        raise Error("checks must be an object with evidence by area")
    areas = ("line", "seams", "picture") if repair else ("story", "picture", "sound", "continuity", "delivery")
    if repair and flow["change"].get("kind") == "picture_fix":
        areas = ("picture", "seams", "sound")
    for area in areas:
        check = checks.get(area)
        if not isinstance(check, dict) or check.get("status") not in ("pass", "fail", "pending"):
            raise Error("Each QC area needs status and evidence: " + area)
        required_text(check.get("evidence"), area)
        if decision == "pass" and check["status"] != "pass":
            raise Error("Final pass requires all five checks to have passed" if not repair else "Repair checks must all pass")
    findings = objects(data, "findings", empty=True)
    if bool(findings) != (decision == "revise"):
        raise Error("A revision needs findings; a pass requires all blocking findings resolved")
    for item in findings:
        if item.get("owner") not in route(flow)[:-1]:
            raise Error("A dialogue fix returns only to film-editor; refer scope changes to the director"
                        if repair else "Unknown rework owner")
        for field in ("location", "issue", "fix"):
            required_text(item.get(field), field)
    details = {"decision": decision, "video_sha256": candidate["video_sha256"], "findings": findings}
    if decision == "pass" and repair is None:
        kinds = handoffs.asset_kinds(flow)
        if any(k in ("character","prop") for k in kinds.values()) and "ending_state" not in data:
            raise Error("Final QC needs ending_state observations for the next episode")
        details["ending_state"] = handoffs.ending_states(data.get("ending_state", []), candidate["frames"], kinds)
    if flow.get("dialogue_audit"):
        details["dialogue"], refs = dialogue.review(flow["dialogue_audit"], data, decision)
    return details, refs


def submit(directory, project, state, ep, role, token, path, note, graph_check, repair=None):
    required_text(note, "acceptance note")
    flow = order(state, ep, repair)
    path = project_file(directory, str(path))
    artifact = file_ref(path)
    next_role, basis, upstream = cursor(directory, project, state, ep, repair)
    shot_rework = None
    if next_role == "production" and role == "cinematographer" and repair is None:
        _, sheet = core.load_inputs(directory, ep)
        shot_rework = graph_check(directory, project, sheet, state)["shot_rework"]
        if shot_rework:
            next_role, basis, upstream = cursor(directory, project, state, ep, shot_rework=shot_rework)
    for old in reversed(flow["history"]):
        if (old["task_id"] == token and old["role"] == role and old["artifact"]["sha256"] == artifact["sha256"]
                and old["note"] == note and (upstream.get(role) == old["id"] or
                    (old["details"].get("decision") == "revise" and old == flow["history"][-1]))
                and current(old)):
            return old
    expected = task(directory, project, state, ep, repair, shot_rework=shot_rework)
    if next_role != role or expected.get("task_id") != token or expected["stage"] == image_jobs.STAGE:
        raise Error("Role task is stale or out of order; read the current role-task")
    details, refs = validate(directory, project, state, ep, role, path, graph_check, repair)
    if role=="art-director" and expected.get("image_candidates"):
        selected={(r["file"],r["sha256"]) for r in refs}
        details["selected_image_jobs"]=[c["job_id"] for c in expected["image_candidates"]
                                        if (c["image"]["file"],c["image"]["sha256"]) in selected]
    if artifact != file_ref(path) or task(directory, project, state, ep, repair, shot_rework=shot_rework).get("task_id") != token:
        raise Error("Role inputs changed during validation")
    if role == "director":
        # Restoring a missing review copy can make the old receipt current again.
        # Publish only after checking the task token against the original inputs.
        review = save_av_script(directory, ep, details.pop("av_markdown"))
        details["av_script"] = review
        refs.append(review)
        prior = flow["accepted"].get(role)
        if (prior and prior["task_id"] == token and prior["artifact"] == artifact
                and prior["note"] == note and prior["details"] == details and current(prior)):
            return prior
    if role == "cinematographer":
        target = core.episode_path(directory, ep)
        data = core.read_json(path)
        if shot_rework:
            before, after = core.batch_shots(sheet), core.batch_shots(data)
            if [s["shot_id"] for s in before] != [s["shot_id"] for s in after]:
                raise Error("Shot rework must preserve the episode's shot order")
            affected = set(shot_rework["affected_shots"])
            rejected = {finding["location"] for finding in shot_rework["findings"]}
            if rejected.intersection(core.shot_key(s) for s in after):
                raise Error("Select a new revision for each rejected shot")
            retained = {}
            for old, new in zip(before, after):
                key = core.shot_key(old)
                if key in affected:
                    continue
                if new != old:
                    raise Error("Shot rework changed an independent shot: " + key)
                node = state.get("video_nodes", {}).get(key, {})
                if node.get("status") == "quoted" and node.get("receipt_sha256"):
                    retained[key] = node["receipt_sha256"]
            details["retained_video_receipts"] = retained
        prior_paths = [target] if target.is_file() and target != path else []
        old_receipt = next((r for r in reversed(flow["history"]) if r["role"] == role), None)
        if old_receipt:
            prior_paths.append(Path(old_receipt["snapshot"]))
        rows = {core.shot_key(s): s for s in data["shots"]}
        for prior_path in prior_paths:
            prior = core.read_json(prior_path)
            for old in prior["shots"]:
                key = core.shot_key(old)
                used = (flow.get("previs", {}).get(key, {}).get("history") or
                        any(key in state.get(k, {}) for k in ("operations", "local_results", "reviews", "video_nodes")))
                if used and rows.get(key) != old:
                    raise Error("Preserve used shot versions and add a new revision: " + key)
        if target != path:
            target.parent.mkdir(parents=True, exist_ok=True)
            media.write_json(target, data)
            refs.append(file_ref(target))
    rec = {"role": role, "task_id": token, "basis": basis, "artifact": artifact, "references": refs, "note": note, "details": details}
    rec["snapshot"] = str(stage_result(directory, ep, role, path.read_bytes()))
    rec.update(id=digest(rec), at=core.timestamp())
    flow["history"].append(rec)
    if shot_rework:
        flow.setdefault("rework", {})[role] = shot_rework
    if role == "cinematographer":
        flow.pop("shot_rework_blocked", None)
    if role == "film-editor":
        flow.pop("dialogue_audit", None)
    flow.pop("blocked", None)
    if role == "quality-reviewer" and details["decision"] == "revise":
        owners = {f["owner"] for f in details["findings"]}
        sequence = route(flow)
        first = min(sequence.index(owner) for owner in owners)
        for later in sequence[first:]:
            flow["accepted"].pop(later, None)
        for owner in owners:
            flow.setdefault("rework", {})[owner] = {"report": artifact, "id": rec["id"],
                "findings": [f for f in details["findings"] if f["owner"] == owner]}
            if owner == "film-editor" and details.get("dialogue"):
                flow["rework"][owner]["dialogue"] = details["dialogue"]
        if repair is None and first < 4:
            flow.pop("delivery", None)
    else:
        flow["accepted"][role] = rec
        sequence = route(flow)
        for later in sequence[sequence.index(role) + 1:]:
            flow["accepted"].pop(later, None)
        if role in ROLES[:4]:
            flow.pop("delivery", None)
    core.write_state(directory, state)
    return rec


def rejected_shots(active, state, ep, node_revisions):
    """Build targeted work from durable decisions; leave the active production sheet in service."""
    findings = list(node_revisions)
    for shot in active:
        key = core.shot_key(shot)
        review = state.get("reviews", {}).get(key, {})
        if review.get("decision") == "revise":
            findings.append({"owner": "cinematographer", "location": key, "review_id": review["id"],
                             "file": review["file"], "sha256": review["sha256"],
                             "source_frames": [review["start_frame"], review["end_frame"]],
                             "issue": review["note"], "fix": "修订此镜，新建版本并核对引用它的接续镜"})
        preview = state.get("role_workflows", {}).get(ep, {}).get("previs", {}).get(key, {}).get("decision", {})
        if preview.get("revise_shot"):
            findings.append({"owner": "cinematographer", "location": key, "review_id": preview["id"],
                             "previs_receipt": preview["receipt"], "image_candidates":preview.get("image_candidates",[]), "issue": preview["note"],
                             "fix": "按导演预演意见修订分镜或端帧，新增镜头版本并更新接续引用"})
    if not findings:
        return None
    dependents = {}
    for shot in active:
        for link in (shot.get("schedule") or {}).get("after", []):
            dependents.setdefault(link["shot"], []).append(core.shot_key(shot))
    affected = {f["location"] for f in findings}
    pending = list(affected)
    while pending:
        for child in dependents.get(pending.pop(), []):
            if child not in affected:
                affected.add(child)
                pending.append(child)
    return {"id": digest(findings), "findings": findings, "affected_shots": sorted(affected)}


def route_shot_rework(directory, state, ep, plan, episode):
    """Handle missing derived frame bindings once independent production has drained."""
    if any(i["status"] in ("ready", "in_flight", "await_review", "check_original") for i in plan["items"]):
        return False
    shots = {core.shot_key(s): s for s in core.batch_shots(episode)}
    findings = []
    for item in plan["items"]:
        key = item["shot"]
        if item["status"] == "waiting":
            links = shots[key]["schedule"]["after"]
            if not links or any(link["shot"] not in item["source_reviews"] for link in links):
                continue
            for link in links:
                if link["kind"] == "frame":
                    prior = state["reviews"][link["shot"]]
                    findings.append({"owner": "cinematographer", "location": key, "upstream": link["shot"],
                                     "tail": prior["tail"], "tail_sha256": prior["tail_sha256"],
                                     "issue": item["reasons"], "fix": "核对实际剪点，绑定首帧或记录派生依据"})
    return request_camera_revision(directory, state, ep, findings)


def request_camera_revision(directory, state, ep, findings):
    if not findings:
        return False
    flow = state["role_workflows"][ep]
    feedback = {"id": digest(findings), "findings": findings}
    if flow.get("rework", {}).get("cinematographer") == feedback:
        return False
    flow.setdefault("rework", {})["cinematographer"] = feedback
    for role in ROLES[3:]:
        flow["accepted"].pop(role, None)
    flow.pop("delivery", None)
    core.write_state(directory, state)
    return True


def record_worker(directory, packet, stdout):
    """Capture only usage and provenance, including partial output on a timeout."""
    if isinstance(stdout, bytes):
        stdout = stdout.decode("utf-8", errors="replace")
    session_id = None
    usage = None
    for line in (stdout or "").splitlines():
        try:
            event = json.loads(line)
        except ValueError:
            continue
        if isinstance(event, dict) and event.get("type") == "thread.started":
            observed = str(uuid.UUID(str(event.get("thread_id"))))
            if session_id and observed != session_id:
                raise Error("Codex reported conflicting session identities")
            session_id = observed
        if isinstance(event, dict) and event.get("type") == "turn.completed" and isinstance(event.get("usage"), dict):
            usage = event["usage"]
    if packet.get("stage") == image_jobs.STAGE:
        image_jobs.bind_session(directory, Path(packet["reply_file"]), session_id)
    ep = packet.get("episode") or packet.get("inputs", {}).get("episode")
    if ep and session_id:
        core.identifier(ep, "episode")
        folder = directory / "role-work" / ep / "usage"
        folder.mkdir(parents=True, exist_ok=True)
        media.write_json(folder / (session_id + ".json"), {
            "thread_id": session_id, "task_id": packet.get("task_id"), "role": packet.get("role"),
            "stage": packet["stage"], "usage": usage})
    return session_id


def episode_usage(directory, ep):
    core.identifier(ep, "episode")
    rows = [core.read_json(p) for p in (directory / "role-work" / ep / "usage").glob("*.json")]
    reported = [r["usage"] for r in rows if isinstance(r.get("usage"), dict)
                and all(type(r["usage"].get(k)) is int for k in ("input_tokens", "output_tokens"))]
    tokens = None
    if reported:
        tokens = {k: sum(u[k] for u in reported) for k in ("input_tokens", "output_tokens")}
        tokens["total_tokens"] = tokens["input_tokens"] + tokens["output_tokens"]
        if all(type(u.get("cached_input_tokens")) is int for u in reported):
            tokens["cached_input_tokens"] = sum(u["cached_input_tokens"] for u in reported)
    return {"episode": ep, "scope": "recorded_cli_role_calls", "recorded_calls": len(rows),
            "reported_calls": len(reported), "tokens": tokens}


def director_lock(directory):
    folder = directory / "role-work"
    folder.mkdir(parents=True, exist_ok=True)
    return core.project_lock(folder)


def context_ref(directory, ep, value):
    core.identifier(ep, "episode")
    encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False).encode()
    path = stage_result(directory, ep, "context", encoded)
    return {"file": str(path), "sha256": path.stem}


def worker_packet(directory, packet):
    """Keep decisions inline and make lengthy evidence individually readable without truncation."""
    ep = packet.get("episode") or packet.get("inputs", {}).get("episode")
    result = dict(packet)
    sources = {}
    for field in ("previous_handoff", "updated_previous_handoff", "canvas_assets", "edit_sources",
                  "previous_delivery", "image_candidates"):
        value = packet.get(field)
        if ep and value and len(json.dumps(value, ensure_ascii=False).encode()) > 2048:
            sources[field] = context_ref(directory, ep, value)
            del result[field]
    if sources:
        result["source_files"] = sources
    return result


def run_codex(directory, packet):
    """Execute one director work order with its versioned inputs in a fresh context."""
    schema = {"type": "object", "additionalProperties": False, "required": ["status", "content", "note"],
              "properties": {"status": {"type": "string", "enum": ["ready", "blocked"]},
                             "content": {"type": "string"}, "note": {"type": "string"}}}
    with tempfile.TemporaryDirectory(prefix="shortdrama-role-") as tmp:
        generate = packet.get("stage") == image_jobs.STAGE
        output = Path(tmp) / "reply.json"
        if generate:
            output = Path(packet["reply_file"])
            output.parent.mkdir(parents=True,exist_ok=True)
        spec = Path(tmp) / "schema.json"
        spec.write_text(json.dumps(schema), encoding="utf-8")
        if generate:
            instruction = ("你是本项目总导演，执行当前视觉制作工单。仅使用 Codex 内置 image_gen 一次，按给定提示和所附定稿参考图制作。"
                           "不要调用 API、即梦或绘图脚本。content 交 JSON 字符串，file 指向本次内置工具实际生成的原始绝对路径；"
                           "若不可用，返回 blocked 与原因。")
            payload = packet["image_request"]
        elif packet["stage"] == "intake":
            instruction = "只解析制作意图，返回所需 JSON，不调用制作工具。"
            payload = packet
        else:
            instruction = ("你是本项目的总导演。由你本人按当前角色 Skill、简报、上游定稿和返修意见执行。"
                           "source_files 是原字段的完整 JSON，按本工序读取所需条目。跨集核对末帧和人物道具状态。"
                           "视觉验收须逐项查看原图、实片及接点。不要派生角色 Agent 或扩大返修范围。"
                           "只读取与任务相关的本地文件，交付物全文放入 content，JSON 产物也以文本返回，note 写实际验收依据。"
                           "缺少工单所需证据、无法观看或试听、需要创作者决定时返回 blocked 和具体缺项。"
                           "不要提交生成、修改生产状态或代替创作者定稿。")
            if packet["stage"] == "previs_materials":
                instruction += "走位问题可在 content 交 sketches 坐标，由主进程绘制和排成 GIF。"
            if packet.get("role") in ("art-director", "cinematographer"):
                instruction += ("缺图时交状态 ready 和 image_requests JSON，依角色 Skill 填资产名、用途、提示及参考。"
                                "主进程会发起生图并把实际图片交回本角色。已有 image_candidates 时先看图验收。")
            payload = worker_packet(directory, packet)
        prompt = instruction + "\n" + json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        cmd = ["codex", "exec", "--sandbox", "read-only", "--cd", str(directory)]
        cmd += ["--skip-git-repo-check", "--json", "--output-schema", str(spec), "--output-last-message", str(output)]
        images = ([r["file"] for r in packet["image_request"]["references"]] if generate else
                  [c["image"]["file"] for c in packet.get("image_candidates",[])])
        for image in dict.fromkeys(images):
            cmd.append("--image="+image)
        if images:
            cmd.append("--")
        try:
            result = subprocess.run(cmd + ["-"], cwd=directory, input=prompt, text=True, capture_output=True, timeout=600)
        except subprocess.TimeoutExpired as exc:
            record_worker(directory, packet, exc.stdout)
            raise
        session_id = record_worker(directory, packet, result.stdout)
        if result.returncode or not output.is_file():
            raise Error("Codex role worker did not produce a result (exit {})".format(result.returncode))
        if not session_id:
            raise Error("Codex did not identify its director session; role result was not adopted")
        return core.read_json(output)


def stage_result(directory, ep, role, encoded):
    folder = directory / "role-work" / ep / role
    folder.mkdir(parents=True, exist_ok=True)
    path = folder / (hashlib.sha256(encoded).hexdigest() + (".md" if role in ("screenwriter", "av-script") else ".json"))
    if path.is_file() and core.sha256(path) == path.stem:
        return path
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as tmp:
        tmp.write(encoded)
    Path(tmp.name).replace(path)
    return path
