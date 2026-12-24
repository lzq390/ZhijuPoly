"""Exercise the two-owner rehearsal archive using only pytest trees and memory streams."""
from hashlib import sha256
import importlib.util
from io import BytesIO
import os
from pathlib import Path
import stat
import tarfile
from types import SimpleNamespace

import pytest


SCRIPT = Path(__file__).resolve().parents[1] / "ci/dev9001_chain/transfer.py"
spec = importlib.util.spec_from_file_location("dev9001_transfer", SCRIPT)
transfer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(transfer)


def fresh(path):
    for name in transfer.LAYOUT:
        (path / name).mkdir(parents=True, exist_ok=True)
    (path / ".m1-owner").write_text(path.name)
    return path


@pytest.fixture
def volume(tmp_path, monkeypatch):
    root = fresh(tmp_path / "target")
    stream = SimpleNamespace(buffer=BytesIO())
    monkeypatch.setattr(transfer, "ROOT", root)
    monkeypatch.setattr(transfer, "sys", SimpleNamespace(stdin=stream, stdout=stream))
    # The helper normally exits after one operation. Do not change pytest's umask.
    prior = os.umask(0o077)
    try:
        yield root, stream.buffer
    finally:
        os.umask(prior)


def member(name, data=b"", **metadata):
    row = tarfile.TarInfo(name)
    row.uid, row.gid, row.mode, row.size = os.getuid(), os.getgid(), 0o600, len(data)
    for field, value in metadata.items():
        setattr(row, field, value)
    return row, BytesIO(data)


def build(stream, *entries, layout=transfer.LAYOUT):
    with tarfile.open(mode="w", fileobj=stream) as archive:
        for name in sorted(layout):
            archive.addfile(*member(name, type=tarfile.DIRTYPE, mode=0o700))
        for entry in entries:
            archive.addfile(*entry)
    stream.seek(0)


def test_round_trip_restores_latest_bytes_and_modes_but_keeps_destination_marker(volume, monkeypatch):
    source, stream = volume
    same = source / "files/general/same.txt"
    same.write_bytes(b"A-v1")
    early = transfer.report(transfer.inventory())
    same.write_bytes(b"A-enabled")
    same.chmod(0o640)
    extra = source / "files/general/extra.txt"
    extra.write_bytes(b"\x00\xff" * 40000)
    (source / "records/empty").mkdir(mode=0o700)
    (source / "state/测试 data").touch()
    rows = transfer.inventory()
    report = transfer.report(rows)
    assert report["tree"] != early["tree"]
    assert report["visible"] == {p.name: sha256(p.read_bytes()).hexdigest() for p in (same, extra)}
    transfer.pack()
    stream.seek(0)
    with tarfile.open(fileobj=stream) as archive:
        assert archive.getnames() == sorted(rows)
        assert ".m1-owner" not in archive.getnames()
    target = fresh(source.parent / "restored")
    monkeypatch.setattr(transfer, "ROOT", target)
    stream.seek(0)
    transfer.restore()
    assert (target / ".m1-owner").read_text() == "restored"
    assert transfer.inventory() == rows
    assert transfer.report(transfer.inventory()) == report


@pytest.mark.parametrize("change", ["missing", "nonempty", "file-instead-of-directory"])
def test_restore_requires_fresh_layout(volume, change):
    root, stream = volume
    build(stream, member("files/general/new", b"data"))
    if change == "nonempty":
        (root / "files/general/old").write_bytes(b"keep")
    else:
        (root / "cache").rmdir()
        if change == "file-instead-of-directory":
            (root / "cache").touch()
    before = transfer.inventory()
    with pytest.raises(ValueError, match="default layout"):
        transfer.restore()
    assert transfer.inventory() == before


def test_restore_rejects_redirected_target_directory(volume):
    root, stream = volume
    outside = root.parent / "outside"
    outside.mkdir()
    general = root / "files/general"
    general.rmdir()
    general.symlink_to(outside, target_is_directory=True)
    build(stream, member("files/general/new", b"data"))
    with pytest.raises(ValueError, match="volume entry"):
        transfer.restore()
    assert not list(outside.iterdir())


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "special-mode"])
def test_backup_rejects_unsafe_source_before_writing(volume, kind):
    root, stream = volume
    path = root / "files/general/file"
    if kind == "symlink":
        path.symlink_to(root / "state", target_is_directory=True)
    elif kind == "hardlink":
        path.hardlink_to(root / ".m1-owner")
    elif kind == "fifo":
        os.mkfifo(path)
    else:
        path.touch()
        path.chmod(0o1600)
    with pytest.raises(ValueError, match="volume entry"):
        transfer.pack()
    assert not stream.getvalue()


@pytest.mark.parametrize("field", ["st_dev", "st_uid", "st_gid"])
def test_reject_mismatched_source_identity(volume, field):
    root, _ = volume
    attrs = dict(st_dev=root.stat().st_dev, st_uid=os.getuid(), st_gid=os.getgid(),
                 st_mode=stat.S_IFREG | 0o600, st_nlink=1)
    attrs[field] += 1
    with pytest.raises(ValueError, match="volume entry"):
        transfer.check(SimpleNamespace(lstat=lambda: SimpleNamespace(**attrs)))


@pytest.mark.parametrize("name,metadata", [
    ("../outside", {}), ("absolute", {}), ("files//general/test", {}), (".m1-owner", {}),
    ("cache", {"type": tarfile.DIRTYPE}),  # duplicate entry
    ("bad", {"uid": os.getuid() + 1}), ("bad", {"gid": os.getgid() + 1}),
    ("bad", {"mode": 0o4700}), ("bad", {"mode": 0o2700}), ("bad", {"mode": 0o1700}),
    ("bad", {"type": tarfile.SYMTYPE, "linkname": "../outside"}),
    ("bad", {"type": tarfile.LNKTYPE, "linkname": ".m1-owner"}),
    ("bad", {"type": tarfile.FIFOTYPE}), ("bad", {"linkname": ".m1-owner"}),
])
def test_restore_rejects_invalid_members(volume, name, metadata):
    root, stream = volume
    outside = root.parent / "outside"
    build(stream, member(str(outside) if name == "absolute" else name, **metadata))
    with pytest.raises(ValueError, match="archive member"):
        transfer.restore()
    assert not outside.exists()
    assert (root / ".m1-owner").read_text() == root.name
    assert set(transfer.inventory()) == transfer.LAYOUT


def test_incomplete_archive_cannot_pass_using_existing_layout(volume):
    _, stream = volume
    build(stream, layout=transfer.LAYOUT - {"cache"})
    with pytest.raises(ValueError, match="Incomplete"):
        transfer.restore()


@pytest.mark.parametrize("limit,value", [("MAX_SIZE", 3), ("MAX_ITEMS", len(transfer.LAYOUT) + 1)])
def test_limits_apply_to_aggregate_during_backup_and_restore(volume, monkeypatch, limit, value):
    root, stream = volume
    monkeypatch.setattr(transfer, limit, value)
    for path in (root / "one", root / "two"):
        path.write_bytes(b"12")
    with pytest.raises(ValueError, match="small test volumes|Too many"):
        transfer.pack()
    assert not stream.getvalue()
    (root / "one").unlink()
    (root / "two").unlink()
    build(stream, member("one", b"12"), member("two", b"34"))
    with pytest.raises(ValueError, match="archive member"):
        transfer.restore()
    assert not (root / "two").exists()


def test_backup_fails_if_source_changed_while_packing(volume, monkeypatch):
    root, _ = volume
    file = root / "files/general/same.txt"
    file.write_text("v1")
    add = tarfile.TarFile.add

    def change_after_add(archive, path, **options):
        add(archive, path, **options)
        if path == file:
            file.write_text("v2")

    monkeypatch.setattr(tarfile.TarFile, "add", change_after_add)
    with pytest.raises(ValueError, match="Source changed"):
        transfer.pack()
