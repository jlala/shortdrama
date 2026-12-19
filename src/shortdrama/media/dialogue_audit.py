"""Compare speech in a locked cut with its approved script, and collect listening decisions."""
import difflib
import hashlib
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unicodedata
import wave
from pathlib import Path
from uuid import uuid4

from shortdrama.core import portable, production as media
from shortdrama.core import workflow as core
from shortdrama.paths import ASR_SCRIPT

Error = core.WorkflowError
SENTENCE = re.compile(r'[^。！？!?；;…]+(?:[。！？!?；;…]+[”」』"]*)?|[。！？!?；;…]+')
SPEAKER = r"[\w·\-]{1,24}(?:[（(][^()（）]{1,20}[)）])?"
LABEL = re.compile(r"^(?:\*\*(" + SPEAKER + r")[：:]?\*\*\s*[：:]?\s*|(" + SPEAKER + r")\s*[：:]\s*)(.*)$")
META = {"出场", "人物", "场景", "地点", "时间", "场次", "分镜节拍", "字幕", "画面", "动作", "镜头", "音效", "转场",
        "环境音", "音乐", "备注", "说明", "片头", "片尾", "目标对白"}
STANDARD_SCENE = re.compile(r"^(?:\d+:\d+\s*[–—-]|\[\d+\]|场(?:景)?\s*[一二三四五六七八九十百\d]+|第.+场)")


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def ref(path):
    return {"file": str(path), "sha256": core.sha256(path)}


def parse_script(text, *, split_sentences=True):
    lines, names = [], set()
    scene = None
    pending = None
    has_scenes = any(s.startswith("## ") and STANDARD_SCENE.match(s[3:].strip()) for s in text.splitlines())
    active = not has_scenes
    for number, raw in enumerate(text.splitlines(), 1):
        s = raw.strip()
        if s.startswith("#"):
            scene = s.lstrip("# ").strip()
            active = bool(STANDARD_SCENE.match(scene)) if has_scenes else True
            pending = None
            continue
        if not active or not s:
            continue
        match = LABEL.fullmatch(s)
        if match:
            who = re.split(r"[（(]", match[1] or match[2])[0]
            words = match[3].strip()
            pending = None
            if who in ("出场", "人物"):
                names.update(n.strip() for n in re.split(r"[、，,；;]", words) if n.strip())
            if who in META:
                continue
            if not words:
                pending = who
                continue
        elif pending and not s.startswith(("△", "【", "-", ">")):
            who, words, pending = pending, s, None
        else:
            pending = None
            continue
        if who not in ("旁白", "画外音", "众人", "台词"):
            names.add(who)
        for sentence in (SENTENCE.findall(words) if split_sentences else [words]):
            if any(c.isalnum() for c in sentence):
                lines.append({"speaker": who, "text": sentence.strip(), "script_line": number, "scene": scene})
    return lines, sorted(names)


def read_checked_cues(path):
    result = []
    for block in re.split(r"\n\s*\n", path.read_text(encoding="utf-8-sig").strip()):
        if not block:
            continue
        fields = block.splitlines()
        if len(fields)<3 or " --> " not in fields[1]:
            raise Error("Invalid checked subtitles in the repair baseline")
        span = []
        for clock in fields[1].split(" --> "):
            match = re.fullmatch(r"(\d+):(\d{2}):(\d{2}),(\d{3})",clock)
            if not match:
                raise Error("Invalid checked subtitle timecode")
            h,m,s,ms = map(int,match.groups())
            span.append(((h*60+m)*60+s)*1000+ms)
        result.append({"start_ms":span[0],"end_ms":span[1],"text":"\n".join(fields[2:])})
    return result


def settings(project):
    names = project.get("dialogue_names", [])
    if not isinstance(names, list) or not all(isinstance(n, str) and n.strip() for n in names):
        raise Error("dialogue_names must list names as written in the approved script")
    model = project.get("dialogue_asr_model", "small")
    if not isinstance(model, str) or not model.strip():
        raise Error("dialogue_asr_model must name a locally available faster-whisper model")
    return list(names), model


def request(project, state, ep, repair, flow):
    if repair and flow["change"].get("kind") == "picture_fix":
        return None
    edit = flow["accepted"]["film-editor"]["details"]
    names, model = settings(project)
    scope = None
    reference_kind = "approved_script"
    if repair:
        script = Path(flow["brief"])
        target = re.findall(r"^\s*(?:目标对白|目标台词|新台词)\s*[：:]\s*(.+)$", script.read_text(encoding="utf-8"), re.M)
        start, end = flow["change"]["seconds"]
        scope = [round(1000 * start), round(1000 * end)]
        base = state.get("finals", {}).get(ep, {}).get(flow["change"]["pinned_at_start"], {})
        baseline = base.get("dialogue", {}) if base.get("sha256")==flow["change"]["base"]["sha256"] else {}
        if target:
            reference_kind = "repair_target"
            lines, speakers = parse_script("\n".join(t if LABEL.match(t) else "台词：" + t for t in target))
        elif baseline.get("subtitles") and baseline.get("scope_ms") is None:
            media.verified(baseline["subtitles"])
            script = Path(baseline["subtitles"]["file"])
            original = read_checked_cues(script)
            lines = [{"speaker":None, "text":c["text"], "script_line":i, "scene":None}
                     for i,c in enumerate(original,1) if c["start_ms"]<scope[1] and c["end_ms"]>scope[0]]
            related = [original[line["script_line"]-1] for line in lines]
            if related:
                reference_kind = "checked_subtitles"
                scope = [min(scope[0],related[0]["start_ms"]), max(scope[1],related[-1]["end_ms"])]
            else:
                reference_kind = "brief_only"
                script = Path(flow["brief"])
            speakers = []
        else:
            reference_kind = "brief_only"
            lines, speakers = [], []
        if baseline.get("report"):
            media.verified(baseline["report"])
            names += core.read_json(Path(baseline["report"]["file"]))["names"]
    else:
        writer = flow["accepted"]["screenwriter"]
        script = Path(writer["snapshot"])
        media.verified({"file": str(script), "sha256": writer["artifact"]["sha256"]})
        lines, speakers = parse_script(script.read_text(encoding="utf-8-sig"))
        art = flow["accepted"].get("art-director")
        if art:
            media.verified({"file":art["snapshot"], "sha256":art["artifact"]["sha256"]})
            data = core.read_json(Path(art["snapshot"]))
            names = names + [a["id"].split("@")[0] for a in data["assets"] if a["kind"] == "character"]
    return specification(ep, edit, script, lines, names + speakers, model, scope, reference_kind)


def specification(ep, edit, script, lines, names, model, scope=None, reference_kind="approved_script"):
    core.identifier(ep, "episode")
    if not isinstance(names,list) or not all(isinstance(n,str) and n.strip() for n in names):
        raise Error("Expected a list of names for the dialogue audit")
    return {"format": 4, "reference_kind":reference_kind, "episode": ep, "video": {"file": edit["video"], "sha256": edit["video_sha256"]},
            "script": ref(script), "lines": lines, "names": sorted(set(names)), "scope_ms": scope, "model": model}


def recognize(wav, model, output):
    bundled = media.ROOT / ".tools/asr-venv/bin/python"
    python = os.environ.get("SHORTDRAMA_ASR_PYTHON") or (str(bundled) if bundled.is_file() else sys.executable)
    proc = subprocess.run([python, str(ASR_SCRIPT), str(wav), model, str(output)],
                          capture_output=True, text=True, timeout=1200,
                          env=dict(os.environ, HF_HUB_OFFLINE="1"))
    if proc.returncode:
        raise Error("Local ASR failed. Check SHORTDRAMA_ASR_PYTHON, faster-whisper and cached model "
                    + model + ": " + proc.stderr[-900:])
    return core.read_json(output)["segments"]


def extract(work, spec):
    path = Path(spec["video"]["file"])
    probe = media.probe_json(path, "-show_streams", "-show_format")
    duration = round(media.finite(probe["format"]["duration"], "candidate duration", True) * 1000)
    scope = spec["scope_ms"] or [0, duration]
    lo, hi = max(0, scope[0] - 1000), min(duration, scope[1] + 1000)
    if not 0 <= scope[0] < scope[1] <= duration + 1:
        raise Error("Dialogue interval is outside the candidate")
    if not any(s["codec_type"] == "audio" for s in probe["streams"]):
        return duration, [lo, hi], [], "no_audio_track"
    wav = work / "speech.wav"
    media.execute([media.tool("ffmpeg"), "-v", "error", "-xerror", "-nostdin", "-i", str(path),
                   "-map", "0:a:0", "-ac", "1", "-af", f"aresample=16000:async=1:first_pts=0,atrim=start_sample={lo*16}:end_sample={hi*16}",
                   "-c:a", "pcm_s16le", str(wav)])
    with wave.open(str(wav), "rb") as f:
        while True:
            block = f.readframes(65536)
            if not block:
                return duration, [lo, hi], [], "digital_silence"
            if block.strip(b"\0"):
                break
    return duration, [lo, hi], recognize(wav, spec["model"], work/"worker.json"), "faster-whisper"


def units(segments, window):
    found = []
    for i, segment in enumerate(segments):
        word_timed = bool(segment.get("words"))
        if word_timed:
            for w in segment["words"]:
                a,b = w.get("start"),w.get("end")
                if (not all(type(t) in (int,float) and math.isfinite(t) for t in (a,b))
                        or (round(a*1000)>=round(b*1000) and any(c.isalnum() for c in w["text"]))):
                    word_timed = False
                    break
        words = segment["words"] if word_timed else [segment]
        for word in words:
            text = word["text"]
            if not isinstance(text, str) or not text.strip():
                continue
            a, b = word["start"], word["end"]
            if not all(type(t) in (int, float) and math.isfinite(t) for t in (a, b)) or not 0 <= a <= b:
                raise Error("Invalid ASR timestamps")
            start, end = max(window[0], window[0] + round(a*1000)), min(window[1], window[0] + round(b*1000))
            if end <= start:
                # Whisper may attach punctuation or a zero-duration token to a preceding word.
                if found and found[-1]["segment"] == i and end == found[-1]["end_ms"]:
                    found[-1]["text"] += text
                elif any(c.isalnum() for c in text):
                    raise Error("ASR returned a spoken word without a usable interval")
                continue
            if found and start < found[-1]["start_ms"]:
                raise Error("ASR word times are out of order")
            found.append({"text": text, "start_ms": start, "end_ms": end, "segment": i,
                          "timing": "word" if word_timed else "segment"})
    return found


def normal_forms(texts):
    clean = [unicodedata.normalize("NFKC", s).casefold().replace("\n"," ") for s in texts]
    tool = shutil.which("uconv") or next((str(p) for p in (Path("/opt/homebrew/opt/icu4c/bin/uconv"),
                                                            Path("/usr/local/opt/icu4c/bin/uconv")) if p.is_file()), None)
    if tool and clean:
        result = subprocess.run([tool, "-x", "Traditional-Simplified"], input="\n".join(clean),
                                capture_output=True, text=True, timeout=30)
        if result.returncode:
            raise Error("Chinese text normalization failed: " + result.stderr[-240:])
        clean = result.stdout.split("\n")
        if len(clean) != len(texts):
            raise Error("Cannot normalize dialogue text without losing its boundaries")
    return ["".join(c for c in s if c.isalnum()) for s in clean]


def group_words(words, expected):
    # Script anchors only suggest sentence breaks. Times and heard text always come from ASR units.
    owners = [i for i, s in enumerate(expected) for _ in s]
    observed = "".join(w["norm"] for w in words)
    anchors = {}
    for a, b, n in difflib.SequenceMatcher(None, "".join(expected), observed, autojunk=False).get_matching_blocks():
        for k in range(n):
            anchors[b+k] = owners[a+k]
    groups, pos, last_owner, group_end = [], 0, None, 0
    for w in words:
        labels = [anchors[j] for j in range(pos, pos + len(w["norm"])) if j in anchors]
        owner = max(labels, key=labels.count) if labels else None
        if groups:
            previous = groups[-1][-1]
            split = (w["start_ms"] - previous["end_ms"] >= 650 or previous["segment"] != w["segment"]
                     or re.search(r'[。！？!?；;…][”」』"]?\s*$', previous["text"])
                     or (owner is not None and last_owner is not None and owner != last_owner))
            if split and w["start_ms"] >= group_end:
                groups.append([])
                last_owner = None
                group_end = 0
        else:
            groups.append([])
        groups[-1].append(w)
        group_end = max(group_end, w["end_ms"])
        if owner is not None:
            last_owner = owner
        pos += len(w["norm"])
    return [{"text":"".join(w["text"] for w in g).strip(), "norm":"".join(w["norm"] for w in g),
             "start_ms":g[0]["start_ms"], "end_ms":max(w["end_ms"] for w in g),
             "timing":"segment" if any(w["timing"]=="segment" for w in g) else "word"} for g in groups]


def alignment(expected, cues):
    """Monotone sentence-level alignment, allowing a line to span multiple ASR fragments."""
    n, m = len(expected), len(cues)
    scores = [[math.inf]*(m+1) for _ in range(n+1)]
    back = {}
    scores[0][0] = 0
    for i in range(n+1):
        for j in range(m+1):
            moves = []
            if i < n and j < m:
                for take, hear in [(1,1),(1,2),(1,3),(2,1),(3,1)]:
                    if i+take > n or j+hear > m:
                        continue
                    a = "".join(expected[i:i+take])
                    b = "".join(c["norm"] for c in cues[j:j+hear])
                    matcher = difflib.SequenceMatcher(None, a, b, autojunk=False)
                    similarity = matcher.ratio()
                    if take+hear > 2:
                        parts = expected[i:i+take] if take>1 else [c["norm"] for c in cues[j:j+hear]]
                        support = set()
                        for x,y,length in matcher.get_matching_blocks():
                            offset = x if take>1 else y
                            support.update(range(offset, offset+length))
                        pos = 0
                        for part in parts:
                            if not part or sum(k in support for k in range(pos,pos+len(part))) < len(part)*.45:
                                similarity = 0
                                break
                            pos += len(part)
                    if similarity >= .30:
                        moves.append((take, hear, 1.6*(1-similarity) + .45*(take+hear-2)))
            if i < n:
                moves.append((1,0,1))
            if j < m:
                moves.append((0,1,1))
            for take, hear, cost in moves:
                x, y = i+take, j+hear
                value = scores[i][j]+cost
                if value < scores[x][y]:
                    scores[x][y], back[x,y] = value, (i,j)
    rows = []
    i,j = n,m
    while (i,j) != (0,0):
        a,b = back[i,j]
        rows.append((a,i,b,j))
        i,j = a,b
    # An isolated, wholly different utterance between anchors is a possible substitution.
    # Keep the association explicit so the reviewer can also hear it as an omission plus an ad-lib.
    ordered = list(reversed(rows))
    paired = []
    k = 0
    while k < len(ordered):
        a,b,i,j = ordered[k]
        if a==b or i==j:
            stop = k+1
            while stop<len(ordered) and (ordered[stop][0]==ordered[stop][1] or ordered[stop][2]==ordered[stop][3]):
                stop += 1
            _,end,_,last = ordered[stop-1]
            if end-a == last-i == 1:
                paired.append((a,end,i,last))
            else:
                paired.extend(ordered[k:stop])
            k = stop
        else:
            paired.append((a,b,i,j))
            k += 1
    return paired


def difference(a, b, names):
    changes, touched = [], set()
    for op, x, y, u, v in difflib.SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if op == "equal":
            continue
        changes.append({"expected": a[x:y], "heard": b[u:v]})
        for name, norm in names:
            if not norm:
                continue
            for text, lo, hi in ((a,x,y),(b,u,v)):
                for match in re.finditer(re.escape(norm), text):
                    if (match.start() < hi and lo < match.end()) or (lo == hi and match.start() < lo < match.end()):
                        touched.add(name)
    return changes, sorted(touched)


def compare(spec, words, duration, window):
    lines, names = spec["lines"], spec["names"]
    norm = normal_forms([r["text"] for r in lines] + [w["text"] for w in words] + names)
    expected = norm[:len(lines)]
    for w, s in zip(words, norm[len(lines):]):
        w["norm"] = s
    dictionary = list(zip(names, norm[len(lines)+len(words):]))
    scope = spec["scope_ms"] or [0,duration]
    focus = [w for w in words if w["start_ms"] < scope[1] and w["end_ms"] > scope[0]]
    fragments = group_words(focus, expected)
    cues, rows = [], []
    for a,b,i,j in alignment(expected,fragments):
        group = fragments[i:j]
        first = len(cues)
        if b-a == 1 and len(group)>1:
            cues.append({"text":"".join(c["text"] for c in group),
                         "start_ms":group[0]["start_ms"], "end_ms":group[-1]["end_ms"],
                         "timing":"segment" if any(c["timing"]=="segment" for c in group) else "word"})
        else:
            cues.extend(group)
        t = [group[0]["start_ms"], group[-1]["end_ms"]] if group else None
        changes, touched = difference("".join(expected[a:b]), "".join(c["norm"] for c in group), dictionary)
        tags = []
        if changes and spec.get("reference_kind") != "brief_only":
            tags.append("extra_line" if a==b else "missing_line" if i==j else "wrong_words")
            if touched:
                tags.append("name_mismatch")
        if b-a > 1 and len(group) == 1:
            tags.append("shared_timecode")
        rows.append({"id":"L%03d" % (len(rows)+1), "reference":lines[a:b], "heard":"".join(c["text"] for c in group),
                     "cue_indices":list(range(first,len(cues))), "time_ms":t,
                     "listen_ms":t or [max(window[0],fragments[i-1]["end_ms"]-500) if i else window[0],
                                       min(window[1],fragments[j]["start_ms"]+500) if j<len(fragments) else window[1]],
                     "flags":tags, "changes":changes,"names":touched})
    return cues, rows


def srt(cues):
    return "\n".join(f"{i}\n{media.srt_time(c['start_ms']/1000)} --> {media.srt_time(c['end_ms']/1000)}\n{c['text']}\n"
                     for i,c in enumerate(cues,1))


def listening_sheet(report):
    labels = {"wrong_words":"错词疑点", "name_mismatch":"人名疑点", "missing_line":"疑似漏句",
              "extra_line":"额外话语", "shared_timecode":"逐句边界待听"}
    issues = [row for row in report["comparisons"] if row["flags"]]
    text = [f"# {report['episode']} 定剪对白复听", "", f"候选文件 `{Path(report['video']['file']).name}`",
            "", f"本次从原声提取 {len(report['cues'])} 条字幕，有 {len(issues)} 处待回听。"]
    if report["reference_kind"] == "brief_only":
        text += ["", "本次只有返修简报可供核对。请听目标范围和前后接点，并确认目标原句。"]
    if issues:
        text += ["", "| 编号 | 回听时码 | 定稿对白 | 原声识别 | 待核对 |", "|---|---|---|---|---|"]
    for row in issues:
        times = " – ".join(media.srt_time(t / 1000) for t in row["listen_ms"])
        if row["time_ms"] is None:
            times = "相邻原声 " + times
        reference = " ".join(((line["speaker"] + "　") if line["speaker"] else "") + line["text"]
                             for line in row["reference"])
        flags = "、".join(labels[tag] for tag in row["flags"])
        if row["names"]:
            flags += "（" + "、".join(row["names"]) + "）"
        cells = [row["id"], times, reference or "—", row["heard"] or "未识别到", flags]
        text.append("| " + " | ".join(cell.replace("|", "\\|").replace("\n"," ") for cell in cells) + " |")
    text += ["", "[逐句识别字幕](heard.srt) · [原声时间与逐字对照](dialogue.json)", ""]
    return "\n".join(text)


def audit(directory, spec):
    key = digest(portable.identity(directory, spec))
    root = directory/"role-work"/spec["episode"]/"dialogue-audit"/key
    root.mkdir(parents=True, exist_ok=True)
    with core.project_lock(root, wait=True):
        for r in (spec["video"],spec["script"]):
            media.verified(r)
        index = root/"receipt.json"
        if index.is_file():
            try:
                stamp = core.read_json(index)
            except Error:
                stamp = None
            if valid(stamp, key):
                return stamp
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            work = Path(tmp)
            duration, window, segments, engine = extract(work, spec)
            words = units(segments, window)
            cues, rows = compare(spec, words, duration, window)
            report = dict(spec, duration_ms=duration, engine=engine, window_ms=window,
                          words=words, cues=cues, comparisons=rows)
            folder = root/uuid4().hex
            folder.mkdir()
            path = folder/"dialogue.json"
            media.write_json(path, report)
            sheet = folder/"review.md"
            sheet.write_text(listening_sheet(report), encoding="utf-8")
            captions = folder/"heard.srt"
            captions.write_text(srt(cues), encoding="utf-8")
            for r in (spec["video"],spec["script"]):
                media.verified(r)
            context = []
            if spec["scope_ms"]:
                context = [{"text":w["text"],"start_ms":w["start_ms"],"end_ms":w["end_ms"]} for w in words
                           if w["end_ms"] <= spec["scope_ms"][0] or w["start_ms"] >= spec["scope_ms"][1]]
            stamp = {"key":key, "review_sheet":ref(sheet), "reference_kind":spec["reference_kind"], "context":context, "report":ref(path), "subtitles":ref(captions), "cue_count":len(cues),
                     "issues":[r for r in rows if r["flags"]], "window_ms":window, "scope_ms":spec["scope_ms"]}
            media.write_json(index, stamp)
            return stamp


def valid(stamp, key):
    if not isinstance(stamp,dict) or stamp.get("key") != key:
        return False
    for field in ("report","subtitles","review_sheet"):
        entry = stamp.get(field)
        if not isinstance(entry,dict) or not isinstance(entry.get("file"),str):
            return False
        path = Path(entry["file"])
        if not path.is_file() or core.sha256(path)!=entry.get("sha256"):
            return False
    return True


def review(stamp, data, decision):
    """Bind listening decisions to this report, preserving the raw ASR and exporting a separate checked SRT."""
    media.verified(stamp["report"])
    report = core.read_json(Path(stamp["report"]["file"]))
    feedback = data.get("dialogue_review")
    if feedback is None:
        if decision == "pass" and any(r["flags"] for r in report["comparisons"]):
            raise Error("Resolve each flagged dialogue difference in dialogue_review before final pass")
        feedback = {"report_sha256":stamp["report"]["sha256"], "items":[]}
    if (not isinstance(feedback, dict) or feedback.get("report_sha256") != stamp["report"]["sha256"]
            or not isinstance(feedback.get("items"), list)):
        raise Error("Dialogue review must identify the current report and its items")
    rows = {r["id"]:r for r in report["comparisons"]}
    resolutions = {}
    for item in feedback["items"]:
        if (not isinstance(item, dict) or not isinstance(item.get("id"),str) or item["id"] not in rows
                or item["id"] in resolutions or item.get("decision") not in ("as_heard","correct_caption","revise_audio")
                or not isinstance(item.get("evidence"),str) or not item["evidence"].strip()):
            raise Error("Each dialogue resolution needs a distinct current ID, listening decision and evidence")
        if item["decision"]=="revise_audio" and decision=="pass":
            raise Error("A confirmed audio defect must be revised before passing")
        if (item["decision"]=="correct_caption") != ("cues" in item):
            raise Error("Supply replacement cues only for a caption correction")
        resolutions[item["id"]]=item
    result = {"report":stamp["report"], "scope_ms":stamp["scope_ms"], "reference_kind":report["reference_kind"], "resolutions":feedback["items"]}
    if decision != "pass":
        return result, [stamp["report"]]
    if any(r["flags"] and r["id"] not in resolutions for r in rows.values()):
        raise Error("Unresolved dialogue differences remain")
    checked = []
    for row in rows.values():
        item = resolutions.get(row["id"], {})
        cues = [dict(report["cues"][j]) for j in row["cue_indices"]]
        if not row["flags"] and len(cues)==len(row["reference"])==1:
            cues[0]["text"] = row["reference"][0]["text"]
        cues = item.get("cues", cues)
        if not isinstance(cues,list) or (item.get("decision")=="correct_caption" and row["reference"] and not cues):
            raise Error("Replacement cues must be a list of actual timed sentences")
        for cue in cues:
            if (not isinstance(cue,dict) or not isinstance(cue.get("text"),str) or not cue["text"].strip()
                    or any(type(cue.get(k)) is not int for k in ("start_ms","end_ms"))
                    or not report["window_ms"][0] <= cue["start_ms"] < cue["end_ms"] <= report["window_ms"][1]
                    or (checked and cue["start_ms"] < checked[-1]["end_ms"])):
                raise Error("Checked subtitle cues must be ordered within the actual audio window")
            checked.append(cue)
    folder = Path(stamp["report"]["file"]).parent
    content = srt(checked).encode("utf-8")
    sha = hashlib.sha256(content).hexdigest()
    path = folder / ("checked-"+sha+".srt")
    with tempfile.NamedTemporaryFile(dir=folder, delete=False) as f:
        f.write(content)
    os.replace(f.name, path)
    result["subtitles"] = ref(path)
    return result, [stamp["report"], result["subtitles"]]
