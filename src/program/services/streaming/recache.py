"""Put a release back on TorBox after TorBox has thrown its files away.

TorBox expires torrents. The entry stays on the account, marked "reported
missing" with nothing downloaded, and asking it for a link answers HTTP 500
``DATABASE_ERROR``. Nothing noticed: the VFS repair only runs on
``DebridServiceLinkUnavailable``, which the TorBox client never raises, so a
title stayed in the library, "downloaded", and unplayable for good.

This re-adds the SAME release from what was saved when it was first sent --
the infohash, the indexer's link and, for trackers like PornoLab, the
``.torrent`` file itself -- and points the library's entries at the new copy.
It never picks a different release, blacklists a stream or resets an item.

THE ONE RULE: act only on POSITIVE EVIDENCE that the files are gone. A 500, a
429 or an open circuit breaker is also what a TorBox outage looks like, and an
outage must change nothing. The evidence is TorBox's own torrent listing
saying the data is not there. The old entry is deleted only when TorBox will
not take the torrent while it exists, and only with the means to add it again
already in hand.
"""

from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from loguru import logger

from program.services.streaming.library_health import (
    PENDING,
    REDOWNLOADING,
    library_health,
    torrent_id_of,
)

#: A release is not re-added again within this long of the last attempt.
COOLDOWN = 6 * 60 * 60


@dataclass
class Availability:
    #: "present" | "missing" | "recaching" | "unknown"
    state: str
    message: str
    progress: float | None = None


def is_gone(torrent: dict[str, Any]) -> bool:
    """TorBox's listing says it no longer holds this torrent's files."""

    state = str(torrent.get("download_state") or "").lower()

    if torrent.get("download_present"):
        return False

    if "missing" in state or "expired" in state:
        return True

    # Finished once, nothing there now, and not working on it again.
    return bool(torrent.get("download_finished")) and not torrent.get("active")


def describe(torrent: dict[str, Any]) -> Availability:
    if torrent.get("download_present"):
        return Availability("present", "TorBox has the files")

    if is_gone(torrent):
        return Availability("missing", "TorBox no longer has this release's files")

    progress = float(torrent.get("progress") or 0)
    state = str(torrent.get("download_state") or "queued")

    return Availability(
        "recaching",
        f"TorBox is downloading this release again: {progress * 100:.0f}% ({state})",
        progress,
    )


def match_files(wanted: list[tuple[str, int]], files: list[dict[str, Any]]) -> list[int] | None:
    """The new file id for each (filename, size), or None unless ALL match.

    Name and size first; a unique exact size is accepted when the name differs
    (stored names are sometimes normalised). A partial mapping is refused:
    half a release pointed at a new torrent is worse than none.
    """

    ids: list[int] = []

    for name, size in wanted:
        base = PurePosixPath(name).name
        same_name = [f for f in files if PurePosixPath(str(f.get("path") or "")).name == base]
        exact = [f for f in same_name if not size or int(f.get("bytes") or 0) == size]

        if len(exact) != 1:
            exact = [f for f in files if size and int(f.get("bytes") or 0) == size]

        if len(exact) != 1:
            return None

        ids.append(int(exact[0]["id"]))

    return ids if len(set(ids)) == len(ids) else None


class PendingStore:
    """What has been sent back to TorBox and not yet linked into the library.

    ON DISK, because the download takes hours and TorBox lists no files until
    it has them: the new torrent's id is the only thing connecting the two, and
    a restart in between must not lose it (or send the release a second time).
    ``{infohash: {torrent_id, filename, sent_at, linked}}``
    """

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = threading.Lock()
        self._memory: dict[str, dict] = {}

    @property
    def path(self) -> Path | None:
        return self._path

    def all(self) -> dict[str, dict]:
        with self._lock:
            if self._path is None:
                return dict(self._memory)

            try:
                return json.loads(self._path.read_text())
            except (OSError, ValueError):
                return {}

    def get(self, infohash: str) -> dict | None:
        return self.all().get(infohash)

    def remove(self, infohash: str) -> None:
        data = self.all()

        if data.pop(infohash, None) is not None:
            self._write(data)

    def set(self, infohash: str, **values: Any) -> None:
        data = self.all()
        data[infohash] = {**data.get(infohash, {}), **values}
        self._write(data)

    def _write(self, data: dict[str, dict]) -> None:

        with self._lock:
            if self._path is None:
                self._memory = data
                return

            try:
                self._path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self._path.with_suffix(".tmp")
                tmp.write_text(json.dumps(data, indent=1))
                os.replace(tmp, self._path)
            except OSError as e:
                logger.warning(f"Could not save the re-cache state: {e}")


class Recacher:
    def __init__(self, state: PendingStore | None = None) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._guard = threading.Lock()
        self._scheduled: set[str] = set()
        self.state = state or PendingStore()

    # -- what is stored -----------------------------------------------------

    def _load(self, original_filename: str) -> dict[str, Any] | None:
        from program.db.db import db_session
        from program.media.media_entry import MediaEntry

        with db_session() as session:
            entry = session.query(MediaEntry).filter(MediaEntry.original_filename == original_filename).first()

            if not entry or entry.provider != "torbox" or not entry.download_url:
                return None

            item = entry.media_item
            infohash = entry.stream_infohash or (item.active_stream.infohash if item and item.active_stream else None)

            if not infohash:
                return None

            source = next(
                (s for s in (item.streams if item else []) if s.infohash.lower() == infohash.lower()),
                None,
            )
            siblings = (
                session.query(MediaEntry)
                .filter(MediaEntry.media_item_id == entry.media_item_id, MediaEntry.provider == "torbox")
                .all()
            )
            link = entry.download_url
            prefix = link.rsplit("/", 1)[0]

            return {
                "infohash": infohash.lower(),
                "download_url": source.download_url if source else None,
                "link": link,
                # Only the files that came from THIS torrent.
                "entries": [
                    (e.id, e.original_filename, int(e.file_size or 0))
                    for e in siblings
                    if (e.download_url or "").rsplit("/", 1)[0] == prefix
                ],
            }

    def _remap(self, stored: dict[str, Any], torbox: Any, torrent_id: str) -> bool:
        from program.db.db import db_session
        from program.media.media_entry import MediaEntry

        info = torbox.get_torrent_info(torrent_id)
        files = [{"id": f.id, "path": f.path, "bytes": f.bytes} for f in info.files.values()]
        ids = match_files([(name, size) for _, name, size in stored["entries"]], files)

        if ids is None:
            if files:
                logger.warning(f"Re-cached torrent {torrent_id} does not hold the same files; library left unchanged")
            else:
                logger.debug(f"TorBox has not listed the files of torrent {torrent_id} yet")

            return False

        with db_session() as session:
            for (entry_id, _, _), file_id in zip(stored["entries"], ids):
                entry = session.get(MediaEntry, entry_id)

                if entry is None:
                    continue

                link = torbox.build_link(torrent_id, file_id)

                if entry.download_url != link:
                    entry.download_url = link
                    entry.provider_download_id = str(torrent_id)

                entry.unrestricted_url = None

            session.commit()

        return True

    def _record(self, original_filename: str, before: dict[str, Any], found: Availability) -> None:
        """Keep the status the library SHOWS in step with what TorBox said."""

        status = {"missing": PENDING, "recaching": REDOWNLOADING}.get(found.state)

        if found.state not in ("missing", "recaching", "present"):
            return

        after = self._load(original_filename) or before
        old, new = torrent_id_of(before.get("link")), torrent_id_of(after.get("link"))
        changes: dict[str, str | None] = {}

        if old and old != new:
            changes[old] = None

        if new:
            changes[new] = status

        library_health.update(changes)

    # -- the repair ---------------------------------------------------------

    def check(self, original_filename: str, torbox: Any, *, repair: bool = True) -> Availability:
        """Where this file's release stands on TorBox, re-adding it if gone."""

        stored = self._load(original_filename)

        if stored is None:
            return Availability("gone", "No saved TorBox release for this file (it may have been deleted)")

        with self._guard:
            lock = self._locks.setdefault(stored["infohash"], threading.Lock())

        with lock:
            # Re-read under the lock: another caller may just have repointed it,
            # or the title may have been deleted while this one waited.
            stored = self._load(original_filename)

            if stored is None:
                return Availability("gone", "The title was deleted")

            try:
                found = self._check_locked(stored, torbox, repair)
                self._record(original_filename, stored, found)
                return found
            except Exception as e:
                from program.services.streaming.playback_url import redact

                logger.warning(f"Could not check or re-cache {stored['infohash']}: {redact(str(e))}")
                return Availability("unknown", "TorBox is not answering; try again in a minute")

    def _link(self, stored: dict[str, Any], torbox: Any, torrent_id: str) -> bool:
        """Point the library at `torrent_id` if its files are listed."""

        try:
            linked = self._remap(stored, torbox, torrent_id)
        except Exception as e:
            logger.debug(f"Torrent {torrent_id} cannot be linked yet: {type(e).__name__}")
            linked = False

        self.state.set(stored["infohash"], torrent_id=str(torrent_id), linked=linked)

        return linked

    def _check_locked(self, stored: dict[str, Any], torbox: Any, repair: bool) -> Availability:
        infohash = stored["infohash"]
        parsed = torbox.parse_link(stored["link"])
        current_id = str(parsed[0]) if parsed else None
        pending = self.state.get(infohash) or {}
        sent_id = str(pending.get("torrent_id") or "")

        # A release already sent again is followed under its NEW id, even
        # though the library still points at the old, empty one.
        if sent_id and sent_id != current_id:
            fresh = torbox.torrent_listing(sent_id)

            if fresh is not None and not is_gone(fresh):
                if not pending.get("linked"):
                    self._link(stored, torbox, sent_id)

                return describe(fresh)

        listing = torbox.torrent_listing(current_id) if current_id else None

        if listing is None:
            # The stored id is not on the account: perhaps re-added under another
            # (a queued add finishing later), perhaps removed altogether.
            other = torbox._find_torrent_id(infohash)

            if other is not None:
                listing = torbox.torrent_listing(other)

                if listing is not None and not is_gone(listing):
                    self._link(stored, torbox, str(other))
                    return describe(listing)

        if listing is not None and not is_gone(listing):
            if pending and not pending.get("linked") and current_id:
                self._link(stored, torbox, current_id)

            return describe(listing)

        # From here on: TorBox has said the files are gone (or has no such torrent).
        if not repair:
            return Availability("missing", "TorBox no longer has this release's files")

        if time.time() - float(pending.get("sent_at") or 0) < COOLDOWN:
            return Availability("recaching", "This release has already been sent to TorBox again; waiting for it to start")

        url = stored["download_url"]
        # A bare magnet has no trackers; deleting for one could lose a private
        # release for good. Without the .torrent: add alongside, never delete.
        can_delete = not url or url.startswith("magnet:") or torbox._torrent_file(url) is not None

        from program.services.downloaders.torbox import TorBoxQueued

        logger.info(f"TorBox no longer has {infohash}; sending the saved release again")

        try:
            new_id = str(torbox.add_torrent(infohash, url))
            fresh = torbox.torrent_listing(new_id)

            if listing is not None and new_id == current_id and (fresh is None or is_gone(fresh)):
                # TorBox handed back the empty entry instead of starting again.
                if not can_delete:
                    return Availability("missing", "TorBox no longer has the files and the .torrent file is not available")

                torbox.delete_torrent(current_id)
                new_id = str(torbox.add_torrent(infohash, url))
                fresh = torbox.torrent_listing(new_id)
        except TorBoxQueued:
            self.state.set(infohash, sent_at=time.time(), filename=stored["entries"][0][1], torrent_id=None, linked=False)
            return Availability("recaching", "Sent to TorBox again; it is waiting in TorBox's queue")

        self.state.set(infohash, sent_at=time.time(), filename=stored["entries"][0][1], torrent_id=new_id, linked=False)
        self._link(stored, torbox, new_id)

        if fresh is None:
            return Availability("recaching", "Sent to TorBox again; waiting for it to start")

        return describe(fresh)

    def schedule(self, original_filename: str, torbox: Any) -> None:
        """Check in the background after a link failed. One per file at a time."""

        with self._guard:
            if original_filename in self._scheduled:
                return

            self._scheduled.add(original_filename)

        def run() -> None:
            try:
                for _ in range(3):
                    # The failure that brought us here has usually just opened
                    # TorBox's circuit breaker; wait it out.
                    time.sleep(35)

                    if self.check(original_filename, torbox).state != "unknown":
                        break
            finally:
                with self._guard:
                    self._scheduled.discard(original_filename)

        threading.Thread(target=run, name="torbox-recache", daemon=True).start()


def _state_file() -> Path | None:
    try:
        from program.utils import data_dir_path

        return Path(data_dir_path) / "torbox_recache.json"
    except Exception:
        return None


recacher = Recacher(PendingStore(_state_file()))
