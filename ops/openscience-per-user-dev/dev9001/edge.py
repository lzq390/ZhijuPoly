#!/usr/bin/env python3
"""Render a standalone 9001 development Nginx config to stdout. Never activate it.

Requires the matching portal bundle and dedicated HTTP Unix sockets. The
default TLS mode also requires a two-name certificate. The Vite-only MCP adapter is absent. Enable monitoring only once
its separate service verifies the same platform session.
"""
from __future__ import annotations

import argparse
from pathlib import Path
import sys
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "backend"))
from app.auth.dev9001_origins import validate_origins

VARIANTS = ("closed", "isolated", "rollback")
TICKET = "/api/v1/openscience/workspace-ticket"
LEGACY_HOST = "114.214.255.154:9001"
# Only navigable pages from frontend/src/routing.ts. Never replay a request,
# copy its authority or accept arbitrary query parameters.
BOOKMARKS = (
    "index.html", "research-tools", "help/usage", "overview", "server-monitoring",
    "account/subscription", "account/usage", "structure-workbench", "homopolymer-property-prediction",
    "explorer", "md-simulation", "monomer-md-simulation", "monomer-dft", "monomer-polymerization",
    "monomer-retrosynthesis", "reverse-design", "conditional-generation", "polytao-generation",
    "conditional-generation/polytao", "database-query", "database-filter", "database/property-filter",
    "knowledge", "experiment-workflow-demo", "high-throughput-experiment-optimization",
    "high-throughput-workflow-demo", "lab-data", "lab-data/collect", "lab-data/dashboard",
    "database", "database/process", "database/property", "database/structure-effect", "database/dft",
    "database/formulation",
)
# Exact task links emitted by the old portal. The HTTPS API must still check
# ownership. Free text (including knowledge search terms) stays off Location.
LINK_ID = r"[0-9A-Fa-f]{32}"
LINK_UUID = r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[1-5][0-9A-Fa-f]{3}-[89ABab][0-9A-Fa-f]{3}-[0-9A-Fa-f]{12}"
TASK_LINKS = (
    f"monomer-md-simulation[?]job={LINK_ID}",
    f"(?:monomer-dft|md-simulation)[?]job={LINK_UUID}",
    r"monomer-polymerization[?]mode=(?:single|batch)(?:&job_id=[0-9a-f]{32})?",
    r"monomer-polymerization[?]job_id=[0-9a-f]{32}(?:&mode=(?:single|batch))?",
)


def entry(origin: str) -> str:
    url = urlsplit(origin)
    # Nginx can reselect a server by Host after negotiating TLS using SNI.
    return f"""listen 9001 ssl;
        server_name {url.hostname};
        if ($ssl_server_name != "{url.hostname}") {{ return 421; }}
        if ($http_host != "{url.netloc}") {{ return 421; }}
        location = /internal {{ return 404; }}
        location ^~ /internal/ {{ return 404; }}
        location = /mcp {{ return 404; }}
        location ^~ /mcp/ {{ return 404; }}"""


def render(parent: str, agent: str, variant: str = "closed", *, monitoring: bool = False, http_dev: bool = False) -> str:
    parent, agent = validate_origins(parent, agent, http_dev=http_dev)
    if variant not in VARIANTS:
        raise ValueError("Unknown development portal variant")
    enabled = variant == "isolated"
    frames = f"'self' {agent}" if enabled and not http_dev else "'self'"
    frame_policy = "; frame-ancestors 'none'" if http_dev else ""
    bookmarks = "\n".join(f"        /{path}{suffix} /{path};" for path in BOOKMARKS for suffix in ("", "/"))
    tasks = "\n".join(f'        "~^/{link}$" $request_uri;' for link in TASK_LINKS)
    ticket = f"""
            if ($request_uri != "{TICKET}") {{ return 404; }}
            if ($request_method != POST) {{ return 405; }}
            proxy_pass http://unix:/run/dev9001/authority.sock;
        """ if enabled else " return 404; "
    router = "proxy_pass http://unix:/run/dev9001/router.sock;" if enabled else "return 404;"
    # Monitoring has separate authorization and a separate development socket.
    monitor = """
        location ~ ^/api/v1/server-monitoring/(access|snapshot|history|gpu-tasks)$ {
            if ($request_method != GET) { return 405; }
            proxy_pass http://unix:/run/dev9001/monitoring.sock;
        }""" if monitoring else ""
    tls = "" if http_dev else """    ssl_protocols TLSv1.2 TLSv1.3;
    ssl_certificate /run/dev9001/tls/fullchain.pem;
    ssl_certificate_key /run/dev9001/tls/key.pem;"""
    redirect = "" if http_dev else f"""    map $request_uri $bookmark {{
        default "";
        / /;
{bookmarks}
{tasks}
        "~^/knowledge[?](?:q|term)=[^&]*(?:&term=[^&]*)*$" /knowledge;
    }}
    server {{
        listen 9001 ssl default_server;
        ssl_reject_handshake on;
        # Plain HTTP on the TLS port reaches 497 before normal request routing.
        error_page 497 = @bookmark;
        location @bookmark {{
            add_header Cache-Control no-store always;
            add_header Referrer-Policy no-referrer always;
            if ($scheme != http) {{ return 400; }}
            if ($http_host != "{LEGACY_HOST}") {{ return 400; }}
            if ($request !~ "^(GET|HEAD) /") {{ return 400; }}
            if ($http_content_length !~ "^0?$") {{ return 400; }}
            if ($http_transfer_encoding != "") {{ return 400; }}
            if ($http_authorization != "") {{ return 400; }}
            if ($http_upgrade != "") {{ return 400; }}
            if ($bookmark = "") {{ return 400; }}
            # Explicit empty fragment prevents inheritance from the old URL.
            return 302 "{parent}$bookmark#";
        }}
        return 421;
    }}"""
    assistant = "" if http_dev else f"""    server {{
        {entry(agent)}
        add_header Content-Security-Policy "frame-ancestors {parent}" always;
        location ^~ /api/v1/ {{ return 404; }}
        location / {{ {router} }}
    }}"""
    listener = entry(parent) if not http_dev else f"""listen 9001 default_server;
        server_name 114.214.255.154;
        if ($http_host != "{LEGACY_HOST}") {{ return 421; }}
        if ($request !~ "^[A-Z]+ /") {{ return 400; }}
        if ($http_origin !~ "^({parent.replace('.', '[.]')})?$") {{ return 403; }}
        if ($http_cookie ~* "(^|; *)nexpoly_dev_9001_http=[^;]*;(?:[^;]*;)* *nexpoly_dev_9001_http=") {{ return 400; }}
        location = /internal {{ return 404; }}
        location ^~ /internal/ {{ return 404; }}
        location = /mcp {{ return 404; }}
        location ^~ /mcp/ {{ return 404; }}
        location = /assistant {{ return 404; }}
        location ^~ /assistant/ {{
            if ($request_uri !~ "^/assistant/") {{ return 400; }}
            {router}
        }}"""
    # Keep the original path prefix on the wire to the router so it can
    # reject ambiguous encodings before any URL normalization by Node.
    cookie_map = "" if not http_dev else """
    map $http_cookie $portal_cookie {
        default "";
        "~(?:^|; *)nexpoly_dev_9001_http=([A-Za-z0-9_-]{43})(?:;|$)" "nexpoly_dev_9001_http=$1";
    }
    map $uri $dev_cookie {
        default $portal_cookie;
        ~^/assistant/ $http_cookie;
    }
    proxy_set_header Cookie $dev_cookie;"""
    return f"""worker_processes 1;
pid /tmp/dev9001.pid;
error_log stderr crit;
events {{ worker_connections 2048; }}
http {{
    include /etc/nginx/mime.types;
    default_type application/octet-stream;
    server_tokens off;
    server_names_hash_bucket_size 512;
    access_log off;
    client_body_temp_path /tmp/dev9001-client;
    proxy_temp_path /tmp/dev9001-proxy;
    fastcgi_temp_path /tmp/dev9001-fastcgi;
    uwsgi_temp_path /tmp/dev9001-uwsgi;
    scgi_temp_path /tmp/dev9001-scgi;
{tls}
    client_max_body_size 25m;

    # Preserve original Host (including port), Origin, Cookie, Range and CSRF headers.
    proxy_http_version 1.1;
    proxy_set_header Host $http_host;
    proxy_set_header Connection "";
    proxy_set_header Forwarded "";
    proxy_set_header X-Forwarded-Host $http_host;
    proxy_set_header X-Forwarded-Port 9001;
    proxy_set_header X-Forwarded-Proto {'http' if http_dev else 'https'};{cookie_map}
    proxy_set_header X-Forwarded-For $remote_addr;
    proxy_set_header X-Real-IP $remote_addr;
    proxy_set_header X-Forwarded-Prefix "";
    proxy_set_header X-Original-URL "";
    proxy_set_header X-Rewrite-URL "";
    proxy_set_header X-OpenScience-Delegation "";
    proxy_redirect off;
    proxy_next_upstream off;
    proxy_connect_timeout 15s;
    proxy_read_timeout 3600s;
    proxy_send_timeout 3600s;

    # Keep protected SSE and downloads coupled to the downstream client.
    proxy_buffering off;
    proxy_request_buffering off;
    proxy_max_temp_file_size 0;
    proxy_ignore_headers X-Accel-Buffering X-Accel-Redirect;
    proxy_pass_header X-Accel-Buffering;
    gzip off;

{redirect}
    server {{
        {listener}
        root /srv/dev9001/www/{variant};
        index index.html;
        location = /health {{ proxy_pass http://unix:/run/dev9001/platform.sock; }}
        location = /api {{ return 308 /api/; }}
        location = {TICKET} {{{ticket}}}
        location ^~ /api/v1/openscience/ {{ return 404; }}{monitor}
        location /api/v1/server-monitoring {{ return 404; }}
        location /api/ {{ proxy_pass http://unix:/run/dev9001/platform.sock; }}
        location ^~ /_nexpoly/ {{ return 404; }}
        location ^~ /openscience-api/ {{ return 404; }}
        location ^~ /knowledge-api/ {{ return 404; }}
        location ^~ /assets/ketcher/ {{
            rewrite ^(/assets/ketcher/[^/]+)/retry/[0-9]+/(.*)$ $1/$2 break;
            try_files $uri =404;
            gzip_static on;
            add_header Cache-Control "public, max-age=31536000, immutable";
        }}
        location /assets/ {{
            try_files $uri =404;
            add_header Cache-Control "public, max-age=31536000, immutable";
        }}
        # Different entries can share both a byte count and a packaging timestamp.
        # Only versioned resources may be reused across a release switch.
        location = /index.html {{
            etag off;
            if_modified_since off;
            add_header Cache-Control "no-store" always;
            add_header Content-Security-Policy "frame-src {frames}; form-action {frames}{frame_policy}" always;
        }}
        location / {{
            try_files $uri $uri/ /index.html;
            add_header Cache-Control "no-cache";
            add_header Content-Security-Policy "frame-src {frames}; form-action {frames}{frame_policy}" always;
        }}
    }}
{assistant}
}}
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--http-dev", action="store_true", help="Trusted internal HTTP on the fixed 9001 IP only")
    parser.add_argument("--parent", required=True)
    parser.add_argument("--agent", required=True)
    parser.add_argument("--variant", choices=VARIANTS, default="closed")
    parser.add_argument("--monitoring", action="store_true", help="Enable the dedicated read-only monitoring socket")
    args = parser.parse_args()
    try:
        print(render(args.parent, args.agent, args.variant, monitoring=args.monitoring, http_dev=args.http_dev), end="")
    except ValueError as error:
        parser.error(str(error))
