"""Offline frame-0 vs approved opening keyframe verification (zero extra dependencies).

Catches drift caused by reference-mode (`m2v`) re-framing, unwanted zooms/crops, missing props,
or sudden lighting shifts before a take is accepted or handed downstream.
"""
import json
import math
from pathlib import Path
import shutil
import subprocess

from shortdrama.core import workflow as core
from shortdrama.paths import TOOLS_DIR

Error = core.WorkflowError


def ffmpeg_path():
    bundled = TOOLS_DIR / "bin/ffmpeg"
    if bundled.is_file():
        return str(bundled)
    found = shutil.which("ffmpeg")
    if not found:
        raise Error("ffmpeg is required for opening-frame comparison")
    return found


def extract_gray(media_path, *, frame_index=0, width=128, height=128, ffmpeg_bin=None):
    """Extract a single frame scaled to width x height 8-bit grayscale bytes."""
    path = Path(media_path)
    if not path.is_file():
        raise Error("Missing media file: " + str(path))
    binary = ffmpeg_bin or ffmpeg_path()
    vf = "select='eq(n,{})',scale={}:{},format=gray".format(frame_index, width, height)
    cmd = [
        binary, "-v", "error", "-i", str(path),
        "-vf", vf, "-frames:v", "1",
        "-f", "rawvideo", "-pix_fmt", "gray", "-",
    ]
    try:
        result = subprocess.run(cmd, capture_output=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Error("ffmpeg frame extraction failed: " + type(exc).__name__) from None
    expected = width * height
    if result.returncode != 0 or len(result.stdout) != expected:
        raise Error("Failed to extract frame {} from {} (got {} bytes, expected {})".format(
            frame_index, path.name, len(result.stdout), expected
        ))
    return result.stdout


def compute_metrics(ref_bytes, obs_bytes, width, height, *, border_ratio=0.12):
    """Compute MAE, p95 abs diff, Pearson correlation, and outer-border MAE."""
    total = width * height
    if len(ref_bytes) != total or len(obs_bytes) != total:
        raise Error("Frame byte lengths do not match dimensions")
    diffs = []
    border_diffs = []
    mx = max(1, int(round(width * border_ratio)))
    my = max(1, int(round(height * border_ratio)))
    sum_r = 0.0
    sum_o = 0.0
    for idx in range(total):
        r = ref_bytes[idx]
        o = obs_bytes[idx]
        d = abs(r - o)
        diffs.append(d)
        sum_r += r
        sum_o += o
        y, x = divmod(idx, width)
        if x < mx or x >= width - mx or y < my or y >= height - my:
            border_diffs.append(d)
    mean_r = sum_r / total
    mean_o = sum_o / total
    cov = 0.0
    var_r = 0.0
    var_o = 0.0
    for idx in range(total):
        dr = ref_bytes[idx] - mean_r
        do = obs_bytes[idx] - mean_o
        cov += dr * do
        var_r += dr * dr
        var_o += do * do
    denom = math.sqrt(var_r * var_o)
    corr = (cov / denom) if denom > 0 else (1.0 if sum(diffs) == 0 else 0.0)
    diffs.sort()
    p95_idx = min(total - 1, int(total * 0.95))
    return {
        "mae": round(sum(diffs) / total, 3),
        "p95_diff": int(diffs[p95_idx]),
        "corr": round(corr, 5),
        "border_mae": round(sum(border_diffs) / len(border_diffs), 3) if border_diffs else 0.0,
    }


def render_side_by_side(keyframe_path, video_path, output_path, *, frame_index=0, ffmpeg_bin=None):
    """Write a left-right PNG comparing the approved opening keyframe against the generated frame."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    binary = ffmpeg_bin or ffmpeg_path()
    fc = "[0:v]scale=360:640:force_original_aspect_ratio=decrease,pad=360:640:(ow-iw)/2:(oh-ih)/2[a];" \
         "[1:v]select='eq(n,{})',scale=360:640:force_original_aspect_ratio=decrease,pad=360:640:(ow-iw)/2:(oh-ih)/2[b];" \
         "[a][b]hstack".format(frame_index)
    cmd = [
        binary, "-y", "-v", "error",
        "-i", str(keyframe_path), "-i", str(video_path),
        "-filter_complex", fc, "-frames:v", "1", str(target),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if result.returncode != 0 or not target.is_file():
        raise Error("Failed to render side-by-side comparison PNG")
    return str(target)


def compare_opening_frame(keyframe_path, video_path, *, frame_index=0,
                          width=128, height=128, max_mae=12.0, min_corr=0.92,
                          max_border_mae=16.0, side_by_side_path=None,
                          report_path=None, ffmpeg_bin=None):
    """Compare an approved opening keyframe image against a generated video frame."""
    ref = extract_gray(keyframe_path, frame_index=0, width=width, height=height, ffmpeg_bin=ffmpeg_bin)
    obs = extract_gray(video_path, frame_index=frame_index, width=width, height=height, ffmpeg_bin=ffmpeg_bin)
    metrics = compute_metrics(ref, obs, width, height)
    reasons = []
    if metrics["mae"] > max_mae:
        reasons.append("mae {:.3f} > max_mae {}".format(metrics["mae"], max_mae))
    if metrics["corr"] < min_corr:
        reasons.append("corr {:.5f} < min_corr {}".format(metrics["corr"], min_corr))
    if metrics["border_mae"] > max_border_mae:
        reasons.append("border_mae {:.3f} > max_border_mae {}".format(metrics["border_mae"], max_border_mae))
    side_by_side = None
    if side_by_side_path:
        side_by_side = render_side_by_side(
            keyframe_path, video_path, side_by_side_path,
            frame_index=frame_index, ffmpeg_bin=ffmpeg_bin,
        )
    report = {
        "passed": not reasons,
        "status": "pass" if not reasons else "mismatch",
        "keyframe": str(keyframe_path),
        "video": str(video_path),
        "frame_index": frame_index,
        "thresholds": {
            "max_mae": max_mae,
            "min_corr": min_corr,
            "max_border_mae": max_border_mae,
        },
        "metrics": metrics,
        "reasons": reasons,
        "side_by_side": side_by_side,
        "side_by_side_sha256": core.sha256(Path(side_by_side)) if side_by_side else None,
    }
    if report_path:
        dest = Path(report_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report
