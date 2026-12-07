"""Local migration regression checks using six wholly synthetic accounts."""

from copy import deepcopy
import json
from pathlib import Path
import stat
import tempfile
import unittest
from unittest.mock import patch

from deployment import prepare_income_accounting as migration


class IncomeMigrationTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(prefix="synthetic-income-migration-")
        self.addCleanup(self.directory.cleanup)
        self.root = Path(self.directory.name)
        self.paths = []
        for index in range(1, 7):
            sub = f"00000000-0000-4000-8000-{index:012d}"
            holding = {"nominalPrincipal": index * 1000, "actualTradeAmount": index * 1020,
                       "avgCost": 98.25, "purchaseDate": "2026-05-15T00:00:00.000Z"}
            if index == 6:
                holding.update(isin="XS3099012406", symbol="FUTLAN 11.88 06/26/28", issuer="SEAZEN GROUP LTD",
                               couponRate=11.88, maturityDate="2028-06-26", purchaseDate="2026-11-09T00:00:00.000Z")
            record = {"userId": sub, "email": f"synthetic{index}@example.com",
                      "createdAt": "2026-01-01T00:00:00Z", "updatedAt": "2026-01-01T00:00:00Z",
                      "holdings": {"BOND": holding}, "watchlist": [], "settings": {"currency": "USD"}}
            path = self.root / "goldrain-dev/portfolios" / sub / "portfolio.json"
            path.parent.mkdir(parents=True)
            path.write_bytes(json.dumps(record, indent=2).replace("\n", "\r\n").encode())
            self.paths.append(path)

    def snapshot(self):
        return {path: path.read_bytes() for path in self.paths if path.exists()}

    @staticmethod
    def change(path, update):
        record = json.loads(path.read_bytes())
        update(record)
        path.write_text(json.dumps(record))

    def assert_no_replacements(self, original):
        self.assertEqual(self.snapshot(), original)
        self.assertFalse((self.root / "build").exists())
        self.assertEqual(list(self.root.rglob("*.income-tmp")), [])

    def test_dry_run_plans_six_without_writing_sources_or_backups(self):
        original = self.snapshot()
        result = migration.migrate(self.root)
        self.assertEqual(result, {"localRecords": 6, "plannedChanges": 6,
                                  "confirmedThrough": "2026-12-06", "applied": False})
        self.assert_no_replacements(original)

    def test_apply_preserves_exact_private_backups_and_only_changes_accounting_and_updated_at(self):
        original = self.snapshot()
        result = migration.migrate(self.root, apply=True)
        self.assertEqual(result["changed"], 6)
        backup = Path(result["backupDirectory"])
        self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o700)
        self.assertEqual(len(list(backup.glob("*.json"))), 6)
        for path, before in original.items():
            saved = backup / f"{path.parent.name}.json"
            self.assertEqual(saved.read_bytes(), before)
            self.assertEqual(stat.S_IMODE(saved.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            old, new = json.loads(before), json.loads(path.read_bytes())
            ledger = new["holdings"]["BOND"].pop("incomeAccounting")
            self.assertEqual(ledger["paymentsConfirmedThrough"], "2026-12-06")
            self.assertEqual(ledger["confirmationSource"], "operator_confirmed_schedule")
            self.assertNotEqual(new["updatedAt"], old["updatedAt"])
            new["updatedAt"] = old["updatedAt"]
            self.assertEqual(new, old)
            expected_count = 0 if old["holdings"]["BOND"].get("isin") == "XS3099012406" else 1
            self.assertEqual(len(ledger["couponPayments"]), expected_count)
            for payment in ledger["couponPayments"]:
                self.assertEqual(payment["scheduledDate"], "2026-09-09")
                self.assertEqual(payment["receivedDate"], "2026-09-09")
                self.assertEqual(payment["status"], "received")
                self.assertTrue(payment["retained"])

    def test_second_apply_is_byte_identical_and_does_not_duplicate_cash_or_backup(self):
        first = migration.migrate(self.root, apply=True)
        original = self.snapshot()
        backups = set((self.root / "build/income-accounting-backups").iterdir())
        second = migration.migrate(self.root, apply=True)
        self.assertEqual(second["changed"], 0)
        self.assertEqual(self.snapshot(), original)
        self.assertEqual(set((self.root / "build/income-accounting-backups").iterdir()), backups)
        self.assertIn(Path(first["backupDirectory"]), backups)
        self.assertEqual(migration.migrate(self.root)["plannedChanges"], 0)

    def test_differing_existing_ledger_stops_before_any_backup_or_write(self):
        def different(record):
            holding = record["holdings"]["BOND"]
            holding["incomeAccounting"] = migration.accounting_for(holding)
            holding["incomeAccounting"]["paymentsConfirmedThrough"] = "2026-12-05"
        self.change(self.paths[-1], different)
        original = self.snapshot()
        with self.assertRaisesRegex(ValueError, "Existing income ledger differs"):
            migration.migrate(self.root, apply=True)
        self.assert_no_replacements(original)

    def test_unsupported_or_conflicting_identity_fails_even_with_an_identical_existing_ledger(self):
        path = self.paths[-1]
        original_record = json.loads(path.read_bytes())
        for updates in ({"isin": "UNKNOWN"}, {"issuer": "Other issuer"}, {"symbol": "OTHER 2028"},
                        {"maturityDate": "2028-06-27"}, {"couponRate": 99}):
            with self.subTest(fields=list(updates)):
                record = deepcopy(original_record)
                holding = record["holdings"]["BOND"]
                holding["incomeAccounting"] = migration.accounting_for(holding)
                holding.update(updates)
                path.write_text(json.dumps(record))
                original = self.snapshot()
                with self.assertRaises(ValueError):
                    migration.migrate(self.root, apply=True)
                self.assert_no_replacements(original)

    def test_missing_account_or_unconfirmed_historical_coupon_is_not_migrated(self):
        self.paths[-1].unlink()
        original = self.snapshot()
        with self.assertRaisesRegex(ValueError, "Exactly six"):
            migration.migrate(self.root, apply=True)
        self.assert_no_replacements(original)

    def test_source_change_detected_before_replacements_preserves_other_files_and_original_backups(self):
        original = self.snapshot()
        changed_path = self.paths[0]
        changed = json.loads(original[changed_path])
        changed["settings"]["theme"] = "external-edit"
        external_bytes = json.dumps(changed).encode()
        read_bytes = Path.read_bytes
        reads = 0
        def concurrent_change(path):
            nonlocal reads
            if path == changed_path:
                reads += 1
                if reads == 2:
                    path.write_bytes(external_bytes)
            return read_bytes(path)
        with patch.object(Path, "read_bytes", new=concurrent_change):
            with self.assertRaisesRegex(ValueError, "changed during preparation"):
                migration.migrate(self.root, apply=True)
        self.assertEqual(changed_path.read_bytes(), external_bytes)
        for path, content in original.items():
            if path != changed_path:
                self.assertEqual(path.read_bytes(), content)
        backups = list((self.root / "build/income-accounting-backups").glob("*/*.json"))
        self.assertEqual(len(backups), 6)
        for backup in backups:
            source = next(path for path in self.paths if path.parent.name == backup.stem)
            self.assertEqual(backup.read_bytes(), original[source])
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
        self.assertEqual(list(self.root.rglob("*.income-tmp")), [])

    def test_a_historical_coupon_without_explicit_confirmation_stops(self):
        self.change(self.paths[-1], lambda record: record["holdings"]["BOND"].update(purchaseDate="2025-07-01"))
        original = self.snapshot()
        with self.assertRaisesRegex(ValueError, "explicit receipt confirmation"):
            migration.migrate(self.root, apply=True)
        self.assert_no_replacements(original)

    def test_symlink_source_is_rejected_without_following_it_for_replacement(self):
        path = self.paths[0]
        target = self.root / "synthetic-source.json"
        path.rename(target)
        path.symlink_to(target)
        original = self.snapshot()
        with self.assertRaisesRegex(ValueError, "symlinks"):
            migration.migrate(self.root, apply=True)
        self.assertTrue(path.is_symlink())
        self.assert_no_replacements(original)


if __name__ == "__main__":
    unittest.main()
