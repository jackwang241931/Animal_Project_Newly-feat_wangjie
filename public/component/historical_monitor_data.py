"""Shared, paged historical monitor rows for analysis and the data table."""

from __future__ import annotations

import json
import math
import sqlite3
import tempfile
from contextlib import closing
from datetime import date, datetime
from pathlib import Path

from PyQt6.QtCore import QObject, pyqtSignal

from public.util.epoch_display import SENSOR_STATUS_TITLE, sensor_status_display_value


class HistoricalMonitorTable:
    """Disk-backed copy of Excel rows; the original workbook is never edited."""

    def __init__(self, source_path: str):
        self.source_path = str(Path(source_path).resolve())
        self._directory = tempfile.TemporaryDirectory(prefix="animal-history-")
        self.db_path = str(Path(self._directory.name) / "rows.db")
        self.headers: list[str] = []
        self._columns: dict[tuple[str, int], int] = {}
        self._sheet_columns: dict[tuple[str, ...], list[int]] = {}
        self.counts: dict[int, int] = {}

    def create(self, connection: sqlite3.Connection) -> None:
        connection.execute(
            "CREATE TABLE history_rows (id INTEGER PRIMARY KEY, channel INTEGER, "
            "sample_time REAL, payload TEXT NOT NULL)"
        )

    @staticmethod
    def _value(value):
        if isinstance(value, (date, datetime)):
            return value.isoformat(sep=" ") if isinstance(value, datetime) else value.isoformat()
        if isinstance(value, float) and not math.isfinite(value):
            return None
        return value

    def append(self, connection, channel, headers, row, timestamp) -> None:
        key = tuple(headers)
        if key not in self._sheet_columns:
            occurrences = {}
            indexes = []
            for title in headers:
                title = str(title)
                if title == "传感器状态码":
                    title = SENSOR_STATUS_TITLE
                occurrences[title] = occurrences.get(title, 0) + 1
                column_key = (title, occurrences[title])
                if column_key not in self._columns:
                    self._columns[column_key] = len(self.headers)
                    self.headers.append(title)
                indexes.append(self._columns[column_key])
            self._sheet_columns[key] = indexes
        payload = {}
        for index, column in enumerate(self._sheet_columns[key]):
            value = self._value(row[index] if index < len(row) else None)
            if self.headers[column] == SENSOR_STATUS_TITLE:
                value = sensor_status_display_value(value)
            payload[str(column)] = value
        # Exported workbooks normally already have this column. Keep channels
        # identifiable in older files that only encode them in sheet names.
        cage_key = ("鼠笼号", 1)
        if cage_key not in self._columns:
            self._columns[cage_key] = len(self.headers)
            self.headers.append(cage_key[0])
        payload.setdefault(str(self._columns[cage_key]), "参考笼" if channel == 0 else channel)
        connection.execute(
            "INSERT INTO history_rows(channel, sample_time, payload) VALUES (?, ?, ?)",
            (channel, timestamp, json.dumps(payload, ensure_ascii=False, default=str, allow_nan=False)),
        )
        self.counts[channel] = self.counts.get(channel, 0) + 1

    def finish(self, connection: sqlite3.Connection) -> None:
        connection.execute("CREATE INDEX history_time ON history_rows(sample_time DESC, id DESC)")
        connection.execute("CREATE INDEX history_channel_time ON history_rows(channel, sample_time DESC, id DESC)")
        connection.commit()

    def count(self, channel=-1) -> int:
        return sum(self.counts.values()) if channel in (-1, None) else self.counts.get(channel, 0)

    def rows(self, channel=-1, *, limit=None, offset=0):
        """Stream all matching rows, or just the requested display page."""
        sql = "SELECT payload FROM history_rows"
        args = []
        if channel not in (-1, None):
            sql += " WHERE channel=?"
            args.append(channel)
        sql += " ORDER BY sample_time DESC, id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args.extend((int(limit), int(offset)))
        uri = Path(self.db_path).as_uri() + "?mode=ro"
        with closing(sqlite3.connect(uri, uri=True)) as connection:
            for (payload,) in connection.execute(sql, args):
                values = json.loads(payload)
                yield tuple(values.get(str(index)) for index in range(len(self.headers)))


class HistoricalMonitorSource(QObject):
    """GUI-owned selection shared by the two pages, including loading state."""

    changed = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.phase = "idle"
        self.path = ""
        self.error = ""
        self.table: HistoricalMonitorTable | None = None

    def loading(self, path: str) -> None:
        self.phase, self.path, self.error, self.table = "loading", str(path), "", None
        self.changed.emit()

    def ready(self, table: HistoricalMonitorTable) -> None:
        self.phase, self.path, self.error, self.table = "ready", table.source_path, "", table
        self.changed.emit()

    def failed(self, path: str, error: str) -> None:
        self.phase, self.path, self.error, self.table = "failed", str(path), str(error), None
        self.changed.emit()

    def clear(self) -> None:
        self.phase, self.path, self.error, self.table = "idle", "", "", None
        self.changed.emit()
