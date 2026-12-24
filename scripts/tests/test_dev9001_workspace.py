from __future__ import annotations

from contextlib import ExitStack
import fcntl
import hashlib
import io
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from scripts import dev9001_workspace as ws

disk = ws.disk
MIB = disk.MIB


def archive(name="tree/data", kind=tarfile.REGTYPE, content=b"payload"):
    raw = io.BytesIO()
    with tarfile.open(mode="w", fileobj=raw, format=tarfile.USTAR_FORMAT) as output:
        member = tarfile.TarInfo(name)
        member.type = kind
        member.size = len(content)
        output.addfile(member, io.BytesIO(content))
    return raw.getvalue()


class WorkspaceTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "data.tar"
        self.path.write_bytes(archive())
        self.path.chmod(0o600)
        self.sha = hashlib.sha256(self.path.read_bytes()).hexdigest()

    def test_source_is_pinned_by_name_digest_identity_and_mode(self):
        with ExitStack() as stack:
            for sha in ("0" * 64, "z" * 64, "short"):
                with self.assertRaises(disk.DiskError):
                    ws._input(stack, self.path, sha, Mock())
            alias = self.path.parent / "alias"
            alias.symlink_to(self.path)
            with self.assertRaises(disk.DiskError):
                ws._input(stack, alias, self.sha, Mock())
            fd, verify = ws._input(stack, self.path, self.sha, Mock())
            self.assertEqual(fcntl.fcntl(fd, fcntl.F_GETFL) & os.O_ACCMODE, os.O_RDONLY)
            verify()
            self.path.chmod(0o640)
            with self.assertRaises(disk.DiskError):
                verify()
            with self.assertRaises(disk.DiskError):
                ws._input(stack, self.path, self.sha, Mock())

    def test_restore_only_plain_bounded_tree(self):
        with self.path.open("rb") as f:
            self.assertEqual(ws._tree(f.fileno(), 7, Mock()), 1)
            with self.assertRaises(disk.DiskError):
                ws._tree(f.fileno(), 6, Mock())
        for raw in (archive("/etc/hosts"), archive("../unsafe"), archive("try/../a"),
                    archive(kind=tarfile.SYMTYPE), archive(kind=tarfile.LNKTYPE),
                    archive(kind=tarfile.GNUTYPE_SPARSE), archive(kind=tarfile.CHRTYPE),
                    archive()[:1536], archive() + archive()):
            self.path.write_bytes(raw)
            with self.path.open("rb") as f, self.assertRaises(disk.DiskError):
                ws._tree(f.fileno(), MIB, Mock())

    def test_guest_has_one_fixed_disk_read_only_baselines_and_no_host_service(self):
        cmd = ws._command(512, 21, 22, [23, 24, 25])
        drives = [cmd[i + 1] for i, flag in enumerate(cmd) if flag == "-drive"]
        self.assertEqual(len(drives), 3)
        for i, drive in enumerate(drives):
            self.assertIn("format=raw", drive)
            self.assertIn("discard=ignore", drive)
            self.assertIn("detect-zeroes=off", drive)
            self.assertIn("readonly=on" if i else "readonly=off", drive)
        self.assertEqual(cmd[cmd.index("-net") + 1], "none")
        self.assertEqual(cmd[cmd.index("-monitor") + 1], "none")
        for forbidden in ("docker.sock", "-virtfs", "-fsdev", "-snapshot", "qcow", "hostfwd"):
            self.assertNotIn(forbidden, " ".join(cmd))
        self.assertIn("--network none --pull=false", ws.BUILD)
        self.assertIn("--storage-driver=vfs", ws.BUILD)
        self.assertIn("/usr/bin/tar -df /dev/vdb", ws.RESTORE)
        for mode in (ws.BUILD, ws.RESTORE):
            subprocess.run(["/bin/sh", "-n"], input=ws.BOOT + mode + ws.FINISH, text=True, check=True)

    def test_non_overlapping_mbr_ext4_and_export(self):
        with tempfile.TemporaryFile() as raw, patch.object(subprocess, "run") as run:
            fd = raw.fileno()
            ws._prepare(fd, 12, 3)
            table = os.pread(fd, 512, 0)
            self.assertEqual(table[510:], b"\x55\xaa")
            self.assertEqual(struct.unpack_from("<II", table, 454), (2048, 12 * 2048))
            self.assertEqual(struct.unpack_from("<II", table, 470), (13 * 2048, 3 * 2048))
            self.assertIn(f"nodiscard,offset={MIB}", run.call_args.args[0])
            self.assertEqual(run.call_args.args[0][-1], str(12 * 256))
            self.assertEqual(run.call_args.kwargs["pass_fds"], (fd,))

    def test_export_reuses_inode_and_publishes_only_verified_image(self):
        with tempfile.TemporaryFile() as raw:
            fd = raw.fileno()
            os.posix_fallocate(fd, 0, 3 * MIB)
            payload = b"synthetic-image" * 1200
            os.pwrite(fd, payload, 2 * MIB)
            image = "sha256:" + "a" * 64
            digest = hashlib.sha256(payload).hexdigest()
            receipt = f"{image} {len(payload)} {digest}"
            for bad in ("tree", receipt + " extra", receipt[:-1] + "x", f"{image} {MIB + 1} {digest}",
                        f"{image} {len(payload)} " + "b" * 64):
                with self.assertRaises(disk.DiskError):
                    ws._compact(fd, bad, MIB, MIB, Mock())
            self.assertEqual(ws._compact(fd, receipt, MIB, MIB, Mock()), (len(payload), digest, image))
            self.assertEqual(os.fstat(fd).st_size, len(payload))
            self.assertEqual(os.pread(fd, MIB, 0), payload)

    def test_guest_failure_overflow_and_watermark_abort(self):
        for data in ("", "DEV9001_FAILED mount", "DEV9001_OK tree\nDEV9001_OK tree", "X" * 65537):
            cmd = [sys.executable, "-IB", "-c", f"print({data!r})"]
            with patch.object(ws, "_command", return_value=cmd), self.assertRaises(disk.DiskError):
                ws._boot(512, 0, 1, [2], Mock())
        cmd = [sys.executable, "-IB", "-c", "print('DEV9001_OK tree')"]
        with patch.object(ws, "_command", return_value=cmd):
            self.assertEqual(ws._boot(512, 0, 1, [2], Mock()), "tree")
            with self.assertRaises(disk.DiskError):
                ws._boot(512, 0, 1, [2], Mock(side_effect=disk.DiskError("floor")))

    def test_sparse_workspace_refused_before_boot(self):
        args = SimpleNamespace(kind="restore-tree", workspace_mib=64, output=self.path.parent / "new.raw",
                               input=self.path, input_sha256=self.sha, kernel=self.path, kernel_sha256=self.sha)

        def sparse_store(output, kind, size, fill, memory_extra):
            with tempfile.TemporaryFile() as f:
                os.ftruncate(f.fileno(), size)
                fill(f.fileno(), Mock())

        with patch.object(ws.resource, "setrlimit"), patch.object(disk, "_store", side_effect=sparse_store), \
                patch.object(ws, "_initrd", return_value=0), patch.object(ws, "_prepare"), \
                patch.object(ws, "_boot") as boot, self.assertRaisesRegex(disk.DiskError, "lost workspace"):
            ws.run(args)
        boot.assert_not_called()
        self.assertFalse(args.output.exists())

    def test_cli_checks_full_peak_before_writing_and_refuses_shell_data(self):
        args = SimpleNamespace(kind="build", workspace_mib=2048, export_mib=128, revision="1" * 40,
                               tree="2" * 40, dockerfile="backend/Dockerfile", kernel_sha256="a" * 64,
                               input_sha256=self.sha, output=self.path)
        with patch.object(ws.resource, "setrlimit"), patch.object(disk, "_store", return_value={}) as store:
            ws.run(args)
            self.assertEqual(store.call_args.args[2], (2048 + 1 + 128) * MIB)
            extra = store.call_args.kwargs["memory_extra"]
            self.assertGreater(extra, 4096 * MIB)
            row = dict(docker_free_bytes=disk.FLOOR, data_free_bytes=disk.FLOOR,
                       available_memory_bytes=disk.MEMORY_FLOOR + extra - 1)
            with self.assertRaises(disk.DiskError):
                disk._check(row, 0, 0, extra)
            for file in ("Dockerfile;cmd", "../Dockerfile", "foo\nbar"):
                args.dockerfile = file
                with self.assertRaises(disk.DiskError):
                    ws.run(args)
            store.assert_called_once()


if __name__ == "__main__":
    unittest.main()
