"""Write docs/openapi.json without touching a database.

Run from the repo root: python scripts/export_openapi.py
"""
from __future__ import annotations

import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://postgres@localhost:5432/postgres")
os.environ.setdefault("DB_SCHEMA", "public")

from app.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402


def main() -> None:
    settings = Settings.from_env({"DATABASE_URL": os.environ["DATABASE_URL"],
                                  "DB_SCHEMA": os.environ["DB_SCHEMA"]})
    app = create_app(settings)
    out = ROOT / "docs" / "openapi.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(app.openapi(), ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print("wrote " + str(out))


if __name__ == "__main__":
    main()
