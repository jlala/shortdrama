"""Frame-scoped dialogue repairs on an existing episode master."""
import hashlib
from fractions import Fraction
from pathlib import Path
import tempfile

from shortdrama.core import production as media
from shortdrama.core import workflow as core

Error = core.WorkflowError


def audio_format(path):
    data = media.probe_json(path, "-show_entries",
                            "format=start_time:stream=index,codec_type,sample_rate,channels,channel_layout,start_pts,duration_ts,time_base")
    audio = next((s for s in data["streams"] if s.get("codec_type") == "audio"), None)
    if audio is None:
        raise Error("Dialogue repair needs an existing dialogue track")
    try:
        rate = int(audio["sample_rate"])
        scale = Fraction(audio["time_base"])
        absolute_start = int(audio["start_pts"]) * scale
        samples = round(int(audio["duration_ts"]) * scale * rate)
        origin = Fraction(data["format"].get("start_time", "0"))
        if rate <= 0 or samples <= 0 or int(audio["channels"]) < 1:
            raise ValueError()
    except (KeyError, ValueError, ZeroDivisionError) as exc:
        raise Error("Cannot establish the source audio sample clock") from exc
    return {"rate": rate, "channels": int(audio["channels"]), "layout": audio.get("channel_layout"),
            "samples": samples, "offset": absolute_start - origin, "start": absolute_start,
            "index": audio["index"], "streams": data["streams"]}


def decode(path, dest, fmt):
    args = [media.tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-i", str(path), "-map", "0:a:0",
            "-ar", str(fmt["rate"]), "-ac", str(fmt["channels"])]
    if fmt["layout"] and fmt["layout"] != "unknown":
        args += ["-channel_layout", fmt["layout"]]
    media.execute(args + ["-c:a", "pcm_s24le", "-f", "s24le", str(dest)])


def region(file, start, end, output=None):
    remaining = end - start
    result = hashlib.sha256()
    with file.open("rb") as src:
        src.seek(start)
        while remaining:
            chunk = src.read(min(remaining, 1024 * 1024))
            if not chunk:
                raise Error("Decoded audio ends before the declared edit boundary")
            remaining -= len(chunk)
            result.update(chunk)
            if output is not None:
                output.write(chunk)
    return result.hexdigest()


def verify_or_render(directory, change, candidate=None, replacement=None, source_sample=None):
    """Compare the presented audio sample ranges; codec padding is outside the presentation."""
    base = Path(change["base"]["file"])
    fmt = audio_format(base)
    rate, stride = fmt["rate"], fmt["channels"] * 3
    first, end = [round((Fraction(str(t)) - fmt["offset"]) * rate) for t in change["seconds"]]
    if not 0 <= first < end <= fmt["samples"]:
        raise Error("Dialogue frame range exceeds the source audio presentation")
    cuts = (0, first * stride, end * stride, fmt["samples"] * stride)
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory) as tmp:
        tmp = Path(tmp)
        original = tmp / "base.pcm"
        decode(base, original, fmt)
        if replacement is not None:
            segment = tmp / "line.pcm"
            decode(replacement, segment, fmt)
            if source_sample is not None and (type(source_sample) is not int or source_sample < 0):
                raise Error("replacement_start_sample must be a nonnegative integer")
            span = cuts[2] - cuts[1]
            offset = (source_sample or 0) * stride
            if source_sample is None and segment.stat().st_size != span:
                # AAC can decode extra padding after its declared presentation.
                source_fmt = audio_format(replacement)
                if round(Fraction(source_fmt["samples"] * rate, source_fmt["rate"])) == end - first:
                    source_sample = 0
            if segment.stat().st_size < offset + span or (source_sample is None and segment.stat().st_size != span):
                raise Error("Supply the mixed replacement for exactly {} samples at {} Hz".format(end-first, rate))
            mixed = tmp / "mix.pcm"
            with mixed.open("wb") as out:
                region(original, cuts[0], cuts[1], out)
                region(segment, offset, offset + span, out)
                region(original, cuts[2], cuts[3], out)
            command = [media.tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-copyts", "-i", str(base),
                       "-f", "s24le", "-ar", str(rate), "-ac", str(fmt["channels"])]
            if fmt["layout"] and fmt["layout"] != "unknown":
                command += ["-channel_layout", fmt["layout"]]
            command += ["-itsoffset", str(float(fmt["start"])), "-i", str(mixed)]
            for stream in fmt["streams"]:
                command += ["-map", "1:a:0" if stream["index"] == fmt["index"] else "0:" + str(stream["index"])]
            candidate = tmp / "candidate.mp4"
            media.execute(command + ["-map_metadata", "0", "-map_chapters", "0", "-c", "copy", "-c:a:0", "alac",
                                     "-avoid_negative_ts", "disabled", "-movflags", "+faststart", str(candidate)])
        if candidate is None or candidate.suffix.lower() != ".mp4" or candidate.resolve() == base.resolve():
            raise Error("Submit a new dialogue candidate separately from the base")
        check = media.inspect_export(candidate, expected_frames=change["base"]["frames"], keep_video_from=base)
        if not check["passed_checks"]:
            raise Error("Dialogue candidate changed the picture: " + ", ".join(check["problems"]))
        other = audio_format(candidate)
        clock = ("rate", "channels", "layout", "samples", "offset")
        if any(fmt[k] != other[k] for k in clock):
            raise Error("Dialogue candidate changed the audio format, alignment or duration")
        if [s["codec_type"] for s in fmt["streams"]] != [s["codec_type"] for s in other["streams"]]:
            raise Error("Dialogue candidate changed the set of media streams")
        # Secondary audio, subtitle and data tracks are outside this edit.
        primary_video = media.probe_json(base, "-select_streams", "V:0", "-show_entries", "stream=index")["streams"][0]["index"]
        for s in fmt["streams"]:
            if s["index"] not in (fmt["index"], primary_video):
                spec = str(s["index"])
                if media.packet_track(base, "stream", spec) != media.packet_track(candidate, "stream", spec):
                    raise Error("Dialogue candidate changed an unrelated stream")
        output = tmp / "candidate.pcm"
        decode(candidate, output, other)
        same = [region(original, a, b) == region(output, a, b) for a, b in zip(cuts, cuts[1:])]
        if not same[0] or not same[2]:
            raise Error("Audio changed outside the requested dialogue range")
        if same[1]:
            raise Error("The target dialogue audio is unchanged")
        if replacement is not None:
            target = directory / (check["sha256"] + ".mp4")
            if target.exists():
                if core.sha256(target) != check["sha256"]:
                    raise Error("A previously registered repair candidate was modified")
            else:
                candidate.replace(target)
            candidate = target
        return {"video": str(candidate), "video_sha256": check["sha256"], "frames": check["video_frames"],
                "seconds": check["duration"], "base_video_sha256": change["base"]["sha256"],
                "frame_range": change["frame_range"], "sample_range": [first, end], "sample_rate": rate,
                "preserved_video": True, "preserved_outside_audio": True}
