"""Continuous shot groups: shared stage-baseline snapshots and cross-shot checks."""
import hashlib
import json
import math
import re
from pathlib import Path

POSITION_TOLERANCE_M = 0.05
PROP_TOLERANCE_M = 0.05
YAW_TOLERANCE_DEG = 10.0


def _core():
    from shortdrama.core import workflow
    return workflow


def _error(message):
    return _core().WorkflowError(message)


def _number(value, where):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        raise _error(where + " must be a finite number")
    return float(value)


def _point(value, where):
    if not isinstance(value, list) or len(value) != 3:
        raise _error(where + " must be a list of three numbers")
    return [_number(v, where) for v in value]


def _relative_file(directory, name, where):
    if not isinstance(name, str) or not name.strip():
        raise _error(where + " must be a non-empty project-relative path")
    relative = Path(name)
    if relative.is_absolute():
        raise _error(where + " must be relative to the project")
    root = directory.resolve()
    path = (root / relative).resolve()
    if path != root and root not in path.parents:
        raise _error(where + " points outside the project")
    return path


def _read_json(directory, name, where):
    path = _relative_file(directory, name, where)
    if not path.is_file():
        raise _error(where + " not found: " + name)
    try:
        raw = path.read_bytes()
        return json.loads(raw.decode("utf-8")), hashlib.sha256(raw).hexdigest()
    except (OSError, ValueError) as exc:
        raise _error(where + " is not valid JSON: " + str(exc)) from None


def _state(value, where):
    if not isinstance(value, dict):
        raise _error(where + " must be an object")
    characters = value.get("characters")
    if not isinstance(characters, dict):
        raise _error(where + ".characters must be an object")
    parsed_characters = {}
    for cid, row in characters.items():
        item = where + ".characters." + str(cid)
        if not isinstance(cid, str) or not cid.strip() or not isinstance(row, dict):
            raise _error(item + " must be a named object with x, y and yaw_deg")
        entry = {"x": _number(row.get("x"), item + ".x"), "y": _number(row.get("y"), item + ".y"),
                 "yaw_deg": _number(row.get("yaw_deg"), item + ".yaw_deg")}
        if "z" in row:
            entry["z"] = _number(row["z"], item + ".z")
        parsed_characters[cid] = entry
    props = value.get("props", {})
    if not isinstance(props, dict):
        raise _error(where + ".props must be an object")
    parsed_props = {}
    for pid, row in props.items():
        item = where + ".props." + str(pid)
        if not isinstance(pid, str) or not pid.strip() or not isinstance(row, dict):
            raise _error(item + " must be a named object with holder and x, y, z")
        holder = row.get("holder")
        if not isinstance(holder, str) or not holder.strip():
            raise _error(item + ".holder must be a non-empty string")
        parsed_props[pid] = {"holder": holder, "x": _number(row.get("x"), item + ".x"),
                             "y": _number(row.get("y"), item + ".y"), "z": _number(row.get("z"), item + ".z")}
    camera = value.get("camera")
    if not isinstance(camera, dict):
        raise _error(where + ".camera must be an object")
    lens = _number(camera.get("lens_mm"), where + ".camera.lens_mm")
    if lens <= 0:
        raise _error(where + ".camera.lens_mm must be positive")
    return {"characters": parsed_characters, "props": parsed_props,
            "camera": {"position": _point(camera.get("position"), where + ".camera.position"),
                       "target": _point(camera.get("target"), where + ".camera.target"), "lens_mm": lens}}


def read_snapshot(directory, episode, shot, group, scene_hashes=None):
    """Load and validate the stage-baseline snapshot of one group shot."""
    core = _core()
    key = core.shot_key(shot)
    name = shot["schedule"].get("stage_snapshot")
    if not isinstance(name, str) or not name.strip():
        raise _error(key + ": continuous group shot requires schedule.stage_snapshot")
    data, checksum = _read_json(directory, name, key + ": stage snapshot")
    where = key + ": stage snapshot"
    if not isinstance(data, dict) or data.get("schema_version") != "1":
        raise _error(where + " requires schema_version 1")
    if data.get("group") != group:
        raise _error(where + ": group differs from schedule.group")
    if data.get("shot") != key:
        raise _error(where + ": shot differs from " + key)
    for field in ("stage", "wardrobe", "time_of_day"):
        if not isinstance(data.get(field), str) or not data[field].strip():
            raise _error(where + " requires a non-empty " + field)
    plate = data.get("empty_plate")
    if not isinstance(plate, dict):
        raise _error(where + ".empty_plate must be an object")
    for field in ("asset", "file", "sha256"):
        if not isinstance(plate.get(field), str) or not plate[field].strip():
            raise _error(where + ".empty_plate requires " + field)
    if not re.fullmatch(r"[0-9a-f]{64}", plate["sha256"]):
        raise _error(where + ".empty_plate.sha256 must be lowercase hex")
    plate_path = _relative_file(directory, plate["file"], where + ".empty_plate.file")
    if not plate_path.is_file():
        raise _error(where + ".empty_plate.file not found: " + plate["file"])
    if core.sha256(plate_path) != plate["sha256"]:
        raise _error(where + ": empty plate file differs from its sha256")
    scene = data.get("source_scene")
    if "source_scene" in data:
        if not isinstance(scene, dict):
            raise _error(where + ": invalid source_scene")
        source = _relative_file(directory, scene.get("file"), where + ".source_scene.file")
        if not source.is_file():
            raise _error(where + ": missing source scene")
        cache = scene_hashes if scene_hashes is not None else {}
        if source not in cache:
            cache[source] = core.sha256(source)
        if cache[source] != scene.get("sha256"):
            raise _error(where + ": changed source scene")
    return {"sha256": checksum, "source_scene": scene, "stage": data["stage"], "wardrobe": data["wardrobe"], "time_of_day": data["time_of_day"],
            "empty_plate": {"asset": plate["asset"], "file": plate["file"], "sha256": plate["sha256"]},
            "start": _state(data.get("start"), where + ".start"), "end": _state(data.get("end"), where + ".end")}


def _distance(left, right, use_z=False):
    values = [left["x"] - right["x"], left["y"] - right["y"]]
    if use_z:
        values.append(left.get("z", 0.0) - right.get("z", 0.0))
    return math.sqrt(sum(v * v for v in values))


def _angle_gap(left, right):
    gap = abs((left - right) % 360.0)
    return min(gap, 360.0 - gap)


def _axis_check(group, prev_key, key, characters, previous_camera, camera):
    if len(characters) < 2:
        return
    ids = sorted(characters)
    pair = max(((a, b) for i, a in enumerate(ids) for b in ids[i + 1:]),
               key=lambda item: (characters[item[0]]["x"] - characters[item[1]]["x"]) ** 2
               + (characters[item[0]]["y"] - characters[item[1]]["y"]) ** 2)
    a, b = characters[pair[0]], characters[pair[1]]
    dx, dy = b["x"] - a["x"], b["y"] - a["y"]
    if math.hypot(dx, dy) < 1e-6:
        return

    def side(point):
        return dx * (point[1] - a["y"]) - dy * (point[0] - a["x"])

    first = side(previous_camera["position"])
    second = side(camera["position"])
    if abs(first) < 1e-6 or abs(second) < 1e-6:
        raise _error("Continuity group {}: {} camera lies on the {} action axis".format(group, key, prev_key))
    if (first > 0) != (second > 0):
        raise _error("Continuity group {}: {} camera crossed the 180-degree axis from {}".format(group, key, prev_key))
    center_x = sum(c["x"] for c in characters.values()) / len(characters)
    center_y = sum(c["y"] for c in characters.values()) / len(characters)
    for camera_row in (previous_camera, camera):
        view_x = camera_row["target"][0] - camera_row["position"][0]
        view_y = camera_row["target"][1] - camera_row["position"][1]
        to_x = center_x - camera_row["position"][0]
        to_y = center_y - camera_row["position"][1]
        if view_x * to_x + view_y * to_y <= 0:
            raise _error("Continuity group {}: {} camera does not face the characters".format(group, key))


def compare_state(group, prev_key, prev_label, previous, key, label, current):
    where = "Continuity group {}: {} {} -> {} {}".format(group, prev_key, prev_label, key, label)
    if set(previous["characters"]) != set(current["characters"]):
        raise _error(where + ": on-screen characters differ")
    for cid in sorted(current["characters"]):
        left, right = previous["characters"][cid], current["characters"][cid]
        gap = _distance(left, right, "z" in left and "z" in right)
        if gap > POSITION_TOLERANCE_M:
            raise _error(where + ": character {} moved {:.3f} m (tolerance {:.2f} m)".format(
                cid, gap, POSITION_TOLERANCE_M))
        turn = _angle_gap(left["yaw_deg"], right["yaw_deg"])
        if turn > YAW_TOLERANCE_DEG:
            raise _error(where + ": character {} turned {:.1f} degrees (tolerance {:.0f})".format(
                cid, turn, YAW_TOLERANCE_DEG))
    if set(previous["props"]) != set(current["props"]):
        raise _error(where + ": props differ")
    for pid in sorted(current["props"]):
        left, right = previous["props"][pid], current["props"][pid]
        if left["holder"] != right["holder"]:
            raise _error(where + ": prop {} changed holder from {} to {}".format(pid, left["holder"], right["holder"]))
        gap = _distance(left, right, True)
        if gap > PROP_TOLERANCE_M:
            raise _error(where + ": prop {} moved {:.3f} m (tolerance {:.2f} m)".format(
                pid, gap, PROP_TOLERANCE_M))
    _axis_check(group, prev_key, key, current["characters"], previous["camera"], current["camera"])


def validate_groups(directory, episode, *, hashes=None):
    """Gate: verify group dependency chains and shared stage-baseline snapshots."""
    core = _core()
    directory = Path(directory)
    members = {}
    for shot in core.batch_shots(episode):
        setup = shot.get("schedule")
        if setup is None:
            continue
        if not isinstance(setup, dict):
            raise _error(core.shot_key(shot) + ": schedule must be an object")
        group = setup.get("group")
        if group is None:
            continue
        if not isinstance(group, str) or not group.strip():
            raise _error(core.shot_key(shot) + ": schedule.group must be a non-empty string")
        members.setdefault(group, []).append(shot)
    result = {}
    scene_hashes = {}
    for group, shots in members.items():
        rows = []
        for shot in shots:
            key = core.shot_key(shot)
            setup = shot["schedule"]
            if not isinstance(setup.get("after"), list):
                raise _error(key + ": schedule.after must be a list")
            rows.append((shot, key, setup, read_snapshot(directory, episode, shot, group, scene_hashes)))
        for index in range(1, len(rows)):
            _, prev_key, _, previous = rows[index - 1]
            shot, key, setup, snapshot = rows[index]
            links = [link for link in setup["after"] if isinstance(link, dict) and link.get("shot") == prev_key]
            if not links:
                raise _error("Continuity group {}: {} must declare schedule.after to previous group shot {}".format(
                    group, key, prev_key))
            if any(link.get("kind") not in ("frame", "state") or not isinstance(link.get("check"), str)
                   or not link["check"].strip() for link in links):
                raise _error("Continuity group {}: {} dependency on {} requires kind frame or state and check".format(
                    group, key, prev_key))
            for field in ("stage", "wardrobe", "time_of_day", "source_scene"):
                if previous[field] != snapshot[field]:
                    raise _error("Continuity group {}: {} {} differs from {} ({!r} vs {!r})".format(
                        group, key, field, prev_key, snapshot[field], previous[field]))
            if previous["empty_plate"] != snapshot["empty_plate"]:
                raise _error("Continuity group {}: {} empty_plate differs from {}".format(group, key, prev_key))
            compare_state(group, prev_key, "end", previous["end"], key, "start", snapshot["start"])
        result[group] = [key for _, key, _, _ in rows]
        if hashes is not None:
            hashes.update({key: snapshot["sha256"] for _, key, _, snapshot in rows})
    return result


def requires_recheck(shot):
    """Recheck version-dependent evidence across the quote/submit boundary."""
    setup = shot.get("schedule") or {}
    spec = shot.get("previs")
    links = setup.get("after")
    return bool(setup.get("group") or (isinstance(spec, dict) and "entrance" in spec)
                or (isinstance(links, list) and any(isinstance(link, dict) and link.get("cut") for link in links)))


def inspect_groups(directory, episode):
    """Isolate independent groups, retaining strict validation for each complete chain."""
    core = _core()
    groups, issues, hashes = {}, {}, {}
    for shot in core.batch_shots(episode):
        setup = shot.get("schedule")
        if not isinstance(setup, dict) or "group" not in setup:
            continue
        group = setup["group"]
        if not isinstance(group, str) or not group.strip():
            issues[core.shot_key(shot)] = "schedule.group must be a non-empty string"
            continue
        groups.setdefault(group, []).append(shot)
    for shots in groups.values():
        keys = [core.shot_key(s) for s in shots]
        try:
            subset = dict(episode, shots=shots, edit_order=keys)
            validate_groups(directory, subset, hashes=hashes)
        except (core.WorkflowError, OSError) as exc:
            issues.update(dict.fromkeys(keys, str(exc)))
    return issues, hashes
