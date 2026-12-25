"""Import a local continuous edit as frame-exact, individually reviewable takes."""
from fractions import Fraction
from pathlib import Path
import tempfile

from shortdrama.core import production as media, workflow as core
from shortdrama.media import finecut, mastering

Error = core.WorkflowError


def import_cut(directory, project, state, ep, manifest):
    core.identifier(ep, "episode")
    if ep in state.get("role_workflows", {}):
        raise Error("Use the managed shot-repair and editor handoffs for this episode")
    source = finecut.source_path(directory, manifest.get("file"))
    if manifest.get("episode_id") != ep or manifest.get("sha256") != core.sha256(source):
        raise Error("Local master differs from the named episode or SHA-256")
    fps = media.planning_fps(project)
    info = media.inspect_media(source, "video", decode=True, count_frames=True)
    count = info["video_frames"]
    if not count or not info["audio_codec"] or media.frame_positions(source) != [
            Fraction(i, fps) for i in range(count + 1)]:
        raise Error("Expected a continuous master with sound at the project frame rate")
    cuts = manifest.get("cuts")
    if not isinstance(cuts, list) or not cuts:
        raise Error("Supply ordered cuts")
    shots, order, end = [], [], 0
    for row in cuts:
        if not isinstance(row, dict) or not finecut.frame_range(row.get("source_frames")):
            raise Error("Each cut requires source_frames [first, exclusive end]")
        key = row.get("shot")
        if not isinstance(key, str) or key.count("@") != 1:
            raise Error("Each cut requires a shot@revision")
        name, revision = key.split("@")
        core.identifier(name, "shot")
        core.identifier(revision, "revision")
        if key in state["operations"] or key in state.get("video_nodes", {}):
            raise Error("Use a distinct local revision for " + key)
        start, stop = row["source_frames"]
        if start != end or stop > count:
            raise Error("Cuts must be contiguous, ordered and within the source")
        end = stop
        action = row.get("action")
        if not isinstance(action, str) or not action.strip():
            raise Error("Describe the action in " + key)
        after = [{"shot": order[-1], "kind": "state", "check": action}] if order else []
        shots.append(dict(shot_id=name, revision=revision, narrative_goal=action, action=action,
                          framing=row.get("framing", "沿用连剪原始取景"), camera=row.get("camera", "沿用原片运镜"),
                          image_prompt=row.get("image_prompt", action), video_request={"prompt": action},
                          planned_edit_seconds=(stop-start)/fps, references=[], schedule=dict(assets_ready=True, after=after),
                          source_frames=[start, stop], acceptance=["与已登记连剪逐帧一致，复核实片接点及声音"]))
        order.append(key)
    if end != count:
        raise Error("Cuts do not cover the entire master")
    sheet = dict(schema_version="0.2", project_id=project["project_id"], episode_id=ep,
                 shots=shots, edit_order=order, local_master=mastering.reference(source))
    core.validate_inputs(project, sheet, ep)
    media.plan_shots(sheet)
    for shot in shots:
        media.validate_story_shot(shot)
    path = core.episode_path(directory, ep)
    if path.exists() and core.read_json(path) != sheet:
        raise Error("Existing episode differs; preserve its shot sheet and use a revision")
    hashes = mastering.frame_hashes(source)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        ready = []
        for shot, key in zip(shots, order):
            start, stop = shot["source_frames"]
            existing = state.get("local_results", {}).get(key)
            if existing:
                if existing.get("source") != info["sha256"] or existing["input"] != media.content_snapshot(directory, shot):
                    raise Error("Local revision already used: " + key)
                clip = media.verified(existing)
            else:
                clip = Path(tmp) / (key + ".mp4")
                media.execute([media.tool("ffmpeg"), "-v", "error", "-xerror", "-i", str(source),
                               "-map", "0:V:0", "-map", "0:a:0",
                               "-vf", f"trim=start_frame={start}:end_frame={stop},settb=1/{fps},setpts=N",
                               "-af", f"atrim=start={start/fps:.12f}:end={stop/fps:.12f},asetpts=PTS-STARTPTS",
                               "-r", str(fps), "-fps_mode", "cfr", "-c:v", "libx264", "-qp", "0", "-preset", "ultrafast", "-c:a", "alac", str(clip)])
            if mastering.frame_hashes(clip) != hashes[start:stop]:
                raise Error("Decoded picture mismatch: " + key)
            if not media.inspect_media(clip, "video", decode=True)["audio_codec"]:
                raise Error("Missing audio: " + key)
            ready.append(clip)
        if info["sha256"] != manifest["sha256"] or core.sha256(source) != info["sha256"]:
            raise Error("Master changed during import")
        for shot, clip in zip(shots, ready):
            media.import_media(directory, sheet, state, shot, clip, "video", info["sha256"])
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        media.write_json(path, sheet)
    return sheet
