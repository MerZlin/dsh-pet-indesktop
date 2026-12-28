"""Versioned per-pet documents; migration never edits the old configuration."""
from __future__ import annotations

from petcore.storage.todos import MIGRATION_STATUSES, TodoStore

__all__ = ["MIGRATION_STATUSES", "TodoStore"]
