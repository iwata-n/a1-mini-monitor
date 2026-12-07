"""Paths to the web assets and inspection schemas installed with the package."""
from pathlib import Path

PACKAGE_DIR = Path(__file__).resolve().parent
WEB_DIR = PACKAGE_DIR / "web"


def verdict_schema(first_layer):
    name = "first-layer.schema.json" if first_layer else "verdict.schema.json"
    return PACKAGE_DIR / "schemas" / name
