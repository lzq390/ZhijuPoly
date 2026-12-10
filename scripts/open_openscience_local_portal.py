"""Open the station in a dedicated browser profile on the local graphical desktop."""

import argparse
import base64
import hashlib
import json
from pathlib import Path
import os
import shutil
import subprocess
from urllib.parse import urlparse


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--chromium", type=Path, help="Chromium or Chrome executable")
    parser.add_argument("--firefox", type=Path, help="Firefox executable (preferred when installed)")
    parser.add_argument("--prepare-profile", action="store_true", help="Prepare the Firefox profile without opening a window")
    args = parser.parse_args()
    if args.firefox and args.chromium:
        parser.error("Select a single browser")
    state = args.state.resolve(strict=True)
    stack = json.loads((state / "running.json").read_bytes())
    if not stack.get("capacity_twenty") or not stack.get("platform_dir") or stack.get("environment") != "deploy-m6":
        parser.error("Expected the local twenty-owner station")
    profiles = Path(__file__).resolve().parents[1] / "backend/app/auth/openscience_candidates.json"
    expected = json.loads(profiles.read_bytes())["deploy-m6"]["capacity_twenty"]
    if any(stack[key] != expected[key] for key in ("parent", "agent")):
        parser.error("Unexpected portal or workspace origin")
    hosts = [urlparse(stack[key]).hostname for key in ("parent", "agent")]
    firefox = args.firefox or (shutil.which("firefox") if not args.chromium else None)
    if firefox:
        profile = Path.home() / "snap/firefox/common" / ("nexpoly-portal-" + stack["deployment"])
        profile.mkdir(mode=0o700, parents=True, exist_ok=True)
        if profile.is_symlink() or profile.stat().st_uid != os.getuid() or profile.stat().st_mode & 0o077:
            parser.error("Expected a private browser profile")
        certutil = shutil.which("certutil") or str(Path(stack["platform_dir"]) / "browser-tools/usr/bin/certutil")
        if not os.access(certutil, os.X_OK):
            parser.error("Firefox needs NSS certutil to trust this station's TLS certificate")
        if not (profile / "cert9.db").exists():
            subprocess.run([certutil, "-N", "-d", "sql:" + str(profile), "--empty-password"], check=True)
        if not stack.get("platform_server_tls"):
            parser.error("Start the full station with a server certificate before opening it in Firefox")
        nickname = "NexPoly-" + stack["deployment"]
        subprocess.run([certutil, "-A", "-d", "sql:" + str(profile), "-n", nickname,
                        "-t", "C,,", "-i", state / "tls.crt"], check=True)
        (profile / "user.js").write_text(
            'user_pref("network.dns.localDomains", ' + json.dumps(",".join(hosts)) + ');\n'
            'user_pref("network.trr.mode", 5);\nuser_pref("network.proxy.type", 0);\n'
            'user_pref("browser.shell.checkDefaultBrowser", false);\n'
            'user_pref("browser.startup.firstrunSkipsHomepage", true);\n')
        if args.prepare_profile:
            print(profile)
            return
        command = [str(firefox), "--no-remote", "--profile", str(profile)]
        os.execv(str(Path(firefox).absolute()), [*command, stack["parent"]])
    if args.prepare_profile:
        parser.error("--prepare-profile requires Firefox")
    executable = args.chromium or next((p for name in ("google-chrome", "chromium", "chromium-browser")
                                        if (p := shutil.which(name))), None)
    if not executable:
        parser.error("Pass the path to Chromium with --chromium")
    pubkey = subprocess.check_output(["openssl", "x509", "-in", state / ("portal-chain.pem" if stack.get("platform_server_tls") else "tls.crt"), "-noout", "-pubkey"])
    spki = subprocess.check_output(["openssl", "pkey", "-pubin", "-outform", "DER"], input=pubkey)
    pin = base64.b64encode(hashlib.sha256(spki).digest()).decode("ascii")
    profile = state.parent / "local-browser"
    profile.mkdir(mode=0o700, exist_ok=True)
    os.execv(str(Path(executable).resolve()), [str(executable), "--user-data-dir=" + str(profile),
        "--no-first-run", "--no-default-browser-check", "--no-proxy-server",
        "--host-resolver-rules=" + ", ".join(["MAP " + host + " 127.0.0.1" for host in hosts] + ["MAP * ~NOTFOUND"]),
        "--ignore-certificate-errors-spki-list=" + pin, stack["parent"]])


if __name__ == "__main__":
    main()
