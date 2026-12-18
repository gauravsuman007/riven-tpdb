"""The recycle bin: a deleted title is set aside whole, not forgotten.

WHY A SNAPSHOT TABLE AND NOT A ``deleted`` FLAG
-----------------------------------------------

A flag on ``MediaItem`` would have to be honoured by every query in the
program that lists, counts, scrapes, audits, re-casts or schedules a title --
the library, the state machine, the VFS, the TorBox link audit, the nightly
re-cache pass, the recommendation engine, the Jellyfin surface. Miss one and a
"deleted" title is scraped or re-downloaded in the background, which is exactly
what the bin must never do. A deleted title therefore leaves every one of those
tables, as it always did, and what it was is kept here as one JSON document.

Nothing in the program reads the bin except this module and its routes, so a
binned title cannot be checked, scraped, re-cached or re-downloaded by accident:
there is no row for any of that to find.

WHAT IS KEPT
------------

Every row the title owned, table by table, exactly as stored: the item and its
subclass row, seasons and episodes, filesystem/media entries (so the debrid
provider, torrent id, download URL and original filename), subtitles, local
copies, performers, the streams it had scraped and blacklisted, and which
collection entries pointed at it. Restoring writes the same rows back under the
same ids, so a link, a bookmark or a watch position that named the id works
again.

The TorBox claims (torrent ids and infohashes) are kept too. They are what lets
"empty the bin" finish the job deleting used to do immediately.
"""

from __future__ import annotations

import enum
import threading
from datetime import datetime
from typing import Any

import sqlalchemy as sa
from loguru import logger
from sqlalchemy import JSON, DateTime, Integer, String, select
from sqlalchemy.orm import Mapped, Session, mapped_column

from program.db.base_model import Base
from program.utils.time import utcnow

SNAPSHOT_VERSION = 1


class RecycledItem(Base):
    """One deleted title, set aside."""

    __tablename__ = "RecycledItem"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)

    #: The MediaItem id it had. Restoring reuses it.
    original_id: Mapped[int] = mapped_column(Integer, nullable=False, index=True)
    type: Mapped[str] = mapped_column(String, nullable=False)
    title: Mapped[str | None] = mapped_column(String, nullable=True)
    year: Mapped[int | None] = mapped_column(Integer, nullable=True)
    poster_path: Mapped[str | None] = mapped_column(String, nullable=True)
    tpdb_id: Mapped[str | None] = mapped_column(String, nullable=True, index=True)
    tmdb_id: Mapped[str | None] = mapped_column(String, nullable=True)
    tvdb_id: Mapped[str | None] = mapped_column(String, nullable=True)
    imdb_id: Mapped[str | None] = mapped_column(String, nullable=True)
    #: The release it was playing from, for the list ("what will come back").
    release: Mapped[str | None] = mapped_column(String, nullable=True)

    deleted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, default=utcnow, index=True
    )

    #: ``{"ids": [...], "hashes": [...]}`` -- what TorBox holds for it.
    claims: Mapped[dict | None] = mapped_column(JSON, nullable=True)

    #: ``{"version", "tables": {table: [row, ...]}, "collection_entries": [...]}``
    snapshot: Mapped[dict] = mapped_column(JSON, nullable=False)


# Insert order. Parents before children; the delete cascades handle the reverse.
_TABLES = (
    "MediaItem",
    "Movie",
    "Show",
    "Season",
    "Episode",
    "FilesystemEntry",
    "MediaEntry",
    "SubtitleEntry",
    "LocalCopy",
    "ItemPerformer",
    "Stream",
    "StreamRelation",
    "StreamBlacklistRelation",
)


def _table(name: str) -> sa.Table:
    return Base.metadata.tables[name]


# -- (de)serialising a row ----------------------------------------------------


def _dump(value: Any) -> Any:
    if isinstance(value, datetime):
        return {"$dt": value.isoformat()}

    if isinstance(value, enum.Enum):
        return value.name

    return value


def _load(column: sa.Column, value: Any) -> Any:
    if isinstance(value, dict) and set(value) == {"$dt"}:
        return datetime.fromisoformat(value["$dt"])

    if value is not None and isinstance(column.type, DateTime) and isinstance(value, str):
        return datetime.fromisoformat(value)

    return value


def _rows(session: Session, table: sa.Table, where: Any) -> list[dict[str, Any]]:
    return [{k: _dump(v) for k, v in row._mapping.items()} for row in session.execute(select(table).where(where))]


def _tree_ids(item: Any) -> list[int]:
    ids = [item.id]

    for season in getattr(item, "seasons", None) or []:
        ids.append(season.id)
        ids += [episode.id for episode in season.episodes or []]

    return ids


# -- binning ------------------------------------------------------------------


def snapshot(session: Session, item: Any, claims: dict[str, list[str]] | None = None) -> RecycledItem:
    """Write the bin entry for ``item``. Call BEFORE deleting its rows.

    Added to the session, not committed: the caller commits it in the same
    transaction as the delete, so a title is never in neither place.
    """

    ids = _tree_ids(item)
    tables: dict[str, list[dict[str, Any]]] = {}

    def keep(name: str, where: Any) -> list[dict[str, Any]]:
        rows = _rows(session, _table(name), where)
        tables[name] = rows
        return rows

    keep("MediaItem", _table("MediaItem").c.id.in_(ids))

    for name in ("Movie", "Show", "Season", "Episode"):
        keep(name, _table(name).c.id.in_(ids))

    entries = keep("FilesystemEntry", _table("FilesystemEntry").c.media_item_id.in_(ids))
    entry_ids = [row["id"] for row in entries] or [-1]
    keep("MediaEntry", _table("MediaEntry").c.id.in_(entry_ids))
    keep("SubtitleEntry", _table("SubtitleEntry").c.id.in_(entry_ids))
    keep("LocalCopy", _table("LocalCopy").c.media_item_id.in_(ids))
    keep("ItemPerformer", _table("ItemPerformer").c.media_item_id.in_(ids))

    relations = keep("StreamRelation", _table("StreamRelation").c.parent_id.in_(ids))
    blacklisted = keep("StreamBlacklistRelation", _table("StreamBlacklistRelation").c.media_item_id.in_(ids))
    stream_ids = sorted({row["child_id"] for row in relations} | {row["stream_id"] for row in blacklisted} or {-1})
    keep("Stream", _table("Stream").c.id.in_(stream_ids))

    links = session.execute(
        select(_table("CollectionEntry").c.id).where(_table("CollectionEntry").c.media_item_id.in_(ids))
    ).scalars()

    media = next((row for row in tables["MediaEntry"] if row.get("original_filename")), None)

    row = RecycledItem(
        original_id=item.id,
        type=item.type,
        title=item.title,
        year=item.year,
        poster_path=item.poster_path,
        tpdb_id=item.tpdb_id,
        tmdb_id=item.tmdb_id,
        tvdb_id=item.tvdb_id,
        imdb_id=item.imdb_id,
        release=media["original_filename"] if media else None,
        deleted_at=utcnow(),
        claims=claims or {"ids": [], "hashes": []},
        snapshot={
            "version": SNAPSHOT_VERSION,
            "tables": tables,
            "collection_entries": list(links),
        },
    )
    session.add(row)

    return row


# -- bringing it back ---------------------------------------------------------


class RestoreError(Exception):
    """The title cannot be put back; the message says why."""


def restore(session: Session, recycled: RecycledItem) -> dict[str, Any]:
    """Write the rows back under their old ids and drop the bin entry.

    Returns what the caller needs to finish the job outside the transaction:
    ``{"item_id", "title", "entries": [original_filename, ...], "hashes": [...]}``.
    The caller commits.
    """

    data = recycled.snapshot or {}
    tables: dict[str, list[dict[str, Any]]] = data.get("tables") or {}
    item_rows = tables.get("MediaItem") or []

    if not item_rows:
        raise RestoreError("The saved copy of this title is empty")

    ids = [row["id"] for row in item_rows]
    taken = session.execute(select(_table("MediaItem").c.id).where(_table("MediaItem").c.id.in_(ids))).first()

    if taken:
        raise RestoreError(f"Another title is using id {taken[0]} now")

    if recycled.tpdb_id:
        same = session.execute(
            select(_table("MediaItem").c.id).where(_table("MediaItem").c.tpdb_id == recycled.tpdb_id)
        ).first()

        if same:
            raise RestoreError("This title has been added to the library again already")

    for name in _TABLES:
        rows = tables.get(name) or []

        if not rows:
            continue

        table = _table(name)
        columns = {c.name: c for c in table.columns}

        if name == "Stream":
            present = set(session.execute(select(table.c.id).where(table.c.id.in_([r["id"] for r in rows]))).scalars())
            rows = [r for r in rows if r["id"] not in present]

        if not rows:
            continue

        # Only columns this version of the schema still has: a column dropped
        # since the title was binned must not fail the restore.
        session.execute(
            table.insert(),
            [{k: _load(columns[k], v) for k, v in row.items() if k in columns} for row in rows],
        )

    links = data.get("collection_entries") or []

    if links:
        entry = _table("CollectionEntry")
        session.execute(
            entry.update()
            .where(entry.c.id.in_(links), entry.c.media_item_id.is_(None))
            .values(media_item_id=recycled.original_id)
        )

    media = tables.get("MediaEntry") or []
    hashes = sorted({row["stream_infohash"].lower() for row in media if row.get("stream_infohash")})

    # TorBox cleanup entries for this title are void now.
    forget = {h.lower() for h in (recycled.claims or {}).get("hashes") or []}
    result = {
        "item_id": recycled.original_id,
        "title": recycled.title,
        "type": recycled.type,
        "entries": [
            row["original_filename"]
            for row in media
            if row.get("provider") == "torbox" and row.get("original_filename")
        ],
        "hashes": sorted(forget | set(hashes)),
        "has_files": bool(media),
    }

    session.delete(recycled)

    return result


def release_cleanup(title: str | None, hashes: list[str]) -> None:
    """Take a restored title's pending TorBox clean-up jobs off the list."""

    from program.services.streaming.torbox_cleanup import cleanup

    wanted = {h.lower() for h in hashes}

    with cleanup._lock:  # noqa: SLF001 -- same module family; one writer at a time
        jobs = cleanup.jobs()
        kept = [
            job
            for job in jobs
            if not (wanted & {str(h).lower() for h in job.get("hashes") or []}) and job.get("title") != title
        ]

        if len(kept) != len(jobs):
            cleanup._write(kept)  # noqa: SLF001


def check_availability(entries: list[str]) -> None:
    """Ask TorBox, right now, whether each restored file is still there, and
    put the ones it has dropped back for re-caching.

    Runs on its own thread: TorBox calls are slow and the restore request has
    already done everything the user is waiting for.
    """

    from program.services.streaming.link_audit import loaded_torbox
    from program.services.streaming.recache import recacher

    def run() -> None:
        torbox = loaded_torbox()

        if torbox is None:
            logger.warning("Restored title not checked against TorBox: TorBox is not loaded")
            return

        for original_filename in entries:
            try:
                found = recacher.check(original_filename, torbox)
                logger.info(f"Restored file {original_filename}: {found.state} ({found.message})")
            except Exception as e:  # one bad file must not stop the rest
                logger.warning(f"Could not check restored file {original_filename}: {e}")

    if entries:
        threading.Thread(target=run, name="recycle-restore-check", daemon=True).start()


def purge(recycled: RecycledItem) -> None:
    """Let go of a title for good: give TorBox its downloads back."""

    from program.services.streaming.link_audit import loaded_torbox
    from program.services.streaming.torbox_cleanup import cleanup

    claims = recycled.claims or {}

    cleanup.add(recycled.title or f"item {recycled.original_id}", {
        "ids": list(claims.get("ids") or []),
        "hashes": list(claims.get("hashes") or []),
    })

    if torbox := loaded_torbox():
        cleanup.start(torbox)
