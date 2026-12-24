"""Combined profile wiring without launching Chromium, containers or a real service."""
from pathlib import Path
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci/dev9001_chain"))
import run


@pytest.mark.parametrize("profile,business,nine", [
    (None, False, False), ("business", True, False), ("nine", False, True), ("business-nine", True, True),
])
def test_business_nine_browser_and_transfer(tmp_path, monkeypatch, profile, business, nine):
    launch = Mock()
    monkeypatch.setattr(run.subprocess, "Popen", launch)
    monkeypatch.setattr(run.shutil, "which", lambda _: "/usr/bin/node")
    monkeypatch.setattr(Path, "is_socket", lambda _: True)
    (tmp_path / "edge").mkdir()
    run.browser(tmp_path, tmp_path, "1", True, True, True, "soak", profile=profile)
    cmd, env = launch.call_args.args[0], launch.call_args.kwargs["env"]
    assert ("/run/dev9001/station-rf-reference.json" in cmd) == nine
    assert env.get("DEV9001_CHAIN_PROFILE") == ("business" if business else profile)
    assert (env.get("DEV9001_CHAIN_BUSINESS_NINE") == "1") == (business and nine)
    files = dict(run.receipt_files(profile))
    assert files.get("business-receipts.json") == (8192 if business else None)
    assert files.get("nine-receipts.json") == (262144 if nine else None)
    assert len(files) == business + nine


@pytest.mark.parametrize("flags", [
    ["--smoke"], ["--overload"], ["--joint-round", "2"], ["--nine"], ["--business"],
])
def test_business_nine_rejects_shortcuts_before_starting(monkeypatch, flags):
    monkeypatch.setattr(sys, "argv", [
        "run.py", "--media-parent", "/unused", "--web", "/unused", "--cpus", "1", "--soak",
        "--catalog", "--parallel-metering", "--business-nine", "--twenty", "--pooled", "--stack-cpus", "8",
        "--tg", "--assistant", "--gpu", "unused", "--weights", "/unused", *flags,
    ])
    with pytest.raises(SystemExit) as exc:
        run.main()
    assert exc.value.code == 2
