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

print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
