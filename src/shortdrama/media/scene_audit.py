"""Check a take against approved empty plates, never against its predecessor alone."""
import hashlib
import json
from pathlib import Path
import subprocess
import tempfile

from shortdrama.core import production as media
from shortdrama.core import workflow as core

Error = core.WorkflowError
SIZE = 160


def references(directory, state, episode, shot):
    """Resolve only versioned environment files from the accepted artwork and its receipt."""
    from shortdrama.orchestration import episode_handoff

    ids = shot.get("asset_ids", [])
    flow = state.get("role_workflows", {}).get(episode, {})
    config = shot.get("visual_audit", {})
    if not isinstance(config, dict):
        raise Error("visual_audit must be an object")
    selected = config.get("scene_id")
    if "art-director" not in flow.get("accepted", {}):
        if flow and ids:
            raise Error("Cannot verify scene without the accepted art manifest")
        local = config.get("scene")
        if local is not None:
            if not isinstance(local, dict) or not all(isinstance(local.get(k), str) and local[k].strip()
                                                      for k in ("file", "sha256", "id")):
                raise Error("visual_audit.scene requires id, file and sha256")
            if selected and selected != local["id"]:
                raise Error("scene_id conflicts with local plate")
            ref = dict(local, file=str((directory / local["file"]).resolve()))
            media.verified(ref)
            return [ref]
        if selected:
            raise Error("Missing approved scene: " + str(selected))
        return []
    if config.get("scene"):
        raise Error("Use scene_id from the approved art manifest")
    if not ids and not selected:
        return []
    assets, cloud = episode_handoff.approved_assets(directory, core.read_json(directory / "project.json"), flow)
    by_id = {a["id"]: a for a in assets}
    if flow.get("asset_sync", {}).get("status") in ("pending", "failed"):
        raise Error("Scene receipt is not verified")
    result = []
    for aid in ids:
        if aid not in by_id:
            raise Error("Missing approved asset: " + str(aid))
        if by_id[aid]["kind"] != "environment" or (selected and selected != aid):
            continue
        ref = dict(by_id[aid]["files"][0], id=aid)
        media.verified(ref)
        if cloud:
            source = cloud["assets"][aid][0]
            if (source["sha256"] != ref["sha256"]
                    or source["readback"]["selected_resource_id"] != source["resource_id"]
                    or source["readback"]["configured_resource_id"] != source["resource_id"]):
                raise Error("Scene version differs from the canvas receipt: " + aid)
            ref["resource_id"] = source["resource_id"]
        result.append(ref)
    if selected and not result:
        raise Error("scene_id must identify a declared environment")
    return result


def edges(frame):
    """Signed gradient landmarks. Retain at most one per orientation per small cell."""
    points = {}
    for y in range(2, SIZE-2, 2):
        for x in range(2, SIZE-2, 2):
            p = y*SIZE+x
            dx = frame[p+1]-frame[p-1]
            dy = frame[p+SIZE]-frame[p-SIZE]
            value, axis = (dx, 0) if abs(dx) > abs(dy) else (dy, 2)
            if abs(value) > 22:
                key = (x//4, y//4, axis + int(value > 0))
                if key not in points or abs(value) > points[key]:
                    points[key] = abs(value)
    return set(points)


def compare(plate, frame):
    """Same-view edge coverage with a small tolerance. A low score is not proof of a wrong scene."""
    if len(plate) < 20:
        return None
    hits = sum(any((x+dx, y+dy, axis) in frame for dx in (-1, 0, 1) for dy in (-1, 0, 1))
               for x, y, axis in plate)
    return round(hits/len(plate), 4)


def gray(path):
    cmd = [media.tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-i", str(path),
           "-map", "0:V:0", "-vf", f"scale={SIZE}:{SIZE}:flags=area", "-frames:v", "1",
           "-pix_fmt", "gray", "-f", "rawvideo", "-"]
    result = subprocess.run(cmd, capture_output=True, timeout=30)
    if result.returncode or len(result.stdout) != SIZE*SIZE:
        raise Error("Cannot decode visual reference: " + str(path))
    return result.stdout


def evidence(directory, sources, labels):
    """Cache the comparison board by image content, independent of temporary file paths."""
    for src in sources:
        media.verified(src)
    spec = [1, [s["sha256"] for s in sources], labels]
    key = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    folder = directory / "role-work" / "visual-audit"
    folder.mkdir(parents=True, exist_ok=True)
    record = folder / (key + ".scene.json")
    if record.is_file():
        cached = core.read_json(record)
        board = cached["board"]
        if Path(board["file"]).is_file() and core.sha256(Path(board["file"])) == board["sha256"]:
            return cached
    paths = [Path(s["file"]) for s in sources]
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        output = Path(tmp) / "board.png"
        media.review_grid(paths, min(4, len(paths)), output)
        board = folder / (key + ".png")
        output.replace(board)
    result = {"board": {"file": str(board), "sha256": core.sha256(board)}, "labels": labels}
    media.write_json(record, result)
    return result


def compare_images(directory, plates, images, *, occlusion=None):
    """Images are exact frame stills in playback order, labeled with frame indices or endpoint names."""
    labels = [p["id"] for p in plates] + list(images)
    report = evidence(directory, plates + list(images.values()), labels)
    def visible(path):
        points = edges(gray(path))
        if not occlusion:
            return points
        left, top, width, height = occlusion
        return {(x, y, axis) for x, y, axis in points
                if not (left <= (4*x+2)/SIZE <= left+width and top <= (4*y+2)/SIZE <= top+height)}

    landmarks = [visible(p["file"]) for p in plates]
    scores, reverse, uncertain = {}, {}, []
    for name, image in images.items():
        points = visible(image["file"])
        scores[name] = [compare(p, points) for p in landmarks]
        reverse[name] = [compare(points, p) for p in landmarks]
        # A dense foreground may cover a landmark or mimic a completely different plate.
        # Require support in both directions from the same view. Never auto-approve.
        if not any(a is not None and a >= .80 and b is not None and b >= .40
                   for a, b in zip(scores[name], reverse[name])):
            uncertain.append(name)
    return dict(report, plates=plates, occlusion=occlusion, coverage=scores, reverse_coverage=reverse, uncertain=uncertain,
                image_hashes={name: image["sha256"] for name, image in images.items()})


def inspect_range(directory, video, checksum, plates, start, end, extra=(), *, occlusion=None):
    """Sample the retained interval, including the exact end-1 frame used for the handoff."""
    if type(start) is not int or type(end) is not int or not 0 <= start < end:
        raise Error("Invalid scene comparison frame range")
    indices = sorted({start, (start+end-1)//2, end-1, *extra})
    folder = directory / "role-work" / "visual-audit"
    folder.mkdir(parents=True, exist_ok=True)
    key = hashlib.sha256(json.dumps([3, checksum, plates, indices, occlusion], sort_keys=True).encode()).hexdigest()
    target = folder / (key + ".range.json")
    for plate in plates:
        media.verified(plate)
    if target.is_file():
        cached = core.read_json(target)
        board = cached["board"]
        if Path(board["file"]).is_file() and core.sha256(Path(board["file"])) == board["sha256"]:
            return cached
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        select = "+".join(r"eq(n\,{})".format(i) for i in indices)
        media.execute([media.tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-i", str(video),
                       "-map", "0:V:0", "-vf", "select="+select, "-fps_mode", "passthrough",
                       "-frames:v", str(len(indices)), str(Path(tmp)/"%d.png")])
        images = {}
        for n, i in enumerate(indices, 1):
            f = Path(tmp)/f"{n}.png"
            if not f.is_file():
                raise Error("Missing evidence frame " + str(i))
            images[f"f{i}"] = {"file": str(f), "sha256": core.sha256(f)}
        report = compare_images(directory, plates, images, occlusion=occlusion) if plates else evidence(
            directory, list(images.values()), list(images))
        report.update(video_sha256=checksum, frame_range=[start, end])
        if core.sha256(Path(video)) != checksum:
            raise Error("Video changed while checking the scene")
        media.write_json(target, report)
        return report
