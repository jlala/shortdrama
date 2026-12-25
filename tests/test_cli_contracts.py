"""Local role/document regressions and opt-in CLI schema probes. Never submit a job."""
import json
import os
from pathlib import Path
import re
import subprocess
import unittest

from shortdrama.core import production as media
from shortdrama.orchestration import role_flow
from shortdrama.orchestration.pipeline_cli import parser_for_pipeline
from shortdrama.platform import dreamina_canvas


GUIDE = media.ROOT / "docs/guides/即梦双平台制作与交付.md"


class RoleContracts(unittest.TestCase):
    def test_loaded_skills_and_links(self):
        terms = {
            "screenwriter": ("previous_handoff", "分镜节拍", "字卡"),
            "director": ("av_beats", "预扣", "预演"),
            "art-director": ("--as-node", "savedDraftVersion", "SHA-256"),
            "cinematographer": ("camera_motion", "toolSelections", "firstFrame", "lastFrame"),
            "film-editor": ("base_manifest_sha256", "dialogue_style", "cards", "conform"),
            "quality-reviewer": ("ending_state", "audio_copy", "verify-final"),
        }
        self.assertEqual(set(terms), set(role_flow.ROLES))
        for role, required in terms.items():
            packet = role_flow.skill(role)
            path = media.ROOT / ".agents" / "skills" / role / "SKILL.md"
            with self.subTest(role=role):
                self.assertEqual(path.resolve(), Path(packet["skill"]).resolve())
                self.assertEqual(packet["instructions"], path.read_text(encoding="utf-8"))
                for term in required:
                    self.assertIn(term, packet["instructions"])
                self.check_links(path)
        self.check_links(GUIDE)

    def check_links(self, path):
        for link in re.findall(r'\]\(([^)]+)\)', path.read_text(encoding="utf-8")):
            if "://" in link:
                continue
            name, _, anchor = link.partition("#")
            target = (path.parent/name).resolve() if name else path
            self.assertTrue(target.is_file(), (path, link))
            if anchor:
                headings = re.findall(r"^#+ (.+)$", target.read_text(encoding="utf-8"), re.M)
                anchors = {re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-") for title in headings}
                self.assertIn(anchor, anchors, (path, link))

    def test_guide_commands_and_examples(self):
        parser = parser_for_pipeline()
        guide = GUIDE.read_text(encoding="utf-8")
        for line in guide.splitlines():
            if line.startswith("python3 -m shortdrama pipeline "):
                parser.parse_args(line.split()[4:])
        examples = [json.loads(block) for block in re.findall(r"```json\n(.*?)\n```", guide, re.S)]
        bill, cuts = examples
        self.assertEqual(bill["items"][0]["status"], "settled")
        self.assertEqual([cut["source_frames"] for cut in cuts["cuts"]], [[0, 19], [19, 48]])
        canvas = dreamina_canvas.build_parser()
        for command in ("presets", "link", "recreate-inspect", "upload", "create-video"):
            self.assertIn(command, canvas.format_help())
            self.assertIn(command, guide)


def schema(*command):
    raw = subprocess.check_output(command, text=True, timeout=30)
    return json.loads(raw)["data"]


def commands(node, prefix=""):
    for child in node.get("subcommands") or []:
        name = (prefix + " " + child["name"]).strip()
        yield name, child
        yield from commands(child, name)


@unittest.skipUnless(os.getenv("SHORTDRAMA_CHECK_CLI") == "1", "opt in to installed CLI schema checks")
class InstalledContracts(unittest.TestCase):
    def test_full_canvas(self):
        binary = media.ROOT / ".tools/bin/dreamina-canvas"
        tree = dict(commands(schema(str(binary), "schema", "--format", "json")))
        required = {
            "node create video": ("project-id mode ref duration model ratio resolution style palette-id palette-preset camera-motion", "node"),
            "node show": ("project-id node-id", "nodes"),
            "node quote": ("node-id", "items totalMaxCredits confirmable draftVersion"),
            "node confirm": ("credit-ceiling", "creditCeiling creditConfirmationToken"),
            "node run": ("node-id submit-id credit-token wait timeout", "items"),
            "operation status": ("project-id", "operationRef state resources"),
            "resource upload": ("file resource-id as-node", "nodeId resourceId savedDraftVersion"),
            "resource download": ("output url-only", "path size sha256 resourceId downloadUrl"),
            "resource get": ("resource-id", "creditsAmount resourceId status"),
            "node recreate video inspect": ("node-id model", "items"),
            "preset ls": ("refresh", "items palettes"),
            "model ls": ("type refresh", "items"),
        }
        for name, (flags, fields) in required.items():
            with self.subTest(command=name):
                node = tree[name]
                self.assertLessEqual(set(flags.split()), {f["name"] for f in node["flags"]})
                self.assertLessEqual(set(fields.split()), {f["name"] for f in node["successData"]["fields"]})

    def test_novel_canvas(self):
        for name, flags in {
            "node batch": "project-id team-id input-file",
            "node list": "project-id team-id config cursor key type limit",
            "node run": "project-id team-id node-id",
            "node result": "project-id team-id node-id out",
            "model describe": "team-id",
            "credit estimate": "project-id team-id node-id",
            "credit runs": "team-id scope from to limit cursor",
            "query-result": "thread-id run-id no-canvas team-id",
        }.items():
            with self.subTest(command=name):
                data = schema("jimeng-novel", "schema", "get", "--command", name, "--full", "-j")
                self.assertEqual(data["command"], name)
                self.assertLessEqual(set(flags.split()), {f["name"] for f in data["flags"]})
