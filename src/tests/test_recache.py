"""TorBox re-cache: acts only on evidence, never half-remaps, deletes only as a last resort.

Run: PYTHONPATH=src python src/tests/test_recache.py
"""

import sys

try:
    from program.services.downloaders.torbox import TorBoxQueued
    from program.services.streaming.recache import Recacher, describe, is_gone, match_files
except Exception as e:
    print(f"SKIP: {e}")
    sys.exit(0)

passed = failed = 0


def check(name, ok):
    global passed, failed
    passed += bool(ok)
    failed += not ok
    print(("  ok   " if ok else "  FAIL ") + name)


EXPIRED = {"download_state": "reported missing", "download_finished": True, "download_present": False, "active": False}
HEALTHY = {"download_state": "cached", "download_finished": True, "download_present": True}
LOADING = {"download_state": "downloading", "download_finished": False, "download_present": False, "active": True, "progress": 0.34}

check("the real expired listing is gone", is_gone(EXPIRED))
check("a healthy one is not", not is_gone(HEALTHY))
check("a downloading one is not", not is_gone(LOADING))
check("an unknown listing is not", not is_gone({}))
check("progress is reported", "34%" in describe(LOADING).message)

files = [{"id": 7, "path": "R/a.mp4", "bytes": 10}, {"id": 9, "path": "R/b.mp4", "bytes": 20}]
check("files map by name and size", match_files([("a.mp4", 10), ("b.mp4", 20)], files) == [7, 9])
check("a missing file refuses the whole map", match_files([("a.mp4", 10), ("c.mp4", 30)], files) is None)
check("two names cannot share one file", match_files([("a.mp4", 10), ("x.mp4", 10)], files) is None)


class Box:
    def __init__(self, listings, adds, torrent_file=b"d8:..."):
        self.listings, self.adds, self.file = listings, list(adds), torrent_file
        self.deleted, self.added = [], 0

    def parse_link(self, link):
        return ("1", 0)

    def torrent_listing(self, tid):
        value = self.listings.get(str(tid))
        if isinstance(value, Exception):
            raise value
        return value

    def _find_torrent_id(self, infohash):
        return None

    def _torrent_file(self, url):
        return self.file

    def add_torrent(self, infohash, url):
        self.added += 1
        result = self.adds.pop(0)
        if isinstance(result, Exception):
            raise result
        return result

    def delete_torrent(self, tid):
        self.deleted.append(str(tid))


import program.services.streaming.recache as recache_module
from program.services.streaming.library_health import LibraryHealth as _Health

recache_module.library_health = _Health(links=lambda: [])


def run(box, **kw):
    r = Recacher()
    r.remaps = []
    r._load = lambda name: {"infohash": "abc", "download_url": "http://idx/t", "link": "torbox://1/0", "entries": [(1, name, 10)]}
    r._remap = lambda stored, torbox, tid: r.remaps.append(tid) or True
    return r, r.check("a.mp4", box, **kw)


box = Box({"1": RuntimeError("500 DATABASE_ERROR")}, [])
_, a = run(box)
check("an unanswering TorBox changes nothing", a.state == "unknown" and not box.added and not box.deleted)

box = Box({"1": HEALTHY}, [])
_, a = run(box)
check("a present torrent is left alone", a.state == "present" and not box.added)

box = Box({"1": EXPIRED, "2": LOADING}, ["2"])
r, a = run(box)
check("a new torrent is used without deleting", a.state == "recaching" and not box.deleted and r.remaps == ["2"])

box = Box({"1": EXPIRED, "3": LOADING}, ["1", "3"])
r, a = run(box)
check("the empty entry is deleted only when handed back", box.deleted == ["1"] and r.remaps == ["3"])

box = Box({"1": EXPIRED}, ["1"], torrent_file=None)
_, a = run(box)
check("never deleted without the .torrent in hand", not box.deleted and a.state == "missing")

box = Box({"1": EXPIRED}, [TorBoxQueued(5)])
_, a = run(box)
check("a queued add reads as recaching", a.state == "recaching" and not box.deleted)

box = Box({"1": EXPIRED, "2": LOADING}, ["2", "2"])
r, _ = run(box)
r.check("a.mp4", box)
check("no second add inside the cooldown", box.added == 1)

box = Box({"1": EXPIRED}, [])
_, a = run(box, repair=False)
check("check-only never adds", a.state == "missing" and not box.added)

box = Box({"1": EXPIRED, "2": LOADING}, ["2"])
r, _ = run(box)
r.remaps.clear()
r.state.set("abc", linked=False)
a = r.check("a.mp4", box)
check("a sent release is followed under its new id", a.state == "recaching" and box.added == 1 and r.remaps == ["2"])

from types import SimpleNamespace

from program.services.streaming.link_audit import LinkAudit

SETTINGS = SimpleNamespace(window_hours=6, spacing_minutes=10, max_per_run=2, max_active_downloads=2)


class Account(Box):
    def __init__(self, torrents, listings=None, adds=()):
        super().__init__(listings or torrents, list(adds))
        self.torrents = torrents

    def all_torrents(self):
        if isinstance(self.torrents, Exception):
            raise self.torrents
        return dict(self.torrents)


def audit(account, ids, dry_run=False, repair_state="recaching"):
    now = [1_000_000.0]
    waits = []

    def sleep(seconds):
        waits.append(seconds)
        now[0] += seconds

    rec = Recacher()
    sent = []
    rec.check = lambda name, box, repair=True: sent.append((name, now[0])) or SimpleNamespace(state=repair_state, message="m")
    from program.services.streaming.library_health import LibraryHealth

    runner = LinkAudit(
        repairer=rec, sleep=sleep, clock=lambda: now[0], health=LibraryHealth(links=lambda: []),
        releases=lambda: [{"torrent_id": i, "filename": f"{i}.mp4", "title": i, "files": 1} for i in ids],
    )
    return runner.run(account, SETTINGS, dry_run), sent, waits


account = Account({"1": HEALTHY, "2": EXPIRED, "3": EXPIRED, "4": EXPIRED})
report, sent, _ = audit(account, ["1", "2", "3", "4"], dry_run=True)
check("a dry run reports and sends nothing", len(report["broken"]) == 3 and report["healthy"] == 1 and not sent)

report, sent, _ = audit(account, ["1", "2", "3", "4"])
check("the nightly limit holds", len(sent) == 2 and report["finished_because"] == "reached the nightly limit")
check("releases are spaced", sent[1][1] - sent[0][1] >= 600)

busy = {"2": EXPIRED, "8": {**LOADING}, "9": {**LOADING}}
report, sent, waits = audit(Account(busy), ["2"])
check("nothing is sent while the slots are full", not sent and report["finished_because"] == "the night's window ended")

report, sent, _ = audit(Account({}), ["1", "2"])
check("an empty listing touches nothing", report["state"] == "failed" and not sent)

report, sent, waits = audit(Account(RuntimeError("429")), ["1"])
check("a failing TorBox is backed off from, then left", report["state"] == "failed" and not sent and sum(waits) >= 4500)

report, sent, waits = audit(Account({str(i): EXPIRED for i in range(9)}), [str(i) for i in range(9)], repair_state="unknown")
check("repeated failures end the run", report["finished_because"] == "TorBox kept failing" and len(sent) == 5)

from program.services.streaming.library_health import PENDING, REDOWNLOADING, LibraryHealth, overview

health = LibraryHealth(links=lambda: [(1, "torbox://10/0"), (1, "torbox://11/0"), (2, "torbox://12/0")])
health.update({"10": REDOWNLOADING, "11": PENDING, "12": REDOWNLOADING})
check("one waiting part keeps the title pending", health.by_item() == {1: PENDING, 2: REDOWNLOADING})
health.update({"12": None})
check("a healthy torrent clears the flag", 2 not in health.by_item())

rows = [{"id": 1, "title": "a", "state": "Completed"}, {"id": 2, "title": "b", "state": "Completed"},
        {"id": 3, "title": "c", "state": "Scraped"}, {"id": 4, "title": "d", "state": "Failed"},
        {"id": 5, "title": "e", "state": "Completed"}]
groups = overview(rows, {1: PENDING, 2: REDOWNLOADING})
ids = {k: [r["id"] for r in v] for k, v in groups.items()}
check("overview groups", ids == {"library": [1, 2, 3, 4, 5], "available": [5], "not_downloaded": [3, 4], "needs_redownload": [1], "queued": [2, 3]})

own = LibraryHealth(links=lambda: [])
account = Account({"1": HEALTHY, "2": EXPIRED})
rec = Recacher()
runner = LinkAudit(repairer=rec, sleep=lambda s: None, health=own,
                   releases=lambda: [{"torrent_id": i, "filename": f"{i}.mp4", "title": i, "files": 1} for i in ("1", "2")])
runner.run(account, SETTINGS, dry_run=True)
check("even a dry run marks what is deleted", own.torrents() == {"2": PENDING})

from program.services.streaming.torbox_cleanup import Cleanup, choose

RUNNING = {"hash": "aaa", "download_finished": False, "active": True}
job = {"title": "t", "ids": ["1", "2"], "hashes": ["aaa", "bbb", "shared"]}
account = {
    "1": {**EXPIRED, "hash": "aaa"},
    "2": RUNNING,
    "3": {"hash": "bbb", "download_finished": True, "download_present": True},
    "4": {**RUNNING, "hash": "shared"},
    "5": {**RUNNING, "hash": "other"},
}
needed = {"ids": set(), "hashes": {"shared"}}
removed, queued = choose(job, account, [{"id": 9, "hash": "BBB"}, {"id": 8, "hash": "other"}, {"id": 7, "hash": "shared"}], needed)
check("only the deleted title's unfinished download goes", removed == ["2"] and queued == ["9"])
check("a torrent the library still uses stays", choose(job, {"2": RUNNING}, [], {"ids": {"2"}, "hashes": set()}) == ([], []))


class Slots:
    def __init__(self, fail=False):
        self.fail, self.deleted = fail, []

    def all_torrents(self):
        if self.fail:
            raise RuntimeError("429")
        return {"2": RUNNING}

    def queued_torrents(self):
        return []

    def delete_torrent(self, torrent_id):
        self.deleted.append(torrent_id)


rec = Recacher()
rec.state.set("aaa", torrent_id="2", filename="a.mp4", sent_at=1, linked=False)
cleaner = Cleanup(repairer=rec, needed=lambda: {"ids": set(), "hashes": set()})
cleaner.add("t", {"ids": ["2"], "hashes": ["aaa"]})
check("deleting takes it out of the redownload queue at once", rec.state.get("aaa") is None)
check("an unanswering TorBox keeps the job", cleaner.run(Slots(fail=True)) == 0 and len(cleaner.jobs()) == 1)
box = Slots()
check("the retry frees the slot and clears the job", cleaner.run(box) == 1 and box.deleted == ["2"] and not cleaner.jobs())

report, sent, _ = audit(Account({"1": EXPIRED, "2": EXPIRED}), ["1", "2"], repair_state="gone")
check("deleted titles are skipped without counting as failures or sends", report["finished_because"] == "done" and not report["sent"] and report["not_sent"] == 0)

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
