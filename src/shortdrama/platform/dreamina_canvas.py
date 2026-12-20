"""Full-featured dreamina-canvas CLI adapter (Seedance 2.6 Flash, Seed Audio 1.0/1.5, batch ops).

Handles verified CLI conventions discovered during real production:
- `node quote` returns `totalMaxCredits`, `draftVersion`, `confirmable`, and per-item `maxCredits`.
- `node confirm` returns a short-lived `creditConfirmationToken` kept strictly in memory.
- `node delete confirm` returns a short-lived `deleteConfirmationToken` kept strictly in memory.
- `resource download <resource-id> --project-id <pid> -o <path>` takes `resource-id` positionally.
- `seed_audio_v1` (`omni-dubbing`) is preferred over `seed_audio_v1_5` for low-cost voice-matched line fixes.
- All batch submissions lock the project, record `submitting` state before dispatch, guard against
  duplicate submission, and persist redacted receipts into `state.json`.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import uuid

from shortdrama.core import workflow as core

Error = core.WorkflowError

DEFAULT_VIDEO_MODEL = "seedance_2.6_flash"
DEFAULT_AUDIO_MODEL = "seed_audio_v1"
VIDEO_MODES = ("first_last_frame", "m2v", "t2v")
AUDIO_MODES = ("tts", "music")
AUDIO_SCENARIOS = ("omni-dubbing", "text-reading")


def redact_tokens(value, secret=None):
    """Recursively strip sensitive token fields before persisting or printing receipts."""
    if isinstance(value, dict):
        return {
            k: redact_tokens(v, secret)
            for k, v in value.items()
            if "token" not in str(k).lower()
        }
    if isinstance(value, list):
        return [redact_tokens(v, secret) for v in value]
    if secret and isinstance(value, str):
        return value.replace(secret, "[redacted]")
    return value


def extract_token(data, preferred_keys=("creditConfirmationToken", "deleteConfirmationToken")):
    """Read a short-lived confirmation token in memory without echoing it."""
    if not isinstance(data, dict):
        raise Error("Expected object payload when reading confirmation token")
    for key in preferred_keys:
        token = data.get(key)
        if isinstance(token, str) and token:
            return token
    raise Error("Confirmation response missing expected token")


def sha256_file(path):
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def invoke(args, *, timeout=120, runner=subprocess.run, cli_bin=None):
    """Execute one dreamina-canvas CLI command returning parsed JSON."""
    binary = cli_bin or core.cli_path()
    command = [binary, *args]
    if "--format" not in command:
        command += ["--format", "json"]
    try:
        result = runner(command, text=True, capture_output=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Error("dreamina-canvas unavailable: " + type(exc).__name__) from None
    raw = (result.stdout or "").strip()
    try:
        payload = json.loads(raw) if raw else {}
    except ValueError:
        raise Error("dreamina-canvas returned non-JSON output (exit {})".format(result.returncode)) from None
    if not isinstance(payload, dict):
        raise Error("dreamina-canvas returned invalid payload type")
    if result.returncode != 0 or payload.get("ok") is False:
        hint = core.CANVAS_EXIT_HINTS.get(result.returncode, "")
        message = "exit {}".format(result.returncode)  # Provider messages may echo credentials.
        suffix = " ({})".format(hint) if hint else ""
        raise Error("dreamina-canvas failed: {}{}".format(message, suffix))
    return payload


def _normalize_node_id(payload):
    data = payload.get("data") or {}
    node = data.get("node") if isinstance(data.get("node"), dict) else data
    node_id = node.get("nodeId") if isinstance(node, dict) else None
    if not isinstance(node_id, str) or not node_id:
        raise Error("dreamina-canvas node creation response missing nodeId")
    return node_id


def _normalize_quote(payload, requested_ids):
    data = payload.get("data") or {}
    total = data.get("totalMaxCredits")
    if isinstance(total, bool) or not isinstance(total, (int, float)):
        raise Error("dreamina-canvas quote missing numeric totalMaxCredits")
    items = []
    seen = set()
    for row in data.get("items") or []:
        if not isinstance(row, dict):
            continue
        nid = row.get("nodeId")
        cost = row.get("maxCredits")
        if not isinstance(nid, str) or isinstance(cost, bool) or not isinstance(cost, (int, float)):
            raise Error("Invalid item in dreamina-canvas quote response")
        if nid in seen:
            raise Error("Duplicate nodeId in quote response: " + nid)
        seen.add(nid)
        items.append({"nodeId": nid, "maxCredits": cost})
    if requested_ids and set(requested_ids) != seen:
        raise Error("Quote response does not match requested node IDs")
    return {
        "totalMaxCredits": total,
        "draftVersion": data.get("draftVersion"),
        "confirmable": data.get("confirmable") is True,
        "items": items,
    }


def upload_resource(project_id, file_path, *, media_type=None, name=None,
                    resource_id=None, import_kind="local_upload", runner=subprocess.run, cli_bin=None):
    """Upload a local image/audio/video asset to a dreamina-canvas project."""
    target = Path(file_path)
    if not target.is_file():
        raise Error("Upload file does not exist: " + str(target))
    args = ["resource", "upload", "--project-id", project_id, "--file", str(target), "--import-kind", import_kind]
    if media_type:
        args += ["--type", media_type]
    if name:
        args += ["--name", name]
    if resource_id:
        args += ["--resource-id", resource_id]
    payload = invoke(args, runner=runner, cli_bin=cli_bin)
    data = payload.get("data") or {}
    rid = data.get("resourceId")
    if not isinstance(rid, str) or not rid:
        raise Error("Upload response missing resourceId")
    return {
        "sourceProjectId": data.get("sourceProjectId") or project_id,
        "resourceId": rid,
        "mediaType": data.get("mediaType") or media_type,
        "sha256": sha256_file(target),
    }


def create_video_node(project_id, *, title, prompt, refs=(), model=DEFAULT_VIDEO_MODEL,
                      mode="first_last_frame", ratio="9:16", resolution="720p",
                      duration=5, node_id=None, runner=subprocess.run, cli_bin=None):
    """Create a draft video node without generating or spending credits."""
    if mode not in VIDEO_MODES:
        raise Error("Unsupported video mode: " + str(mode))
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not 4 <= duration <= 30:
        raise Error("Video duration must be between 4 and 30 seconds")
    ref_list = list(refs)
    if mode == "first_last_frame" and not 1 <= len(ref_list) <= 2:
        raise Error("first_last_frame requires 1 (opening) or 2 (opening, closing) refs")
    if mode == "m2v" and not 1 <= len(ref_list) <= 20:
        raise Error("m2v requires 1 to 20 refs")
    if mode == "t2v" and ref_list:
        raise Error("t2v must not include refs")
    args = [
        "node", "create", "video",
        "--project-id", project_id,
        "--title", title,
        "--model", model,
        "--mode", mode,
        "--ratio", ratio,
        "--resolution", resolution,
        "--duration", str(int(duration) if float(duration).is_integer() else duration),
        "--prompt", prompt,
    ]
    if node_id:
        args += ["--node-id", node_id]
    for ref in ref_list:
        args += ["--ref", ref]
    payload = invoke(args, runner=runner, cli_bin=cli_bin)
    return {"nodeId": _normalize_node_id(payload), "mode": mode, "model": model, "duration": duration}


def create_audio_node(project_id, *, title, prompt, refs=(), model=DEFAULT_AUDIO_MODEL,
                      mode="tts", scenario="omni-dubbing", voice_id=None,
                      duration=None, node_id=None, runner=subprocess.run, cli_bin=None):
    """Create a draft audio node. Defaults to seed_audio_v1 omni-dubbing for low-cost voice cloning."""
    if mode not in AUDIO_MODES:
        raise Error("Unsupported audio mode: " + str(mode))
    args = [
        "node", "create", "audio",
        "--project-id", project_id,
        "--title", title,
        "--model", model,
        "--mode", mode,
        "--prompt", prompt,
    ]
    if mode == "tts":
        if scenario not in AUDIO_SCENARIOS:
            raise Error("Unsupported audio scenario: " + str(scenario))
        args += ["--scenario", scenario]
        if scenario == "text-reading" and not voice_id:
            raise Error("text-reading scenario requires voice_id")
        if voice_id:
            args += ["--voice-id", voice_id]
    elif duration is not None:
        args += ["--duration", str(duration)]
    if node_id:
        args += ["--node-id", node_id]
    for ref in refs:
        args += ["--ref", ref]
    payload = invoke(args, runner=runner, cli_bin=cli_bin)
    return {"nodeId": _normalize_node_id(payload), "model": model, "mode": mode, "scenario": scenario if mode == "tts" else None}


def quote_nodes(project_id, node_ids, *, runner=subprocess.run, cli_bin=None):
    """Quote one or more draft nodes without confirming or spending credits."""
    ids = list(node_ids)
    if not ids or len(set(ids)) != len(ids):
        raise Error("Provide 1 or more distinct node IDs to quote")
    args = ["node", "quote", "--project-id", project_id]
    for nid in ids:
        args += ["--node-id", nid]
    payload = invoke(args, runner=runner, cli_bin=cli_bin)
    return _normalize_quote(payload, ids)


def delete_nodes(project_id, node_ids, *, update_id=None, runner=subprocess.run, cli_bin=None):
    """Two-step safe deletion keeping deleteConfirmationToken strictly in memory."""
    ids = list(node_ids)
    if not ids:
        raise Error("Provide at least one node ID to delete")
    uid = update_id or str(uuid.uuid4())
    common = ["--project-id", project_id, "--update-id", uid]
    for nid in ids:
        common += ["--node-id", nid]
    confirm_payload = invoke(["node", "delete", "confirm", *common], runner=runner, cli_bin=cli_bin)
    token = extract_token(confirm_payload.get("data"), preferred_keys=("deleteConfirmationToken",))
    invoke(["node", "delete", *common, "--delete-token", token], runner=runner, cli_bin=cli_bin)
    return {"deleted": ids, "updateId": uid}


def download_resource(project_id, resource_id, output_path, *, runner=subprocess.run, cli_bin=None):
    """Download a canvas resource using positional resource-id syntax and return SHA-256."""
    target = Path(output_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    binary = cli_bin or core.cli_path()
    command = [binary, "resource", "download", resource_id, "--project-id", project_id, "-o", str(target)]
    try:
        result = runner(command, text=True, capture_output=True, timeout=300)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Error("dreamina-canvas download unavailable: " + type(exc).__name__) from None
    if result.returncode != 0 or not target.is_file() or target.stat().st_size == 0:
        raise Error("dreamina-canvas download failed for resource {}".format(resource_id))
    return {
        "resourceId": resource_id,
        "path": str(target),
        "size_bytes": target.stat().st_size,
        "sha256": sha256_file(target),
    }


def _reconcile_credits(project_id, resource_id, *, runner=subprocess.run, cli_bin=None):
    try:
        payload = invoke(
            ["resource", "get", resource_id, "--project-id", project_id],
            runner=runner, cli_bin=cli_bin,
        )
        data = payload.get("data") or {}
        if (not isinstance(data, dict) or data.get("resourceId") != resource_id
                or str(data.get("status")).lower() not in ("success", "succeeded")):
            return None
        core.credits(data.get("creditsAmount"))
        return data["creditsAmount"]
    except Error:
        return None


def _batch_phase(rows, expected):
    if not isinstance(rows, list) or len(rows) != len(expected):
        return "needs_check"
    seen = set()
    pending = False
    for row in rows:
        if not isinstance(row, dict) or row.get("error"):
            return "needs_check"
        nid = row.get("nodeId")
        if (not isinstance(nid, str) or nid in seen or nid not in expected
                or row.get("submitId") != expected[nid]):
            return "needs_check"
        seen.add(nid)
        status = str(row.get("state")).lower()
        if status in ("accepted", "pending", "running"):
            pending = True
            continue
        resources = row.get("resources")
        if (status not in ("success", "succeeded") or not isinstance(resources, list)
                or len(resources) != 1 or not isinstance(resources[0], dict)
                or not isinstance(resources[0].get("resourceId"), str)
                or not resources[0]["resourceId"].strip()
                or str(resources[0].get("state", "success")).lower() not in ("success", "succeeded")):
            return "needs_check"
    return "accepted" if pending else "succeeded"


def confirm_and_run_batch(directory, project_id, node_ids, *, credit_ceiling, op_key=None,
                          label="batch", wait=True, interval="5s", timeout="10m",
                          submit_ids=None, runner=subprocess.run, cli_bin=None):
    """Quote, guard budget, lock project, confirm in memory, run, and persist redacted state.

    Duplicate-submission guard: if `op_key` already exists in `state["dreamina_canvas_operations"]`
    with phase `submitting`, `accepted`, `succeeded`, or `needs_check`, raises Error instead of
    re-submitting.
    """
    workdir = Path(directory)
    ids = list(node_ids)
    if not ids or len(set(ids)) != len(ids):
        raise Error("Provide 1 or more distinct node IDs to run")
    if isinstance(credit_ceiling, bool) or not isinstance(credit_ceiling, (int, float)) or credit_ceiling < 0:
        raise Error("credit_ceiling must be a non-negative number")
    sids = list(submit_ids) if submit_ids is not None else [str(uuid.uuid4()) for _ in ids]
    if len(sids) != len(ids) or any(not isinstance(v, str) or not v.strip() for v in sids) or len(set(sids)) != len(sids):
        raise Error("Each node requires a distinct nonempty submit ID")
    key = op_key or ("dreamina-canvas:" + project_id + ":" + hashlib.sha256(",".join(sorted(ids)).encode()).hexdigest()[:12])

    with core.project_lock(workdir):
        project = core.read_json(workdir / "project.json")
        if not project_id or project.get("canvas_project_id") != project_id:
            raise Error("Canvas does not match project binding")
        state = core.load_state(workdir, project)
        bucket = state.setdefault("dreamina_canvas_operations", {})
        existing = bucket.get(key)
        if existing and existing.get("phase") in ("submitting", "accepted", "succeeded", "needs_check"):
            raise Error("Operation {} already exists in phase {}; inspect original submit IDs instead of resubmitting".format(
                key, existing["phase"]
            ))

        core.check_canvas_submissions(state, project_id, ids)
        versions = {}
        for version, op in state["operations"].items():
            nid = op.get("node_id")
            if op.get("project_id") == project_id and nid in ids:
                if op.get("phase") not in ("saved", "quoted") or op.get("submit_id") or nid in versions:
                    raise Error("Canvas node already submitted or ambiguous: " + nid)
                versions[nid] = version
        scope = [versions.get(nid) for nid in ids]
        core.check_generation_budget(project, state, scope, 0)
        quote = quote_nodes(project_id, ids, runner=runner, cli_bin=cli_bin)
        amount = core.check_generation_budget(project, state, scope, quote["totalMaxCredits"])
        if amount != amount.to_integral_value() or amount != sum(core.credits(i["maxCredits"]) for i in quote["items"]):
            raise Error("Invalid batch quote total")
        if not quote["confirmable"]:
            raise Error("Server reports batch is not confirmable")
        if amount > core.credits(credit_ceiling):
            raise Error("Quote {} exceeds authorized credit_ceiling {}".format(
                quote["totalMaxCredits"], credit_ceiling
            ))

        confirm_args = ["node", "confirm", "--project-id", project_id, "--credit-ceiling", str(int(amount))]
        for nid in ids:
            confirm_args += ["--node-id", nid]
        confirm_payload = invoke(confirm_args, runner=runner, cli_bin=cli_bin)
        token = extract_token(confirm_payload.get("data"), preferred_keys=("creditConfirmationToken",))

        if core.credits(confirm_payload["data"].get("creditCeiling")) != amount:
            raise Error("Confirmation does not match quoted ceiling")
        if core.read_json(workdir / "project.json") != project:
            raise Error("Project changed during confirmation")
        record = {
            "authorization_ref": project["generation_authorization"]["approval_ref"],
            "reserved_credits": str(amount),
            "generator": "dreamina-canvas",
            "op_key": key,
            "label": label,
            "canvas_project_id": project_id,
            "node_ids": ids,
            "submit_ids": dict(zip(ids, sids)),
            "credit_ceiling": credit_ceiling,
            "quoted_max_credits": quote["totalMaxCredits"],
            "quote_items": quote["items"],
            "phase": "submitting",
            "items": [],
            "started_at": core.timestamp(),
        }
        bucket[key] = record
        core.write_state(workdir, state)

        run_args = ["node", "run", "--project-id", project_id, "--credit-token", token]
        for nid in ids:
            run_args += ["--node-id", nid]
        for sid in sids:
            run_args += ["--submit-id", sid]
        if wait:
            run_args += ["--wait", "--interval", interval, "--timeout", timeout]
        try:
            run_payload = invoke(run_args, timeout=660 if wait else 120, runner=runner, cli_bin=cli_bin)
        except Error as exc:
            record["phase"] = "needs_check"
            record["error"] = str(exc)
            record["updated_at"] = core.timestamp()
            core.write_state(workdir, state)
            raise

        data = run_payload.get("data")
        rows = data.get("items") if isinstance(data, dict) else None
        phase = _batch_phase(rows, record["submit_ids"])
        record["phase"] = phase
        record["receipt"] = redact_tokens(run_payload, token)
        if phase != "needs_check":
            for row in rows:
                rid = row["resources"][0]["resourceId"] if phase == "succeeded" else None
                actual = _reconcile_credits(project_id, rid, runner=runner, cli_bin=cli_bin) if rid else None
                record["items"].append({"nodeId": row["nodeId"], "submitId": row["submitId"],
                                        "state": row["state"], "resourceId": rid, "creditsAmount": actual})
        if phase == "succeeded":
            record["completed_at"] = core.timestamp()
            if all(item["creditsAmount"] is not None for item in record["items"]):
                record["actual_credits"] = str(sum(core.credits(i["creditsAmount"]) for i in record["items"]))
        record["updated_at"] = core.timestamp()
        core.write_state(workdir, state)
        if phase == "needs_check":
            raise Error("Unverified batch receipt; inspect original submit IDs")
        return redact_tokens(record)


def build_parser():
    parser = argparse.ArgumentParser(
        prog="shortdrama canvas",
        description="Operate full-featured dreamina-canvas nodes, audio dubbing, downloads and f0 checks",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    up = sub.add_parser("upload", help="Upload a local asset to a dreamina-canvas project")
    up.add_argument("--canvas-id", required=True)
    up.add_argument("--file", type=Path, required=True)
    up.add_argument("--type", dest="media_type", choices=("image", "video", "audio", "model3d"))
    up.add_argument("--name")
    up.add_argument("--resource-id")

    cv = sub.add_parser("create-video", help="Create a draft video node (defaults to seedance_2.6_flash first_last_frame)")
    cv.add_argument("--canvas-id", required=True)
    cv.add_argument("--title", required=True)
    cv.add_argument("--model", default=DEFAULT_VIDEO_MODEL)
    cv.add_argument("--mode", choices=VIDEO_MODES, default="first_last_frame")
    cv.add_argument("--ratio", default="9:16")
    cv.add_argument("--resolution", default="720p")
    cv.add_argument("--duration", type=float, default=5)
    cv.add_argument("--ref", action="append", default=[])
    cv.add_argument("--prompt", required=True)
    cv.add_argument("--node-id")

    ca = sub.add_parser("create-audio", help="Create a draft audio node (defaults to seed_audio_v1 omni-dubbing)")
    ca.add_argument("--canvas-id", required=True)
    ca.add_argument("--title", required=True)
    ca.add_argument("--model", default=DEFAULT_AUDIO_MODEL)
    ca.add_argument("--mode", choices=AUDIO_MODES, default="tts")
    ca.add_argument("--scenario", choices=AUDIO_SCENARIOS, default="omni-dubbing")
    ca.add_argument("--voice-id")
    ca.add_argument("--ref", action="append", default=[])
    ca.add_argument("--prompt", required=True)
    ca.add_argument("--duration", type=float)
    ca.add_argument("--node-id")

    qt = sub.add_parser("quote", help="Quote draft nodes without spending credits")
    qt.add_argument("--canvas-id", required=True)
    qt.add_argument("--node-id", action="append", required=True)

    rn = sub.add_parser("run", help="Quote, confirm in memory, run batch, and record redacted receipt in state.json")
    rn.add_argument("--project-dir", type=Path, required=True)
    rn.add_argument("--canvas-id", required=True)
    rn.add_argument("--node-id", action="append", required=True)
    rn.add_argument("--credit-ceiling", type=int, required=True)
    rn.add_argument("--op-key")
    rn.add_argument("--label", default="batch")
    rn.add_argument("--no-wait", action="store_true")
    rn.add_argument("--interval", default="5s")
    rn.add_argument("--timeout", default="10m")

    dl = sub.add_parser("download", help="Download a resource using positional resource-id syntax")
    dl.add_argument("--canvas-id", required=True)
    dl.add_argument("--resource-id", required=True)
    dl.add_argument("-o", "--output", type=Path, required=True)

    f0 = sub.add_parser("check-f0", help="Verify generated video frame 0 against its approved opening keyframe")
    f0.add_argument("--keyframe", type=Path, required=True)
    f0.add_argument("--video", type=Path, required=True)
    f0.add_argument("--frame-index", type=int, default=0)
    f0.add_argument("--max-mae", type=float, default=12.0)
    f0.add_argument("--min-corr", type=float, default=0.92)
    f0.add_argument("--max-border-mae", type=float, default=16.0)
    f0.add_argument("--side-by-side", type=Path)
    f0.add_argument("--report", type=Path)
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "upload":
            out = upload_resource(args.canvas_id, args.file, media_type=args.media_type, name=args.name, resource_id=args.resource_id)
        elif args.command == "create-video":
            out = create_video_node(
                args.canvas_id, title=args.title, prompt=args.prompt, refs=args.ref,
                model=args.model, mode=args.mode, ratio=args.ratio, resolution=args.resolution,
                duration=args.duration, node_id=args.node_id,
            )
        elif args.command == "create-audio":
            out = create_audio_node(
                args.canvas_id, title=args.title, prompt=args.prompt, refs=args.ref,
                model=args.model, mode=args.mode, scenario=args.scenario, voice_id=args.voice_id,
                duration=args.duration, node_id=args.node_id,
            )
        elif args.command == "quote":
            out = quote_nodes(args.canvas_id, args.node_id)
        elif args.command == "run":
            out = confirm_and_run_batch(
                args.project_dir, args.canvas_id, args.node_id,
                credit_ceiling=args.credit_ceiling, op_key=args.op_key, label=args.label,
                wait=not args.no_wait, interval=args.interval, timeout=args.timeout,
            )
        elif args.command == "download":
            out = download_resource(args.canvas_id, args.resource_id, args.output)
        elif args.command == "check-f0":
            from shortdrama.media.opening_frame_audit import compare_opening_frame
            out = compare_opening_frame(
                args.keyframe, args.video, frame_index=args.frame_index,
                max_mae=args.max_mae, min_corr=args.min_corr, max_border_mae=args.max_border_mae,
                side_by_side_path=args.side_by_side, report_path=args.report,
            )
            print(json.dumps(out, ensure_ascii=False, indent=2))
            return 0 if out["passed"] else 3
        else:
            raise Error("Unknown command: " + str(args.command))
    except Error as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 2
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0
