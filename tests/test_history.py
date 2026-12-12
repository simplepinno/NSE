import csv
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from history import import_run
from merge import append_rows
from monitor import build_report


class HistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.run = self.root / "data" / "2026-12-10" / "1016"
        self.run.mkdir(parents=True)
        self.database = self.root / "data" / "history.sqlite3"

    def tearDown(self):
        self.temp.cleanup()

    def write_manifest(self, status="complete", errors=None, api_schemas=None):
        (self.run / "manifest.json").write_text(json.dumps({
            "scraped_at": "2026-12-10T10:16:00+03:00",
            "status": status,
            "errors": errors or [],
            "api_schemas": api_schemas or {},
        }))

    def write_ticker(self, rows):
        path = self.run / "api_v1_ticker.csv"
        with path.open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=[
                "scraped_at", "issuer", "price", "prev_price",
                "today_open", "today_high", "today_low", "volume",
            ])
            writer.writeheader()
            writer.writerows(rows)

    def test_import_is_idempotent_and_flags_bad_ohlc_and_ambiguous_symbols(self):
        self.write_manifest()
        self.write_ticker([
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "KPLC", "price": "8",
             "prev_price": "7", "today_open": "9", "today_high": "8", "today_low": "10",
             "volume": "5"},
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "KPLC", "price": "5",
             "prev_price": "7", "today_open": "5", "today_high": "6", "today_low": "4",
             "volume": "8"},
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "KPLC", "price": "5",
             "prev_price": "7", "today_open": "5", "today_high": "6", "today_low": "4",
             "volume": "8"},
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "EQTY", "price": "200",
             "prev_price": "100", "today_open": "190", "today_high": "205", "today_low": "180",
             "volume": "1"},
        ])

        import_run(self.run, self.database)
        import_run(self.run, self.database)

        connection = sqlite3.connect(self.database)
        try:
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_observations").fetchone()[0], 4)
            codes = {
                row[0] for row in connection.execute("SELECT code FROM quality_issues")
            }
            self.assertIn("invalid_ohlc_range", codes)
            self.assertIn("ambiguous_symbol", codes)
            self.assertIn("duplicate_observation", codes)
            self.assertIn("suspicious_price_movement", codes)
            self.assertEqual(connection.execute(
                "SELECT COUNT(*) FROM analytical_observations"
            ).fetchone()[0], 4)
        finally:
            connection.close()

    def test_incomplete_run_is_recorded_without_analytical_data(self):
        self.write_manifest("failed", ["API timeout"])
        self.write_ticker([
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "EQTY", "price": "10"}
        ])

        result = import_run(self.run, self.database)

        self.assertEqual(result["status"], "failed")
        connection = sqlite3.connect(self.database)
        try:
            self.assertEqual(connection.execute("SELECT status FROM collections").fetchone()[0], "failed")
            self.assertEqual(connection.execute("SELECT COUNT(*) FROM raw_observations").fetchone()[0], 0)
        finally:
            connection.close()

    def test_interrupted_run_is_persisted_as_failed(self):
        self.write_manifest("in_progress")

        result = import_run(self.run, self.database)

        self.assertEqual(result["status"], "failed")
        connection = sqlite3.connect(self.database)
        try:
            status, error_count = connection.execute(
                "SELECT status, error_count FROM collections"
            ).fetchone()
            self.assertEqual((status, error_count), ("failed", 1))
        finally:
            connection.close()

    def test_complete_manifest_without_valid_ticker_data_is_rejected(self):
        self.write_manifest("complete")
        self.write_ticker([])

        result = import_run(self.run, self.database)

        self.assertEqual(result["status"], "failed")
        connection = sqlite3.connect(self.database)
        try:
            self.assertEqual(connection.execute("SELECT status FROM collections").fetchone()[0], "failed")
        finally:
            connection.close()

    def test_isin_separates_same_issuer_instruments_and_types(self):
        self.write_manifest()
        self.write_ticker([
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "KPLC", "price": "8"},
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "KPLC", "price": "5"},
        ])
        path = self.run / "equity_statistics__energy__0.csv"
        with path.open("w", newline="") as file:
            writer = csv.DictWriter(file, fieldnames=[
                "scraped_at", "as_of", "option", "Company", "ISIN Code",
            ])
            writer.writeheader()
            writer.writerows([
                {"as_of": "10-Dec-2026", "option": "ENERGY",
                 "Company": "Kenya Power Ordinary Shares", "ISIN Code": "KE0000000001"},
                {"as_of": "10-Dec-2026", "option": "ENERGY",
                 "Company": "Kenya Power Preference Shares", "ISIN Code": "KE0000000002"},
            ])

        import_run(self.run, self.database)

        connection = sqlite3.connect(self.database)
        try:
            instruments = connection.execute(
                "SELECT isin, instrument_type FROM instruments ORDER BY isin"
            ).fetchall()
            self.assertEqual(instruments, [
                ("KE0000000001", "ordinary_share"),
                ("KE0000000002", "preference_share"),
            ])
            ticker_ids = connection.execute(
                """SELECT instrument_id FROM raw_observations
                   WHERE source_file='api_v1_ticker.csv' ORDER BY row_number"""
            ).fetchall()
            self.assertEqual(ticker_ids, [(None,), (None,)])
        finally:
            connection.close()

    def test_append_rows_does_not_duplicate_a_replayed_snapshot(self):
        output = self.root / "merged.csv"
        rows = [{"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "EQTY", "price": "10"}]

        append_rows(output, rows)
        append_rows(output, rows)

        with output.open(newline="") as file:
            self.assertEqual(len(list(csv.DictReader(file))), 1)

    def test_monitor_reports_candidate_weekday_gaps_and_api_schema_changes(self):
        self.write_manifest(api_schemas={"ticker": ["issuer", "price"]})
        self.write_ticker([
            {"scraped_at": "2026-12-10T10:16:00+03:00", "issuer": "EQTY", "price": "10"}
        ])
        import_run(self.run, self.database)

        second_run = self.root / "data" / "2026-12-14" / "1016"
        second_run.mkdir(parents=True)
        (second_run / "manifest.json").write_text(json.dumps({
            "scraped_at": "2026-12-14T10:16:00+03:00",
            "status": "complete",
            "errors": [],
            "api_schemas": {"ticker": ["issuer", "price", "volume"]},
        }))
        (second_run / "api_v1_ticker.csv").write_text(
            "scraped_at,issuer,price\n2026-12-14T10:16:00+03:00,EQTY,10\n"
        )
        import_run(second_run, self.database)

        report = build_report(self.database)

        self.assertEqual(report["candidate_missing_weekdays"], ["2026-12-11"])
        self.assertEqual(report["api_schema_changes"][0]["added_fields"], ["volume"])


if __name__ == "__main__":
    unittest.main()
