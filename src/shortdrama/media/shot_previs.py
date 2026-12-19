"""Build local visual rehearsal material and bind a director's decision to one shot."""
import json
import os
import tempfile
from pathlib import Path

from shortdrama.core import portable, production as media
from shortdrama.core import workflow as core
from shortdrama.orchestration import role_flow as roles
from shortdrama.media import scene_audit
from shortdrama.platform import canvas_assets, canvas_video
from shortdrama.media import entrance

Error = core.WorkflowError
STAGES = ("previs_review", "previs_materials")
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}


def inputs(directory, shot, state, assets, supplement):
    """Capture this version's images, planned action, and actual incoming cut when available."""
    key = core.shot_key(shot)
    spec = shot.get("previs", {})
    if not isinstance(spec, dict):
        raise Error(key + ": previs must be an object")
    spec = dict(spec)
    if supplement and supplement["shot_design"] == roles.digest(portable.identity(directory, shot)):
        revised = supplement["spec"]
        if "poses" in revised and "gif" not in revised:
            spec.pop("gif", None)
        elif "gif" in revised and "poses" not in revised:
            spec.pop("poses", None)
        spec.update(revised)
    poses = spec.get("poses", [])
    if not isinstance(poses, list) or not all(isinstance(v, str) and v.strip() for v in poses):
        raise Error(key + ": previs.poses must list image paths")
    for field in ("still", "gif", "motion_check"):
        if field in spec:
            roles.required_text(spec[field], "previs." + field)
    issues = []

    def local(name):
        if not name:
            return None
        p = (directory / name).resolve()
        if not p.is_file():
            issues.append("缺少文件 " + str(p))
            return None
        return roles.file_ref(p)

    art = {aid: assets.get(aid, []) for aid in shot.get("asset_ids", [])}
    by_id = {r["resource_id"]: r for group in art.values() for r in group}
    endpoints, images, references = [], [], []
    for ref in canvas_video.reference_specs(shot):
        known = by_id.get(ref["resource_id"], {})
        name = ref["file"] or known.get("file")
        view = local(name)
        references.append(dict(ref, local=view))
        if ref["usage"] != "reference":
            endpoints.append(dict(ref, image=view))
            if not view:
                issues.append("需在镜头表绑定可核验的本地端帧 " + ref["usage"])
            else:
                images.append(view)
        elif name and Path(name).suffix.lower() in IMAGE_EXT:
            images.append(view)
    for link in canvas_video.frame_sources(shot):
        if canvas_video.automatic_head(shot, link):
            prior = (state.get("reviews", {}).get(link["shot"], {}) if "shot" in link else
                     state.get("finals", {}).get(link["episode"], {}).get(link["version"], {}))
            view = local(prior.get("tail"))
            endpoints.insert(0, {"usage": "firstFrame", "source": link, "image": view})
            if view:
                images.insert(0, view)
    pose_files = [local(name) for name in poses]
    still = local(spec.get("still"))
    extra = {}
    try:
        entrance.validate_cast(shot, assets=art)
        if entrance.required(spec, art):
            if (not all(art.values()) or not any(rows[0].get("type") == "scene" for rows in art.values())
                    or any(art[aid][0].get("type") != "role" for aid in spec["entrance"]["visible"])):
                raise Error("入画角色、空景和道具须使用已签收的美术版本")
            end = local(roles.required_text(spec["entrance"].get("end"), "entrance.end"))
            bound = {r["local"]["sha256"] for r in references if r["usage"] == "reference" and r["local"]}
            extra["entrance_frames"] = entrance.check_frames(
                still and still["sha256"], [p and p["sha256"] for p in pose_files], end and end["sha256"], bound)
            extra["entrance_end"] = end
    except Error as exc:
        issues.append(str(exc))
    still_source = "摄影指定静帧"
    gif = local(spec.get("gif"))
    if not still:
        still = next((r for r in pose_files + images if r), None)
        still_source = "关键姿态或镜头参考"
    if not still:
        still = next((local(r["file"]) for group in art.values() for r in group), None)
        still_source = "美术参考，导演须判断是否足以看清本镜调度"
    if not still:
        issues.append("需补本镜静帧或走位草图")
    motion = spec.get("motion_check")
    if extra:
        motion = motion or "检查新增人物首次可辨和稳定同框的姿态"
    if motion and not gif and not extra and len({p["sha256"] for p in pose_files if p}) < 3:
        issues.append("按动作疑点补起势、中间姿态和落点，或交已制作的动态 GIF")
    return {**extra, "shot": key, "design": roles.digest(portable.identity(directory, shot)), "assets": art, "still": still, "still_source": still_source,
            "poses": pose_files, "gif": gif, "motion_check": motion, "endpoints": endpoints, "references": references,
            "seconds": shot["planned_edit_seconds"], "issues": issues}


def intact(ref):
    if not ref:
        return False
    p = Path(ref["file"])
    return p.is_file() and core.sha256(p) == ref["sha256"]


def cached_media(folder, name, suffix, create):
    """Use a unique working directory, and publish only a completed, hashed export."""
    folder.mkdir(parents=True, exist_ok=True)
    index = folder / (name + ".json")
    if index.is_file():
        existing = core.read_json(index)
        if intact(existing):
            return existing
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        target = Path(tmp) / ("render" + suffix)
        create(target)
        checksum = core.sha256(target)
        final = folder / (checksum + suffix)
        os.replace(target, final)
        record = roles.file_ref(final)
        media.write_json(index, record)
        return record


def motion_file(folder, view):
    if view["gif"]:
        result = view["gif"]
    elif view["motion_check"] and not view["issues"]:
        poses = view["poses"]
        if view.get("entrance_end"):
            poses = [view["still"], *poses, view["entrance_end"]]
        seconds = media.finite(view["seconds"], "planned_edit_seconds", True)

        frames = round(seconds * 20)
        if frames < len(poses):
            raise Error("计划剪入时长不足以展示所有关键姿态")
        def render(path):
            # Allocate integer frames against cumulative cut points to preserve the total.
            args = [media.tool("ffmpeg"), "-nostdin", "-v", "error", "-filter_complex_threads", "1"]
            filters = []
            for i, image in enumerate(poses):
                count = round((i + 1) * frames / len(poses)) - round(i * frames / len(poses))
                args += ["-loop", "1", "-framerate", "20", "-i", image["file"]]
                filters.append(f"[{i}:v]scale=240:320:force_original_aspect_ratio=decrease,"
                               f"pad=240:320:(ow-iw)/2:(oh-ih)/2,setsar=1,trim=end_frame={count},setpts=PTS-STARTPTS[p{i}]")
            sequence = "".join(f"[p{i}]" for i in range(len(poses)))
            filters.append(sequence + f"concat=n={len(poses)}:v=1:a=0[out]")
            media.execute(args + ["-filter_complex", ";".join(filters), "-map", "[out]", "-loop", "0", str(path)])
        result = cached_media(folder, roles.digest(portable.identity(folder, [poses, frames, 20])), ".gif", render)
    else:
        return None
    info = media.inspect_media(result["file"], "video", decode=True, count_frames=True)
    if info["video_codec"] != "gif" or (info["video_frames"] or 0) < 2:
        raise Error("动态预演需要能播放的多帧 GIF")
    return dict(result, frames=info["video_frames"], seconds=info["duration"])


def views(directory, project, episode, state):
    flow = state["role_workflows"][episode["episode_id"]]
    art = canvas_assets.confirmed(directory, project, flow)
    assets = art["assets"] if art else {}
    entries = flow.get("previs", {})
    result = {}
    for shot in core.batch_shots(episode):
        key = core.shot_key(shot)
        if shot.get("render_mode") == "still":
            ref = next((r.get("file") for r in shot["references"] if r.get("file")), None)
            path = directory / ref if ref else None
            result[key] = {"still": roles.file_ref(path) if path and path.is_file() else None}
        else:
            result[key] = inputs(directory, shot, state, assets, entries.get(key, {}).get("supplement"))
    return result


def sketch_poses(folder, sketches):
    """Render the photographer's blocking coordinates into independently reviewable images."""
    if not isinstance(sketches, list) or not sketches:
        raise Error("sketches must list one or more blocking diagrams")
    paths = []
    for marks in sketches:
        if not isinstance(marks, list) or not marks:
            raise Error("Each sketch needs labeled positions")
        for mark in marks:
            if not isinstance(mark, dict):
                raise Error("Invalid blocking mark")
            roles.required_text(mark.get("label"), "sketch label")
            if any(type(mark.get(k)) not in (int, float) or not 0 <= mark[k] <= 1 for k in ("x", "y")):
                raise Error("Sketch positions x and y must be between 0 and 1")

        def draw(path):
            filters = []
            # A relative font path keeps filter escaping independent of the project directory.
            try:
                (path.parent / "labels.otf").symlink_to(media.subtitle_font()[0])
                font = "fontfile=labels.otf:"
            except Error:
                font = ""

            for i, mark in enumerate(marks):
                x, y = round(mark["x"] * 210), round(mark["y"] * 285)
                label = "label-{}.txt".format(i)
                (path.parent / label).write_text(mark["label"], encoding="utf-8")
                filters.extend([f"drawbox=x={x}:y={y}:w=14:h=18:color=orange:t=fill",
                                f"drawtext={font}textfile={label}:expansion=none:fontsize=14:fontcolor=white:x={x}:y={y+18}"])
            media.execute([media.tool("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color=0x253346:s=240x320",
                           "-vf", ",".join(filters), "-frames:v", "1", "-update", "1", str(path)], cwd=path.parent)
        paths.append(cached_media(folder, roles.digest(marks), ".png", draw)["file"])
    return paths


def prepare(directory, project, episode, state):
    ep = episode["episode_id"]
    folder = directory / "role-work" / ep / "previs"
    entries = state["role_workflows"][ep].setdefault("previs", {})
    all_views = views(directory, project, episode, state)
    keys = list(all_views)
    capacity = 9 if len(keys) <= 9 else 18
    boards, changed = [], False
    for start in range(0, len(keys), capacity):
        page = keys[start:start + capacity]
        tiles, tile_errors = [], {}
        for key in page:
            view = all_views[key]
            still = view["still"]
            tile = None
            if still:
                try:
                    tile = cached_media(folder / "tiles", roles.digest(portable.identity(directory, [key, still])), ".png",
                                        lambda path: labeled_tile(key, still, path))
                except Error as exc:
                    tile_errors[key] = str(exc)
            if tile is None:
                tile = cached_media(folder / "tiles", roles.digest([key, None]), ".png",
                                    lambda path: labeled_tile(key, None, path))
            tiles.append(tile)
        def render_board(path):
            paths = [t["file"] if t else None for t in tiles]
            media.review_grid(paths + [None] * (capacity - len(page)), 3 if capacity == 9 else 6, path)
        board = cached_media(folder / "boards", roles.digest(portable.identity(directory, [capacity, page, tiles])), ".png", render_board)
        boards.append(dict(board, shots=page, capacity=capacity))
        for pos, key in enumerate(page, 1):
            view = all_views[key]
            if "design" not in view:
                continue
            entry = entries.setdefault(key, {})
            # Input hashes drive refresh even when a path is edited in place.
            basis = roles.digest(portable.identity(directory, view))
            previous = entry.get("material", {})
            if (previous.get("basis") == basis and previous["board"] == board and
                    (not previous.get("motion") or intact(previous["motion"]))):
                continue
            issues = list(view["issues"])
            if key in tile_errors:
                issues.append(tile_errors[key])
            motion = None
            try:
                for endpoint in view["endpoints"]:
                    if endpoint["image"]:
                        media.inspect_media(endpoint["image"]["file"], "image", decode=True)
                motion = motion_file(folder / "motion", view)
            except Error as exc:
                issues.append(str(exc))
            entry["material"] = {"basis": basis, "view": view, "motion": motion, "issues": issues,
                                 "board": board, "cell": pos, "capacity": capacity}
            changed = True
    if changed:
        core.write_state(directory, state)
    return boards


def labeled_tile(key, still, path):
    # Shot identifiers contain only ASCII letters, digits, @, hyphen and underscore.
    source = ["-i", still["file"]] if still else ["-f", "lavfi", "-i", "color=c=0x262626:s=180x288"]
    media.execute([media.tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", *source,
                   "-vf", "scale=180:288:force_original_aspect_ratio=decrease,pad=180:320:(ow-iw)/2:0,"
                   "drawtext=text='" + key + "':fontsize=12:fontcolor=white:x=3:y=300",
                   "-frames:v", "1", "-update", "1", str(path)])


def scene_material(view):
    plates = [dict(files[0], id=aid) for aid, files in view.get("assets", {}).items()
              if files and files[0].get("type") == "scene"]
    images = {frame["usage"]: frame["image"] for frame in view.get("endpoints", []) if frame.get("image")}
    if view.get("entrance_end"):
        images["entrance_start"] = view["still"]
    images.update({f"pose_{i}": ref for i, ref in enumerate(view.get("poses", []), 1) if ref})
    if view.get("entrance_end"):
        images["entrance_end"] = view["entrance_end"]
    return plates, images


def stage(entry, view, directory=None):
    material = entry.get("material", {})
    basis = roles.digest(portable.identity(directory, view) if directory else view)
    if material.get("basis") != basis or not intact(material.get("board")):
        return "prepare_previs"
    if material.get("motion") and not intact(material["motion"]):
        return "prepare_previs"
    decision = entry.get("decision", {})
    if decision.get("basis") == material["basis"] and intact(decision.get("receipt")):
        if decision["decision"] == "revise":
            return "previs_rework" if decision.get("revise_shot") else "previs_materials"
        if (not material["issues"] and intact(decision["board"])
                and decision["material"]["cell"] == material["cell"]):
            plates, images = scene_material(view)
            if plates and images and not decision.get("scene_note"):
                return "previs_review"
            return "approved"
    return "previs_materials" if material["issues"] else "previs_review"


def motion_board(directory, ep, shot, material, state):
    view = material["view"]
    if not view.get("motion_check"):
        return None
    panels = []
    for aid, refs in view["assets"].items():
        if refs:
            panels.append(("asset " + aid, refs[0]))
    for link in (shot.get("schedule") or {}).get("after", []):
        review = state.get("reviews", {}).get(link["shot"], {})
        if review.get("decision") == "approve" and review.get("tail"):
            panels.append(("cut " + link["shot"], {"file":review["tail"], "sha256":review["tail_sha256"]}))
    for frame in view["endpoints"]:
        if frame["usage"] == "firstFrame" and frame.get("image"):
            panels.append(("firstFrame", frame["image"]))
    if view.get("entrance_end"):
        panels.append(("entrance start", view["still"]))
    panels.extend(("pose " + str(i), ref) for i, ref in enumerate(view["poses"], 1))
    if view.get("entrance_end"):
        panels.append(("entrance end", view["entrance_end"]))
    for frame in view["endpoints"]:
        if frame["usage"] == "lastFrame" and frame.get("image"):
            panels.append(("lastFrame", frame["image"]))
    if not panels:
        return None
    sources = [{"label": label, "file": ref["file"], "sha256": ref["sha256"]} for label, ref in panels]
    files = [media.verified(ref) for ref in sources]
    folder = directory / "role-work" / ep / "previs" / "motion-boards"
    board = cached_media(folder, roles.digest(portable.identity(directory, sources)), ".png", lambda p: media.review_grid(files, min(3,len(files)), p))
    return {"image":board, "cells":sources, "check":view["motion_check"], "motion":material.get("motion")}


def packet(directory, episode, state, item):
    ep, key = episode["episode_id"], item["shot"]
    entry = state["role_workflows"][ep]["previs"][key]
    material = entry["material"]
    review = item["status"] == "previs_review"
    role = "director" if review else "cinematographer"
    previous = entry.get("decision", {})
    token = roles.digest([ep, key, item["status"], material, previous.get("id"), entry.get("supplement")])
    shot = next(s for s in episode["shots"] if core.shot_key(s) == key)
    accepted = state["role_workflows"][ep]["accepted"]
    job = dict(roles.skill(role), stage=item["status"], shot=key, episode=ep, task_id=token,
               coordinator="总导演", route="new_episode", project_dir=str(directory),
               selected_skills=list(roles.ROLES), material=material, shot_design=shot,
               direction=accepted["director"]["snapshot"], script=accepted["screenwriter"]["snapshot"],
               feedback=previous.get("note") if previous.get("decision") == "revise" else None,
               requested_motion=previous.get("motion_check"),
               output=('JSON {shot,decision:"approve"或"revise"}；需修改分镜或端帧时加 revise_shot:true。note 说明实看依据。'
                       if review else 'JSON {shot,still?,poses?,sketches?,gif?,motion_check?}；交本镜新图或走位草图。'))
    if review:
        comparison = motion_board(directory, ep, shot, material, state)
        if comparison:
            job["motion_board"] = comparison
            job["task_id"] = roles.digest([token, comparison])
        plates, images = scene_material(material["view"])
        if plates and images:
            check = scene_audit.compare_images(directory, plates, images)
            job["scene_check"] = check
            job["output"] += " 放行须填 scene_note，按本镜定稿空景逐图说明空间依据，错景或待核时退回。"
            job["task_id"] = roles.digest([job["task_id"], check])
    job = roles.image_jobs.enrich(state["role_workflows"][ep],job)
    if entry.get("blocked", {}).get("task_id") == job["task_id"]:
        job["blocked"] = entry["blocked"]
    return job


def submit(directory, state, job, data, note):
    key, ep = job["shot"], job["episode"]
    if not isinstance(data, dict) or data.get("shot") != key:
        raise Error("Previs handoff must identify the reviewed shot version")
    note = roles.required_text(note, "previs evidence")
    entry = state["role_workflows"][ep]["previs"][key]
    mat = entry["material"]
    record = {"task_id": job["task_id"], "shot": key, "role": job["role"], "note": note,
              "basis": mat["basis"], "board": mat["board"], "at": core.timestamp()}
    escalate = job["stage"] == "previs_materials" and data.get("revise_shot") is True
    if job["stage"] == "previs_review" or escalate:
        if escalate:
            data = dict(data, decision="revise")
        if data.get("decision") not in ("approve", "revise"):
            raise Error("Director must approve or revise the actual previs")
        revise_shot = data.get("revise_shot", False)
        if type(revise_shot) is not bool or (revise_shot and data["decision"] != "revise"):
            raise Error("revise_shot requires a revision decision")
        if "motion_check" in data:
            if data["decision"] != "revise":
                raise Error("Request motion evidence with a revision decision")
            record["motion_check"] = roles.required_text(data["motion_check"], "motion_check")
        if job.get("scene_check") and data["decision"] == "approve":
            record["scene_note"] = roles.required_text(data.get("scene_note"), "scene_note")
            record["scene_check"] = job["scene_check"]
        record.update(decision=data["decision"], revise_shot=revise_shot, material=mat)
        if revise_shot and job.get("image_candidates"):
            record["image_candidates"] = job["image_candidates"]
    else:
        spec = {k: data[k] for k in ("still", "poses", "gif", "motion_check") if k in data}
        if "sketches" in data:
            poses = sketch_poses(directory / "role-work" / ep / "previs" / "sketches", data["sketches"])
            if "poses" in spec:
                raise Error("Choose pose images or blocking sketches")
            spec["poses"] = poses
            spec.setdefault("still", poses[0])
        if not any(spec.get(k) for k in ("still", "poses", "gif")):
            raise Error("Supply revised local visual material for this shot")
        old = entry.get("supplement", {})
        updated = dict(old.get("spec", {}) if old.get("shot_design") == mat["view"]["design"] else {}, **spec)
        if "poses" in spec and "gif" not in spec:
            updated.pop("gif", None)
        elif "gif" in spec and "poses" not in spec:
            updated.pop("poses", None)
        if entry.get("decision", {}).get("motion_check"):
            updated["motion_check"] = entry["decision"]["motion_check"]
        assets = mat["view"]["assets"]
        supplement = {"shot_design": mat["view"]["design"], "spec": updated}
        view = inputs(directory, job["shot_design"], state, assets, supplement)
        if view["issues"] or roles.digest(portable.identity(directory, view)) == mat["basis"]:
            raise Error("Revise the shot material: " + ", ".join(view["issues"] or ["same material as before"]))
        for ref in [view["still"], *view["poses"]]:
            if ref:
                media.inspect_media(ref["file"], "image", decode=True)
        motion_file(directory / "role-work" / ep / "previs" / "motion", view)
        record["supplement"] = supplement
    record["id"] = roles.digest(record)
    path = roles.stage_result(directory, ep, "previs/receipts", json.dumps(record, ensure_ascii=False, indent=2).encode())
    stamp = dict(record, receipt=roles.file_ref(path))
    if "decision" in record:
        entry["decision"] = stamp
    else:
        entry["supplement"] = record["supplement"]
    entry.setdefault("history", []).append(stamp["receipt"])
    entry.pop("blocked", None)
    core.write_state(directory, state)
    return stamp
