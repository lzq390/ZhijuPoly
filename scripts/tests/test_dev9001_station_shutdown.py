"""Offline shutdown ordering for disposable workspaces. No child processes or volumes."""
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci/dev9001_chain"))
import station


@pytest.fixture
def site(tmp_path):
    instance = object.__new__(station.Station)
    instance.base = tmp_path
    instance.storage = tmp_path / "initial"
    instance.name = "initial"
    instance.guards = instance.bound = True
    instance.supervisor = Mock()
    instance.supervisor.poll.return_value = None
    instance.supervisor.wait.return_value = 0
    instance.services = Mock()
    instance.probes = Mock()
    instance.volume = Mock()
    instance.drain = Mock()
    return instance


def test_late_ensure_finishes_before_final_census(site):
    events = []
    child = site.supervisor
    child.terminate.side_effect = lambda: events.append("stop accepting")
    child.wait.side_effect = lambda timeout: events.append("last ensure returned") or 0
    site.probes.close.side_effect = lambda: events.append("probe removed")
    site.drain.side_effect = lambda: events.append("recycle")
    site.services.close.side_effect = lambda: events.append("inbox")
    site.volume.side_effect = lambda action: events.append(action)
    site.close()
    site.close()
    assert events == ["stop accepting", "last ensure returned", "probe removed", "recycle", "inbox", "stop", "inbox"]
    site.probes.close.assert_called_once()
    assert not (site.base / "shutdown-pending").exists()
    child.kill.assert_not_called()


def test_do_not_detach_under_a_live_or_unconfirmed_supervisor(site):
    child = site.supervisor
    child.wait.side_effect = subprocess.TimeoutExpired("supervisor", 210)
    with pytest.raises(subprocess.TimeoutExpired):
        site.close()
    child.kill.assert_not_called()
    site.probes.close.assert_not_called()
    site.drain.assert_not_called()
    site.volume.assert_not_called()
    site.services.close.assert_called_once()
    assert (site.base / "shutdown-pending").is_file()


@pytest.mark.parametrize("failure", ["probe", "drain", "inbox", "stop"])
def test_guarded_stop_independent_of_other_cleanup_failures(site, failure):
    action = {"probe":site.probes.close, "drain":site.drain, "inbox":site.services.close, "stop":site.volume}[failure]
    action.side_effect = RuntimeError(failure)
    with pytest.raises(RuntimeError, match=failure):
        site.close()
    site.services.close.assert_called_once()
    site.probes.close.assert_called_once()
    site.drain.assert_called_once()
    site.volume.assert_called_once_with("stop")
    assert (site.base / "shutdown-pending").is_file()


def test_pending_input_never_forces_recycle(site, monkeypatch):
    del site.drain
    site.owners = {"a":{}}
    site.owner_command = Mock(return_value={"state":"running", "reason":"pending_input"})

    def timeout(check, seconds):
        assert not check()
        raise TimeoutError

    monkeypatch.setattr(station, "wait_until", timeout)
    with pytest.raises(TimeoutError, match="Workspace a did not drain .*pending_input"):
        site.drain()
    site.owner_command.assert_called_once_with("a", "recycle")


def test_delivery_log_retains_full_nine_waves_with_separate_summary_limits():
    import json
    from run import _summary_line

    wave = {"delivery_samples": [{"index": i, "stages": [1.345]*34} for i in range(20)]}
    line = "PASS Nine " + json.dumps({"waves": [wave]*9})
    assert len(line) > 32768 and _summary_line(line) == line
    with pytest.raises(json.JSONDecodeError):
        _summary_line(line[:-1])
    with pytest.raises(ValueError, match="Oversized"):
        _summary_line(line.replace("PASS Nine ", "PASS RF phases "))
    with pytest.raises(ValueError, match="Oversized"):
        _summary_line("PASS Nine " + json.dumps({"padding": " "*(192*1024)}))
    assert len(_summary_line("RF " + "x"*600)) == 480
