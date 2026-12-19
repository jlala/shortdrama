"""Copy a production tree into a new, portable project. No remote calls."""
from contextlib import nullcontext
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from shortdrama.core import portable, production as media, workflow as core

Error = core.WorkflowError


def inventory(root):
    for folder, dirs, files in os.walk(root, onerror=raise_io):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for name in dirs + sorted(files):
            path = Path(folder) / name
            if name.startswith("."):
                continue
            if path.is_symlink() or not (path.is_file() or path.is_dir()):
                raise Error("Unsupported link or special file: " + str(path))
            if path.is_file():
                yield path.relative_to(root), path.stat().st_size, path.stat().st_mtime_ns


def raise_io(exc):
    raise exc


def path_warnings(root, documents):
    """Report unbundled references without dereferencing or copying external files."""
    external, omitted = set(), set()

    def inspect(value, field):
        if not value or "\n" in value or "://" in value:
            return value
        # Resolve against the project, without traversing external paths or symlinks.
        path = Path(os.path.abspath(root / value))
        if not path.is_relative_to(root):
            external.add(value)
        elif any(part.startswith(".") or part == "__pycache__" for part in path.relative_to(root).parts):
            omitted.add(value)
        return value

    for doc in documents:
        portable.transform(doc, inspect)
    return {"external_paths": sorted(external), "excluded_paths": sorted(omitted)}


def verify_finals(root, state, *, errors=None):
    count = 0
    for episode, versions in state.get("finals", {}).items():
        for version, record in versions.items():
            valid = True
            for field in ("file", "tail"):
                try:
                    name = record.get(field)
                    if not isinstance(name, str) or not name:
                        raise Error("missing " + field)
                    path = (root / name).resolve()
                    checksum = record.get("sha256" if field == "file" else "tail_sha256")
                    if not path.is_relative_to(root) or not path.is_file() or core.sha256(path) != checksum:
                        raise Error("unverifiable local " + field)
                except (Error, OSError, ValueError, RuntimeError) as exc:
                    message = f"{episode}@{version}: {exc}"
                    if errors is None:
                        raise Error(message) from exc
                    errors.append(message)
                    valid = False
            if valid:
                count += 1
    return count


def migrate(directory, destination, dry_run):
    root = directory.resolve()
    dest = destination.absolute()
    if dest.is_symlink() or dest.exists() or dest.resolve().is_relative_to(root):
        raise Error("Choose a new destination outside the source project")
    dest = dest.resolve()
    lock = core.project_lock(root) if not dry_run and (root / ".workflow.lock").is_file() else nullcontext()
    with lock:
        project = core.read_json(root / "project.json")
        state = core.load_state(root, project)
        busy = [k for k, op in state["operations"].items()
                if op.get("phase") in ("submitted", "submitting", "needs_check", "ready") or op.get("settlement_pending")]
        busy.extend(k for k, node in state.get("video_nodes", {}).items()
                    if node.get("status") in ("checking", "needs_check", "preparing", "processing"))
        for ep, flow in state.get("role_workflows", {}).items():
            for batch in flow.get("image_jobs", {}).values():
                busy.extend(ep + "/" + key for key, job in batch.items()
                            if job.get("status") in ("started", "needs_check"))
        if busy:
            raise Error("Reconcile active operations before migrating: " + ", ".join(busy))
        files = list(inventory(root))
        errors = []
        verified = verify_finals(root, state, errors=errors if dry_run else None)
        report = {"project_id": project["project_id"], "destination": str(dest), "dry_run": dry_run,
                  "files": len(files), "bytes": sum(row[1] for row in files),
                  "verified_finals": verified, "errors": errors, "generation_enabled": False,
                  "excluded": sorted(p.name for p in root.iterdir() if p.name.startswith("."))}
        sheets = [core.read_json(root / path) for path, _, _ in files if path == Path("shots.json")
                  or (path.parent == Path("shots") and path.suffix == ".json")]
        report.update(path_warnings(root, [project, state, *sheets]))
        if dry_run:
            return report
        if report["excluded_paths"]:
            raise Error("Referenced project files would be excluded. Inspect migrate --dry-run")
        mapping = portable.mapping(root / "state.json")
        origins = list(mapping[1]) if mapping else []
        for path in (root, dest):
            if str(path) not in origins:
                origins.append(str(path))
        dest.parent.mkdir(parents=True, exist_ok=True)
        with TemporaryDirectory(dir=dest.parent, prefix=".migration-") as tmp:
            copy = Path(tmp).resolve() / "project"
            copy.mkdir()
            for name, _, _ in files:
                if str(name) in ("project.json", "state.json"):
                    continue
                target = copy / name
                target.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(root / name, target)
                if core.sha256(root / name) != core.sha256(target):
                    raise Error("Copy failed verification: " + str(name))
            # Keep only non-secret canvas identifiers. Never transfer approval to a duplicate.
            binding = root / ".jimeng/config.json"
            if binding.is_file() and binding.resolve().is_relative_to(root):
                config = core.read_json(binding)
                (copy / ".jimeng").mkdir()
                media.write_json(copy / ".jimeng/config.json", {k: config[k] for k in ("projectId", "teamId") if k in config})
            project["generation_authorization"] = dict(project.get("generation_authorization", {}),
                                                       approved=False, approval_ref=None, scope=[])
            project["path_storage"] = portable.FORMAT
            media.write_json(copy / "project.json", portable.encode(root, project))
            media.write_json(copy / portable.MARKER, {"format": portable.FORMAT, "origins": origins})
            media.write_json(copy / "state.json", portable.encode(root, dict(state, path_storage=portable.FORMAT)))
            verify_finals(copy, core.load_state(copy, project))
            if files != list(inventory(root)) or dest.exists() or dest.is_symlink():
                raise Error("Source or destination changed during migration")
            copy.rename(dest)
    return report
