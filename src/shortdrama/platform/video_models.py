"""Validate native requests against the selected provider's current video catalogue."""
from shortdrama.core.workflow import WorkflowError as Error


def native_name(name, *, novel=False):
    if not isinstance(name, str) or not name.strip():
        raise Error("Choose a video model")
    normalized = name.lower().replace("seedance2.6", "seedance_2.6")
    if normalized in ("seedance_2.6", "seedance_2.6_flash"):
        return normalized.capitalize() if novel else normalized
    return name


def _duration(value, limits):
    low, high, step = limits.get("min"), limits.get("max"), limits.get("step", 1)
    if (type(value) not in (float, int) or (type(value) is float and not value.is_integer())
            or not all(type(x) in (float, int) for x in (low, high, step))
            or step <= 0 or not low <= value <= high or (value-low) % step):
        raise Error(f"Unsupported duration {value}, expected {low}–{high} seconds in steps of {step}")


def canvas(catalogue, request, kinds):
    name = native_name(request["model"])
    model = next((m for m in catalogue.get("items", []) if name == m["model"]
                  or name in m.get("aliases", [])), None)
    if not model:
        raise Error("Video model unavailable in this canvas: " + name)
    for mode in model["modes"]:
        if mode["name"] != request["mode"]:
            continue
        refs = mode.get("references") or {}
        if not refs.get("min", 0) <= len(kinds) <= refs.get("max", 0):
            continue
        types = {t["mediaType"]: t for t in refs.get("types", [])}
        if any(k and k not in types for k in kinds):
            continue
        if any(kinds.count(k) > t["max"] or kinds.count(k) + kinds.count(None) < t.get("min", 0)
               for k, t in types.items()):
            continue
        flags = {f["flag"]: f for f in mode["flags"]}
        for key in ("resolution", "ratio"):
            if request.get(key) not in flags.get("--" + key, {}).get("values", []):
                raise Error("Unsupported canvas " + key)
        _duration(request["duration"], flags.get("--duration", {}))
        if len(request.get("prompt", "")) > flags.get("--prompt", {}).get("maxLength", float("inf")):
            raise Error("Canvas video prompt too long")
        selected = selections(request)
        if any(s["kind"] not in mode.get("toolKinds", []) for s in selected):
            raise Error("This mode does not support the requested preset")
        if len(request.get("camera_motion", [])) > mode.get("toolMaxCounts", {}).get("camera_motion", 1):
            raise Error("Too many camera movements")
        return model["model"]
    raise Error("Unsupported canvas mode or reference slots for " + name)


def novel(spec, request, kinds=None):
    if spec.get("modelId") != request["modelId"] or spec.get("type") != "video":
        raise Error("Wrong short-drama model or type")
    _duration(request.get("duration"), spec.get("durations", {}))
    if request.get("resolution") not in spec.get("resolutions", []):
        raise Error("Unsupported short-drama resolution")
    if spec.get("ratioOptional") is False and not request.get("ratio"):
        raise Error("Missing required short-drama ratio")
    if request.get("ratio") and request["ratio"] not in spec.get("ratios", []):
        raise Error("Unsupported short-drama ratio")
    if len(request.get("prompt", "")) > spec.get("maxPromptLength", float("inf")):
        raise Error("Short-drama prompt too long")
    refs = request.get("references", [])
    if not isinstance(refs, list) or any(not isinstance(r, dict) for r in refs):
        raise Error("Invalid short-drama references")
    usages = [r.get("usage", "reference") for r in refs]
    if any(u not in spec.get("usages", []) for u in usages):
        raise Error("Unsupported short-drama reference usage")
    if any(u != "reference" for u in usages):
        if any(spec.get(usage) is False for usage in usages):
            raise Error("Frame slot unavailable on this model")
        if usages not in (["firstFrame"], ["firstFrame", "lastFrame"]):
            raise Error("Use ordered firstFrame and optional lastFrame")
    else:
        limits = spec.get("referenceLimits") or {}
        if len(refs) > limits.get("total", 0) or (kinds and any(
                kinds.count(k) > limits.get(k, 0) for k in set(kinds))):
            raise Error("Short-drama reference limit exceeded")


PRESETS = ("style", "palette_preset", "palette_id", "camera_motion")


def selections(request):
    """Match the ordered toolSelections emitted by the canvas dry-run."""
    if request.get("palette_preset") and request.get("palette_id"):
        raise Error("Choose one palette source")
    result = []
    for field in PRESETS:
        if field not in request:
            continue
        values = request[field] if field == "camera_motion" else [request[field]]
        if not isinstance(values, list) or not values or any(
            not isinstance(v, str) or not v.strip() or "," in v for v in values
        ):
            raise Error("Invalid preset selection: " + field)
        kind = "palette" if field.startswith("palette_") else field
        name = {"palette_preset": "preset", "palette_id": "palette_id"}.get(field, "key")
        result.extend({"kind": kind, "fields": [{"name": name, "values": [v]}]} for v in values)
    return result


def preset_args(request, catalogue):
    available = {(r["kind"], r["presetKey"]) for r in catalogue.get("items", []) if r.get("presetKey")}
    palettes = {r["paletteId"] for r in catalogue.get("palettes", []) if r.get("paletteId")}
    args = []
    for selection in selections(request):
        kind = selection["kind"]
        field = selection["fields"][0]
        value = field["values"][0]
        if (value not in palettes if field["name"] == "palette_id" else (kind, value) not in available):
            raise Error("Unavailable " + kind + " preset: " + value)
        flag = kind if field["name"] == "key" else "palette_" + field["name"].split("_")[-1]
        args.extend(["--" + flag.replace("_", "-"), value])
    return args
