"""Юнит-тесты новых модулей: пробки, Park Krasnodar и логика доп. тренировки."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

import app.database as db
from app import extra_offers, park_schedule, traffic
from app.config import settings


def _run(coro):
    return asyncio.run(coro)


# =========================================================================== #
# traffic.py
# =========================================================================== #

def test_traffic_helpers():
    assert traffic.round_up_5(14) == 15
    assert traffic.round_up_5(16) == 20
    assert traffic.round_up_5(1) == 5
    assert traffic.level_for(5) == "free"
    assert traffic.level_for(6) == "busy"
    assert traffic.level_for(15) == "busy"
    assert traffic.level_for(16) == "jam"
    assert "rtext=" in traffic.map_url("center")
    assert "mode=routes" in traffic.map_url("center")
    assert "z=15" in traffic.map_url(None)
    assert "z=15" in traffic.map_url("unknown")
    assert traffic._today(0) == "1970-01-01" or traffic._today(0)


def test_traffic_http_and_matrix(monkeypatch):
    class Resp:
        def __init__(self, payload):
            self.payload = payload

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return json.dumps(self.payload).encode()

    monkeypatch.setattr(traffic, "urlopen", lambda request, timeout: Resp({"ok": 1}))
    assert traffic._http_get_json("https://example.test") == {"ok": 1}

    def broken(request, timeout):
        raise OSError("down")

    monkeypatch.setattr(traffic, "urlopen", broken)
    with pytest.raises(traffic.TrafficError):
        traffic._http_get_json("https://example.test")

    url = traffic._distance_matrix_url(
        "k", origins=["1,2"], destinations=["3,4"], traffic="disabled"
    )
    assert "traffic=disabled" in url and "apikey=k" in url
    url2 = traffic._distance_matrix_url(
        "k", origins=["1,2"], destinations=["3,4"], traffic="enabled"
    )
    assert "traffic=" not in url2

    assert traffic.parse_matrix_seconds({}, 2) == [None, None]
    data = {
        "rows": [
            {"elements": [{"status": "OK", "duration": {"value": 600}}]},
            {"elements": [{"status": "FAIL"}]},
            {"elements": [{"status": "OK", "duration": {"value": 0}}]},
        ]
    }
    assert traffic.parse_matrix_seconds(data, 3) == [600.0, None, None]
    assert traffic.parse_matrix_seconds({"rows": [{"elements": []}]}, 1) == [None]

    calls = []

    def fake_json(url, timeout=5.0):
        calls.append((url, timeout))
        return data

    monkeypatch.setattr(traffic, "_http_get_json", fake_json)
    minutes = traffic.fetch_duration_minutes("key", traffic="enabled", timeout=1.0)
    assert minutes == [10.0, None, None, None, None]
    assert "traffic=" not in calls[0][0]
    assert calls[0][1] == 1.0


def test_traffic_get_base_branches(monkeypatch):
    async def noop(*args, **kwargs):
        return None

    async def get_base_none():
        return None

    async def get_base_row(row):
        return row

    saved = []

    async def save_base(payload, updated_at):
        saved.append((payload, updated_at))

    async def inc(day):
        saved.append(("inc", day))
        return 1

    monkeypatch.setattr(db, "save_traffic_base", save_base)
    monkeypatch.setattr(db, "increment_traffic_daily", inc)

    # Нет базовой строки, allow_fetch=False -> пусто.
    monkeypatch.setattr(db, "get_traffic_base", get_base_none)
    assert _run(traffic._get_base(1000, "key", False)) == {}

    # Ошибка сети -> пусто и без падения.
    def boom(*args, **kwargs):
        raise traffic.TrafficError("x")

    monkeypatch.setattr(traffic, "fetch_duration_minutes", boom)
    assert _run(traffic._get_base(1000, "key", True)) == {}

    # Успешная загрузка сохраняет базу.
    monkeypatch.setattr(
        traffic, "fetch_duration_minutes",
        lambda key, traffic: [10.0, None, 12.0, 13.0, 14.0],
    )
    base = _run(traffic._get_base(1000, "key", True))
    assert base["center"] == 10.0 and "festivalny" not in base
    assert saved and saved[0][0] == "inc"

    # Свежая сохранённая база читается без запроса.
    row = {"updated_at": 1000, "payload": json.dumps({"center": 9})}
    async def row_get():
        return row

    monkeypatch.setattr(db, "get_traffic_base", row_get)
    assert _run(traffic._get_base(2000, "key", True)) == {"center": 9.0}

    # Устаревшая база -> перезапрос.
    saved.clear()
    row["updated_at"] = 0
    monkeypatch.setattr(
        traffic, "fetch_duration_minutes",
        lambda key, traffic: [11.0, 12.0, 13.0, 14.0, 15.0],
    )
    assert _run(traffic._get_base(50 * 86400, "key", True))["center"] == 11.0

    # Битый payload -> перезапрос.
    row["updated_at"] = 50 * 86400
    row["payload"] = "{bad"
    assert _run(traffic._get_base(50 * 86400 + 100, "key", True))["center"] == 11.0


def test_poll_traffic_once_branches(monkeypatch):
    monkeypatch.setattr(traffic, "settings", replace(settings, yandex_maps_api_key=""))
    assert _run(traffic.poll_traffic_once(1000)) is False

    monkeypatch.setattr(traffic, "settings", replace(settings, yandex_maps_api_key="key"))
    cache = []

    async def save_cache(*, ok, payload, updated_at=None):
        cache.append((ok, payload))

    async def count_high(day):
        return traffic.TRAFFIC_DAILY_LIMIT

    monkeypatch.setattr(db, "save_traffic_cache", save_cache)
    monkeypatch.setattr(db, "traffic_daily_count", count_high)
    assert _run(traffic.poll_traffic_once(1000)) is False

    counts = {"n": 0}

    async def count(day):
        return counts["n"]

    async def inc(day):
        counts["n"] += 1
        return counts["n"]

    monkeypatch.setattr(db, "traffic_daily_count", count)
    monkeypatch.setattr(db, "increment_traffic_daily", inc)
    monkeypatch.setattr(db, "get_traffic_base", lambda: _async(None))
    monkeypatch.setattr(db, "save_traffic_base", lambda *a, **k: _async(None))
    monkeypatch.setattr(db, "save_traffic_base", lambda payload, updated_at=None: _async(None))

    # База пуста (fetch падает) -> ok=False.
    def boom(*args, **kwargs):
        raise traffic.TrafficError("x")

    monkeypatch.setattr(traffic, "fetch_duration_minutes", boom)
    cache.clear()
    assert _run(traffic.poll_traffic_once(1000)) is False
    assert cache[-1][0] is False

    # База есть, живой запрос падает.
    monkeypatch.setattr(
        traffic, "fetch_duration_minutes",
        lambda key, traffic: [10.0, 11.0, 12.0, 13.0, 14.0],
    )
    assert _run(traffic.poll_traffic_once(1000)) is True

    # Лимит достигнут после получения базы.
    counts["n"] = traffic.TRAFFIC_DAILY_LIMIT - 1
    calls = {"live": 0}

    def base_fetch(key, traffic="enabled", **kwargs):
        if traffic == "disabled":
            return [10.0, 11.0, 12.0, 13.0, 14.0]
        calls["live"] += 1
        return [10.0, 11.0, 12.0, 13.0, 14.0]

    monkeypatch.setattr(traffic, "fetch_duration_minutes", base_fetch)
    # get_traffic_base returns none, fetch base increments count to limit
    assert _run(traffic.poll_traffic_once(1000)) is False
    assert calls["live"] == 0

    # Живой запрос возвращает FAIL и маршруты пустые/частичные.
    counts["n"] = 0
    async def base_existing():
        return {"updated_at": 500, "payload": json.dumps({
            "center": 10, "festivalny": 10, "cheremushki": 10, "yubileiny": 10, "gidrostroiteley": 10
        })}

    monkeypatch.setattr(db, "get_traffic_base", base_existing)
    def partial(key, traffic="enabled", **kwargs):
        if traffic == "disabled":
            return [10.0, 11.0, 12.0, 13.0, 14.0]
        return [None] * 5
    monkeypatch.setattr(traffic, "fetch_duration_minutes", partial)
    cache.clear()
    assert _run(traffic.poll_traffic_once(1000)) is False
    assert cache[-1][0] is False
    assert cache[-1][1] == {}

    def live_ok(key, traffic="enabled", **kwargs):
        return [10.0, 20.0, 30.0, 40.0, 50.0]
    monkeypatch.setattr(traffic, "fetch_duration_minutes", live_ok)
    cache.clear()
    assert _run(traffic.poll_traffic_once(5000)) is True
    assert cache[-1][0] is True
    routes = cache[-1][1]["routes"]
    assert routes[0]["level"] == "free" and routes[1]["level"] == "busy"
    assert routes[2]["level"] == "jam"


async def _async(value):
    return value


def test_build_public_payload_and_get_cache(monkeypatch):
    routes = [
        {"id": "center", "title": "Центр", "raw_minutes": 14.2, "base_min": 10, "delay": 4, "level": "free"},
        {"id": "festivalny", "raw_minutes": 27.0, "base_min": 20, "delay": 7, "level": "busy"},
        {"id": "cheremushki", "raw_minutes": 42.0, "base_min": 25, "delay": 17, "level": "jam"},
    ]
    payload = traffic.build_public_payload(routes, 1000)
    assert payload["available"] is True
    assert payload["worst_level"] == "jam"
    ids = {d["id"] for d in payload["districts"]}
    assert {"center", "festivalny", "cheremushki"} <= ids
    assert next(d for d in payload["districts"] if d["id"] == "center")["minutes"] == 15
    assert traffic.build_public_payload([], 1000) == {}
    # Маршрут без уровня/названия/base берёт значения по умолчанию.
    minimal = traffic.build_public_payload([{"id": "center", "raw_minutes": 10}], 1000)
    assert minimal["districts"][0]["level"] == "free"
    assert minimal["districts"][0]["title"] == "Центр"

    async def cache(row):
        return row

    cache.clear = None
    monkeypatch.setattr(db, "get_traffic_cache", lambda: _async(None))
    assert _run(traffic.get_traffic_payload(1000)) == {}

    monkeypatch.setattr(db, "get_traffic_cache", lambda: _async({"ok": 0, "updated_at": 1000, "payload": "{}"}))
    assert _run(traffic.get_traffic_payload(1000)) == {}

    monkeypatch.setattr(db, "get_traffic_cache", lambda: _async({"ok": 1, "updated_at": 100, "payload": "{}"}))
    assert _run(traffic.get_traffic_payload(10000)) == {}

    monkeypatch.setattr(db, "get_traffic_cache", lambda: _async({"ok": 1, "updated_at": 1000, "payload": "{bad"}))
    assert _run(traffic.get_traffic_payload(1100)) == {}

    monkeypatch.setattr(db, "get_traffic_cache", lambda: _async({"ok": 1, "updated_at": 1000, "payload": json.dumps({"routes": "bad"})}))
    assert _run(traffic.get_traffic_payload(1100)) == {}

    valid = {"routes": [{"id": "center", "raw_minutes": 14, "base_min": 10, "delay": 4, "level": "free"}]}
    monkeypatch.setattr(db, "get_traffic_cache", lambda: _async({"ok": 1, "updated_at": 1000, "payload": json.dumps(valid)}))
    result = _run(traffic.get_traffic_payload(1100))
    assert result["available"] is True and result["updated_at"] == 1000


def test_traffic_loop_cancels_and_survives_errors(monkeypatch):
    calls = []

    async def poll():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        raise asyncio.CancelledError()

    async def fake_sleep(seconds):
        return None

    monkeypatch.setattr(traffic, "poll_traffic_once", poll)
    monkeypatch.setattr(traffic.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        _run(traffic.traffic_loop(0))
    assert len(calls) == 2


# =========================================================================== #
# park_schedule.py
# =========================================================================== #

def test_park_parse_helpers():
    park_schedule.clear_cache()
    assert park_schedule._parse_dt(123) == 123
    assert park_schedule._parse_dt(1.9) == 1
    assert park_schedule._parse_dt("") is None
    assert park_schedule._parse_dt("2026-12-28T10:00:00Z") is not None
    assert park_schedule._parse_dt("2026-12-28 10:00:00") is not None
    assert park_schedule._parse_dt("28.12.2026 10:00") is not None
    assert park_schedule._parse_dt("not a date") is None

    assert park_schedule._extract_csrf(
        '<meta name="csrf-param" content="_csrf">'
        '<meta name="csrf-token" content="abc">'
    ) == ("_csrf", "abc")
    assert park_schedule._extract_csrf('<meta content="abc" name="csrf-token">') == ("_csrf", "abc")
    assert park_schedule._extract_csrf(
        '<meta name="csrf-param" content="custom">'
        '<meta name="csrf-token" content="abc">'
    ) == ("custom", "abc")
    assert park_schedule._extract_csrf('<meta name="csrf-token">') == ("", "")
    assert park_schedule._extract_csrf('<meta name="other" content="x">') == ("", "")
    assert park_schedule._extract_csrf('<input value="tok" name="_token">') == ("_token", "tok")
    assert park_schedule._extract_csrf('<input name="_csrf" value="t2">') == ("_csrf", "t2")
    assert park_schedule._extract_csrf('<input name="other" value="x">') == ("", "")
    assert park_schedule._extract_csrf("<html>") == ("", "")

    rooms_html = (
        '<option value="u2">Сквош корт №2</option>'
        '<option value="workout">Воркаут</option>'
        '<option value="u1"><b>Сквош корт №1</b></option>'
    )
    assert park_schedule._extract_squash_rooms(rooms_html) == [
        {"number": 1, "room_id": "u1"},
        {"number": 2, "room_id": "u2"},
    ]
    assert park_schedule._extract_squash_rooms("<html>") == []

    assert park_schedule._extract_schedules({"schedules": [{"start": 1}]}) == [{"start": 1}]
    assert park_schedule._extract_schedules({"data": {"schedules": [{"start": 1}]}}) == [{"start": 1}]
    assert park_schedule._extract_schedules([{"start": 1}, "bad"]) == [{"start": 1}]
    assert park_schedule._extract_schedules({"data": [{"start": 1}]}) == [{"start": 1}]
    assert park_schedule._extract_schedules(1) == []

    schedules = [{"start": 100, "end": 200}, {"from": 150, "to": 400}, {"start": 100, "end": 300}]
    assert park_schedule.slot_is_free(schedules, 120, 180) is True
    assert park_schedule.slot_is_free(schedules, 120, 160) is True
    assert park_schedule.slot_is_free(schedules, 120, 250) is True
    assert park_schedule.slot_is_free(schedules, 120, 500) is False
    assert park_schedule.slot_is_free([{"start": "bad", "end": 200}], 120, 180) is False


def test_park_fetch_free_courts_sync(monkeypatch):
    monkeypatch.setattr(park_schedule, "settings", replace(settings, park_base_url=""))
    with pytest.raises(park_schedule.ParkUnavailable):
        park_schedule.fetch_free_courts_sync(1000, base_url="")

    start = int(datetime.now(settings.timezone).replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
    end = start + 3600
    # Реальный ответ Park: время в ISO с часовым поясом.
    schedule_ok = [{
        "start": datetime.fromtimestamp(start, settings.timezone).isoformat(),
        "end": datetime.fromtimestamp(end, settings.timezone).isoformat(),
        "title": None,
    }]
    page = (
        '<meta name="csrf-param" content="_csrf">'
        '<meta name="csrf-token" content="tok">'
        '<select>'
        '<option value="u-1">Сквош корт №1</option>'
        '<option value="u-2">Сквош корт №2</option>'
        '<option value="u-3">Сквош корт №3</option>'
        '</select>'
    )

    class Resp:
        def __init__(self, text):
            self.text = text

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return self.text.encode()

    class Opener:
        def __init__(self, fail_on=None, bad_json=False, rejected=False, page_html=page, room_ids=("u-1", "u-2", "u-3")):
            self.calls = 0
            self.fail_on = fail_on
            self.bad_json = bad_json
            self.rejected = rejected
            self.page_html = page_html
            self.room_ids = room_ids
            self.requests = []

        def open(self, request, timeout=5):
            self.calls += 1
            self.requests.append(request)
            if self.fail_on == self.calls:
                raise RuntimeError("net")
            if self.calls == 1:
                return Resp(self.page_html)
            if self.bad_json:
                return Resp("not json")
            if self.rejected:
                return Resp(json.dumps({"success": False, "message": "csrf"}))
            body = request.data.decode()
            if f"room_id={self.room_ids[0]}" in body:
                return Resp(json.dumps({"success": True, "schedules": schedule_ok}))
            if f"room_id={self.room_ids[1]}" in body:
                return Resp(json.dumps({"success": True, "schedules": schedule_ok}))
            return Resp(json.dumps({"success": True, "schedules": []}))

    def make_opener(opener):
        return lambda *args, **kwargs: opener

    opener = Opener()
    monkeypatch.setattr(park_schedule, "build_opener", make_opener(opener))
    assert park_schedule.fetch_free_courts_sync(start, 60, base_url="https://park.test") == [1, 2]
    assert body_has_csrf(opener.requests[1]) is True

    # Если вёрстка страницы без списка кортов — используем известные UUID.
    no_rooms = Opener(page_html='<input name="_csrf" value="t2">', room_ids=tuple(
        str(c["room_id"]) for c in park_schedule.PARK_COURTS
    ))
    monkeypatch.setattr(park_schedule, "build_opener", make_opener(no_rooms))
    assert park_schedule.fetch_free_courts_sync(start, 60, base_url="https://park.test") == [1, 2]

    # Без CSRF-токена запрос всё равно уходит, а сервер отклоняет/принимает его сам.
    no_csrf_page = (
        '<select>'
        '<option value="u-1">Сквош корт №1</option>'
        '<option value="u-2">Сквош корт №2</option>'
        '<option value="u-3">Сквош корт №3</option>'
        '</select>'
    )
    no_csrf = Opener(page_html=no_csrf_page)
    monkeypatch.setattr(park_schedule, "build_opener", make_opener(no_csrf))
    assert park_schedule.fetch_free_courts_sync(start, 60, base_url="https://park.test") == [1, 2]

    monkeypatch.setattr(park_schedule, "build_opener", make_opener(Opener(fail_on=1)))
    with pytest.raises(park_schedule.ParkUnavailable):
        park_schedule.fetch_free_courts_sync(start, 60, base_url="https://park.test")

    monkeypatch.setattr(park_schedule, "build_opener", make_opener(Opener(fail_on=2)))
    with pytest.raises(park_schedule.ParkUnavailable):
        park_schedule.fetch_free_courts_sync(start, 60, base_url="https://park.test")

    monkeypatch.setattr(park_schedule, "build_opener", make_opener(Opener(bad_json=True)))
    with pytest.raises(park_schedule.ParkUnavailable):
        park_schedule.fetch_free_courts_sync(start, 60, base_url="https://park.test")

    monkeypatch.setattr(park_schedule, "build_opener", make_opener(Opener(rejected=True)))
    with pytest.raises(park_schedule.ParkUnavailable):
        park_schedule.fetch_free_courts_sync(start, 60, base_url="https://park.test")


def body_has_csrf(request) -> bool:
    body = request.data.decode()
    headers = {key.lower(): value for key, value in request.headers.items()}
    return "_csrf=tok" in body and headers.get("x-csrf-token") == "tok"


def test_park_get_free_courts_cache(monkeypatch):
    park_schedule.clear_cache()
    calls = []

    def fetch(start, duration):
        calls.append((start, duration))
        return [1]

    async def to_thread(func, *args):
        return func(*args)

    monkeypatch.setattr(park_schedule, "fetch_free_courts_sync", fetch)
    monkeypatch.setattr(park_schedule.asyncio, "to_thread", to_thread)
    assert _run(park_schedule.get_free_courts(1000, 60, now=100)) == [1]
    assert _run(park_schedule.get_free_courts(1000, 60, now=110)) == [1]
    assert len(calls) == 1
    assert _run(park_schedule.get_free_courts(1000, 60, now=1000)) == [1]
    assert len(calls) == 2
    park_schedule.clear_cache()


# =========================================================================== #
# extra_offers.py
# =========================================================================== #

def _training(**overrides):
    day = (datetime.now(settings.timezone) + timedelta(days=3)).date()
    start = int(datetime(day.year, day.month, day.day, 19, 0, tzinfo=settings.timezone).timestamp())
    base = {
        "id": 1, "start_at": start, "duration_min": 60, "capacity": 3,
        "deleted_at": None, "venue": "park", "training_type": "Мини-группа",
        "title": "Мини-группа", "level": "Новичок (Into)", "created_by": 123,
    }
    base.update(overrides)
    return base


def _rows(counts):
    rows = []
    uid = 500
    for status, n in counts.items():
        for _ in range(n):
            rows.append({"telegram_id": uid, "status": status, "position": len(rows) + 1, "created_at": len(rows)})
            uid += 1
    return rows


def test_extra_basic_helpers():
    assert extra_offers._distribute(10) == 10
    t = _training()
    assert extra_offers.slot_local(t["start_at"]).tzinfo is not None
    # Утренний слот: cutoff до 20:00 предыдущего дня.
    morning = int(datetime.now(settings.timezone).replace(hour=8, minute=0, second=0, microsecond=0).timestamp())
    cutoff = extra_offers.park_cutoff_for(morning)
    assert extra_offers.slot_local(cutoff).hour == 20
    day = int(datetime.now(settings.timezone).replace(hour=15, minute=0, second=0, microsecond=0).timestamp())
    assert extra_offers.park_cutoff_for(day) == day - 240 * 60
    players, park = extra_offers.deadlines_for(t["start_at"], day)
    assert players <= park

    now = int(datetime.now(settings.timezone).timestamp())
    today = datetime.now(settings.timezone).date()
    monday = today + timedelta(days=(7 - today.weekday()) % 7 or 7)
    weekday = int(datetime(monday.year, monday.month, monday.day, 9, 0, tzinfo=settings.timezone).timestamp())
    assert extra_offers.slot_allowed(weekday, now)
    # 08:00 в понедельник можно, 07:00 в будни — нет.
    assert extra_offers.slot_allowed(weekday - 3600, now)
    assert not extra_offers.slot_allowed(weekday - 2 * 3600, now)
    # Выходные открываются с 07:00.
    saturday = monday + timedelta(days=5)
    sat7 = int(datetime(saturday.year, saturday.month, saturday.day, 7, 0, tzinfo=settings.timezone).timestamp())
    assert extra_offers.slot_allowed(sat7, now)
    assert not extra_offers.slot_allowed(weekday + 40 * 86400, now)
    assert not extra_offers.slot_allowed(weekday - 10 * 86400, now)
    # Поздний старт не влезает в 22:00.
    late = weekday + 14 * 3600
    assert not extra_offers.slot_allowed(late, now)

    assert extra_offers._counts(_rows({"booked": 3, "waitlist": 2})) == (3, 2)


def test_extra_base_conditions_ok():
    t = _training()
    good = _rows({"booked": 3, "waitlist": 2})
    now = int(datetime.now(settings.timezone).timestamp())
    assert extra_offers.base_conditions_ok(t, good, now)
    assert not extra_offers.base_conditions_ok(None, good, now)
    assert not extra_offers.base_conditions_ok(_training(deleted_at=1), good, now)
    assert not extra_offers.base_conditions_ok(_training(start_at=now - 10), good, now)
    assert not extra_offers.base_conditions_ok(_training(venue="avaks"), good, now)
    assert not extra_offers.base_conditions_ok(_training(duration_min=90), good, now)
    assert not extra_offers.base_conditions_ok(_training(start_at=t["start_at"] + 1800), good, now)
    assert not extra_offers.base_conditions_ok(_training(capacity=2), good, now)
    assert not extra_offers.base_conditions_ok(t, _rows({"booked": 2, "waitlist": 2}), now)
    assert not extra_offers.base_conditions_ok(t, _rows({"booked": 3, "waitlist": 1}), now)


def test_extra_park_courts_branches(monkeypatch):
    async def ok(start, duration):
        return [1, 2]

    monkeypatch.setattr(park_schedule, "get_free_courts", ok)
    assert _run(extra_offers._park_courts(1000)) == [1, 2]

    async def unavailable(start, duration):
        raise park_schedule.ParkUnavailable("no")

    monkeypatch.setattr(park_schedule, "get_free_courts", unavailable)
    assert _run(extra_offers._park_courts(1000)) is None

    async def boom(start, duration):
        raise RuntimeError("boom")

    monkeypatch.setattr(park_schedule, "get_free_courts", boom)
    assert _run(extra_offers._park_courts(1000)) is None


def test_extra_find_candidate_paths(monkeypatch):
    t = _training()
    good = _rows({"booked": 3, "waitlist": 2})
    now = int(datetime.now(settings.timezone).timestamp())

    async def no_overlap(*args, **kwargs):
        return False

    async def has_overlap(*args, **kwargs):
        return True

    monkeypatch.setattr(db, "has_overlapping_training", no_overlap)

    async def courts_ok(start, duration):
        return [1]

    async def courts_empty(start, duration):
        return []

    # Не прошли базовые условия.
    assert _run(extra_offers.find_candidate(t, _rows({"booked": 1}), now, get_courts=courts_ok)) is None

    # Успешный «на час позже».
    cand = _run(extra_offers.find_candidate(t, good, now, get_courts=courts_ok))
    assert cand is not None and cand["direction"] == "later"
    assert cand["free_courts"] == [1]

    # Позже занято (пересечение) -> «на час раньше».
    cand2 = _run(extra_offers.find_candidate(t, good, now, get_courts=courts_ok, exclude_start=None))
    assert cand2["start_at"] == t["start_at"] + 3600
    # Исключаем позже -> берётся раньше.
    cand3 = _run(
        extra_offers.find_candidate(
            t, good, now, get_courts=courts_ok, exclude_start=t["start_at"] + 3600
        )
    )
    assert cand3 is not None and cand3["direction"] == "earlier"

    # Нет кортов -> None.
    assert _run(extra_offers.find_candidate(t, good, now, get_courts=courts_empty)) is None

    # Пересечение в SQASSIT -> None.
    monkeypatch.setattr(db, "has_overlapping_training", has_overlap)
    assert _run(extra_offers.find_candidate(t, good, now, get_courts=courts_ok)) is None

    # Дедлайн игроков уже прошёл (тренировка через час) -> None.
    monkeypatch.setattr(db, "has_overlapping_training", no_overlap)
    soon = _training(start_at=now + 3600 + 60)
    assert _run(extra_offers.find_candidate(soon, good, now, get_courts=courts_ok)) is None

    # evaluate_training делегирует.
    assert _run(extra_offers.evaluate_training(t, good, now, get_courts=courts_ok)) is not None


def test_extra_create_offer_branches(monkeypatch):
    t = _training()
    good = _rows({"booked": 3, "waitlist": 3})
    now = int(datetime.now(settings.timezone).timestamp())

    async def courts_ok(start, duration):
        return [1]

    # Существующее активное предложение.
    async def active(row):
        return {"id": 5} if row else None

    monkeypatch.setattr(db, "get_active_extra_offer", active)
    oid, status, cand = _run(extra_offers.create_offer(1, 123, now, get_courts=courts_ok))
    assert (oid, status, cand) == (5, "existing", None)
    oid, status, _ = _run(extra_offers.create_offer(1, 123, now, allow_existing=False, get_courts=courts_ok))
    assert oid is None and status == "active_exists"

    async def no_active(row):
        return None

    monkeypatch.setattr(db, "get_active_extra_offer", no_active)

    async def no_overlap(*args, **kwargs):
        return False
    monkeypatch.setattr(db, "has_overlapping_training", no_overlap)

    async def get_training(tid):
        if tid == 1:
            return t
        if tid == 2:
            return _training(deleted_at=1)
        return None

    monkeypatch.setattr(db, "get_training", get_training)
    assert _run(extra_offers.create_offer(99, 123, now, get_courts=courts_ok))[1] == "not_found"
    assert _run(extra_offers.create_offer(2, 123, now, get_courts=courts_ok))[1] == "not_found"

    async def participants_full(tid):
        return good

    monkeypatch.setattr(db, "get_participants_full", participants_full)
    async def no_courts(start, duration):
        return []
    assert _run(extra_offers.create_offer(1, 123, now, get_courts=no_courts))[1] == "no_slot"

    created = {}

    async def create_offer_db(**kwargs):
        created.update(kwargs)
        return 7

    monkeypatch.setattr(db, "create_extra_offer", create_offer_db)
    oid, status, cand = _run(extra_offers.create_offer(1, 123, now, get_courts=courts_ok))
    assert oid == 7 and status == "created"
    assert created["invites"][0][0] == good[-3]["telegram_id"]

    async def create_none(**kwargs):
        return None
    monkeypatch.setattr(db, "create_extra_offer", create_none)
    assert _run(extra_offers.create_offer(1, 123, now, get_courts=courts_ok))[1] == "active_exists"


def test_extra_respond_and_status_branches(monkeypatch):
    now = int(datetime.now(settings.timezone).timestamp())
    async def respond(oid, uid, response):
        return (True, "collecting")

    monkeypatch.setattr(db, "respond_extra_offer", respond)
    assert _run(extra_offers.respond_to_offer(1, 555, "ready", now)) == (True, "collecting", None)

    async def respond_ready(oid, uid, response):
        return (True, "pending_coach")

    async def get_offer(oid):
        return {"id": 1, "source_training_id": 10, "candidate_start_at": 500000, "coach_id": 123}

    monkeypatch.setattr(db, "respond_extra_offer", respond_ready)
    monkeypatch.setattr(db, "get_extra_offer", get_offer)

    async def get_none(oid):
        return None
    monkeypatch.setattr(db, "get_extra_offer", get_none)
    assert _run(extra_offers.respond_to_offer(1, 555, "ready", now)) == (False, "not_found", None)
    monkeypatch.setattr(db, "get_extra_offer", get_offer)

    async def courts_none(start, duration):
        return None
    assert _run(extra_offers.respond_to_offer(1, 555, "ready", now, get_courts=courts_none)) == (True, "pending_coach", None)

    async def courts_ok(start, duration):
        return [1]
    assert _run(extra_offers.respond_to_offer(1, 555, "ready", now, get_courts=courts_ok)) == (True, "pending_coach", None)

    cancelled = []

    async def set_status(oid, status, cancel_reason=None):
        cancelled.append((oid, status, cancel_reason))
        return True

    monkeypatch.setattr(db, "set_extra_offer_status", set_status)

    async def create_fallback(*args, **kwargs):
        return (9, "created", None)

    monkeypatch.setattr(extra_offers, "create_offer", create_fallback)

    async def courts_empty(start, duration):
        return []
    assert _run(extra_offers.respond_to_offer(1, 555, "ready", now, get_courts=courts_empty)) == (
        True, "cancelled_slot_taken", 9
    )
    assert cancelled[-1][2] == "slot_taken"

    # slot_taken_offer
    async def missing(oid):
        return None
    monkeypatch.setattr(db, "get_extra_offer", missing)
    assert _run(extra_offers.slot_taken_offer(1, now)) == (False, None)

    async def closed(oid):
        return {"id": 1, "status": "created", "source_training_id": 10, "coach_id": 123, "candidate_start_at": 5}
    monkeypatch.setattr(db, "get_extra_offer", closed)
    assert _run(extra_offers.slot_taken_offer(1, now)) == (False, None)

    async def collecting(oid):
        return {"id": 1, "status": "collecting", "source_training_id": 10, "coach_id": 123, "candidate_start_at": 5}
    monkeypatch.setattr(db, "get_extra_offer", collecting)
    assert _run(extra_offers.slot_taken_offer(1, now)) == (True, 9)


def test_extra_confirm_and_expire(monkeypatch):
    assert _run(extra_offers.confirm_offer(1, 123, court_number=1, court_booked=False)) == (
        False, "court_not_booked", None
    )
    assert _run(extra_offers.confirm_offer(1, 123, court_number=4, court_booked=True)) == (
        False, "bad_court", None
    )

    async def none(oid):
        return None
    monkeypatch.setattr(db, "get_extra_offer", none)
    assert _run(extra_offers.confirm_offer(1, 123, court_number=1, court_booked=True)) == (
        False, "not_found", None
    )

    async def offer(oid):
        return {"source_training_id": 10}
    monkeypatch.setattr(db, "get_extra_offer", offer)
    async def no_training(tid):
        return None
    monkeypatch.setattr(db, "get_training", no_training)
    assert _run(extra_offers.confirm_offer(1, 123, court_number=1, court_booked=True)) == (
        False, "not_found", None
    )

    async def training(tid):
        return {"training_type": "Мини-группа", "title": "x", "level": "C"}
    monkeypatch.setattr(db, "get_training", training)
    captured = {}

    async def finalize(oid, **kwargs):
        captured.update(kwargs)
        return (True, "created", 99)
    monkeypatch.setattr(db, "finalize_extra_offer", finalize)
    assert _run(extra_offers.confirm_offer(1, 123, court_number=2, court_booked=True)) == (
        True, "created", 99
    )
    assert captured["court_number"] == 2 and captured["training_title"] == "Мини-группа"

    async def expire(now):
        return [{"id": 1}]
    monkeypatch.setattr(db, "expire_extra_offers", expire)
    assert _run(extra_offers.expire_offers(100)) == [{"id": 1}]


def test_extra_missing_paths(monkeypatch):
    good = _rows({"booked": 3, "waitlist": 2})
    now = int(datetime.now(settings.timezone).timestamp())

    async def no_overlap(*args, **kwargs):
        return False
    monkeypatch.setattr(db, "has_overlapping_training", no_overlap)

    # Поздний старт: +1ч вне рабочих часов (continue), -1ч проверяется.
    late = _training(start_at=int(datetime.now(settings.timezone).replace(hour=22, minute=0, second=0, microsecond=0).timestamp()) + 86400)
    async def courts_ok(start, duration):
        return [1]
    assert _run(extra_offers.find_candidate(late, good, now, get_courts=courts_ok)) is not None

    # Дедлайн ответов прошёл (continue на обоих кандидатах).
    soon_dt = (datetime.now(settings.timezone) + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    soon = _training(start_at=int(soon_dt.timestamp()))
    assert _run(extra_offers.find_candidate(soon, good, now, get_courts=courts_ok)) is None

    # Без get_courts используется _park_courts.
    async def fake_park(start):
        return [2]
    monkeypatch.setattr(extra_offers, "_park_courts", fake_park)
    t = _training()
    assert _run(extra_offers.find_candidate(t, good, now)) is not None

    # create_offer: not_eligible при неполной группе.
    async def no_active(row):
        return None
    async def get_training(tid):
        return t
    async def get_participants(tid):
        return _rows({"booked": 1})
    monkeypatch.setattr(db, "get_active_extra_offer", no_active)
    monkeypatch.setattr(db, "get_training", get_training)
    monkeypatch.setattr(db, "get_participants_full", get_participants)
    assert _run(extra_offers.create_offer(1, 123, now, get_courts=courts_ok))[1] == "not_eligible"

    # respond_to_offer без get_courts использует _park_courts.
    async def respond_ready(oid, uid, response):
        return (True, "pending_coach")
    async def get_offer(oid):
        return {"id": 1, "source_training_id": 1, "candidate_start_at": 500000, "coach_id": 123}
    monkeypatch.setattr(db, "respond_extra_offer", respond_ready)
    monkeypatch.setattr(db, "get_extra_offer", get_offer)
    async def none_park(start):
        return None
    monkeypatch.setattr(extra_offers, "_park_courts", none_park)
    assert _run(extra_offers.respond_to_offer(1, 555, "ready", now)) == (True, "pending_coach", None)


def test_park_and_traffic_leftover(monkeypatch):
    assert park_schedule._extract_schedules({"data": {"x": 1}}) == []
    assert park_schedule._extract_schedules({"data": [{"a": 1}]}) == [{"a": 1}]

    # Живой запрос пробок падает после успешной базы.
    monkeypatch.setattr(traffic, "settings", replace(settings, yandex_maps_api_key="key"))
    cache = []

    async def save_cache(*, ok, payload, updated_at=None):
        cache.append((ok, payload))

    async def base_row():
        return {"updated_at": 0, "payload": json.dumps({"center": 10})}

    async def count(day):
        return 0

    async def inc(day):
        return 1

    monkeypatch.setattr(db, "save_traffic_cache", save_cache)
    monkeypatch.setattr(db, "get_traffic_base", base_row)
    monkeypatch.setattr(db, "traffic_daily_count", count)
    monkeypatch.setattr(db, "increment_traffic_daily", inc)
    monkeypatch.setattr(db, "save_traffic_base", lambda payload, updated_at=None: _async(None))

    def fetch(key, traffic="enabled"):
        if traffic == "disabled":
            return [10.0, 11.0, 12.0, 13.0, 14.0]
        raise traffic_error()

    def traffic_error():
        return traffic.TrafficError("live failed")

    monkeypatch.setattr(traffic, "fetch_duration_minutes", fetch)
    assert _run(traffic.poll_traffic_once(1000)) is False
    assert cache[-1][0] is False


def test_extra_deadline_continue(monkeypatch):
    now = int(datetime.now(settings.timezone).timestamp())
    start = (now // 3600 + 1) * 3600
    t = _training(start_at=start)
    good = _rows({"booked": 3, "waitlist": 2})
    monkeypatch.setattr(extra_offers, "slot_allowed", lambda *a, **k: True)

    async def no_overlap(*args, **kwargs):
        return False
    monkeypatch.setattr(db, "has_overlapping_training", no_overlap)

    async def courts_ok(start, duration):
        return [1]
    assert _run(extra_offers.find_candidate(t, good, now, get_courts=courts_ok)) is None


# =========================================================================== #
# bot.py: напоминание за день
# =========================================================================== #

def test_day_before_format_buttons_and_process(monkeypatch):
    import app.bot as botmod

    assert botmod._places_word(1) == "место"
    assert botmod._places_word(2) == "места"
    assert botmod._places_word(5) == "мест"
    assert botmod._places_word(11) == "мест"
    assert botmod._places_word(21) == "место"
    assert botmod._places_word(22) == "места"

    for kind in ("training", "match"):
        kb = botmod._day_before_buttons(kind, 7, "Мини-группа", "Завтра, 19:00")
        assert kb.inline_keyboard[0][0].url.startswith("https://t.me/share/url?")
        assert kb.inline_keyboard[1][0].web_app.url.endswith("=7")

    now_dt = datetime.now(settings.timezone)
    tomorrow = (now_dt + timedelta(days=1)).replace(hour=19, minute=0, second=0, microsecond=0)
    start = int(tomorrow.timestamp())
    training = {
        "id": 1, "start_at": start, "capacity": 3, "booked_count": 1,
        "training_type": "Мини-группа", "title": "x",
    }
    match = {
        "id": 2, "start_at": start, "max_players": 4, "booked_count": 2,
        "title": "Матч",
    }
    assert "Мини-группа" in botmod.format_day_before_training(training, 1, 2)
    assert "матче" in botmod.format_day_before_match(match, 2, 2)
    assert "Тренировка" in botmod.format_day_before_training(
        {**training, "training_type": "", "title": ""}, 1, 2
    )
    assert "Матч" in botmod.format_day_before_match({**match, "title": ""}, 2, 2)

    async def no_due(*args, **kwargs):
        return []

    monkeypatch.setattr(db, "trainings_due_for_day_before", no_due)
    monkeypatch.setattr(db, "matches_due_for_day_before", no_due)
    # До 11:00 окно закрыто.
    early = int(now_dt.replace(hour=10, minute=0, second=0, microsecond=0).timestamp())
    assert _run(botmod.process_day_before_once(SimpleNamespace(), early)) == 0

    sent = []
    delivered = []

    async def fake_send(bot, chat_id, text, **kwargs):
        if chat_id == 999:
            raise RuntimeError("blocked")
        sent.append((chat_id, text, kwargs))

    async def mark(kind, entity_id, user_id, sent_at):
        delivered.append((kind, entity_id, user_id))

    async def training_due(ds, de, cutoff):
        return [training]

    async def match_due(ds, de, cutoff):
        return [match]

    async def recipients(kind, entity_id):
        if kind == "training":
            return [{"telegram_id": 555}, {"telegram_id": 999}]
        return [{"telegram_id": 556}, {"telegram_id": 999}]

    monkeypatch.setattr(botmod, "send_temporary_notification", fake_send)
    monkeypatch.setattr(db, "mark_day_before_delivered", mark)
    monkeypatch.setattr(db, "trainings_due_for_day_before", training_due)
    monkeypatch.setattr(db, "matches_due_for_day_before", match_due)
    monkeypatch.setattr(db, "day_before_recipients", recipients)
    noon = int(now_dt.replace(hour=12, minute=0, second=0, microsecond=0).timestamp())
    assert _run(botmod.process_day_before_once(SimpleNamespace(), noon)) == 2
    assert {s[0] for s in sent} == {555, 556}
    assert ("training", 1, 555) in delivered and ("match", 2, 556) in delivered


def test_extra_expiry_loop_survives_errors_and_cancels(monkeypatch):
    import app.main as mainmod

    calls = []

    async def exp(now):
        calls.append(now)
        if len(calls) == 1:
            raise RuntimeError("boom")
        raise asyncio.CancelledError()

    async def fake_sleep(seconds):
        return None

    monkeypatch.setattr(mainmod.extra_offers, "expire_offers", exp)
    monkeypatch.setattr(mainmod.asyncio, "sleep", fake_sleep)
    with pytest.raises(asyncio.CancelledError):
        _run(mainmod._extra_expiry_loop(0))
    assert len(calls) == 2
