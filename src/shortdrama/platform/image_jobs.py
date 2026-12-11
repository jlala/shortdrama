"""Local image-generation orders. Callers mutate the ledger under the project lock."""

import hashlib
import json
import os
import uuid
from pathlib import Path

from shortdrama.core import production as media
from shortdrama.core import workflow as core

Error = core.WorkflowError
STAGE = "image_generation"
ART = {"character", "environment", "prop", "style"}
CAMERA = {"first_frame", "last_frame", "pose", "still"}
PROVIDERS = ("codex", "gemini")
ORIGINS = {"codex": "codex_image_gen", "gemini": "gemini_image_gen"}


def origin_for(provider=None):
    if provider is None:
        return "supplied_image_result"
    if provider not in ORIGINS:
        raise Error("Unsupported image provider: " + str(provider))
    return ORIGINS[provider]


def digest(data):
    return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def result_path(directory, ep, job):
    return directory / "role-work" / ep / "images" / job["id"] / ("reply-%d.json" % job.get("attempt", 1))


def enrich(flow, packet):
    if packet.get("role") not in ("art-director", "cinematographer"):
        return packet
    basis = packet["task_id"]
    jobs = flow.get("image_jobs", {}).get(basis)
    if not jobs:
        return packet
    candidates = []
    for j in jobs.values():
        if j["status"] == "candidate":
            media.verified(j["image"])
            for ref in j["request"]["references"]:
                media.verified(ref)
            candidate = {"job_id": j["id"], **j["request"], "image": j["image"]}
            if j.get("receipt"):
                media.verified(j["receipt"])
                candidate["receipt"] = j["receipt"]
            candidates.append(candidate)
    packet = dict(packet, image_basis=basis, image_candidates=candidates)
    packet.pop("blocked", None)
    waiting = [j for j in jobs.values() if j["status"] != "candidate"]
    if not waiting:
        packet["task_id"] = digest([basis, candidates])
        return packet
    directory = Path(packet["project_dir"])
    ep = packet.get("episode") or packet["inputs"]["episode"]
    # Finish independent requests even when an earlier provider response is uncertain.
    job = next(
        (
            j
            for j in waiting
            if j["status"] == "pending"
            or (j["status"] == "started" and result_path(directory, ep, j).is_file())
        ),
        waiting[0],
    )
    packet.update(
        stage=STAGE,
        owner_stage=packet["stage"],
        job_id=job["id"],
        episode=ep,
        image_request=job["request"],
        task_id=digest([basis, job["id"], job.get("attempt", 1)]),
    )
    if job["status"] == "needs_check" or (
        job["status"] == "started" and not result_path(directory, ep, job).is_file()
    ):
        packet["blocked"] = {
            "role": packet["role"],
            "stage": STAGE,
            "task_id": packet["task_id"],
            "note": job.get("error", "生图已发起，先核对原任务的结果。"),
            "job_id": job["id"],
        }
    return packet


def enqueue(directory, state, ep, packet, items):
    if not isinstance(items, list) or not items:
        raise Error("image_requests must be a nonempty list")
    kinds = ART if packet["role"] == "art-director" else CAMERA
    basis = packet.get("image_basis", packet["task_id"])
    batch = state["role_workflows"][ep].setdefault("image_jobs", {}).setdefault(basis, {})
    new, keys = {}, []
    for item in items:
        if not isinstance(item, dict) or item.get("kind") not in kinds:
            raise Error("Image kind does not belong to this role")
        if any(not isinstance(item.get(k), str) or not item[k].strip() for k in ("asset", "prompt")):
            raise Error("Image request needs an asset/version or shot/view name and a prompt")
        refs = item.get("references", [])
        if not isinstance(refs, list):
            raise Error("Image references must list project image paths")
        frozen = []
        for name in refs:
            if not isinstance(name, str) or not name.strip():
                raise Error("Expected a reference image path")
            path = (directory / name).resolve()
            if not path.is_relative_to(directory.resolve()):
                raise Error("Use a project copy for the image-generation reference")
            info = media.immutable_copy(path, directory / "role-work" / ep / "image-references", "image")
            frozen.append({k: info[k] for k in ("file", "sha256")})
        request = {
            "asset": item["asset"].strip(),
            "kind": item["kind"],
            "prompt": item["prompt"].strip(),
            "references": frozen,
        }
        key = digest([ep, basis, request])
        keys.append(key)
        if key not in batch:
            new[key] = {"id": key, "request": request, "status": "pending", "created_at": core.timestamp()}
    batch.update(new)
    receipt = {"image_jobs": list(dict.fromkeys(keys)), "basis": basis, "reused": not new}
    order_key = digest([packet["role"], packet["task_id"], items])
    state["role_workflows"][ep].setdefault("image_orders", {})[order_key] = receipt
    core.write_state(directory, state)
    return receipt


def find(state, ep, key):
    for batch in state.get("role_workflows", {}).get(ep, {}).get("image_jobs", {}).values():
        if key in batch:
            return batch[key]
    raise Error("Unknown image job in this episode")


def session(directory, path):
    if not path.is_file():
        return None
    saved = core.read_json(path)
    if saved.get("project_dir") != str(directory.resolve()):
        raise Error("Image work belongs to a different project")
    return str(uuid.UUID(saved["thread_id"]))


def bind_session(directory, reply, sid):
    if not sid:
        return
    path = reply.with_suffix(".session.json")
    previous = session(directory, path)
    if previous and previous != sid:
        raise Error("Image attempt already bound to another session")
    media.write_json(path, {"project_dir": str(directory.resolve()), "thread_id": sid})


def generated_root():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex").resolve() / "generated_images"


def reserve(directory, state, ep, job, provider="codex"):
    if provider not in PROVIDERS:
        raise Error("Unsupported image provider: " + str(provider))
    for r in job["request"]["references"]:
        media.verified(r)
    reply = result_path(directory, ep, job)
    reply.parent.mkdir(parents=True, exist_ok=True)
    if provider == "codex":
        root = generated_root()
        # The CLI assigns the new ID after launch. Exclude all pre-existing output folders.
        scan_error = None
        try:
            before = sorted(p.name for p in root.iterdir() if p.is_dir()) if root.is_dir() else []
        except OSError as exc:
            before = []
            scan_error = str(exc)
        before_doc = {"sessions": before}
        if scan_error:
            before_doc["scan_error"] = scan_error
            job["before_scan_error"] = scan_error
        else:
            job.pop("before_scan_error", None)
        media.write_json(reply.with_suffix(".before.json"), before_doc)
    job.update(
        status="started",
        provider=provider,
        attempt=job.get("attempt", 1),
        started_at=core.timestamp(),
        session_scope="attempt" if provider == "codex" else "host",
        session=None,
        existing=[],
    )
    core.write_state(directory, state)


def collect(directory, state, ep, job, external=None, *, provider=None, origin=None):
    if provider is not None and provider not in PROVIDERS:
        raise Error("Unsupported image provider: " + str(provider))
    if job["status"] == "candidate":
        media.verified(job["image"])
        if external and core.sha256(external) != job["image"]["sha256"]:
            raise Error("A different candidate already occupies this job")
        return job["image"]
    for r in job["request"]["references"]:
        media.verified(r)
    sid = None
    resolved_provider = provider or job.get("provider")
    if external is None:
        reply = core.read_json(result_path(directory, ep, job))
        if reply.get("status") != "ready":
            raise Error(reply.get("note") or "Built-in image generation did not return a candidate")
        content = json.loads(reply["content"])
        if not isinstance(content, dict) or not isinstance(content.get("file"), str):
            raise Error("No generated file in image receipt")
        if job.get("session_scope") == "attempt":
            reply_path = result_path(directory, ep, job)
            sid = session(directory, reply_path.with_suffix(".session.json"))
            if sid in core.read_json(reply_path.with_suffix(".before.json"))["sessions"]:
                raise Error("Image receipt points to a pre-existing session")
        else:
            # Recover replies from jobs already started by the former project-wide worker.
            sid = session(directory, directory / "role-work" / "director-session.json")
        if not sid or job.get("session") not in (None, sid):
            raise Error("Image generation session changed")
        path = Path(content["file"]).resolve()
        if path.parent != (generated_root() / sid).resolve() or path.name in job.get("existing", []):
            raise Error("Image receipt does not identify a new output of this director session")
        resolved_provider = resolved_provider or "codex"
        origin = origin or origin_for(resolved_provider)
        job["session"] = sid
    else:
        path = Path(external).resolve()
        origin = origin or (origin_for(resolved_provider) if resolved_provider else "supplied_image_result")
    if not path.is_file():
        raise Error("Image output is unavailable: " + str(path))
    folder = result_path(directory, ep, job).parent / "candidate"
    info = media.immutable_copy(path, folder, "image")
    job.update(
        status="candidate",
        origin=origin,
        source_file=str(path),
        received_at=core.timestamp(),
        image={k: info[k] for k in ("file", "sha256", "width", "height")},
    )
    if resolved_provider:
        job["provider"] = resolved_provider
    job.pop("error", None)
    receipt = folder / ("generation-%d.json" % job.get("attempt", 1))
    media.write_json(
        receipt,
        {
            "job_id": job["id"],
            "stage": "image_candidate",
            "episode": ep,
            "request": job["request"],
            "source": origin,
            "provider": resolved_provider,
            "original": str(path),
            "image": job["image"],
            "session": sid if external is None else None,
            "received_at": job["received_at"],
        },
    )
    job["receipt"] = {"file": str(receipt), "sha256": core.sha256(receipt)}
    core.write_state(directory, state)
    return job["image"]
