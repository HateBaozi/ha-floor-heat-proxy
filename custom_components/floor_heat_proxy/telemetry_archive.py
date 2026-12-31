"""Private, bounded daily JSONL archives; no Home Assistant dependencies.

Every method performs synchronous file I/O and must run in an executor. A single
worker owns each writer. Dates are supplied by the caller in Home Assistant's
local timezone, so this module never depends on the host's timezone.
"""

from __future__ import annotations

import base64
from datetime import date, datetime, timedelta
import hashlib
import json
import os
from pathlib import Path
import re
import stat


_MARKER = ".floor-heat-archive"
_MARKER_CONTENT = b"floor_heat_proxy telemetry archive v1\n"
_JOURNAL = ".floor-heat-recovery.json"
_JOURNAL_TMP = _JOURNAL + ".tmp"
_FILENAME = re.compile(r"floor-heat-(\d{4}-\d{2}-\d{2})\.jsonl\Z")
_READ_SIZE = 64 * 1024


class ArchiveError(ValueError):
    """Unsafe directory/file, or an archive that cannot be recovered safely."""


def _valid_date(value):
    if not isinstance(value, date) or isinstance(value, datetime):
        raise ValueError("local_date must be a datetime.date, not a datetime")
    return value


def _file_date(name):
    match = _FILENAME.fullmatch(name)
    if not match:
        return None
    try:
        return date.fromisoformat(match[1])
    except ValueError:
        return None


def _strict_loads(value):
    def reject_constant(value):
        raise ValueError("nonfinite JSON number")
    return json.loads(value, parse_constant=reject_constant)


def _encode(value):
    return (json.dumps(value, ensure_ascii=False, allow_nan=False,
                       separators=(",", ":")) + "\n").encode("utf-8")


def _write_all(fd, data):
    remaining = memoryview(data)
    while remaining:
        size = os.write(fd, remaining)
        if size == 0:
            raise OSError("zero-length archive write")
        remaining = remaining[size:]


class ArchiveWriter:
    """Append immutable records to a private directory owned by this logger.

    ``append`` returns ``written``, ``dropped``, ``reason``, ``bytes`` (new record
    bytes), ``file``, ``file_bytes``, ``recoveries`` and cumulative counters.
    Invalid records and the daily limit are counted drops; unsafe files and I/O
    errors raise rather than silently discarding diagnostics. ``flush`` fsyncs
    successful writes; ``close`` flushes and releases the pinned directory fd.
    Appends remove expired owned daily files before checking free space. The
    reserve protects other HA data; the daily cap includes temporary recovery
    journal occupancy, so a repair may be refused even when its final file fits.
    """

    def __init__(self, directory, retention_days=30, max_daily_bytes=64 * 1024 * 1024,
                 min_free_bytes=512 * 1024 * 1024):
        if isinstance(retention_days, bool) or not isinstance(retention_days, int) or retention_days < 1:
            raise ValueError("retention_days must be a positive integer")
        if isinstance(max_daily_bytes, bool) or not isinstance(max_daily_bytes, int) or max_daily_bytes < 1:
            raise ValueError("max_daily_bytes must be a positive integer")
        if isinstance(min_free_bytes, bool) or not isinstance(min_free_bytes, int) or min_free_bytes < 0:
            raise ValueError("min_free_bytes must be a nonnegative integer")
        self.directory = Path(directory).absolute()
        self.retention_days = retention_days
        self.max_daily_bytes = max_daily_bytes
        self.min_free_bytes = min_free_bytes
        self.written_records = 0
        self.dropped_records = 0
        self.written_bytes = 0
        self._dirty = set()
        self._pending_recoveries = []
        self._dir_fd = None
        try:
            try:
                self.directory.mkdir(mode=0o700)
            except FileExistsError:
                pass
            self._dir_fd = os.open(self.directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            names = os.listdir(self._dir_fd)
            if _MARKER not in names:
                if names:
                    raise ArchiveError("refusing nonempty directory without archive ownership marker")
                marker = self._open(_MARKER, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
                try:
                    _write_all(marker, _MARKER_CONTENT)
                    os.fsync(marker)
                finally:
                    os.close(marker)
                os.fsync(self._dir_fd)
            else:
                marker = self._open(_MARKER, os.O_RDONLY)
                try:
                    if os.read(marker, len(_MARKER_CONTENT) + 1) != _MARKER_CONTENT:
                        raise ArchiveError("invalid archive ownership marker")
                finally:
                    os.close(marker)
            os.fchmod(self._dir_fd, 0o700)
            self._discard_temporary_journal()
            if _JOURNAL in os.listdir(self._dir_fd):
                self._pending_recoveries.append(self._recover_journal())
        except BaseException:
            if self._dir_fd is not None:
                os.close(self._dir_fd)
                self._dir_fd = None
            raise

    def _open(self, name, flags):
        self._ensure_open()
        # All names are constants or generated from a validated date.
        fd = os.open(name, flags | os.O_NOFOLLOW | os.O_NONBLOCK, 0o600, dir_fd=self._dir_fd)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ArchiveError("managed archive files must be ordinary files with one link")
            os.fchmod(fd, 0o600)
        except BaseException:
            os.close(fd)
            raise
        return fd

    def _ensure_open(self):
        if self._dir_fd is None:
            raise ArchiveError("archive writer is closed")

    def _space_available(self, bytes_needed):
        usage = os.fstatvfs(self._dir_fd)
        free = usage.f_bavail * (usage.f_frsize or usage.f_bsize)
        return free - bytes_needed >= self.min_free_bytes

    def _read(self, fd, size, offset):
        chunks = []
        while size:
            chunk = os.pread(fd, min(size, _READ_SIZE), offset)
            if not chunk:
                break
            chunks.append(chunk)
            offset += len(chunk)
            size -= len(chunk)
        return b"".join(chunks)

    def _prefix_hash(self, fd, length):
        digest = hashlib.sha256()
        offset = 0
        while offset < length:
            chunk = os.pread(fd, min(_READ_SIZE, length - offset), offset)
            if not chunk:
                raise ArchiveError("recovery prefix is missing")
            digest.update(chunk)
            offset += len(chunk)
        return digest.hexdigest()

    def _tail(self, fd, size):
        if not size or os.pread(fd, 1, size - 1) == b"\n":
            return size, b""
        position = size
        while position:
            start = max(0, position - _READ_SIZE)
            chunk = os.pread(fd, position - start, start)
            newline = chunk.rfind(b"\n")
            if newline >= 0:
                offset = start + newline + 1
                return offset, self._read(fd, size - offset, offset)
            position = start
        return 0, self._read(fd, size, 0)

    def _recovery_line(self, tail):
        return _encode({"_archive_recovery": {
            "reason": "incomplete_tail", "original_bytes": len(tail),
            "original_bytes_base64": base64.b64encode(tail).decode("ascii"),
        }})

    def _discard_temporary_journal(self):
        # A journal is authoritative only after its complete content is fsynced
        # and atomically renamed. Until then the original JSONL is untouched.
        # Never unlink a symlink/hardlink or another nonregular managed entry.
        try:
            temporary = self._open(_JOURNAL_TMP, os.O_RDONLY)
        except FileNotFoundError:
            return
        os.close(temporary)
        os.unlink(_JOURNAL_TMP, dir_fd=self._dir_fd)
        os.fsync(self._dir_fd)

    def _publish_journal(self, payload):
        journal = self._open(_JOURNAL_TMP, os.O_WRONLY | os.O_CREAT | os.O_EXCL)
        try:
            _write_all(journal, payload)
            os.fsync(journal)
        finally:
            os.close(journal)
        if _JOURNAL in os.listdir(self._dir_fd):
            raise ArchiveError("refusing to replace an existing recovery journal")
        os.rename(_JOURNAL_TMP, _JOURNAL, src_dir_fd=self._dir_fd, dst_dir_fd=self._dir_fd)
        os.fsync(self._dir_fd)

    def _recover_journal(self):
        journal = self._open(_JOURNAL, os.O_RDONLY)
        try:
            size = os.fstat(journal).st_size
            if size > self.max_daily_bytes * 2 + 4096:
                raise ArchiveError("recovery journal exceeds the configured bound")
            try:
                record = _strict_loads(self._read(journal, size, 0))
                name = record["file"]
                offset = record["prefix_bytes"]
                tail = base64.b64decode(record["tail_base64"], validate=True)
                if (record["version"] != 1 or not _file_date(name)
                        or type(offset) is not int or offset < 0 or not tail
                        or not re.fullmatch(r"[0-9a-f]{64}", record["prefix_sha256"])):
                    raise ValueError("invalid recovery metadata")
                replacement = self._recovery_line(tail)
                if offset + len(replacement) + size > self.max_daily_bytes:
                    raise ValueError("recovery would exceed daily bound")
            except (ValueError, KeyError, TypeError) as err:
                raise ArchiveError("invalid recovery journal") from err
        finally:
            os.close(journal)
        target = self._open(name, os.O_RDWR)
        try:
            target_size = os.fstat(target).st_size
            if target_size + size > self.max_daily_bytes:
                raise ArchiveError("recovery target exceeds daily bound")
            if not self._space_available(max(0, offset + len(replacement) - target_size)):
                raise ArchiveError("insufficient free space to recover archive tail")
            if self._prefix_hash(target, offset) != record["prefix_sha256"]:
                raise ArchiveError("recovery prefix changed; preserving files for inspection")
            suffix = self._read(target, max(0, target_size - offset), offset)
            if suffix != tail and not replacement.startswith(suffix):
                raise ArchiveError("recovery suffix changed; preserving files for inspection")
            os.ftruncate(target, offset)
            os.lseek(target, offset, os.SEEK_SET)
            _write_all(target, replacement)
            os.fsync(target)
        finally:
            os.close(target)
        os.unlink(_JOURNAL, dir_fd=self._dir_fd)
        os.fsync(self._dir_fd)
        return {"file": name, "reason": "incomplete_tail", "original_bytes": len(tail)}

    def _result(self, name, written, reason, byte_count=0, file_bytes=None, recoveries=None):
        if written:
            self.written_records += 1
            self.written_bytes += byte_count
        else:
            self.dropped_records += 1
        return {"written": written, "dropped": not written, "reason": reason,
                "bytes": byte_count, "file": str(self.directory / name),
                "file_bytes": file_bytes, "recoveries": recoveries or [],
                "written_records": self.written_records,
                "dropped_records": self.dropped_records,
                "written_bytes": self.written_bytes}

    def append(self, record, local_date):
        """Append one JSON object; preserve or isolate any unfinished final line."""
        self._ensure_open()
        _valid_date(local_date)
        name = f"floor-heat-{local_date.isoformat()}.jsonl"
        if not isinstance(record, dict):
            return self._result(name, False, "invalid_record")
        try:
            payload = _encode(record)
        except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError):
            return self._result(name, False, "invalid_record")
        if len(payload) > self.max_daily_bytes:
            return self._result(name, False, "daily_limit")
        recoveries = self._pending_recoveries
        self._pending_recoveries = []
        self._discard_temporary_journal()
        if _JOURNAL in os.listdir(self._dir_fd):
            recoveries.append(self._recover_journal())
        self.cleanup(local_date)
        if not self._space_available(len(payload)):
            return self._result(name, False, "low_disk", recoveries=recoveries)
        fd = self._open(name, os.O_RDWR | os.O_CREAT)
        try:
            size = os.fstat(fd).st_size
            if size > self.max_daily_bytes:
                return self._result(name, False, "daily_limit", file_bytes=size, recoveries=recoveries)
            offset, tail = self._tail(fd, size)
            separator = b""
            recovery = None
            if tail:
                try:
                    if not isinstance(_strict_loads(tail), dict):
                        raise ValueError("archive record is not an object")
                    separator = b"\n"
                except (ValueError, UnicodeError, RecursionError):
                    recovery = self._recovery_line(tail)
            final_size = (offset + len(recovery) if recovery else size + len(separator)) + len(payload)
            if final_size > self.max_daily_bytes:
                return self._result(name, False, "daily_limit", file_bytes=size, recoveries=recoveries)
            if recovery:
                journal_payload = _encode({"version": 1, "file": name,
                    "prefix_bytes": offset, "prefix_sha256": self._prefix_hash(fd, offset),
                    "tail_base64": base64.b64encode(tail).decode("ascii")})
                peak_size = max(size, offset + len(recovery)) + len(journal_payload)
                if peak_size > self.max_daily_bytes:
                    return self._result(name, False, "daily_limit", file_bytes=size, recoveries=recoveries)
                if not self._space_available(max(peak_size, final_size) - size):
                    return self._result(name, False, "low_disk", file_bytes=size, recoveries=recoveries)
                self._publish_journal(journal_payload)
                recoveries.append(self._recover_journal())
            elif separator:
                if not self._space_available(len(separator) + len(payload)):
                    return self._result(name, False, "low_disk", file_bytes=size, recoveries=recoveries)
                recoveries.append({"file": name, "reason": "missing_newline", "original_bytes": len(tail)})
            os.lseek(fd, 0, os.SEEK_END)
            _write_all(fd, separator + payload)
            self._dirty.add(name)
            return self._result(name, True, None, len(payload), final_size, recoveries)
        finally:
            os.close(fd)

    def cleanup(self, today):
        """Keep today and the preceding retention_days-1 local dates; keep future files."""
        self._ensure_open()
        _valid_date(today)
        self._discard_temporary_journal()
        if _JOURNAL in os.listdir(self._dir_fd):
            self._pending_recoveries.append(self._recover_journal())
        cutoff = today - timedelta(days=self.retention_days - 1)
        removed = 0
        for name in os.listdir(self._dir_fd):
            file_date = _file_date(name)
            if file_date is None:
                continue
            info = os.stat(name, dir_fd=self._dir_fd, follow_symlinks=False)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise ArchiveError("refusing nonregular or linked managed archive file")
            if file_date < cutoff:
                os.unlink(name, dir_fd=self._dir_fd)
                self._dirty.discard(name)
                removed += 1
        if removed:
            os.fsync(self._dir_fd)
        return removed

    def flush(self):
        """Durably flush completed writes, for the worker's shutdown drain."""
        for name in tuple(self._dirty):
            fd = self._open(name, os.O_RDONLY)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
            self._dirty.discard(name)
        if self._dir_fd is not None:
            os.fsync(self._dir_fd)

    def close(self):
        if self._dir_fd is None:
            return
        try:
            self.flush()
        finally:
            os.close(self._dir_fd)
            self._dir_fd = None
