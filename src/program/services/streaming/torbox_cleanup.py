"""When a title is deleted, stop TorBox working on it.

Two things outlive the database rows: the title's place in the re-download
queue, and a TorBox download that is still running or queued for it -- which
holds one of the plan's few download slots for as long as it sits there.

WHAT IS DELETED ON TORBOX, and nothing else:

* only torrents and queued entries that belong to the deleted title,
* only UNFINISHED ones -- a finished download holds no slot, and its files are
  the account's, not ours to throw away,
* never one that anything still in the library points at or is waiting for
  (releases are shared: a pack can serve several titles).

The job is written to disk before TorBox is asked, so a TorBox outage delays
the cleanup instead of losing it.
"""

from __future__ import annotations

import json
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

from loguru import logger

from program.services.streaming.library_health import library_health, torrent_id_of
from program.services.streaming.recache import Recacher, recacher


def _hashes(*values: Any) -> set[str]:
    return {str(v).lower() for v in values if v}


def claims_of(item: Any, repairer: Recacher = recacher) -> dict[str, list[str]]:
    """Everything on TorBox this item may have a hand in. Call BEFORE deleting."""

    items = [item]

    for season in getattr(item, "seasons", None) or []:
        items += [season, *(season.episodes or [])]

    ids: set[str] = set()
    hashes: set[str] = set()
    filenames: set[str] = set()
    pending = repairer.state.all()

    for one in items:
        for entry in one.filesystem_entries or []:
            if getattr(entry, "provider", None) != "torbox":
                continue

            filenames.add(entry.original_filename)
            hashes |= _hashes(entry.stream_infohash)

            if found := torrent_id_of(entry.download_url):
                ids.add(found)

        hashes |= _hashes(getattr(getattr(one, "active_stream", None), "infohash", None))
        hashes |= _hashes(getattr(one, "downloading_stream_hash", None))

        # A first download that is still waiting has no file yet: the releases
        # it may have asked TorBox for are the item's candidates.
        if not (one.filesystem_entries or []):
            hashes |= _hashes(*[s.infohash for s in (one.streams or [])])

    # Releases sent again, under whatever new id TorBox gave them.
    for infohash, record in pending.items():
        if record.get("filename") in filenames or infohash in hashes:
            hashes.add(infohash)

            if record.get("torrent_id"):
                ids.add(str(record["torrent_id"]))

    return {"ids": sorted(ids), "hashes": sorted(hashes)}


def still_needed() -> dict[str, set[str]]:
    """What the titles that remain point at or are waiting for."""

    from program.db.db import db_session
    from program.media.item import MediaItem
    from program.media.media_entry import MediaEntry

    ids: set[str] = set()
    hashes: set[str] = set()

    with db_session() as session:
        for link, infohash in session.query(MediaEntry.download_url, MediaEntry.stream_infohash).all():
            hashes |= _hashes(infohash)

            if found := torrent_id_of(link):
                ids.add(found)

        for item in session.query(MediaItem).all():
            hashes |= _hashes(getattr(item.active_stream, "infohash", None), item.downloading_stream_hash)

            if not item.filesystem_entries and (item.last_state is None or item.last_state.name not in ("Completed", "Failed", "Paused")):
                hashes |= _hashes(*[s.infohash for s in item.streams])

    return {"ids": ids, "hashes": hashes}


def choose(
    job: dict[str, Any], torrents: dict[str, dict], queued: list[dict], needed: dict[str, set[str]]
) -> tuple[list[str], list[str]]:
    """(torrent ids, queued ids) to delete for this job."""

    ids = set(job.get("ids") or []) - needed["ids"]
    hashes = set(job.get("hashes") or []) - needed["hashes"]
    remove: list[str] = []

    for torrent_id, torrent in torrents.items():
        infohash = str(torrent.get("hash") or "").lower()

        if torrent_id in needed["ids"] or infohash in needed["hashes"]:
            continue

        if torrent_id not in ids and infohash not in hashes:
            continue

        if torrent.get("download_finished") or torrent.get("download_present"):
            continue

        remove.append(torrent_id)

    waiting = [
        str(row.get("id"))
        for row in queued
        if str(row.get("hash") or "").lower() in hashes and row.get("id") is not None
    ]

    return remove, waiting


class Cleanup:
    def __init__(
        self,
        path: Path | None = None,
        repairer: Recacher = recacher,
        needed: Callable[[], dict[str, set[str]]] = still_needed,
    ) -> None:
        self.path = path
        self.repairer = repairer
        self.needed = needed
        self._lock = threading.RLock()
        self._running = threading.Lock()
        self._memory: list[dict] = []

    def jobs(self) -> list[dict]:
        with self._lock:
            if self.path is None:
                return list(self._memory)

            try:
                return json.loads(self.path.read_text())
            except (OSError, ValueError):
                return []

    def _write(self, jobs: list[dict]) -> None:
        with self._lock:
            if self.path is None:
                self._memory = jobs
                return

            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.path.with_suffix(".tmp")
                tmp.write_text(json.dumps(jobs))
                os.replace(tmp, self.path)
            except OSError as e:
                logger.warning(f"Could not save the TorBox cleanup list: {e}")

    def forget(self, job: dict[str, Any]) -> None:
        """Drop the deleted title from the re-download queue, once the rows are gone."""

        needed = self.needed()

        for infohash in job.get("hashes") or []:
            if infohash not in needed["hashes"]:
                self.repairer.state.remove(infohash)

        library_health.update({i: None for i in job.get("ids") or [] if i not in needed["ids"]})

    def add(self, title: str, claims: dict[str, list[str]]) -> None:
        if not claims.get("ids") and not claims.get("hashes"):
            return

        job = {"title": title, **claims}
        self.forget(job)

        with self._lock:
            self._write([*self.jobs(), job])

    def run(self, torbox: Any) -> int:
        """Carry out what is waiting. Returns how many TorBox entries were deleted.
        A job stays on the list until TorBox has done all of it."""

        if not self._running.acquire(blocking=False):
            return 0

        try:
            deleted = 0

            while jobs := self.jobs():
                job = jobs[0]

                try:
                    torrents = torbox.all_torrents()
                    queued = torbox.queued_torrents()
                    # Checked after listing, so a title added meanwhile is respected.
                    remove, waiting = choose(job, torrents, queued, self.needed())

                    for queued_id in waiting:
                        torbox.delete_queued(queued_id)
                        deleted += 1

                    for torrent_id in remove:
                        torbox.delete_torrent(torrent_id)
                        deleted += 1
                        logger.info(f"Removed unfinished TorBox download {torrent_id} of deleted title {job['title']}")
                except Exception as e:
                    from program.services.streaming.playback_url import redact

                    logger.warning(f"TorBox cleanup for {job['title']} will be retried: {redact(str(e))}")
                    break

                with self._lock:
                    self._write([j for j in self.jobs() if j != job])

            return deleted
        finally:
            self._running.release()

    def start(self, torbox: Any) -> None:
        threading.Thread(target=self.run, args=(torbox,), name="torbox-cleanup", daemon=True).start()


def _path() -> Path | None:
    try:
        from program.utils import data_dir_path

        return Path(data_dir_path) / "torbox_cleanup.json"
    except Exception:
        return None


cleanup = Cleanup(_path())
