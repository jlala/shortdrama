"""Versioned handoffs between episode masters, creative orders, and shot dependencies."""
import os
import re
import shutil
import tempfile
from pathlib import Path

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.platform import canvas_assets as art

Error = core.WorkflowError


def preceding(ep, state):
    match = re.fullmatch(r"E(\d+)", ep)
    if match and int(match[1]) > 0:
        previous = "E" + str(int(match[1]) - 1).zfill(len(match[1]))
        if previous in state.get("current_final", {}):
            return previous
    return None


def text(value, field):
    if not isinstance(value, str) or not value.strip():
        raise Error("Missing continuity " + field)
    return value.strip()


def ending_states(rows, frames, assets):
    """Observations use the final cut's frame clock. Art versions describe appearance only."""
    if not isinstance(rows, list):
        raise Error("ending_state must be a list of character and prop observations")
    seen, result = set(), []
    for row in rows:
        if not isinstance(row, dict) or row.get("kind") not in ("character", "prop"):
            raise Error("Continuity observation requires kind character or prop")
        name = text(row.get("name"), "name")
        kind, aid = row["kind"], row.get("asset_id")
        if (kind, name) in seen:
            raise Error("Duplicate ending state for " + name)
        seen.add((kind, name))
        if aid is None:
            matches = [key for key,value in assets.items() if value == kind and key.rsplit("@",1)[0] == name]
            if len(matches) == 1:
                aid = matches[0]
        if aid is not None and (not isinstance(aid, str) or assets.get(aid) != kind):
            raise Error("Unknown or mismatched continuity asset for " + name)
        status = row.get("status", "observed")
        item = {"kind": kind, "name": name, "state": text(row.get("state"), "state"), "status": status}
        if status == "observed":
            frame = row.get("frame")
            if type(frame) is not int or not 0 <= frame < frames:
                raise Error("Ending-state evidence must cite a frame of the edited candidate")
            item["frame"] = frame
        elif status != "needs_check":
            raise Error("Ending state must be observed or needs_check")
        if aid:
            item["asset_id"] = aid
        result.append(item)
    return result


def snapshot(record):
    source = {"file": record["snapshot"], "sha256": record["artifact"]["sha256"]}
    media.verified(source)
    return core.read_json(Path(source["file"]))


def asset_kinds(flow):
    return {a["id"]:a["kind"] for a in snapshot(flow["accepted"]["art-director"])["assets"]}


def approved_assets(directory, project, flow):
    approved = flow["accepted"]["art-director"]
    by_file = {r["file"]:r for r in approved["references"]}
    assets = []
    for a in snapshot(approved)["assets"]:
        files = [by_file.get(str((directory / name).resolve())) for name in a["files"]]
        if not all(files):
            raise Error("Missing approved asset file in handoff: " + a["id"])
        assets.append({k:a[k] for k in ("id","kind","look")} | {"files":files})
    cloud = art.confirmed(directory, project, flow)
    stamp = flow.get("asset_sync", {})
    if stamp.get("status") == "verified" and not cloud:
        raise Error("Cannot verify the accepted art's canvas receipt")
    return assets, cloud


def freeze_file(directory, source, bucket):
    """Publish complete content under its hash, across retries and episode versions."""
    media.verified(source)
    path = Path(source["file"])
    folder = directory/"media"/bucket
    folder.mkdir(parents=True, exist_ok=True)
    target = folder/(source["sha256"] + path.suffix.lower())
    stored = {"file":str(target), "sha256":source["sha256"]}
    if target.is_file():
        media.verified(stored)
        return stored
    with tempfile.TemporaryDirectory(dir=folder) as tmp:
        pending = Path(tmp)/"copy"
        shutil.copyfile(path, pending)
        media.verified({"file":str(pending), "sha256":source["sha256"]})
        os.replace(pending, target)
    return stored


def freeze_assets(directory, assets, cloud):
    if not isinstance(assets, list):
        raise Error("Expected a reusable asset list")
    result, seen = [], set()
    for a in assets:
        if not isinstance(a, dict) or a.get("kind") not in art.TYPES:
            raise Error("Invalid reusable asset")
        aid = text(a.get("id"), "asset id")
        if "@" not in aid or not all(aid.rsplit("@", 1)) or aid in seen:
            raise Error("Reusable assets need distinct versioned IDs")
        seen.add(aid)
        images = a.get("files")
        if not isinstance(images, list) or not images:
            raise Error("Missing approved images for " + aid)
        views = []
        remote = cloud["assets"].get(aid, []) if cloud else []
        if cloud and aid in cloud["assets"] and len(remote) != len(images):
            raise Error("Canvas views differ from approved assets: " + aid)
        for i, source in enumerate(images):
            if not isinstance(source, dict):
                raise Error("Asset files need a path and approved SHA-256")
            path = (directory / text(source.get("file"), "file")).resolve()
            checksum = text(source.get("sha256"), "file SHA-256")
            stored = freeze_file(directory, {"file":str(path), "sha256":checksum}, "handoff-assets")
            view = {"file":stored["file"], "sha256":checksum, "original":str(path)}
            if remote:
                node = remote[i]
                back = node.get("readback") if isinstance(node,dict) else None
                if (not isinstance(back,dict) or node.get("sha256") != checksum or back.get("status") != "ready"
                        or back.get("node_id") != node.get("node_id") or back.get("key") != node.get("key")
                        or back.get("selected_resource_id") != node.get("resource_id")
                        or back.get("configured_resource_id") != node.get("resource_id")
                        or not node.get("node_id") or not node.get("resource_id")):
                    raise Error("Mismatched approved canvas image for " + aid)
                view["canvas"] = {k:node[k] for k in ("key","node_id","resource_id")}
            views.append(view)
        result.append({"id":aid, "kind":a["kind"], "look":text(a.get("look"), "asset appearance"), "files":views})
    return result


def read(stamp, *, verify_assets=True):
    media.verified(stamp)
    package = core.read_json(Path(stamp["file"]))
    if package.get("episode_id") != stamp["episode_id"] or package.get("version") != stamp["version"]:
        raise Error("Handoff belongs to a different episode or version")
    media.verified(package["tail"])
    media.verified(package["video"])
    if verify_assets:
        for source in package.get("sources", []):
            media.verified(source)
        for asset in package["assets"]:
            for image in asset["files"]:
                media.verified(image)
    return package


def summary(package, source):
    path = Path(source).with_suffix(".md")
    def link(label, file):
        return "[{}](<{}>)".format(label, os.path.relpath(file,path.parent))
    lines = [f"# {package['episode_id']} {package['version']} 续集交接", "",
             f"定稿共 {package['frames']} 帧，接续使用 f{package['tail']['frame']}。", "",
             link("实际末帧",package["tail"]["file"])+" · "+link("定稿实片",package["video"]["file"])]
    for kind, title in (("character","人物"), ("prop","道具")):
        lines.extend(["", "## "+title, ""])
        rows = [r for r in package["ending_state"] if r["kind"] == kind]
        for r in rows:
            frame = f"实片 f{r['frame']}" if r["status"] == "observed" else "待核对"
            lines.append(f"- **{r['name']}**（{frame}）　{r['state']}")
        if not rows:
            lines.append("本版没有已登记的观察。")
    lines.extend(["", "## 可复用资产", ""])
    for a in package["assets"]:
        pictures = "、".join(link(f"参考图 {i}", f["file"]) for i,f in enumerate(a["files"],1))
        lines.append(f"- **{a['id']}**　{a['look']} {pictures}")
    if not package["assets"]:
        lines.append("本版没有已登记的资产。")
    if package.get("limitations"):
        lines.extend(["", *package["limitations"]])
    lines.extend(["",link("版本、校验值与来源记录",source),""])
    content = "\n".join(lines)
    if not path.is_file() or path.read_text(encoding="utf-8") != content:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as stream:
            stream.write(content)
        os.replace(stream.name,path)
    return {"file":str(path),"sha256":core.sha256(path)}


def materialize(directory, project, state, ep, version, *, flow=None, repair=False, evidence=None):
    """Caller holds the project lock and commits this pointer together with the final selection."""
    final = state.get("finals", {}).get(ep, {}).get(version)
    if not final:
        raise Error("Choose an existing locked episode version")
    video = {"file":str((directory/final["file"]).resolve()), "sha256":final["sha256"]}
    tail = {"file":str((directory/final["tail"]).resolve()), "sha256":final["tail_sha256"], "frame":final["last_frame"]}
    registry = state.setdefault("episode_handoffs", {}).setdefault(ep, {})
    existing = registry.get(version)
    evidence_id = art.fingerprint(evidence) if evidence is not None else None
    if existing:
        prior_packet = read(existing)
        if prior_packet["video"]["sha256"] != video["sha256"] or prior_packet["tail"] != tail:
            raise Error("Existing continuity handoff differs from the locked final")
        if evidence is None or existing.get("evidence_id") == evidence_id:
            registry[version] = dict(existing, summary=summary(prior_packet,existing["file"]))
            return registry[version]
        if existing["mode"] != "archive_pending":
            raise Error("This locked version already has a different handoff")
    media.verified(tail)
    video = freeze_file(directory, video, "handoff-masters")
    package = {"project_id":project["project_id"], "episode_id":ep, "version":version, "video":video,
               "frames":final["frames"], "tail":tail, "assets":[], "ending_state":[], "sources":[],
               "mode":"archive_pending"}
    assets, rows, cloud = [], [], None
    if flow is None and evidence is None:
        historical = state.get("role_workflows", {}).get(ep)
        accepted = (historical or {}).get("accepted", {})
        reviewed = accepted.get("quality-reviewer", {}).get("details", {})
        if ("art-director" in accepted and reviewed.get("decision")=="pass"
                and reviewed.get("video_sha256")==final["sha256"]):
            flow = historical
    if evidence is not None:
        if (evidence.get("episode_id"), evidence.get("version"), evidence.get("video_sha256")) != (ep, version, video["sha256"]):
            raise Error("Archival evidence must identify this exact episode, version and video SHA-256")
        for source in evidence.get("sources", []):
            if not isinstance(source, dict):
                raise Error("Invalid archival evidence source")
            r = {"file":str((directory/text(source.get("file"),"source")).resolve()), "sha256":source.get("sha256")}
            media.verified(r)
            package["sources"].append(dict(freeze_file(directory,r,"handoff-evidence"), original=r["file"]))
        assets, rows = evidence.get("assets", []), evidence.get("ending_state", [])
        receipt = evidence.get("canvas_receipt")
        if receipt:
            if not isinstance(receipt,dict):
                raise Error("Expected a signed archival canvas receipt")
            receipt = {"file":str((directory/text(receipt.get("file"),"canvas receipt")).resolve()),
                       "sha256":receipt.get("sha256")}
            media.verified(receipt)
            cloud = core.read_json(Path(receipt["file"]))
            for field in ("project_id","team_id"):
                art.decimal_id(cloud.get(field),field)
            binding = art.target(directory, project) or {}
            if (cloud.get("episode_id") != ep or not isinstance(cloud.get("assets"), dict)
                    or any(binding.get(k) not in (None, cloud.get(k)) for k in ("project_id","team_id"))
                    or cloud.get("mapping_id") != art.fingerprint({k:v for k,v in cloud.items() if k not in ("mapping_id","verified_at")})):
                raise Error("Archival canvas receipt does not match the episode or canvas")
            package["sources"].append(dict(freeze_file(directory,receipt,"handoff-evidence"), original=receipt["file"]))
        package["mode"] = "archival_review"
    elif flow and repair:
        change = flow["change"]
        old = change["pinned_at_start"]
        base = state["finals"][ep].get(old, {})
        if (base.get("sha256") == change["base"]["sha256"] and old != version
                and flow["accepted"]["film-editor"]["details"].get("preserved_video")
                and tail["sha256"] == base["tail_sha256"]):
            prior = materialize(directory, project, state, ep, old)
            original = read(prior)
            for field in ("assets", "ending_state", "canvas", "pending", "limitations"):
                if field in original:
                    package[field] = original[field]
            qa = flow["accepted"]["quality-reviewer"]
            proof = {"file":qa["snapshot"], "sha256":qa["artifact"]["sha256"]}
            media.verified(proof)
            package.update(mode="picture_preserved", inherited_from=prior, sources=[proof])
    elif flow:
        qc = flow["accepted"]["quality-reviewer"]
        if qc["details"]["decision"] != "pass" or qc["details"]["video_sha256"] != video["sha256"]:
            raise Error("Continuity evidence is for a different candidate")
        assets, cloud = approved_assets(directory, project, flow)
        rows = qc["details"].get("ending_state", [])
        package.update(mode="reviewed", sources=[{"file":qc["snapshot"],"sha256":qc["artifact"]["sha256"]}])
        media.verified(package["sources"][0])
    if package["mode"] != "picture_preserved":
        package["assets"] = freeze_assets(directory, assets, cloud)
        kinds = {a["id"]:a["kind"] for a in package["assets"]}
        package["ending_state"] = ending_states(rows, final["frames"], kinds)
        accounted = {r.get("asset_id") for r in package["ending_state"]}
        for aid, kind in kinds.items():
            if kind in ("character","prop") and aid not in accounted:
                package["ending_state"].append({"kind":kind, "asset_id":aid, "name":aid.rsplit("@",1)[0],
                    "status":"needs_check", "state":"本版缺少该项的片末观察，请回看最后一次出镜。"})
        package["pending"] = [r.get("asset_id",r["name"]) for r in package["ending_state"] if r["status"] == "needs_check"]
        if package["mode"] == "archive_pending":
            package["limitations"] = ["仅有定稿和实际末帧记录；人物、道具和可复用资产待补录。"]
        if cloud:
            package["canvas"] = {k:cloud[k] for k in ("project_id","team_id","mapping_id")}
    folder = directory/"role-work"/ep/"handoffs"/version
    folder.mkdir(parents=True, exist_ok=True)
    path = folder/(art.fingerprint(package)+".json")
    media.write_json(path, package)
    stamp = {"file":str(path), "sha256":core.sha256(path), "episode_id":ep, "version":version,
             "mode":package["mode"], "evidence_id":evidence_id}
    stamp["summary"] = summary(package,path)
    registry[version] = stamp
    return stamp


def stale_shots(directory, state, episode, *, include_confirmed=False):
    """Resolve explicit state/frame references and exact historical tail paths, then follow shot dependencies."""
    active = {core.shot_key(s):s for s in core.batch_shots(episode)}
    current = state.get("current_final", {})
    old_paths = {str((directory/f["tail"]).resolve()):(ep,v) for ep,versions in state.get("finals", {}).items()
                 for v,f in versions.items() if current.get(ep) and current[ep] != v and f.get("tail")}
    opening = state.get("role_workflows", {}).get(episode.get("episode_id"), {})
    parent, opened = opening.get("previous"), opening.get("previous_version")
    old_master = state.get("finals", {}).get(parent, {}).get(opened) if current.get(parent) != opened else None
    direct, children, hashes = {}, {}, {}
    for key, shot in active.items():
        setup = shot.get("schedule") or {}
        link = setup.get("from_final")
        refs = {}
        if isinstance(link, dict) and isinstance(link.get("episode"),str):
            ep, v = link["episode"], link.get("version")
            if not isinstance(v, str):
                raise Error("from_final requires a version")
            if current.get(ep) and current[ep] != v:
                refs[(ep,v)] = (link.get("kind"),link.get("check"))
            derived = link.get("derivation")
            if current.get(ep) == v and isinstance(derived,dict):
                sha = derived.get("source_sha256")
                if sha and sha != state["finals"][ep][v]["tail_sha256"]:
                    for prev, master in state["finals"][ep].items():
                        if master["tail_sha256"] == sha:
                            refs[(ep,prev)] = ("frame","派生首帧登记的源摘要属于旧版")
        for r in shot.get("references", []):
            if isinstance(r,dict) and isinstance(r.get("file"),str) and r["file"]:
                path = (directory / r["file"]).resolve()
                old = old_paths.get(str(path))
                if (not old and old_master and r.get("usage")=="firstFrame" and
                        not (isinstance(link,dict) and link.get("episode")==parent and link.get("version")==current[parent])):
                    if path not in hashes:
                        hashes[path] = core.sha256(path) if path.is_file() else None
                    if hashes[path] == old_master["tail_sha256"]:
                        refs[(parent,opened)] = ("frame","首帧副本与开工所用上集末帧摘要相同")
                if old:
                    refs[old] = ("frame",refs.get(old, (None,"镜头参考直接使用旧定稿末帧"))[1])
        for (ep,v),(kind,check) in refs.items():
            fresh = state["finals"][ep][current[ep]]
            old = state["finals"][ep].get(v, {})
            files = []
            for image in shot.get("references", []):
                if isinstance(image,dict) and isinstance(image.get("file"),str) and image["file"]:
                    path = (directory/image["file"]).resolve()
                    if path not in hashes:
                        hashes[path] = core.sha256(path) if path.is_file() else None
                    files.append(hashes[path])
            token = art.fingerprint([episode.get("episode_id"), shot, files, ep, v, current[ep], old.get("sha256"),
                                     old.get("tail_sha256"), fresh["sha256"], fresh["tail_sha256"],
                                     state.get("episode_handoffs", {}).get(ep, {}).get(current[ep], {}).get("sha256")])
            confirmed = state.get("handoff_checks", {}).get(episode.get("episode_id"), {}).get(token)
            if confirmed and not include_confirmed:
                continue
            direct.setdefault(key, []).append({"episode":ep, "old_version":v, "current_version":current[ep],
                "token":token, "confirmed":confirmed, "old_tail":old.get("tail"), "old_tail_sha256":old.get("tail_sha256"),
                "old_handoff":state.get("episode_handoffs", {}).get(ep, {}).get(v),
                "kind":kind, "check":check, "current_tail":fresh["tail"], "tail_sha256":fresh["tail_sha256"],
                "handoff":state.get("episode_handoffs", {}).get(ep, {}).get(current[ep])})
        for after in setup.get("after", []):
            if isinstance(after,dict) and isinstance(after.get("shot"),str):
                children.setdefault(after["shot"], []).append(key)
    roots = {}
    for root in direct:
        stack = [root]
        while stack:
            key = stack.pop()
            origins = roots.setdefault(key, set())
            if root not in origins:
                origins.add(root)
                stack.extend(children.get(key, []))
    return [{"shot":key, "relation":"direct" if key in direct else "dependent",
             "roots":sorted(roots[key]), "references":direct.get(key, []),
             "via":[link["shot"] for link in (active[key].get("schedule") or {}).get("after", [])
                    if isinstance(link,dict) and link.get("shot") in roots]} for key in active if key in roots]


def confirm(directory, state, episode, key, parent, version, token, note):
    rows = stale_shots(directory,state,episode,include_confirmed=True)
    match = next((r for row in rows if row["shot"] == key for r in row["references"]
                  if r["episode"] == parent and r["current_version"] == version and r["token"] == token), None)
    if not match:
        raise Error("Continuity review is stale; read the current shot and version from plan")
    note = text(note, "review evidence")
    for v in (match["old_version"],version):
        base = state["finals"][parent].get(v)
        if not base:
            raise Error("The referenced original final is unavailable for review")
        stamp = state.get("episode_handoffs", {}).get(parent, {}).get(v)
        if stamp:
            read(stamp)
        else:
            media.verified({"file":str((directory/base["file"]).resolve()),"sha256":base["sha256"]})
        media.verified({"file":str((directory/base["tail"]).resolve()), "sha256":base["tail_sha256"]})
    if match["kind"] == "frame" and match["old_tail_sha256"] != match["tail_sha256"]:
        raise Error("Actual last frame changed; revise the shot and bind the updated frame")
    ledger = state.setdefault("handoff_checks", {}).setdefault(episode["episode_id"], {})
    if token not in ledger:
        ledger[token] = {"shot":key, "episode":parent, "old_version":match["old_version"],
                         "current_version":version, "note":note, "at":core.timestamp()}
        core.write_state(directory,state)
    return ledger[token]


def opening_updates(state, parent=None):
    updates = []
    for ep, flow in state.get("role_workflows", {}).items():
        source, old = flow.get("previous"), flow.get("previous_version")
        latest = state.get("current_final", {}).get(source)
        if old and latest and old != latest and (parent is None or source == parent):
            updates.append({"episode_id":ep, "previous_episode":source, "opening_version":old, "current_version":latest,
                            "handoff":state.get("episode_handoffs", {}).get(source, {}).get(latest)})
    return updates


def downstream(directory, state, source_episode=None):
    reports = []
    paths = [directory/"shots.json", *sorted((directory/"shots").glob("*.json"))]
    for path in paths:
        if not path.is_file():
            continue
        try:
            sheet = core.read_json(path)
            if sheet.get("project_id") != state["project_id"] or not sheet.get("shots"):
                continue
            rows = stale_shots(directory, state, sheet)
            if source_episode:
                roots = {r["shot"] for r in rows if any(v["episode"]==source_episode for v in r["references"])}
                rows = [r for r in rows if roots.intersection(r["roots"])]
            if rows:
                reports.append({"episode_id":sheet.get("episode_id"), "sheet":str(path), "shots":rows})
        except (Error, KeyError, TypeError, ValueError, AttributeError) as exc:
            reports.append({"sheet":str(path), "error":str(exc)})
    return reports
