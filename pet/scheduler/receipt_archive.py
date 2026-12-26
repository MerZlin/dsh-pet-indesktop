"""Exact replay fences, not task history. Publish fences before removing their full receipts."""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from uuid import uuid4

from .. import platform_facts

log = logging.getLogger(__name__)

_SCHEMA = (
    "CREATE TABLE meta (id TEXT NOT NULL, generation INTEGER NOT NULL)",
    "CREATE TABLE fence (key TEXT PRIMARY KEY, digest TEXT NOT NULL, intent TEXT NOT NULL, "
    "turn TEXT NOT NULL) WITHOUT ROWID",
    "CREATE INDEX fence_intent ON fence(intent)",
    "CREATE INDEX fence_turn ON fence(turn) WHERE turn != ''",
)


@dataclass(frozen=True, slots=True)
class Lookup:
    digest: str | None = None
    same_intent: bool = False
    confirmed: int = 0


class ArchiveUnavailable(RuntimeError):
    pass


class ReceiptArchive:
    def __init__(self, path):
        self.path = path

    def _open(self, *, readonly):
        return sqlite3.connect(self.path.absolute().as_uri() + ("?mode=ro" if readonly else "?mode=rwc"),
                               uri=True, timeout=0.005)

    @staticmethod
    def _check(db, marker):
        rows = db.execute("SELECT id, generation FROM meta LIMIT 2").fetchall()
        if len(rows) != 1:
            raise ArchiveUnavailable("invalid receipt archive header")
        archive_id, generation = rows[0]
        if (not isinstance(archive_id, str) or type(generation) is not int or generation < 1
                or (marker is not None and (marker[0] != archive_id or marker[1] > generation))):
            raise ArchiveUnavailable("receipt archive does not match task definitions")
        return archive_id, generation

    def _exists(self, marker, missing_document):
        try:
            self.path.stat()
        except FileNotFoundError:
            if marker is not None:
                raise ArchiveUnavailable("receipt archive missing") from None
            return False
        if missing_document:
            raise ArchiveUnavailable("task definitions missing beside receipt archive")
        return True

    def lookup(self, marker, *, missing_document, key, intent, turn, full):
        try:
            if not self._exists(marker, missing_document):
                return Lookup()
            with closing(self._open(readonly=True)) as db:
                self._check(db, marker)
                row = db.execute("SELECT digest FROM fence WHERE key=?", (key,)).fetchone()
                if row is not None and (not isinstance(row[0], str) or len(row[0]) != 64):
                    raise ArchiveUnavailable("invalid archived digest")
                alias = db.execute("SELECT 1 FROM fence WHERE intent=? LIMIT 1", (intent,)).fetchone()
                confirmations = sum(k not in full for (k,) in db.execute(
                    "SELECT key FROM fence WHERE turn=? AND turn != ''", (turn,),
                )) if turn else 0
                return Lookup(row[0] if row else None, alias is not None, confirmations)
        except (OSError, sqlite3.Error, ArchiveUnavailable) as exc:
            log.warning("无法核对定时操作归档：%s", type(exc).__name__)
            raise ArchiveUnavailable from exc

    def lookup_exact(self, marker, key):
        try:
            if not self._exists(marker, False):
                return None
            with closing(self._open(readonly=True)) as db:
                self._check(db, marker)
                row = db.execute("SELECT digest FROM fence WHERE key=?", (key,)).fetchone()
                return row[0] if row is not None else None
        except (OSError, sqlite3.Error, ArchiveUnavailable) as exc:
            log.warning("无法核对定时操作归档：%s", type(exc).__name__)
            raise ArchiveUnavailable from exc

    def append(self, marker, rows):
        try:
            exists = self._exists(marker, False)
            if exists:
                return self._append_to(self, marker, rows, create=False)
            temporary = ReceiptArchive(self.path.with_suffix(".staging.tmp"))
            temporary.path.unlink(missing_ok=True)
            temporary.path.with_name(temporary.path.name + "-journal").unlink(missing_ok=True)
            try:
                result = self._append_to(temporary, None, rows, create=True)
                os.replace(temporary.path, self.path)
                if not platform_facts.is_windows():
                    descriptor = os.open(self.path.parent, os.O_RDONLY)
                    try:
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                return result
            finally:
                temporary.path.unlink(missing_ok=True)
        except (OSError, sqlite3.Error, ArchiveUnavailable, KeyError) as exc:
            log.warning("定时操作归档写入失败：%s", type(exc).__name__)
            raise ArchiveUnavailable from exc

    def _append_to(self, archive, marker, rows, *, create):
        with closing(archive._open(readonly=False)) as db, db:
            db.execute("PRAGMA synchronous=EXTRA")
            db.execute("BEGIN IMMEDIATE")
            if create:
                for statement in _SCHEMA:
                    db.execute(statement)
                archive_id, generation = uuid4().hex, 0
                db.execute("INSERT INTO meta VALUES (?, ?)", (archive_id, generation))
            else:
                archive_id, generation = self._check(db, marker)
            entries = ((key, row["digest"], row["intent"], row.get("confirmation_turn", ""))
                       for key, row in rows.items())
            db.executemany("INSERT OR IGNORE INTO fence VALUES (?, ?, ?, ?)", entries)
            generation += 1
            db.execute("UPDATE meta SET generation=?", (generation,))
        return archive_id, generation
