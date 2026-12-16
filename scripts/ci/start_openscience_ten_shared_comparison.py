"""Run a disposable shared-mode OpenScience twin alongside the ten- or twenty-user test site.

Chromium maps both test hostnames to 127.0.0.2 for this arm. Authentication goes
to the enrolled site's own API. OpenScience uses only the two supplied local
release images, a private container network and an empty temporary data root.
"""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import tempfile
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[2]
PROFILES = json.loads((ROOT / "backend/app/auth/openscience_candidates.json").read_text())["deploy-m6"]
SHARED_IP = "127.0.0.2"


def docker(*args):
    return subprocess.check_output(["docker", *args], text=True).strip()


def process(stack, work, name, args, **kwargs):
    log = stack.enter_context((work / (name + ".log")).open("w"))
    child = subprocess.Popen(args, stdout=log, stderr=log, **kwargs)

    def stop():
        child.terminate()
        child.wait(timeout=15)

    stack.callback(stop)
    return child


def wait_for_shared_site(state, work):
    # Check the public routes from the same pinned Chromium origins as the timed
    # trial. A Vite index response can precede dependency optimization and hydration.
    probe = """
import { readFile } from "node:fs/promises";
import { setTimeout as sleep } from "node:timers/promises";
import { developmentBrowser } from "./scripts/ci/openscience_dev_browser.mjs";

const state = process.argv[2], station = JSON.parse(await readFile(state + "/running.json"));
const suite = await developmentBrowser(state, station, [], {loopbackIp:"127.0.0.2", nativeCache:true});
try {
  const context = await suite.device();
  const portal = await context.newPage(), workspace = await context.newPage();
  const deadline = Date.now() + 90000;
  for (;;) {
    try {
      await portal.goto(station.parent + "/research-tools", {waitUntil:"domcontentloaded", timeout:5000});
      await portal.locator(".np-sidebar-desktop").getByRole("button",
        {name:"游客账号菜单", exact:true}).waitFor({state:"visible", timeout:5000});
      await workspace.goto(station.agent, {waitUntil:"domcontentloaded", timeout:5000});
      await workspace.locator('script[src*="index-production"]').first().waitFor({state:"attached",timeout:5000});
      await workspace.evaluate(async () => {
        async function read(path) {
          const response = await fetch("/openscience-api/" + path,
            {cache:"no-store", redirect:"error", signal:AbortSignal.timeout(5000)});
          if (!response.ok) throw Error(path + " HTTP " + response.status);
          return response.json();
        }
        const [health, sessions] = await Promise.all([
          read("global/health"), read("session?directory=%2Fopenscience%2Ffiles%2Fgeneral")]);
        if (health?.healthy !== true || !Array.isArray(sessions)) throw Error("Invalid workspace response");
      });
      break;
    } catch (error) {
      if (Date.now() >= deadline) throw error;
      await sleep(400);
    }
  }
} finally { await suite.browser.close(); }
"""
    with (work / "shared-readiness.log").open("w") as log:
        subprocess.run(["node", "--input-type=module", "-", str(state)], cwd=ROOT, input=probe, text=True,
                       stdout=log, stderr=log, timeout=125, check=True)


def serve(args):
    state = args.state.resolve(strict=True)
    live = json.loads((state / "running.json").read_text())
    flags = [flag for flag in ("capacity_ten", "capacity_twenty") if live.get(flag)]
    if len(flags) != 1 or any(live[k] != PROFILES[flags[0]][k] for k in ("parent", "agent")):
        raise ValueError("Expected an isolated ten- or twenty-user station")
    profile = PROFILES[flags[0]]
    parent, agent = map(urlsplit, (live["parent"], live["agent"]))
    for endpoint in (parent, agent):
        with socket.socket() as s:
            s.bind((SHARED_IP, endpoint.port))

    ui_image, backend_image = [docker("image", "inspect", "--format", "{{.Id}}", ref)
                               for ref in (args.ui_image, args.backend_image)]
    name = "np-interactive-" + uuid4().hex[:12]
    args.output.mkdir(mode=0o700, parents=False)
    with ExitStack() as stack:
        work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=args.output)))
        net = docker("network", "create", "--internal", name)
        stack.callback(docker, "network", "rm", net)
        runtime = ["--pull=never", "--network", name, "--label", "org.nexpoly.interactive=" + name,
                   "--security-opt=no-new-privileges", "--cap-drop=ALL"]
        # The shared release has a configured default model. Match its onboarding
        # state without copying its keys or letting the benchmark submit inference.
        model_config = work / "shared-model.json"
        model_config.write_text(json.dumps({
            "model": "benchmark/local", "small_model": "benchmark/local",
            "enabled_providers": ["benchmark"],
            "provider": {"benchmark": {"npm": "@ai-sdk/openai-compatible", "name": "Benchmark",
                                       "options": {"baseURL": "http://127.0.0.1:1/v1", "apiKey": "offline"},
                                       "models": {"local": {"name": "Benchmark"}}}},
        }))
        model_config.chmod(0o444)
        backend = docker("run", "-d", *runtime, "--name", name + "-backend", "--network-alias", "openscience-backend",
                         "--cpus", "4", "--memory", "8g", "--user", "10001:1001",
                         # Release logs share this disposable filesystem with benchmark sessions.
                         "--tmpfs", "/openscience:uid=10001,gid=1001,mode=0700,size=2g",
                         "-e", "HOME=/openscience", "-e", "XDG_DATA_HOME=/openscience/files/.runtime/data",
                         "-e", "XDG_CONFIG_HOME=/openscience/config", "-e", "XDG_CACHE_HOME=/openscience/cache",
                         "-e", "XDG_STATE_HOME=/openscience/state", "-e", "OPENSCIENCE_RECORDS_ROOT=/openscience/records",
                         "--mount", f"type=bind,src={model_config},dst=/run/benchmark.json,readonly",
                         "-e", "OPENSCIENCE_CONFIG=/run/benchmark.json",
                         "-e", "OPENSCIENCE_FILES_ROOT=/openscience/files", "-e", "OPENSCIENCE_DISABLE_AUTOUPDATE=1",
                         backend_image, "bun", "--conditions=browser", "/app/backend/cli/src/index.ts", "serve",
                         "--hostname", "0.0.0.0", "--port", "4096", "--cors", live["agent"], "--project-root",
                         "/openscience/files/projects", "--general-workspace", "/openscience/files/general")
        stack.callback(docker, "rm", "-f", backend)
        ui = docker("run", "-d", *runtime, "--name", name + "-ui", "--user", "101:101",
                    "--entrypoint", "nginx", ui_image, "-g", "daemon off;")
        stack.callback(docker, "rm", "-f", ui)
        ui_ip = docker("inspect", "--format", "{{range .NetworkSettings.Networks}}{{.IPAddress}}{{end}}", ui)
        with socket.socket() as listener:
            listener.bind((SHARED_IP, 0))
            vite_port = listener.getsockname()[1]
        frontend = ROOT / "frontend"
        env = dict(os.environ, OPENSCIENCE_M6_LOCAL_FONTS="1", OPENSCIENCE_M2_VITE_CACHE=str(work / "vite"),
                   VITE_OPENSCIENCE_PER_USER="false", VITE_AGENT_WORKSPACE_URL=live["agent"] + "/",
                   VITE_API_BASE_URL="/api/v1", VITE_SERVER_MONITORING_ENABLED="false",
                   DEV_PROXY_TARGET=f"http://127.0.0.1:{profile['authority_port']}")
        vite = None
        if args.portal_dir:
            dist = args.portal_dir.resolve(strict=True)
            if not (dist / "index.html").is_file() or any(c in str(dist) for c in '\n"$;'):
                raise ValueError("Expected a compiled shared-mode portal directory")
            frontend_route = f'root "{dist}"; location / {{ try_files $uri $uri/ /index.html; }}'
        else:
            vite = process(stack, args.output, "shared-portal", ["node", str(frontend / "node_modules/vite/bin/vite.js"),
                           "--host", SHARED_IP, "--port", str(vite_port), "--strictPort", "--mode", "m2"], cwd=frontend, env=env)
            frontend_route = f"location / {{ proxy_pass http://{SHARED_IP}:{vite_port}; proxy_set_header Host 127.0.0.1; }}"
        general_api = (f"http://unix:{Path(live['platform_dir']) / 'ipc/server.sock'}:"
                       if args.portal_dir and live.get("platform_dir") else f"http://127.0.0.1:{profile['authority_port']}")
        trusted = '["http://114.214.255.154:9000","http://114.214.255.154:9001"].includes(trustedParent)'
        localized = json.dumps([live["parent"]]) + ".includes(trustedParent)"
        cert, key = (("portal-chain.pem", "portal-server.key") if live.get("platform_server_tls")
                     else ("tls.crt", "tls.key"))
        headers = f'ssl_certificate "{state}/{cert}"; ssl_certificate_key "{state}/{key}";'
        config = work / "nginx.conf"
        config.write_text(f"""daemon off;
pid "{work}/nginx.pid"; error_log stderr warn;
events {{ worker_connections 1024; }}
http {{
    include /etc/nginx/mime.types; types {{ application/javascript mjs; }}
    gzip on; gzip_types application/javascript application/json text/css;
    access_log off;
    client_body_temp_path "{work}/body"; proxy_temp_path "{work}/proxy";
    fastcgi_temp_path "{work}/fastcgi"; uwsgi_temp_path "{work}/uwsgi"; scgi_temp_path "{work}/scgi";
    server {{
        listen {SHARED_IP}:{parent.port} ssl; {headers}
        location ^~ /api/v1/auth/ {{ proxy_pass http://127.0.0.1:{profile['authority_port']}; proxy_set_header Host $http_host; }}
        location /api/ {{ proxy_pass {general_api}; proxy_set_header Host $http_host; }}
        location /internal/ {{ return 404; }}
        {frontend_route}
    }}
    server {{
        listen {SHARED_IP}:{agent.port} ssl; {headers}
        location / {{
            proxy_pass http://{ui_ip}:4454; proxy_http_version 1.1; proxy_buffering off;
            proxy_set_header Accept-Encoding ""; proxy_set_header Connection "";
            sub_filter_types application/javascript text/javascript;
            sub_filter '{trusted}' '{localized}';
        }}
    }}
}}""")
        proxy = process(stack, args.output, "shared-proxy", ["nginx", "-p", str(work), "-c", str(config)])
        wait_for_shared_site(state, args.output)
        if proxy.poll() is not None or (vite and vite.poll() is not None):
            raise RuntimeError("Comparison portal or TLS proxy exited during startup")
        # Publish the ready marker atomically: the caller can use it immediately.
        ready = args.output / "images.json"
        pending = ready.with_suffix(".tmp")
        pending.write_text(json.dumps(dict(ui_image=ui_image, backend_image=backend_image)))
        pending.replace(ready)
        while True:
            try:
                proxy.wait(timeout=2)
                raise RuntimeError("Comparison TLS proxy exited")
            except subprocess.TimeoutExpired:
                if vite and vite.poll() is not None:
                    raise RuntimeError("Comparison portal exited")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--portal-dir", type=Path, help="Compiled shared-mode portal for a matched production-build comparison")
    parser.add_argument("--ui-image", required=True)
    parser.add_argument("--backend-image", required=True)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    try:
        serve(parser.parse_args())
    except KeyboardInterrupt:
        pass
