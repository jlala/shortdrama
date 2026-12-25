"""Materialize approved short-drama shots and obtain non-generating node quotes."""
import copy
import re

from shortdrama.core import continuity
from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.platform import canvas_assets as art
from shortdrama.platform import novel_batch as novel, video_models

Error = core.WorkflowError


def enabled(directory, project):
    generator = project.get("generator")
    return (not project.get("example_only") and project.get("asset_sync") != "local"
            and (generator == "jimeng-novel" or
                 (generator is None and ((directory / ".jimeng/config.json").is_file()
                  or re.fullmatch(r"[0-9]+", str(project.get("canvas_project_id", ""))) is not None))))


def read_plan_nodes(directory, records):
    """Read registered nodes in their recorded canvas and space."""
    groups = {}
    for shot, record in records.items():
        project = art.decimal_id(record.get("project_id"), "canvas project ID")
        team = art.decimal_id(record.get("team_id"), "canvas team ID")
        node = art.decimal_id(record.get("node_id"), "video node ID")
        key = record.get("key")
        if not isinstance(key, str) or not key:
            raise Error("Missing canvas node key: " + shot)
        group = groups.setdefault((project, team), {})
        if node in group:
            raise Error("Duplicate canvas node in the shot ledger: " + shot)
        group[node] = (shot, key)

    result = {}
    for (project, team), group in groups.items():
        nodes = list(group)
        for offset in range(0, len(nodes), 100):
            batch = nodes[offset:offset + 100]
            keys = {node: group[node][1] for node in batch}
            observed = novel.read_video_nodes(directory, project, team, batch, keys)
            for node in batch:
                row = observed[node]
                if row.get("type") != "video":
                    raise Error("Unexpected canvas node type: " + group[node][0])
                task = row.get("state") or {}
                result[group[node][0]] = {
                    "status": row.get("status"),
                    "task_status": task.get("status"),
                    "has_run": bool(task.get("runId")),
                    "has_asset": bool(row.get("selectedAssetId") or task.get("selectedAssetId")),
                }
    return result


def frame_sources(shot):
    schedule = shot.get("schedule") or {}
    after = schedule.get("after", [])
    if not isinstance(after, list):
        raise Error(core.shot_key(shot) + ": expected shooting dependencies")
    links = list(after)
    if schedule.get("from_final"):
        links.append(schedule["from_final"])
    if any(not isinstance(link, dict) for link in links):
        raise Error(core.shot_key(shot) + ": invalid shooting dependency")
    return [link for link in links if link.get("kind") == "frame"]


def automatic_head(shot, link):
    if link.get("derivation"):
        return False
    native = shot["video_request"].get("references", [])
    if not isinstance(native, list):
        return False
    refs = shot["references"] + native
    return all(isinstance(r, dict) and r.get("usage") == "lastFrame" for r in refs)


def reference_specs(shot):
    """Combine native frozen references with ordered local files/slots supplied by the director."""
    key = core.shot_key(shot)
    raw = shot["video_request"].get("references", [])
    if not isinstance(raw, list):
        raise Error(key + ": video_request.references must be an array")
    result = []
    for i in range(max(len(raw), len(shot["references"]))):
        native = raw[i] if i < len(raw) else {}
        local = shot["references"][i] if i < len(shot["references"]) else {}
        if not isinstance(native, dict) or not isinstance(local, dict):
            raise Error(key + ": invalid video reference")
        if set(native) - {"ref", "name", "usage"}:
            raise Error(key + ": invalid native reference fields")
        rid = core.novel_reference_id(shot, i)
        for field in ("name", "usage"):
            if field in native and field in local and native[field] != local[field]:
                raise Error(key + ": conflicting reference " + field)
        implicit = "firstFrame" if i == 0 and frame_sources(shot) else "reference"
        usage = local.get("usage", native.get("usage", implicit))
        name = local.get("name", native.get("name"))
        if usage not in ("reference", "firstFrame", "lastFrame") or (name is not None and
                (not isinstance(name, str) or not name.strip())):
            raise Error(key + ": invalid reference usage or alias")
        result.append({"usage": usage, "name": name, "file": local.get("file"), "asset_version": local.get("asset_version"),
                       "resource_id": rid})
    return result


def check_continuation(shot, link, managed):
    """Check the actual slot, not just the local file in the art inventory."""
    if managed and link["kind"] == "frame" and automatic_head(shot, link):
        return
    if managed:
        specs = reference_specs(shot)
        usage = specs[0]["usage"] if specs else None
    else:
        native = shot["video_request"].get("references")
        if not isinstance(native, list) or not native or not isinstance(native[0], dict):
            raise Error("缺少短剧画布接续参考")
        usage = native[0].get("usage")
        rid = core.novel_reference_id(shot, 0)
        if not rid or not shot["references"] or shot["references"][0].get("novel_resource_id") != rid:
            raise Error("本地接续图与画布引用未绑定")
    if usage != "firstFrame" and not (link["kind"] == "state" and usage == "reference"):
        raise Error("组内接续图须绑定至对应的首帧或换机位参考")


def validate_design(shot):
    specs = reference_specs(shot)
    links = frame_sources(shot)
    if len(links) > 1:
        raise Error(core.shot_key(shot) + ": choose one source for the first frame")
    usages = [ref["usage"] for ref in specs]
    if links and automatic_head(shot, links[0]):
        usages.insert(0, "firstFrame")
    if (links or any(u != "reference" for u in usages)) and usages not in (["firstFrame"], ["firstFrame", "lastFrame"]):
        raise Error(core.shot_key(shot) + ": use an ordered firstFrame and optional lastFrame, separately from named references")
    count = shot["video_request"].get("count", 1)
    if type(count) is not int or count != 1:
        raise Error(core.shot_key(shot) + ": one take per shot revision is required")
    return specs


def node_config(directory, state, shot, receipt, scope, uploads):
    key = core.shot_key(shot)
    generation = copy.deepcopy(shot["video_request"])
    generation.pop("count", None)
    generation["modelId"] = video_models.native_name(generation.get("modelId"), novel=True)
    specs = validate_design(shot)
    by_asset = receipt["assets"] if receipt else {}
    lineage = {}
    for aid in shot.get("asset_ids", []):
        if aid not in by_asset:
            raise Error(key + ": missing confirmed art version " + aid)
        lineage[aid] = [{"node_id": r["node_id"], "resource_id": r["resource_id"], "sha256": r["sha256"]}
                        for r in by_asset[aid]]
    links = frame_sources(shot)
    if links and automatic_head(shot, links[0]):
        link = links[0]
        base = (state["reviews"][link["shot"]] if "shot" in link else
                state["finals"][link["episode"]][link["version"]])
        specs.insert(0, {"usage": "firstFrame", "name": None, "file": base["tail"], "resource_id": None,
                         "asset_version": None, "source_sha256": base["tail_sha256"]})
    ordinary = all(ref["usage"] == "reference" for ref in specs)
    bound, bindings = [], []
    for spec in specs:
        path = (directory / spec["file"]).resolve() if spec["file"] else None
        checksum = core.sha256(path) if path else None
        if spec.get("source_sha256") and spec["source_sha256"] != checksum:
            raise Error(key + ": reviewed source frame changed")
        rid = spec["resource_id"]
        direct = [(aid, r) for aid, images in by_asset.items() for r in images
                  if checksum == r["sha256"] or rid == r["resource_id"]]
        kind = "image"
        if direct or spec["asset_version"]:
            matching = [(aid, r) for aid, r in direct if aid in lineage and spec["asset_version"] in (None, aid)
                        and (not checksum or checksum == r["sha256"]) and (not rid or rid == r["resource_id"])]
            if not matching:
                raise Error(key + ": reference differs from confirmed art")
            rid = matching[0][1]["resource_id"]
        elif path:
            entry = uploads.setdefault(checksum, {})
            if rid and entry.get("resource_id") and rid != entry["resource_id"]:
                raise Error(key + ": pinned resource differs from this file's upload")
            kind = "image" if spec["usage"] != "reference" else media.inspect_media(path)["kind"]
            if not entry.get("resource_id"):
                media.inspect_media(path, kind, decode=True)
            actual = art.ready_resource(directory, scope["team_id"], {"file": str(path), "sha256": checksum, "key": key},
                                        entry, lambda: core.write_state(directory, state), kind)
            if actual is None:
                return None
            if rid and rid != actual:
                raise Error(key + ": upload does not match the requested resource")
            rid = actual
        elif rid:
            item = art.request(directory, None, scope["team_id"], ["resource", "get", "--asset-id", rid])
            types = ("image", "audio", "video") if spec["usage"] == "reference" else ("image",)
            if item.get("assetId") != rid or item.get("status") != "ready" or item.get("type") not in types:
                raise Error(key + ": unverified remote reference")
            kind = item["type"]
        else:
            raise Error(key + ": missing reference file or resource")
        ref = {"usage": spec["usage"], "ref": "resource:" + rid}
        if spec["name"]:
            ref["name"] = spec["name"]
        bound.append(ref)
        bindings.append(dict(ref, file=str(path) if path else None, sha256=checksum, **({"media_kind": kind} if kind != "image" else {})))
    if ordinary:
        for aid, images in by_asset.items():
            if aid in lineage and not any(r["ref"] == "resource:" + img["resource_id"] for img in images for r in bound):
                image = images[0]
                ref = {"usage": "reference", "ref": "resource:" + image["resource_id"], "name": aid}
                bound.append(ref)
                bindings.append(dict(ref, file=image["file"], sha256=image["sha256"]))
    names = [r["name"] for r in bound if "name" in r]
    if len(names) != len(set(names)):
        raise Error(key + ": duplicate reference alias")
    if bound or "references" in generation:
        generation["references"] = bound
    return generation, {"art": lineage, "references": bindings}


def bind_batch(directory, canvas, team, prepared, shots, registry, state):
    """Adopt matching existing nodes, and batch-create only absent revision keys."""
    auto = {k:r for k, r in prepared.items() if not shots[k].get("novel_node_id")}
    existing = art.read_nodes(directory, canvas, team, [r["key"] for r in auto.values()])
    missing = []
    for key, entry in prepared.items():
        old_id = shots[key].get("novel_node_id")
        if old_id:
            art.decimal_id(old_id, "existing video node id")
            if entry.get("node_id", old_id) != old_id:
                raise Error(key + ": supplied video node differs from frozen ID")
            entry["node_id"] = old_id
            continue
        row = existing.get(entry["key"])
        if row is None:
            if entry.get("node_id"):
                raise Error(key + ": verified node is missing; check the original canvas")
            missing.append({"key": entry["key"], "type": "video", "name": key, "generation": entry["generation"]})
        else:
            node = art.decimal_id(row.get("nodeId"), "video node id")
            if (node != entry.get("node_id", node) or row.get("type") != "video"
                    or not novel.same_generation((row.get("config") or {}).get("generation"), entry["generation"])):
                raise Error(key + ": existing video node conflicts with approved shot")
            entry["node_id"] = node
    core.write_state(directory, state)
    if missing:
        ids = art.create_missing(directory, canvas, team, missing)
        for entry in auto.values():
            if entry["key"] in ids:
                entry["node_id"] = ids[entry["key"]]
        core.write_state(directory, state)
    expected = {entry["node_id"]:entry["generation"] for entry in prepared.values()}
    if len(expected) != len(prepared):
        raise Error("Different shots resolve to one video node")
    expected_keys = {entry["node_id"]: entry["key"] for entry in auto.values()}
    for key, entry in prepared.items():
        if "readback" in entry:
            expected_keys[entry["node_id"]] = entry["readback"]["key"]
        for records in (registry, state["operations"]):
            if any(other != key and r.get("project_id") == canvas and r.get("team_id") == team
                   and r.get("node_id") == entry["node_id"] for other, r in records.items()):
                raise Error(key + ": node already belongs to a different shot version")
    return expected, expected_keys


def synchronize(directory, project, episode, state, plan, *, force=False):
    """Caller holds the project lock. No generation authorization is consumed here."""
    try:
        return prepare_quotes(directory, project, episode, state, plan, force)
    except (Error, OSError, ValueError) as exc:
        for item in plan["items"]:
            node = state.get("video_nodes", {}).get(item["shot"])
            if node and node["status"] == "preparing":
                node.update(status="needs_check", error=str(exc))
        core.write_state(directory, state)
        raise


def prepare_quotes(directory, project, episode, state, plan, force):
    ep = episode["episode_id"]
    flow = state.get("role_workflows", {}).get(ep, {})
    camera = flow.get("accepted", {}).get("cinematographer")
    if not camera or not enabled(directory, project):
        raise Error("Video-node sync requires confirmed cinematography on a short-drama canvas")
    # Revalidate only nodes that will be quoted or reused. Other groups may need repair.
    targets = [item for item in plan["items"] if item["status"] in ("ready", "prepare_node")]
    if not plan["items"]:
        continuity.validate_groups(directory, episode)
    elif targets and any(continuity.requires_recheck(s) for s in core.batch_shots(episode)):
        from shortdrama.orchestration.scheduling import build_plan
        current = {item["shot"]: item for item in build_plan(directory, project, episode, state)["items"]}
        if any(current.get(item["shot"]) != item for item in targets):
            raise Error("Stale quote plan: recheck dependencies and stage snapshots")
    todo = [i for i in plan["items"] if i["status"] == "prepare_node" or (force and i["status"] == "ready")]
    registry = state.setdefault("video_nodes", {})
    quotes = {i["shot"]: {field: registry[i["shot"]][field] for field in ("node_id", "quote_credits", "quoted_at", "receipt")}
              for i in plan["items"] if i["status"] == "ready" and not force}
    if not todo:
        return {"quotes": quotes, "total_credits": str(sum(core.credits(q["quote_credits"]) for q in quotes.values())),
                "processing": []}
    binding = art.target(directory, project)
    canvas, team = art.resolve_space(directory, binding)
    scope = {"project_id": canvas, "team_id": team}
    receipt = art.confirmed(directory, project, flow)
    if flow["accepted"]["art-director"]["details"]["asset_ids"]:
        if not receipt or (receipt["project_id"], receipt["team_id"]) != (canvas, team):
            raise Error("Video nodes require current art receipts for this canvas and space")
        art.recheck(directory, project, state, ep, receipt)
    uploads = state.setdefault("canvas_assets", {}).setdefault(team + "/" + canvas, {"versions": {}, "uploads": {}})["uploads"]
    shots = {core.shot_key(s):s for s in core.batch_shots(episode)}
    processing = []
    for ref in [camera["artifact"], *camera["references"]]:
        media.verified(ref)
    for offset in range(0, len(todo), 100):
        prepared = {}
        for item in todo[offset:offset+100]:
            key = item["shot"]
            shot = shots[key]
            entry = registry.setdefault(key, dict(scope, key=ep + "/shots/" + key, inputs=item["inputs"], binding=binding))
            entry["episode_id"] = ep
            if (entry["inputs"] != item["inputs"] or entry["project_id"] != canvas or entry["team_id"] != team):
                raise Error(key + ": video node inputs or canvas changed; create a new revision")
            entry["status"] = "preparing"
            entry.pop("error", None)
            core.write_state(directory, state)
            resolved = node_config(directory, state, shot, receipt, scope, uploads)
            if resolved is None:
                entry["status"] = "processing"
                core.write_state(directory, state)
                processing.append(key)
                continue
            generation, bindings = resolved
            if "generation" in entry and (entry["generation"] != generation or entry["bindings"] != bindings):
                raise Error(key + ": frozen node references changed; create a new revision")
            entry.update(generation=generation, bindings=bindings, source_reviews=item["source_reviews"], camera_id=camera["id"])
            entry["previs_id"] = flow["previs"][key]["decision"]["id"]
            entry["previs_receipt"] = flow["previs"][key]["decision"]["receipt"]
            entry["art_receipt"] = flow["asset_sync"]["receipt"] if receipt else None
            novel.verify_previs(key, entry)
            prepared[key] = entry
        if not prepared:
            continue
        kinds = [[ref.get("media_kind", "image") for ref in entry["bindings"]["references"]]
                 for entry in prepared.values()]
        specs = novel.validate_models(directory, team, [entry["generation"] for entry in prepared.values()], kinds)
        expected, expected_keys = bind_batch(directory, canvas, team, prepared, shots, registry, state)
        observed, amounts, balance = novel.verified_quote(directory, canvas, team, expected, expected_keys, specs=specs)
        novel.save_quote(directory, state, prepared, observed, amounts, balance)
        for key, entry in prepared.items():
            quotes[key] = {f: entry[f] for f in ("node_id", "quote_credits", "quoted_at", "receipt")}
    return {"quotes": quotes, "total_credits": str(sum(core.credits(q["quote_credits"]) for q in quotes.values())),
            "processing": processing}
