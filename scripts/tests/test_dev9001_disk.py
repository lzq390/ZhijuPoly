from __future__ import annotations

import errno
import fcntl
import hashlib
import io
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from scripts import dev9001_disk as disk


def enough():
    return dict(docker_free_bytes=disk.FLOOR, data_free_bytes=disk.FLOOR + 10 * disk.MIB,
                available_memory_bytes=disk.MEMORY_FLOOR)


class BudgetTests(unittest.TestCase):
    def test_peak_charges_all_archives_and_only_one_sequential_restore(self):
        sizes = [8 * disk.MIB] * 21 + [3072 * disk.MIB]
        margin = sum(8 * disk.MIB + (n + 99) // 100 for n in sizes)
        row = dict(enough(), data_free_bytes=disk.FLOOR + sum(sizes) + margin)
        with patch.object(disk, "probe", return_value=row):
            receipt = disk.admit_outputs(iter(sizes))
            self.assertEqual(receipt["metadata_margin_bytes"], margin)
            self.assertEqual(receipt["data_remaining_above_floor"], 0)
            self.assertEqual(receipt["outputs"], 22)
            with self.assertRaises(disk.DiskError):
                disk.admit_outputs(sizes + [1])
            row["data_free_bytes"] -= 1
            with self.assertRaises(disk.DiskError):
                disk.admit_outputs(sizes)
            # A single-output allowance undercounts 21 fixed margins.
            disk.admit(data_bytes=sum(sizes))

    def test_invalid_or_unbounded_multi_output_plan(self):
        with patch.object(disk, "probe", side_effect=AssertionError("checked too late")):
            for sizes in ([], [0], [1, -1], [True], [2**62, 2**62]):
                with self.assertRaises(disk.DiskError):
                    disk.admit_outputs(sizes)
            with self.assertRaises(disk.DiskError):
                disk.admit_outputs([1], docker_bytes=1)

    def test_original_floors_and_full_data_peak(self):
        self.assertEqual(disk.FLOOR, 77824 * disk.MIB)
        self.assertEqual(disk.MEMORY_FLOOR, 37952 * disk.MIB)
        with patch.object(disk, "probe", return_value=enough()):
            result = disk.admit(data_bytes=disk.MIB)
            self.assertGreater(result["metadata_margin_bytes"], 0)
            # A sparse source may have only KiB allocated. Budget its full length.
            with self.assertRaises(disk.DiskError):
                disk.admit(data_bytes=137 * 1024**3)
        for key in enough():
            limits = enough()
            limits[key] = (disk.MEMORY_FLOOR if key == "available_memory_bytes" else disk.FLOOR) - 1
            with self.subTest(key=key), patch.object(disk, "probe", return_value=limits):
                with self.assertRaises(disk.DiskError):
                    disk.admit(data_bytes=0)

    def test_no_docker_writes_or_invalid_limits(self):
        with patch.object(disk, "probe", side_effect=AssertionError("checked too late")):
            for data, docker in [(1, 1), (1, -1), (1, False), (-1, 0), (2**63, 0), (True, 0)]:
                with self.subTest(data=data, docker=docker), self.assertRaises(disk.DiskError):
                    disk.admit(data_bytes=data, docker_bytes=docker)

    def test_local_engine_only(self):
        response = subprocess.CompletedProcess([], 0, stdout="/other\n")
        with patch.object(disk.subprocess, "run", return_value=response) as engine:
            with self.assertRaisesRegex(disk.DiskError, "Docker root"):
                disk.probe()
        self.assertIn("unix:///var/run/docker.sock", engine.call_args.args[0])
        self.assertNotIn("DOCKER_HOST", engine.call_args.kwargs["env"])

    def test_real_process_hard_limit_in_disposable_child(self):
        # The limit is permanent in the writer process. Keep it off the runner.
        code = """
import errno, os, resource, sys, tempfile
sys.path.insert(0, sys.argv[1])
from scripts import dev9001_disk as disk
with tempfile.TemporaryFile() as out:
    disk._hard_limit(4096)
    if resource.getrlimit(resource.RLIMIT_FSIZE) != (4096, 4096):
        raise AssertionError('missing hard limit')
    os.posix_fallocate(out.fileno(), 0, 4096)
    try:
        os.pwrite(out.fileno(), b'x', 4096)
    except OSError as exc:
        if exc.errno != errno.EFBIG:
            raise
    else:
        raise AssertionError('kernel accepted an oversized output')
"""
        subprocess.run([sys.executable, "-IB", "-c", code, str(Path(__file__).resolve().parents[2])],
                       timeout=10, check=True)


class BoundedOutputTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.data = Path(tmp.name)
        self.directory = self.data / "lzq/dev9001-output-test"
        self.directory.mkdir(mode=0o700, parents=True)
        self.out = self.directory / "payload"
        self.start_patch("DATA", self.data)
        self.start_patch("_require_operator", return_value=None)
        self.start_patch("_devices", return_value=(0, self.data.stat().st_dev))
        self.sample = self.start_patch("_sample", return_value=enough())
        self.limit = self.start_patch("_hard_limit", return_value=None)

    def start_patch(self, *args, **kwargs):
        p = patch.object(disk, *args, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_archive_reserves_before_read_and_publishes_once(self):
        payload = b"abc" * 177
        with patch.object(os, "posix_fallocate", wraps=os.posix_fallocate) as reserve:
            class Source(io.BytesIO):
                def read(self, n):
                    reserve.assert_called_once()
                    return super().read(n)
            result = disk._write(self.out, "archive", 8192, Source(payload))
        self.limit.assert_called_once_with(8192)
        self.assertEqual(result["sha256"], hashlib.sha256(payload).hexdigest())
        self.assertEqual(result["size_bytes"], len(payload))
        self.assertEqual(result["inode"], self.out.stat().st_ino)
        self.assertEqual(stat.S_IMODE(self.out.stat().st_mode), 0o600)
        with self.assertRaises(disk.DiskError):
            disk._write(self.out, "archive", 8192, io.BytesIO(b"other"))
        self.assertEqual(self.out.read_bytes(), payload)

    def test_stream_overflow_underflow_corruption_and_empty_not_published(self):
        expected = hashlib.sha256(b"exact").hexdigest()
        for kind, data in (("archive", b"123456"), ("archive", b""), ("restore", b"wrong"),
                           ("restore", b"exac"), ("restore", b"exact!")):
            with self.subTest(data=data), self.assertRaises(disk.DiskError):
                disk._write(self.out, kind, 5, io.BytesIO(data), expected if kind == "restore" else None)
            self.assertEqual(list(self.directory.iterdir()), [])
        disk._write(self.out, "restore", 5, io.BytesIO(b"exact"), expected)
        self.assertEqual(self.out.read_bytes(), b"exact")

    def test_raw_reservation_is_not_sparse(self):
        with self.assertRaises(disk.DiskError):
            disk._write(self.out, "media", 4097, None)
        result = disk._write(self.out, "media", 8192, None)
        self.assertGreaterEqual(result["allocated_bytes"], 8192)
        self.assertEqual(self.out.read_bytes(), bytes(8192))

    def test_bounded_chunk_admission_stops_before_next_allocation(self):
        self.sample.side_effect = [enough(), enough(), dict(enough(), data_free_bytes=disk.FLOOR)]
        with patch.object(disk, "RESERVATION_STEP", 4096), \
                patch.object(os, "posix_fallocate", wraps=os.posix_fallocate) as reserve:
            with self.assertRaises(disk.DiskError):
                disk._write(self.out, "media", 8192, None)
            self.assertEqual(reserve.call_count, 1)
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_no_output_on_allocation_or_write_failure(self):
        with patch.object(os, "posix_fallocate", side_effect=OSError(errno.ENOSPC, "full")):
            with self.assertRaises(OSError):
                disk._write(self.out, "archive", 4096, io.BytesIO(b"hello"))
        with patch.object(os, "write", return_value=2):
            with self.assertRaisesRegex(disk.DiskError, "short output"):
                disk._write(self.out, "archive", 4096, io.BytesIO(b"hello"))
        self.assertEqual(list(self.directory.iterdir()), [])

    def test_unsafe_paths_and_parallel_writers(self):
        link = self.directory / "alias"
        link.symlink_to(self.directory)
        for target in (link / "file", self.data / "file", self.data.parent / "file",
                       self.directory / "../file", self.data / "lzq/dev9001-shadow-test/file"):
            with self.subTest(path=target), self.assertRaises((disk.DiskError, OSError)):
                disk._write(target, "media", 4096, None)
        self.directory.chmod(0o755)
        with self.assertRaises(disk.DiskError):
            disk._write(self.out, "media", 4096, None)
        self.directory.chmod(0o700)
        fd = os.open(self.data, disk.DIR)
        self.addCleanup(os.close, fd)
        fcntl.flock(fd, fcntl.LOCK_EX)
        with self.assertRaises(BlockingIOError):
            disk._write(self.out, "media", 4096, None)
        self.limit.assert_not_called()

    def test_competing_publish_never_overwritten(self):
        real_link = os.link
        def compete(*args, **kwargs):
            self.out.write_bytes(b"retained")
            real_link(*args, **kwargs)
        with patch.object(os, "link", side_effect=compete), self.assertRaises(FileExistsError):
            disk._write(self.out, "media", 4096, None)
        self.assertEqual(self.out.read_bytes(), b"retained")


if __name__ == "__main__":
    unittest.main()
