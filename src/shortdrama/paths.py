from __future__ import annotations

from pathlib import Path
from typing import Optional

PACKAGE_DIR = Path(__file__).resolve().parent


def find_repo_root(start: Optional[Path] = None) -> Path:
    current = (start or PACKAGE_DIR).resolve()
    for candidate in (current, *current.parents):
        if (candidate / "pyproject.toml").is_file() or (candidate / ".agents").is_dir():
            return candidate
    if PACKAGE_DIR.parent.name == "src":
        return PACKAGE_DIR.parent.parent
    return PACKAGE_DIR.parent


REPO_ROOT = find_repo_root()
TOOLS_DIR = REPO_ROOT / ".tools"
SKILLS_DIR = REPO_ROOT / ".agents" / "skills"
ASR_SCRIPT = PACKAGE_DIR / "media" / "dialogue_asr.py"
