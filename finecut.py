"""Frame-addressed episode edits made from reviewed local sources."""
import hashlib
import json
import tempfile
from fractions import Fraction
from pathlib import Path

import production as media
import workflow as core

Error = core.WorkflowError
RATE = 48000
STRIDE = 4  # stereo 16-bit PCM


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def track_record(episode, shot, info, track, start, end, note):
    """A track receipt grants only the named half-open interval on these exact bytes."""
    core.identifier(episode.get("episode_id"), "episode")
    if track not in ("audio", "video") or not isinstance(note, str) or not note.strip():
        raise Error("Track approval requires a track and playback evidence")
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= info["video_frames"]
            or not info[track + "_codec"]):
        raise Error("Track or frame range is unavailable in this take")
    record = {"episode_id": episode["episode_id"], "shot": core.shot_key(shot), "tracks": [track],
              "file": info["file"], "sha256": info["sha256"], "frames": [start, end],
              "kind": "video", "note": note.strip()}
    key = record["shot"] + "/" + track + "/" + digest(record)[:16]
    return key, record


def review_track(directory, state, episode, shot, track, start, end, note):
    source = media.local_result(directory, state, shot)
    info = media.inspect_media(source["file"], "video", decode=True, count_frames=True)
    if source["sha256"] != info["sha256"]:
        raise Error("Original changed while reviewing the track")
    key, record = track_record(episode, shot, info, track, start, end, note)
    collection = state.setdefault("edit_tracks", {}).setdefault(episode["episode_id"], {})
    if key not in collection:
        collection[key] = dict(record, at=core.timestamp())
        core.write_state(directory, state)
    return dict(collection[key], source=key)


def audio_clock(path):
    data = media.probe_json(path, "-select_streams", "a:0", "-show_entries",
                            "stream=sample_rate,duration_ts,time_base")
    try:
        track = data["streams"][0]
        rate = int(track["sample_rate"])
        samples = round(int(track["duration_ts"]) * Fraction(track["time_base"]) * rate)
        if samples <= 0 or rate <= 0:
            raise ValueError()
        return rate, samples
    except (ValueError, IndexError, KeyError, TypeError, ZeroDivisionError) as exc:
        raise Error("Cannot establish the narration's sample clock: " + str(path)) from exc


def sources(episode, state, delivery):
    root = Path(delivery["directory"])
    manifest = root / "manifest.json"
    media.verified({"file": str(manifest), "sha256": delivery["manifest_sha256"]})
    files = core.read_json(manifest)["files"]
    media.verified({"file": str(root / "render.json"), "sha256": files["render.json"]})
    rough = core.read_json(root / "render.json")
    core.identifier(episode.get("episode_id"), "episode")
    ep = episode["episode_id"]
    if rough["episode_id"] != ep or rough["project_id"] != episode["project_id"]:
        raise Error("Rough cut belongs to another project or episode")
    bank = {}
    for shot in episode["shots"]:
        key = core.shot_key(shot)
        review = state.get("reviews", {}).get(key, {})
        if review.get("decision") == "approve":
            tracks = ["video"] if review.get("has_audio") is False else ["video", "audio"]
            bank[key] = {"shot": key, "kind": "video", "tracks": tracks,
                         "file": review["file"], "sha256": review["sha256"], "review_id": review["id"],
                         "frames": [review["start_frame"], review["end_frame"]]}
    for source in rough["sources"]:
        key = source["key"]
        info = source["media"]
        if source["still"]:
            bank[key] = {"shot": key, "kind": "image", "tracks": ["video"], "file": info["file"],
                         "sha256": info["sha256"], "frames": [0, round(source["duration"] * rough["fps"])]}
        else:
            if (key not in bank or bank[key]["sha256"] != info["sha256"]
                    or bank[key]["frames"] != source["cut_frames"]):
                raise Error("Reviewed take differs from the base package: " + key)
            if not info["audio_codec"]:
                bank[key]["tracks"] = ["video"]
        audio = source.get("audio")
        if audio:
            rate, samples = audio_clock(Path(audio["file"]))
            bank[key + "/narration"] = {"shot": key, "kind": "audio", "tracks": ["audio"], "file": audio["file"],
                                        "sha256": audio["sha256"], "samples": [0, samples], "rate": rate}
    keys = {core.shot_key(s) for s in episode["shots"]}
    bank.update({k: v for k, v in state.get("edit_tracks", {}).get(ep, {}).items() if v["shot"] in keys})
    return bank, rough


def resolve(ref, track, bank, fps, clocks, used):
    if not isinstance(ref, dict) or not isinstance(ref.get("source"), str):
        raise Error(track + " needs a reviewed source and a half-open interval")
    name = ref["source"]
    source = bank.get(name)
    if not source or track not in source["tracks"]:
        raise Error("Unapproved source for " + track + ": " + name)
    unit = "samples" if source["kind"] == "audio" else "frames"
    span = ref.get(unit)
    if (set(ref) != {"source", unit} or not isinstance(span, list) or len(span) != 2
            or any(type(n) is not int for n in span)
            or not source[unit][0] <= span[0] < span[1] <= source[unit][1]):
        raise Error(name + ": interval exceeds the approved " + unit)
    if name not in used:
        media.verified(source)
        used[name] = source
    if source["kind"] == "video":
        path = Path(source["file"])
        if path not in clocks:
            clocks[path] = media.frame_positions(path)
        begin, end = media.frame_interval(clocks[path], *span)
    else:
        rate = source.get("rate", fps)
        begin, end = (Fraction(n, rate) for n in span)
    return begin, end


def plan(timeline, bank, rough):
    ep, fps = rough["episode_id"], rough["fps"]
    if not isinstance(timeline, dict) or timeline.get("episode_id") != ep:
        raise Error("Executable timeline must identify this episode")
    cuts = timeline.get("cuts")
    if not isinstance(cuts, list) or not cuts:
        raise Error("Executable timeline requires ordered cuts")
    if set(timeline) - {"episode_id", "cuts"}:
        raise Error("Unsupported executable timeline fields")
    ready, used, clocks = [], {}, {}
    elapsed, frame = Fraction(0), 0
    for i, cut in enumerate(cuts, 1):
        if not isinstance(cut, dict) or set(cut) - {"video", "audio", "subtitle"}:
            raise Error("Invalid timeline cut " + str(i))
        video, audio = cut.get("video"), cut.get("audio")
        start, end = resolve(video, "video", bank, fps, clocks, used)
        elapsed += end - start
        stop = round(elapsed * fps)
        if stop <= frame:
            raise Error("Cut is shorter than one output frame: " + str(i))
        subtitle = cut.get("subtitle", "")
        if not isinstance(subtitle, str):
            raise Error("Cut subtitle must be text")
        row = {"video": video, "audio": audio, "subtitle": subtitle.strip(),
               "output_frames": [frame, stop], "output_samples": [round(Fraction(n * RATE, fps)) for n in (frame, stop)]}
        if audio != "silence":
            if audio == "original":
                audio = video
            a, b = resolve(audio, "audio", bank, fps, clocks, used)
            if abs((b - a) - (end - start)) > Fraction(1, 2 * fps):
                raise Error("Audio and picture intervals differ in duration at cut " + str(i))
            row.update(audio=audio, source_audio_samples_48k=[round(a * RATE), round(b * RATE)])
        ready.append(row)
        frame = stop
    return ready, used


def render_picture(source, span, count, width, height, fps, target):
    args = [media.tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror"]
    if source["kind"] == "image":
        args += ["-loop", "1", "-framerate", str(fps)]
    args += ["-i", source["file"], "-map", "0:v:0", "-an"]
    filters = []
    if source["kind"] != "image":
        filters += [f"trim=start_frame={span[0]}:end_frame={span[1]}", "setpts=PTS-STARTPTS",
                    "tpad=stop_mode=clone:stop=-1"]
    filters += [f"fps={fps}", f"scale={width}:{height}:force_original_aspect_ratio=decrease",
                f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2", "setsar=1", "format=yuv420p"]
    media.execute(args + ["-vf", ",".join(filters), "-frames:v", str(count), "-c:v", "libx264", "-crf", "18",
                          "-preset", "fast", "-bf", "0", "-video_track_timescale", str(fps * 1000), str(target)])


def write_sound(row, used, decoded, temp, output):
    count = row["output_samples"][1] - row["output_samples"][0]
    if row["audio"] == "silence":
        output.write(bytes(count * STRIDE))
        return
    source = used[row["audio"]["source"]]
    path = source["file"]
    if path not in decoded:
        pcm = temp / ("source-%d.pcm" % len(decoded))
        media.execute([media.tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-i", path, "-map", "0:a:0",
                       "-af", f"aresample={RATE}:async=1:first_pts=0", "-ar", str(RATE), "-ac", "2",
                       "-f", "s16le", str(pcm)])
        decoded[path] = pcm
    first, end = row["source_audio_samples_48k"]
    if first < 0 or end * STRIDE > decoded[path].stat().st_size:
        raise Error("Chosen sound exceeds decoded audio: " + row["audio"]["source"])
    # The cut is on the output frame grid. Never read beyond the selected source interval.
    take = min(count, end - first)
    with decoded[path].open("rb") as stream:
        stream.seek(first * STRIDE)
        sound = stream.read(take * STRIDE)
    if len(sound) != take * STRIDE:
        raise Error("Incomplete source audio")
    output.write(sound)
    output.write(bytes((count - take) * STRIDE))
    row["audio_alignment_samples"] = count - (end - first)


def compose(folder, cuts, used, rough):
    fps = rough["fps"]
    width, height = rough["video"]["width"], rough["video"]["height"]
    with tempfile.TemporaryDirectory(dir=folder) as scratch:
        temp = Path(scratch)
        concat, cues, decoded = [], [], {}
        sound = temp / "sound.pcm"
        with sound.open("wb") as pcm:
            for i, row in enumerate(cuts):
                ref = row["video"]
                begin, end = row["output_frames"]
                file = f"{i:04}.mp4"
                render_picture(used[ref["source"]], ref["frames"], end - begin, width, height, fps, temp / file)
                concat += ["file " + file, "duration %.9f" % ((end - begin) / fps)]
                write_sound(row, used, decoded, temp, pcm)
                if row["subtitle"]:
                    cues.append("{}\n{} --> {}\n{}\n".format(len(cues) + 1, media.srt_time(Fraction(begin, fps)),
                                                            media.srt_time(Fraction(end, fps)), row["subtitle"]))
        (temp / "concat.txt").write_text("\n".join(concat) + "\n", encoding="utf-8")
        (folder / "subtitles.srt").write_text("\n".join(cues), encoding="utf-8")
        media.execute([media.tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-f", "concat", "-safe", "1",
                       "-i", str(temp / "concat.txt"), "-f", "s16le", "-ar", str(RATE), "-ac", "2", "-i", str(sound),
                       "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", "aac", "-b:a", "192k",
                       "-video_track_timescale", str(fps), "-movie_timescale", str(fps * RATE), "-movflags", "+faststart",
                       str(folder / "video.mp4")])
    frames = cuts[-1]["output_frames"][1]
    info = media.inspect_export(folder / "video.mp4", expected_frames=frames)
    positions = media.frame_positions(folder / "video.mp4")
    if (not info["passed_checks"] or not info["audio_codec"] or len(positions) != frames + 1
            or any(t != Fraction(i, fps) for i, t in enumerate(positions))
            or info["audio_end_seconds"] is None or abs(info["audio_end_seconds"] - frames / fps) > 1 / RATE + .000001):
        raise Error("Fine cut failed its video-frame or audio-clock check")
    return info


def render(directory, project, episode, state, delivery, edit):
    if not isinstance(edit, dict) or edit.get("base_manifest_sha256") != delivery["manifest_sha256"]:
        raise Error("Editing candidate belongs to a different review package")
    if "video" in edit or "subtitles" in edit:
        raise Error("Executable edits produce their own MP4 and SRT")
    if not isinstance(edit.get("edit_notes"), str) or not edit["edit_notes"].strip():
        raise Error("Supply edit_notes with the cut decisions")
    timeline = edit.get("timeline")
    document = None
    if isinstance(timeline, str):
        path = (directory / timeline).resolve()
        if not path.is_file():
            raise Error("Missing executable timeline: " + str(path))
        document = {"file": str(path), "sha256": core.sha256(path)}
        timeline = core.read_json(path)
    bank, rough = sources(episode, state, delivery)
    cuts, used = plan(timeline, bank, rough)
    if "sources" in edit and edit["sources"] != used:
        raise Error("Source versions differ from the saved fine cut")
    base = delivery["manifest_sha256"]
    signature = digest([base, timeline, used, edit["edit_notes"]])
    parent = directory / "role-work" / episode["episode_id"] / "fine-cuts"
    parent.mkdir(parents=True, exist_ok=True)
    folder = parent / signature
    # Caller holds the project lock. Keep prior exports if a file was changed after delivery.
    files_to_check = ("timeline.json", "video.mp4", "subtitles.srt")
    attempt = 1
    while folder.exists():
        receipt = folder / "receipt.json"
        if receipt.is_file():
            try:
                saved = core.read_json(receipt)
            except Error:
                saved = {}
            hashes = saved.get("files")
            if (saved.get("signature") == signature and isinstance(hashes, dict)
                    and set(hashes) == set(files_to_check) and saved.get("frames") == cuts[-1]["output_frames"][1]
                    and all((folder / k).is_file() and core.sha256(folder / k) == hashes[k] for k in files_to_check)):
                break
        attempt += 1
        folder = parent / f"{signature}-{attempt}"
    else:
        with tempfile.TemporaryDirectory(dir=parent) as work:
            pending = Path(work) / "candidate"
            pending.mkdir()
            info = compose(pending, cuts, used, rough)
            for source in used.values():
                media.verified(source)
            media.write_json(pending / "timeline.json", {"episode_id": episode["episode_id"], "project_id": project["project_id"],
                             "base_manifest_sha256": base, "fps": rough["fps"], "audio_rate": RATE, "edit_notes": edit["edit_notes"],
                             "frames": info["video_frames"], "seconds": info["duration"], "cuts": cuts,
                             "sources": used, "timeline": timeline})
            files = {k: core.sha256(pending / k) for k in files_to_check}
            media.write_json(pending / "receipt.json", {"signature": signature, "files": files, "frames": info["video_frames"],
                             "seconds": info["duration"]})
            pending.rename(folder)
    saved = core.read_json(folder / "receipt.json")
    details = {"video": str(folder / "video.mp4"), "video_sha256": saved["files"]["video.mp4"],
               "subtitles": str(folder / "subtitles.srt"), "timeline": str(folder / "timeline.json"),
               "receipt": str(folder / "receipt.json"), "frames": saved["frames"], "seconds": saved["seconds"],
               "target_seconds": project.get("episode_target_seconds"), "cuts": len(cuts)}
    refs = [{"file": str(folder / k), "sha256": v} for k, v in saved["files"].items()]
    refs.append({"file": details["receipt"], "sha256": core.sha256(folder / "receipt.json")})
    refs.extend({"file": file, "sha256": sha} for file, sha in sorted({(r["file"], r["sha256"]) for r in used.values()}))
    if document:
        media.verified(document)
        refs.append(document)
    return details, refs
