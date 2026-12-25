"""Canonical browser origins shared by the 9001 build, edge and authentication."""
import re

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
HTTP_ORIGIN = "http://114.214.255.154:9001"
HTTP_COOKIE = "nexpoly_dev_9001_http"
HTTP_SWITCH = "OPENSCIENCE_DEV9001_HTTP"


def http_enabled(env) -> bool:
    value = env.get(HTTP_SWITCH, "0")
    if value not in ("0", "1"):
        raise ValueError("The development HTTP switch must be 0 or 1")
    return value == "1"


def _dns_parent(origin: str) -> str | None:
    # Require canonical, sibling DNS names. No IP literals, credentials, path,
    # wildcard, port rewriting or normalization of untrusted browser input.
    host = origin.removeprefix("https://").removesuffix(":9001")
    labels = host.split(".")
    if (origin != f"https://{host}:9001" or len(origin) > 256 or len(labels) < 3
            or not all(_LABEL.fullmatch(label) for label in labels) or labels[-1].isdigit()):
        return None
    return ".".join(labels[1:])


def validate_origins(parent: str, agent: str, *, http_dev: bool = False) -> tuple[str, str]:
    if type(http_dev) is not bool:
        raise ValueError("Expected an explicit development protocol")
    if http_dev:
        if parent != HTTP_ORIGIN or agent != HTTP_ORIGIN:
            raise ValueError("Expected the fixed development HTTP entry on port 9001")
        return parent, agent
    domain = _dns_parent(parent)
    if not domain or parent == agent or _dns_parent(agent) != domain:
        raise ValueError("Expected different sibling HTTPS origins on port 9001")
    return parent, agent
