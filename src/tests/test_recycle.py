"""The recycle bin: a deleted title is snapshotted whole and restored exactly.

Runs against SQLite with stand-in tables, because importing the real models
drags in the FUSE-dependent program package. What is under test is the
mechanism in ``program/recycle`` -- every owned row captured, written back
under the same ids, shared streams not duplicated, a taken id refused -- not
the real column list, which the module reads from whatever metadata it is given.
"""

import importlib.util
import sys
import types
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

SRC = Path(__file__).resolve().parents[1]

try:
    import sqlalchemy as sa
    from sqlalchemy import create_engine
    from sqlalchemy.orm import DeclarativeBase, Session
except ImportError:  # pragma: no cover
    print("SKIP: sqlalchemy not installed")
    sys.exit(0)


class _Logger:
    def __getattr__(self, _):
        return lambda *a, **k: None


sys.modules["loguru"] = types.SimpleNamespace(logger=_Logger())  # type: ignore[assignment]


class Base(DeclarativeBase):
    pass


for name, attrs in {
    "program": {"__path__": []},
    "program.db": {"__path__": []},
    "program.db.base_model": {"Base": Base},
    "program.utils": {"__path__": []},
    "program.utils.time": {"utcnow": lambda: datetime.now(timezone.utc)},
}.items():
    module = types.ModuleType(name)
    module.__dict__.update(attrs)
    sys.modules[name] = module

spec = importlib.util.spec_from_file_location("recycle_under_test", SRC / "program/recycle/__init__.py")
recycle = importlib.util.module_from_spec(spec)
sys.modules["recycle_under_test"] = recycle
spec.loader.exec_module(recycle)  # type: ignore[union-attr]

meta = sa.MetaData()
T = {}


def table(name, *columns):
    T[name] = sa.Table(name, meta, *columns)


table("MediaItem", sa.Column("id", sa.Integer, primary_key=True), sa.Column("title", sa.String), sa.Column("type", sa.String), sa.Column("tpdb_id", sa.String), sa.Column("updated", sa.DateTime(timezone=True)))
table("Movie", sa.Column("id", sa.Integer, primary_key=True))
for n in ("Show", "Season", "Episode"):
    table(n, sa.Column("id", sa.Integer, primary_key=True))
table("FilesystemEntry", sa.Column("id", sa.Integer, primary_key=True), sa.Column("media_item_id", sa.Integer), sa.Column("created_at", sa.DateTime(timezone=True)))
table("MediaEntry", sa.Column("id", sa.Integer, primary_key=True), sa.Column("original_filename", sa.String), sa.Column("provider", sa.String), sa.Column("stream_infohash", sa.String), sa.Column("download_url", sa.String))
table("SubtitleEntry", sa.Column("id", sa.Integer, primary_key=True))
table("LocalCopy", sa.Column("id", sa.Integer, primary_key=True), sa.Column("media_item_id", sa.Integer))
table("ItemPerformer", sa.Column("id", sa.Integer, primary_key=True), sa.Column("media_item_id", sa.Integer))
table("Stream", sa.Column("id", sa.Integer, primary_key=True), sa.Column("infohash", sa.String))
table("StreamRelation", sa.Column("id", sa.Integer, primary_key=True), sa.Column("parent_id", sa.Integer), sa.Column("child_id", sa.Integer))
table("StreamBlacklistRelation", sa.Column("id", sa.Integer, primary_key=True), sa.Column("media_item_id", sa.Integer), sa.Column("stream_id", sa.Integer))
table("CollectionEntry", sa.Column("id", sa.Integer, primary_key=True), sa.Column("media_item_id", sa.Integer))

recycle._table = lambda n: T[n]  # type: ignore[attr-defined]

engine = create_engine("sqlite://")
meta.create_all(engine)
Base.metadata.create_all(engine, tables=[recycle.RecycledItem.__table__])

failures = 0


def check(label, ok):
    global failures
    if not ok:
        failures += 1
    print(("PASS" if ok else "FAIL"), label)


when = datetime(2026, 12, 1, 8, 30, tzinfo=timezone.utc)

with Session(engine) as s:
    s.execute(T["MediaItem"].insert(), [{"id": 854, "title": "Pirates", "type": "movie", "tpdb_id": "abc", "updated": when}])
    s.execute(T["Movie"].insert(), [{"id": 854}])
    s.execute(T["FilesystemEntry"].insert(), [{"id": 7, "media_item_id": 854, "created_at": when}])
    s.execute(T["MediaEntry"].insert(), [{"id": 7, "original_filename": "pirates.mkv", "provider": "torbox", "stream_infohash": "0DE8", "download_url": "https://x/1"}])
    s.execute(T["Stream"].insert(), [{"id": 1, "infohash": "0de8"}, {"id": 2, "infohash": "shared"}])
    s.execute(T["StreamRelation"].insert(), [{"id": 1, "parent_id": 854, "child_id": 1}, {"id": 2, "parent_id": 854, "child_id": 2}])
    s.execute(T["CollectionEntry"].insert(), [{"id": 5, "media_item_id": 854}])
    s.commit()

    item = SimpleNamespace(id=854, type="movie", title="Pirates", year=2005, poster_path=None, tpdb_id="abc", tmdb_id=None, tvdb_id=None, imdb_id=None, seasons=[])
    row = recycle.snapshot(s, item, {"ids": ["83586950"], "hashes": ["0de8"]})
    s.flush()

    snap = row.snapshot["tables"]
    check("item row kept", snap["MediaItem"][0]["title"] == "Pirates")
    check("debrid entry kept", snap["MediaEntry"][0]["download_url"] == "https://x/1")
    check("streams kept", {r["id"] for r in snap["Stream"]} == {1, 2})
    check("release shown", row.release == "pirates.mkv")
    check("collection link remembered", row.snapshot["collection_entries"] == [5])

    # What deleting does: rows go, collection link is nulled, shared stream survives.
    for n in ("Movie", "MediaEntry", "FilesystemEntry", "StreamRelation", "MediaItem"):
        s.execute(T[n].delete())
    s.execute(T["Stream"].delete().where(T["Stream"].c.id == 1))
    s.execute(T["CollectionEntry"].update().values(media_item_id=None))
    s.commit()

    done = recycle.restore(s, s.get(recycle.RecycledItem, row.id))
    s.commit()

    back = s.execute(sa.select(T["MediaItem"])).mappings().all()
    check("same id back", [r["id"] for r in back] == [854])
    check("datetime survives", back[0]["updated"] is not None and back[0]["updated"].year == 2026)
    check("entry back", s.execute(sa.select(T["MediaEntry"].c.original_filename)).scalar() == "pirates.mkv")
    check("streams not duplicated", s.execute(sa.select(sa.func.count()).select_from(T["Stream"])).scalar() == 2)
    check("relations back", s.execute(sa.select(sa.func.count()).select_from(T["StreamRelation"])).scalar() == 2)
    check("collection relinked", s.execute(sa.select(T["CollectionEntry"].c.media_item_id)).scalar() == 854)
    check("bin entry gone", s.get(recycle.RecycledItem, row.id) is None)
    check("torbox files to check", done["entries"] == ["pirates.mkv"] and done["has_files"])
    check("hashes carried", "0de8" in done["hashes"])

    # Restoring over a taken id is refused, not merged.
    again = recycle.snapshot(s, item, None)
    s.flush()
    try:
        recycle.restore(s, again)
        check("taken id refused", False)
    except recycle.RestoreError:
        check("taken id refused", True)

print("failures:", failures)
sys.exit(1 if failures else 0)
