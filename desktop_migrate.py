"""Import one Cloudflare export into a new desktop database without overwriting it."""
import argparse
from contextlib import closing
import sqlite3
from pathlib import Path

ROOT = Path(__file__).resolve().parent


def migrate(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with target.open("xb"):
        pass
    try:
        with closing(sqlite3.connect(target)) as db:
            db.executescript(source.read_text(encoding="utf-8-sig"))
            db.executescript((ROOT / "cloud/schema.sql").read_text(encoding="utf-8"))
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("Imported database failed integrity verification.")
            if db.execute("PRAGMA foreign_key_check").fetchone():
                raise ValueError("Imported database contains dangling dependencies.")
            counts = {table: db.execute("SELECT count(*) FROM " + table).fetchone()[0]
                      for table in ("task", "dependency", "request_usage", "resource")}
            if not counts["task"]:
                raise ValueError("Export contained no production tasks.")
            return counts
    except BaseException:
        target.unlink()
        raise


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("export", type=Path)
    parser.add_argument("--database", type=Path, default=ROOT / ".private/desktop/studio.sqlite")
    args = parser.parse_args()
    print(migrate(args.export, args.database))
