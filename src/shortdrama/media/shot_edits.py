"""Local, frame-scoped picture verification and shot-level repair provenance."""

from shortdrama.core import production as media
from shortdrama.core import workflow as core


def frame_hashes(path):
    output = media.execute(
        [
            media.tool("ffmpeg"),
            "-v",
            "error",
            "-xerror",
            "-nostdin",
            "-i",
            str(path),
            "-map",
            "0:V:0",
            "-vsync",
            "0",
            "-c:v",
            "rawvideo",
            "-f",
            "framehash",
            "-hash",
            "sha256",
            "-",
        ]
    )
    return [
        line.rsplit(",", 1)[-1].strip() for line in output.splitlines() if line and not line.startswith("#")
    ]


def verify_picture(change, candidate):
    base = media.verified(change["base"])
    if candidate == base or candidate.suffix.lower() != ".mp4":
        raise core.WorkflowError("Supply a separate edited MP4 candidate")
    info = media.inspect_export(candidate, expected_frames=change["base"]["frames"])
    if not info["passed_checks"] or media.frame_positions(base) != media.frame_positions(candidate):
        raise core.WorkflowError("Picture repair changed frame count or presentation timing")
    fields = (
        "stream=index,codec_type,width,height,pix_fmt,sample_aspect_ratio,color_range,color_space,"
        "color_transfer,color_primaries:stream_side_data=rotation"
    )
    streams = [media.probe_json(p, "-show_entries", fields)["streams"] for p in (base, candidate)]
    if streams[0] != streams[1]:
        raise core.WorkflowError("Picture repair changed stream layout or display format")
    primary = media.probe_json(base, "-select_streams", "V:0", "-show_entries", "stream=index")["streams"][0][
        "index"
    ]
    for stream in streams[0]:
        if stream["index"] != primary:
            selector = str(stream["index"])
            if media.packet_track(base, "stream", selector) != media.packet_track(
                candidate, "stream", selector
            ):
                raise core.WorkflowError("Picture repair changed an unrelated track or its timestamps")
    start, end = change["frame_range"]
    before, after = frame_hashes(base), frame_hashes(candidate)
    if (
        len(before) != change["base"]["frames"]
        or len(after) != len(before)
        or before[:start] != after[:start]
        or before[end:] != after[end:]
    ):
        raise core.WorkflowError("Decoded picture changed outside the approved frame range")
    if before[start:end] == after[start:end]:
        raise core.WorkflowError("No picture change inside the requested range")
    media.verified(change["base"])
    return {
        "video": str(candidate),
        "video_sha256": info["sha256"],
        "frames": info["video_frames"],
        "seconds": info["duration"],
        "base_video_sha256": change["base"]["sha256"],
        "frame_range": [start, end],
        "preserved_audio": True,
        "preserved_outside_picture": True,
    }


def matching_repairs(state, episode, shot, base):
    """Old orders have only a base file/hash. Require an unambiguous matching take."""
    ep, key = episode["episode_id"], core.shot_key(shot)
    matches = set()
    for item in episode["shots"]:
        other = core.shot_key(item)
        for group in ("operations", "local_results"):
            if state.get(group, {}).get(other, {}).get("sha256") == base["sha256"]:
                matches.add(other)
    found = {}
    for name, flow in state.get("dialogue_repairs", {}).get(ep, {}).items():
        change = flow["change"]
        if change["base"]["sha256"] != base["sha256"] or change.get("shot", key) != key:
            continue
        if not change.get("shot") and matches != {key}:
            continue
        found[name] = flow
    return found


def bound_shot(state, ep, flow):
    change = flow["change"]
    if change.get("shot"):
        return change["shot"]
    # Older orders may have been opened with --base-file before explicit shot binding.
    checksum = change["base"]["sha256"]
    if any(f.get("sha256") == checksum for f in state.get("finals", {}).get(ep, {}).values()):
        return None
    for group in ("local_results", "operations"):
        for key, rec in state.get(group, {}).items():
            if rec.get("sha256") == checksum or rec.get("base_take", {}).get("sha256") == checksum:
                return key
    return None
