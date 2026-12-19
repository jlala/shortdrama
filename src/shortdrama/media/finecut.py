"""Frame-addressed episode edits made from reviewed local sources."""
import hashlib
import json
import tempfile
from fractions import Fraction
from pathlib import Path

from shortdrama.core import production as media
from shortdrama.core import workflow as core

Error = core.WorkflowError
RATE = 48000
STRIDE = 4  # stereo 16-bit PCM


def digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def check_sound_interval(path, start, end):
    """Check contiguous decoded audio against the same presentation clock as the cut."""
    first, last = media.frame_interval(media.frame_positions(path), start, end)
    data = media.probe_json(path, "-select_streams", "a:0", "-show_entries",
                            "format=start_time:stream=time_base,sample_rate:frame=best_effort_timestamp,nb_samples",
                            timeout=600)
    try:
        stream = data["streams"][0]
        tick = Fraction(stream["time_base"])
        rate = int(stream["sample_rate"])
        offset = Fraction(data["format"].get("start_time", "0"))
        cursor = first
        tolerance = max(tick, Fraction(1, rate))
        for frame in data["frames"]:
            at = int(frame["best_effort_timestamp"]) * tick - offset
            if at > cursor + tolerance:
                break
            cursor = max(cursor, at + Fraction(int(frame["nb_samples"]), rate))
            if cursor >= last - tolerance:
                return
    except (KeyError, IndexError, ValueError, TypeError, ZeroDivisionError) as exc:
        raise Error("Cannot verify decoded audio timing") from exc
    raise Error("Decoded audio does not cover the reviewed frame interval")


def track_record(episode, shot, info, track, start, end, note):
    """A track receipt grants only the named half-open interval on these exact bytes."""
    core.identifier(episode.get("episode_id"), "episode")
    if track not in ("audio", "video") or not isinstance(note, str) or not note.strip():
        raise Error("Track approval requires a track and playback evidence")
    if (type(start) is not int or type(end) is not int or not 0 <= start < end <= info["video_frames"]
            or not info[track + "_codec"]):
        raise Error("Track or frame range is unavailable in this take")
    if track == "audio":
        check_sound_interval(Path(info["file"]), start, end)
    record = {"episode_id": episode["episode_id"], "shot": core.shot_key(shot), "tracks": [track],
              "file": info["file"], "sha256": info["sha256"], "frames": [start, end],
              "kind": "video", "note": note.strip()}
    key = record["shot"] + "/" + track + "/" + digest(record)[:16]
    return key, record


def picture_digest(path):
    """Hash native decoded frames including presentation timing, dimensions and pixel format."""
    frames = media.execute([media.tool("ffmpeg"), "-nostdin", "-v", "error", "-xerror", "-i", str(path),
                            "-map", "0:V:0", "-fps_mode", "passthrough", "-f", "framehash", "-"])
    lines = [line for line in frames.splitlines() if not line.startswith("#software")]
    if not any(line and not line.startswith("#") for line in lines):
        raise Error("No decoded picture frames")
    streams = media.probe_json(path, "-select_streams", "V:0", "-show_entries",
                               "stream=width,height,pix_fmt,color_range,color_space,color_transfer,color_primaries")
    return digest([streams["streams"], lines])


def review_track(directory, state, episode, shot, track, start, end, note, derivative=None):
    source = media.local_result(directory, state, shot)
    if derivative:
        if track != "audio" or episode["episode_id"] in state.get("current_final", {}):
            raise Error("Only an unlocked audio repair may inherit approved pictures")
        shot_id = core.shot_key(shot)
        base = state.get("reviews", {}).get(shot_id, {})
        if not core.approved_selection(directory, state, shot, base) or not base["start_frame"] <= start < end <= base["end_frame"]:
            raise Error("Audio repair requires a reviewed picture interval")
        path = source_path(directory, str(derivative))
        source = {"file": str(path), "sha256": core.sha256(path)}
        decoded = picture_digest(media.verified(base))
        if decoded != picture_digest(path):
            raise Error("Audio repair changed picture frames or timing")
    info = media.inspect_media(source["file"], "video", decode=True, count_frames=True)
    if source["sha256"] != info["sha256"]:
        raise Error("Original changed while reviewing the track")
    key, record = track_record(episode, shot, info, track, start, end, note)
    if derivative:
        record.update(tracks=["audio", "video"], parent_review=base["id"], parent_sha256=base["sha256"],
                      picture_digest=decoded, audio_packet_digest=digest(media.packet_track(path, "audio")))
        key = shot_id + "/audio-repair/" + digest(record)[:16]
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


def sources(episode, state, delivery, directory=Path(".")):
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
    active = required_pictures(episode)
    for shot in episode["shots"]:
        key = core.shot_key(shot)
        review = state.get("reviews", {}).get(key, {})
        if review.get("decision") == "approve":
            span = [review.get("start_frame"), review.get("end_frame")]
            if not review.get("file") or not review.get("sha256") or not frame_range(span):
                raise Error(key + ": approved take is missing its file, SHA-256 or frame range")
            if key in active and not core.approved_selection(directory, state, shot, review):
                raise Error(key + ": selected video differs from the approved take or is missing")
            tracks = ["video"] if review.get("has_audio") is False else ["video", "audio"]
            bank[key] = {"shot": key, "kind": "video", "tracks": tracks,
                         "file": review["file"], "sha256": review["sha256"], "review_id": review["id"],
                         "frames": span}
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
    for name, track in state.get("edit_tracks", {}).get(ep, {}).items():
        if track["shot"] not in keys:
            continue
        if "parent_review" in track:
            parent = bank.get(track["shot"], {})
            if (parent.get("review_id"), parent.get("sha256")) != (track["parent_review"], track["parent_sha256"]):
                continue
        bank[name] = track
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


def required_pictures(episode):
    return {core.shot_key(shot) for shot in core.batch_shots(episode)}


def check_picture_plan(cuts, used, episode):
    required = required_pictures(episode)
    pictures = set()
    for cut in cuts:
        name = cut["video"]["source"]
        source = used[name]
        shot = source["shot"]
        if shot in required:
            pictures.add(shot)
        elif source.get("tracks") != ["video"] or name == shot:
            raise Error(shot + ": picture revision is outside edit_order")
    if required - pictures:
        raise Error("Missing picture cuts for edit_order: " + ", ".join(sorted(required - pictures)))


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
            first, last = round(a * RATE), round(b * RATE)
            total_samples = row["output_samples"][1] - row["output_samples"][0]
            row.update(audio=audio, source_audio_samples_48k=[first, last],
                       audio_alignment_samples=total_samples - (last - first))
        ready.append(row)
        frame = stop
    return ready, used


def frame_range(value):
    return (isinstance(value, list) and len(value) == 2 and
            all(type(n) is int for n in value) and 0 <= value[0] < value[1])


def source_path(directory, name):
    if not isinstance(name, str) or not name.strip():
        raise Error("Missing source_file")
    raw = Path(name)
    path = (directory / raw).resolve()
    if not path.is_file() and not raw.is_absolute() and raw.parts[:1] == (directory.name,):
        path = (directory.parent / raw).resolve()
    if not path.is_relative_to(directory) or not path.is_file():
        raise Error("Source file is missing from the project: " + name)
    return path


def external_picture_cuts(directory, episode, timeline, bank, fps, master, *, historical=False):
    cuts = timeline.get("cuts")
    if not isinstance(cuts, list) or not cuts:
        raise Error("Final timeline needs picture cuts with shot, source_file, source_frames and output_frames")
    required = required_pictures(episode)
    problems, checked, pictures, sources_by_path, clocks = [], [], set(), {}, {}
    end = 0
    if (timeline.get("video_sha256") != master["sha256"]
            and not (historical and "video_sha256" not in timeline)):
        problems.append("Timeline SHA-256 must identify the exact candidate video")
    if timeline.get("fps") != fps or timeline.get("frames") != master["video_frames"]:
        problems.append("Timeline fps or frame count differs from the edit or actual candidate")
    for index, cut in enumerate(cuts, 1):
        shot = cut.get("shot") if isinstance(cut, dict) else None
        if not isinstance(shot, str) or shot not in required:
            problems.append(f"Cut {index}: {shot or 'missing shot'} is outside edit_order")
            continue
        pictures.add(shot)
        source, output = cut.get("source_frames"), cut.get("output_frames")
        if not frame_range(output) or output[0] != end or output[1] > master["video_frames"]:
            problems.append(shot + ": output_frames must continue the candidate without gaps or overlaps")
        if frame_range(output):
            end = output[1]
        if not frame_range(source):
            problems.append(shot + ": source_frames must be a nonempty half-open frame range")
            continue
        try:
            path = source_path(directory, cut.get("source_file"))
            if path not in sources_by_path:
                sources_by_path[path] = core.sha256(path)
            sha = sources_by_path[path]
        except (Error, OSError) as exc:
            problems.append(shot + ": " + str(exc))
            continue
        row = {"shot": shot, "file": str(path), "sha256": sha, "source_frames": source, "output_frames": output}
        checked.append(row)
        allowed = [r for r in bank.values() if r["shot"] == shot and "video" in r["tracks"] and r["sha256"] == sha]
        if historical and not allowed and shot in bank and bank[shot]["kind"] == "video":
            parent = bank[shot]
            decoded = picture_digest(media.verified(parent))
            if picture_digest(path) == decoded and core.sha256(path) == sha:
                allowed = [parent]
                row.update(picture_digest=decoded, parent_sha256=parent["sha256"], audio_review="unverified")
        if not allowed:
            problems.append(shot + ": actual picture source has no matching approved file SHA-256")
        elif not any(r["frames"][0] <= source[0] < source[1] <= r["frames"][1] for r in allowed):
            problems.append(shot + ": source_frames exceed the approved interval")
        if "source_sha256" in cut and cut["source_sha256"] != sha:
            problems.append(shot + ": source_sha256 differs from the file on disk")
        # Verify the clock even when a derivative lacks approval.
        try:
            if not allowed or any(r["kind"] == "video" for r in allowed):
                if path not in clocks:
                    clocks[path] = media.frame_positions(path)
                first, last = media.frame_interval(clocks[path], *source)
                duration = last - first
            else:
                duration = Fraction(source[1] - source[0], fps)
            speed = Fraction(str(cut.get("speed", 1)))
            if speed <= 0:
                raise ValueError()
            if frame_range(output) and abs(round(duration * fps / speed) - (output[1] - output[0])) > 1:
                problems.append(shot + ": source and output frame ranges differ at the declared speed")
        except Error as exc:
            problems.append(shot + ": " + str(exc))
        except (ValueError, ZeroDivisionError):
            problems.append(shot + ": speed must be a positive number")
    if required - pictures:
        problems.append("Missing picture cuts for edit_order: " + ", ".join(sorted(required - pictures)))
    if end != master["video_frames"]:
        problems.append("Output cuts do not cover the actual candidate frame count")
    return checked, problems


def audit_candidate(directory, episode, state, delivery, timeline_path, master, *, historical=False):
    bank, rough = sources(episode, state, delivery, directory)
    timeline = core.read_json(timeline_path)
    if (timeline.get("episode_id"), timeline.get("project_id")) != (episode["episode_id"], episode["project_id"]):
        raise Error("Timeline belongs to a different project or episode")
    if not master.get("video_frames"):
        raise Error("Cannot determine the candidate's actual frame count")
    if timeline.get("base_manifest_sha256", delivery["manifest_sha256"]) != delivery["manifest_sha256"]:
        raise Error("Timeline belongs to a different review package")
    warnings = []
    if timeline == rough:
        if master["sha256"] != rough["video"]["sha256"] or rough["mode"] != "rough-cut":
            raise Error("Only the exact rough-cut video may use the rough-cut render manifest")
        required = required_pictures(episode)
        keys = [r["key"] for r in rough["sources"]]
        if len(keys) != len(required) or set(keys) != required:
            raise Error("Rough-cut sources differ from edit_order")
        checked = []
        end = 0
        for source in rough["sources"]:
            key = source["key"]
            ref = bank[key]
            path = media.verified(ref)
            if ref["kind"] == "video":
                media.frame_interval(media.frame_positions(path), *ref["frames"])
            stop = end + round(source["duration"] * rough["fps"])
            checked.append({"shot": key, "file": str(path), "sha256": ref["sha256"], "source_frames": ref["frames"],
                            "output_frames": [end, stop]})
            end = stop
        if end != master["video_frames"]:
            raise Error("Rough-cut source ranges do not match the candidate frame count")
        problems = []
    elif isinstance(timeline.get("timeline"), dict):
        cuts, used = plan(timeline["timeline"], bank, rough)
        check_picture_plan(cuts, used, episode)
        files = core.read_json(timeline_path.with_name("receipt.json")).get("files", {})
        if (not isinstance(files, dict) or files.get("timeline.json") != core.sha256(timeline_path)
                or files.get("video.mp4") != master["sha256"]
                or timeline.get("cuts") != cuts or timeline.get("sources") != used
                or timeline.get("fps") != rough["fps"]
                or timeline.get("frames") != master["video_frames"]
                or cuts[-1]["output_frames"][1] != master["video_frames"]):
            raise Error("Fine-cut timeline does not match the approved files, frame ranges or candidate")
        checked = [
            {"shot": used[cut["video"]["source"]]["shot"], "file": used[cut["video"]["source"]]["file"],
             "sha256": used[cut["video"]["source"]]["sha256"], "source_frames": cut["video"]["frames"],
             "output_frames": cut["output_frames"]} for cut in cuts
        ]
        problems = []
    else:
        checked, problems = external_picture_cuts(directory, episode, timeline, bank, rough["fps"], master, historical=historical)
        if historical and "video_sha256" not in timeline:
            warnings.append("Historical timeline has no video checksum. Verified signed timeline and pinned master separately.")
        warnings.extend(row["shot"] + ": identical decoded pictures only, derivative audio approval unverified"
                        for row in checked if row.get("audio_review"))
    return {"episode": episode["episode_id"], "frames": master["video_frames"], "cuts": checked,
            "problems": problems, "passed_checks": not problems, "warnings": warnings}


def require_approved_cut(report):
    if report["problems"]:
        raise Error("Picture timeline check failed: " + " | ".join(report["problems"]))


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
    bank, rough = sources(episode, state, delivery, directory)
    cuts, used = plan(timeline, bank, rough)
    check_picture_plan(cuts, used, episode)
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
