"""Optional Blender exporter. Run in Blender's Python or with the bpy module."""
import argparse
import hashlib
import json
import math
from pathlib import Path
import sys
from tempfile import TemporaryDirectory


def checksum(path):
    sha = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1048576), b""):
            sha.update(chunk)
    return sha.hexdigest()


def project_path(root, name):
    path = (root / name).resolve()
    if Path(name).is_absolute() or not path.is_relative_to(root) or path == root:
        raise ValueError("Expected project-relative path: " + name)
    return path


def sample(bpy, config, shot, frame):
    scene = bpy.context.scene
    scene.frame_set(frame)
    graph = bpy.context.evaluated_depsgraph_get()
    scale = scene.unit_settings.scale_length

    def obj(name):
        return scene.objects[name].evaluated_get(graph)

    def coords(matrix):
        return dict(zip("xyz", [round(v * scale, 6) for v in matrix.translation]))

    characters, props = {}, {}
    for key, name in config["characters"].items():
        matrix = obj(name).matrix_world
        characters[key] = dict(coords(matrix), yaw_deg=round(math.degrees(matrix.to_euler().z), 5))
    for key, spec in config.get("props", {}).items():
        prop = obj(spec["object"])
        holder = prop.get("holder", spec.get("holder"))
        if not isinstance(holder, str) or not holder.strip():
            raise ValueError("Missing prop holder: " + key)
        props[key] = dict(coords(prop.matrix_world), holder=holder)
    camera = obj(shot["camera"])
    if camera.type != "CAMERA" or camera.data.type != "PERSP":
        raise ValueError("Expected a perspective camera")
    matrix = camera.matrix_world
    target = matrix.translation - matrix.col[2].to_3d().normalized()
    return {"characters": characters, "props": props,
            "camera": {"position": list(coords(matrix).values()), "target": [round(v * scale, 6) for v in target],
                       "lens_mm": camera.data.lens}}


def export(root, config, output):
    import bpy

    source = project_path(root, config["blend"])
    dest = project_path(root, output)
    if dest.exists() or not config["shots"] or not config["characters"]:
        raise ValueError("Use a new export directory and specify shots and characters")
    plate = config["empty_plate"]
    image = project_path(root, plate["file"])
    if checksum(image) != plate["sha256"]:
        raise ValueError("Approved plate checksum mismatch")
    digest = checksum(source)
    bpy.ops.wm.open_mainfile(filepath=str(source), load_ui=False, use_scripts=False)
    scene = bpy.context.scene
    common = {k: config[k] for k in ("stage", "group", "wardrobe", "time_of_day", "empty_plate")}
    dest.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=dest.parent) as tmp:
        bundle = Path(tmp) / "snapshots"
        bundle.mkdir()
        for shot in config["shots"]:
            key = shot["shot"]
            start, end = shot["frames"]
            if (Path(key).name != key or "@" not in key or type(start) is not int or type(end) is not int
                    or not scene.frame_start <= start < end <= scene.frame_end + 1):
                raise ValueError("Invalid shot version or frame window: " + key)
            record = dict(common, shot=key, schema_version="1", source_scene={"file": config["blend"], "sha256": digest},
                          source_frames=[start, end], camera_object=shot["camera"],
                          start=sample(bpy, config, shot, start), end=sample(bpy, config, shot, end-1))
            with (bundle / (key + ".json")).open("x", encoding="utf-8") as stream:
                json.dump(record, stream, ensure_ascii=False, allow_nan=False, indent=2)
                stream.write("\n")
        if checksum(source) != digest or checksum(image) != plate["sha256"]:
            raise ValueError("Source changed during export")
        bundle.rename(dest)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--project-dir", required=True, type=Path)
    parser.add_argument("--manifest", required=True)
    parser.add_argument("--output", required=True)
    args = parser.parse_args(sys.argv[sys.argv.index("--")+1:] if "--" in sys.argv else None)
    root = args.project_dir.resolve()
    export(root, json.loads(project_path(root, args.manifest).read_text(encoding="utf-8")), args.output)


if __name__ == "__main__":
    main()
