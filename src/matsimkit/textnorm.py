"""Normalización Unicode compartida (NFKD) para encabezados y claves.

Única fuente para los helpers que antes estaban duplicados en
`counts._normalize_header`, `activity_assignment._normalize_header`,
`activity_assignment._fold_category` y
`plugin/qgis2matsim/population_settings._fold_field_alias`: puro, stdlib, sin
QGIS/PyQt.
"""
from __future__ import annotations

import unicodedata

__all__ = ["strip_accents", "normalize_key", "normalize_header"]


def strip_accents(text: str) -> str:
    """Quita las marcas combinantes de ``text`` tras descomponer NFKD."""
    decomposed = unicodedata.normalize("NFKD", text or "")
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def normalize_key(value) -> str:
    """Clave comparable: str, sin acentos, sin espacios extremos, minúsculas."""
    return strip_accents(str(value or "")).strip().lower()


def normalize_header(text: str) -> str:
    """Encabezado comparable: sin acentos, minúsculas y solo alfanumérico."""
    return "".join(
        ch for ch in strip_accents(text).lower() if ch.isalnum())
