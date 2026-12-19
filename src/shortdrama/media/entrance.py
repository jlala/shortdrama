"""Evidence for a single-person opening expanding into a group shot."""
from shortdrama.core import workflow as core

Error = core.WorkflowError


def validate_cast(shot, *, mandatory=False, assets=None):
    """Require an explicit empty list for an empty shot, never infer cast from art count."""
    if not mandatory and "cast" not in shot:
        return
    cast = shot.get("cast")
    if not isinstance(cast, dict):
        raise Error("声明 cast.initial 与 cast.visible，无人镜头填两个空列表")
    initial, visible = cast.get("initial"), cast.get("visible")
    ids = shot.get("asset_ids", [])
    for names in (initial, visible):
        if (not isinstance(names, list) or not isinstance(ids, list)
                or not all(isinstance(n, str) and "@" in n and n in ids for n in names)
                or len(names) != len(set(names))):
            raise Error("cast.initial、cast.visible 必须列出不重复的角色资产版本")
    if not set(initial).issubset(visible):
        raise Error("首帧角色必须包含在整镜出场名单内")
    if assets is not None:
        roles = {aid for aid in ids if assets.get(aid) and assets[aid][0].get("type") == "role"}
        if roles != set(visible):
            raise Error("整镜出场名单与已签收角色版本不一致")
    spec = shot.get("previs", {})
    if not isinstance(spec, dict):
        raise Error("previs must be an object")
    if len(initial) == 1 and len(visible) > 1:
        if not required(spec, ids):
            raise Error("单人转多人须声明 previs.entrance，核对首尾和中间姿态")
        entry = spec["entrance"]
        if entry["initial"] != initial[0] or set(entry["visible"]) != set(visible):
            raise Error("previs.entrance 与实际出场名单不一致")
        poses = spec.get("poses")
        if (not isinstance(poses, list) or len(poses) < 2 or not spec.get("still") or not entry.get("end")):
            raise Error("单人转多人须提供首尾帧和至少两张中间姿态")
    elif "entrance" in spec:
        raise Error("previs.entrance 与首帧和整镜出场名单不一致")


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
