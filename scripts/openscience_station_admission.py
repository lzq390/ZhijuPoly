"""Manage the enrolled roster on a retained ten- or twenty-owner local station."""

import argparse
import fcntl
import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent / "ci"))
from verify_openscience_m6_ten_capacity import capacity_admission, isolated


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, required=True)
    parser.add_argument("--active", required=True, choices=(10, 20), type=int)
    parser.add_argument("action", choices=("status", "open", "close"))
    args = parser.parse_args()
    state = args.state.resolve(strict=True)
    with (state / "deployment").open() as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stack, registry = isolated(state, args.active)
        enabled = {"status": None, "open": True, "close": False}[args.action]
        row = capacity_admission(stack, registry, args.active, enabled)
        print(json.dumps({**row, "active_slots": args.active, "enrolled": len(stack["members"])}))


if __name__ == "__main__":
    main()
