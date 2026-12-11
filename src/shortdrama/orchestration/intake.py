"""Route a production request into the existing full-episode or dialogue order."""

import bisect
import json
from fractions import Fraction
import re
import tempfile
from pathlib import Path

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.media import dialogue_audit
from shortdrama.orchestration import episode_handoff as handoffs
from shortdrama.orchestration import role_flow as roles

Error = core.WorkflowError
DIGITS = "零一二三四五六七八九"
EP = re.compile(
    r"(?i)(?<![A-Za-z0-9])E(\d+)(?![A-Za-z0-9])|第\s*([0-9]+|[零〇一二两三四五六七八九十百千]+)\s*集"
)
QUOTED = re.compile(r"[「『“\"‘](.+?)[」』”\"’]")
FRAMES = re.compile(r"(?:第\s*|[fF]\s*|帧\s*)?(\d+)\s*[-–—至到]\s*(?:第\s*|[fF]\s*)?(\d+)\s*帧")


def number(raw):
    if raw.isascii() and raw.isdecimal():
        return int(raw)
    raw = raw.replace("〇", "零").replace("两", "二")
    if all(c in DIGITS for c in raw):
        return int("".join(str(DIGITS.index(c)) for c in raw))
    total = digit = 0
    for c in raw:
        if c in DIGITS:
            digit = DIGITS.index(c)
        else:
            total += (digit or 1) * {"十": 10, "百": 100, "千": 1000}[c]
            digit = 0
    return total + digit


def clarify(note, **fields):
    return dict(next_action="needs_input", note=note, **fields)


def classify(directory, request, provider=None, project=None):
    # Use the obvious commands offline; let the project director interpret other wording.
    lines = QUOTED.findall(request)
    instruction = QUOTED.sub("", request)
    dialogue = re.search(r"对白|台词|读音|发音|念白|重配音", instruction)
    new = re.search(r"下一集|开新集|新一集|制作第|开拍第|做第|开工第|新开第", instruction)
    negated = re.search(r"不要|不做|别做|别改|先别|取消|是否|能否", instruction)
    narrow = (
        dialogue
        and not new
        and not negated
        and re.search(r"修|改|换|重录|重配|纠正", instruction)
        and not re.search(r"改剧[本情]|重拍|改画面|改分镜", instruction)
    )
    if (not new and not dialogue and not negated and
            re.search(r"局部修画|修画面|只修.{0,24}(?:画面|背景|窗格)|画面局修", instruction)):
        return {"route": "picture_fix"}
    if narrow and (len(lines) in (1, 2) or FRAMES.search(instruction) or requested_times(instruction)):
        if len(lines) == 1 and re.search(
            r"(?:改成|改为|换成|换为|目标对白[：:]?)\s*$", request[: QUOTED.search(request).start()]
        ):
            return {"route": "dialogue_fix", "target": lines[0]}
        return {
            "route": "dialogue_fix",
            "original": lines[0] if lines else "",
            "target": lines[1] if len(lines) == 2 else "",
        }
    if new and not dialogue and not negated:
        return {"route": "new_episode"}
    if re.fullmatch(
        r"\s*(?:继续|接着做|继续制作|续做)(?:第[\d一二三四五六七八九十]+集|本集|制作)?[。！!\s]*", request
    ):
        return {"route": "resume"}
    packet = {
        "stage": "intake",
        "request": request,
        "output": "判断实际制作意图。content 交 JSON，route 为 new_episode、dialogue_fix、picture_fix、resume 或 clarify。"
        "对白局修可填 original、target，逐字摘自请求。若涉及重拍、混合范围或仅询问、取消、意图不明，交 clarify 和具体问题。",
    }
    if roles.resolve_provider(directory, explicit=provider, project=project, for_subprocess=True) == "gemini":
        return {
            "route": "clarify",
            "note": "当前后端为 gemini 宿主模式，请明确开新集、对白修订或画面局修范围。",
        }
    with roles.director_lock(directory):
        reply = roles.run_codex(directory, packet)
    if reply.get("status") != "ready":
        return {"route": "clarify", "note": reply.get("note") or "请说明开新集还是修订哪句对白。"}
    result = json.loads(roles.required_text(reply.get("content"), "intake decision"))
    if not isinstance(result, dict) or result.get("route") not in (
        "new_episode",
        "dialogue_fix",
        "picture_fix",
        "resume",
        "clarify",
    ):
        raise Error("Invalid director intake decision")
    for field in ("original", "target"):
        value = result.get(field, "")
        if not isinstance(value, str) or value not in request:
            raise Error("Dialogue intake must quote the user's request exactly")
    return result


def checked_span(project, ep, base, original):
    # Select only a unique utterance, using timings bound to the exact master.
    subtitles = base.get("dialogue", {})
    matches = []
    if subtitles.get("scope_ms") is None and subtitles.get("subtitles"):
        media.verified(subtitles["subtitles"])
        cues = dialogue_audit.read_checked_cues(Path(subtitles["subtitles"]["file"]))
        norms = dialogue_audit.normal_forms([original] + [cue["text"] for cue in cues])
        matches = [cue for cue, norm in zip(cues, norms[1:]) if norm == norms[0] and norm]
        if not matches:
            possible = [cue for cue, norm in zip(cues, norms[1:]) if norms[0] and norms[0] in norm]
            if possible:
                return clarify(
                    "原句只匹配到字幕的一部分，请选择整句或给出精确范围。", episode=ep, matches=possible
                )
    else:
        path = Path(base["file"])
        media.verified({"file": str(path), "sha256": base["sha256"]})
        _, model = dialogue_audit.settings(project)
        with tempfile.TemporaryDirectory() as work:
            spec = {"video": {"file": str(path), "sha256": base["sha256"]}, "scope_ms": None, "model": model}
            _, window, segments, _ = dialogue_audit.extract(Path(work), spec)
            words = dialogue_audit.units(segments, window)
        forms = dialogue_audit.normal_forms([original] + [w["text"] for w in words])
        needle = forms[0]
        units = [(word, norm) for word, norm in zip(words, forms[1:]) if norm]
        for i in range(len(units)):
            heard = ""
            first = units[i][0]
            for j in range(i, len(units)):
                last, norm = units[j]
                heard += norm
                if not needle.startswith(heard):
                    break
                if heard == needle:
                    matches.append(
                        {"text": original, "start_ms": first["start_ms"], "end_ms": last["end_ms"]}
                    )
                    break
    if len(matches) != 1:
        return clarify(
            "需要唯一的原句位置。请给完整原句或明确的起止帧（右端不含）。",
            episode=ep,
            matches=[{k: c[k] for k in ("start_ms", "end_ms", "text")} for c in matches],
        )
    cue = matches[0]
    return time_span(base, cue["start_ms"], cue["end_ms"])


def time_span(base, start_ms, end_ms):
    points = media.frame_positions(Path(base["file"]))
    if None in points:
        raise Error("Cannot establish the master frame clock")
    times = [round(p * 1000) for p in points]
    if not times[0] <= start_ms < end_ms <= times[-1] + 1:
        raise Error("Subtitle range is outside the video")
    return [
        max(0, bisect.bisect_right(times, start_ms) - 1),
        min(len(points) - 1, bisect.bisect_left(times, end_ms)),
    ]


def address(directory, state, args, request, route):
    finals = state.get("current_final", {})
    flows = state.get("role_workflows", {})
    known = set(finals) | set(flows)
    known.update(p.stem for p in (directory / "story").glob("E*.md") if re.fullmatch(r"E\d+", p.stem))
    known.update(p.stem for p in (directory / "shots").glob("E*.json") if re.fullmatch(r"E\d+", p.stem))
    sequential = sorted((e for e in known if re.fullmatch(r"E\d+", e)), key=lambda e: int(e[1:]))
    width = len(sequential[-1]) - 1 if sequential else 2
    episodes, parents = set(), set()
    instruction = QUOTED.sub("", request)
    for match in EP.finditer(instruction):
        raw = match[1] or match[2]
        value = number(raw)
        same = [e for e in known if re.fullmatch(r"E\d+", e) and int(e[1:]) == value]
        name = (
            same[0]
            if len(same) == 1
            else "E" + str(value).zfill(max(width, len(raw) if raw.isdigit() else 0))
        )
        if route == "new_episode" and re.search(
            r"(?:承接|接续|衔接|接|从)\s*$", instruction[: match.start()]
        ):
            parents.add(name)
        else:
            episodes.add(name)
    if len(parents) > 1 or parents - set(finals):
        return clarify("请指定一份已锁定的上集定稿。", episodes=sorted(parents))
    if args.episode:
        core.identifier(args.episode, "episode")
        episodes.add(args.episode)
    if len(episodes) > 1:
        return clarify("请求涉及多个集号，请指定本次制作的一集。", episodes=sorted(episodes))
    parent = next(iter(parents), None)
    if episodes:
        return episodes.pop(), parent
    if parent:
        return "E" + str(int(parent[1:]) + 1).zfill(len(parent) - 1), parent
    if route == "resume":
        active = set(ep for ep, flow in flows.items() if not flow.get("pinned"))
        active.update(
            ep
            for ep, repairs in state.get("dialogue_repairs", {}).items()
            if any(not r.get("pinned") and not r.get("shot_selection") for r in repairs.values())
        )
        return (
            (active.pop(), None)
            if len(active) == 1
            else clarify("请指定要继续的集号。", episodes=sorted(active))
        )
    numbered = [e for e in sequential if e in finals]
    if route == "picture_fix":
        return (next(iter(flows)), None) if len(flows) == 1 else clarify("请指定局修的集号和镜号。")
    if route == "dialogue_fix":
        return (numbered[-1], None) if numbered else clarify("请指定要修改的集号及定稿或候选底片。")
    return "E" + str(int(numbered[-1][1:]) + 1 if numbered else 1).zfill(width), None


CLOCK = r"\d+(?::\d{2}){0,2}(?:\.\d+)?"
TIME = re.compile(r"(?<![0-9:.])(" + CLOCK + r")\s*秒?\s*[-–—至到]\s*(" + CLOCK + r")(?![0-9:.])\s*(秒)?")


def requested_times(request):
    match = TIME.search(request)
    if not match or not (match[3] or ":" in match[1] or ":" in match[2]):
        return None
    values = []
    for clock in match.groups()[:2]:
        seconds = Fraction(0)
        for part in clock.split(":"):
            seconds = seconds * 60 + Fraction(part)
        values.append(round(seconds * 1000))
    return values


def describe(directory, args, state, request, intent, span):
    route = intent["route"]
    if route == "clarify":
        return clarify(intent.get("note") or "请说明本次要开新集、续做，还是只修一句对白。")
    target = address(directory, state, args, request, route)
    if isinstance(target, dict):
        return target
    ep, parent = target
    repair = args.repair
    orders = state.get("role_workflows", {})
    if route == "resume":
        repairs = [k for k, v in state.get("dialogue_repairs", {}).get(ep, {}).items() if not v.get("pinned") and not v.get("shot_selection")]
        if not repair and repairs and not re.search(r"整集|全流程", request):
            if len(repairs) > 1 or (ep in orders and not orders[ep].get("pinned")):
                return clarify("请指定整集或正在进行的对白返修单。", episode=ep, repairs=repairs)
            repair = repairs[0]
        if roles.order(state, ep, repair) is None:
            return clarify("该集没有对应的制作工单。", episode=ep)
        return {"next_action": "opened", "route": route, "episode": ep, "repair": repair, "reused": True}
    if route == "new_episode" and (repair or span or args.base_file or args.replacement_audio):
        return clarify("请求同时涉及整集和局修参数，请明确范围。")
    shot_key = getattr(args, "shot", None)
    if route == "picture_fix" and args.replacement_audio:
        return clarify("修画范围需要保留原音轨。", episode=ep)
    if route == "new_episode" and shot_key:
        return clarify("请指定单镜修订单或整集开工。", episode=ep)
    if route == "picture_fix" and not shot_key:
        tokens = re.findall(r"(?i)(?<![A-Za-z0-9])(?:E[0-9]+-)?S[0-9]+(?:@v[0-9]+)?(?![A-Za-z0-9])", QUOTED.sub("", request))
        sheet = core.episode_path(directory, ep)
        requested = {token.lower() for token in tokens}
        matches = []
        if sheet.is_file():
            for candidate in core.batch_shots(core.read_json(sheet)):
                key = core.shot_key(candidate)
                names = (key, candidate["shot_id"], key.rsplit("-", 1)[-1], candidate["shot_id"].rsplit("-", 1)[-1])
                if requested.intersection(name.lower() for name in names):
                    matches.append(key)
        if len(matches) != 1:
            return clarify("请用 --shot 指定一个当前镜号@版本。", episode=ep)
        shot_key = matches[0]
    key = roles.digest(
        [request, ep, route, repair, span, str(args.base_file or ""), str(args.replacement_audio or "")] + ([shot_key] if shot_key else [])
    )
    record = state.get("intake_requests", {}).get(key)
    if record:
        return dict(record, next_action="opened", reused=True)
    plan = {"key": key, "route": route, "episode": ep, "repair": None, "brief_text": request}
    if route == "new_episode":
        if ep in orders or ep in state.get("current_final", {}):
            return clarify("该集已有工单或定稿，请续做现有工单或指定另一集。", episode=ep)
        previous = parent or handoffs.preceding(ep, state)
        plan.update(previous=previous, previous_version=state.get("current_final", {}).get(previous))
        draft = directory / "story" / (ep + ".md")
        if draft.is_file():
            plan["brief_text"] += "\n\n已有分集剧本候选：" + str(draft.relative_to(directory))
        return plan
    plan["repair"] = repair or ("picture-" if route == "picture_fix" else "line-") + key[:12]
    if shot_key:
        _, sheet = core.load_inputs(directory, ep)
        shot = next((s for s in core.batch_shots(sheet) if core.shot_key(s) == shot_key), None)
        if not shot:
            return clarify("请指定本集当前采用的镜头版本。", episode=ep)
        take = media.local_result(directory, state, shot)
        if args.base_file and core.sha256(roles.project_file(directory, str(args.base_file))) != take["sha256"]:
            return clarify("底片文件与镜头当前候选不同。", episode=ep)
        plan.update(shot=shot_key, base={"file": take["file"], "sha256": take["sha256"]})
        if intent.get("target"):
            plan["brief_text"] += "\n\n目标对白：" + intent["target"]
        return plan
    pinned = state.get("current_final", {}).get(ep)
    versions = state.get("finals", {}).get(ep, {})
    requested = {
        v.lower() for v in re.findall(r"(?i)(?<![A-Za-z0-9])v\d+(?![A-Za-z0-9])", QUOTED.sub("", request))
    }
    if len(requested) > 1:
        return clarify("请指定一个返修底版。", episode=ep)
    version = next(iter(requested), pinned)
    base = versions.get(version)
    if args.base_file:
        path = roles.project_file(directory, str(args.base_file))
        checksum = core.sha256(path)
        if requested and (not base or base["sha256"] != checksum):
            return clarify("给定文件与指定定稿版本不一致。", episode=ep)
        if not base or base["sha256"] != checksum:
            base = {"file": str(path), "sha256": checksum}
        else:
            base = dict(base, file=str(path))
    elif requested and not base:
        return clarify("指定版本未锁定，请明确底片。", episode=ep)
    elif not base or (not requested and re.search(r"候选|待审版", QUOTED.sub("", request))):
        base = None
        candidate = orders.get(ep, {}).get("accepted", {}).get("film-editor", {}).get("details")
        if candidate:
            base = {"file": candidate["video"], "sha256": candidate["video_sha256"]}
    if not base:
        return clarify("找不到可核对的定稿或剪辑候选，请给 --base-file。", episode=ep)
    media.verified(base)
    plan.update(base=base, pinned=pinned)
    if intent.get("target"):
        plan["brief_text"] += "\n\n目标对白：" + intent["target"]
    return plan


def open_request(directory, args, request, intent, span, frame_window):
    # Locate dialogue outside the production lock. Adopt only the same episode and master.
    project = core.read_json(directory / "project.json")
    intent_plan = describe(directory, args, core.load_state(directory, project), request, intent, span)
    if "next_action" in intent_plan:
        return intent_plan
    ep, route, repair = intent_plan["episode"], intent_plan["route"], intent_plan["repair"]
    if route in ("dialogue_fix", "picture_fix") and not span:
        times = requested_times(QUOTED.sub("", request))
        if times:
            resolved = time_span(intent_plan["base"], *times)
        elif route == "picture_fix" and (after := re.search(r"第?([0-9]+(?:\.[0-9]+)?)\s*秒(?:起|以?后)", request)):
            end = media.frame_positions(Path(intent_plan["base"]["file"]))[-1]
            resolved = time_span(intent_plan["base"], round(float(after[1]) * 1000), round(end * 1000))
        elif intent.get("original"):
            resolved = checked_span(project, ep, intent_plan["base"], intent["original"])
        else:
            return clarify("请给出要定位的原句、时码或起止帧（右端不含）。", episode=ep)
        if isinstance(resolved, dict):
            return resolved
    else:
        resolved = span
    with core.project_lock(directory, wait=True):
        project = core.read_json(directory / "project.json")
        state = core.load_state(directory, project)
        current = describe(directory, args, state, request, intent, span)
        if current.get("next_action") == "opened" and current.get("episode") == ep:
            return current
        if current != intent_plan:
            return clarify("定位期间底片或工单已换版，请根据当前版本重新开工。", episode=ep)
        folder = directory / "role-work" / ep / "intake"
        folder.mkdir(parents=True, exist_ok=True)
        brief = folder / (current["key"] + ".md")
        content = current["brief_text"] + "\n"
        if brief.exists() and brief.read_text(encoding="utf-8") != content:
            raise Error("Original intake brief has changed")
        if not brief.exists():
            with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=folder, delete=False) as stream:
                stream.write(content)
            Path(stream.name).replace(brief)
        if route == "new_episode":
            roles.start(directory, project, state, ep, str(brief), current["previous"], persist=False)
        else:
            roles.start_repair(
                directory,
                state,
                ep,
                repair,
                str(brief),
                current["base"]["file"],
                *resolved,
                frame_window,
                str(args.replacement_audio) if args.replacement_audio else None,
                persist=False, kind=route, shot=current.get("shot"),
            )
        record = {"route": route, "episode": ep, "repair": repair, "brief": str(brief)}
        state.setdefault("intake_requests", {})[current["key"]] = record
        core.write_state(directory, state)
        return dict(record, next_action="opened", reused=False)
