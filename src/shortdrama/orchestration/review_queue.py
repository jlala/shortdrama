"""Build local shot review and cost reports from the recorded production evidence."""

from collections import Counter
from datetime import datetime
from decimal import Decimal
from pathlib import Path
import tempfile

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.media import shot_edits
from shortdrama.orchestration import recovery, role_flow as roles


def candidates(directory, project, state, episode, plan):
    items = {i["shot"]: i for i in plan["items"]}
    shots = core.batch_shots(episode)
    impact = recovery.downstream(shots)
    ep = episode["episode_id"]
    result = []
    for i, shot in enumerate(shots):
        key = core.shot_key(shot)
        item = items[key]
        if item["status"] != "await_review":
            continue
        base = media.local_result(directory, state, shot)
        upstream = {
            link["shot"]: state.get("reviews", {}).get(link["shot"])
            for link in (shot.get("schedule") or {}).get("after", [])
        }
        affected = impact.get(key, [])
        alternatives = []
        for name, flow in shot_edits.matching_repairs(state, episode, shot, base).items():
            edit = flow["accepted"].get("film-editor", {}).get("details", {})
            entry = {
                "repair": name,
                "kind": flow["change"].get("kind", "dialogue_fix"),
                "frame_range": flow["change"]["frame_range"],
            }
            try:
                stage = roles.cursor(directory, project, state, ep, name)[0]
                entry["stage"] = stage
                if edit and stage in ("quality-reviewer", "dialogue_audit", "creator"):
                    ref = {"file": edit["video"], "sha256": edit["video_sha256"]}
                    media.verified(ref)
                    entry.update(ref)
                    if edit.get("visual_audit"):
                        entry["visual_audit"] = edit["visual_audit"]
            except (core.WorkflowError, OSError) as exc:
                entry.update(stage="needs_check", error=str(exc))
            alternatives.append(entry)
        predecessor = None
        if i:
            prior = core.shot_key(shots[i - 1])
            review = state.get("reviews", {}).get(prior, {})
            if review.get("decision") == "approve":
                predecessor = dict(
                    shot=prior, **{k: review[k] for k in ("file", "sha256", "start_frame", "end_frame")}
                )
        result.append(
            {
                "shot": key,
                "file": base["file"],
                "sha256": base["sha256"],
                "generation_id": base.get("generation_id"),
                "resource_id": base.get("resource_id"),
                "video_frames": base.get("video_frames"),
                "duration_seconds": base.get("duration"),
                "acceptance": shot.get("acceptance"),
                "camera": shot.get("camera"),
                "visual_audit": base.get("visual_audit"),
                "inputs": item["inputs"],
                "references": shot["references"],
                "asset_ids": shot.get("asset_ids", []),
                "schedule": shot.get("schedule"),
                "upstream_reviews": upstream,
                "previous_cut": predecessor,
                "repairs": alternatives,
                "downstream_shots": [k for k in items if k in affected],
            }
        )
    return sorted(result, key=lambda r: -len(r["downstream_shots"]))


def comparison(directory, episode_id, row, name):
    variant = next((r for r in row["repairs"] if r["repair"] == name and r.get("file")), None)
    if not variant:
        raise core.WorkflowError("Choose a repair with an available candidate in the review queue")
    base, edited = media.verified(row), media.verified(variant)
    points = media.frame_positions(base)
    a, b = media.frame_interval(points, *variant["frame_range"])
    start, end = max(float(points[0]), float(a) - 1), min(float(points[-1]), float(b) + 1)
    segments = []
    prior = row["previous_cut"]
    for label, file in (("original", base), ("repair", edited)):
        if prior:
            source = media.verified(prior)
            x, y = media.frame_interval(
                media.frame_positions(source), prior["start_frame"], prior["end_frame"]
            )
            segments.append(("previous", source, max(float(x), float(y) - 1), float(y)))
        segments.append((label, file, start, end))
    folder = directory / "role-work" / episode_id / "comparisons"
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        tmp = Path(tmp)
        # Encode a single continuous audio stream. Joining individually encoded AAC
        # clips can insert encoder priming at the very cut the reviewer is listening to.
        cues, filters, inputs = [], [], []
        command = [media.tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-filter_complex_threads", "1"]
        elapsed_frames = 0
        formats = {}
        for i, (label, path, first, last) in enumerate(segments):
            if path not in formats:
                formats[path] = media.inspect_media(path)
            count = max(1, round((last - first) * 24))
            command.extend(["-ss", str(first), "-i", str(path)])
            title = {"previous": "PREVIOUS CUT", "original": "ORIGINAL", "repair": "REPAIR"}[label]
            filters.append(
                f"[{i}:V:0]trim=duration={last - first},setpts=PTS-STARTPTS,"
                "scale=480:480:force_original_aspect_ratio=decrease,pad=480:480:(ow-iw)/2:(oh-ih)/2,"
                "setsar=1,fps=24,tpad=stop_mode=clone:stop_duration=0.1,"
                f"trim=end_frame={count},drawtext=text='{title}':fontsize=18:fontcolor=white:"
                f"box=1:boxcolor=black@0.65:x=8:y=8[v{i}]"
            )
            sound = (
                f"[{i}:a:0]aresample=48000:first_pts=0,aformat=channel_layouts=stereo,apad"
                if formats[path]["audio_codec"]
                else "anullsrc=r=48000:cl=stereo"
            )
            filters.append(f"{sound},atrim=end_sample={count * 2000},asetpts=PTS-STARTPTS[a{i}]")
            inputs.append(f"[v{i}][a{i}]")
            cues.append(
                {
                    "section": label,
                    "output_start_seconds": elapsed_frames / 24,
                    "source_seconds": [first, last],
                }
            )
            elapsed_frames += count
        filters.append("".join(inputs) + f"concat=n={len(segments)}:v=1:a=1[v][a]")
        out = tmp / "preview.mp4"
        media.execute(
            command
            + [
                "-filter_complex",
                ";".join(filters),
                "-map",
                "[v]",
                "-map",
                "[a]",
                "-c:v",
                "libx264",
                "-pix_fmt",
                "yuv420p",
                "-c:a",
                "aac",
                "-movflags",
                "+faststart",
                str(out),
            ]
        )
        info = media.inspect_media(out, "video", decode=True, count_frames=True)
        if info["video_frames"] != elapsed_frames:
            raise core.WorkflowError("Comparison duration differs from its review sections")
        for ref in [row, variant, *([prior] if prior else [])]:
            media.verified(ref)
        dest = folder / (info["sha256"] + ".mp4")
        out.replace(dest)
    return {"file": str(dest), "sha256": info["sha256"], "sections": cues, "repair": name}


def final_track_usage(state, ep, final):
    """Only a signed timeline for this exact master can attribute final screen time."""
    if not final:
        return None
    master = state.get("master_candidates", {}).get(ep, {}).get(final["sha256"])
    if master:
        ref = master["files"]["timeline.json"]
        document = core.read_json(media.verified(ref))
        if document["video_sha256"] != final["sha256"] or document["episode_id"] != ep:
            raise core.WorkflowError("Wrong master receipt for final track usage")
        timeline = core.read_json(media.verified(document["timeline"]))
        usage = {}
        if "timeline" in timeline:
            for cut in timeline["cuts"]:
                start, end = cut["output_frames"]
                for track in ("video", "audio"):
                    part = cut[track]
                    if part != "silence":
                        key = timeline["sources"][part["source"]]["shot"]
                        usage.setdefault(key, {"video": 0, "audio": 0})[track] += end - start
        else:
            for cut, src in zip(document["cuts"], timeline["sources"]):
                start, end = cut["output_frames"]
                audio = src.get("audio") or src["media"].get("audio_codec")
                usage[cut["shot"]] = {"video": end-start, "audio": end-start if audio else 0}
        return {"fps": document["fps"], "by_shot_frames": usage, "timeline": ref}
    flow = state.get("role_workflows", {}).get(ep, {})
    for rec in reversed(flow.get("history", [])):
        edit = rec.get("details", {})
        if rec.get("role") != "film-editor" or edit.get("video_sha256") != final["sha256"]:
            continue
        ref = next((r for r in rec["references"] if r["file"] == edit.get("timeline")), None)
        if not ref:
            continue
        data = core.read_json(media.verified(ref))
        if (
            data.get("episode_id") != ep
            or data.get("frames") != final.get("frames")
            or not isinstance(data.get("sources"), dict)
            or not data.get("fps")
        ):
            continue
        usage = {}
        for cut in data.get("cuts", []):
            start, end = cut["output_frames"]
            for track in ("video", "audio"):
                part = cut[track]
                if part == "silence":
                    continue
                key = data["sources"][part["source"]]["shot"]
                usage.setdefault(key, {"video": 0, "audio": 0})[track] += end - start
        return {"fps": data["fps"], "by_shot_frames": usage, "timeline": ref}
    return None


def episode_report(directory, state, episode):
    ep = episode["episode_id"]
    keys = {core.shot_key(s) for s in episode["shots"]}
    # Completed prior revisions can also be present only in accepted camera snapshots.
    flow = state.get("role_workflows", {}).get(ep, {})
    for rec in flow.get("history", []):
        if rec.get("role") == "cinematographer":
            sheet = core.read_json(
                media.verified({"file": rec["snapshot"], "sha256": rec["artifact"]["sha256"]})
            )
            keys.update(core.shot_key(s) for s in sheet["shots"])
    collisions = set()
    for path in (directory / "shots").glob("*.json"):
        if path.stem != ep and path.stem.startswith("E") and path.stem[1:].isdigit():
            other = core.read_json(path)
            collisions.update(keys.intersection(core.shot_key(s) for s in other.get("shots", [])))
    accounts = {}
    ambiguous = []
    from shortdrama.platform.canvas_ledger import charges

    for key, op in sorted(charges(state), key=lambda pair: pair[0]):
        owner = op.get("episode_id") or state.get("video_nodes", {}).get(key, {}).get("episode_id")
        if (owner and owner != ep) or (not owner and key not in keys):
            continue
        if not owner and key in collisions:
            ambiguous.append(key)
            continue
        ledger = accounts.setdefault(
            op.get("generator", "dreamina"),
            {"settled": Decimal(0), "reserved": Decimal(0), "pending": [], "runs": []},
        )
        if op.get("actual_credits") is not None:
            ledger["settled"] += core.credits(op["actual_credits"])
        elif op.get("reserved_credits") is not None:
            ledger["reserved"] += core.credits(op["reserved_credits"])
            ledger["pending"].append(key)
        elif op.get("phase") not in ("saving", "saved", "quoted"):
            ledger["pending"].append(key)
        ledger["runs"].append(
            {
                "shot": key,
                "phase": op.get("phase"),
                "net": op.get("actual_credits"),
                "review": state.get("reviews", {}).get(key, {}).get("decision"),
            }
        )
    final = state.get("finals", {}).get(ep, {}).get(state.get("current_final", {}).get(ep), {})
    if final:
        media.verified(final)
    seconds = final.get("seconds")
    for account in accounts.values():
        account["credits_per_final_minute"] = (
            str(round(account["settled"] * 60 / Decimal(str(seconds)), 2))
            if seconds and not account["pending"] and not ambiguous
            else None
        )
        account.update(settled=str(account["settled"]), reserved=str(account["reserved"]))
    stops = [
        r
        for order in [flow, *state.get("dialogue_repairs", {}).get(ep, {}).values()]
        for r in order.get("production_stops", [])
    ]
    reviews = {k: r for k, r in state.get("reviews", {}).items() if k in keys}
    adopted = []
    for shot in core.batch_shots(episode):
        r = reviews.get(core.shot_key(shot), {})
        if r.get("decision") == "approve":
            x, y = media.frame_interval(
                media.frame_positions(media.verified(r)), r["start_frame"], r["end_frame"]
            )
            op = state["operations"].get(r["shot"], {})
            local = state.get("local_results", {}).get(r["shot"], {})
            available = op.get("downloaded_at") or local.get("base_take", local).get("imported_at")
            elapsed = None
            if available and r.get("at"):
                elapsed = (
                    datetime.fromisoformat(r["at"]) - datetime.fromisoformat(available)
                ).total_seconds()
                if elapsed < 0:
                    elapsed = None
            adopted.append(
                {
                    "shot": r["shot"],
                    "accepted_seconds": round(float(y - x), 4),
                    "arrival_to_review_seconds": elapsed,
                }
            )
    reworks = [
        {"shot": key, "reason": r.get("note")} for key, r in reviews.items() if r["decision"] == "revise"
    ]
    repairs = [
        {
            "repair": name,
            "kind": order["change"].get("kind", "dialogue_fix"),
            "shot": shot_edits.bound_shot(state, ep, order),
            "brief": order["brief"],
            "selection": order.get("shot_selection"),
        }
        for name, order in state.get("dialogue_repairs", {}).get(ep, {}).items()
    ]
    return {
        "episode": ep,
        "accounts": accounts,
        "final_track_usage": final_track_usage(state, ep, final),
        "unattributed_runs": ambiguous,
        "reworks": reworks,
        "repairs": repairs,
        "review_decisions": dict(Counter(r["decision"] for r in reviews.values())),
        "accepted_ranges": adopted,
        "final_seconds": seconds,
        "stops": len(stops),
        "manual_minutes_logged": sum(
            r["manual_minutes"] for r in stops if r.get("manual_minutes") is not None
        ),
        "stops_without_minutes": sum(r.get("manual_minutes") is None for r in stops),
    }
