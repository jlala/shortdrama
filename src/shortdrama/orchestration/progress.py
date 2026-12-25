"""Generate a read-only episode summary and revision index from actual ledger entries."""
from collections import Counter
from pathlib import Path

from shortdrama.core import workflow as core
from shortdrama.orchestration import policy, scheduling


def counts(plan):
    statuses = Counter(item["status"] for item in plan["items"])
    return {"total": len(plan["items"]), "approved": statuses["approved"], "statuses": dict(statuses),
            "production_policy": plan["production_policy"]}


def revisions(state, ep, sheet, items):
    keys = {core.shot_key(s) for s in sheet.get("shots", [])}
    ids = {s["shot_id"] for s in sheet.get("shots", [])}
    nodes = state.get("video_nodes", {})
    local = state.get("local_results", {})
    reviews = state.get("reviews", {})
    ops = state["operations"]
    for key in set(nodes) | set(ops) | set(local) | set(reviews):
        owner = ops.get(key, {}).get("episode_id") or nodes.get(key, {}).get("episode_id")
        if owner == ep or (not owner and key.partition("@")[0] in ids):
            keys.add(key)
    for name in ids:
        chosen = state["selected"].get(name, {})
        if chosen.get("revision"):
            keys.add(name + "@" + chosen["revision"])
    tracks = state.get("edit_tracks", {}).get(ep, {})
    result = []
    for key in sorted(keys):
        name, _, revision = key.partition("@")
        review = reviews.get(key, {})
        selected = state["selected"].get(name, {})
        chosen = selected if selected.get("revision") == revision else {}
        sources = []
        for label, ref in (("download", ops.get(key)), ("local", local.get(key)),
                           ("selection", chosen), ("review", review)):
            if ref and ref.get("file"):
                sources.append({"origin": label, "file": ref["file"], "sha256": ref.get("sha256")})
        original = local.get(key, {}).get("base_take")
        if original and original.get("file"):
            sources.append({"origin": "before_repair", "file": original["file"], "sha256": original.get("sha256")})
        result.append({"shot": key, "in_edit_order": key in items, "selected": bool(chosen),
                       "status": items.get(key, {}).get("status"), "decision": review.get("decision"),
                       "phase": ops.get(key, {}).get("phase"), "node_id": nodes.get(key, {}).get("node_id"),
                       "sources": sources, "repair": review.get("repair"),
                       "tracks": [k for k, r in tracks.items() if r.get("shot") == key]})
    return result


def summary_sheet(directory, project, ep, named):
    """Legacy id-only sheets can be indexed, never submitted or accepted as current work."""
    raw = core.read_json(core.episode_path(directory, ep if named else None))
    shots = raw.get("shots")
    if (raw.get("episode_id") == ep and raw.get("project_id") == project["project_id"]
            and isinstance(shots, list) and shots and all(
                isinstance(s, dict) and "shot_id" not in s and "revision" not in s
                and isinstance(s.get("id"), str) and s["id"].count("@") == 1 for s in shots)):
        keys = [s["id"] for s in shots]
        for key in keys:
            for value in key.split("@"):
                core.identifier(value, "legacy shot")
        if len(set(keys)) != len(keys) or set(keys) != set(raw.get("edit_order", [])):
            raise core.WorkflowError("Ambiguous legacy shot order")
        return dict(raw, shots=[dict(shot_id=k.split("@")[0], revision=k.split("@")[1]) for k in keys]), True
    return core.validate_inputs(project, raw, ep if named else None)[1], False


def summary(directory, project, state, episode_id, final_status):
    named = {p.stem for p in (directory / "shots").glob("*.json")}
    episodes = named | set(state.get("role_workflows", {})) | set(state.get("finals", {}))
    root = directory / "shots.json"
    standard = core.read_json(root) if root.is_file() else {}
    root_id = standard.get("episode_id")
    if root_id:
        episodes.add(root_id)
    if episode_id:
        core.identifier(episode_id, "episode")
        if episode_id not in episodes:
            raise core.WorkflowError("Unknown episode: " + episode_id)
        episodes = {episode_id}
    result = {"project_id": project["project_id"], "episodes": {}, "errors": []}
    for ep in sorted(episodes):
        flow = state.get("role_workflows", {}).get(ep, {})
        version = state.get("current_final", {}).get(ep)
        row = {"current_final": version, "finals": [], "issues": [], "roles": list(flow.get("accepted", {})),
               "shots": [], "progress": None}
        result["episodes"][ep] = row
        try:
            for v, final in state.get("finals", {}).get(ep, {}).items():
                row["finals"].append({"version": v, "current": v == version, "frames": final.get("frames"),
                                      "file": final["file"], "sha256": final["sha256"]})
            row["final"] = final_status(directory, state, ep)
            if row["final"] and not row["final"]["verified"]:
                row["issues"].append("锁版文件或附件校验失败")
                result["errors"].append({"episode": ep, "error": row["issues"][-1]})
            if row["final"] and row["final"]["handoff"]["status"] == "needs_check":
                row["issues"].append("跨集交接证据待核")
            sheet = {"episode_id": ep}
            items = {}
            if ep in named or ep == root_id:
                sheet, legacy = summary_sheet(directory, project, ep, ep in named)
                if legacy:
                    row["issues"].append("旧版合并镜号，仅展示索引。排拍前需转换分镜并复核。")
                    items = {k: {"status": "legacy"} for k in sheet["edit_order"]}
                    row["ready"] = []
                else:
                    plan = scheduling.build_plan(directory, project, sheet, state)
                    items = {item["shot"]: item for item in plan["items"]}
                    row["progress"] = counts(plan)
                    for key, item in items.items():
                        if item["reasons"]:
                            row["issues"].append(key + " · " + " / ".join(item["reasons"]))
                    row["ready"] = plan["ready"]
            row["master_candidates"] = [item["details"] for item in
                                        state.get("master_candidates", {}).get(ep, {}).values()]
            row["production_policy"] = policy.resolve(state, sheet)
            row["role_versions"] = [
                {"role": r.get("role"), "id": r.get("id"), "snapshot": r.get("snapshot"),
                 "sha256": r.get("artifact", {}).get("sha256"),
                 "accepted": bool(r.get("id") and flow.get("accepted", {}).get(r["role"], {}).get("id") == r["id"])}
                for r in flow.get("history", [])
            ]
            row["shots"] = revisions(state, ep, sheet, items)
            row["repairs"] = sorted(state.get("dialogue_repairs", {}).get(ep, {}))
            row["art_versions"] = flow.get("accepted", {}).get("art-director", {}).get("details", {}).get("asset_ids", [])
        except (core.WorkflowError, KeyError, OSError, ValueError) as exc:
            row["issues"].append(str(exc))
            result["errors"].append({"episode": ep, "error": str(exc)})
    return result


def markdown(report):
    lines = ["# " + report["project_id"] + " · 制作进度", ""]
    for ep, row in report["episodes"].items():
        rules = row.get("production_policy", {})
        lines.extend(["## " + ep, "", "制作规范 v{} · {}".format(rules.get("version", "?"), rules.get("visual", "?"))])
        if row.get("final"):
            final = row["final"]
            lines.append("当前锁版 {} · {} 帧 · {}".format(final["version"], final["frames"],
                                                        "文件已核验" if final["verified"] else "需复核"))
        progress = row["progress"]
        if progress:
            lines.append("已审通过 {approved}/{total} 镜".format(**progress))
            if row.get("ready"):
                lines.append("已就绪 " + "、".join(row["ready"]))
        elif row["current_final"]:
            lines.append("历史成片，无当前镜头统计")
        else:
            lines.append("已签收岗位 " + ("、".join(row["roles"]) or "暂无"))
        lines.extend("- " + reason for reason in row["issues"])
        if row["shots"]:
            lines.extend(["", "| 镜头版本 | 剪辑状态 | 选用 | 历史审片 |", "|---|---|---|---|"])
            for shot in row["shots"]:
                lines.append("| {} | {} | {} | {} |".format(shot["shot"], shot["status"] or "未在剪",
                                                            "是" if shot["selected"] else "否", shot["decision"] or "—"))
        for final in row["finals"]:
            lines.append("\n- [{}](<{}>)".format(final["version"], Path(final["file"]).as_posix()))
        lines.append("")
    return "\n".join(lines)
