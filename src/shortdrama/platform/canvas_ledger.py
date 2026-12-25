"""Account for each canvas submission once, independently of media delivery."""
from shortdrama.core import workflow as core


def amounts(batch):
    # Releases before 1.6 stored resource.get precharges as actual_credits.
    actual = batch.get("actual_credits")
    if not batch.get("settlement") and (batch.get("settlement_pending") or any(
        row.get("creditsAmount") is not None for row in batch.get("items", [])
    )):
        actual = None
    reserve = batch.get("reserved_credits", batch.get("credit_ceiling"))
    if actual is None and reserve is None:
        raise core.WorkflowError("Canvas budget is unknown; reconcile the original batch")
    return actual, reserve


def charges(state):
    """Yield one cost record per shot or independent batch, never a mirror twice."""
    seen = set()
    for name, batch in state.get("dreamina_canvas_operations", {}).items():
        ids = batch.get("submit_ids", {})
        project = batch.get("canvas_project_id")
        for sid in ids.values():
            if not sid or (project, sid) in seen:
                raise core.WorkflowError("Ambiguous canvas submit ID in batch ledger")
            seen.add((project, sid))
        amounts_by_node = {r["nodeId"]: r["maxCredits"] for r in batch.get("quote_items", [])}
        actual, reserve = amounts(batch)
        if ids and set(ids) == set(amounts_by_node) and (
            actual is None or batch.get("settlement")
        ) and sum(core.credits(x) for x in amounts_by_node.values()) == core.credits(reserve):
            for node, sid in ids.items():
                key = batch.get("versions", {}).get(node) or f"{name}/{node}"
                op = state["operations"].get(key, batch.get("results", {}).get(node, {}))
                bill = batch.get("settlement", {}).get(sid, {})
                yield key, dict(generator="dreamina-canvas", phase=op.get("phase", batch["phase"]),
                                episode_id=op.get("episode_id") or batch.get("episode_id"),
                                reserved_credits=amounts_by_node[node], actual_credits=bill.get("net"),
                                submit_id=sid)
        else:
            yield name, dict(batch, generator="dreamina-canvas", reserved_credits=reserve,
                             actual_credits=actual)
    for key, op in state["operations"].items():
        if not isinstance(op, dict):
            raise core.WorkflowError("Invalid operation record")
        if op.get("submit_id") and (op.get("project_id"), op["submit_id"]) in seen:
            if not any(b.get("canvas_project_id") == op.get("project_id")
                       and b.get("submit_ids", {}).get(op.get("node_id")) == op["submit_id"]
                       for b in state["dreamina_canvas_operations"].values()):
                raise core.WorkflowError("Inconsistent node for mirrored canvas submission")
            continue
        yield key, op


def settle(directory, state, name, path, *, shot=None):
    """Import a final, per-submit ledger export, never infer net cost from a resource."""
    batch = state.get("dreamina_canvas_operations", {}).get(name)
    if shot:
        batch = state["operations"].get(shot)
        if (not batch or batch.get("generator", "dreamina") != "dreamina" or batch.get("canvas_batch")
                or not all(batch.get(k) for k in ("submit_id", "node_id", "project_id"))):
            raise core.WorkflowError("Expected a standalone canvas submission")
        ids = {batch["node_id"]: batch["submit_id"]}
        project = batch["project_id"]
    else:
        if not batch or not batch.get("submit_ids"):
            raise core.WorkflowError("Unknown canvas batch")
        ids = batch["submit_ids"]
        project = batch["canvas_project_id"]
    checksum = core.sha256(path)
    proof = core.read_json(path)
    if (proof.get("canvas_project_id") != project or
            not isinstance(proof.get("items"), list) or len(proof["items"]) != len(ids)):
        raise core.WorkflowError("Ledger must cover the exact canvas and batch")
    bills = {}
    for row in proof["items"]:
        if not isinstance(row, dict) or row.get("status") != "settled":
            raise core.WorkflowError("Expected a settled ledger entry")
        sid, node = row.get("submit_id"), row.get("node_id")
        if not isinstance(node, str) or not isinstance(sid, str) or ids.get(node) != sid or sid in bills:
            raise core.WorkflowError("Wrong or repeated ledger identity")
        paid, refund = (core.credits(row.get(k)) for k in ("deducted", "returned"))
        if refund > paid:
            raise core.WorkflowError("Refund exceeds deduction")
        bills[sid] = dict(deducted=str(paid), returned=str(refund), net=str(paid-refund))
    if batch.get("settlement") and batch["settlement"] != bills:
        raise core.WorkflowError("Conflicting settlement for the same submissions")
    if checksum != core.sha256(path):
        raise core.WorkflowError("Ledger changed while reading")
    if "actual_credits" in batch and batch["actual_credits"] is not None and not batch.get("settlement"):
        batch["previous_reported_credits"] = batch["actual_credits"]
    batch.update(settlement=bills, settlement_sha256=checksum, settlement_pending=False,
                 actual_credits=str(sum(core.credits(x["net"]) for x in bills.values())))
    core.write_state(directory, state)
    return {"batch": name, "shot": shot, "net": batch["actual_credits"], "items": bills}
