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
    assistant = "PASS Assistant " + json.dumps({"padding": " " * 512})
    assert _summary_line(assistant) == assistant
    with pytest.raises(json.JSONDecodeError):
        _summary_line(assistant[:-1])


@pytest.mark.parametrize("flags", [
    [], ["--gpu", "unused", "--weights", "/unused"],
])
def test_http_rejects_inference_before_allocating_media(monkeypatch, flags, capsys):
    import run
    monkeypatch.setattr(sys, "argv", [
        "run.py", "--media-parent", "/unused", "--web", "/unused", "--cpus", "1",
        "--http-dev", "--tg", "--assistant", *flags,
    ])
    with pytest.raises(SystemExit) as exc:
        run.main()
    assert exc.value.code == 2
    assert "--http-dev does not run model inference" in capsys.readouterr().err


def test_http_browser_uses_only_private_loopback_and_drops_capabilities(tmp_path, monkeypatch):
    import run
    launch = Mock()
    monkeypatch.setenv("DEV9001_CHAIN_HTTP", "1")
    monkeypatch.setattr(run.subprocess, "Popen", launch)
    monkeypatch.setattr(run.shutil, "which", lambda _: "/usr/bin/node")
    monkeypatch.setattr(Path, "is_socket", lambda _: True)
    (tmp_path / "edge").mkdir()
    run.browser(tmp_path, tmp_path / "web", "1,2", True, True)
    command, = launch.call_args.args
    assert command[:5] == ["docker", "--host", "unix:///var/run/docker.sock", "run", "--rm"]
    assert command[command.index("--cidfile") + 1] == str(tmp_path / "browser.cid")
    assert {"--pull=never", "--network=none", "--read-only", "--cap-drop=ALL", "DEV9001_CHAIN_HTTP=1",
            run.DISPOSABLE_IMAGE} <= set(command)
    assert not any(s.startswith(("-p", "--publish", "--privileged", "--gpus")) for s in command)
    script = command[command.index("-ec") + 1]
    assert "ip addr add 114.214.255.154/32 dev lo || exit 1" in script
    assert script.index("--bounding-set=-all") < script.index("node scripts/")


@pytest.mark.parametrize("role,source,target", [("browser", "edge", "/run/dev9001"), ("pg", "pg", "/exchange")])
def test_interrupted_client_cleanup_requires_own_container_and_mount(tmp_path, monkeypatch, role, source, target):
    import json
    import run
    ident = "a"*64
    (tmp_path / (role + ".cid")).write_text(ident)
    for image, mount in ((run.DISPOSABLE_IMAGE, tmp_path / "foreign"), ("sha256:" + "1"*64, tmp_path / source),
                         (run.DISPOSABLE_IMAGE, tmp_path / source)):
        info = json.dumps([image, [{"Source": str(mount), "Destination": target}]])
        commands = Mock(side_effect=[ident, info, "", ""])
        monkeypatch.setattr(run, "run", commands)
        if image == run.DISPOSABLE_IMAGE and mount == tmp_path / source:
            run.cleanup_container(tmp_path, role)
            commands.assert_any_call("docker", "stop", ident)
        else:
            with pytest.raises(AssertionError):
                run.cleanup_container(tmp_path, role)
            assert commands.call_count == 2
