"""Approved AISI LAB FACTORY brand resource registration (read-only)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

BRAND_ROOT = Path(__file__).resolve().parents[1] / "brand_assets"
REGISTRY_PATH = BRAND_ROOT / "BRAND_REGISTRY.json"
STATIC_BRAND = Path(__file__).with_name("static") / "brand"
OFFICIAL_NAME = "AISI LAB FACTORY"


def registry() -> dict[str, Any]:
    return json.loads(REGISTRY_PATH.read_text(encoding="utf-8"))


def brand_info() -> dict[str, Any]:
    data = registry()
    original = BRAND_ROOT.parents[1] / data["original_path"]
    actual = hashlib.sha256(original.read_bytes()).hexdigest() if original.is_file() else "MISSING"
    return {
        "name": OFFICIAL_NAME,
        "status": data["status"],
        "version": data["version"],
        "original_sha256": data["original_sha256"],
        "original_verified": actual == data["original_sha256"],
        "assets": {
            "light": "/brand/logo-light.png",
            "dark": "/brand/logo-dark.png",
            "symbol": "/brand/symbol-crop.png",
            "favicon": "/brand/favicon.ico",
            "apple_touch": "/brand/apple-touch-icon.png",
        },
    }


def is_brand_asset(name: str) -> bool:
    if not name or "/" in name or name.startswith("."):
        return False
    return (STATIC_BRAND / name).is_file()
