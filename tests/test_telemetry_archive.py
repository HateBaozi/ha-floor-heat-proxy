"""Private JSONL archive ownership, retention, quotas, and crash recovery."""

import base64
from datetime import date, datetime, timedelta
import importlib.util
import json
import math
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


MODULE = Path(__file__).resolve().parents[1] / "custom_components/floor_heat_proxy/telemetry_archive.py"
SPEC = importlib.util.spec_from_file_location("floor_heat_telemetry_archive", MODULE)
archive = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(archive)
ArchiveWriter = archive.ArchiveWriter
ArchiveError = archive.ArchiveError
TODAY = date(2026, 10, 21)


class ArchiveTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "heat"

    def writer(self, **kwargs):
        result = ArchiveWriter(self.directory, **kwargs)
        self.addCleanup(result.close)
        return result

    def path(self, day=TODAY):
        return self.directory / f"floor-heat-{day.isoformat()}.jsonl"

    def rows(self, day=TODAY):
        return [json.loads(line) for line in self.path(day).read_text().splitlines()]

    def test_utf8_json_and_private_permissions(self):
        writer = self.writer()
        result = writer.append({"room": "主卧", "temperature": 21.6}, TODAY)
        self.assertTrue(result["written"])
        self.assertFalse(result["dropped"])
        self.assertIsNone(result["reason"])
        self.assertEqual(result["file"], str(self.path()))
        self.assertEqual(result["bytes"], self.path().stat().st_size)
        self.assertEqual(result["file_bytes"], result["bytes"])
        self.assertIn("主卧", self.path().read_text())
        self.assertEqual(self.rows(), [{"room": "主卧", "temperature": 21.6}])
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(self.path().stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE((self.directory / archive._MARKER).stat().st_mode), 0o600)

    def test_cross_midnight_uses_supplied_local_dates(self):
        writer = self.writer()
        writer.append({"utc": "2026-10-20T15:59:59Z"}, TODAY - timedelta(days=1))
        writer.append({"utc": "2026-10-20T16:00:00Z"}, TODAY)
        self.assertEqual(len(self.rows(TODAY - timedelta(days=1))), 1)
        self.assertEqual(len(self.rows()), 1)

    def test_restart_appends_without_overwriting(self):
        first = self.writer()
        first.append({"n": 1}, TODAY)
        first.close()
        second = self.writer()
        second.append({"n": 2}, TODAY)
        self.assertEqual(self.rows(), [{"n": 1}, {"n": 2}])

    def test_retention_keeps_exact_thirty_days_and_future_files(self):
        writer = self.writer()
        for delta in (-31, -30, -29, -1, 0, 1):
            self.path(TODAY + timedelta(days=delta)).write_bytes(archive._encode({"day": delta}))
        self.assertEqual(writer.cleanup(TODAY), 2)
        self.assertFalse(self.path(TODAY - timedelta(days=30)).exists())
        for delta in (-29, -1, 0, 1):
            self.assertTrue(self.path(TODAY + timedelta(days=delta)).exists())
        self.assertEqual(writer.cleanup(TODAY), 0)

    def test_retention_preserves_invalid_names_unrelated_files_and_directories(self):
        writer = self.writer()
        names = ("other-2020-01-01.jsonl", "floor-heat-2020-01-01.jsonl.bak",
                 "floor-heat-2020-02-30.jsonl", "floor-heat-2020-1-01.jsonl")
        for name in names:
            (self.directory / name).write_text("keep")
        (self.directory / "unrelated").mkdir()
        self.assertEqual(writer.cleanup(TODAY), 0)
        self.assertTrue(all((self.directory / name).exists() for name in names))
        self.assertTrue((self.directory / "unrelated").is_dir())

    def test_nonempty_unmarked_directory_is_never_claimed(self):
        self.directory.mkdir()
        source = self.directory / "existing.txt"
        source.write_text("preserve")
        with self.assertRaises(ArchiveError):
            self.writer()
        self.assertEqual(source.read_text(), "preserve")
        self.assertFalse((self.directory / archive._MARKER).exists())

    def test_empty_directory_can_be_claimed(self):
        self.directory.mkdir(mode=0o755)
        self.writer().append({}, TODAY)
        self.assertEqual(stat.S_IMODE(self.directory.stat().st_mode), 0o700)

    def test_invalid_marker_is_rejected(self):
        self.directory.mkdir()
        (self.directory / archive._MARKER).write_text("some other owner")
        with self.assertRaises(ArchiveError):
            self.writer()

    def test_directory_symlink_is_rejected(self):
        destination = Path(self.temp.name) / "real"
        destination.mkdir()
        self.directory.symlink_to(destination, target_is_directory=True)
        with self.assertRaises(OSError):
            self.writer()
        self.assertEqual(list(destination.iterdir()), [])

    def test_marker_symlink_is_rejected(self):
        self.directory.mkdir()
        destination = Path(self.temp.name) / "marker"
        destination.write_bytes(archive._MARKER_CONTENT)
        (self.directory / archive._MARKER).symlink_to(destination)
        with self.assertRaises(OSError):
            self.writer()

    def test_append_rejects_managed_symlink_without_touching_destination(self):
        writer = self.writer()
        destination = Path(self.temp.name) / "unrelated"
        destination.write_text("preserve")
        self.path().symlink_to(destination)
        with self.assertRaises((OSError, ArchiveError)):
            writer.append({"n": 1}, TODAY)
        self.assertEqual(destination.read_text(), "preserve")

    def test_cleanup_rejects_managed_symlink_and_preserves_target(self):
        writer = self.writer()
        destination = Path(self.temp.name) / "unrelated"
        destination.write_text("preserve")
        self.path(TODAY - timedelta(days=50)).symlink_to(destination)
        with self.assertRaises(ArchiveError):
            writer.cleanup(TODAY)
        self.assertEqual(destination.read_text(), "preserve")
        self.assertTrue(self.path(TODAY - timedelta(days=50)).is_symlink())

    def test_hard_linked_managed_file_is_rejected(self):
        writer = self.writer()
        destination = Path(self.temp.name) / "unrelated"
        destination.write_text("preserve")
        os.link(destination, self.path())
        with self.assertRaises(ArchiveError):
            writer.append({}, TODAY)
        self.assertEqual(destination.read_text(), "preserve")

    def test_daily_quota_accepts_exact_fit_and_counts_drops(self):
        payload = {"n": 1}
        size = len(archive._encode(payload))
        writer = self.writer(max_daily_bytes=size * 2)
        self.assertTrue(writer.append(payload, TODAY)["written"])
        self.assertTrue(writer.append(payload, TODAY)["written"])
        result = writer.append(payload, TODAY)
        self.assertTrue(result["dropped"])
        self.assertEqual(result["reason"], "daily_limit")
        self.assertEqual(result["written_records"], 2)
        self.assertEqual(result["dropped_records"], 1)
        self.assertEqual(result["written_bytes"], size * 2)
        self.assertEqual(result["bytes"], 0)
        self.assertEqual(self.path().stat().st_size, size * 2)
        self.assertTrue(writer.append(payload, TODAY + timedelta(days=1))["written"])

    def test_oversized_record_does_not_create_daily_file(self):
        writer = self.writer(max_daily_bytes=10)
        result = writer.append({"long": "x" * 100}, TODAY)
        self.assertEqual(result["reason"], "daily_limit")
        self.assertFalse(self.path().exists())

    def test_existing_oversized_file_is_preserved(self):
        writer = self.writer(max_daily_bytes=20)
        self.path().write_bytes(b"x" * 21)
        self.assertEqual(writer.append({}, TODAY)["reason"], "daily_limit")
        self.assertEqual(self.path().read_bytes(), b"x" * 21)

    def test_non_json_nonfinite_cyclic_and_non_object_records_are_dropped(self):
        writer = self.writer()
        cyclic = {}
        cyclic["self"] = cyclic
        for value in ([1], None, {"n": math.nan}, {"n": math.inf}, {"n": object()}, cyclic, {"n": "\ud800"}):
            with self.subTest(value_type=type(value).__name__):
                self.assertEqual(writer.append(value, TODAY)["reason"], "invalid_record")
        self.assertFalse(self.path().exists())
        self.assertEqual(writer.dropped_records, 7)

    def test_completed_json_without_newline_is_preserved(self):
        writer = self.writer()
        original = b'{"n": 1}\n{ "n": 2 }'
        self.path().write_bytes(original)
        result = writer.append({"n": 3}, TODAY)
        self.assertTrue(self.path().read_bytes().startswith(original + b"\n"))
        self.assertEqual(self.rows(), [{"n": 1}, {"n": 2}, {"n": 3}])
        self.assertEqual(result["recoveries"][0]["reason"], "missing_newline")

    def test_truncated_tail_is_preserved_inside_recovery_record(self):
        writer = self.writer()
        prefix = b'{ "n": 1 }\n'
        tail = b'{"room":"\xe4\xb8'
        self.path().write_bytes(prefix + tail)
        result = writer.append({"n": 2}, TODAY)
        self.assertTrue(self.path().read_bytes().startswith(prefix))
        rows = self.rows()
        self.assertEqual(rows[0], {"n": 1})
        self.assertEqual(rows[2], {"n": 2})
        recovery = rows[1]["_archive_recovery"]
        self.assertEqual(base64.b64decode(recovery["original_bytes_base64"]), tail)
        self.assertEqual(result["recoveries"][0]["original_bytes"], len(tail))
        self.assertFalse((self.directory / archive._JOURNAL).exists())

    def test_invalid_json_constants_are_quarantined(self):
        writer = self.writer()
        self.path().write_bytes(b'{"n":NaN}')
        writer.append({}, TODAY)
        self.assertIn("_archive_recovery", self.rows()[0])

    def test_tail_repair_that_exceeds_quota_leaves_all_original_bytes(self):
        writer = self.writer(max_daily_bytes=25)
        original = b'{"n":1}\n{"broken":'
        self.path().write_bytes(original)
        result = writer.append({}, TODAY)
        self.assertEqual(result["reason"], "daily_limit")
        self.assertEqual(self.path().read_bytes(), original)
        self.assertFalse((self.directory / archive._JOURNAL).exists())

    def test_journal_temporary_occupancy_is_included_in_daily_quota(self):
        writer = self.writer(max_daily_bytes=250)
        original = b'{"n":1}\n{"broken":'
        self.path().write_bytes(original)
        # The final JSONL alone would fit; its simultaneous recovery journal does not.
        self.assertLess(len(b'{"n":1}\n') + len(writer._recovery_line(b'{"broken":')) + 3, 250)
        self.assertEqual(writer.append({}, TODAY)["reason"], "daily_limit")
        self.assertEqual(self.path().read_bytes(), original)
        self.assertFalse((self.directory / archive._JOURNAL).exists())

    def test_low_disk_drop_preserves_reserve_and_does_not_create_file(self):
        writer = self.writer(min_free_bytes=100)
        usage = SimpleNamespace(f_bavail=102, f_frsize=1, f_bsize=1)
        with patch.object(archive.os, "fstatvfs", return_value=usage):
            result = writer.append({}, TODAY)
        self.assertEqual(result["reason"], "low_disk")
        self.assertFalse(self.path().exists())
        usage.f_bavail = 103
        with patch.object(archive.os, "fstatvfs", return_value=usage):
            self.assertTrue(writer.append({}, TODAY)["written"])

    def test_expired_logs_are_cleaned_before_disk_space_check(self):
        writer = self.writer(min_free_bytes=100)
        old = self.path(TODAY - timedelta(days=30))
        old.write_bytes(b'{"old":true}\n')
        def usage(fd):
            return SimpleNamespace(f_bavail=0 if old.exists() else 200, f_frsize=1, f_bsize=1)
        with patch.object(archive.os, "fstatvfs", side_effect=usage):
            self.assertTrue(writer.append({}, TODAY)["written"])
        self.assertFalse(old.exists())

    def test_low_disk_recovery_preserves_original_tail_without_journal(self):
        writer = self.writer(min_free_bytes=100)
        original = b'{"n":1}\n{"broken":'
        self.path().write_bytes(original)
        usage = SimpleNamespace(f_bavail=200, f_frsize=1, f_bsize=1)
        with patch.object(archive.os, "fstatvfs", return_value=usage):
            self.assertEqual(writer.append({}, TODAY)["reason"], "low_disk")
        self.assertEqual(self.path().read_bytes(), original)
        self.assertFalse((self.directory / archive._JOURNAL).exists())

    def test_recovery_after_crash_between_journal_and_repair(self):
        writer = self.writer()
        self.path().write_bytes(b'{"n":1}\n{"broken":')
        with patch.object(writer, "_recover_journal", side_effect=OSError("power lost")):
            with self.assertRaises(OSError):
                writer.append({"n": 2}, TODAY)
        self.assertTrue((self.directory / archive._JOURNAL).exists())
        writer.close()
        resumed = self.writer()
        result = resumed.append({"n": 3}, TODAY)
        self.assertEqual(self.rows()[0], {"n": 1})
        self.assertEqual(self.rows()[-1], {"n": 3})
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(len(result["recoveries"]), 1)

    def test_partial_journal_write_retries_on_next_append_without_losing_tail(self):
        writer = self.writer()
        original = b'{"n":1}\n{"broken":'
        self.path().write_bytes(original)
        def partial_write(fd, data):
            os.write(fd, data[:17])
            raise OSError("disk write interrupted")
        with patch.object(archive, "_write_all", side_effect=partial_write):
            with self.assertRaises(OSError):
                writer.append({"n": 2}, TODAY)
        self.assertEqual(self.path().read_bytes(), original)
        self.assertFalse((self.directory / archive._JOURNAL).exists())
        self.assertEqual((self.directory / archive._JOURNAL_TMP).stat().st_size, 17)
        result = writer.append({"n": 3}, TODAY)
        self.assertTrue(result["written"])
        rows = self.rows()
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0], {"n": 1})
        self.assertEqual(base64.b64decode(rows[1]["_archive_recovery"]["original_bytes_base64"]), b'{"broken":')
        self.assertEqual(rows[2], {"n": 3})
        self.assertEqual(len(result["recoveries"]), 1)
        self.assertFalse((self.directory / archive._JOURNAL_TMP).exists())
        self.assertFalse((self.directory / archive._JOURNAL).exists())

    def test_partial_journal_write_retries_after_restart_without_duplicate_recovery(self):
        writer = self.writer()
        original = b'{"n":1}\n{"broken":'
        self.path().write_bytes(original)
        def partial_write(fd, data):
            os.write(fd, data[:17])
            raise OSError("power lost")
        with patch.object(archive, "_write_all", side_effect=partial_write):
            with self.assertRaises(OSError):
                writer.append({"n": 2}, TODAY)
        writer.close()
        resumed = self.writer()
        self.assertEqual(self.path().read_bytes(), original)
        self.assertFalse((self.directory / archive._JOURNAL_TMP).exists())
        resumed.append({"n": 3}, TODAY)
        resumed.append({"n": 4}, TODAY)
        rows = self.rows()
        self.assertEqual(len(rows), 4)
        self.assertEqual(sum("_archive_recovery" in row for row in rows), 1)
        self.assertEqual(base64.b64decode(rows[1]["_archive_recovery"]["original_bytes_base64"]), b'{"broken":')

    def test_journal_rename_failure_leaves_original_tail_and_allows_retry(self):
        writer = self.writer()
        original = b'{"n":1}\n{"broken":'
        self.path().write_bytes(original)
        with patch.object(archive.os, "rename", side_effect=OSError("rename interrupted")):
            with self.assertRaises(OSError):
                writer.append({"n": 2}, TODAY)
        self.assertEqual(self.path().read_bytes(), original)
        self.assertFalse((self.directory / archive._JOURNAL).exists())
        self.assertTrue((self.directory / archive._JOURNAL_TMP).exists())
        self.assertTrue(writer.append({"n": 3}, TODAY)["written"])
        self.assertEqual(len(self.rows()), 3)
        self.assertFalse((self.directory / archive._JOURNAL_TMP).exists())

    def test_recovery_after_crash_while_writing_replacement(self):
        writer = self.writer()
        prefix = b'{"n":1}\n'
        tail = b'{"broken":'
        self.path().write_bytes(prefix + tail)
        with patch.object(writer, "_recover_journal", side_effect=OSError("power lost")):
            with self.assertRaises(OSError):
                writer.append({}, TODAY)
        replacement = writer._recovery_line(tail)
        self.path().write_bytes(prefix + replacement[:17])
        writer.close()
        resumed = self.writer()
        resumed.append({"n": 3}, TODAY)
        self.assertEqual(len(self.rows()), 3)
        self.assertEqual(base64.b64decode(self.rows()[1]["_archive_recovery"]["original_bytes_base64"]), tail)

    def test_recovery_never_overwrites_externally_changed_complete_records(self):
        writer = self.writer()
        self.path().write_bytes(b'{"n":1}\n{"broken":')
        with patch.object(writer, "_recover_journal", side_effect=OSError("power lost")):
            with self.assertRaises(OSError):
                writer.append({}, TODAY)
        changed = b'{"n":9}\n{"broken":'
        self.path().write_bytes(changed)
        writer.close()
        with self.assertRaises(ArchiveError):
            self.writer()
        self.assertEqual(self.path().read_bytes(), changed)
        self.assertTrue((self.directory / archive._JOURNAL).exists())

    def test_invalid_journal_preserves_existing_records(self):
        writer = self.writer()
        writer.append({"n": 1}, TODAY)
        writer.close()
        (self.directory / archive._JOURNAL).write_text("{")
        with self.assertRaises(ArchiveError):
            self.writer()
        self.assertEqual(self.rows(), [{"n": 1}])

    def test_journal_symlink_is_rejected(self):
        writer = self.writer()
        writer.close()
        destination = Path(self.temp.name) / "unrelated"
        destination.write_text("preserve")
        (self.directory / archive._JOURNAL).symlink_to(destination)
        with self.assertRaises(OSError):
            self.writer()
        self.assertEqual(destination.read_text(), "preserve")

    def test_temporary_journal_symlink_is_rejected_and_never_removed(self):
        writer = self.writer()
        destination = Path(self.temp.name) / "unrelated"
        destination.write_text("preserve")
        temporary = self.directory / archive._JOURNAL_TMP
        temporary.symlink_to(destination)
        with self.assertRaises(OSError):
            writer.append({}, TODAY)
        self.assertEqual(destination.read_text(), "preserve")
        self.assertTrue(temporary.is_symlink())
        writer.close()
        with self.assertRaises(OSError):
            self.writer()

    def test_temporary_journal_hardlink_is_rejected_and_never_removed(self):
        writer = self.writer()
        destination = Path(self.temp.name) / "unrelated"
        destination.write_text("preserve")
        temporary = self.directory / archive._JOURNAL_TMP
        os.link(destination, temporary)
        with self.assertRaises(ArchiveError):
            writer.append({}, TODAY)
        self.assertEqual(destination.read_text(), "preserve")
        self.assertTrue(temporary.exists())
        writer.close()
        with self.assertRaises(ArchiveError):
            self.writer()

    def test_short_os_writes_are_completed(self):
        writer = self.writer()
        real_write = os.write
        with patch.object(archive.os, "write", side_effect=lambda fd, data: real_write(fd, data[:2])):
            self.assertTrue(writer.append({"n": 12345678}, TODAY)["written"])
        self.assertEqual(self.rows(), [{"n": 12345678}])

    def test_flush_and_close_fsync_completed_files(self):
        writer = self.writer()
        writer.append({}, TODAY)
        with patch.object(archive.os, "fsync", wraps=os.fsync) as sync:
            writer.flush()
            self.assertEqual(sync.call_count, 2)
        writer.close()
        writer.close()

    def test_retention_one_day(self):
        writer = self.writer(retention_days=1)
        self.path(TODAY - timedelta(days=1)).write_bytes(b'{}\n')
        self.assertEqual(writer.cleanup(TODAY), 1)
        writer.append({}, TODAY)
        self.assertTrue(self.path().exists())

    def test_closed_writer_cannot_operate_on_current_working_directory(self):
        writer = self.writer()
        writer.close()
        with self.assertRaises(ArchiveError):
            writer.append({}, TODAY)
        with self.assertRaises(ArchiveError):
            writer.cleanup(TODAY)

    def test_invalid_constructor_and_date_inputs(self):
        for kwargs in ({"retention_days": 0}, {"retention_days": True},
                       {"max_daily_bytes": -1}, {"max_daily_bytes": 1.5},
                       {"min_free_bytes": -1}, {"min_free_bytes": True}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.writer(**kwargs)
        writer = self.writer()
        for invalid in ("2026-10-21", datetime(2026, 10, 21)):
            with self.assertRaises(ValueError):
                writer.append({}, invalid)
            with self.assertRaises(ValueError):
                writer.cleanup(invalid)


if __name__ == "__main__":
    unittest.main()
