"""Count local history in explicitly selected, stopped schema-5 stores. Never delete."""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
import sys
import warnings

from src.search_v2.provisional_history_repository import SqliteProvisionalHistoryRepository

_OWNER = "local-user"
_LEGACY_SCHEMA = 5
_LEGACY_CONTENT = "history-content-v1"
_MAX_STORES = 32
_MAX_INPUT_BYTES = 1024 * 1024
_SCHEMA_TABLES = {("provisional_history", "table", 9), ("provisional_history_images", "table", 11)}
_IMAGE_PARENT = ("provisional_history", "history_id", "history_id", "CASCADE")


@dataclass
class _Counts:
    stores: int = 0
    histories: int = 0
    expired: int = 0
    generated_images: int = 0
    thumbnails: int = 0


def _read_paths() -> list[Path]:
    if os.name != "posix" or len(sys.argv) != 1 or sys.stdin.isatty():
        raise ValueError
    raw = sys.stdin.buffer.read(_MAX_INPUT_BYTES + 1)
    if len(raw) > _MAX_INPUT_BYTES:
        raise ValueError
    names = json.loads(raw.decode("utf-8"))
    if type(names) is not list or not 1 <= len(names) <= _MAX_STORES:
        raise ValueError
    paths = []
    for name in names:
        path = Path(name)
        if not path.is_absolute() or str(path) != name or path in paths:
            raise ValueError
        paths.append(path)
    return paths


def _store_state(path: Path) -> tuple[int, ...]:
    if path.resolve(strict=True) != path:
        raise ValueError
    info = path.stat(follow_symlinks=False)
    if (
        not stat.S_ISREG(info.st_mode)
        or info.st_uid != os.geteuid()
        or stat.S_IMODE(info.st_mode) not in {0o400, 0o600}
        or info.st_nlink != 1
        or any(os.path.lexists(f"{path}{suffix}") for suffix in ("-journal", "-wal", "-shm"))
    ):
        raise ValueError
    # SQLite may create WAL sidecars even in mode=ro. Check both format bytes before opening.
    with path.open("rb") as stream:
        header = stream.read(20)
    if not header.startswith(b"SQLite format 3\x00") or header[18:20] != b"\x01\x01":
        raise ValueError
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def _check_schema(db: sqlite3.Connection) -> None:
    if db.execute("PRAGMA user_version").fetchone()[0] != _LEGACY_SCHEMA:
        raise ValueError
    if db.execute("SELECT 1 FROM sqlite_schema WHERE type='trigger' LIMIT 1").fetchone():
        raise ValueError
    tables = {
        (row["name"], row["type"], row["ncol"])
        for row in db.execute("PRAGMA main.table_list")
        if not row["name"].startswith("sqlite_")
    }
    parents = [
        (row["table"], row["from"], row["to"], row["on_delete"])
        for row in db.execute("PRAGMA foreign_key_list(provisional_history_images)")
    ]
    if tables != _SCHEMA_TABLES or parents != [_IMAGE_PARENT]:
        raise ValueError
    # Orphans cannot be attributed to an owner, including after the last parent is gone.
    if db.execute("PRAGMA foreign_key_check").fetchone() is not None:
        raise ValueError


def _check_images(db: sqlite3.Connection, history_id: str) -> None:
    rows = db.execute(
        """
        SELECT position, sha256, body FROM provisional_history_images
        WHERE history_id = ? ORDER BY position
        """,
        (history_id,),
    )
    for position, row in enumerate(rows):
        if row["position"] != position or hashlib.sha256(row["body"]).hexdigest() != row["sha256"]:
            raise ValueError


def _count_store(path: Path, now: datetime, counts: _Counts, seen: set[str]) -> None:
    repo = SqliteProvisionalHistoryRepository(path, read_only=True)
    with repo._connection() as db:
        db.execute("BEGIN")
        _check_schema(db)
        rows = db.execute(
            """
            SELECT history_id, completion_key, locator, completed_at, expires_at,
                   detail_json, detail_sha256
            FROM provisional_history WHERE owner_id = ?
            """,
            (_OWNER,),
        )
        for row in rows:
            key = f"{_OWNER}\0{row['completion_key']}".encode("utf-8")
            if hashlib.sha256(key).hexdigest() != row["history_id"]:
                raise ValueError
            detail = repo._load_detail(db, row)
            # A reader upgrade must not silently expand which generations we count.
            content = detail.history_content
            if content is not None and content.profile != _LEGACY_CONTENT:
                raise ValueError
            _check_images(db, row["history_id"])
            # Browser deletion addresses every configured store with this locator.
            if detail.locator in seen:
                raise ValueError
            seen.add(detail.locator)
            counts.histories += 1
            counts.expired += int(detail.expires_at <= now)
            counts.generated_images += len(detail.reference_images)
            counts.thumbnails += sum(p.thumbnail_png is not None for p in detail.products)
        counts.stores += 1


def _inspect(paths: list[Path]) -> _Counts:
    before = [_store_state(path) for path in paths]
    if len({state[:2] for state in before}) != len(paths):
        raise ValueError
    now = datetime.now(timezone.utc)
    counts = _Counts()
    seen: set[str] = set()
    for path in paths:
        _count_store(path, now, counts, seen)
    if before != [_store_state(path) for path in paths]:
        raise ValueError
    return counts


def main() -> int:
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error")
            counts = _inspect(_read_paths())
    except Exception:
        # The command boundary must not disclose a path, validation input or partial counts.
        print("history_check_failed", file=sys.stderr)
        return 2
    print(json.dumps(asdict(counts)))
    return 1 if counts.histories else 0


if __name__ == "__main__":
    raise SystemExit(main())
