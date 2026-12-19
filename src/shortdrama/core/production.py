#!/usr/bin/env python3
"""Offline production: shot sheets, local media, narration, previews and cuts.

Creative decisions come from the author/agent in shots.json. This program never
calls a generation service or treats a static preview as an AI-generated video.
"""

import argparse
import copy
import csv
import io
import json
import math
import os
from functools import lru_cache
from fractions import Fraction
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import uuid

from shortdrama.core import workflow as core
from shortdrama.paths import REPO_ROOT

Error = core.WorkflowError
ROOT = REPO_ROOT
STORY_FIELDS = ("narrative_goal", "framing", "action", "camera", "image_prompt")


def write_json(path, value):
    descriptor, temporary = tempfile.mkstemp(prefix=".write-", dir=str(path.parent))
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, indent=2, allow_nan=False)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


@lru_cache(maxsize=16)
def video_filters(binary):
    probe = subprocess.run([binary, "-hide_banner", "-filters"], capture_output=True, text=True, timeout=15)
    return set(re.findall(r"^\s*[.A-Z|]{3,}\s+(\w+)\s+", probe.stdout, re.M))


def tool(name):
    override = os.environ.get("SHORTDRAMA_" + name.upper())
    if override:
        found = shutil.which(override)
        if not found:
            raise Error("Cannot execute configured " + name)
        return found
    candidates = [ROOT / ".tools/bin" / name]
    if name == "ffmpeg":
        candidates += [Path("/opt/homebrew/opt/ffmpeg-full/bin") / name, Path("/usr/local/opt/ffmpeg-full/bin") / name]
    candidates += [Path(folder) / name for folder in os.get_exec_path()]
    choices = [str(path) for path in candidates if path.is_file() and os.access(path, os.X_OK)]
    if not choices:
        raise Error("Install {} before using media commands".format(name))
    if name == "ffmpeg":
        for path in dict.fromkeys(choices):
            if {"drawtext", "subtitles"} <= video_filters(path):
                return path
        for path in dict.fromkeys(choices):
            if "drawtext" in video_filters(path):
                return path
    return choices[0]


def execute(arguments, timeout=600, cwd=None, reject_missing_glyphs=False):
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, timeout=timeout, cwd=cwd)
    except subprocess.TimeoutExpired:
        raise Error("Local media command timed out; no remote task was submitted")
    if result.returncode:
        raise Error("{} failed: {}".format(Path(arguments[0]).name, result.stderr[-2000:]))
    if reject_missing_glyphs and any(message in result.stderr for message in (
        "failed to find any fallback with glyph", "not found, selecting one more font",
    )):
        raise Error("Subtitle font is missing required characters; choose an open font that covers the text")
    return result.stdout


def subtitle_font():
    candidates = (
        (os.environ.get("SHORTDRAMA_SOURCE_HAN_FONT") or "", "Source Han Sans SC"),
        (ROOT / ".tools/fonts/source-han-sans-2.005R/SourceHanSansSC-Regular.otf", "Source Han Sans SC"),
        ("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc", "Noto Sans CJK SC"),
    )
    for file, family in candidates:
        if Path(file).is_file():
            return Path(file), family
    raise Error("Install the OFL Source Han Sans SC or Noto Sans CJK SC font before burning subtitles")


def finite(value, label, positive=False):
    if isinstance(value, bool):
        raise Error(label + " must be a finite number")
    try:
        result = float(value)
    except (ValueError, TypeError):
        raise Error(label + " must be a finite number")
    if not math.isfinite(result) or result < 0 or (positive and result == 0):
        raise Error(label + " must be a finite " + ("positive" if positive else "nonnegative") + " number")
    return result


def probe_json(path, *options, timeout=60):
    if not path.is_file() or not path.stat().st_size:
        raise Error("Media is missing or empty: " + str(path))
    try:
        return json.loads(execute([tool("ffprobe"), "-v", "error", *options,
                                   "-of", "json", str(path)], timeout=timeout))
    except ValueError:
        raise Error("ffprobe returned invalid JSON")


def frame_positions(path):
    """Presentation boundaries in seconds relative to the container's time origin."""
    data = probe_json(path, "-select_streams", "V:0", "-show_entries",
                      "format=start_time:stream=time_base,start_pts,duration_ts:frame=best_effort_timestamp,duration,pkt_duration")
    try:
        stream, frames = data["streams"][0], data["frames"]
        ticks = [int(f["best_effort_timestamp"]) for f in frames]
        duration = int(frames[-1].get("duration") or frames[-1].get("pkt_duration") or 0)
        last = ticks[-1] + duration if duration > 0 else None
        if last is None and stream.get("start_pts") is not None and stream.get("duration_ts") is not None:
            last = int(stream["start_pts"]) + int(stream["duration_ts"])
        ticks.append(last)
        scale = Fraction(stream["time_base"])
        offset = Fraction(str(data["format"].get("start_time", 0)))
        return [t * scale - offset if t is not None else None for t in ticks]
    except (IndexError, KeyError, TypeError, ValueError, ZeroDivisionError) as exc:
        raise Error("Cannot establish the presentation times of the reviewed frame range") from exc


def frame_interval(positions, start, end):
    if (type(start) is not int or type(end) is not int or not 0 <= start < end < len(positions)
            or positions[end] is None or positions[end] <= positions[start]):
        raise Error("Invalid reviewed presentation range")
    return positions[start], positions[end]


def track_end(stream):
    if not stream or stream.get("duration") in (None, "N/A"):
        return None
    start = stream.get("start_time")
    offset = 0.0 if start in (None, "N/A") else float(start)
    return round(offset + float(stream["duration"]), 6)


def inspect_media(path, kind=None, decode=False, count_frames=False):
    path = Path(path).resolve()
    options = ["-count_frames"] if count_frames else []
    raw = probe_json(path, *options, "-show_streams", "-show_format",
                     timeout=600 if count_frames else 60)
    streams = raw.get("streams", [])
    video = next((s for s in streams if s.get("codec_type") == "video"
                  and not s.get("disposition", {}).get("attached_pic")), None)
    audio = next((s for s in streams if s.get("codec_type") == "audio"), None)
    image_format = raw.get("format", {}).get("format_name", "")
    is_image = bool(video and (image_format in ("image2", "png_pipe", "jpeg_pipe", "webp_pipe", "bmp_pipe", "tiff_pipe")))
    detected = "image" if is_image else "video" if video else "audio" if audio else None
    if detected is None or (kind and detected != kind):
        raise Error("Expected {}, found {}: {}".format(kind or "media", detected, path))
    duration = None
    video_duration = None
    if detected != "image":
        primary = video if detected == "video" else audio
        duration = finite(raw.get("format", {}).get("duration") or primary.get("duration"), "media duration", True)
        if video:
            video_duration = finite(video.get("duration") or duration, "video duration", True)
    if video and (int(video.get("width", 0)) <= 0 or int(video.get("height", 0)) <= 0):
        raise Error("Media has no valid image dimensions")
    if decode:
        execute([tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                 "-map", "0:v?", "-map", "0:a?", "-f", "null", "-"], timeout=600)
    info = {"file": str(path), "kind": detected, "duration": duration, "video_duration": video_duration,
            "width": video.get("width") if video else None, "height": video.get("height") if video else None,
            "video_codec": video.get("codec_name") if video else None,
            "audio_codec": audio.get("codec_name") if audio else None,
            "size": path.stat().st_size, "sha256": core.sha256(path), "decoded": decode,
            "video_end_seconds": track_end(video) if not is_image else None,
            "audio_end_seconds": track_end(audio)}
    if count_frames:
        frames = video.get("nb_read_frames") if video else None
        info["video_frames"] = int(frames) if frames not in (None, "N/A") else None
    return info


def packet_track(path, kind, stream_spec=None):
    spec = stream_spec or ("a:0" if kind == "audio" else "V:0")
    fields = ("stream=codec_name,extradata_hash,time_base,width,height,pix_fmt,sample_rate,channels,channel_layout"
              ":packet=pts,dts,duration,data_hash,side_data_list"
              ":packet_side_data=side_data_type,skip_samples,discard_padding,skip_reason,discard_reason")
    data = probe_json(Path(path).resolve(), "-select_streams", spec, "-show_streams", "-show_packets",
                      "-show_data_hash", "SHA256", "-show_entries", fields, timeout=600)
    if not data.get("streams") or not data.get("packets"):
        raise Error("No {} packets to compare: {}".format(kind, path))
    if any(not packet.get("data_hash") for packet in data["packets"]):
        raise Error("Missing {} packet hash: {}".format(kind, path))
    # ffprobe may emit auxiliary stream sections (such as disposition or tags).
    stream = {k: v for k, v in data["streams"][0].items() if k not in ("disposition", "tags")}
    return stream, data["packets"]


def inspect_export(file, max_duration=None, exact_duration=None, expected_frames=None,
                   keep_audio_from=None, keep_video_from=None):
    if max_duration is not None and exact_duration is not None:
        raise Error("Choose a maximum or exact duration")
    if expected_frames is not None and (type(expected_frames) is not int or expected_frames < 1):
        raise Error("Expected frame count must be a positive integer")
    info = inspect_media(file, decode=True, count_frames=expected_frames is not None)
    checks, problems = {}, []
    if max_duration is not None or exact_duration is not None:
        exact = exact_duration is not None
        limit = finite(exact_duration if exact else max_duration, "duration target", positive=True)
        endpoints = {"container": info["duration"]}
        for kind in ("video", "audio"):
            if info[kind + "_codec"] and (kind != "video" or info["kind"] == "video"):
                endpoints[kind] = info[kind + "_end_seconds"]
        checks["duration"] = {"mode": "exact" if exact else "maximum", "seconds": limit, "endpoints": endpoints}
        for label, end in endpoints.items():
            if end is None:
                problems.append("{} duration is unavailable".format(label))
            elif exact and abs(end - limit) > 0.000001:
                problems.append("{} ends at {:.6f}s; expected {:.6f}s".format(label, end, limit))
            elif not exact and end > limit:
                problems.append("{} ends at {:.6f}s; exceeds {:.6f}s".format(label, end, limit))
    if expected_frames is not None:
        checks["expected_frames"] = expected_frames
        if info["video_frames"] != expected_frames:
            problems.append("Decoded {} video frames; expected {}".format(info["video_frames"], expected_frames))
    for kind, reference in (("audio", keep_audio_from), ("video", keep_video_from)):
        if reference is not None:
            original, current = packet_track(reference, kind), packet_track(file, kind)
            checks[kind + "_copy"] = {"reference": str(Path(reference).resolve()),
                                      "packets": len(current[1]), "matches": current == original}
            if current != original:
                problems.append("{} track differs in codec parameters, packet payloads, or timestamps".format(kind))
    return {**info, "checks": checks, "passed_checks": not problems, "problems": problems}


def verified(record):
    if not isinstance(record, dict) or not record.get("file") or not record.get("sha256"):
        raise Error("Media record is missing its file or checksum")
    path = Path(record["file"])
    if not path.is_file() or core.sha256(path) != record["sha256"]:
        raise Error("Registered media was removed or changed: " + str(path))
    return path


def plan_shots(episode):
    by_key = {core.shot_key(s): s for s in episode["shots"]}
    order = episode.get("edit_order", list(by_key))
    if not isinstance(order, list) or not order or any(not isinstance(k, str) or k not in by_key for k in order):
        raise Error("edit_order must be a nonempty list of existing shot@revision keys")
    shots = [by_key[k] for k in order]
    if len({s["shot_id"] for s in shots}) != len(shots):
        raise Error("Choose one revision per shot in edit_order; do not concatenate alternatives")
    return shots


def shot_text(shot):
    value = shot.get("audio", {})
    if not isinstance(value, dict) or not isinstance(value.get("text", ""), str):
        raise Error(core.shot_key(shot) + ": audio must be an object with optional text/file")
    subtitle = shot.get("subtitle", value.get("text", ""))
    if not isinstance(subtitle, str):
        raise Error("subtitle must be text")
    return subtitle.strip()


def frame_duration(shot, fps):
    frames = max(1, round(finite(shot["planned_edit_seconds"], "planned_edit_seconds", True) * fps))
    return frames / fps


def script_beats(script):
    """Read timed scene headings or relative scene weights, and optional shot beats."""
    scenes = []
    scene = None
    previous_end = 0
    mode = None
    for number, line in enumerate(script.splitlines(), 1):
        line = line.strip()
        if line.startswith("## "):
            scene = None
            title = line[3:].strip()
            timed = re.fullmatch(r"(\d+):([0-5]\d)\s*[–—-]\s*(\d+):([0-5]\d)\s+(.+)", title)
            relative = re.fullmatch(r"\[([1-9]\d*)\]\s+(.+)", title)
            if timed:
                a, b, c, d = map(int, timed.groups()[:4])
                start, end = a * 60 + b, c * 60 + d
                if start != previous_end or end <= start:
                    raise Error("Line {}: scene times must be contiguous from 00:00".format(number))
                weight, title = end - start, timed[5]
                previous_end = end
            elif relative:
                weight, title = int(relative[1]), relative[2]
            elif re.match(r"\d+:|\[|场\s*\d", title):
                raise Error("Line {}: use MM:SS–MM:SS or [weight] before the scene name".format(number))
            else:
                continue
            kind = "timed" if timed else "relative"
            if mode is not None and mode != kind:
                raise Error("Use one scene heading format per script")
            mode = kind
            scene = {"title": title, "weight": weight, "shots": [], "script_line": number}
            scenes.append(scene)
        elif line.startswith("分镜节拍："):
            if scene is None or scene["shots"]:
                raise Error("Line {}: expected one shot beat list under a scene".format(number))
            for part in re.split(r"[｜|]", line[len("分镜节拍："):]):
                beat = re.fullmatch(r"([1-9]\d*)\s+(.+)", part.strip())
                if not beat:
                    raise Error("Line {}: each shot needs a positive weight and description".format(number))
                scene["shots"].append({"title": beat[2], "weight": int(beat[1])})
    if not scenes:
        raise Error("No timed or weighted scene headings found")
    return scenes


def allocate_beats(beats, start, end, fps):
    total = sum(beat["weight"] for beat in beats)
    elapsed_weight, cursor = 0, start
    result = []
    for beat in beats:
        elapsed_weight += beat["weight"]
        # Round cumulative boundaries so nested cuts close on the exact parent frame.
        boundary = start + ((end - start) * elapsed_weight * 2 + total) // (2 * total)
        if boundary <= cursor:
            raise Error("Time budget too short for beat: " + beat["title"])
        item = {"title": beat["title"], "start_frame": cursor, "end_frame": boundary,
                "planned_edit_seconds": (boundary - cursor) / fps}
        if "shots" in beat:
            item["shots"] = allocate_beats(beat["shots"], cursor, boundary, fps) if beat["shots"] else []
        result.append(item)
        cursor = boundary
    return result


def episode_target(project, override=None):
    target = project.get("episode_target_seconds") if override is None else override
    if type(target) is not int or target <= 0:
        raise Error("Set episode_target_seconds or --target-seconds to a positive whole number")
    return target


def planning_fps(project, override=None):
    fps = project.get("fps", 24) if override is None else override
    if type(fps) is not int or not 1 <= fps <= 60:
        raise Error("fps must be an integer from 1 to 60")
    return fps


def timing_plan(project, script, override=None):
    target = episode_target(project, override)
    fps = planning_fps(project)
    scenes = allocate_beats(script_beats(script), 0, target * fps, fps)
    return {"episode_target_seconds": target, "fps": fps, "total_frames": target * fps, "scenes": scenes}


def srt_time(seconds):
    total = round(seconds * 1000)
    hours, rest = divmod(total, 3600000)
    minutes, rest = divmod(rest, 60000)
    seconds, millis = divmod(rest, 1000)
    return "{:02}:{:02}:{:02},{:03}".format(hours, minutes, seconds, millis)


def subtitles(shots, fps):
    output, offset = [], 0.0
    for shot in shots:
        end = offset + frame_duration(shot, fps)
        text = shot_text(shot)
        if text:
            output.append("{}\n{} --> {}\n{}\n".format(len(output) + 1, srt_time(offset), srt_time(end), text))
        offset = end
    return "\n".join(output)


def export_dir(directory, label):
    destination = directory / "exports" / (label + "-" + uuid.uuid4().hex[:10])
    destination.mkdir(parents=True)
    return destination


def validate_story_shot(shot):
    if "visual_audit" in shot:
        from shortdrama.media import visual_audit
        visual_audit.settings(shot)
    missing = [name for name in STORY_FIELDS if not isinstance(shot.get(name), str) or not shot[name].strip()]
    if not isinstance(shot["video_request"].get("prompt"), str) or not shot["video_request"]["prompt"].strip():
        missing.append("video_request.prompt")
    if missing:
        raise Error(core.shot_key(shot) + " missing storyboard fields: " + ", ".join(missing))
    if not isinstance(shot.get("acceptance"), list) or not shot["acceptance"] or any(not isinstance(x, str) for x in shot["acceptance"]):
        raise Error(core.shot_key(shot) + " requires acceptance criteria")
    shot_text(shot)


def storyboard(directory, project, episode, destination=None, fps=None):
    fps = planning_fps(project, fps)
    shots = plan_shots(episode)
    for shot in shots:
        validate_story_shot(shot)
    duration = sum(frame_duration(s, fps) for s in shots)
    timing = {}
    if "episode_target_seconds" in project:
        target = episode_target(project)
        timing = {"episode_target_seconds": target, "planned_minus_target_frames": round(duration * fps) - target * fps}
    destination = destination or export_dir(directory, "storyboard")
    fields = ["shot_id", "revision", "narrative_goal", "framing", "action", "camera",
              "planned_edit_seconds", "continuity_in", "continuity_out", "image_prompt", "video_prompt", "subtitle"]
    buffer = io.StringIO()
    writer = csv.DictWriter(buffer, fieldnames=fields)
    writer.writeheader()
    lines = ["# " + project.get("name", project["project_id"]), "",
             "分镜由创作者/Agent设计；本程序检查字段并导出。内容与连续性仍需审阅。", ""]
    prompts = []
    if timing:
        lines += ["排演目标 {} 秒，已排 {:.3f} 秒，相差 {:+d} 帧（{} fps）。".format(
            target, duration, timing["planned_minus_target_frames"], fps), ""]
    for shot in shots:
        row = {field: shot.get(field, "") for field in fields}
        row.update(video_prompt=shot["video_request"]["prompt"], subtitle=shot_text(shot))
        # Spreadsheet programs must not evaluate user-authored prompts as formulae.
        writer.writerow({key: "'" + value if isinstance(value, str) and value.startswith(("=", "+", "-", "@")) else value
                         for key, value in row.items()})
        lines += ["## " + core.shot_key(shot), "", "- 用途：" + shot["narrative_goal"],
                  "- 景别：" + shot["framing"], "- 动作：" + shot["action"], "- 运镜：" + shot["camera"],
                  "- 目标时长：{} 秒".format(shot["planned_edit_seconds"]),
                  "- 接镜：{} → {}".format(shot.get("continuity_in", "待确认"), shot.get("continuity_out", "待确认")),
                  "- 参考：" + ", ".join(str(r.get("file") or r.get("resource_id") or "待制作") for r in shot["references"]),
                  "- 验收：" + "；".join(shot["acceptance"]), ""]
        prompts += ["## " + core.shot_key(shot), "", "### 图片", "", shot["image_prompt"], "",
                    "### 视频", "", shot["video_request"]["prompt"], ""]
    (destination / "storyboard.csv").write_text(buffer.getvalue(), encoding="utf-8-sig")
    (destination / "storyboard.md").write_text("\n".join(lines), encoding="utf-8")
    (destination / "prompts.md").write_text("\n".join(prompts), encoding="utf-8")
    (destination / "subtitles.srt").write_text(subtitles(shots, fps), encoding="utf-8")
    write_json(destination / "shots.json", episode)
    return {"directory": str(destination), "shots": len(shots), "duration": duration, **timing}


def immutable_copy(source, folder, kind):
    info = inspect_media(source, kind, decode=True)
    folder.mkdir(parents=True, exist_ok=True)
    suffix = Path(source).suffix.lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,8}", suffix):
        suffix = ".media"
    target = folder / (info["sha256"][:16] + suffix)
    if not target.exists():
        with tempfile.TemporaryDirectory(dir=folder) as temp:
            staged = Path(temp) / "asset"
            shutil.copyfile(source, staged)
            if core.sha256(staged) != info["sha256"]:
                raise Error("Source changed during import; incomplete copy was not registered")
            with core.project_lock(folder, wait=True):
                if not target.exists():
                    os.replace(staged, target)
    if core.sha256(target) != info["sha256"]:
        raise Error("Existing asset differs; preserve it and inspect before retrying")
    info["file"] = str(target.resolve())
    return info


def content_snapshot(directory, shot):
    refs = []
    for ref in shot["references"]:
        item = copy.deepcopy(ref)
        if ref.get("file"):
            path = (directory / ref["file"]).resolve()
            if not path.is_file():
                raise Error("Missing reference: " + str(path))
            item["sha256"] = core.sha256(path)
        refs.append(item)
    return {"video_request": copy.deepcopy(shot["video_request"]), "references": refs}


def import_media(directory, episode, state, shot, source, kind, origin, shots_path=None):
    key = core.shot_key(shot)
    if kind == "image" and (key in state["operations"] or key in state.get("local_results", {})):
        raise Error("Create a new shot revision before replacing a generation reference")
    collection = state.setdefault("local_results" if kind == "video" else "assets", {})
    record_key = key if kind == "video" else key + "#" + kind
    previous = collection.get(record_key)
    if previous:
        verified(previous)
        if core.sha256(Path(source)) == previous["sha256"]:
            return previous
        raise Error("This media version already exists; create a new revision")
    record = immutable_copy(source, directory / "media" / key / kind, kind)
    record.update(source=origin, imported_at=core.timestamp())
    if kind == "video":
        record["input"] = content_snapshot(directory, shot)
        record["playback_review"] = "pending"
        record["external_cost"] = "unknown"
        from shortdrama.media import visual_audit
        record["visual_audit"] = visual_audit.inspect_candidate(
            directory, record["file"], record["sha256"], shot, state=state, episode=episode.get("episode_id")
        )
    elif kind == "image":
        # Replace the first-frame slot while retaining all other references.
        shot["references"] = [{"file": str(Path(record["file"]).relative_to(directory)),
                               "resource_id": None, "purpose": "已导入首帧"}] + shot["references"][1:]
        write_json(shots_path or directory / "shots.json", episode)
    else:
        shot.setdefault("audio", {})["file"] = str(Path(record["file"]).relative_to(directory))
        write_json(shots_path or directory / "shots.json", episode)
    collection[record_key] = record
    core.write_state(directory, state)
    return record


def local_result(directory, state, shot):
    key = core.shot_key(shot)
    record = state.get("local_results", {}).get(key)
    if record:
        if record.get("input") != content_snapshot(directory, shot):
            raise Error(key + ": generation inputs changed; create a new revision")
    else:
        record = state["operations"].get(key)
        if not record or record.get("phase") != "downloaded":
            raise Error(key + ": import or download a video first")
        # Check only generation content; editing timing/audio is independent.
        saved = record.get("input", {})
        if saved.get("video_request") != shot["video_request"]:
            raise Error(key + ": generation prompt/settings changed")
        inputs = core.snapshot(directory, shot, short_drama=record.get("generator") == "jimeng-novel")
        if saved.get("references") != inputs["references"]:
            raise Error(key + ": generation references changed")
    verified(record)
    return record


def select(directory, state, shot, note):
    record = local_result(directory, state, shot)
    info = inspect_media(record["file"], "video", decode=True)
    result = {"revision": shot["revision"], "file": record["file"], "sha256": info["sha256"],
              "resource_id": record.get("resource_id"), "source": record.get("source", "dreamina-canvas"),
              "note": note, "selected_at": core.timestamp()}
    result = core.register_selection(state, shot, result)
    core.write_state(directory, state)
    return result


def revise(directory, episode, shot, revision, shots_path=None):
    core.identifier(revision, "revision")
    key = shot["shot_id"] + "@" + revision
    if any(core.shot_key(s) == key for s in episode["shots"]):
        raise Error("Revision already exists: " + key)
    if "edit_order" not in episode:
        episode["edit_order"] = [core.shot_key(s) for s in plan_shots(episode)]
    new = copy.deepcopy(shot)
    new["revision"] = revision
    episode["shots"].append(new)
    write_json(shots_path or directory / "shots.json", episode)
    return {"created": key, "note": "Edit the new revision, then explicitly update edit_order and select its video"}


def narration(directory, episode, state, shot, voice, shots_path=None):
    shot_text(shot)
    text = shot.get("audio", {}).get("text", "").strip()
    if not text:
        raise Error("Fill audio.text before generating temporary narration")
    voice = voice or shot.get("audio", {}).get("voice", "Tingting")
    if sys.platform != "darwin":
        raise Error("Local narration uses macOS say; on other systems import an audio file")
    previous = state.get("assets", {}).get(core.shot_key(shot) + "#audio")
    origin = "macOS say / " + voice
    if previous:
        if previous.get("narration_text") == text and previous.get("source") == origin:
            verified(previous)
            return previous
        raise Error("Narration already exists; create a new revision to change it")
    with tempfile.TemporaryDirectory(prefix="narration-", dir=str(directory)) as temporary:
        text_path = Path(temporary) / "text.txt"
        text_path.write_text(text, encoding="utf-8")
        aiff, wav = Path(temporary) / "speech.aiff", Path(temporary) / "speech.wav"
        execute([tool("say"), "-v", voice, "-f", str(text_path), "-o", str(aiff)], timeout=120)
        execute([tool("ffmpeg"), "-nostdin", "-v", "error", "-n", "-i", str(aiff),
                 "-ar", "48000", "-ac", "2", "-c:a", "pcm_s16le", str(wav)])
        record = import_media(directory, episode, state, shot, wav, "audio", origin, shots_path)
    record["narration_text"] = text
    core.write_state(directory, state)
    return record


def reference_image(directory, state, shot):
    refs = [ref for ref in shot["references"] if ref.get("file")]
    if not refs:
        raise Error(core.shot_key(shot) + ": preview needs a local image reference")
    path = (directory / refs[0]["file"]).resolve()
    for record in state.get("assets", {}).values():
        if record.get("file") == str(path):
            verified(record)
    return inspect_media(path, "image", decode=True)


def render(directory, project, episode, state, mode, size, fps, music=None, music_volume=0.15,
           burn_subtitles=False, narration_gain_db=0):
    match = re.fullmatch(r"(\d+)x(\d+)", size)
    if not match:
        raise Error("--size must be WIDTHxHEIGHT")
    width, height = map(int, match.groups())
    if not (16 <= width <= 3840 and 16 <= height <= 3840) or width % 2 or height % 2:
        raise Error("Output dimensions must be even and between 16 and 3840")
    fps = planning_fps(project, fps)
    volume = finite(music_volume, "music volume")
    if volume > 1:
        raise Error("music volume must be between 0 and 1")
    if isinstance(narration_gain_db, bool) or not math.isfinite(narration_gain_db) or not -12 <= narration_gain_db <= 12:
        raise Error("narration gain must be between -12 and 12 dB")
    ffmpeg = tool("ffmpeg")
    if burn_subtitles and not re.search(r"\bsubtitles\s+V->V", execute([ffmpeg, "-hide_banner", "-filters"])):
        raise Error("Subtitle burn-in requires FFmpeg with libass; on macOS install ffmpeg-full")
    font = subtitle_font() if burn_subtitles else None
    shots, sources = plan_shots(episode), []
    for shot in shots:
        shot_text(shot)
        provenance = {"source": "local still image", "generation_cost": "not incurred by this render"}
        duration = frame_duration(shot, fps)
        start = finite(shot.get("edit_in_seconds", 0), "edit_in_seconds")
        still = mode == "preview" or shot.get("render_mode") == "still"
        cut_frames = None
        if still:
            info = reference_image(directory, state, shot)
        else:
            chosen = state["selected"].get(shot["shot_id"])
            if not chosen or chosen.get("revision") != shot["revision"]:
                raise Error(core.shot_key(shot) + ": explicitly select this video revision before rendering")
            record = local_result(directory, state, shot)
            provenance = {field: record.get(field) for field in
                          ("source", "resource_id", "submit_id", "quote_credits", "reserved_credits", "actual_credits", "external_cost")}
            provenance["source"] = record.get("source", "dreamina-canvas")
            if chosen.get("file") != record["file"] or (chosen.get("sha256") and chosen["sha256"] != record["sha256"]):
                raise Error("Selected video no longer matches the stored result")
            info = inspect_media(record["file"], "video", decode=True)
            approved = shot.get("approved_source")
            if approved is not None:
                if (not isinstance(approved, dict) or approved.get("sha256") != info["sha256"]
                        or type(approved.get("start_frame")) is not int or type(approved.get("end_frame")) is not int
                        or not 0 <= approved["start_frame"] < approved["end_frame"]):
                    raise Error("Frame edit does not match the reviewed source")
                cut_frames = (approved["start_frame"], approved["end_frame"])
            elif start + duration > info["video_duration"] + 0.5 / fps:
                raise Error(core.shot_key(shot) + ": selected clip is shorter than the planned trim")
        audio = None
        if shot.get("audio", {}).get("file"):
            path = (directory / shot["audio"]["file"]).resolve()
            for registered in state.get("assets", {}).values():
                if registered["file"] == str(path):
                    verified(registered)
                    if "narration_text" in registered and registered["narration_text"] != shot["audio"].get("text", "").strip():
                        raise Error(core.shot_key(shot) + ": narration text changed; create/import matching audio")
            audio = inspect_media(path, "audio", decode=True)
            if audio["duration"] > duration + 0.5 / fps:
                raise Error(core.shot_key(shot) + ": narration exceeds the shot; lengthen the edit or revise the audio")
        elif shot.get("audio", {}).get("text", "").strip():
            raise Error(core.shot_key(shot) + ": narration text has no audio; run narrate or import audio")
        sources.append({"key": core.shot_key(shot), "media": info, "audio": audio, "still": still,
                        "in_seconds": start, "duration": duration, "provenance": provenance,
                        "cut_frames": cut_frames, "source_seconds": shot["planned_edit_seconds"]})
    music_info = inspect_media(music, "audio", decode=True) if music else None
    destination = export_dir(directory, mode)
    storyboard(directory, project, episode, destination, fps)
    total = sum(source["duration"] for source in sources)
    reviewed_cuts = any(source["cut_frames"] for source in sources)
    segment_format = "mov" if reviewed_cuts else "mp4"
    with tempfile.TemporaryDirectory(prefix=".render-", dir=str(directory)) as temporary:
        work = Path(temporary)
        for index, source in enumerate(sources):
            print("Rendering {}/{} {}".format(index + 1, len(sources), source["key"]), file=sys.stderr, flush=True)
            command = [ffmpeg, "-nostdin", "-v", "error", "-n"]
            if source["still"]:
                command += ["-loop", "1", "-framerate", str(fps)]
            elif not source["cut_frames"]:
                command += ["-ss", str(source["in_seconds"])]
            command += ["-i", source["media"]["file"]]
            if source["audio"]:
                command += ["-i", source["audio"]["file"]]
                audio_map = "1:a:0"
            elif not source["still"] and source["media"]["audio_codec"]:
                audio_map = "0:a:0"
            else:
                command += ["-f", "lavfi", "-i", "anullsrc=r=48000:cl=stereo"]
                audio_map = "1:a:0"
            filters = "scale={}:{}:force_original_aspect_ratio=decrease,pad={}:{}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={},format=yuv420p".format(width, height, width, height, fps)
            audio_filters = "aresample=48000"
            if source["cut_frames"]:
                first, end = source["cut_frames"]
                # Give the fps filter an endpoint after the last retained frame; -t bounds the output.
                filters = ("trim=start_frame={}:end_frame={},setpts=PTS-STARTPTS,tpad=stop_mode=clone:stop=1,"
                           .format(first, end) + filters)
                if audio_map == "0:a:0":
                    start = source["in_seconds"]
                    audio_filters = ("atrim=start={}:end={},asetpts=PTS-{}/TB,aresample=48000:async=1:first_pts=0"
                                     .format(start, start + source["source_seconds"], start))
            if source["audio"] and narration_gain_db:
                audio_filters += ",volume={}dB,alimiter=limit=0.95:level=0:latency=1".format(narration_gain_db)
            audio_filters += ",apad"
            command += ["-map", "0:v:0", "-map", audio_map, "-vf", filters,
                        "-af", audio_filters, "-t", str(source["duration"]),
                        "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-c:a", "pcm_s16le" if reviewed_cuts else "aac",
                        "-ar", "48000", "-ac", "2", "-video_track_timescale", "24000",
                        "-movflags", "+faststart", str(work / "{:04}.{}".format(index, segment_format))]
            execute(command)
        (work / "concat.txt").write_text("".join("file '{:04}.{}'\n".format(i, segment_format)
                                                 for i in range(len(sources))), encoding="utf-8")
        joined = work / "joined.mp4"
        # A single final AAC encoding avoids per-segment encoder delay at reviewed cuts.
        codecs = ["-c:v", "copy", "-c:a", "aac", "-t", str(total)] if reviewed_cuts else ["-c", "copy"]
        execute([ffmpeg, "-nostdin", "-v", "error", "-n", "-f", "concat", "-safe", "1", "-i", str(work / "concat.txt"),
                 *codecs, "-movflags", "+faststart", str(joined)])
        output = destination / "video.mp4"
        if music_info:
            execute([ffmpeg, "-nostdin", "-v", "error", "-n", "-i", str(joined), "-stream_loop", "-1", "-i", music_info["file"],
                     "-filter_complex", "[1:a]volume={}[bg];[0:a][bg]amix=inputs=2:duration=first:normalize=0[a]".format(volume),
                     "-map", "0:v:0", "-map", "[a]", "-t", str(total), "-c:v", "copy", "-c:a", "aac",
                     "-movflags", "+faststart", str(output)])
        else:
            shutil.copy2(joined, output)
        if burn_subtitles and (destination / "subtitles.srt").stat().st_size:
            # A fixed filename and explicit cwd keep arbitrary project paths out of the filter expression.
            # Stage the selected open font explicitly for libass.
            (work / "fonts").mkdir()
            shutil.copyfile(font[0], work / "fonts" / ("subtitle" + font[0].suffix))
            shutil.copy2(destination / "subtitles.srt", work / "subtitles.srt")
            captioned = work / "captioned.mp4"
            execute([ffmpeg, "-nostdin", "-v", "info", "-n", "-i", str(output),
                     "-vf", "subtitles=filename=subtitles.srt:fontsdir=fonts:force_style='FontName={},FontSize=12,Outline=1,Shadow=0,MarginV=24'".format(font[1]),
                     "-c:v", "libx264", "-preset", "fast", "-crf", "20", "-c:a", "copy",
                     "-movflags", "+faststart", str(captioned)], cwd=str(work), reject_missing_glyphs=True)
            shutil.copy2(captioned, output)
    result = inspect_media(output, "video", decode=True, count_frames=reviewed_cuts)
    if reviewed_cuts and result["video_frames"] != round(total * fps):
        raise Error("Decoded frame count differs from reviewed cuts")
    if abs(result["duration"] - total) > max(0.1, 2 / fps):
        raise Error("Rendered duration differs from the planned timeline; inspect the output")
    manifest = {"project_id": project["project_id"], "episode_id": episode.get("episode_id"),
                "mode": mode, "created_at": core.timestamp(), "fps": fps, "sources": sources,
                "music": music_info, "music_volume": volume if music else None,
                "subtitles_burned": burn_subtitles and bool((destination / "subtitles.srt").stat().st_size),
                "subtitle_font": font[1] if font else None,
                "narration_gain_db": narration_gain_db,
                "video": result, "subtitle_sha256": core.sha256(destination / "subtitles.srt"),
                "review": "pending", "note": "Static animatic" if mode == "preview" else "Rough cut; human playback review required"}
    manifest["document_sha256"] = {name: core.sha256(destination / name) for name in
                                  ("storyboard.csv", "storyboard.md", "prompts.md", "shots.json")}
    write_json(destination / "render.json", manifest)
    return {"directory": str(destination), "video": result, "mode": mode}


def package(directory, project, render_directory):
    render_directory = Path(render_directory).resolve()
    manifest = core.read_json(render_directory / "render.json")
    if manifest.get("project_id") != project["project_id"]:
        raise Error("Render belongs to another project")
    video = render_directory / "video.mp4"
    if core.sha256(video) != manifest["video"]["sha256"]:
        raise Error("Rendered video changed after verification")
    if core.sha256(render_directory / "subtitles.srt") != manifest["subtitle_sha256"]:
        raise Error("Subtitles changed after rendering")
    for filename, checksum in manifest.get("document_sha256", {}).items():
        if filename not in ("storyboard.csv", "storyboard.md", "prompts.md", "shots.json"):
            raise Error("Unexpected render document name")
        if core.sha256(render_directory / filename) != checksum:
            raise Error("Render document changed: " + filename)
    inspect_media(video, "video", decode=True)
    destination = export_dir(directory, "delivery")
    files = ("video.mp4", "subtitles.srt", "storyboard.csv", "storyboard.md", "prompts.md", "shots.json", "render.json")
    checksums = {}
    for filename in files:
        source = render_directory / filename
        if not source.is_file():
            raise Error("Render package is incomplete: " + filename)
        shutil.copy2(source, destination / filename)
        checksums[filename] = core.sha256(destination / filename)
    write_json(destination / "manifest.json", {"project_id": project["project_id"], "purpose": "internal_review",
               "render_mode": manifest["mode"], "files": checksums, "created_at": core.timestamp()})
    (destination / "README.md").write_text(
        "# 内部审阅包\n\n本包是{}，不代表正式上架验收通过。\n\n"
        "- video.mp4：{}；subtitles.srt：逐镜头字幕，可导入剪映精调。\n"
        "- storyboard/prompts/shots：本次合成时的分镜、提示词与输入快照。\n"
        "- render.json：媒体来源、版本、校验值和实际时长；manifest.json：本包文件校验值。\n\n"
        "## 人工检查\n\n- [ ] 完整播放：叙事、接镜、人物/道具连续性、音量与字幕时点。\n"
        "- [ ] 创作者确认选用版本、封面、剧名与简介。\n"
        "- [ ] 正式发布前按当前平台规则确认体裁、AI声明、版权材料、合同与备案。\n"
        "- [ ] 漫剧正式首次上传包和整剧至少20分钟；用 audit 检查实际文件，不以计划时长替代。\n".format(
            "静态分镜预演" if manifest["mode"] == "preview" else "粗剪",
            "已烧录字幕的视频" if manifest.get("subtitles_burned") else "无烧录字幕的视频"), encoding="utf-8")
    return {"directory": str(destination), "purpose": "internal_review", "files": checksums}


def review_plan(episode):
    shots = {}
    for shot in plan_shots(episode):
        shot_id, key = shot["shot_id"], core.shot_key(shot)
        review = shot.get("review", {})
        goal = shot.get("narrative_goal", "")
        checks = shot.get("acceptance", [])
        if not isinstance(review, dict):
            raise Error(key + ": review must be an object")
        if not isinstance(goal, str):
            raise Error(key + ": narrative_goal must be text")
        if not isinstance(checks, list) or any(not isinstance(check, str) or not check.strip() for check in checks):
            raise Error(key + ": acceptance must be a list of check descriptions")
        media = review.get("media")
        start, end = review.get("start_frame", 0), review.get("end_frame")
        if media is not None:
            if not isinstance(media, str) or not media.strip():
                raise Error(key + ": review.media must name a local video")
            if type(start) is not int or type(end) is not int or not 0 <= start < end:
                raise Error(key + ": review requires an explicit half-open frame range [start_frame, end_frame)")
        elif "start_frame" in review or "end_frame" in review:
            raise Error(key + ": frame ranges require review.media")
        dependencies = review.get("depends_on", [])
        if not isinstance(dependencies, list):
            raise Error(key + ": review.depends_on must be a list")
        alerts, references = [], []
        for link in dependencies:
            if not isinstance(link, dict) or not isinstance(link.get("shot"), str):
                raise Error(key + ": each dependency requires a shot@revision")
            source_id, _, revision = link["shot"].partition("@")
            upstream = shots.get(source_id)
            check = link.get("check")
            if not upstream or not re.fullmatch(r"[A-Za-z0-9_-]+", revision) or not isinstance(check, str) or not check.strip():
                raise Error(key + ": each dependency needs an earlier shot@revision and a check description")
            causes = {}
            if link["shot"] != upstream["key"]:
                change = (link["shot"], upstream["key"])
                causes[change] = list(change)
            for upstream_alert in upstream["alerts"]:
                for chain in upstream_alert["chains"]:
                    causes.setdefault(tuple(chain[:2]), chain + [upstream["key"]])
            references.append({"expected": link["shot"], "selected": upstream["key"], "check": check})
            if causes:
                alerts.append({"reference": link["shot"], "check": check, "chains": list(causes.values())})
        reference = next((ref["file"] for ref in shot["references"] if isinstance(ref, dict) and ref.get("file")), None)
        if reference is not None and not isinstance(reference, str):
            raise Error(key + ": a local image reference must name a file")
        shots[shot_id] = {"key": key, "goal": goal, "media": media, "range": [start, end] if media else None,
                          "reference_image": reference, "checks": checks, "references": references, "alerts": alerts}
    return list(shots.values())


def review_frames(source, selected_range, folder):
    start, end = selected_range
    frame_indices = {"head": start, "middle": (start + end - 1) // 2, "tail": end - 1}
    distinct = sorted(set(frame_indices.values()))
    expression = "+".join(r"eq(n\,{})".format(index) for index in distinct)
    pattern = folder / "frame-%d.png"
    execute([tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-n", "-i", str(source),
             "-map", "0:V:0", "-vf", "select=" + expression, "-frames:v", str(len(distinct)),
             "-fps_mode", "passthrough", str(pattern)])
    files = {index: folder / "frame-{}.png".format(position) for position, index in enumerate(distinct, 1)}
    if any(not path.is_file() for path in files.values()):
        raise Error("Review frame range exceeds decoded video: {} [{}–{})".format(source, start, end))
    for label, index in frame_indices.items():
        shutil.copyfile(files[index], folder / (label + ".png"))
    for path in files.values():
        path.unlink()
    return frame_indices


def review_grid(paths, columns, destination):
    width, height, gap = 180, 320, 6
    rows = (len(paths) + columns - 1) // columns
    command = [tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-n", "-filter_complex_threads", "1"]
    filters, tiles = [], []
    cell = "scale={}:{}:force_original_aspect_ratio=decrease,pad={}:{}:(ow-iw)/2:(oh-ih)/2:color=0x262626,setsar=1,format=rgb24"
    for index, path in enumerate(paths):
        if path is None:
            continue
        command += ["-i", str(path)]
        filters.append("[{}:v]{}[tile{}]".format(len(tiles), cell.format(width, height, width, height), index))
        tiles.append(index)
    filters.append("color=c=0x262626:s={}x{},format=rgb24[base]".format(
        columns * width + (columns - 1) * gap, rows * height + (rows - 1) * gap))
    for position, index in enumerate(tiles):
        left, top = (index % columns) * (width + gap), (index // columns) * (height + gap)
        base = "base" if position == 0 else "grid{}".format(position - 1)
        filters.append("[{}][tile{}]overlay=x={}:y={}:format=rgb[grid{}]".format(base, index, left, top, position))
    output = "grid{}".format(len(tiles) - 1) if tiles else "base"
    execute(command + ["-filter_complex", ";".join(filters), "-map", "[" + output + "]",
                       "-frames:v", "1", "-update", "1", str(destination)])


def review_pack(directory, episode):
    shots = review_plan(episode)
    destination = export_dir(directory, "review")
    try:
        sources = {}
        for item in shots:
            if item["media"]:
                folder = destination / item["key"]
                folder.mkdir()
                source = (directory / item["media"]).resolve()
                if source not in sources:
                    sources[source] = inspect_media(source, "video", decode=True)
                item["source"] = sources[source]
                item["frames"] = review_frames(source, item["range"], folder)
            elif item["reference_image"]:
                source = (directory / item["reference_image"]).resolve()
                item["image"] = inspect_media(source, "image", decode=True)
                folder = destination / item["key"]
                folder.mkdir()
                execute([tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-n", "-i", str(source),
                         "-frames:v", "1", "-update", "1", str(folder / "reference.png")])
                verified(item["image"])

        def frame(item, label):
            return destination / item["key"] / (label + ".png") if "frames" in item else None

        def head(item):
            return destination / item["key"] / "reference.png" if "image" in item else frame(item, "head")

        boards = []
        for offset in range(0, len(shots), 6):
            page = shots[offset:offset + 6]
            paths = []
            for item in page:
                paths.extend([head(item), frame(item, "middle"), frame(item, "tail")])
            size = 9 if len(page) <= 3 else 18
            name = "board-{:02}.png".format(len(boards) + 1)
            review_grid(paths + [None] * (size - len(paths)), 3, destination / name)
            boards.append({"file": name, "shots": [item["key"] for item in page]})

        seams = []
        for left, right in zip(shots, shots[1:]):
            seam = {"from": left["key"], "to": right["key"], "file": None, "status": "pending"}
            tail, first = frame(left, "tail"), head(right)
            if tail and first:
                seam["status"] = "reference" if "image" in right else "footage"
                seam["file"] = "seam-{:02}.png".format(len(seams) + 1)
                review_grid([tail, first], 2, destination / seam["file"])
            seams.append(seam)

        for source in sources.values():
            verified(source)
        manifest = {"episode_id": episode.get("episode_id"), "shots": shots, "boards": boards, "seams": seams}
        (destination / "review.md").write_text(review_report(manifest), encoding="utf-8")
        write_json(destination / "review.json", manifest)
    except (Error, OSError):
        shutil.rmtree(destination)
        raise
    return {"directory": str(destination), "review": str(destination / "review.md"),
            "recheck": [item["key"] for item in shots if item["alerts"]],
            "pending_media": [item["key"] for item in shots if "frames" not in item]}


def review_report(manifest):
    lines = ["# {} 接镜审片包".format(manifest["episode_id"] or ""), "",
             "每行一镜，从左至右为首、中、尾。草稿参考图只放在左格。帧号从 0 起算。"
             " 版本提醒来自已登记的引用关系，造型、表演与声音由审片确认。", "", "## 重查清单", ""]
    for item in manifest["shots"]:
        for alert in item["alerts"]:
            for chain in alert["chains"]:
                lines.append("- **{} 待重查**。{}。来源变化：{}。".format(
                    item["key"], alert["check"].rstrip("。"), " → ".join(chain)))
    if lines[-1] == "":
        lines.append("已登记的接镜参考没有版本冲突。")
    lines += ["", "## 宫格", ""]
    for board in manifest["boards"]:
        lines += ["镜头顺序：" + "、".join(board["shots"]), "", "![宫格]({})".format(board["file"]), ""]
    lines += ["## 剪点对照", ""]
    for seam in manifest["seams"]:
        label = "{} → {}".format(seam["from"], seam["to"])
        if seam["status"] == "reference":
            lines += [label + "（右侧为静态参考，待新镜视频）", "",
                      "![左：上一镜末帧；右：下一镜参考图]({})".format(seam["file"]), ""]
        elif seam["status"] == "footage":
            lines += [label, "", "![左：上一镜末帧；右：下一镜首帧]({})".format(seam["file"]), ""]
        else:
            lines += [label + "：待齐两镜视频。", ""]
    lines += ["## 镜头与检查项", ""]
    for item in manifest["shots"]:
        key = item["key"]
        lines.append("- **{}** {}".format(key, item["goal"]).rstrip())
        if "frames" in item:
            lines.append("  - 源片：`{}`，范围 `[{}, {})`，[实际尾帧 {}]({}/tail.png)。".format(
                Path(item["source"]["file"]).name, *item["range"], item["frames"]["tail"], key))
        elif "image" in item:
            lines.append("  - 待视频。[现有静态参考]({}/reference.png)。".format(key))
        else:
            lines.append("  - 待视频和参考图。")
        for reference in item["references"]:
            lines.append("  - 接镜参考 `{}`。{}".format(reference["expected"], reference["check"]))
        lines.extend("  - [ ] " + check for check in item["checks"])
    return "\n".join(lines) + "\n"


def audit(files, kind, high_budget=False):
    infos, problems, hashes = [], [], set()
    for file in files:
        info = inspect_media(file, "video", decode=True)
        infos.append(info)
        name, duration = Path(file).name, info["duration"]
        if info["sha256"] in hashes:
            problems.append(name + ": duplicate episode file")
        hashes.add(info["sha256"])
        if info["size"] > 3_000_000_000:
            problems.append(name + ": exceeds conservative 3 GB file limit")
        if kind == "comic":
            if duration < 30:
                problems.append(name + ": comic episode shorter than 30 seconds")
            if (high_budget and duration >= 1200) or (not high_budget and duration > 600):
                problems.append(name + ": comic episode exceeds the selected production-budget duration limit")
        elif duration > 180:
            problems.append(name + ": live-action episode longer than 3 minutes")
    total = sum(info["duration"] for info in infos)
    if kind == "comic" and total < 1200:
        problems.append("Comic first-upload/full-series package must be at least 1200 seconds")
    return {"passed_media_limits": not problems, "kind": kind, "duration": total, "files": infos,
            "problems": problems, "basis": "User-provided creator-center manual; recheck current platform rules before publishing",
            "remaining_manual_checks": ["episode order and missing episodes", "full playback", "rights/contract/filing", "current channel review"]}


def main(argv=None):
    parser = argparse.ArgumentParser(prog="shortdrama production", description=__doc__)
    parser.add_argument("--project-dir", type=Path)
    parser.add_argument("--episode", help="Use shots/EPISODE.json instead of shots.json")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("storyboard", help="Validate authored shots and export Markdown/CSV/prompts/SRT")
    child = sub.add_parser("visual-audit", help="Check one local take for camera and motion anomalies")
    child.add_argument("--file", type=Path, required=True, help="Video relative to the project or absolute")
    child.add_argument("--shot", help="Use the camera and region settings for shot@revision")
    child.add_argument("--mode", help="Override camera mode for this inspection")
    child.add_argument("--start-frame", type=int, default=0)
    child.add_argument("--end-frame", type=int, help="Also compare this proposed cut (exclusive end)")
    child.add_argument("--scene-id", help="Use a specific approved environment from the shot")
    child.add_argument("--scene-file", type=Path, help="Compare standalone footage against a local empty plate")
    child = sub.add_parser("timing", help="Allocate the episode target to authored scenes and shot beats")
    child.add_argument("--script", required=True, type=Path, help="Script Markdown, relative to the project or absolute")
    child.add_argument("--target-seconds", type=int, help="Preview a different target duration")
    sub.add_parser("review-pack", help="Export frame-accurate review boards, seams and dependency alerts")
    for name in ("import", "select", "revise", "narrate"):
        child = sub.add_parser(name)
        child.add_argument("--shot")
        child.add_argument("--revision")
        if name == "import":
            child.add_argument("--kind", choices=("image", "video", "audio"), required=True)
            child.add_argument("--file", type=Path, required=True)
            child.add_argument("--source", required=True, help="Where the file came from; external cost stays unknown")
        elif name == "select":
            child.add_argument("--note", required=True, help="Playback review/selection note")
        elif name == "revise":
            child.add_argument("--to", required=True)
        else:
            child.add_argument("--voice")
    child = sub.add_parser("render", help="Build a static preview or a cut from explicitly selected video clips")
    child.add_argument("--mode", choices=("preview", "rough-cut"), required=True)
    child.add_argument("--size", default="720x1280")
    child.add_argument("--fps", type=int, help="Use this render frame rate instead of the project rate (default 24)")
    child.add_argument("--music", type=Path)
    child.add_argument("--music-volume", type=float, default=0.15)
    child.add_argument("--burn-subtitles", action="store_true", help="Render visible subtitles into the video (requires libass)")
    child.add_argument("--narration-gain-db", type=float, default=0, help="Gain for independent narration tracks, from -12 to +12 dB")
    child = sub.add_parser("package", help="Export a checked internal-review package from an existing render")
    child.add_argument("--render-dir", type=Path, required=True)
    child = sub.add_parser("inspect", help="Probe and fully decode one local media file")
    child.add_argument("--file", type=Path, required=True)
    limit = child.add_mutually_exclusive_group()
    limit.add_argument("--max-duration", type=float, help="Maximum container and stream end time in seconds")
    limit.add_argument("--exact-duration", type=float, help="Expected container and stream end time in seconds")
    child.add_argument("--expected-frames", type=int, help="Expected number of decoded video frames")
    child.add_argument("--keep-audio-from", type=Path, help="Verify the first audio stream against this source")
    child.add_argument("--keep-video-from", type=Path, help="Verify the first video stream against this source")
    child = sub.add_parser("audit", help="Check actual episode files against the supplied upload-manual limits")
    child.add_argument("--kind", choices=("comic", "live"), required=True)
    child.add_argument("--high-budget", action="store_true", help="Comic production budget >= CNY 300,000")
    child.add_argument("files", type=Path, nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.command == "inspect":
            result = inspect_export(args.file, args.max_duration, args.exact_duration, args.expected_frames,
                                    args.keep_audio_from, args.keep_video_from)
        elif args.command == "audit":
            result = audit(args.files, args.kind, args.high_budget)
        elif args.command == "visual-audit":
            from shortdrama.media import visual_audit
            if not args.project_dir:
                raise Error("--project-dir is required for this command")
            directory = args.project_dir.resolve()
            path = (directory / args.file).resolve()
            if not path.is_file():
                raise Error("Missing video: " + str(path))
            with core.project_lock(directory):
                project = core.read_json(directory / "project.json")
                state = core.load_state(directory, project)
                shot = {}
                if args.shot:
                    _, sheet = core.load_inputs(directory, args.episode)
                    shot = next((s for s in sheet["shots"] if core.shot_key(s) == args.shot), None)
                    if shot is None:
                        take = state["operations"].get(args.shot, {})
                        if take.get("episode_id") == sheet.get("episode_id"):
                            shot = take.get("input")
                    if not shot:
                        raise Error("Unknown shot revision: " + args.shot)
                if args.mode:
                    shot["visual_audit"] = dict(shot.get("visual_audit", {}), mode=args.mode)
                if args.scene_id:
                    if not args.shot:
                        raise Error("--scene-id requires --shot")
                    shot.setdefault("visual_audit", {})["scene_id"] = args.scene_id
                if args.scene_file:
                    if args.shot:
                        raise Error("Use --scene-id for an authored shot")
                    plate = (directory / args.scene_file).resolve()
                    shot.setdefault("visual_audit", {})["scene"] = {
                        "id": plate.name, "file": str(plate), "sha256": core.sha256(plate)}
                episode = sheet.get("episode_id") if args.shot else None
                result = visual_audit.inspect_candidate(
                    directory, path, core.sha256(path), shot, state=state, episode=episode,
                )
                if result["status"] != "error" and (args.start_frame or args.end_frame is not None):
                    from shortdrama.media import scene_audit
                    plates = scene_audit.references(directory, state, episode, shot)
                    end = args.end_frame if args.end_frame is not None else result["frames"]
                    if end > result["frames"]:
                        raise Error("Cut exceeds decoded video")
                    result["cut"] = scene_audit.inspect_range(
                        directory, path, result["video_sha256"], plates, args.start_frame, end,
                        occlusion=visual_audit.settings(shot).get("occlusion")
                    )
        elif args.command == "timing":
            if not args.project_dir:
                raise Error("--project-dir is required for this command")
            project = core.read_json(args.project_dir / "project.json")
            script = (args.project_dir / args.script).read_text(encoding="utf-8")
            result = timing_plan(project, script, args.target_seconds)
        elif args.command == "review-pack":
            if not args.project_dir:
                raise Error("--project-dir is required for this command")
            directory = args.project_dir.resolve()
            with core.project_lock(directory):
                _, episode = core.load_inputs(directory, args.episode)
                result = review_pack(directory, episode)
        else:
            if not args.project_dir:
                raise Error("--project-dir is required for this command")
            directory = args.project_dir.resolve()
            with core.project_lock(directory):
                project, episode = core.load_inputs(directory, args.episode)
                shots_path = core.episode_path(directory, args.episode)
                state = core.load_state(directory, project)
                if args.command == "storyboard":
                    result = storyboard(directory, project, episode)
                elif args.command == "render":
                    result = render(directory, project, episode, state, args.mode, args.size, args.fps, args.music, args.music_volume,
                                    args.burn_subtitles, args.narration_gain_db)
                elif args.command == "package":
                    result = package(directory, project, args.render_dir)
                else:
                    shot = core.choose_shot(episode, args.shot, args.revision)
                    if args.command == "import":
                        result = import_media(directory, episode, state, shot, args.file.resolve(), args.kind, args.source, shots_path)
                    elif args.command == "select":
                        result = select(directory, state, shot, args.note)
                    elif args.command == "revise":
                        result = revise(directory, episode, shot, args.to, shots_path)
                    else:
                        result = narration(directory, episode, state, shot, args.voice, shots_path)
        print(json.dumps(result, ensure_ascii=False, indent=2, allow_nan=False))
        if args.command == "audit" and not result["passed_media_limits"]:
            return 2
        if args.command == "visual-audit" and result["status"] == "error":
            return 2
        if args.command == "inspect" and not result["passed_checks"]:
            return 2
        return 0
    except (Error, OSError) as exc:
        print("production: " + str(exc), file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
