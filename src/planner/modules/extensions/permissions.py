"""Declarative permissions of the extensions module."""

from __future__ import annotations

__all__ = ["PERMISSIONS"]

PERMISSIONS = frozenset(["ext.read", "ext.install"])
