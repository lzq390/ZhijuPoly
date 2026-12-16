"""Build the per-user development backend from its pinned local November base."""

import hashlib
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from uuid import uuid4


HERE = Path(__file__).resolve().parent
SHARED_ADAPTERS = HERE.parent / "openscience-mcp-dev"
BASE_TAG = "openscience-backend-poc:53293fc-release-20261119"
BASE_ID = "sha256:a828b3723cdf0ebe067339b88bad1ef9384ad596f50f1d448b7dfa45f28ec853"
TEMPLATE_VERSION = "53293fc-m1-v1"
PURPOSE = "openscience-per-user-development"
ADAPTER_DIGESTS = {
    "patch.mjs": "3fe9223367ac34f0d8b55d40848a6427a7b41358c497df8b5b65b5ecf73d5553",
    "dev-boundary.mjs": "0e0624a7b93666c34584b1f841eb85b29acd0f0a44026437e35f223c34983cfb",
    "capability-form-bridge.mjs": "1a4f06aa1cf13e56f409db4bd9aa11c04cb9f9c6df9f70931e4e8ee8be883889",
    "polytao-form-bridge.mjs": "c249d3ab9d2615d51713fa10ab9a37f4252eda9f1bcbe56088b2a0556c9a7ebe",
    "retrosynthesis-form-bridge.mjs": "1c1a9f626a4dc1b819c29263b7f8b2a26a0134f5c3f823e86e8fa29781965d93",
}
# c1594c6 exported two helpers of the shared confirmation bridge for the M3 draft history
# tests. The image keeps the reviewed November bridge; the M3 overlay adds those exports to
# its own copy. Restore that bridge exactly from this shared revision.
BRIDGE = "capability-form-bridge.mjs"
SHARED_BRIDGE_DIGEST = "84039fc152baf4ca49f88e86e3eab4ff0c5b26b7195b0c599cf07275d28ad88d"
BRIDGE_HELPERS = (b"function draftEvidence(", b"function matchingReceipt(")
# ops/openscience-m3-dev/workspace.py pins this file of the built image.
SERVER = "/app/backend/cli/src/server/server.ts"


def docker_output(*args):
    return subprocess.check_output(["docker", "--context", "default", *args], text=True).strip()


def reviewed_adapter(name, source):
    """The reviewed bytes of a shared adapter, or an error if they cannot be reproduced."""
    if name == BRIDGE and hashlib.sha256(source).hexdigest() == SHARED_BRIDGE_DIGEST:
        for helper in BRIDGE_HELPERS:
            if source.count(b"export " + helper) != 1:
                raise ValueError("Unexpected shared confirmation bridge exports")
            source = source.replace(b"export " + helper, helper)
    if hashlib.sha256(source).hexdigest() != ADAPTER_DIGESTS[name]:
        raise ValueError(f"Shared OpenScience adapter has changed since review: {name}")
    return source


def prepare_context(context):
    context.mkdir()
    for name in ADAPTER_DIGESTS:
        (context / name).write_bytes(reviewed_adapter(name, (SHARED_ADAPTERS / name).read_bytes()))
    for name in ("Dockerfile", "install_patch.mjs", "instance-auth.mjs", "activity.mjs", "patch_activity_instance.mjs"):
        (context / name).write_bytes((HERE / name).read_bytes())


def export_local_base(directory):
    if docker_output("image", "inspect", "--format", "{{.Id}}", BASE_TAG) != BASE_ID:
        raise ValueError("Local OpenScience base does not match the pinned November image")
    # FROM resolves to this local layout even if the registry is unreachable.
    archive = directory / "base.tar"
    layout = directory / "oci"
    layout.mkdir()
    subprocess.run(["docker", "--context", "default", "image", "save", "-o", str(archive), BASE_ID], check=True)
    subprocess.run(["tar", "-xf", str(archive), "-C", str(layout), "index.json", "oci-layout", "blobs"], check=True)
    archive.unlink()
    manifest, = json.loads((layout / "index.json").read_text())["manifests"]
    return f"oci-layout://{layout}@{manifest['digest']}"


def main():
    if not docker_output("context", "inspect", "default", "--format", "{{.Endpoints.docker.Host}}").startswith("unix://"):
        raise ValueError("The development image requires a local Docker Engine")
    tag = f"nexpoly-openscience-per-user-dev:53293fc-{uuid4().hex}"
    with TemporaryDirectory(prefix="nexpoly-openscience-dev-build-") as tmp:
        directory = Path(tmp)
        context = directory / "context"
        prepare_context(context)
        base = export_local_base(directory)
        subprocess.run([
            "docker", "--context", "default", "buildx", "build", "--builder", "default",
            "--pull=false", "--network=none", "--load", "--provenance=false",
            "--build-context", f"reviewed-openscience-base={base}", "--tag", tag, str(context),
        ], check=True)
    image_id, purpose, version, image_base = docker_output(
        "image", "inspect", "--format",
        '{{.Id}} {{index .Config.Labels "org.nexpoly.purpose"}} '
        '{{index .Config.Labels "org.nexpoly.template-version"}} {{index .Config.Labels "org.nexpoly.expected-base-image"}}',
        tag,
    ).split()
    if (purpose, version, image_base) != (PURPOSE, TEMPLATE_VERSION, BASE_ID):
        raise ValueError("Built image labels do not match the M1 development template")
    # The M3 overlay accepts only a reviewed runtime: after review, pin both values in
    # ops/openscience-m3-dev/workspace.py (IMAGE and SOURCES["server"]).
    print(json.dumps({"tag": tag, "image_id": image_id, "base_image_id": BASE_ID, "template_version": TEMPLATE_VERSION,
                      "m3_review": {"image": image_id, "server_sha256": image_file_digest(image_id, SERVER)}}))


def image_file_digest(image, path):
    container = docker_output("create", "--pull=never", "--network", "none", "--entrypoint", "/bin/true", image)
    try:
        with TemporaryDirectory(prefix="nexpoly-openscience-dev-file-") as tmp:
            target = Path(tmp) / "file"
            subprocess.run(["docker", "--context", "default", "cp", f"{container}:{path}", str(target)], check=True)
            return hashlib.sha256(target.read_bytes()).hexdigest()
    finally:
        subprocess.run(["docker", "--context", "default", "rm", container], check=True, stdout=subprocess.DEVNULL)


if __name__ == "__main__":
    main()
