"""The M3 overlay delivers the current activity middleware to the reviewed image."""

import hashlib
import json
from pathlib import Path
import runpy
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
WORKSPACE = runpy.run_path(str(ROOT / "ops/openscience-m3-dev/workspace.py"))
INSTALL_PATCH = ROOT / "ops/openscience-per-user-dev/install_patch.mjs"
NODE = shutil.which("node")

# A server source with the anchors the November patches use, valid JavaScript throughout.
SERVER = """import { Session } from "../session"
const App = () => ({ fetch: null })
export const listener = {
      fetch: App().fetch,
}
export const app = ({ use() { return this } })
        .use(devBoundary)
"""
PROMPT = """export async function prompt(input) {
    await Session.touch(input.sessionID)

    // this is backwards
    const mcp = await MCP.tools(input.session.id)
    for (const [key, item] of Object.entries(mcp)) {
        await ctx.ask({
          permission: "mcp",
          metadata: {},
        })
    }
}
"""


class MessageTitleOverlayTest(unittest.TestCase):
    def test_only_the_title_generation_is_shared_and_its_template_is_preserved(self):
        before = """    await Session.updateMessage(userMsg)
    if (textPart && !userMsg.summary?.title) {
"""
        task = '''      const agent = await Agent.get("title")
      if (!agent) return
      const stream = await LLM.stream({
        messages: [{role:"user",content:`
            ${textPart.text}
        `}]
      })
'''
        after = """      userMsg.summary.title = result
      await Session.updateMessage(userMsg)
    }
"""
        original = before + task + '''      const result = await stream.text
      log.info("title", { title: result })
''' + after
        wire = WORKSPACE["wire_message_title"]
        source = wire(original)
        self.assertIn(before + '      const result = await messageTitle(userMsg.sessionID, userMsg.id, async () => {\n' + task, source)
        self.assertTrue(source.endswith(after))
        self.assertNotIn('log.info("title"', source)
        for invalid in (original.replace("stream.text", "stream.other"), original + original, source):
            with self.assertRaises(ValueError):
                wire(invalid)


def reviewed_server():
    """The server as the image build's install_patch.mjs wires it (run by Node)."""
    source = INSTALL_PATCH.read_text()
    start = source.index("function replaceOnce(")
    end = source.index("\nconst transpiler")
    script = source[start:end] + "\nprocess.stdout.write(installInstanceBoundary(require('fs').readFileSync(0, 'utf8')))\n"
    return subprocess.run([NODE, "-e", script], input=SERVER, capture_output=True, text=True, check=True).stdout


def parses(source):
    with TemporaryDirectory() as tmp:
        module = Path(tmp) / "server.mjs"
        module.write_text(source)
        return subprocess.run([NODE, "--check", str(module)], capture_output=True, text=True)


@unittest.skipUnless(NODE, "Node.js runs the image build's install patch")
class ActivityOverlayTest(unittest.TestCase):
    def test_the_overlay_rewires_exactly_what_the_image_build_installs(self):
        server = reviewed_server()
        self.assertEqual(server.count(WORKSPACE["ACTIVITY_WIRING"][0]), 1)
        rewired = WORKSPACE["wire_activity"](server)
        for old, new in (WORKSPACE["ACTIVITY_IMPORT"], WORKSPACE["ACTIVITY_WIRING"]):
            self.assertNotIn(old, rewired)
            self.assertEqual(rewired.count(new), 1)
        self.assertNotIn("./nexpoly-m1-activity.mjs", rewired)
        result = parses(rewired)
        self.assertEqual(result.returncode, 0, result.stderr)
        # A server that is already rewired, or wired differently, is refused.
        for changed in (rewired, server.replace("GlobalBus.on(", "GlobalBus.once(")):
            with self.assertRaisesRegex(ValueError, "anchor"):
                WORKSPACE["wire_activity"](changed)

    def test_prepare_overlays_the_current_middleware_on_the_reviewed_image(self):
        server = reviewed_server()
        files = {"/app/backend/cli/src/session/prompt.ts": PROMPT, "/app/backend/cli/src/server/server.ts": server}
        sources = {"prompt": ("session/prompt.ts", hashlib.sha256(PROMPT.encode()).hexdigest()),
                   "server": ("server/server.ts", hashlib.sha256(server.encode()).hexdigest())}

        def run(args, check=False, stdout=None):
            if args[:2] == ["docker", "cp"]:
                Path(args[3]).write_text(files[args[2].split(":", 1)[1]])
            return SimpleNamespace(returncode=0)

        docker = SimpleNamespace(run=run, check_output=lambda args, text=False: "container\n",
                                 DEVNULL=subprocess.DEVNULL)
        prepare = WORKSPACE["prepare"]
        with TemporaryDirectory() as tmp:
            registry, code = Path(tmp) / "registry", Path(tmp) / "code"
            registry.mkdir()
            (registry / "registry.json").write_text(json.dumps({"image": WORKSPACE["IMAGE"]}))
            (registry / "config.json").write_text(json.dumps({"permission": {}}))
            with patch.dict(prepare.__globals__, {"subprocess": docker, "SOURCES": sources}):
                prepare(code, registry)
            self.assertEqual((code / "activity.mjs").read_bytes(), WORKSPACE["ACTIVITY"].read_bytes())
            overlaid = (code / "server.ts").read_text()
            self.assertIn('from "/m3-code/activity.mjs"', overlaid)
            self.assertIn(".use(withToolTurn)", overlaid)
            self.assertEqual(overlaid.count(WORKSPACE["ACTIVITY_WIRING"][1]), 1)
            result = parses(overlaid)
            self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
