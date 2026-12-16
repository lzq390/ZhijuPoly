"""Compare the two native readers on the same 20 read-only NFS histories between load tests."""

import argparse
from contextlib import ExitStack
import hashlib
import json
import math
from pathlib import Path
import runpy
import signal
import subprocess
import sys
import tempfile


def close_worker(worker):
    try:
        worker.communicate(timeout=5)
    except subprocess.TimeoutExpired:
        worker.kill()
        worker.communicate()
        raise RuntimeError("A native list worker did not exit")
    if worker.returncode:
        raise RuntimeError("A native list worker failed")


def summarize(waves):
    summary = {}
    for mode in ("original", "candidate"):
        ms = sorted(row["ms"] for wave in waves if wave["mode"] == mode for row in wave["rows"])
        summary[mode] = {"n": len(ms), "p50": ms[math.ceil(len(ms) * .50) - 1],
                         "p95": ms[math.ceil(len(ms) * .95) - 1], "max": ms[-1]}
    return summary


def collect(roster):
    with ExitStack() as stack:
        workers = {}
        for role, uid in roster.items():
            worker = subprocess.Popen(
                ["bun", "/worker.ts", role], user=uid, group=uid, extra_groups=[],
                stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1,
            )
            # Prevent an earlier failure from blocking on another worker's open input.
            stack.callback(close_worker, worker)
            workers[role] = worker
        for role, worker in workers.items():
            if worker.stdout.readline().strip() != "ready":
                raise RuntimeError("Reader initialization failed for " + role)
        waves = []
        expected = None
        for mode in ("original", "candidate", "candidate", "original", "original", "candidate"):
            for worker in workers.values():
                print(mode, file=worker.stdin, flush=True)
            rows = [json.loads(worker.stdout.readline()) for worker in workers.values()]
            identities = {r["account"]: (r["count"], r["digest"]) for r in rows}
            if set(identities) != set(roster) or (expected is not None and identities != expected):
                raise RuntimeError("The ordered responses differed or the fixed histories changed")
            expected = identities
            waves.append({"mode": mode, "rows": rows})
    return {"project_selection": "most session directories per account, stable project-name tie break",
            "records": sum(count for count, _ in expected.values()), "summary": summarize(waves),
            "after_first_pair": summarize(waves[2:]), "waves": waves}


def benchmark(registry_path, regression):
    script = Path(__file__).resolve()
    root = script.parents[2]
    reg = json.loads(registry_path.read_text())
    image = reg["image"]
    overlay = runpy.run_path(str(root / "ops/openscience-m3-dev/workspace.py"))
    overlay["reviewed_image"](image)
    base = ["docker", "run", "--rm", "--pull=never", "--read-only", "--network", "none",
            "--cap-drop", "ALL", "--pids-limit", "512", "--memory", "3g", "--tmpfs", "/tmp:mode=1777"]
    with tempfile.TemporaryDirectory() as tmp:
        source = Path(tmp) / "candidate-records.ts"
        native_path, digest = overlay["SESSION_LIST_SOURCES"]["records"]
        native_src = "/app/backend/cli/src/" + native_path
        original = subprocess.check_output([*base, "--entrypoint", "cat", image, native_src])
        if hashlib.sha256(original).hexdigest() != digest:
            raise ValueError("Immutable records source differs")
        source.write_text(overlay["wire_session_list"]("records", original.decode()))
        source.chmod(0o644)
        base += ["-v", f"{source}:/app/backend/cli/src/storage/candidate-records.ts:ro"]
        if regression:
            test = root / "scripts/tests/openscience_fresh_session_list.ts"
            subprocess.run([*base, "-v", f"{test}:/test.ts:ro", "--entrypoint", "bun", image, "/test.ts"], check=True)
            return
        get_mount = runpy.run_path(str(root / "ops/openscience-per-user-dev/quota_nfs.py"))["namespace_path"]
        roster = {}
        base += ["--user", "0:0", "--cap-add", "SETUID", "--cap-add", "SETGID",
                 "-v", f"{script}:/driver.py:ro", "-v", f"{script.with_suffix('.ts')}:/worker.ts:ro"]
        for role in "abcdefghijklmnopqrst":
            owner = reg["candidate_owners"][role]
            ep = reg["nfs_endpoints"]["deploy-m6/" + owner["user_id"]]
            workspace = get_mount(ep)
            if ep["slot"] != "src-" + role or not workspace.is_mount():
                raise ValueError("Expected a mounted, dedicated client for account " + role)
            base += ["--mount", f"type=bind,src={workspace},dst=/work/{role},readonly"]
            roster[role] = owner["uid"]
        if len(set(roster.values())) != len(roster):
            raise ValueError("The native UIDs must be distinct")
        subprocess.run([*base, "--entrypoint", "python3", image, "-IB", "/driver.py",
                        "--workers", json.dumps(roster)], check=True, timeout=300)


if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--workers":
        # Exiting this in-container supervisor also removes all blocked workers with the ephemeral container.
        signal.alarm(240)
        print(json.dumps(collect(json.loads(sys.argv[2]))))
    else:
        parser = argparse.ArgumentParser(description=__doc__)
        parser.add_argument("--registry", type=Path, required=True, help="Path to the prepared station's registry.json")
        parser.add_argument("--regression", action="store_true", help="Run isolated native compatibility tests on tmpfs")
        args = parser.parse_args()
        benchmark(args.registry, args.regression)
