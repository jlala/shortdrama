"""Synchronize accepted versioned art with an explicitly identified jimeng-novel canvas."""
import hashlib
import json
import re
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

from shortdrama.core import production as media
from shortdrama.core import workflow as core
from shortdrama.platform import novel_batch as novel

Error = core.WorkflowError
TYPES = {"character": "role", "environment": "scene", "prop": "image", "style": "image"}


def fingerprint(value):
    return hashlib.sha256(json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def decimal_id(value, label):
    if not isinstance(value, str) or not re.fullmatch("[0-9]+", value):
        raise Error("Invalid " + label + ": expected a decimal string")
    return value


def target(directory, project):
    mode = project.get("asset_sync")
    if project.get("example_only") or mode == "local":
        return None
    if mode not in (None, "jimeng-novel"):
        raise Error("asset_sync must be jimeng-novel or local")
    binding = directory / ".jimeng" / "config.json"
    generator = project.get("generator")
    configured = project.get("canvas_project_id")
    numeric = isinstance(configured, str) and bool(re.fullmatch("[0-9]+", configured))
    native = generator == "jimeng-novel" or (generator is None and (configured is None or numeric))
    if not native and not binding.is_file() and mode is None:
        return None
    cfg = core.read_json(binding) if binding.is_file() else {}
    canvas = configured if native or (mode == "jimeng-novel" and numeric) else None
    bound = cfg.get("projectId")
    if canvas and bound and canvas != bound:
        raise Error("Configured art canvas differs from the bound short-drama canvas")
    team = project.get("team_id", cfg.get("teamId")) if native or mode == "jimeng-novel" else cfg.get("teamId")
    if cfg.get("teamId") is not None and team != cfg["teamId"]:
        raise Error("Configured art space differs from the bound short-drama space")
    return {"project_id": canvas or bound, "team_id": team}


def confirmed(directory, project, flow):
    art = flow["accepted"]["art-director"]
    binding = target(directory, project) if art["details"]["asset_ids"] else None
    if binding is None:
        return None
    stamp = flow.get("asset_sync", {})
    if (stamp.get("status") != "verified" or stamp.get("art_id") != art["id"]
            or stamp.get("binding") != binding):
        return None
    path = Path(stamp["receipt"])
    if not path.is_file() or core.sha256(path) != stamp["sha256"]:
        return None
    receipt = core.read_json(path)
    if (receipt.get("art_id") != art["id"] or stamp.get("mapping_id") != receipt.get("mapping_id")
            or stamp.get("scope") != {"project_id": receipt.get("project_id"), "team_id": receipt.get("team_id")}
            or set(receipt.get("assets", {})) != set(art["details"]["asset_ids"])):
        return None
    return receipt


def validate_shot_refs(directory, shot, receipt, native):
    """Match direct art references; derived shooting frames can have their own resource IDs."""
    used = set(shot["asset_ids"])
    known = [(aid, ref) for aid, images in receipt["assets"].items() for ref in images]
    native_refs = shot["video_request"].get("references", [])
    if native and not isinstance(native_refs, list):
        raise Error("video_request.references must be a list")
    for i, ref in enumerate(shot["references"]):
        checksum = core.sha256(directory / ref["file"]) if ref.get("file") else None
        rid = ref.get("novel_resource_id")
        matches = [(aid, row) for aid, row in known if row["sha256"] == checksum or row["resource_id"] == rid]
        if not matches and "asset_version" not in ref:
            continue
        if not any(aid in used and ref.get("asset_version", aid) == aid
                   and (not checksum or checksum == row["sha256"])
                   and (rid is None or rid == row["resource_id"])
                   for aid, row in matches):
            raise Error(core.shot_key(shot) + ": art reference differs from its verified canvas version")
        if native and i < len(native_refs):
            expected = {"resource:" + row["resource_id"] for aid, row in matches if aid in used
                        and (not checksum or checksum == row["sha256"])}
            if not isinstance(native_refs[i], dict) or native_refs[i].get("ref") not in expected:
                raise Error(core.shot_key(shot) + ": pin the verified art resource in video_request.references")
    if native:
        for ref in native_refs:
            rid = ref.get("ref") if isinstance(ref, dict) else None
            owners = {aid for aid, row in known if rid == "resource:" + row["resource_id"]}
            if owners and not owners.intersection(used):
                raise Error(core.shot_key(shot) + ": native art resource missing from asset_ids")


def resolve_space(directory, binding):
    project = decimal_id(binding["project_id"], "art canvas_project_id (bind the project first)")
    if binding["team_id"] is not None:
        return project, decimal_id(binding["team_id"], "team_id")
    if not (directory / ".jimeng" / "config.json").is_file():
        raise Error("Set team_id for the selected canvas or bind the work directory first")
    # Let the CLI resolve its directory binding on a read; pin both IDs for all subsequent writes.
    reply = novel.invoke(directory, ["node", "list", "--limit", "1"])
    ctx = reply.get("context")
    if not isinstance(ctx, dict):
        raise Error("Missing canvas binding context")
    team = decimal_id(ctx.get("teamId"), "bound team_id")
    novel.validate_context(reply, project, team)
    if ctx.get("command") != "node list" or not isinstance(reply.get("data"), dict):
        raise Error("Invalid canvas binding receipt")
    if reply["data"].get("team_id", team) != team:
        raise Error("Canvas binding response belongs to another space")
    return project, team


def request(directory, project, team, args):
    reply = novel.call(directory, project, team, args)
    if reply["context"].get("command") != " ".join(args[:2]) or not isinstance(reply.get("data"), dict):
        raise Error("Wrong command or missing data in canvas asset receipt")
    if reply["data"].get("team_id", team) != team:
        raise Error("Asset response belongs to another space")
    return reply["data"]


def planned_assets(directory, art):
    snapshot = Path(art["snapshot"])
    if core.sha256(snapshot) != art["artifact"]["sha256"]:
        raise Error("Accepted art snapshot has changed")
    assets = core.read_json(snapshot)["assets"]
    approved = {r["file"]: r["sha256"] for r in art["references"]}
    result, keys = [], set()
    for asset in assets:
        aid, kind = asset["id"], asset["kind"]
        custom = asset.get("canvas_keys")
        if custom is not None and (not isinstance(custom, list) or len(custom) != len(asset["files"])):
            raise Error(aid + ": canvas_keys must match files in order")
        files = []
        for index, filename in enumerate(asset["files"], 1):
            path = (directory / filename).resolve()
            checksum = approved.get(str(path))
            if not checksum or not path.is_file() or core.sha256(path) != checksum:
                raise Error(aid + ": reference differs from the accepted art")
            key = custom[index-1] if custom is not None else "cast/approved/{}/{}".format(quote(aid, safe="@"), index)
            if (not isinstance(key, str) or not key.strip() or key.endswith("/") or "," in key or key in keys
                    or key.startswith("-") or any(c.isspace() for c in key)):
                raise Error(aid + ": invalid or duplicate canvas key")
            keys.add(key)
            files.append({"file": str(path), "sha256": checksum, "key": key,
                          "type": TYPES[kind] if index == 1 else "image",
                          "name": aid if index == 1 else "{} · 参考 {}".format(aid, index)})
        result.append({"id": aid, "kind": kind, "look": asset["look"], "existing": custom is not None, "files": files})
    return result


def read_nodes(directory, canvas, team, keys):
    found = {}
    for offset in range(0, len(keys), 100):
        batch = keys[offset:offset+100]
        flags = [part for key in batch for part in ("--key", key)]
        data = request(directory, canvas, team, ["node", "list", *flags, "--config", "--limit", "100"])
        rows = data.get("items")
        if not isinstance(rows, list) or data.get("nextCursor") or data.get("total", len(rows)) != len(rows):
            raise Error("Incomplete canvas node readback")
        for row in rows:
            if not isinstance(row, dict) or row.get("key") not in batch or row["key"] in found:
                raise Error("Unexpected or duplicate key in canvas node readback")
            found[row["key"]] = row
    return found


def verify_node(row, asset, ref, resource, previous_id=None):
    key = ref["key"]
    if not row:
        raise Error("Expected asset node missing on readback: " + key)
    cfg, st = row.get("config"), row.get("state")
    if not isinstance(cfg, dict) or not isinstance(st, dict):
        raise Error("Missing asset configuration/state on readback: " + key)
    node_id = decimal_id(row.get("nodeId"), "nodeId")
    appearance = cfg.get("appearance") or {}
    if not isinstance(appearance, dict):
        raise Error("Invalid role appearance on readback: " + key)
    bound = appearance.get("assetId") if ref["type"] == "role" else cfg.get("assetId")
    if (row.get("key") != key or row.get("type") != ref["type"] or cfg.get("type") != ref["type"]
            or row.get("status") != "ready" or st.get("status") != "ready"
            or row.get("selectedAssetId") != resource or st.get("selectedAssetId") != resource or bound != resource
            or (previous_id is not None and node_id != previous_id)):
        raise Error("Canvas asset type, identity or selected resource conflict: " + key)
    if asset["existing"]:
        version = asset["id"].rpartition("@")[2]
        if not re.search(r"(?<![A-Za-z0-9])" + re.escape(version) + r"(?![A-Za-z0-9])",
                         key + " " + str(row.get("name", ""))):
            raise Error("Existing canvas card does not identify asset version: " + key)
    elif (row.get("name") != ref["name"] or cfg.get("name") != ref["name"]
          or (ref["type"] in ("role", "scene") and cfg.get("description") != asset["look"])
          or (ref["type"] == "role" and (appearance.get("name"), appearance.get("description")) != (ref["name"], asset["look"]))
          or (ref["type"] == "scene" and cfg.get("viewName") != ref["name"])):
        raise Error("Canvas asset name or approved description has changed: " + key)
    return {"key": key, "node_id": node_id, "type": row["type"], "name": row.get("name"), "status": row["status"],
            "selected_resource_id": row["selectedAssetId"], "configured_resource_id": bound,
            "description": cfg.get("description"), "appearance": {k: appearance[k] for k in ("name", "description", "assetId") if k in appearance},
            "view_name": cfg.get("viewName")}


def create_missing(directory, canvas, team, missing):
    keys = [node["key"] for node in missing]
    if read_nodes(directory, canvas, team, keys):
        raise Error("Node keys appeared during preparation; retry readback before writing")
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "nodes.json"
        media.write_json(path, {"nodes": missing})
        data = request(directory, canvas, team, ["node", "batch", "--input-file", str(path)])
    rows = data.get("nodes")
    if (not isinstance(rows, list) or len(rows) != len(keys) or
            {r.get("key") for r in rows if isinstance(r, dict)} != set(keys)):
        raise Error("Incomplete node batch receipt; inspect original keys")
    created = {row["key"]: decimal_id(row.get("nodeId"), "created node ID") for row in rows}
    if len(set(created.values())) != len(created) or any(row.get("created") is False for row in rows):
        raise Error("Node batch did not create distinct new nodes; inspect original keys")
    return created


def asset_node_spec(asset, ref, resource):
    cfg = {"key": ref["key"], "type": ref["type"], "name": ref["name"], "assetId": resource}
    if ref["type"] in ("role", "scene"):
        cfg["description"] = asset["look"]
    if ref["type"] == "role":
        cfg["appearance"] = {"name": ref["name"], "description": asset["look"]}
    if ref["type"] == "scene":
        cfg["viewName"] = ref["name"]
    return cfg


def ready_resource(directory, team, ref, entry, checkpoint, kind="image"):
    resource = entry.get("resource_id")
    if resource:
        data = request(directory, None, team, ["resource", "get", "--asset-id", resource])
    else:
        # Upload the exact approved bytes even if a working file is replaced during the CLI call.
        with tempfile.TemporaryDirectory() as temp:
            frozen = Path(temp) / Path(ref["file"]).name
            shutil.copyfile(ref["file"], frozen)
            if core.sha256(frozen) != ref["sha256"]:
                raise Error("Reference changed before upload: " + ref["file"])
            data = request(directory, None, team, ["resource", "upload", "--file", str(frozen), "--wait", "30"])
        resource = decimal_id(data.get("assetId"), "uploaded assetId")
        if data.get("type") != kind:
            raise Error("Expected an uploaded " + kind)
        entry["resource_id"] = resource
        checkpoint()
    if data.get("assetId") != resource or data.get("type") != kind:
        raise Error("Unexpected resource identity/type for " + ref["key"])
    if data.get("status") == "processing":
        return None
    if data.get("status") != "ready":
        raise Error("Canvas resource is not ready: " + ref["key"])
    return resource


def synchronize(directory, project, state, ep, *, force=False):
    flow = state["role_workflows"][ep]
    art = flow["accepted"]["art-director"]
    binding = target(directory, project)
    if binding is None or not art["details"]["asset_ids"]:
        return {"status": "not_required"}
    cached = confirmed(directory, project, flow)
    if cached is not None and not force:
        return dict(flow["asset_sync"])
    previous = flow.get("asset_sync", {})
    stamp = {"status": "pending", "binding": binding, "art_id": art["id"]}
    if previous.get("binding") == binding and previous.get("scope"):
        stamp["scope"] = previous["scope"]
    flow["asset_sync"] = stamp
    def checkpoint():
        core.write_state(directory, state)
    checkpoint()
    try:
        canvas, team = resolve_space(directory, binding)
        scope = {"project_id": canvas, "team_id": team}
        if "scope" in stamp and stamp["scope"] != scope:
            raise Error("Bound space has changed; explicitly select the intended project and team")
        stamp["scope"] = scope
        plans = planned_assets(directory, art)
        journal = state.setdefault("canvas_assets", {}).setdefault(team + "/" + canvas, {"versions": {}, "uploads": {}})
        registry = journal["versions"]
        assets, signatures = {}, {}
        keys = [f["key"] for asset in plans for f in asset["files"]]
        before = read_nodes(directory, canvas, team, keys)
        for asset in plans:
            aid = asset["id"]
            signature = fingerprint([asset["kind"], asset["look"],
                                     [(f["key"], f["sha256"], f["type"]) for f in asset["files"]]])
            signatures[aid] = signature
            if aid in registry and registry[aid]["signature"] != signature:
                raise Error(aid + ": approved version already bound to different art; use a new version")
            for ref in asset["files"]:
                row = before.get(ref["key"])
                if (asset["existing"] and row is None) or (row and row.get("type") != ref["type"]):
                    raise Error("Missing or conflicting asset card: " + ref["key"])
        checkpoint()
        missing = []
        entries = {}
        for asset in plans:
            aid = asset["id"]
            record = registry.setdefault(aid, {"signature": signatures[aid], "files": {}})
            assets[aid] = []
            for ref in asset["files"]:
                entry = record["files"].setdefault(ref["key"], {})
                upload = journal["uploads"].setdefault(ref["sha256"], {})
                resource = ready_resource(directory, team, ref, upload, checkpoint)
                if resource is None:
                    stamp.update(waiting_on=ref["key"], resource_id=upload["resource_id"])
                    checkpoint()
                    return dict(stamp)
                key = ref["key"]
                entries[key] = entry
                row = before.get(key)
                if row or asset["existing"] or entry.get("node_id"):
                    entry["node_id"] = verify_node(row, asset, ref, resource, entry.get("node_id"))["node_id"]
                else:
                    missing.append(asset_node_spec(asset, ref, resource))
                assets[aid].append(dict(ref, resource_id=resource, status="ready"))
        for offset in range(0, len(missing), 100):
            created = create_missing(directory, canvas, team, missing[offset:offset+100])
            for key, node_id in created.items():
                entries[key]["node_id"] = node_id
            checkpoint()
        after = read_nodes(directory, canvas, team, keys)
        for asset in plans:
            for ref in assets[asset["id"]]:
                ref["node_id"] = entries[ref["key"]]["node_id"]
                ref["readback"] = verify_node(after.get(ref["key"]), asset, ref, ref["resource_id"], ref["node_id"])
                entry = registry[asset["id"]]["files"][ref["key"]]
                if "readback" in entry and entry["readback"] != ref["readback"]:
                    raise Error("Previously verified card changed on the canvas: " + ref["key"])
                entry["readback"] = ref["readback"]
                if core.sha256(Path(ref["file"])) != ref["sha256"]:
                    raise Error("Accepted local file changed during readback: " + ref["file"])
        if core.sha256(Path(art["artifact"]["file"])) != art["artifact"]["sha256"]:
            raise Error("Accepted art manifest changed during sync")
        mapping = {"project_id": canvas, "team_id": team, "episode_id": ep, "art_id": art["id"], "assets": assets}
        mapping_id = fingerprint(mapping)
        receipt = dict(mapping, mapping_id=mapping_id, verified_at=core.timestamp())
        folder = directory / "role-work" / ep / "canvas-assets"
        folder.mkdir(parents=True, exist_ok=True)
        file = folder / (fingerprint(receipt) + ".json")
        media.write_json(file, receipt)
        stamp.update(status="verified", receipt=str(file), sha256=core.sha256(file), mapping_id=mapping_id)
        checkpoint()
        return dict(stamp)
    except (Error, OSError, ValueError) as exc:
        stamp.update(status="failed", error=str(exc))
        checkpoint()
        raise Error("Art accepted locally; canvas sync requires attention: " + str(exc)) from exc


def recheck(directory, project, state, ep, receipt):
    """Detect a web-side edit made while the cinematographer was preparing the shot sheet."""
    flow = state["role_workflows"][ep]
    try:
        plans = planned_assets(directory, flow["accepted"]["art-director"])
        keys = [ref["key"] for files in receipt["assets"].values() for ref in files]
        rows = read_nodes(directory, receipt["project_id"], receipt["team_id"], keys)
        for asset in plans:
            for ref in receipt["assets"][asset["id"]]:
                actual = verify_node(rows.get(ref["key"]), asset, ref, ref["resource_id"], ref["node_id"])
                if actual != ref["readback"]:
                    raise Error("Previously verified card changed on the canvas: " + ref["key"])
    except (Error, OSError, ValueError) as exc:
        flow["asset_sync"].update(status="failed", error=str(exc))
        core.write_state(directory, state)
        raise Error("Camera handoff paused; recheck the canvas asset mapping: " + str(exc)) from exc
