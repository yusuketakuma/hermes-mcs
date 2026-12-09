#!/usr/bin/env python3
"""公開tagの台帳初期schemaを合成fixtureとして抽出する。"""

import argparse
import hashlib
import io
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tarfile
import tempfile


ROOT = Path(__file__).resolve().parents[2]
TAG = re.compile(r"v[0-9]+\.[0-9]+\.[0-9]+")
SCHEMA = re.compile(r"^SCHEMA_VERSION = ([0-9]+)$", re.MULTILINE)


def git(*args):
    return subprocess.check_output(["git", "-C", str(ROOT), *args])


def extract_archive(archive, destination):
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        tar.extractall(destination, filter="data")


def extract_shape(tag, output):
    if not TAG.fullmatch(tag):
        raise ValueError("公開tag vX.Y.Z を指定してください")
    commit = git("rev-parse", f"{tag}^{{}}").decode().strip()
    archive = git("archive", tag, "mcs")
    with tempfile.TemporaryDirectory() as temporary:
        extract_archive(archive, temporary)
        archived = Path(temporary) / "mcs"
        ledger_source = (archived / "core" / "ledger.py").read_text(encoding="utf-8")
        match = SCHEMA.search(ledger_source)
        if match is None:
            raise ValueError("archived ledger.py に SCHEMA_VERSION がありません")
        schema_version = int(match[1])
        sys.path.insert(0, str(archived))
        try:
            import _mcs_path  # noqa: F401 - archived flat import roots
            import ledger_schema
        finally:
            sys.path.remove(str(archived))

        db = sqlite3.connect(":memory:")
        try:
            ledger_schema.initialize(db, schema_version=schema_version)
            rows = db.execute(
                "SELECT type,name,sql FROM sqlite_master WHERE sql IS NOT NULL "
                "AND name NOT LIKE 'sqlite_%' AND name NOT GLOB 'messages_fts_*'"
            ).fetchall()
        finally:
            db.close()

    body = "".join(sql.rstrip().rstrip(";") + ";\n\n" for _, _, sql in rows)
    body += f"PRAGMA user_version = {schema_version};\n"
    text = (f"-- Audit-only schema from the exact {tag} tag {commit} on an empty in-memory DB.\n\n"
            + body)
    output.write_text(text, encoding="utf-8")
    print(" ".join([
        f"tag={tag}", f"commit={commit}", f"schema={schema_version}",
        f"objects={len(rows)}", f"sha256={hashlib.sha256(text.encode()).hexdigest()}",
    ]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="抽出する公開tag（vX.Y.Z）")
    parser.add_argument("output", type=Path, help="書き出す shape-N.sql")
    args = parser.parse_args()
    extract_shape(args.tag, args.output)


if __name__ == "__main__":
    main()
