"""Tests for the TPDB discovery client additions.

Focus is the request-building layer, because that is where the live API fails
silently rather than loudly: TPDB accepts unknown query parameters and returns
an unfiltered page instead of an error. A filter that is quietly dropped looks
exactly like a filter that matched everything, so these tests assert on the
exact URL rather than on response shape.

Run directly: ``python src/tests/test_tpdb_discovery.py``
"""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType
from urllib.parse import parse_qs, urlsplit

SRC = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SRC))


def _load_real(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


api_mod = _load_real("tpdb_api_discovery", SRC / "program" / "apis" / "tpdb_api.py")

PASSED: list[str] = []
FAILED: list[tuple[str, str]] = []

SITE_FIXTURE = {"id": 92, "uuid": "e3b61b3e-0c20-4bea-9441-b88430ed6317", "name": "Brazzers"}
SCENE_FIXTURE = {"id": "abc", "title": "A Scene"}
TAG_FIXTURE = {"id": 1, "name": "Massage"}


def _client(payloads: list[dict], captured: list[str]):
    """A client whose session records URLs and replays queued payloads."""

    class FakeResp:
        status_code = 200

        def __init__(self, body):
            self._body = body

        def json(self):
            return self._body

    api = api_mod.TpdbApi(api_token="x")
    queue = list(payloads)

    def fake_get(url):
        captured.append(url)
        return FakeResp(queue.pop(0) if queue else {"data": []})

    api.session.get = fake_get
    return api


def _test_list_scenes_uses_site_id_not_site():
    """Regression: ``site=`` is silently ignored upstream; ``site_id=`` filters."""

    captured: list[str] = []
    api = _client([{"data": [SCENE_FIXTURE]}], captured)
    api.list_scenes(site_id=92, per_page=10)

    url = captured[0]
    assert "site_id=92" in url, url
    assert "site=92" not in url.replace("site_id=92", ""), url


def _test_list_scenes_resolves_uuid_to_numeric_id():
    """A UUID costs one /sites lookup, then filters on the numeric id."""

    captured: list[str] = []
    api = _client([{"data": SITE_FIXTURE}, {"data": [SCENE_FIXTURE]}], captured)
    api.list_scenes(site_id="e3b61b3e-0c20-4bea-9441-b88430ed6317")

    assert captured[0] == "sites/e3b61b3e-0c20-4bea-9441-b88430ed6317", captured
    assert "site_id=92" in captured[1], captured


def _test_site_id_resolution_is_cached():
    captured: list[str] = []
    api = _client(
        [{"data": SITE_FIXTURE}, {"data": [SCENE_FIXTURE]}, {"data": [SCENE_FIXTURE]}],
        captured,
    )
    api.list_scenes(site_id="e3b61b3e-0c20-4bea-9441-b88430ed6317")
    api.list_scenes(site_id="e3b61b3e-0c20-4bea-9441-b88430ed6317")

    # One lookup, two scene calls -- not two lookups.
    assert sum(1 for u in captured if u.startswith("sites/")) == 1, captured


def _test_numeric_string_needs_no_lookup():
    captured: list[str] = []
    api = _client([{"data": [SCENE_FIXTURE]}], captured)
    api.list_scenes(site_id="92")

    assert len(captured) == 1, captured
    assert "site_id=92" in captured[0], captured


def _test_unfiltered_listing_sends_no_site_param():
    captured: list[str] = []
    api = _client([{"data": [SCENE_FIXTURE]}], captured)
    api.list_scenes(page=2, per_page=20)

    assert "site_id" not in captured[0], captured
    assert "page=2" in captured[0] and "per_page=20" in captured[0], captured


def _test_text_search_uses_q():
    """``q`` is the only parameter that genuinely narrows a scene listing."""

    captured: list[str] = []
    api = _client([{"data": [SCENE_FIXTURE]}], captured)
    api.search_scenes_text("massage", per_page=5)

    assert "q=massage" in captured[0], captured


def _test_list_movies_and_tags():
    captured: list[str] = []
    api = _client([{"data": [SCENE_FIXTURE]}, {"data": [TAG_FIXTURE]}], captured)
    api.list_movies(page=3)
    tags = api.list_tags(per_page=20)

    assert captured[0].startswith("movies?") and "page=3" in captured[0], captured
    assert captured[1].startswith("tags?") and "per_page=20" in captured[1], captured
    assert tags[0].name == "Massage"


def _test_error_carries_status_code():
    class FakeResp:
        status_code = 404
        text = '{"message":"Not found"}'

    api = api_mod.TpdbApi(api_token="x")
    api.session.get = lambda url: FakeResp()

    try:
        api.get_site("nope")
    except api_mod.TpdbApiError as exc:
        assert exc.status_code == 404, exc.status_code
    else:
        raise AssertionError("expected TpdbApiError")


def _test_resolution_failure_returns_none():
    captured: list[str] = []
    api = _client([{"data": None}], captured)
    assert api.resolve_site_id("00000000-0000-0000-0000-000000000000") is None


def _test_collection_uses_is_collected_filter():
    """``is_collected`` filters; ``collected``/``in_collection`` are ignored."""

    captured: list[str] = []
    api = _client([{"data": [{"id": "m1", "title": "Owned"}]}], captured)
    api.list_collected_movies(per_page=100)

    assert "is_collected=true" in captured[0], captured
    assert captured[0].startswith("movies?"), captured


def _test_collection_scenes_endpoint():
    captured: list[str] = []
    api = _client([{"data": []}], captured)
    api.list_collected_scenes()

    assert captured[0].startswith("scenes?"), captured
    assert "is_collected=true" in captured[0], captured


def _test_is_collected_reads_value_flag():
    captured: list[str] = []
    api = _client([{"value": True}], captured)

    assert api.is_collected(4773820) is True
    assert captured[0] == "user/collection?scene_id=4773820", captured


def _test_is_collected_false():
    api = _client([{"value": False}], [])
    assert api.is_collected(1) is False


def _test_similar_endpoints():
    captured: list[str] = []
    api = _client([{"data": [{"id": "m2"}]}, {"data": [{"id": "s2"}]}], captured)
    api.get_similar_movies("uuid-a")
    api.get_similar_scenes("uuid-b")

    assert captured[0] == "movies/uuid-a/similar", captured
    assert captured[1] == "scenes/uuid-b/similar", captured


def _test_add_to_collection_posts_integer_id():
    """The write takes the integer ``_id``; a UUID is rejected upstream."""

    sent: dict = {}

    class FakeResp:
        status_code = 200
        text = ""

    api = api_mod.TpdbApi(api_token="x")

    def fake_post(url, **kwargs):
        sent["url"] = url
        sent["json"] = kwargs.get("json")
        return FakeResp()

    api.session.post = fake_post
    assert api.add_to_collection("4773820") is True
    assert sent["url"] == "user/collection", sent
    assert sent["json"] == {"scene_id": 4773820}, sent


def _test_add_to_collection_raises_with_status():
    class FakeResp:
        status_code = 422
        text = '{"message":"The scene id field is required."}'

    api = api_mod.TpdbApi(api_token="x")
    api.session.post = lambda url, **kwargs: FakeResp()

    try:
        api.add_to_collection(1)
    except api_mod.TpdbApiError as exc:
        assert exc.status_code == 422, exc.status_code
    else:
        raise AssertionError("expected TpdbApiError")


def _strict_client(total: int, captured: list[str], fail_from_page: int | None = None):
    """A fake TPDB that enforces its real page limit, as the live one does."""

    class FakeResp:
        def __init__(self, status, body):
            self.status_code = status
            self._body = body
            self.text = str(body)

        def json(self):
            return self._body

    api = api_mod.TpdbApi(api_token="x")

    def fake_get(url):
        captured.append(url)
        query = parse_qs(urlsplit(url).query)
        page = int(query.get("page", ["1"])[0])
        size = int(query.get("per_page", ["20"])[0])

        if size > 25:
            return FakeResp(
                422, {"message": "The per page field must not be greater than 25."}
            )

        if fail_from_page is not None and page >= fail_from_page:
            return FakeResp(429, {"message": "rate limited"})

        ids = range((page - 1) * size, min(page * size, total))

        return FakeResp(200, {"data": [{"id": str(i), "title": f"T{i}"} for i in ids]})

    api.session.get = fake_get
    return api


def _test_no_request_ever_exceeds_the_page_limit():
    """Regression: TPDB answers 422 over 25, which broke search outright."""

    for call in (
        lambda api: api.search_scenes_text("x", per_page=40),
        lambda api: api.search_movies_text("x", per_page=40),
        lambda api: api.list_scenes(per_page=40),
        lambda api: api.list_movies(per_page=100),
        lambda api: api.list_collected_scenes(per_page=100),
        lambda api: api.list_collected_movies(per_page=100),
        lambda api: api.list_tags(per_page=100),
    ):
        captured: list[str] = []
        call(_strict_client(200, captured))
        sizes = [int(parse_qs(urlsplit(u).query)["per_page"][0]) for u in captured]

        assert sizes and max(sizes) <= 25, captured


def _test_large_listing_page_is_assembled_from_several():
    api = _strict_client(200, [])

    first = [s.id for s in api.list_scenes(page=1, per_page=40)]
    second = [s.id for s in api.list_scenes(page=2, per_page=40)]

    assert first == [str(i) for i in range(40)], first
    assert second == [str(i) for i in range(40, 80)], second


def _test_large_listing_stops_at_the_end():
    captured: list[str] = []
    scenes = _strict_client(30, captured).list_scenes(per_page=100)

    assert len(scenes) == 30 and len(captured) == 2, captured


def _test_later_page_failing_keeps_the_earlier_ones():
    scenes = _strict_client(200, [], fail_from_page=2).list_scenes(per_page=100)

    assert len(scenes) == 25, len(scenes)


def _test_first_page_failing_still_raises():
    try:
        _strict_client(200, [], fail_from_page=1).list_scenes(per_page=100)
    except api_mod.TpdbApiError as exc:
        assert exc.status_code == 429, exc
    else:
        raise AssertionError("an outage was reported as an empty catalogue")


def check(name, fn):
    try:
        fn()
    except AssertionError as exc:
        FAILED.append((name, str(exc)))
    except Exception as exc:  # noqa: BLE001
        FAILED.append((name, f"{type(exc).__name__}: {exc}"))
    else:
        PASSED.append(name)


def main() -> int:
    for name, fn in sorted(globals().items()):
        if name.startswith("_test_") and callable(fn):
            check(name, fn)

    print(f"\nPASSED: {len(PASSED)}")
    print(f"FAILED: {len(FAILED)}")
    for name, reason in FAILED:
        print(f"  ✗ {name}: {reason}")
    for name in PASSED:
        print(f"  ✓ {name}")

    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
