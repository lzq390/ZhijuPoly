"""Private tool/model overlay for the separate dev-9001 runtime and rehearsal."""
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import runpy
import stat


IMAGE = "sha256:91c29f44773ef3e82ba7cdbd1a457cc5c0d7065975d4918ae47e21a3e6332859"
MODEL = "qwen2.5-7b-instruct"
RUNTIME_ROOT = Path("/run/dev9001")
TOOL = "capability_gateway_predict_polymer_properties"
BUILDER = Path(__file__).resolve().parents[1] / "ops/openscience-m3-dev/workspace.py"
FILES = {"prompt.ts", "server.ts", "llm.ts", "provider.ts", "processor.ts", "summary.ts", "config.json",
         "activity.mjs", "instance.mjs", "draft-history.mjs"}


def checked(path, kind, mode):
    st = path.lstat()
    if (st.st_uid != os.getuid() or st.st_mode != kind | mode or path.resolve() != path
            or (kind == stat.S_IFREG and st.st_nlink != 1)):
        raise ValueError("Unexpected private assistant object, ownership or permissions")
    return path


def runtime_enabled():
    value = os.environ.get("NEXPOLY_DEV9001_RUNTIME", "0")
    if value == "0":
        return False
    if value != "1" or any(v and k.startswith(("DEV9001_", "OPENSCIENCE_", "M3_", "M4_", "NEXPOLY_CAPACITY20_"))
                           for k, v in os.environ.items()):
        raise ValueError("Unexpected 9001 supervisor runtime settings")
    return True


def runtime_registration(registry, reader):
    """Called with the registry locked at enrollment and supervisor/manager startup."""
    digest = os.getenv("NEXPOLY_DEV9001_REGISTRY_SHA256", "")
    if (not runtime_enabled() or os.geteuid() == 0 or registry.root != RUNTIME_ROOT / "workspaces"
            or registry.data.get("max_active") != 20 or not re.fullmatch("[a-f0-9]{64}", digest) or reader is None
            or reader(RUNTIME_ROOT / "plan.json", expected_sha256=digest) != registry.data["dev9001"]):
        raise ValueError("Expected the pinned 9001 development roster")
    interfaces = Path("/proc/net/dev").read_text().splitlines()[2:]
    if [line.partition(":")[0].strip() for line in interfaces] != ["lo"]:
        raise ValueError("The 9001 supervisor requires a private offline network namespace")
    return digest


def root(registry):
    data = registry.data
    runtime = runtime_enabled()
    if (data.get("format") != 7 or data.get("image") != IMAGE or not data.get("dev9001")
            or registry.root.name != "workspaces"
            or (registry.root.parent != RUNTIME_ROOT if runtime else registry.root.parent.name != "edge")):
        raise ValueError("Expected the registered development assistant and fixed image")
    checked(registry.root, stat.S_IFDIR, 0o700)
    parent_mode = stat.S_IMODE(registry.root.parent.lstat().st_mode)
    checked(registry.root.parent, stat.S_IFDIR, 0o750 if runtime and parent_mode == 0o750 else 0o700)
    base = checked(registry.root.parent / "assistant", stat.S_IFDIR, 0o700)
    checked(base / "generations", stat.S_IFDIR, 0o755)
    return base


def code_digest(code):
    checked(code, stat.S_IFDIR, 0o755)
    if {f.name for f in code.iterdir()} != FILES:
        raise ValueError("Unexpected development assistant files")
    digest = sha256()
    for name in sorted(FILES):
        path = checked(code / name, stat.S_IFREG, 0o444)
        digest.update(sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def prepare(registry, *, reader=None):
    """Caller holds the exclusive registry lock before any residents are started."""
    base = root(registry)
    runtime = runtime_enabled()
    if runtime:
        digest = runtime_registration(registry, reader)
    if ("dev9001_assistant" in registry.data or any((base / "generations").iterdir())
            or any(row["generation"] for row in registry.data["workspaces"].values())):
        raise ValueError("Assistant requires a new station without any existing grants")
    peers = base / "peers"
    peers.mkdir(mode=0o700, exist_ok=True)
    checked(peers, stat.S_IFDIR, 0o700)
    # The restored station uses the same roster after the first router has closed.
    for role, row in registry.data["candidate_owners"].items():
        if runtime and role == "u":
            continue
        directory = peers / row["workspace"]
        if not directory.exists():
            directory.mkdir(mode=0o700)
            directory.chmod(0o711)
        checked(directory, stat.S_IFDIR, 0o711)
        if any(directory.iterdir()) or len(os.fsencode(directory / "tools.sock")) > 107:
            raise ValueError("Expected an empty short workspace peer directory")
    code = registry.root / "assistant-code"
    builder = runpy.run_path(str(BUILDER))
    builder["prepare"](code, registry.root, m4=True, model_id=MODEL, queued_model=True, dev9001_titles=True)
    # Keep the dedicated Unix relay. Never mount the older model companion.
    (code / "model.py").unlink()
    config = code / "config.json"
    settings = builder["model_settings"](model_id=MODEL, queued_model=True)
    settings.update(default_agent="research", mcp={},
                    permission={"*": "deny", TOOL: "allow", "mcp": {"*": "deny", TOOL: "allow"}})
    config.chmod(0o600)
    config.write_text(json.dumps(settings, sort_keys=True))
    config.chmod(0o444)
    registry.data["dev9001_assistant"] = code_digest(code)
    if runtime:
        registry.data["dev9001_runtime_sha256"] = digest
    registry.save()


def code_path(registry):
    code = registry.root / "assistant-code"
    if registry.data.get("dev9001_assistant") != code_digest(code):
        raise ValueError("Development assistant code or configuration changed")
    return code


def peer(base, workspace, *, listening=False):
    if not re.fullmatch("[0-9a-f]{32}", workspace):
        raise ValueError("Invalid development assistant workspace")
    directory = checked(base / "peers", stat.S_IFDIR, 0o700) / workspace
    checked(directory, stat.S_IFDIR, 0o711)
    if listening:
        checked(directory / "tools.sock", stat.S_IFSOCK, 0o666)
    return directory


def verify_grant(base, user, row, token_sha256):
    marker = checked(base / "generations" / user, stat.S_IFREG, 0o444)
    if (marker.read_bytes() != token_sha256.encode("ascii")
            or row.get("authorization_digest") != token_sha256
            or row.get("authorized_generation") != row["generation"]):
        raise ValueError("Unexpected workspace assistant generation")
