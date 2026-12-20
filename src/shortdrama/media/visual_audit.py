"""Offline per-take motion checks. No generation, approval or changes to media."""
import hashlib
import json
import math
from pathlib import Path
import re
from statistics import median
import subprocess
import tempfile

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.media import opening_frame_audit
from shortdrama.media import scene_audit

VERSION = 9
SIZE = 256
MAX_FRAMES = 3600
MODES = ("auto", "fixed", "push", "pull", "pan_left", "pan_right", "track", "handheld", "mixed")
DEFAULTS = {"background": [0.04, 0.04, 0.92, 0.25], "subject": [0.12, 0.32, 0.68, 0.35]}


def settings(shot):
    config = shot.get("visual_audit", {})
    if not isinstance(config, dict):
        raise core.WorkflowError("visual_audit must be an object")
    unknown = set(config) - {"mode", "scene", "scene_id", "opening_frame", "occlusion", "prop", "foot", "contact", *DEFAULTS}
    if unknown:
        raise core.WorkflowError("Unknown visual_audit fields: " + ", ".join(sorted(unknown)))
    mode = config.get("mode", "auto")
    if mode not in MODES:
        raise core.WorkflowError("Unknown visual_audit.mode")
    if mode == "auto":
        camera = str(shot.get("camera") or shot.get("video_request", {}).get("prompt", "")).lower()
        patterns = {
            "handheld": r"手持摄影|手持镜头|handheld",
            "fixed": r"定机|固定机位|固定镜头|固定全|^固定|locked|fixed",
            "pull": r"退镜|退至|退到|退景|拉远|拉开|后拉|后移|推远|pull.back|zoom.out|dolly.out",
            "push": r"推近|推进|推向|轻推|微推|推至|推镜|push.in|zoom.in|dolly.in",
            "pan_left": r"左摇|向左摇|pan.left",
            "pan_right": r"右摇|向右摇|pan.right",
            "track": r"跟拍|跟随|侧跟|跟行|平移|横移|tracking",
        }
        found = [k for k, pat in patterns.items() if re.search(pat, camera)]
        mode = "mixed" if len(found) > 1 else next(iter(found), "auto")
    regions = {}
    for key in (*DEFAULTS, "prop", "foot", "occlusion"):
        box = config.get(key, DEFAULTS.get(key))
        if box is None and key not in DEFAULTS:
            continue
        if (not isinstance(box, list) or len(box) != 4
                or not all(type(x) in (int, float) and math.isfinite(x) and 0 <= x <= 1 for x in box)
                or min(box[2:]) <= 0 or box[0]+box[2] > 1 or box[1]+box[3] > 1):
            raise core.WorkflowError("Invalid normalized x,y,width,height: visual_audit." + key)
        regions[key] = box
    result = {"mode": mode, "regions": regions}
    if "occlusion" in regions:
        result["occlusion"] = regions.pop("occlusion")
    if "foot" in regions or "contact" in config:
        bounds = config.get("contact")
        if ("foot" not in regions or not isinstance(bounds, list) or len(bounds) != 2
                or not all(type(i) is int for i in bounds) or not 0 <= bounds[0] < bounds[1]):
            raise core.WorkflowError("visual_audit.foot requires contact: [start, end)")
        result["contact"] = bounds
    return result


def corners(frame, box):
    """Pick separated textured patches, avoiding flat areas and single edges."""
    x, y, width, height = box
    scores = []
    for j in range(max(5, round(y*SIZE)), min(SIZE-5, round((y+height)*SIZE)), 2):
        for i in range(max(5, round(x*SIZE)), min(SIZE-5, round((x+width)*SIZE)), 2):
            p = j*SIZE+i
            a = abs(frame[p-2]-frame[p+2])
            b = abs(frame[p-2*SIZE]-frame[p+2*SIZE])
            if min(a, b) >= 12:
                scores.append((min(a, b) + (a+b)//4, i, j))
    points = []
    for _, i, j in sorted(scores, reverse=True):
        if all((x-i)**2+(y-j)**2 >= 49 for x, y in points):
            points.append((i, j))
            if len(points) == 36:
                break
    return points


OFFSETS = tuple(y*SIZE+x for x in range(-2, 3) for y in range(-2, 3))


def translation(old, new, tracks):
    """Find a coherent displacement before local search, including abrupt pans."""
    samples = [(y*SIZE+x+off, old[y*SIZE+x+off]) for _, (x, y) in tracks
               if 10 <= x < SIZE-10 and 10 <= y < SIZE-10 for off in (-2, 2, -2*SIZE, 2*SIZE)]
    if len(samples) < 24:
        return 0, 0

    def cost(dx, dy):
        offset = dy*SIZE + dx
        return sum(abs(v-new[i+offset]) for i, v in samples)

    initial = cost(0, 0)
    if initial < len(samples)*5:
        return 0, 0
    # Prefer zero when a repetitive pattern is ambiguous.
    score, _, x, y = min((cost(x, y), x*x+y*y, x, y)
                         for x in range(-8, 9, 2) for y in range(-8, 9, 2))
    return (x, y) if score < initial*.6 else (0, 0)


def match(old, new, point, shift):
    """Local 5x5 patch descent, returning None when the patch is lost."""
    x, y = point
    p = y*SIZE+x
    template = [old[p+i] for i in OFFSETS]
    if shift != (0, 0):
        x, y = x+shift[0], y+shift[1]
        if not (3 <= x < SIZE-3 and 3 <= y < SIZE-3):
            return None
    q = y*SIZE+x
    best = sum(abs(v-new[q+i]) for v, i in zip(template, OFFSETS))
    if best < 55:
        return x, y
    seen = {(x, y)}
    for _ in range(6):
        last = x, y
        for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
            a, b = last[0]+dx, last[1]+dy
            if (a, b) in seen or not (3 <= a < SIZE-3 and 3 <= b < SIZE-3):
                continue
            seen.add((a, b))
            q = b*SIZE+a
            score = 0
            for v, i in zip(template, OFFSETS):
                score += abs(v-new[q+i])
                if score >= best:
                    break
            if score < best:
                x, y, best = a, b, score
        if last == (x, y):
            break
    if best < 25*30:
        return x, y


def measure(tracks):
    if len(tracks) < 6:
        return None
    # Widely separated points constrain scale; normalizing coordinates allows non-square inputs.
    width = max(x for (x, _), _ in tracks)-min(x for (x, _), _ in tracks)
    if width < 16:
        return None
    ratios = [(u-v)/(x-y) for (x, _), (u, _) in tracks for (y, _), (v, _) in tracks if x-y > .45*width]
    if len(ratios) < 4:
        return None
    scale = median(ratios)
    if not .25 < scale < 4:
        return None
    def residual(a, b):
        return (b-SIZE/2-scale*(a-SIZE/2))/SIZE
    dx = [residual(x, u) for (x, _), (u, _) in tracks]
    dy = [residual(y, v) for (_, y), (_, v) in tracks]
    tx, ty = median(dx), median(dy)
    spread = median(math.hypot(x-tx, y-ty) for x, y in zip(dx, dy))
    return [round(v, 5) for v in (scale, tx, ty, spread)] + [len(tracks)]


# Narrow bands at the image boundaries catch a building vanishing while the center still matches.
BORDERS = {
    "左上": (1, 1), "右上": (203, 1), "上沿": (102, 1),
    "左侧": (1, 109), "右侧": (203, 109), "左下": (1, 217), "右下": (203, 217),
}


def border_detail(frame, x, y):
    indices = (j*SIZE+i for j in range(y, y+37, 2) for i in range(x, x+51, 2))
    count = sum(abs(frame[k+1]-frame[k-1]) > 20 or abs(frame[k+SIZE]-frame[k-SIZE]) > 20 for k in indices)
    return round(count/(19*26), 4)


def border_findings(borders, mode):
    """Flag lost edges and late pop-ins, not merely structures entering slowly from outside."""
    flags = []
    for label, series in borders.items():
        for first, end in spans(i for i, v in enumerate(series) if v < .004):
            if end-first < 3:
                continue
            if first and series[first-1] > .012 and mode in ("fixed", "pull"):
                flags.append({"code": "edge_loss", "frames": [first-1, end],
                              "advice": f"{label}边缘结构消失，核查檐角、立柱或遮挡，禁止用纯色补洞。"})
            if first > 0 or end >= 4:
                if max(series[end:end+4], default=0) > .20:
                    flags.append({"code": "edge_pop", "frames": [end-2, min(end+4, len(series))],
                                  "advice": f"{label}区域突然出现大片轮廓，连看前一剪点并核对空景。"})
    return flags


def track(frames, regions):
    tracks, motion, changes = {}, {name: [] for name in regions}, []
    borders = {name: [] for name in BORDERS}
    previous = None
    for i, frame in enumerate(frames):
        if previous is not None:
            delta = sum(abs(a-b) for a, b in zip(previous[::37], frame[::37]))
            changes.append(round(delta / len(frame[::37]), 3))
        for name, (x, y) in BORDERS.items():
            borders[name].append(border_detail(frame, x, y))
        for name, region in regions.items():
            if i == 0:
                tracks[name] = [(pt, pt) for pt in corners(frame, region)]
            else:
                shift = translation(previous, frame, tracks[name])
                kept = []
                for origin, point in tracks[name]:
                    found = match(previous, frame, point, shift)
                    if found is not None:
                        kept.append((origin, found))
                tracks[name] = kept
            motion[name].append(measure(tracks[name]))
        previous = frame
    return motion, changes, borders


def decode(path, config):
    # Bound disk use, decode in presentation order, never interpolate or invent frames.
    with tempfile.TemporaryFile() as raw:
        args = [media.tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-i", str(path),
                "-map", "0:V:0", "-an", "-vsync", "0", "-frames:v", str(MAX_FRAMES+1),
                "-vf", f"scale={SIZE}:{SIZE}:flags=area", "-pix_fmt", "gray", "-f", "rawvideo", "-"]
        result = subprocess.run(args, stdout=raw, stderr=subprocess.PIPE, timeout=120)
        if result.returncode or not raw.tell() or raw.tell() % (SIZE*SIZE):
            raise core.WorkflowError("视频解码不完整，需人工复查")
        if raw.tell() > MAX_FRAMES*SIZE*SIZE:
            raise core.WorkflowError("超过单镜检测帧数上限，请按镜头分段复核")
        raw.seek(0)
        return track(iter(lambda: raw.read(SIZE*SIZE), b""), config["regions"])


def spans(indices, gap=1):
    """Group nearby hits into half-open ranges in source frames."""
    start = last = None
    for i in indices:
        if last is not None and i > last+gap:
            yield start, last+1
            start = None
        if start is None:
            start = i
        last = i
    if start is not None:
        yield start, last+1


def evaluate(config, motion, changes, borders=None):
    mode = config["mode"]
    count = len(changes)+1
    issues, missing = border_findings(borders or {}, mode), []
    if mode == "auto":
        missing.append("camera_intent")
    bg, subject = motion["background"], motion["subject"]

    def flag(code, message, start=0, end=count):
        issues.append({"code": code, "frames": [start, end], "advice": message})

    for name, rows in motion.items():
        if count < 4 or any(x is None for x in rows):
            missing.append(name)
    for a, b in spans(i+1 for i, value in enumerate(changes) if value > 48):
        flag("jump", "画面突变，核对跳帧、闪帧或计划内切镜。", a-1, b)
    for a, b in spans(i for i, value in enumerate(changes) if value < .18):
        if b-a >= 7 and mode not in ("fixed", "mixed"):
            flag("hold", "连续近静止，核对是否为有意定格或停顿。", a, b+1)

    jitter = []
    for i in range(1, count-1):
        a, b, c = bg[i-1:i+2]
        if a and b and c:
            # A fast smooth pan has high velocity but no sudden reversal.
            for axis in (1, 2):
                before, after = b[axis]-a[axis], c[axis]-b[axis]
                if before * after < 0 and min(abs(before), abs(after)) > .006:
                    jitter.append(i)
                    break
    if mode not in ("handheld", "mixed"):
        for a, b in spans(jitter, gap=4):
            flag("jitter", "背景位移突然反向，逐帧检查抖动。保留有意跟拍，先试局部平滑。", a-1, b+1)

    scales = {name: row[-1][0] for name, row in motion.items() if name not in missing}
    if "background" in scales and mode not in ("handheld", "mixed"):
        scale = scales["background"]
        drift = max(max(abs(b[1]), abs(b[2])) for b in bg)
        if mode == "fixed" and (drift > .018 or max(abs(b[0]-1) for b in bg) > .035):
            flag("fixed_drift", "定机背景发生漂移或缩放，先排除主体遮挡，再核对固定参照物。")
        if (mode == "pan_left" and bg[-1][1] < -.035) or (mode == "pan_right" and bg[-1][1] > .035):
            flag("pan_direction", "背景移动与预期摇摄方向不符，检查左右方位与轴线。")
        if mode in ("pull", "push"):
            sign = 1 if mode == "push" else -1
            if sign*(scale-1) < -.04:
                flag("reverse_zoom", "背景缩放与运镜相反，复核退镜或推镜时的空间变化。")
            if "subject" in scales and abs(scales["subject"]-1) > .08 and abs(scale-1) < .015:
                flag("locked_background", "主体大小明显改变而背景近乎固定，核对是否为人物自行走动或只缩放了人物。")
            if abs(scale-1) < .015 and abs(scales.get("subject", 1)-1) < .025 and "subject" in scales:
                flag("missing_zoom", "未测到计划的推拉，核查动作节拍和取景范围。")
        if "subject" in scales and (scale-1)*(scales["subject"]-1) < -.005 and min(
                abs(scale-1), abs(scales["subject"]-1)) > .04:
            flag("opposed_scale", "主体与背景反向缩放，核对透视及是否有意使用变焦效果。")
        if max(b[3] for b in bg) > .035:
            flag("geometry", "背景各点运动不一致，核对建筑变形、遮挡和多层视差。")
    if "prop" in scales and "subject" in scales:
        if any(abs(p[0]/s[0]-1) > .18 for p, s in zip(motion["prop"], subject)):
            flag("prop_scale", "道具相对主体尺度变化较大，核对旋转、透视和实际长度。")
    if "foot" in scales and "background" in scales:
        # The caller identifies a planted interval, not a whole walking cycle.
        start, end = config["contact"]
        if end > count:
            missing.append("contact")
        else:
            foot = motion["foot"]
            def relative(i, axis):
                return (foot[i][axis]-bg[i][axis])/bg[i][0]
            if any(abs(relative(i, axis)-relative(start, axis)) > .025
                   for i in range(start+1, end) for axis in (1, 2)):
                flag("foot_slide", "落脚期间足部相对地面移动，核对接触点和透视。", start, end)
    return {"status": "review" if issues else "limited" if missing else "clear",
            "frames": count, "mode": mode, "missing": missing, "end_scale": scales, "findings": issues}


def opening_frame_reference(directory, shot):
    """Resolve an optional approved opening keyframe declared on visual_audit or references."""
    explicit = (shot.get("visual_audit") or {}).get("opening_frame")
    candidate = None
    if isinstance(explicit, str) and explicit.strip():
        candidate = {"file": explicit.strip()}
    elif isinstance(explicit, dict) and isinstance(explicit.get("file"), str) and explicit["file"].strip():
        candidate = dict(explicit)
    elif explicit is not None:
        raise core.WorkflowError("visual_audit.opening_frame must be a path or object with file")
    if candidate is None:
        for ref in shot.get("references") or []:
            if not isinstance(ref, dict) or not isinstance(ref.get("file"), str) or not ref["file"].strip():
                continue
            marker = ref.get("slot") or ref.get("role") or ref.get("kind") or ref.get("usage")
            if marker == "first_frame":
                candidate = dict(ref)
                break
    if candidate is None:
        return None
    resolved = Path(candidate["file"])
    if not resolved.is_absolute():
        resolved = (directory / resolved).resolve()
    if not resolved.is_file():
        raise core.WorkflowError("Missing opening frame reference: " + str(resolved))
    sha = core.sha256(resolved)
    if candidate.get("sha256") and candidate["sha256"] != sha:
        raise core.WorkflowError("Opening frame reference hash mismatch: " + str(resolved))
    return {"file": str(resolved), "sha256": sha}


def audit(directory, path, checksum, shot, *, state=None, episode=None):
    """A content-addressed report shared only by identical bytes and measurement rules."""
    path = Path(path)
    if core.sha256(path) != checksum:
        raise core.WorkflowError("Visual audit source changed")
    config = settings(shot)
    plates = scene_audit.references(directory, state or {}, episode, shot)
    opening_ref = opening_frame_reference(directory, shot)
    spec = {"version": VERSION, "sha256": checksum, "config": config, "plates": plates}
    if opening_ref is not None:
        spec["opening_frame"] = opening_ref
    key = hashlib.sha256(json.dumps(spec, sort_keys=True).encode()).hexdigest()
    folder = directory / "role-work" / "visual-audit"
    folder.mkdir(parents=True, exist_ok=True)
    report = folder / (key + ".json")
    summary = None
    if report.exists():
        saved = core.read_json(report)
        if saved.get("source") != spec:
            raise core.WorkflowError("Visual audit report conflicts with source")
        summary = saved["summary"]
        if "evidence" in summary:
            board = summary["evidence"]["board"]
            if not Path(board["file"]).is_file() or core.sha256(Path(board["file"])) != board["sha256"]:
                summary = None
        if summary is not None and opening_ref is not None:
            sbs = (summary.get("opening_frame") or {}).get("side_by_side")
            if (not sbs or not Path(sbs).is_file()
                    or core.sha256(Path(sbs)) != summary["opening_frame"].get("side_by_side_sha256")):
                summary = None
    if summary is None:
        motion, changes, borders = decode(path, config)
        summary = evaluate(config, motion, changes, borders)
        if config.get("occlusion"):
            summary["missing"].append("occluded_region")
            if summary["status"] == "clear":
                summary["status"] = "limited"
        summary["scene_status"] = "unavailable" if not plates else "sampled"
        if not plates:
            summary["missing"].append("scene")
            if summary["status"] == "clear":
                summary["status"] = "limited"
        if opening_ref is not None:
            sbs_path = folder / (key + ".f0.png")
            f0_result = opening_frame_audit.compare_opening_frame(
                opening_ref["file"], path, frame_index=0, side_by_side_path=sbs_path,
            )
            summary["opening_frame"] = f0_result
            summary["opening_frame_status"] = f0_result["status"]
            if not f0_result["passed"]:
                summary["status"] = "review"
                detail = "; ".join(f0_result["reasons"])
                summary["findings"].append({
                    "code": "opening_frame_mismatch",
                    "frames": [0, 1],
                    "advice": "第0帧与批准首帧偏差过大（{}），核查是否误用m2v裁切、丢道具或光色跳变。".format(detail),
                })
        if plates or summary["findings"]:
            extra = set()
            for finding in summary["findings"]:
                start, end = finding["frames"]
                extra.update([start, min(start+1, end-1), end-1] if finding["code"] == "edge_loss"
                             else [start, (start+end-1)//2, end-1])
                if len(extra) >= 6:
                    break
            evidence = scene_audit.inspect_range(directory, path, checksum, plates, 0, summary["frames"], extra, occlusion=config.get("occlusion"))
            summary["evidence"] = evidence
            if evidence.get("uncertain"):
                summary["scene_status"] = "needs_check"
            for label in evidence.get("uncertain", []):
                frame = int(label[1:])
                summary["status"] = "review"
                summary["findings"].append({"code": "scene_unverified", "frames": [frame, frame+1],
                                            "advice": "空景双向边缘证据不足，对照机位、遮挡与固定物，禁用未核尾帧。"})
        if core.sha256(path) != checksum:
            raise core.WorkflowError("Visual audit source changed during inspection")
        media.write_json(report, {"source": spec, "summary": summary, "frame_delta": changes,
                                  "border_detail": borders, "columns": ["scale", "dx", "dy", "residual", "points"], "motion": motion})
    return dict(summary, video_sha256=checksum, report={"file": str(report), "sha256": core.sha256(report)})


def inspect_candidate(directory, path, checksum, shot, *, state=None, episode=None):
    """Never change the provider's settlement state on an offline inspection error."""
    try:
        if Path(path).stat().st_size < 32:
            raise core.WorkflowError("视频数据过短")
        return audit(directory, path, checksum, shot, state=state, episode=episode)
    except (OSError, ValueError, KeyError, TypeError, core.WorkflowError, subprocess.SubprocessError) as exc:
        return {"status": "error", "video_sha256": checksum, "error": str(exc)[:350],
                "advice": "自动检查未完成，保留原任务，复核文件并在本地重检。"}
