"""Bind private M4 service requests to the selected candidate's browser handoff and workspace generation."""

import hashlib
import hmac
import os
from pathlib import Path
import re
import time
from uuid import UUID

from fastapi import HTTPException, Request

PREFIX = "/internal/openscience/m4/"


def install(app, auth, agent_origin, parent_origin, inspect_handoff, *, environment, workspaces, model_key=None):
    from app.auth.openscience_m4_model import install_model

    if (model_key is not None) != (environment == "dev-9001"):
        raise ValueError("Unexpected model-only authority")
    if model_key is not None:
        keys = {"model": model_key}
    else:
        keys = {
            service: Path(os.environ["M4_" + service.upper() + "_KEY_FILE"]).read_bytes().strip()
            for service in ("model", "knowledge")
        }
    if min(map(len, keys.values())) < 32 or len(keys) != len(set(keys.values())):
        raise ValueError("Distinct M4 service identities required")
    generations = Path("/m3generations")

    def principal(request: Request):
        path = request.url.path.removeprefix(PREFIX)
        service, _, operation = path.partition("/")
        headers = request.headers

        def single(key):
            values = headers.getlist(key)
            return values[0] if len(values) == 1 else ""

        if (
            service not in keys
            or not hmac.compare_digest(single("authorization").encode(), b"Bearer " + keys[service])
            or "cookie" in headers
            or "origin" in headers
        ):
            raise HTTPException(403, "Private service identity required")
        token = single("x-m4-handoff")
        if not re.fullmatch(r"[a-zA-Z0-9_-]{43}", token):
            raise HTTPException(401, "Active workspace login required")
        with auth.connection() as conn:
            row = conn.execute(
                """SELECT * FROM openscience_m2.handoffs WHERE agent_hash=%s AND environment=%s
                   AND agent_origin=%s AND parent_origin=%s AND redeemed_at IS NOT NULL""",
                (hashlib.sha256(token.encode()).digest(), environment, agent_origin, parent_origin),
            ).fetchone()
            grant = inspect_handoff(conn, row)
            active = conn.execute(
                "SELECT 1 FROM openscience_m2.handoffs WHERE handoff_id=%s AND revoked_at IS NULL",
                (row["handoff_id"],),
            ).fetchone()
        owner = grant["workspace_user_id"]
        if not active or grant["valid_until"] <= time.time() or owner not in workspaces:
            raise HTTPException(401, "Workspace login expired")
        if environment == "dev-9001":
            from .openscience_dev9001 import generation
            current = generation(owner) or ""
        else:
            try:
                current = (generations / owner).read_text().strip()
            except OSError:
                current = ""
        if not re.fullmatch(r"[0-9a-f]{64}", current) or not hmac.compare_digest(
            current.encode(), single("x-m4-generation").encode()
        ):
            raise HTTPException(401, "Workspace generation expired")
        if service == "model" and operation != "usage":
            session, turn = single("x-m4-session"), single("x-m4-turn")
            deadline = single("x-m4-turn-expires-ms")
            if not re.fullmatch(r"[1-9][0-9]{0,15}", deadline) or int(deadline) > 2**53 - 1:
                raise HTTPException(403, "Model turn deadline required")
            try:
                request_id = str(UUID(single("x-m4-request")))
            except ValueError:
                raise HTTPException(403, "Model request ID required") from None
            if not re.fullmatch(r"ses_[a-zA-Z0-9_-]{1,120}", session) or not re.fullmatch(
                r"msg_[a-zA-Z0-9_-]{1,120}", turn
            ):
                raise HTTPException(403, "Model turn required")
            return {
                **grant,
                "scope": "model.invoke",
                "workspace_session": session,
                # The generation verifier is an internal authorization header. Expose only its fingerprint.
                "workspace_generation_fingerprint": hashlib.sha256(current.encode("ascii")).hexdigest(),
                "turn_id": turn,
                "turn_expires_ms": int(deadline),
                "request_id": request_id,
            }
        scope = (
            "model.usage"
            if service == "model"
            else ("knowledge.mcp" if operation == "mcp" else "knowledge.web")
        )
        return {**grant, "scope": scope}

    app.state.openscience_m4 = True
    if "knowledge" in keys:
        from app.auth.openscience_m4_knowledge import install_knowledge
        install_knowledge(app, principal, environment=environment)
    install_model(app, principal, request_key=keys["model"], environment=environment)
