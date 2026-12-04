"""The per-user development image build stages exactly the reviewed inputs."""

import hashlib
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

HERE = Path(__file__).resolve().parents[2] / "ops" / "openscience-per-user-dev"
spec = spec_from_file_location("openscience_per_user_build_image", HERE / "build_image.py")
build = module_from_spec(spec)
spec.loader.exec_module(build)


class PrepareContextTest(unittest.TestCase):
    def test_context_holds_the_reviewed_adapters_and_local_template_files(self):
        with TemporaryDirectory() as tmp:
            context = Path(tmp) / "context"
            build.prepare_context(context)
            for name, digest in build.ADAPTER_DIGESTS.items():
                self.assertEqual(hashlib.sha256((context / name).read_bytes()).hexdigest(), digest, name)
            for name in ("Dockerfile", "install_patch.mjs", "instance-auth.mjs", "activity.mjs",
                         "patch_activity_instance.mjs"):
                self.assertEqual((context / name).read_bytes(), (HERE / name).read_bytes(), name)

    def test_only_the_known_shared_bridge_revision_is_restored(self):
        shared = (build.SHARED_ADAPTERS / build.BRIDGE).read_bytes()
        self.assertEqual(hashlib.sha256(shared).hexdigest(), build.SHARED_BRIDGE_DIGEST)
        restored = build.reviewed_adapter(build.BRIDGE, shared)
        self.assertNotIn(b"export function draftEvidence(", restored)
        for changed in (shared + b"\n", shared.replace(b"export function matchingReceipt(", b"function matchingReceipt(")):
            with self.assertRaisesRegex(ValueError, "changed since review"):
                build.reviewed_adapter(build.BRIDGE, changed)
        with self.assertRaisesRegex(ValueError, "changed since review"):
            build.reviewed_adapter("patch.mjs", b"// edited\n")


if __name__ == "__main__":
    unittest.main()
