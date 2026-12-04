"""Self-contained throwaway Postgres for dev and tests.

If DATABASE_URL is set we use it. Otherwise we initialise a private cluster under
./.pgdata (trust auth, localhost only, port 54329) using whatever Postgres binaries we
can find, start it if it is not running, and return its URL. Nothing here touches any
other Postgres installation on the machine.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

PORT = int(os.getenv("NIGHTWATCH_DEV_PGPORT", "54329"))
ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / ".pgdata"


def _find_bin() -> Path:
    override = os.getenv("PG_BIN")
    if override and (Path(override) / _exe("pg_ctl")).exists():
        return Path(override)
    found = shutil.which("pg_ctl")
    if found:
        return Path(found).parent
    for base in (r"C:\Program Files\PostgreSQL", "/usr/lib/postgresql", "/opt/homebrew/opt"):
        b = Path(base)
        if b.exists():
            for cand in sorted(b.glob("**/bin/pg_ctl*"), reverse=True):
                return cand.parent
    raise RuntimeError("Postgres binaries not found; set DATABASE_URL or PG_BIN")


def _exe(name: str) -> str:
    return name + (".exe" if sys.platform == "win32" else "")


def dev_url() -> str:
    return f"postgresql://postgres@127.0.0.1:{PORT}/nightwatch"


def ensure_dev_postgres() -> str:
    """Return a usable DATABASE_URL, starting the private dev cluster if needed."""
    if os.getenv("DATABASE_URL"):
        return os.environ["DATABASE_URL"]
    b = _find_bin()
    if not (DATA / "PG_VERSION").exists():
        DATA.mkdir(parents=True, exist_ok=True)
        subprocess.run([str(b / _exe("initdb")), "-D", str(DATA), "-U", "postgres",
                        "--auth=trust", "-E", "UTF8"], check=True, capture_output=True)
    status = subprocess.run([str(b / _exe("pg_ctl")), "-D", str(DATA), "status"], capture_output=True)
    if status.returncode != 0:
        subprocess.run([str(b / _exe("pg_ctl")), "-D", str(DATA), "-o",
                        f"-p {PORT} -c listen_addresses=127.0.0.1 -c fsync=off -c max_connections=200",
                        "-l", str(DATA / "server.log"), "-w", "start"], check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        # DEVNULL, not pipes: the postgres daemon inherits pipe handles and would block us forever on Windows.
    for _ in range(30):
        r = subprocess.run([str(b / _exe("pg_isready")), "-h", "127.0.0.1", "-p", str(PORT)], capture_output=True)
        if r.returncode == 0:
            break
        time.sleep(0.5)
    subprocess.run([str(b / _exe("createdb")), "-h", "127.0.0.1", "-p", str(PORT), "-U", "postgres", "nightwatch"],
                   capture_output=True)  # ignore "already exists"
    return dev_url()


def stop_dev_postgres() -> None:
    b = _find_bin()
    subprocess.run([str(b / _exe("pg_ctl")), "-D", str(DATA), "-m", "fast", "stop"], capture_output=True)
