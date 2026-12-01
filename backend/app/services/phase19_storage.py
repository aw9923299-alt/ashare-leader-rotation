"""SQLite boundaries shared by the Phase 19 observation feeds."""

from contextlib import closing, contextmanager
import sqlite3

from deploy.local_docker import no_link


def observer_path(settings, name):
    if name not in ("hard_data.sqlite3", "csi800_lvv_shadow.sqlite3"):
        raise ValueError("Invalid observer database")
    folder = settings.shadow_dir / "observer"
    path = folder / name
    for item in (settings.shadow_dir, folder, path, *(path.with_name(name + suffix)
                 for suffix in ("-wal", "-shm", "-journal"))):
        no_link(item)
    if path.resolve() == settings.database.resolve():
        raise ValueError("Observer database aliases the shadow ledger")
    return path


@contextmanager
def observer_writer(settings, name, schema):
    path = observer_path(settings, name)
    path.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(path, timeout=30)) as db:
        if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
            raise ValueError("Observer database requires WAL")
        db.executescript(schema)
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db
