#!/usr/bin/env python3
"""Run the three offline Nginx syntax checks with OpenSSL and a cached local image.

    python3 -B ops/openscience-per-user-dev/dev9001/check_edge_nginx.py [--monitoring]
"""
import argparse
import os
from pathlib import Path
import subprocess
import tempfile

from edge import LEGACY_HOST, VARIANTS, render

IMAGE = "nginx@sha256:65645c7bb6a0661892a8b03b89d0743208a18dd2f3f17a54ef4b76fb8e2f2a10"


def check(monitoring: bool, *, http_dev=False) -> None:
    # Always use the local engine, even in a shell configured for a remote host.
    env = {k: v for k, v in os.environ.items() if not k.startswith("DOCKER_")}
    with tempfile.TemporaryDirectory(dir="/tmp") as tmp:
        root = Path(tmp)
        if http_dev:
            pair = ("http://" + LEGACY_HOST,)*2
        else:
            pair = ("https://app.dev.test:9001", "https://agent.dev.test:9001")
            tls = root / "tls"
            tls.mkdir()
            subprocess.run([
                "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1",
                "-subj", "/CN=app.dev.test", "-addext", "subjectAltName=DNS:app.dev.test,DNS:agent.dev.test",
                "-keyout", tls / "key.pem", "-out", tls / "fullchain.pem",
            ], check=True, stderr=subprocess.PIPE)
        for variant in VARIANTS:
            print(f"nginx -t ({variant})", flush=True)
            config = render(*pair, variant, monitoring=monitoring, http_dev=http_dev)
            (root / "nginx.conf").write_text(config, encoding="utf-8")
            subprocess.run([
                "docker", "--host", "unix:///var/run/docker.sock", "run", "--rm", "--pull=never",
                "--network", "none", "--read-only", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--user", f"{os.getuid()}:{os.getgid()}", "--tmpfs", "/tmp",
                "--mount", f"type=bind,src={root},dst=/run/dev9001,readonly",
                "--entrypoint", "nginx", IMAGE, "-e", "/dev/stderr", "-t", "-c", "/run/dev9001/nginx.conf",
            ], env=env, check=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--monitoring", action="store_true", help="Also include the read-only monitoring route")
    parser.add_argument("--http-dev", action="store_true")
    args = parser.parse_args()
    check(args.monitoring, http_dev=args.http_dev)
