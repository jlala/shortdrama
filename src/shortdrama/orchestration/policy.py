"""Freeze new production requirements per episode, independently of file schema versions."""
from shortdrama.core import workflow as core

LEGACY = {"version": "1", "visual": "legacy"}


def normalize(value):
    if value is None or value == LEGACY:
        return LEGACY.copy()
    if (not isinstance(value, dict) or value.get("version") not in ("2", "3")
            or value.get("visual") not in ("2d", "3d") or set(value) != {"version", "visual"}):
        raise core.WorkflowError("Expected production_policy version 2 or 3 and visual 2d or 3d")
    return dict(value)


def resolve(state, episode):
    flow = state.get("role_workflows", {}).get(episode.get("episode_id"))
    declared = episode.get("production_policy")
    if flow is None:
        return normalize(declared)
    frozen = normalize(flow.get("production_policy"))
    if declared is not None and normalize(declared) != frozen:
        raise core.WorkflowError("Shot sheet conflicts with the episode's frozen production_policy")
    return frozen


def problems(shots, rules):
    if rules == LEGACY:
        return {}
    issues = {}
    by_key = {core.shot_key(s): s for s in shots}
    for key, shot in by_key.items():
        setup = shot.get("schedule") or {}
        if not isinstance(setup, dict) or not isinstance(setup.get("after", []), list):
            issues[key] = "镜头排拍依赖格式错误"
            continue
        group = setup.get("group")
        if rules["visual"] == "2d" and ("group" in setup or "stage_snapshot" in setup):
            issues[key] = "二维规范只需 schedule.after，请移除三维场基准声明"
            continue
        for link in setup.get("after") or []:
            if not isinstance(link, dict) or not link.get("cut"):
                issues[key] = "新版依赖必须声明 cut"
                break
            if link["cut"] == "scene_change" or rules["visual"] != "3d":
                continue
            if not isinstance(link.get("shot"), str):
                issues[key] = "缺少上游镜头版本"
                break
            prior = by_key.get(link["shot"], {}).get("schedule") or {}
            if not group or not isinstance(prior, dict) or group != prior.get("group"):
                issues[key] = "三维接续镜头须共用连续镜组"
                break
    return issues
