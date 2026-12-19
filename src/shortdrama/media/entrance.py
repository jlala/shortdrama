"""Evidence for a single-person opening expanding into a group shot."""
from shortdrama.core import workflow as core

Error = core.WorkflowError


def required(spec, asset_ids):
    if "entrance" not in spec:
        return False
    entry = spec["entrance"]
    if not isinstance(entry, dict):
        raise Error("previs.entrance requires initial, visible and end")
    visible = entry.get("visible")
    if (not isinstance(visible, list) or not all(isinstance(v, str) and "@" in v and v in asset_ids for v in visible)
            or len(set(visible)) < 2 or entry.get("initial") not in visible):
        raise Error("List the initial character and at least two visible versioned characters in asset_ids")
    return True


def check_frames(first, poses, last, bound):
    if not first or not last or len(poses) < 2 or not all(poses):
        raise Error("单人转多人须提供首尾帧和至少两张中间姿态")
    sequence = [first, *poses, last]
    if len(set(sequence)) != len(sequence):
        raise Error("入画姿态与首尾帧不得重复")
    if not set(sequence).issubset(bound):
        raise Error("入画首尾及中间姿态须实附生成参考，端帧模式请按动作拆镜并逐段接续")
    return sequence


def check_local(directory, shot):
    spec = shot.get("previs") or {}
    if not isinstance(spec, dict) or not required(spec, shot.get("asset_ids", [])):
        return

    def checksum(name):
        if not isinstance(name, str) or not (directory / name).is_file():
            raise Error("Missing entrance reference")
        return core.sha256(directory / name)

    native = shot["video_request"].get("references", [])
    if not isinstance(native, list) or not all(isinstance(r, dict) for r in native):
        raise Error("Expected native entrance references")
    bound = {}
    for i, ref in enumerate(shot["references"]):
        if i < len(native) and native[i].get("usage") == "reference" and ref.get("file"):
            if ref.get("novel_resource_id") and core.novel_reference_id(shot, i) == ref["novel_resource_id"]:
                bound[checksum(ref["file"])] = ref["novel_resource_id"]
    poses = spec.get("poses", [])
    if not isinstance(poses, list):
        raise Error("previs.poses must be a list")
    sequence = check_frames(checksum(spec.get("still")), [checksum(n) for n in poses],
                            checksum(spec["entrance"].get("end")), bound.keys())
    if len({bound[k] for k in sequence}) != len(sequence):
        raise Error("Each entrance frame needs a distinct bound resource")
