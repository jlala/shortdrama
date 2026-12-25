"""Create a reproducible lettered edition without changing approved cuts or audio."""
from fractions import Fraction
from math import lcm
from pathlib import Path
import re
import shutil
import tempfile

from shortdrama.core import production as media, workflow as core
from shortdrama.media import finecut

Error = core.WorkflowError


def reference(path):
    return {"file": str(path.resolve()), "sha256": core.sha256(path)}


def _clock(text):
    match = re.fullmatch(r"(\d+):([0-5]\d):([0-5]\d)\.(\d\d)", text.strip())
    if not match:
        raise Error("Invalid ASS cue time: " + text)
    h, m, s, cs = map(int, match.groups())
    return Fraction((h * 3600 + m * 60 + s) * 100 + cs, 100)


def captions(ass, seconds, style):
    """The ASS dialogue layer is authoritative; never burn a second subtitle layer."""
    events, cues = 0, []
    for line in ass.splitlines():
        if not line.startswith("Dialogue:"):
            continue
        fields = line.split(",", 9)
        if len(fields) != 10:
            raise Error("Malformed ASS dialogue")
        start, stop = map(_clock, fields[1:3])
        if not start < stop <= seconds + Fraction(1, 200):
            raise Error("ASS event outside the master or empty")
        events += 1
        if fields[3].strip() == style:
            text = re.sub(r"\{[^}]*\}", "", fields[9]).replace(r"\N", "\n").strip()
            if not text:
                raise Error("Empty subtitle")
            cues.append((start, stop, text))
    if not events:
        raise Error("No ASS events")
    return "\n".join(f"{i}\n{media.srt_time(a)} --> {media.srt_time(b)}\n{text}\n"
                     for i, (a, b, text) in enumerate(sorted(cues), 1))


def frame_hashes(path):
    output = media.execute([media.tool("ffmpeg"), "-v", "error", "-xerror", "-i", str(path),
                            "-map", "0:V:0", "-fps_mode", "passthrough", "-f", "framehash", "-"])
    return [row.rsplit(",", 1)[-1].strip() for row in output.splitlines() if row and row[0] != "#"]


def check_conform(source, cuts, fps):
    """Accept a lossless local reassembly only when every approved picture matches."""
    frames = frame_hashes(source)
    if media.frame_positions(source) != [Fraction(i, fps) for i in range(len(frames)+1)]:
        raise Error("Conformed master must follow the project frame clock")
    if len(frames) != cuts[-1]["output_frames"][1]:
        raise Error("Conformed master has the wrong duration")
    for cut in cuts:
        start, end = cut["source_frames"]
        a, b = cut["output_frames"]
        if frame_hashes(media.verified(cut))[start:end] != frames[a:b]:
            raise Error("Unreviewed picture change in " + cut["shot"])


def render(directory, episode, state, delivery, cards, *, base=None, source=None, style="Sub"):
    """Caller holds project lock. Persist an independent candidate, never replace a review package."""
    ep = episode["episode_id"]
    core.identifier(ep, "episode")
    folder = Path(delivery["directory"])
    timeline = Path(base["timeline"]) if base else folder / "render.json"
    clean = Path(base["video"]) if base else folder / "video.mp4"
    info = media.inspect_media(clean, "video", decode=True, count_frames=True)
    report = finecut.audit_candidate(directory, episode, state, delivery, timeline, info)
    finecut.require_approved_cut(report)
    fps = core.read_json(timeline)["fps"]
    if source:
        if base:
            raise Error("Choose either a conformed master or an executable edit")
        registered = episode.get("local_master")
        if not registered or media.verified(registered) != (directory / source).resolve():
            raise Error("Use conform to register the exact original master and audio first")
        clean = finecut.source_path(directory, str(source))
        check_conform(clean, report["cuts"], fps)
    cards = finecut.source_path(directory, str(cards))
    if cards.suffix.lower() != ".ass":
        raise Error("Expected a project ASS file")
    original = reference(clean)
    if source and original["sha256"] != episode["local_master"]["sha256"]:
        raise Error("Local master changed during conformance check")
    card_ref = reference(cards)
    ass = cards.read_bytes()
    media.verified(card_ref)
    srt = captions(ass.decode("utf-8-sig"), Fraction(info["video_frames"], fps), style)
    font, family = media.subtitle_font()
    fonts = [font]
    bold = font.with_name(font.name.replace("Regular", "Bold"))
    if bold != font and bold.is_file():
        fonts.append(bold)
    basis = dict(episode_id=ep, base_manifest_sha256=delivery["manifest_sha256"],
                 timeline=reference(timeline), base_video=reference(Path(info["file"])),
                 clean=original, cards=card_ref, style=style, fonts=[reference(f) for f in fonts])
    signature = finecut.digest(basis)
    registry = state.setdefault("master_candidates", {})
    for item in registry.get(ep, {}).values():
        if item["signature"] == signature:
            verify(item)
            return item["details"]
    parent = directory / "out" / ep
    parent.mkdir(parents=True, exist_ok=True)
    dest = parent / ("candidate-" + signature)
    if dest.exists():
        raise Error("Unregistered master directory already exists: " + str(dest))
    with tempfile.TemporaryDirectory(dir=parent) as scratch:
        tmp = Path(scratch)
        (tmp / "fonts").mkdir()
        for path in fonts:
            shutil.copyfile(path, tmp / "fonts" / path.name)
        (tmp / "cards.ass").write_bytes(ass)
        (tmp / "dialogue.srt").write_text(srt, encoding="utf-8")
        ff = media.tool("ffmpeg")
        filters = "ass=cards.ass:fontsdir=fonts"
        if not srt:
            sidecar = Path(base["subtitles"]) if base else folder / "subtitles.srt"
            if sidecar.read_bytes().strip():
                shutil.copyfile(sidecar, tmp / "dialogue.srt")
                filters += ",subtitles=dialogue.srt:fontsdir=fonts:force_style='FontName=" + family + "'"
        media.execute([ff, "-nostdin", "-v", "warning", "-xerror", "-i", str(clean), "-map", "0:v:0",
                       "-an", "-vf", filters, "-c:v", "libx264", "-crf", "13", "-preset", "fast",
                       "-fps_mode", "passthrough", "picture.mp4"], cwd=tmp, reject_missing_glyphs=True)
        rate = int(media.probe_json(clean, "-select_streams", "a:0", "-show_entries",
                                    "stream=sample_rate")["streams"][0]["sample_rate"])
        media.execute([ff, "-nostdin", "-v", "error", "-i", "picture.mp4", "-i", str(clean),
                       "-map", "0:v:0", "-map", "1:a:0", "-c", "copy", "-movie_timescale", str(lcm(fps, rate)), "-movflags", "+faststart",
                       "video.mp4"], cwd=tmp)
        (tmp / "picture.mp4").unlink()
        shutil.rmtree(tmp / "fonts")
        video = tmp / "video.mp4"
        result = media.inspect_export(video, expected_frames=info["video_frames"], keep_audio_from=clean)
        if not result["passed_checks"] or media.frame_positions(video) != media.frame_positions(clean):
            raise Error("Lettered edit changed the picture clock or audio packets")
        for ref in [original, basis["timeline"], basis["base_video"], basis["cards"], *basis["fonts"]]:
            media.verified(ref)
        manifest = dict(basis, project_id=episode["project_id"], cuts=report["cuts"], fps=fps,
                        frames=info["video_frames"], video_sha256=result["sha256"], checks=result["checks"])
        media.write_json(tmp / "timeline.json", manifest)
        hashes = {p.name: core.sha256(p) for p in tmp.iterdir()}
        if result["sha256"] in registry.get(ep, {}):
            raise Error("Identical output already has a different timeline; retain the existing receipt")
        tmp.rename(dest)
    files = {name: {"file": str(dest / name), "sha256": value} for name, value in hashes.items()}
    details = dict(video=str(dest / "video.mp4"), video_sha256=result["sha256"], frames=info["video_frames"],
                   seconds=result["duration"], timeline=str(dest / "timeline.json"),
                   subtitles=str(dest / "dialogue.srt"), cards=str(dest / "cards.ass"))
    registry.setdefault(ep, {})[result["sha256"]] = dict(signature=signature, details=details, files=files,
                                                         base_manifest_sha256=delivery["manifest_sha256"])
    core.write_state(directory, state)
    return details


def verify(item):
    for ref in item["files"].values():
        media.verified(ref)
    return core.read_json(Path(item["files"]["timeline.json"]["file"]))


def audit(directory, episode, state, item, info):
    manifest = verify(item)
    if (manifest["video_sha256"] != info["sha256"] or manifest["frames"] != info["video_frames"]
            or manifest["episode_id"] != episode["episode_id"]
            or manifest["base_manifest_sha256"] != item["base_manifest_sha256"]):
        raise Error("Master no longer matches the rendered edition")
    delivery = next((r for r in state["assemblies"].values()
                     if r["manifest_sha256"] == manifest["base_manifest_sha256"]
                     and r["episode_id"] == episode["episode_id"]), None)
    if delivery is None:
        raise Error("Missing base assembly")
    original = media.verified(manifest["clean"])
    timeline = media.verified(manifest["timeline"])
    base = media.inspect_media(media.verified(manifest["base_video"]), "video", count_frames=True)
    report = finecut.audit_candidate(directory, episode, state, delivery, timeline, base)
    finecut.require_approved_cut(report)
    if (manifest["cuts"] != report["cuts"] or media.packet_track(original, "audio")
            != media.packet_track(Path(info["file"]), "audio")):
        raise Error("Master cuts or audio changed")
    return report


def archive(directory, ep, version, item, entry, stamp):
    """Archive the confirmed bytes and attachments together without replacing an older delivery."""
    root = directory / "out" / ep
    dest = root / ("final-" + version)
    files = dict(item["files"])
    files["tail.png"] = {"file": entry["tail"], "sha256": entry["tail_sha256"]}
    files["handoff.json"] = {"file": stamp["file"], "sha256": stamp["sha256"]}
    proof = {"episode_id": ep, "version": version, "note": entry["note"],
             "frames": entry["frames"], "last_frame": entry["last_frame"],
             "files": {name: ref["sha256"] for name, ref in files.items()}}
    if dest.exists():
        if core.read_json(dest / "lock.json") != proof:
            raise Error("Existing archive differs from the approved edition")
    else:
        with tempfile.TemporaryDirectory(dir=root) as work:
            tmp = Path(work) / "archive"
            tmp.mkdir()
            for name, ref in files.items():
                shutil.copyfile(media.verified(ref), tmp / name)
                if core.sha256(tmp / name) != ref["sha256"]:
                    raise Error("Changed while archiving: " + name)
            media.write_json(tmp / "lock.json", proof)
            tmp.rename(dest)
    refs = [reference(dest / "lock.json")]
    for name, sha in proof["files"].items():
        ref = {"file": str(dest / name), "sha256": sha}
        media.verified(ref)
        refs.append(ref)
    return refs
