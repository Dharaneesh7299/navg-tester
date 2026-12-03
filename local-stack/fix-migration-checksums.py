#!/usr/bin/env python3
"""Catch the local database up with migration files that changed after it ran them (e.g. after a rebase).

The apps refuse to start when a migration file's checksum differs from the one stored in
<schema>.schema_migrations ("Fail: booking.sql  expected: <old checksum>"). Generated migrations only
ever grow at the end, so for each such file this runs just the lines added since the version the
database ran, then stores the new checksum. Files the database never ran are left alone: the app runs
them itself on start.

    ./fix-migration-checksums.py 58845f404c            # show what it would do (old commit = the one the DB was built from)
    ./fix-migration-checksums.py 58845f404c --apply    # do it

Run it with the local stack's Postgres up (port 5434).
"""
import base64
import hashlib
import os
import subprocess
import sys
from pathlib import Path

REPO = Path.home() / "Documents/namma_yatri/nav-sdk/nammayatri"
PSQL = "/nix/store/41q49skpd13xz917lymq2fnb4mdsympi-postgresql-14.24/bin/psql"
APPS = {"rider-app": "atlas_app", "dynamic-offer-driver-app": "atlas_driver_offer_bpp"}
FOLDERS = ["Backend/dev/migrations-read-only", "Backend/dev/migrations"]
ENV = {**os.environ, "PGPASSWORD": "atlas"}
PSQL_ARGS = [PSQL, "-h", "localhost", "-p", "5434", "-U", "atlas_superuser", "-d", "atlas_dev"]


def local_copy(data: bytes) -> bytes:
    """The file as the app runs it locally: Kernel.Storage.Esqueleto.Migration (stripConcurrentlyForLocal)
    drops CONCURRENTLY from index creation before running and hashing it."""
    return data.replace(b"CREATE INDEX CONCURRENTLY", b"CREATE INDEX").replace(b"CREATE UNIQUE INDEX CONCURRENTLY", b"CREATE UNIQUE INDEX")


def checksum(data: bytes) -> str:
    """The checksum the app stores for a migration file: base64 MD5 of its local copy."""
    return base64.b64encode(hashlib.md5(local_copy(data)).digest()).decode()


def query(sql: str) -> str:
    return subprocess.run(PSQL_ARGS + ["-At", "-c", sql], capture_output=True, text=True, env=ENV, check=True).stdout.strip()


def git(*args) -> bytes:
    return subprocess.run(["git", "-C", str(REPO), *args], capture_output=True, check=True).stdout


def main():
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    old_rev, apply = sys.argv[1], "--apply" in sys.argv
    fixed = skipped = 0
    for app, schema in APPS.items():
        for folder in FOLDERS:
            changed = git("diff", "--name-only", "--diff-filter=M", old_rev, "HEAD", "--", f"{folder}/{app}").decode().split()
            for path in changed:
                name = Path(path).name
                stored = query(f"select checksum from {schema}.schema_migrations where filename = '{name}'")
                new = (REPO / path).read_bytes()
                if not stored or stored == checksum(new):
                    continue  # never ran (the app will run it), or already up to date
                old = git("show", f"{old_rev}:{path}")
                if checksum(old) != stored:
                    print(f"SKIP {schema} {name}: the database ran a version that is not the one at {old_rev}")
                    skipped += 1
                    continue
                if not new.startswith(old):
                    print(f"SKIP {schema} {name}: changed in the middle, not only added to; look at it by hand")
                    skipped += 1
                    continue
                added = local_copy(new[len(old):]).decode()
                statements = [line for line in added.splitlines() if line.strip() and not line.strip().startswith("--")]
                print(f"{'FIX ' if apply else 'WOULD FIX'} {schema} {name}: {len(statements)} new statement(s)")
                for line in statements:
                    print(f"      {line}")
                if apply:
                    # No ON_ERROR_STOP: a column that already exists only prints an error and the rest still runs.
                    subprocess.run(PSQL_ARGS + ["-q", "-c", f"set search_path to {schema}, public;", "-f", "-"],
                                   input=added, text=True, env=ENV)
                    query(f"update {schema}.schema_migrations set checksum = '{checksum(new)}' where filename = '{name}'")
                fixed += 1
    print(f"\n{fixed} file(s) {'fixed' if apply else 'to fix'}, {skipped} skipped."
          + ("" if apply else "  Run again with --apply to do it."))


if __name__ == "__main__":
    main()
