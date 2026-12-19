"""Read-only project diagnostics and explicit, candidate-only historical intake."""

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.media import visual_audit

Error = core.WorkflowError


def downstream(shots):
    children = {}
    for shot in shots:
        setup = shot.get("schedule") or {}
        links = setup.get("after")
        if not isinstance(links, list):
            continue
        for link in links:
            if isinstance(link, dict) and isinstance(link.get("shot"), str):
                children.setdefault(link["shot"], set()).add(core.shot_key(shot))
    result = {}
    for key in children:
        seen, pending = set(), [key]
        while pending:
            for child in children.get(pending.pop(), ()):
                if child not in seen:
                    seen.add(child)
                    pending.append(child)
        result[key] = sorted(seen)
    return result


def final_status(directory, state, ep):
    version = state.get("current_final", {}).get(ep)
    if not version:
        return None
    final = state.get("finals", {}).get(ep, {}).get(version, {})
    path = directory / (final.get("file") or "")
    return {"version": version, "frames": final.get("frames"),
            "file_verified": path.is_file() and core.sha256(path) == final.get("sha256")}


def doctor(directory, project, state, episode_id, build_plan):
    def inspect(ep):
        if not core.episode_path(directory, ep).exists() and ep in state.get("current_final", {}):
            return {"episode": ep, "final": final_status(directory, state, ep),
                    "items": [], "coverage": "archived_master_only"}
        config, episode = core.load_inputs(directory, ep)
        return diagnose(directory, state, episode, build_plan(directory, config, episode, state))

    if episode_id or (directory / "shots.json").exists():
        return inspect(episode_id)
    episodes = set(state.get("current_final", {})) | {p.stem for p in (directory / "shots").glob("*.json")}
    reports = {}
    for ep in sorted(episodes):
        try:
            reports[ep] = inspect(ep)
        except (Error, OSError) as exc:
            reports[ep] = {"error": str(exc)}
    return {"project_id": project["project_id"], "episodes": reports}


def diagnose(directory, state, episode, plan):
    ep = episode.get("episode_id")
    shots = core.batch_shots(episode)
    impact = downstream(shots)
    rows = []
    for shot, item in zip(shots, plan["items"]):
        key = core.shot_key(shot)
        selected = state["selected"].get(shot["shot_id"], {})
        review = state.get("reviews", {}).get(key, {})
        local = state.get("local_results", {}).get(key)
        op = state["operations"].get(key, {})
        candidate = local or (op if op.get("phase") == "downloaded" else {})
        issues = list(item["reasons"])
        if selected and selected.get("revision") != shot["revision"]:
            issues.append("旧版选用不适用于当前镜头")
        elif selected and not review:
            issues.append("已选用，尚未审片")
            if candidate and candidate.get("sha256") != selected.get("sha256"):
                issues.append("选用与候选文件不一致")
        if candidate and not review:
            try:
                media.local_result(directory, state, shot)
            except (Error, OSError) as exc:
                issues.append(str(exc))
        tracks = {name: {k: r[k] for k in ("tracks", "frames", "sha256", "parent_sha256") if k in r}
                  for name, r in state.get("edit_tracks", {}).get(ep, {}).items() if r["shot"] == key}
        rows.append({"shot": key, "status": item["status"], "selected_revision": selected.get("revision"),
                     "review": review.get("decision"), "candidate_sha256": candidate.get("sha256"),
                     "downstream": impact.get(key, []), "issues": issues, "track_receipts": tracks,
                     "source_reviews": item["source_reviews"], "repair": review.get("repair")})
    return {"episode": ep, "final": final_status(directory, state, ep), "items": rows,
            "storyboard_issues": plan["storyboard_issues"], "ready": plan["ready"]}


def adopt(directory, state, episode, manifest=None, *, dry_run=True):
    """Preflight the full batch. No approvals, charges, or state writes until all records verify."""
    ep = episode.get("episode_id")
    if not ep or ep in state.get("current_final", {}) or state.get("finals", {}).get(ep):
        raise Error("Adoption requires an unlocked named episode")
    shots = {core.shot_key(s): s for s in core.batch_shots(episode)}
    explicit = manifest is not None
    if explicit:
        if (not isinstance(manifest, dict) or manifest.get("project_id") != episode["project_id"]
                or manifest.get("episode_id") != ep or not isinstance(manifest.get("candidates"), dict)):
            raise Error("Adoption manifest needs matching project_id, episode_id and candidates")
        sources = manifest["candidates"]
    else:
        sources = {key: state["selected"][shot["shot_id"]] for key, shot in shots.items()
                   if shot["shot_id"] in state["selected"]}
    pending, skipped = {}, {}
    for key, ref in sources.items():
        if key not in shots or not isinstance(ref, dict):
            raise Error("Expected a candidate in edit_order: " + key)
        shot = shots[key]
        if explicit and ref.get("revision", shot["revision"]) != shot["revision"]:
            raise Error(key + ": manifest revision mismatch")
        if not explicit and ref.get("revision") != shot["revision"]:
            skipped[key] = "different_revision"
            continue
        if not isinstance(ref.get("file"), str) or not ref.get("sha256"):
            raise Error(key + ": missing file or sha256")
        path = (directory / ref["file"]).resolve()
        if not path.is_relative_to(directory.resolve()):
            raise Error(key + ": candidate outside project")
        media.verified(dict(ref, file=str(path)))
        chosen = state["selected"].get(shot["shot_id"], {})
        if chosen.get("revision") == shot["revision"] and chosen.get("sha256") != ref["sha256"]:
            raise Error(key + ": different selection already registered")
        existing = state.get("reviews", {}).get(key) or state.get("local_results", {}).get(key)
        op = state["operations"].get(key)
        if not existing and op and op.get("phase") == "downloaded":
            existing = op
        if existing:
            if existing.get("sha256") != ref["sha256"]:
                raise Error(key + ": conflicting existing take")
            media.verified(existing)
            skipped[key] = "already_registered"
            continue
        if op is not None or key in state.get("video_nodes", {}):
            raise Error(key + ": reconcile original operation or video node first")
        info = media.inspect_media(path, "video", decode=True, count_frames=True)
        if not info["video_frames"] or info["sha256"] != ref["sha256"]:
            raise Error(key + ": missing frames or checksum mismatch")
        info.update(input=media.content_snapshot(directory, shot), playback_review="pending",
                    external_cost="unknown", source="historical", original_file=str(path),
                    adoption_basis="manifest" if explicit else "selection")
        pending[key] = info
    if pending and not dry_run:
        for key, info in pending.items():
            copied = media.immutable_copy(info["file"], directory / "media" / key / "video", "video")
            if copied["sha256"] != info["sha256"]:
                raise Error(key + ": source changed during adoption")
            info.update(file=copied["file"], imported_at=core.timestamp())
            info["visual_audit"] = visual_audit.inspect_candidate(
                directory, info["file"], info["sha256"], shots[key], state=state, episode=ep)
        state.setdefault("local_results", {}).update(pending)
        core.write_state(directory, state)
    return {"episode": ep, "dry_run": dry_run, "candidates": pending, "skipped": skipped}
