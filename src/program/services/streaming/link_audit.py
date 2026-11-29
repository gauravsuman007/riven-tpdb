"""Every night: find releases TorBox has deleted and send them again, SLOWLY.

HOW IT STAYS WITHIN TORBOX'S LIMITS (60 requests a minute, 60 new torrents an
hour, a small cap on active downloads):

* The whole library is checked from ONE listing of the account (a few pages),
  not a link request per file. A healthy library costs a handful of requests.
* Releases are sent one at a time, ``spacing_minutes`` apart, at most
  ``max_per_run`` a night and only inside ``window_hours``.
* Nothing is sent while ``max_active_downloads`` downloads are running, so a
  title requested by a person still finds a free slot.
* When TorBox stops answering, the pauses double; after a few failures in a
  row the run ends and the next night starts again.

What is deleted or changed follows ``recache``'s rule: only on TorBox's own
statement that the files are gone. A listing that comes back empty or partial
ends the run before anything is touched.
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from program.services.streaming.library_health import (
    PENDING,
    REDOWNLOADING,
    LibraryHealth,
    library_health,
)
from program.services.streaming.recache import Recacher, is_gone, recacher

#: A release sent again that is STILL gone is not worth sending nightly.
RESEND_AFTER = 7 * 24 * 60 * 60
#: Gap between any two lookups, far inside TorBox's one-a-second.
LOOKUP_GAP = 5.0
#: TorBox not answering: how long to stand back, doubling, and when to give up.
BACKOFF = (5 * 60, 10 * 60, 20 * 60, 40 * 60)


def torrent_id_of(link: str | None) -> str | None:
    found = re.match(r"torbox://(\d+)[/:]", link or "")
    return found[1] if found else None


def running_downloads(torrents: dict[str, dict]) -> int:
    return sum(1 for t in torrents.values() if t.get("active") and not t.get("download_finished"))


def library_releases() -> list[dict[str, Any]]:
    """One row per TorBox torrent the library points at."""

    from program.db.db import db_session
    from program.media.media_entry import MediaEntry

    releases: dict[str, dict[str, Any]] = {}

    with db_session() as session:
        rows = session.query(MediaEntry).filter(MediaEntry.provider == "torbox").all()

        for entry in rows:
            torrent_id = torrent_id_of(entry.download_url)

            if torrent_id is None:
                continue

            title = entry.media_item.log_string if entry.media_item else entry.original_filename
            release = releases.setdefault(
                torrent_id,
                {"torrent_id": torrent_id, "filename": entry.original_filename, "title": title, "files": 0},
            )
            release["files"] += 1

    return list(releases.values())


class LinkAudit:
    def __init__(
        self,
        repairer: Recacher = recacher,
        report_path: Path | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] = time.time,
        releases: Callable[[], list[dict[str, Any]]] = library_releases,
        health: LibraryHealth = library_health,
    ) -> None:
        self.health = health
        self.repairer = repairer
        self.report_path = report_path
        self.releases = releases
        self.clock = clock
        self._stop = threading.Event()
        self._sleep = sleep or (lambda seconds: self._stop.wait(seconds) and None)
        self._running = threading.Lock()
        self.report: dict[str, Any] = {}

    # -- reporting ----------------------------------------------------------

    def _save(self, **values: Any) -> None:
        self.report.update(values, updated_at=datetime.now().isoformat(timespec="seconds"))

        if self.report_path is None:
            return

        try:
            self.report_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.report_path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.report, indent=1, ensure_ascii=False))
            os.replace(tmp, self.report_path)
        except OSError as e:
            logger.warning(f"Could not save the link audit report: {e}")

    def last_report(self) -> dict[str, Any]:
        if self.report or self.report_path is None:
            return {**self.report, "running": self._running.locked()}

        try:
            return {**json.loads(self.report_path.read_text()), "running": False}
        except (OSError, ValueError):
            return {"running": False}

    def stop(self) -> None:
        self._stop.set()

    # -- the run ------------------------------------------------------------

    def start(self, torbox: Any, settings: Any, dry_run: bool = False) -> bool:
        """Run in a thread of its own: it takes hours and must not hold a scheduler worker."""

        if not self._running.acquire(blocking=False):
            return False

        def work() -> None:
            try:
                self._run(torbox, settings, dry_run)
            except Exception as e:
                from program.services.streaming.playback_url import redact

                logger.warning(f"Link audit stopped: {redact(str(e))}")
                self._save(state="failed", error=redact(str(e)))
            finally:
                self._running.release()

        self._stop.clear()
        threading.Thread(target=work, name="torbox-link-audit", daemon=True).start()

        return True

    def run(self, torbox: Any, settings: Any, dry_run: bool = False) -> dict[str, Any]:
        with self._running:
            self._run(torbox, settings, dry_run)

        return self.report

    def _listing(self, torbox: Any) -> dict[str, dict] | None:
        for wait in (0, *BACKOFF):
            if wait:
                self._sleep(wait)

            if self._stop.is_set():
                return None

            try:
                return torbox.all_torrents()
            except Exception as e:
                logger.warning(f"Link audit: TorBox did not give its list ({type(e).__name__}); backing off")

        return None

    def _run(self, torbox: Any, settings: Any, dry_run: bool) -> None:
        deadline = self.clock() + settings.window_hours * 3600
        self.report = {}
        self._save(
            state="scanning", dry_run=dry_run, started_at=datetime.now().isoformat(timespec="seconds"),
            releases=0, healthy=0, downloading=0, broken=[], sent=[], skipped=[],
        )

        releases = self.releases()
        torrents = self._listing(torbox)

        if torrents is None:
            self._save(state="failed", error="TorBox would not list the account's torrents")
            return

        if releases and not torrents:
            # Far likelier a fault than an account emptied overnight.
            self._save(state="failed", error="TorBox listed no torrents at all; nothing was touched")
            return

        broken: list[dict[str, Any]] = []
        healthy = downloading = 0
        shown: dict[str, str | None] = {}
        known = self.health.torrents()
        sent = {r.get("filename"): r for r in self.repairer.state.all().values()}

        for release in releases:
            torrent = torrents.get(release["torrent_id"])

            if torrent is None:
                # Not in the list: ask about this one directly before believing it.
                self._sleep(LOOKUP_GAP)

                try:
                    torrent = torbox.torrent_listing(release["torrent_id"])
                except Exception:
                    self.report["skipped"].append({**release, "why": "TorBox did not answer about it"})
                    continue

            # Already sent again under a new id that the library is not linked to yet.
            replacement = str((sent.get(release["filename"]) or {}).get("torrent_id") or "")
            coming = torrents.get(replacement) if replacement != release["torrent_id"] else None

            if torrent is None or is_gone(torrent):
                if coming is not None and not is_gone(coming):
                    downloading += 1
                    shown[release["torrent_id"]] = REDOWNLOADING
                else:
                    broken.append(release)
                    shown[release["torrent_id"]] = PENDING
            elif torrent.get("download_present"):
                healthy += 1
                shown[release["torrent_id"]] = None
            else:
                downloading += 1

                # A first download is already shown by the item's own state;
                # one that was flagged is a re-download in progress.
                if known.get(release["torrent_id"]) or release["filename"] in sent:
                    shown[release["torrent_id"]] = REDOWNLOADING

        self.health.update(shown)

        self._save(
            state="repairing" if broken and not dry_run else "done",
            releases=len(releases), healthy=healthy, downloading=downloading,
            broken=[{"title": r["title"], "files": r["files"], "torrent_id": r["torrent_id"]} for r in broken],
        )
        logger.info(
            f"Link audit: {len(releases)} releases, {healthy} fine, {downloading} downloading, {len(broken)} deleted by TorBox"
        )

        if dry_run or not broken:
            return

        self._repair(torbox, settings, broken, torrents, deadline)

    def _repair(self, torbox: Any, settings: Any, broken: list[dict], torrents: dict, deadline: float) -> None:
        # Never-tried first, then the longest ago, so one night's leftovers lead the next.
        def last_sent(release: dict) -> float:
            for record in self.repairer.state.all().values():
                if record.get("filename") == release["filename"]:
                    return float(record.get("sent_at") or 0)

            return 0.0

        queue = sorted(broken, key=last_sent)
        sent = failures = 0
        reason = "done"

        for release in queue:
            if self._stop.is_set():
                reason = "stopped"
                break

            if sent >= settings.max_per_run:
                reason = "reached the nightly limit"
                break

            when = last_sent(release)

            if when and self.clock() - when < RESEND_AFTER:
                self.report["skipped"].append({**release, "why": "already sent this week"})
                self._save()
                continue

            # Wait for a free download slot.
            while self.clock() < deadline and not self._stop.is_set():
                if running_downloads(torrents) < settings.max_active_downloads:
                    break

                self._save(state="waiting for a free TorBox download slot")
                self._sleep(settings.spacing_minutes * 60)
                torrents = self._listing(torbox) or torrents

            if self.clock() >= deadline:
                reason = "the night's window ended"
                break

            self._save(state="repairing", current=release["title"])
            found = self.repairer.check(release["filename"], torbox)

            if found.state == "gone":
                # Deleted from the library since the scan: out of the queue, and
                # neither a failure nor one of tonight's sends.
                self.report["skipped"].append({**release, "why": "deleted from the library"})
                self.report["broken"] = [b for b in self.report.get("broken", []) if b.get("torrent_id") != release["torrent_id"]]
                self._save()
                continue

            if found.state == "unknown":
                failures += 1
                self.report["skipped"].append({**release, "why": found.message})

                if failures > len(BACKOFF):
                    reason = "TorBox kept failing"
                    break

                self._save(state="backing off")
                self._sleep(BACKOFF[failures - 1])
                continue

            failures = 0
            self.report["sent"].append({"title": release["title"], "result": found.state, "message": found.message})
            sent += 1
            self._save()
            logger.info(f"Link audit: {release['title']}: {found.message}")
            self._sleep(settings.spacing_minutes * 60)
            torrents = self._listing(torbox) or torrents

        gone = sum(1 for s in self.report["skipped"] if s.get("why") == "deleted from the library")
        left = len(queue) - len(self.report["sent"]) - gone
        self._save(state="done", finished_because=reason, current=None, not_sent=left)

    # -- linking what has since arrived --------------------------------------

    def link_arrivals(self, torbox: Any) -> int:
        """Point the library at re-sent releases whose files TorBox now lists."""

        linked = 0

        for infohash, record in self.repairer.state.all().items():
            if record.get("linked") or not record.get("filename"):
                continue

            if self.clock() - float(record.get("sent_at") or 0) > RESEND_AFTER:
                continue

            # repair=False: this pass only follows what was already sent.
            self.repairer.check(record["filename"], torbox, repair=False)
            linked += bool((self.repairer.state.get(infohash) or {}).get("linked"))
            self._sleep(LOOKUP_GAP)

        return linked


def _report_path() -> Path | None:
    try:
        from program.utils import data_dir_path

        return Path(data_dir_path) / "torbox_link_audit.json"
    except Exception:
        return None


link_audit = LinkAudit(report_path=_report_path())


def loaded_torbox() -> Any | None:
    from program.services.streaming.playback_url import _provider_service

    service = _provider_service("torbox")

    return getattr(service, "service", service) if service else None
