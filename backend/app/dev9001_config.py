"""Fail-closed settings for the single-process, two-socket development server."""
from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from uuid import UUID

from psycopg.conninfo import conninfo_to_dict

from app.auth.dev9001_origins import HTTP_COOKIE, HTTP_SWITCH, http_enabled, validate_origins

assembling = ContextVar("dev9001_assembling", default=False)
ROOT = Path("/run/dev9001")
ROLES = "abcdefghijklmnopqrstu"
POOL_LIMITS = {"auth": 8, "app": 24, "service": 8}
# Lab uses a separate login. Reserve its connections inside the app budget.
LAB_POOL_SIZE = 2
MODEL = "qwen2.5-7b-instruct"

# Explicit values matter: several queue settings are consumed at module import.
# Reject conflicts rather than changing an already constructed worker or pool.
REQUIRED = {
    "NEXPOLY_DEV9001_RUNTIME": "1", "GPU_BROKER_ENVIRONMENT": "dev",
    "OPENSCIENCE_M2_ENVIRONMENT": "dev-9001", "WEB_CONCURRENCY": "1",
    "AUTH_COOKIE_SECURE": "true", "AUTH_COOKIE_NAME": "nexpoly_dev_9001",
    "DEPLOYMENT_DRAIN_ENABLED": "true", "USAGE_METERING_ENABLED": "true",
    "USAGE_ENTITLEMENTS_ENABLED": "true", "USAGE_ENTITLEMENTS_ALLOW_EXAMPLE": "false",
    "NEXPOLY_DB_POOL_ENABLED": "1", "NEXPOLY_DB_POOL_TIMEOUT_SECONDS": "3",
    **{f"NEXPOLY_DB_POOL_{role.upper()}_MAX": str(limit) for role, limit in POOL_LIMITS.items()},
    "RF_PREDICTION_NUMERIC_PROCESSES": "8", "RF_PREDICTION_QUEUE_CAPACITY": "12",
    "RF_PREDICTION_DISPATCH_LIMIT": "8", "RF_PREDICTION_QUEUE_TIMEOUT_SECONDS": "120",
    "RF_PREDICTION_SPLIT": "1", "RF_PREDICTION_EARLY_HANDOFF": "1", "RF_PREDICTION_SINGLE_ROW": "1",
    "RF_PREDICTION_REUSE_IPC_POLYNOMIAL": "1", "RF_PREDICTION_TREE_KERNEL": "1",
    "RF_PREDICTION_PARALLEL_METERING": "1",
    "M4_LOCAL_MODEL": MODEL, "M4_MODEL_SOCKET": "/m4provider/model.sock",
}
PARENT = "OPENSCIENCE_DEV9001_PARENT_ORIGIN"
AGENT = "OPENSCIENCE_DEV9001_AGENT_ORIGIN"
DSNS = {"auth": "AUTH_POSTGRES_DSN", "app": "APP_POSTGRES_DSN",
        "service": "APP_SERVICE_POSTGRES_DSN", "lab": "LAB_DATA_POSTGRES_DSN"}


@dataclass(frozen=True)
class RuntimeProfile:
    owners: frozenset[str]
    router_key: bytes = field(repr=False)
    gateway_key: bytes = field(repr=False)
    model_key: bytes = field(repr=False)
    parent: str
    agent: str
    control: str


def required_settings(*, http_dev=False):
    if type(http_dev) is not bool:
        raise ValueError("Expected an explicit development protocol")
    if http_dev:
        return {**REQUIRED, HTTP_SWITCH: "1", "AUTH_COOKIE_SECURE": "false", "AUTH_COOKIE_NAME": HTTP_COOKIE}
    return dict(REQUIRED)


def validate_environment(env):
    http_dev = http_enabled(env)
    for name, value in required_settings(http_dev=http_dev).items():
        if env.get(name) != value:
            raise ValueError(f"Missing or inconsistent development setting {name}")
    parent, agent = validate_origins(env.get(PARENT, ""), env.get(AGENT, ""), http_dev=http_dev)
    if parent.endswith((".test:9001", ".invalid:9001", ".localhost:9001")) or env.get("ALLOWED_ORIGINS") != parent:
        raise ValueError("A dedicated development origin is required")
    forbidden = ("AUTH_DEV_HTTP_ORIGINS", "AUTH_ISOLATED_AB_SESSION_POLICY", "AUTH_ISOLATED_ACCEPTANCE_POLICY",
                 "FORWARDED_ALLOW_IPS", "PGSERVICE", "PGHOSTADDR", "PGOPTIONS")
    if (env.get("PGPORT", "5432") != "5432" or any(env.get(name) for name in forbidden) or not env.get("USAGE_ENTITLEMENTS_POLICY_FILE")
            or env.get("NEXPOLY_BILLING_ENABLED", "false").lower() not in ("false", "0")
            or env.get("AUTH_PROD_HTTP_ENABLED", "false") != "false"):
        raise ValueError("Development session, entitlement or billing boundary is invalid")
    for key, value in env.items():
        if (value and key.startswith(("DEV9001_", "OPENSCIENCE_", "M3_", "M4_", "NEXPOLY_CAPACITY20_"))
                and key not in REQUIRED and key not in {PARENT, AGENT, HTTP_SWITCH}):
            raise ValueError("Unexpected legacy, seed or disposable runtime settings")
    if env.get("PI_POSTGRES_DSN") and env["PI_POSTGRES_DSN"] != env.get("APP_POSTGRES_DSN"):
        raise ValueError("PI requires the owner-bound development application connection")
    if env.get("NEXPOLY_DB_POOL_LAB_MAX"):
        raise ValueError("Lab uses a fixed share of the application pool budget")
    logins = set()
    for var in DSNS.values():
        try:
            options = conninfo_to_dict(env.get(var, ""))
        except Exception:
            raise ValueError(f"Invalid database configuration for {var}") from None
        user = options.get("user")
        if (options.get("dbname") != "nexpoly_dev" or options.get("host") != "lab-postgres"
                or options.get("port", "5432") != "5432" or not user or user in logins
                or user in {"postgres", "m2_admin", "nexpoly_dev"} or user.startswith("m2_")
                or any(options.get(k) for k in ("service", "hostaddr", "options"))):
            raise ValueError("Expected four scoped users on the private development PostgreSQL target")
        logins.add(user)
    return parent, agent


def _unique(pairs):
    data = dict(pairs)
    if len(data) != len(pairs):
        raise ValueError("Duplicate deployment key")
    return data


def _uuid(raw):
    return isinstance(raw, str) and UUID(raw).int > 1 and str(UUID(raw)) == raw


def read_roster(raw, expected):
    """Verify the pinned plan independently of the router, including the non-routable control."""
    if sha256(raw).hexdigest() != expected:
        raise ValueError("Unexpected development registry digest")
    data = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(data, dict) or set(data) != {
            "environment", "deployment", "backing_uuid", "low_mib", "recover_mib", "max_active", "owners"}
            or data["environment"] != "dev-9001" or not _uuid(data["backing_uuid"])
            or not isinstance(data["deployment"], str) or not re.fullmatch("[0-9a-f]{32}", data["deployment"])
            or any(type(data[k]) is not int for k in ("low_mib", "recover_mib", "max_active"))
            or not 0 < data["low_mib"] < data["recover_mib"] <= (2**53-1)//2**20
            or data["max_active"] != 20 or not isinstance(data["owners"], dict)
            or set(data["owners"]) != set(ROLES)):
        raise ValueError("Expected the full development registry")
    rows = [data["owners"][k] for k in ROLES]
    for row in rows:
        if (not isinstance(row, dict) or set(row) != {
                "environment", "user_id", "workspace", "uid", "gid", "filesystem_uuid"}
                or row["environment"] != data["environment"] or not _uuid(row["user_id"])
                or not _uuid(row["filesystem_uuid"]) or row["filesystem_uuid"] == data["backing_uuid"]
                or not isinstance(row["workspace"], str) or not re.fullmatch("[0-9a-f]{32}", row["workspace"])
                or type(row["uid"]) is not int or type(row["gid"]) is not int
                or row["gid"] != row["uid"] or not 210000 <= row["uid"] < 100210000):
            raise ValueError("Invalid development workspace binding")
    if any(len({r[k] for r in rows}) != 21 for k in ("user_id", "uid", "workspace", "filesystem_uuid")):
        raise ValueError("Repeated identity or medium")
    return frozenset(r["user_id"] for r in rows[:-1]), rows[-1]["user_id"]


def _private(path, limit):
    if path.resolve(strict=True) != path:
        raise ValueError("Expected canonical private file")
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as f:
        info = os.fstat(f.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_nlink != 1
                or stat.S_IMODE(info.st_mode) != 0o600 or info.st_size > limit):
            raise ValueError("Invalid private file permissions")
        data = f.read(limit + 1)
        if len(data) != info.st_size:
            raise ValueError("Private file changed during read")
        return data


def load_profile():
    parent, agent = validate_environment(os.environ)
    info = ROOT.lstat()
    if (os.geteuid() == 0 or ROOT.resolve(strict=True) != ROOT or not stat.S_ISDIR(info.st_mode)
            or info.st_uid != os.geteuid() or info.st_mode & 0o027):
        raise ValueError("Expected a dedicated, non-root socket directory")
    owners, control = read_roster(_private(ROOT / "plan.json", 65536),
                                  os.getenv("NEXPOLY_DEV9001_REGISTRY_SHA256"))
    keys = [_private(ROOT / name, 257).removesuffix(b"\n")
            for name in ("router.key", "gateway.key", "assistant/model.key")]
    if len(set(keys)) != 3 or not all(re.fullmatch(rb"[a-zA-Z0-9_-]{32,256}", k) for k in keys):
        raise ValueError("Expected three distinct service credentials")
    return RuntimeProfile(owners, *keys, parent, agent, control)
