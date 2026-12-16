"""Admission policy for the isolated M6 capacity verifier."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "ci"))
from verify_openscience_m6_capacity import PAIR_MEMORY_MIB, check_budget


class CapacityBudgetTest(unittest.TestCase):
    def setUp(self):
        self.single = dict(workspace_memory_mib=PAIR_MEMORY_MIB, host_memory_floor_mib=16384, volume_free_floor_mib=32768)
        self.dual = {**self.single, "workspace_memory_mib": 2 * PAIR_MEMORY_MIB}

    def test_default_requires_matching_policies_at_either_width(self):
        for width in (1, 2):
            with self.subTest(width=width):
                check_budget(self.single, self.single, width, False)
                check_budget(self.dual, self.dual, width, False)
                with self.assertRaises(AssertionError):
                    check_budget(self.single, self.dual, width, False)

    def test_opt_in_accepts_only_one_slot_source_two_slot_site_and_two_active_owners(self):
        check_budget(self.single, self.dual, 2, True)
        for source, candidate, width in (
            (self.dual, self.dual, 2),
            (self.single, self.single, 2),
            (self.single, {**self.dual, "workspace_memory_mib": 2 * PAIR_MEMORY_MIB + 1}, 2),
            (self.single, self.dual, 1),
        ):
            with self.subTest(source=source, candidate=candidate, width=width), self.assertRaises(AssertionError):
                check_budget(source, candidate, width, True)

    def test_opt_in_preserves_both_floors(self):
        for field in ("host_memory_floor_mib", "volume_free_floor_mib"):
            changed_candidate = {**self.dual, field: self.dual[field] - 1}
            with self.subTest(field=field):
                with self.assertRaises(AssertionError):
                    check_budget(self.single, changed_candidate, 2, True)
                with self.assertRaises(AssertionError):
                    check_budget({**self.single, field: changed_candidate[field]}, changed_candidate, 2, True)


if __name__ == "__main__":
    unittest.main()
