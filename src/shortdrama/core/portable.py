"""Project-local path codec. Never rewrite free text, resource IDs, or signed source files."""
import json
from pathlib import Path

MARKER = ".shortdrama-paths.json"
FORMAT = "relative-v1"
PREFIX = "project://"
FIELDS = frozenset("""
file files source_file original_file snapshot tail receipt art_receipt quote_receipt video
subtitles cards timeline brief directory original summary script still gif poses audio path board
motion image output wav manifest end report base_file replacement_audio
""".split())


def mapping(path):
    """Only opt in at a project boundary, including reads of nested evidence."""
    for root in Path(path).absolute().parents:
        if not (root / "project.json").is_file():
            continue
        marker = root / MARKER
        if not marker.is_file():
            return None
        config = json.loads(marker.read_text(encoding="utf-8"))
        roots = config.get("origins") if isinstance(config, dict) else None
        if (not isinstance(roots, list) or not roots or config.get("format") != FORMAT
                or any(not isinstance(r, str) or not Path(r).is_absolute() or len(Path(r).parts) < 2
                       or ".." in Path(r).parts for r in roots)):
            raise ValueError("Invalid project path mapping")
        return root.resolve(), roots
    return None


def transform(data, convert, field=None):
    if isinstance(data, dict):
        return {k: transform(v, convert, k) for k, v in data.items()}
    if isinstance(data, list):
        return [transform(v, convert, field) for v in data]
    if isinstance(data, str) and field in FIELDS:
        return convert(data, field)
    return data


def encode(root, data):
    prefix = str(root.resolve()) + "/"

    def relative(value, field):
        if value.startswith(prefix) and "\n" not in value and ".." not in Path(value).parts:
            return PREFIX + value[len(prefix):]
        return value

    return transform(data, relative)


def decode(path, data):
    config = mapping(path)
    if not config:
        if path.name != "state.json" or data.get("path_storage") != FORMAT:
            return data
        config = path.parent.resolve(), []
    root, origins = config

    def local(value, field):
        if value.startswith(PREFIX):
            suffix = value[len(PREFIX):]
        else:
            for old in origins:
                if value.startswith(old + "/"):
                    suffix = value[len(old)+1:]
                    break
                if field == "source_file" and value.startswith(Path(old).name + "/"):
                    suffix = value.split("/", 1)[1]
                    break
            else:
                return value
        if not suffix or Path(suffix).is_absolute() or ".." in Path(suffix).parts:
            raise ValueError("Unsafe project-relative path")
        return str(root / suffix)

    return transform(data, local)


def identity(directory, value):
    """Keep historical hash inputs stable across relocations, never for file access."""
    config = mapping(directory / "state.json")
    if not config:
        return value
    root, origins = config
    prefix = str(root) + "/"
    return transform(value, lambda s, _: origins[0] + "/" + s[len(prefix):] if s.startswith(prefix) else s)
