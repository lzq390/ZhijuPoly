"""Ordered delivery of immutable watermark events to the configured local receiver."""

from datetime import datetime, timezone
import fcntl
import http.client
import json
import os
from pathlib import Path
import socket
import sys
from threading import Event

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
from openscience_per_user_dev import write_atomic  # noqa: E402


def read(path):
    return json.loads(path.read_bytes())


def save(root, record):
    write_atomic(
        root / "receiver.json",
        json.dumps(record, sort_keys=True).encode() + b"\n",
        0o600,
    )


def event_id(filesystem_uuid, sequence, deployment=None, *, environment=None):
    prefix = f"{deployment}:" if deployment is not None else ""
    if environment == "dev-9001":
        prefix = "dev-9001:" + prefix
    return f"{prefix}{filesystem_uuid}:{sequence}"


def register(root, path, filesystem_uuid, *, deployment=None, environment=None):
    """The monitor lock protects first registration. Re-running configure preserves the last receipt."""
    if (
        not isinstance(path, str)
        or not Path(path).is_absolute()
        or ".." in Path(path).parts
        or "\0" in path
        or len(os.fsencode(path)) >= 108
    ):
        raise ValueError("Expected an absolute receiver Unix socket path")
    if environment == "dev-9001":
        if path != str(root / "oncall.sock") or deployment is None:
            raise ValueError("Expected a dedicated dev-9001 receiver")
    elif environment is not None:
        raise ValueError("Invalid receiver profile")
    config = root / "receiver.json"
    if config.exists():
        record = read(config)
        if (record["socket"], record["filesystem_uuid"], record.get("deployment"), record.get("environment")) != (
            path,
            filesystem_uuid,
            deployment,
            environment,
        ):
            raise ValueError(
                "Existing receiver belongs to another socket, pool or deployment"
            )
        next_sequence(record)
        return
    state_file = root / "state.json"
    current = read(state_file) if state_file.exists() else {}
    if current and (current.get("environment") == "dev-9001") != (environment == "dev-9001"):
        raise ValueError("Receiver environment differs from the monitored pool")
    if current and (current["filesystem_uuid"], current.get("deployment")) != (
        filesystem_uuid,
        deployment,
    ):
        raise ValueError("Receiver pool or deployment differs from the monitored pool")
    # Include an outstanding incident if the operator subscribes after it was raised.
    first = current.get("sequence", 0) + (
        0 if current.get("state") in ("low", "unavailable") else 1
    )
    record = {
        "socket": path,
        "filesystem_uuid": filesystem_uuid,
        "first_sequence": first,
        "last_receipt": None,
        "receipts": [],
    }
    if deployment is not None:
        record["deployment"] = deployment
    if environment is not None:
        record["environment"] = environment
    save(root, record)


def next_sequence(record, latest=None):
    seq = record["first_sequence"]
    if type(seq) is not int or seq < 1:
        raise ValueError("Invalid receiver subscription sequence")
    receipt = record["last_receipt"]
    if receipt is not None:
        ack = receipt["sequence"]
        if (
            type(ack) is not int
            or ack < seq
            or receipt["id"]
            != event_id(record["filesystem_uuid"], ack, record.get("deployment"), environment=record.get("environment"))
        ):
            raise ValueError("Invalid watermark receiver receipt")
        seq = ack + 1
    if latest is not None and seq > latest + 1:
        raise ValueError("Watermark feed predates the receiver checkpoint")
    return seq


def require_dev9001(root, target, record=None, *, latest=None):
    from oncall_receiver import confirm_dev9001

    if record is None:
        record = read(root / "receiver.json")
    if not isinstance(record, dict) or any(record.get(k) != value for k, value in target.items()):
        raise ValueError("The dev-9001 subscription belongs to another environment, listener or disk")
    cursor = next_sequence(record, latest)
    receipts = record.get("receipts")
    if (record["first_sequence"] != 1 or not isinstance(receipts, list)
            or record["last_receipt"] != (receipts[-1] if receipts else None)):
        raise ValueError("Invalid dev-9001 receipt history")
    if latest is not None and cursor <= latest:
        raise ValueError("A dev-9001 disk alert is awaiting its receipt")
    confirm_dev9001(root.parent, target)


def retain(root, sequence):
    config = root / "receiver.json"
    try:
        return sequence >= next_sequence(read(config))
    except FileNotFoundError:
        return False
    except (OSError, ValueError, KeyError, TypeError):
        # Preserve the backlog for operator recovery without blocking disk safety.
        return True


def post(path, event):
    # No DNS, proxy, redirects or TCP. The operator supplies a local receiver.
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as peer:
        peer.settimeout(2)
        peer.connect(path)
        client = http.client.HTTPConnection("localhost")
        client.sock = peer
        try:
            route = "/watermark"
            if event.get("environment") == "dev-9001":
                from oncall_receiver import DEV_POST

                route = DEV_POST
            client.request(
                "POST",
                route,
                json.dumps(event).encode(),
                {
                    "Content-Type": "application/json",
                    "Idempotency-Key": event["id"],
                },
            )
            with client.getresponse() as response:
                if not 200 <= response.status < 300:
                    raise ValueError(f"Receiver returned HTTP {response.status}")
                body = response.read(4097)
            if len(body) > 4096 or json.loads(body) != {"id": event["id"]}:
                raise ValueError("Receiver did not acknowledge the expected event")
        finally:
            client.close()


def send_next(root, history, *, target=None):
    # Networking holds only the relay lock. Watermark observations/admission use monitor.lock.
    with (root / "relay.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        record = read(root / "receiver.json")
        state = read(root / "state.json")
        fs = record["filesystem_uuid"]
        deployment = record.get("deployment")
        if target is not None or "dev-9001" in (record.get("environment"), state.get("environment")):
            if target is None:
                from oncall_receiver import dev9001_target

                target = dev9001_target(root.parent, read(root.parent / "registry.json"))
            if state.get("environment") != "dev-9001":
                raise ValueError("Expected dev-9001 watermark state")
            require_dev9001(root, target, record)
        if (state["filesystem_uuid"], state.get("deployment")) != (fs, deployment):
            raise ValueError(
                "Receiver pool or deployment differs from the recorded observation"
            )
        seq = next_sequence(record, state["sequence"])
        if record["last_receipt"] and seq - 1 <= state["sequence"] - history:
            # Also finish a prune interrupted immediately after committing its receipt.
            (root / "alerts" / f"{seq - 1:012d}.json").unlink(missing_ok=True)
        if seq > state["sequence"]:
            return False
        event = read(root / "alerts" / f"{seq:012d}.json")
        if (
            event["id"] != event_id(fs, seq, deployment, environment=record.get("environment"))
            or event["filesystem_uuid"] != fs
            or event["sequence"] != seq
            or event.get("deployment") != deployment
            or (event.get("environment") == "dev-9001") != (target is not None)
        ):
            raise ValueError("Watermark feed contains a different event")
        post(record["socket"], event)
        # Older configurations only recorded their last acknowledgement. Preserve
        # it, without fabricating receipts for earlier events. Commit history and
        # cursor together so a retry after interruption uses the same event ID.
        previous = record["last_receipt"]
        receipts = record.get("receipts", [previous] if previous else [])
        receipt = {
            "id": event["id"],
            "sequence": seq,
            "notification": event["notification"],
            "at": datetime.now(timezone.utc).isoformat(),
        }
        record["last_receipt"] = receipt
        record["receipts"] = (receipts + [receipt])[-history:]
        save(root, record)
        return True


def serve(root, history, cadence, *, stop=None, check_health=None, target=None):
    if stop is None:
        stop = Event()
    last_error = None
    while not stop.is_set():
        sent = False
        error = None
        try:
            if (root / "receiver.json").exists():
                # Check monitor freshness independently of delivery. Even a failed
                # health check must allow the relay to flush its existing backlog.
                try:
                    if check_health is not None:
                        check_health(root)
                finally:
                    sent = send_next(root, history, target=target)
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
        try:
            if error and error != last_error:
                print(f"Watermark delivery pending: {error}", file=sys.stderr, flush=True)
            elif not error and last_error:
                print("Watermark receiver resumed", file=sys.stderr, flush=True)
        except OSError:
            pass  # Delivery retries must outlive a full or disconnected guest log.
        last_error = error
        if not sent:
            stop.wait(cadence)
