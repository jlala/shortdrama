"""Bound-node batch execution for the jimeng-novel CLI."""
from datetime import date, datetime, timedelta, timezone
import json
from pathlib import Path
import re
import subprocess
import tempfile
import uuid

from shortdrama.core import continuity
from shortdrama.core import production as media
from shortdrama.core import workflow as core

Error = core.WorkflowError


def invoke(directory, args, partial=False):
    command = ["jimeng-novel", *args, "--full", "-j"]
    try:
        result = subprocess.run(command, cwd=directory, text=True, capture_output=True, timeout=120)
        payload = json.loads(result.stdout)
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise Error("Short-drama CLI response unavailable: " + type(exc).__name__) from None
    if not isinstance(payload, dict):
        raise Error("Invalid short-drama CLI response")
    detail = payload.get("error")
    if isinstance(detail, dict) and detail.get("code") == "DEPENDENCY_MISSING":
        raise Error("Short-drama CLI DEPENDENCY_MISSING: check Node.js 18+ (JIMENG_NOVEL_NODE) "
                    "and FFmpeg (FFMPEG) for this command")
    if not partial and (result.returncode or payload.get("status") not in ("success", "running") or payload.get("error")):
        detail = payload.get("error") or {}
        raise Error("Short-drama CLI failed: " + str(detail.get("code", "unknown") if isinstance(detail, dict) else detail))
    return payload


def call(directory, project_id, team_id, args, partial=False):
    flags = ["--project-id", project_id] if project_id is not None else []
    payload = invoke(directory, [*args, *flags, "--team-id", team_id], partial)
    validate_context(payload, project_id, team_id)
    return payload


def validate_context(payload, project_id, team_id):
    ctx = payload.get("context") if isinstance(payload, dict) else None
    if not isinstance(ctx, dict) or ctx.get("projectId") != project_id or ctx.get("teamId") != team_id:
        raise Error("Unexpected short-drama project or space in receipt")


def rows(payload):
    data = payload.get("data")
    return data.get("items", []) if isinstance(data, dict) and isinstance(data.get("items"), list) else []


def exact_rows(payload, nodes):
    items = rows(payload)
    by_node = {row.get("nodeId"): row for row in items if isinstance(row, dict) and isinstance(row.get("nodeId"), str)}
    if len(by_node) != len(items) or set(by_node) != set(nodes):
        raise Error("Missing, unexpected or duplicate node in short-drama response")
    return by_node


def read_video_nodes(directory, project_id, team_id, nodes, keys=None):
    """node list accepts keys, not node IDs. Older ID-only records use its read-only pagination."""
    wanted = set(nodes)
    flags = ["node", "list", "--type", "video", "--config", "--limit", "100"]
    by_key = bool(keys and wanted <= keys.keys())
    if by_key:
        flags += [arg for node in nodes for arg in ("--key", keys[node])]
    found, cursors = {}, set()
    cursor = None
    while wanted - found.keys():
        args = flags + (["--cursor", cursor] if cursor else [])
        payload = call(directory, project_id, team_id, args)
        data = payload.get("data") or {}
        if (payload["context"].get("command") != "node list" or not isinstance(data.get("items"), list)):
            raise Error("Invalid video node readback")
        for row in data["items"]:
            node = row.get("nodeId") if isinstance(row, dict) else None
            if not isinstance(node, str) or (by_key and node not in wanted):
                raise Error("Unexpected video node identity in readback")
            if node in wanted:
                if node in found or (keys and node in keys and row.get("key") != keys[node]):
                    raise Error("Duplicate or changed video node identity: " + node)
                found[node] = row
        cursor = data.get("nextCursor")
        if not cursor:
            break
        if not isinstance(cursor, str) or cursor in cursors:
            raise Error("Invalid video node list cursor")
        cursors.add(cursor)
    if set(found) != wanted:
        raise Error("Expected video node missing from readback")
    return found


def same_generation(observed, expected):
    def canonical(data):
        cfg = dict(data)
        refs = cfg.pop("references", [])
        if isinstance(refs, list) and refs:
            cfg["references"] = [{"usage": "reference", **ref} if isinstance(ref, dict) else ref for ref in refs]
        elif not isinstance(refs, list):
            cfg["references"] = refs
        return json.dumps(cfg, sort_keys=True, ensure_ascii=False)
    return isinstance(observed, dict) and canonical(observed) == canonical(expected)


def verified_quote(directory, project_id, team_id, expected, keys=None):
    """Read the exact idle nodes before asking for a non-generating, per-node price."""
    nodes = list(expected)
    if not 1 <= len(nodes) <= 100 or any(not isinstance(v, str) or not re.fullmatch(r"[0-9]+", v) for v in nodes):
        raise Error("Expected 1–100 distinct video node IDs")
    flags = [arg for node in nodes for arg in ("--node-id", node)]
    observed = read_video_nodes(directory, project_id, team_id, nodes, keys)
    for node, request in expected.items():
        remote = observed[node]
        gen = (remote.get("config") or {}).get("generation")
        st = remote.get("state") or {}
        if keys is not None and not isinstance(remote.get("key"), str):
            raise Error("Missing video node key in readback: " + node)
        if (remote.get("type") != "video" or not same_generation(gen, request)
                or any(not gen.get(field) for field in ("prompt", "modelId", "duration", "resolution"))
                or st.get("status") != "ready" or st.get("runId") or st.get("outputs")
                or remote.get("status", "ready") != "ready" or st.get("selectedAssetId") or remote.get("selectedAssetId")):
            raise Error("Video node " + node + ": node input differs or node already has a task")
        refs = gen.get("references", [])
        if not isinstance(refs, list) or any(not isinstance(r, dict) or
                not re.fullmatch(r"resource:[0-9]+", str(r.get("ref", ""))) for r in refs):
            raise Error("Pin each generation reference to a concrete resource")
    quote = call(directory, project_id, team_id, ["credit", "estimate", *flags])
    if quote["context"].get("command") != "credit estimate":
        raise Error("Unexpected command in video quote")
    quoted = exact_rows(quote, nodes)
    amounts = {}
    for node, request in expected.items():
        row = quoted[node]
        if (row.get("priceStatus") != "available" or row.get("modelId") != request["modelId"]
                or row.get("type") != "video" or type(row.get("estimatedCredits")) is not int
                or ("key" in row and row["key"] != observed[node].get("key"))):
            raise Error("No confirmed video price for node " + node)
        amounts[node] = core.credits(row["estimatedCredits"])
    data = quote["data"]
    if data.get("unknownCount") != 0 or core.credits(data.get("total")) != sum(amounts.values()):
        raise Error("Batch quote incomplete")
    return observed, amounts, data.get("balance")


def verify_previs(key, entry):
    """Check the signed evidence and the exact endpoint images before a platform action."""
    ref = entry["previs_receipt"]
    media.verified(ref)
    approval = core.read_json(Path(ref["file"]))
    if (approval["id"] != entry["previs_id"] or approval["shot"] != key or approval["decision"] != "approve"):
        raise Error(key + ": expected this shot's current director approval")
    material = approval["material"]
    view = material["view"]
    images = [material["board"], material["motion"], view["still"], *view["poses"],
              *(r["local"] for r in view["references"]),
              *(r for group in view["assets"].values() for r in group)]
    actual_refs = entry["bindings"]["references"]
    sent = [{k: r[k] for k in ("usage", "ref", "name") if k in r} for r in actual_refs]
    if sent != entry["generation"].get("references", []):
        raise Error(key + ": generation references differ from frozen bindings")
    ordinary = [r for r in actual_refs if r["usage"] == "reference"]
    expected_refs = [r for r in view["references"] if r["usage"] == "reference"]
    if len(ordinary) < len(expected_refs):
        raise Error(key + ": missing approved reference")
    for actual, expected in zip(ordinary, expected_refs):
        local = expected.get("local")
        rid = expected.get("resource_id")
        if ((rid and actual["ref"] != "resource:" + rid)
                or (local and actual.get("file") and actual["sha256"] != local["sha256"])
                or (local and not actual.get("file") and not rid)
                or actual.get("name") != expected.get("name")):
            raise Error(key + ": reference differs from the approved previs")
    for aid, assets in view["assets"].items():
        recorded = entry["bindings"]["art"].get(aid, [])
        if [(r["resource_id"], r["sha256"]) for r in assets] != [
                (r["resource_id"], r["sha256"]) for r in recorded]:
            raise Error(key + ": asset version differs from approved previs: " + aid)
        if not view["endpoints"] and assets:
            ids = {"resource:" + r["resource_id"] for r in assets}
            if not any(r["ref"] in ids for r in ordinary):
                raise Error(key + ": missing actual art reference: " + aid)
    if view.get("entrance_frames"):
        images.append(view["entrance_end"])
        mapping = {r["sha256"]: r["ref"] for r in ordinary if r.get("sha256")}
        sequence = view["entrance_frames"]
        if not set(sequence).issubset(mapping) or len({mapping[k] for k in sequence}) != len(sequence):
            raise Error(key + ": missing or repeated entrance binding")
    endpoints = [r for r in entry["bindings"]["references"] if r["usage"] != "reference"]
    if len(endpoints) != len(view["endpoints"]):
        raise Error(key + ": endpoint count differs from previs")
    for actual, expected in zip(endpoints, view["endpoints"]):
        image = expected["image"]
        if (actual["usage"] != expected["usage"] or not image or
                (actual["sha256"] != image["sha256"] if actual["file"] else
                 actual["ref"] != "resource:" + str(expected.get("resource_id")))):
            raise Error(key + ": endpoint differs from the approved previs")
        images.append(image)
    for path, checksum in {(r["file"], r["sha256"]) for r in images if r}:
        media.verified({"file": path, "sha256": checksum})


def save_quote(directory, state, prepared, observed, amounts, balance):
    first = next(iter(prepared.values()))
    ep = first["episode_id"]
    quoted_at = core.timestamp()
    report = {"project_id": first["project_id"], "team_id": first["team_id"], "episode_id": ep,
              "camera_id": first["camera_id"], "quoted_at": quoted_at, "shots": {}, "total_credits": str(sum(amounts.values()))}
    for key, entry in prepared.items():
        node = entry["node_id"]
        row = observed[node]
        entry.update(key=row["key"], quote_credits=str(amounts[node]), quoted_at=quoted_at, balance_at_quote=balance,
                     status="quoted", readback={"key":row["key"], "node_id":node, "generation":row["config"]["generation"]})
        report["shots"][key] = {f: entry[f] for f in ("node_id", "inputs", "source_reviews", "bindings",
                                                       "art_receipt", "previs_id", "previs_receipt", "readback", "quote_credits")}
    folder = directory / "role-work" / ep / "video-nodes"
    folder.mkdir(parents=True, exist_ok=True)
    receipt = folder / (str(uuid.uuid4()) + ".json")
    media.write_json(receipt, report)
    checksum = core.sha256(receipt)
    for entry in prepared.values():
        entry.update(receipt=str(receipt), receipt_sha256=checksum)
    core.write_state(directory, state)


def submit(directory, project, state, shots, identities, prepared=None, *, episode_id=None):
    project_id, team_id = project.get("canvas_project_id"), project.get("team_id")
    if not all(isinstance(v, str) and re.fullmatch(r"[0-9]+", v) for v in (project_id, team_id)):
        raise Error("Set the bound decimal-string canvas_project_id and team_id")
    nodes, inputs, expected = [], {}, {}
    for shot in shots:
        key = core.shot_key(shot)
        req = shot["video_request"]
        node = shot.get("novel_node_id")
        if prepared is not None:
            record = prepared[key]
            if ((record["project_id"], record["team_id"]) != (project_id, team_id)
                    or record["inputs"] != identities[key] or record["status"] != "quoted"):
                raise Error(key + ": video preparation is stale")
            verify_previs(key, record)
            node, req = record["node_id"], record["generation"]
        if not isinstance(node, str) or not re.fullmatch(r"[0-9]+", node):
            raise Error(key + ": invalid video node ID")
        if key in state["operations"] or node in nodes:
            raise Error(key + ": original operation or duplicate node already registered")
        nodes.append(node)
        expected[node] = req
        inputs[node] = core.snapshot(directory, shot, short_drama=True)
        if prepared is None:
            refs = req.get("references", [])
            if not isinstance(refs, list) or any(not isinstance(ref, dict) for ref in refs):
                raise Error("Expected native video references")
            for i, ref in enumerate(shot["references"]):
                if i >= len(refs) or refs[i]["ref"] != "resource:" + str(ref.get("novel_resource_id", "")):
                    raise Error(key + ": local reference is not mapped to the frozen remote resource")
        core.check_budget(project, state, shot, 0)
    for rec in state["operations"].values():
        if (rec.get("generator") == "jimeng-novel" and (rec.get("project_id"), rec.get("team_id")) == (project_id, team_id)
                and rec.get("node_id") in nodes):
            raise Error("This node already belongs to a recorded submission; check its original task")
    keys = None
    if prepared is not None:
        keys = {r["node_id"]: r["readback"]["key"] for r in (prepared[core.shot_key(s)] for s in shots)}
        for shot in shots:
            prepared[core.shot_key(shot)]["status"] = "checking"
        core.write_state(directory, state)
    try:
        observed, amounts, balance = verified_quote(directory, project_id, team_id, expected, keys)
    except (Error, OSError) as exc:
        if prepared is not None:
            for shot in shots:
                prepared[core.shot_key(shot)].update(status="needs_check", error=str(exc))
            core.write_state(directory, state)
        raise
    if prepared is not None:
        save_quote(directory, state, {core.shot_key(s):prepared[core.shot_key(s)] for s in shots}, observed, amounts, balance)
    total = sum(amounts.values())
    if core.credits(balance) < total:
        raise Error("Account balance insufficient")
    core.check_budget(project, state, shots[0], total)
    if prepared is not None:
        # Node preparation and pricing can outlast an authorization change in project.json.
        # Check the live grant again before reserving or invoking the paid operation.
        latest = core.read_json(directory / "project.json")
        if latest.get("project_id") != project["project_id"] or latest.get("generator") not in (None, "jimeng-novel"):
            raise Error("Project or generator changed during video preparation")
        if (latest.get("canvas_project_id") not in (None, project_id)
                or latest.get("team_id") not in (None, team_id) or latest.get("asset_sync") == "local"):
            raise Error("Canvas binding changed before submission")
        if not isinstance(latest.get("generation_authorization"), dict):
            raise Error("No explicit generation authorization at submission")
        for shot in shots:
            verify_previs(core.shot_key(shot), prepared[core.shot_key(shot)])
            core.check_budget(latest, state, shot, total)
        project = latest
    if any(continuity.requires_recheck(s) for s in shots):
        sheet = core.episode_path(directory, episode_id)
        if not sheet.is_file():
            sheet = directory / "shots.json"
        episode = core.read_json(sheet)
        if episode.get("episode_id") != episode_id:
            raise Error("Episode changed during quotation")
        core.check_targets(directory, project, episode, state, shots, identities)
    flags = [arg for node in nodes for arg in ("--node-id", node)]
    batch_id = str(uuid.uuid4())
    keys = []
    for node, shot in zip(nodes, shots):
        key = core.shot_key(shot)
        keys.append(key)
        state["operations"][key] = {"generator": "jimeng-novel", "phase": "submitting", "batch_id": batch_id,
            "project_id": project_id, "team_id": team_id, "node_id": node, "input": inputs[node],
            "node_key": observed[node].get("key"),
            "schedule_inputs": identities[key], "reserved_credits": str(amounts[node]),
            "quote_credits": str(amounts[node]), "actual_credits": None, "submitted_at": core.timestamp(),
            "authorization_ref": project["generation_authorization"]["approval_ref"]}
        if episode_id:
            state["operations"][key]["episode_id"] = episode_id
        if prepared is not None:
            state["operations"][key]["video_node"] = {"key": prepared[key]["key"], "generation": expected[node],
                "previs_receipt": prepared[key]["previs_receipt"],
                "bindings": prepared[key]["bindings"], "art_receipt": prepared[key]["art_receipt"], "quote_receipt": prepared[key]["receipt"],
                "receipt_sha256": prepared[key]["receipt_sha256"]}
    core.write_state(directory, state)
    # The write above reserves every item before one native multi-node submission.
    answer = call(directory, project_id, team_id, ["node", "run", *flags], partial=True)
    return attach_receipt(directory, state, batch_id, answer)


def attach_receipt(directory, state, batch_id, payload):
    batch = {r["node_id"]: (k, r) for k, r in state["operations"].items()
             if r.get("generator") == "jimeng-novel" and r.get("batch_id") == batch_id}
    if not batch:
        raise Error("Unknown original batch")
    first = next(iter(batch.values()))[1]
    validate_context(payload, first["project_id"], first["team_id"])
    if payload["context"].get("command") != "node run":
        raise Error("Expected original node run receipt")
    by_node = {}
    for row in rows(payload):
        if not isinstance(row, dict) or not isinstance(row.get("nodeId"), str) or row["nodeId"] not in batch:
            raise Error("Unexpected node in submission receipt")
        by_node.setdefault(row["nodeId"], []).append(row)
    accepted, errors = [], []
    for node, (key, record) in batch.items():
        candidates = by_node.get(node, [])
        row = candidates[0] if len(candidates) == 1 else {}
        run, thread = row.get("runId"), row.get("threadId")
        if record.get("generation_id"):
            if row and (record["generation_id"], record["thread_id"]) != (run, thread):
                raise Error("Receipt differs from original run: " + key)
            continue
        if (not isinstance(run, str) or not run or not isinstance(thread, str) or not thread
                or any(r.get("generation_id") == run for r in state["operations"].values())):
            record["phase"] = "needs_check"
            detail = row.get("error") or payload.get("error")
            err_entry = {"shot": key, "error": "受理不确定，保留额度并核对原提交回执"}
            if detail:
                err_entry["detail"] = detail
            errors.append(err_entry)
        else:
            record.update(phase="submitted", generation_id=run, thread_id=thread)
            accepted.append(key)
    core.write_state(directory, state)
    return {"batch_id": batch_id, "submitted": accepted, "errors": errors}


def audit_credits(directory, state, key, day=None):
    """Look up the original shot in the user's billing history without changing the ledger."""
    rec = state["operations"].get(key, {})
    if rec.get("generator") != "jimeng-novel" or not all(
            isinstance(rec.get(k), str) and rec[k] for k in ("project_id", "team_id", "thread_id", "generation_id")):
        raise Error("Billing lookup requires a short-drama shot with its original project, space, thread and run IDs")
    if day is None:
        try:
            submitted = datetime.fromisoformat(rec["submitted_at"].replace("Z", "+00:00"))
            if submitted.tzinfo is None:
                raise ValueError
            day = submitted.astimezone(timezone(timedelta(hours=8))).date().isoformat()
        except (AttributeError, KeyError, ValueError):
            raise Error("Supply --date YYYY-MM-DD for a record without a dated submission") from None
    try:
        day = date.fromisoformat(day).isoformat()
    except ValueError:
        raise Error("Expected a billing date in YYYY-MM-DD format") from None

    args = ["credit", "runs", "--scope", "me", "--from", day, "--to", day, "--limit", "200"]
    result = {"shot": key, "date": day, "run_id": rec["generation_id"], "status": "not_found",
              "local_actual_credits": rec.get("actual_credits"), "local_reserved_credits": rec.get("reserved_credits")}
    cursors = set()
    cursor = None
    while True:
        page = call(directory, None, rec["team_id"], args + (["--cursor", cursor] if cursor else []))
        data = page.get("data")
        if (page["context"].get("command") != "credit runs" or not isinstance(data, dict)
                or data.get("team_id") != rec["team_id"] or not isinstance(data.get("items"), list)
                or not isinstance(data.get("hasMore"), bool)):
            raise Error("Incomplete or unexpected credit history response")
        for row in data["items"]:
            if not isinstance(row, dict):
                raise Error("Invalid credit history row")
            if (row.get("projectId"), row.get("threadId"), row.get("runId")) != (
                    rec["project_id"], rec["thread_id"], rec["generation_id"]):
                continue
            if result["status"] == "found" or not row.get("status"):
                raise Error("Ambiguous or incomplete billing record for the original run")
            amounts = {k: str(core.credits(row.get(k))) for k in ("preDeducted", "deducted", "returned")}
            result.update(status="found", billing=dict(amounts, status=row["status"]))
        if not data["hasMore"]:
            return result
        cursor = data.get("nextCursor")
        if not isinstance(cursor, str) or not cursor or cursor in cursors:
            raise Error("Invalid credit history cursor")
        cursors.add(cursor)


def apply_settlement(rec, credits):
    if credits.get("settlementStatus") == 4:
        deducted, refunded = core.credits(credits.get("deducted")), core.credits(credits.get("returned"))
        if refunded > deducted:
            raise Error("Refund exceeds reported charge; reconcile the original task")
        rec.update(actual_credits=str(deducted - refunded), deducted_credits=str(deducted),
                   returned_credits=str(refunded), settlement_pending=False)
    elif rec.get("actual_credits") is None:
        rec["settlement_pending"] = True


def resume(directory, state, key):
    rec = state["operations"][key]
    node, run = rec["node_id"], rec.get("generation_id")
    if not run:
        raise Error("Original run ID unknown; inspect batch " + rec["batch_id"] + " and attach its original receipt")
    if rec["phase"] == "downloaded":
        file = Path(rec["file"])
        if file.is_file() and core.sha256(file) == rec["sha256"]:
            if rec.get("settlement_pending"):
                # The media is already on disk. Query the original bill without downloading it again.
                reply = call(directory, None, rec["team_id"], ["query-result", "--thread-id", rec["thread_id"], "--run-id", run])
                data = reply.get("data") or {}
                if (reply["context"].get("command") != "query-result" or not isinstance(data, dict)
                        or data.get("run_id") != run or data.get("thread_id") != rec["thread_id"]
                        or data.get("nodeId") != node or data.get("projectId") != rec["project_id"]
                        or data.get("status") != "succeeded"):
                    raise Error("Settlement response differs from the downloaded original task")
                apply_settlement(rec, data.get("credits") or {})
                core.write_state(directory, state)
            return core.audit_download(directory, state, rec)
    keys = {node: rec["node_key"]} if rec.get("node_key") else None
    live = read_video_nodes(directory, rec["project_id"], rec["team_id"], [node], keys)[node]
    status = live.get("state") or {}
    if (status.get("runId"), status.get("threadId")) != (run, rec["thread_id"]):
        raise Error("Node now points to another run; preserve original IDs for reconciliation")
    folder = directory / "outputs" / key
    folder.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=folder) as temp:
        reply = call(directory, rec["project_id"], rec["team_id"], ["node", "result", "--node-id", node, "--out", temp + "/"])
        if reply["context"].get("command") != "node result":
            raise Error("Unexpected command in download response")
        row = exact_rows(reply, [node])[node]
        if (row.get("runId"), row.get("threadId")) != (run, rec["thread_id"]):
            raise Error("Result differs from original run; not adopted")
        status = row.get("status")
        if status in ("submitted", "running"):
            return rec
        if status not in ("succeeded", "failed", "canceled"):
            raise Error("Cannot confirm task status")
        apply_settlement(rec, row.get("credits") or {})
        rec["phase"] = "ready" if status == "succeeded" else "failed"
        core.write_state(directory, state)
        if status == "succeeded":
            raw = row.get("localPath")
            assets = row.get("assetIds")
            if (not isinstance(raw, str) or not isinstance(assets, list) or len(assets) != 1
                    or not isinstance(assets[0], str) or not assets[0] or row.get("type", "video") != "video"
                    or (rec.get("resource_id") and rec["resource_id"] != assets[0])):
                raise Error("Expected one downloaded video for original run")
            file = (directory / raw).resolve()
            if not file.is_relative_to(Path(temp).resolve()) or not file.is_file():
                raise Error("CLI did not download inside the new output directory")
            info = media.inspect_media(file, "video", decode=True, count_frames=True)
            if not info["video_frames"]:
                raise Error("Downloaded candidate has no countable video frames")
            target = folder / (info["sha256"] + ".mp4")
            if target.exists() and core.sha256(target) != info["sha256"]:
                raise Error("Existing output was modified; preserve it for inspection")
            file.replace(target)
            rec.setdefault("downloaded_at", core.timestamp())
            rec.update(phase="downloaded", resource_id=assets[0], file=str(target),
                       sha256=info["sha256"], size=info["size"], video_frames=info["video_frames"], duration=info["duration"],
                       audio_codec=info["audio_codec"], playback_review="pending")
            core.audit_download(directory, state, rec, fresh=True)
    return rec


def reconcile_unsent(directory, state, key, evidence):
    rec = state["operations"].get(key) or {}
    if (rec.get("generator") != "jimeng-novel" or rec.get("phase") not in ("needs_check", "submitting")
            or rec.get("generation_id") or not evidence.strip()):
        raise Error("Only an uncertain item with no original run ID can be reconciled as unsent")
    node = rec["node_id"]
    live = read_video_nodes(directory, rec["project_id"], rec["team_id"], [node])[node]
    st = live.get("state") or {}
    expected_gen = (rec.get("video_node") or {}).get("generation") or rec["input"]["video_request"]
    if (live.get("selectedAssetId") or st.get("status") != "ready" or st.get("runId") or st.get("outputs")
            or not same_generation((live.get("config") or {}).get("generation"), expected_gen)):
        raise Error("Node history or configuration conflicts with unsent reconciliation")
    state.setdefault("unsent_history", []).append({"shot": key, "operation": rec, "evidence": evidence,
                                                  "reconciled_at": core.timestamp()})
    del state["operations"][key]
    core.write_state(directory, state)
    return {"shot": key, "released_credits": rec["reserved_credits"], "evidence": evidence}
