"""Compare full, authenticated API workloads on one disposable Unix-socket fixture.

Run once per API configuration, reusing the PostgreSQL container and synthetic dataset.
All members, endpoints and business validations come from benchmark_platform_modules.
The fixture is the locally provisioned np-rolepool-* stand with Docker network disabled.
"""

import argparse
import concurrent.futures
import json
import random
import subprocess
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import benchmark_platform_modules as business


def describe(fixture, service):
    cid = (fixture / f"{service}.cid").read_text().strip()
    info = json.loads(subprocess.check_output(["docker", "inspect", cid]))[0]
    config = info["HostConfig"]
    if (info["Config"]["Labels"].get("npexperiment") != fixture.name.lower()
            or config["NetworkMode"] != "none" or not info["State"]["Running"]
            or config["NanoCpus"] != 8_000_000_000):
        raise ValueError(f"Unexpected {service} fixture target or limits")
    pid = info["State"]["Pid"]
    relative = Path(f"/proc/{pid}/cgroup").read_text().strip().split("::")[-1]
    return cid, Path("/sys/fs/cgroup") / relative.lstrip("/"), {
        "image": info["Image"], "memory": config["Memory"], "cpu_set": config["CpusetCpus"],
    }


class Observer:
    def __init__(self, pg, groups):
        self.groups = groups
        self.lock = threading.Lock()
        command = [
            "docker", "exec", "-i", pg, "sh", "-c",
            'PGPASSWORD=$(cat /admin-pw) exec psql -XAtq -h /m2pg -U m2_admin -d nexpoly_m2_dev -v ON_ERROR_STOP=1',
        ]
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                        text=True, bufsize=1)
        self.stop = threading.Event()
        self.samples = []
        self.error = None
        self.thread = threading.Thread(target=self.run, daemon=True)

    def query(self, sql):
        with self.lock:
            self.process.stdin.write(" ".join(sql.splitlines()) + "\n")
            self.process.stdin.flush()
            return json.loads(self.process.stdout.readline())

    def snapshot(self):
        counters = {}
        for name, directory in self.groups.items():
            cpu = dict(line.split() for line in (directory / "cpu.stat").read_text().splitlines())
            counters[name] = {k: int(cpu[k]) for k in ("usage_usec", "nr_throttled", "nr_periods")}
            counters[name]["oom_kill"] = int(dict(line.split() for line in
                                                    (directory / "memory.events").read_text().splitlines())["oom_kill"])
        database = self.query("""SELECT json_build_object('sessions',sessions,'deadlocks',deadlocks,
            'temp_bytes',temp_bytes,'xact_commit',xact_commit,'xact_rollback',xact_rollback)
            FROM pg_stat_database WHERE datname=current_database();""")
        return {"at": time.time(), "cpu": counters, "database": database}

    def run(self):
        try:
            while not self.stop.is_set():
                activity = self.query("""SELECT coalesce(jsonb_agg(a),'[]') FROM (
                    SELECT usename,application_name,count(*) AS sessions,
                    count(*) FILTER (WHERE state='active') AS active,
                    count(*) FILTER (WHERE wait_event_type='Lock') AS lock_wait,
                    count(*) FILTER (WHERE state='idle in transaction') AS idle_tx
                    FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()
                    GROUP BY usename,application_name) a;""")
                self.samples.append({"at": time.time(), "activity": activity})
                self.stop.wait(0.2)
        except Exception as exc:
            self.error = exc

    def close(self):
        self.stop.set()
        self.thread.join()
        self.process.stdin.close()
        self.process.wait(timeout=10)


def measured_matrix(actors, rep):
    width = len(actors)
    plan = [("library_create", ["library_create"] * width),
            ("library_detail", ["library_detail"] * width)]
    reads = business.FIXTURE_READS
    plan.extend(("reads", [reads[(n + phase + rep) % len(reads)] for n in range(width)])
                for phase in range(len(reads)))
    plan.append(("library_delete", ["library_delete"] * width))
    rows = []
    for kind, routes in plan:
        wave = business.wave(actors, routes)
        for row in wave:
            row.update(kind=kind, width=width, rep=rep)
        rows.extend(wave)
    return rows


def paced(actors):
    start = time.monotonic() + 0.2
    period = 3
    reads = business.FIXTURE_READS

    def client(actor):
        rows = []
        for rep in range(len(reads)):
            deadline = start + (actor.index / len(actors) + rep) * period
            time.sleep(max(0, deadline - time.monotonic()))
            row = business.measure(actor, reads[(actor.index + rep) % len(reads)])
            row.update(kind="paced", width=len(actors), rep=rep,
                       scheduled_to_completion_ms=round((time.monotonic() - deadline) * 1000, 2))
            rows.append(row)
        return rows

    with concurrent.futures.ThreadPoolExecutor(len(actors)) as pool:
        return [row for group in pool.map(client, actors) for row in group]


def own_records(actors):
    # Each actor already has one private, unique marker committed by the application.
    checks = []
    for index, actor in enumerate(actors):
        own = actor.record
        try:
            own_response = business.measure(actor, "library_detail")
            actor.record = actors[(index + 1) % len(actors)].record
            other_response = business.measure(actor, "library_detail")
            checks.append({"actor": actor.index, "own_http": own_response["status"],
                           "own_verified": not own_response["error"], "other_http": other_response["status"]})
        finally:
            actor.record = own
    return checks


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--fixture", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    root = args.fixture.resolve(strict=True)
    if not root.name.startswith("np-rolepool-") or args.output.exists():
        parser.error("Expected the disposable role-pool fixture and a fresh output")
    pg, pg_group, pg_meta = describe(root, "pg")
    _, api_group, api_meta = describe(root, "api")
    endpoint = root / "api/server.sock"
    if not endpoint.is_socket():
        parser.error("Test API is offline")
    actors = business.actors_for(SimpleNamespace(station=None, clients=20, socket=endpoint, password_file=root / "user"))
    observer = Observer(pg, {"api": api_group, "pg": pg_group})
    observer.thread.start()
    rows, blocks, isolation = [], [], []

    def phase(kind, width, action):
        before = observer.snapshot()
        wave = action()
        after = observer.snapshot()
        blocks.append({"kind": kind, "width": width, "before": before, "after": after})
        rows.extend(wave)
        return wave

    try:
        fixture_counts = observer.query("""SELECT json_build_object('db',current_database(),
            'members',(SELECT count(*) FROM auth.users WHERE username ~ '^capacity-test-[0-9]{2}$'),
            'knowledge',(SELECT count(*) FROM knowledge.documents),'records',(SELECT count(*) FROM structure_library.records));""")
        if fixture_counts != {"db": "nexpoly_m2_dev", "members": 50, "knowledge": 2000, "records": 0}:
            raise ValueError("Fixture data differs from the baseline")
        login = phase("login", 20, lambda: business.wave(actors, ["login"] * 20))
        if any(r["error"] for r in login):
            raise RuntimeError("Incomplete login wave")
        order = [(1, [idx], idx) for idx in range(20)] + [(20, list(range(20)), rep) for rep in range(3)]
        random.Random(209).shuffle(order)
        for width, indices, rep in order:
            group = [actors[i] for i in indices]
            phase("matrix", width, lambda: measured_matrix(group, rep))
        prep = business.wave(actors, ["library_create"] * 20)
        if any(r["error"] for r in prep):
            raise RuntimeError("Paced fixture failed to create private records")
        isolation = own_records(actors)
        phase("paced", 20, lambda: paced(actors))
        if any(r["error"] for r in business.wave(actors, ["library_delete"] * 20)):
            raise RuntimeError("Paced fixture failed to delete private records")
    finally:
        logout = business.wave(actors, ["logout"] * 20)
        observer.close()
        args.output.write_text(json.dumps({"fixture": {"api": api_meta, "pg": pg_meta},
            "rows": rows, "blocks": blocks, "activity": observer.samples, "owner_checks": isolation,
            "logout": business.summary(logout)["all"]}, separators=(",", ":")) + "\n")
    if observer.error:
        raise observer.error
    if any(r["error"] for r in rows) or len(isolation) != 20 or any(
        not r["own_verified"] or r["other_http"] != 404 for r in isolation
    ) or any(r["error"] for r in logout):
        raise SystemExit("One or more business or isolation checks failed; see raw evidence")


if __name__ == "__main__":
    main()
