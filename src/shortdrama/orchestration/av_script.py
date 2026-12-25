"""Turn a director's audiovisual beats and the author's dialogue into one review copy."""
from bisect import bisect_right
from html import escape
import math
import re

from shortdrama.core import production as media
from shortdrama.core.workflow import WorkflowError
from shortdrama.media import dialogue_audit

LONG_TAKE_PREFIX = "seedance_2.6_flash"
DIM_OR_SLOW_TERMS = ("天光略沉", "香烟渐细", "渐暗", "压暗", "冷灰", "缓缓", "停半拍", "留出停顿")
NEGATED_PREFIX = ("不", "无", "绝不", "严禁", "避免", "勿", "禁用", "删除", "去掉")
TEXT_CLOSEUP_TERMS = ("度牒", "榜文", "书信", "匾额", "字特写", "文字")
COSTUME_CHANGE_TERMS = ("换装", "换上直裰", "换上袈裟", "换僧衣", "剃光")


def _has_unnegated_term(text, term):
    for match in re.finditer(re.escape(term), text):
        prefix = text[max(0, match.start() - 4):match.start()]
        if not any(prefix.endswith(neg) for neg in NEGATED_PREFIX):
            return True
    return False


def long_take_warnings(project, scenes, details, fps):
    """Return lightweight advisory warnings when targeting Seedance 2.6 Flash."""
    model = str(project.get("default_video_model") or "").strip().lower()
    if not model.startswith(LONG_TAKE_PREFIX):
        return []
    warnings = []
    if details["beat_count"] > 12:
        warnings.append(f"共 {details['beat_count']} 个节拍，偏碎；建议合并同机位连续表演（Seedance 2.6 Flash 推荐 6–9 镜/集）")
    for scene in scenes:
        i = scene.get("scene")
        blocking = str(scene.get("blocking") or "")
        for j, beat in enumerate(scene.get("av_beats", []), 1):
            pic = str(beat.get("picture") or "")
            snd = str(beat.get("sound") or "")
            combined = pic + " " + snd
            hit = [t for t in DIM_OR_SLOW_TERMS if _has_unnegated_term(combined, t)]
            if hit:
                warnings.append(f"第 {i} 场第 {j} 拍含易诱发压暗/拖慢的词（{'、'.join(hit)}），建议锁死恒定光线与紧凑动作")
            if "特写" in pic and any(t in pic for t in TEXT_CLOSEUP_TERMS):
                if not any(ok in pic for ok in ("本地", "静态", "0 积分", "0积分")):
                    warnings.append(f"第 {i} 场第 {j} 拍含汉字特写，建议改用本地静态定稿图轻推（0 积分，防乱码）")
            if any(t in pic for t in COSTUME_CHANGE_TERMS):
                if not any(ok in pic + blocking for ok in ("硬切", "新首帧", "切换为")):
                    warnings.append(f"第 {i} 场第 {j} 拍涉及大幅造型/换装变化，建议用硬切与新首帧隔开避免融模")
    if details.get("dialogue_overruns"):
        warnings.append(f"仍有 {len(details['dialogue_overruns'])} 处对白估算超出，请调整节拍权重清零后再进摄影")
    return warnings


def cues(script):
    """Use physical script line IDs, grouping sentences from the same utterance."""
    headings = [s["script_line"] for s in media.script_beats(script)]
    lines, _ = dialogue_audit.parse_script(script, split_sentences=False)
    return {
        row["script_line"]: {
            "scene": bisect_right(headings, row["script_line"]),
            "speaker": row["speaker"],
            "text": row["text"],
        }
        for row in lines
    }


def cell(value):
    return escape(value.strip(), quote=False).replace("|", "&#124;").replace("\n", "<br>")


def clock(frame, fps):
    seconds, subframe = divmod(frame, fps)
    return f"{seconds // 60:02}:{seconds % 60:02}:{subframe:02}"


def render(project, episode, script, direction):
    plan = media.timing_plan(project, script, direction.get("duration_seconds"))
    fps = plan["fps"]
    scenes = direction.get("scenes")
    if not isinstance(scenes, list) or not scenes or not all(isinstance(s, dict) for s in scenes):
        raise WorkflowError("Expected object list: scenes")
    if len(scenes) != len(plan["scenes"]):
        raise WorkflowError("Director scenes must cover the script in order from 1")
    if direction.get("episode", episode) != episode:
        raise WorkflowError("Director episode differs from requested episode")
    if "fps" in direction and direction["fps"] != fps:
        raise WorkflowError("Director fps differs from project")
    if "rehearsal_frames" in direction and direction["rehearsal_frames"] != plan["total_frames"]:
        raise WorkflowError("rehearsal_frames differs from AV duration")
    lines = cues(script)
    title = next((s[2:].strip() for s in script.splitlines() if s.startswith("# ")), episode)
    output = [f"# {cell(title)} · 视听脚本", "",
              f"{plan['episode_target_seconds']} 秒 · {fps} fps · {plan['total_frames']} 帧 · 时码按分、秒、帧标注，结束帧不计入。",
              ""]
    rate = project.get("dialogue_chars_per_second", 4)
    if type(rate) not in (float, int) or not math.isfinite(rate) or rate <= 0:
        raise WorkflowError("dialogue_chars_per_second must be positive")
    output.append(f"时码为节拍估算。对白按每秒 {rate} 个字粗估，实测帧数优先，停顿和表演另行核对。")
    output.append("")
    count = 0
    overruns = []
    for i, (scene, timing) in enumerate(zip(scenes, plan["scenes"]), 1):
        if type(scene.get("scene")) is not int or scene["scene"] != i:
            raise WorkflowError("Director scenes must cover the script in order from 1")
        for key in ("purpose", "blocking", "sound", "handoff"):
            if not isinstance(scene.get(key), str) or not scene[key].strip():
                raise WorkflowError(f"Scene {i}: missing {key}")
        beats = scene.get("av_beats")
        if not isinstance(beats, list) or not beats:
            raise WorkflowError(f"Scene {i}: missing av_beats")
        weights, used = [], []
        for j, beat in enumerate(beats, 1):
            where = f"Scene {i} av_beats[{j}]"
            if not isinstance(beat, dict) or type(beat.get("weight")) is not int or beat["weight"] <= 0:
                raise WorkflowError(f"{where}: expected positive integer weight")
            for key in ("picture", "sound"):
                if not isinstance(beat.get(key), str) or not beat[key].strip():
                    raise WorkflowError(f"{where}: missing {key}")
            ids = beat.get("dialogue")
            if not isinstance(ids, list) or not all(type(n) is int for n in ids):
                raise WorkflowError(f"{where}: dialogue must list script line numbers")
            used.extend(ids)
            weights.append({"title": str(j), "weight": beat["weight"]})
        expected = [number for number, line in lines.items() if line["scene"] == i]
        if used != expected:
            raise WorkflowError(f"Scene {i}: dialogue must follow script lines {expected}, got {used}")
        ranges = media.allocate_beats(weights, timing["start_frame"], timing["end_frame"], fps)
        output.extend([f"## 第 {i} 场　{cell(timing['title'])}", "", cell(scene["purpose"]), "",
                       "| 时码 | 画面与表演 | 对白与声音 |", "| --- | --- | --- |"])
        for j, (beat, span) in enumerate(zip(beats, ranges), 1):
            start, end = (clock(span[k], fps) for k in ("start_frame", "end_frame"))
            spoken = [f"**{cell(lines[n]['speaker'])}**　{cell(lines[n]['text'])}" for n in beat["dialogue"]]
            audio = "<br>".join(spoken + [cell(beat["sound"])])
            measured = beat.get("dialogue_frames")
            if measured is not None and (type(measured) is not int or measured <= 0 or not spoken):
                raise WorkflowError(f"Scene {i} beat {j}: invalid dialogue_frames")
            if spoken:
                chars = sum(c.isalnum() for n in beat["dialogue"] for c in lines[n]["text"])
                needed = measured or math.ceil(chars * fps / rate)
                available = span["end_frame"] - span["start_frame"]
                if needed > available:
                    overruns.append({"scene": i, "beat": j, "needed": needed, "available": available})
                    basis = "实测" if measured else "估算"
                    audio += f"<br>**对白{basis}超出 {needed-available} 帧**（需 {needed} 帧，可用 {available} 帧）"
            output.append(f"| {start}–{end} | {cell(beat['picture'])} | {audio} |")
        output.extend(["", "**承接**　" + cell(scene["handoff"]), ""])
        count += len(beats)
    details = {"scene_count": len(scenes), "frames": plan["total_frames"], "beat_count": count}
    details["dialogue_overruns"] = overruns
    warnings = long_take_warnings(project, scenes, details, fps)
    if warnings:
        details["long_take_warnings"] = warnings
        output.extend(["## `Seedance_2.6_flash` 长镜头自动提醒", ""])
        output.extend(f"- {cell(w)}" for w in warnings)
        output.append("")
    return "\n".join(output), details
