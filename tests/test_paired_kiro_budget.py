import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from sfdc_agent.paired_kiro_budget import (
    PAIRED_KIRO_BUDGET_ENV, PAIRED_KIRO_MAX_CALLS, PairedKiroBudgetError, reserve_paired_kiro_turn,
)


class PairedKiroBudgetTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.env = self.enterContext(patch.dict(os.environ))
        self.env[PAIRED_KIRO_BUDGET_ENV] = str(self.root)
        self.ledger = self.root / "model-turns"

    def test_concurrent_reservations_have_one_shared_ceiling(self):
        def reserve(_):
            try:
                reserve_paired_kiro_turn()
                return "reserved"
            except PairedKiroBudgetError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(reserve, range(PAIRED_KIRO_MAX_CALLS + 8)))
        self.assertEqual(results.count("reserved"), PAIRED_KIRO_MAX_CALLS)
        self.assertEqual(results.count("KIRO_EVAL_BUDGET_EXHAUSTED"), 8)
        self.assertEqual(self.ledger.read_bytes(), b"1\n" * PAIRED_KIRO_MAX_CALLS)

    def test_absent_opt_in_has_no_effect_and_a_malformed_ledger_fails_closed(self):
        self.env.pop(PAIRED_KIRO_BUDGET_ENV)
        reserve_paired_kiro_turn()
        self.assertFalse(self.ledger.exists())
        self.env[PAIRED_KIRO_BUDGET_ENV] = str(self.root)
        self.ledger.touch(mode=0o600)
        self.ledger.write_bytes(b"1\n1")
        with self.assertRaisesRegex(PairedKiroBudgetError, "KIRO_EVAL_BUDGET_INVALID"):
            reserve_paired_kiro_turn()
        self.assertEqual(self.ledger.read_bytes(), b"1\n1")

    def test_rejects_a_shared_or_linked_budget_ledger(self):
        self.root.chmod(0o755)
        with self.assertRaisesRegex(PairedKiroBudgetError, "KIRO_EVAL_BUDGET_INVALID"):
            reserve_paired_kiro_turn()
        self.assertFalse(self.ledger.exists())
        self.root.chmod(0o700)
        other = self.root / "other"
        other.touch(mode=0o600)
        self.ledger.symlink_to(other)
        with self.assertRaisesRegex(PairedKiroBudgetError, "KIRO_EVAL_BUDGET_INVALID"):
            reserve_paired_kiro_turn()
        self.assertEqual(other.read_bytes(), b"")
