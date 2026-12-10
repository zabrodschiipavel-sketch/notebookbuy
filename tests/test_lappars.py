"""Tests for price-tracking upsert logic and price-drop detection."""
import sqlite3

import pytest

import lappars
from db import _initialized_dbs, init_database


@pytest.fixture()
def db(tmp_path):
    path = str(tmp_path / "ads.db")
    _initialized_dbs.discard(path)
    init_database(path)
    yield path
    _initialized_dbs.discard(path)


def _ad(ad_id: int, price: float, title: str = "Laptop") -> dict:
    return {
        "ID": ad_id,
        "Заголовок": title,
        "Цена": price,
        "Валюта": "MDL",
        "Ссылка": f"https://999.md/ru/{ad_id}",
        "HTML_страницы": "description text",
        "Изображение": "",
    }


def test_new_then_unchanged(db):
    with sqlite3.connect(db) as conn:
        cur = conn.cursor()
        assert lappars.save_or_update_ad(cur, _ad(1, 10000)) == "new"
        assert lappars.save_or_update_ad(cur, _ad(1, 10000)) == "unchanged"
        conn.commit()


def test_price_drop_then_rise(db):
    with sqlite3.connect(db) as conn:
        cur = conn.cursor()
        lappars.save_or_update_ad(cur, _ad(1, 10000))
        assert lappars.save_or_update_ad(cur, _ad(1, 8000)) == "price_drop"
        assert lappars.save_or_update_ad(cur, _ad(1, 9000)) == "price_rise"
        conn.commit()


def test_sub_one_percent_change_is_unchanged(db):
    """Changes under 1% are treated as FX noise, not a real price move."""
    with sqlite3.connect(db) as conn:
        cur = conn.cursor()
        lappars.save_or_update_ad(cur, _ad(1, 10000))
        assert lappars.save_or_update_ad(cur, _ad(1, 10050)) == "unchanged"
        conn.commit()


def test_parse_graphql_ad_basic():
    ad = {
        "id": "42",
        "title": "  Lenovo Legion  ",
        "description": {"value": "Gaming laptop"},
        "ssd_feature": {"value": {"translated": "512 GB"}},
        "price": {"value": "1500 €"},
        "images": {"value": '["abc/def"]'},
    }
    parsed = lappars.parse_graphql_ad(ad)
    assert parsed["id"] == 42
    assert parsed["title"] == "Lenovo Legion"
    assert parsed["url"] == "https://999.md/ru/42"
    assert "[SSD: 512 GB]" in parsed["body"]
    assert parsed["body"].startswith("Gaming laptop")
    assert parsed["image_url"] == "https://i.999.md/m/abc/def.jpg"
    # 1500 EUR converted to MDL must exceed the raw amount.
    assert parsed["price"] > 1500


def test_parse_graphql_ad_unwraps_translations_dict():
    """A dict-valued description must yield the translated text, not a
    Python-repr blob ("{'ro': ..., 'ru': ...}") with literal \\n sequences —
    97% of stored ads were affected."""
    ad = {
        "id": "43",
        "title": "Asus ROG",
        "description": {"value": {
            "ro": "text ro", "ru": "текст ру", "translated": "core i9\n16gb ram",
        }},
    }
    parsed = lappars.parse_graphql_ad(ad)
    assert parsed["body"] == "core i9\n16gb ram"
    assert "{'ro'" not in parsed["body"]


def test_parse_graphql_ad_usd_and_plain():
    usd = lappars.parse_graphql_ad({"id": "1", "price": {"value": "$1000"}})
    plain = lappars.parse_graphql_ad({"id": "2", "price": {"value": "9999 lei"}})
    assert usd["price"] > 1000          # USD -> MDL
    assert plain["price"] == 9999.0     # already MDL, no conversion


def test_parse_graphql_ad_missing_fields():
    parsed = lappars.parse_graphql_ad({"id": "7"})
    assert parsed["price"] == 0.0
    assert parsed["body"] == ""
    assert parsed["image_url"] == ""


def test_get_price_drops_reports_drop(db):
    with sqlite3.connect(db) as conn:
        cur = conn.cursor()
        lappars.save_or_update_ad(cur, _ad(1, 10000, "Dropper"))
        lappars.save_or_update_ad(cur, _ad(1, 8000, "Dropper"))  # -20%
        lappars.save_or_update_ad(cur, _ad(2, 5000, "Stable"))   # single record
        conn.commit()

    drops = lappars.get_price_drops(min_drop_pct=5.0, db=db)
    by_id = {d["ad_id"]: d for d in drops}
    assert 1 in by_id
    assert by_id[1]["first_price"] == 10000
    assert by_id[1]["last_price"] == 8000
    assert by_id[1]["drop_pct"] == 20.0
    # Single-record ad must not appear (needs > 1 history row).
    assert 2 not in by_id


def test_get_price_drops_with_identical_timestamps(db):
    """Snapshots sharing a recorded_at must still yield first/last correctly.

    On a coarse system clock two consecutive writes land on the same timestamp;
    ordering by recorded_at then matched both rows as first *and* last and the
    drop collapsed to 0%. Ordering is anchored on the autoincrement id instead.
    """
    stamp = "2026-01-01 10:00:00.000000"
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO ads (id, title, price, url) VALUES (1, 'Dropper', 8000, 'u')"
        )
        conn.executemany(
            "INSERT INTO price_history (ad_id, price, recorded_at) VALUES (?, ?, ?)",
            [(1, 10000, stamp), (1, 8000, stamp)],
        )
        conn.commit()

    by_id = {d["ad_id"]: d for d in lappars.get_price_drops(min_drop_pct=5.0, db=db)}
    assert by_id[1]["first_price"] == 10000
    assert by_id[1]["last_price"] == 8000
    assert by_id[1]["drop_pct"] == 20.0


def test_parse_amount_separators():
    assert lappars._parse_amount("1 234,56 €") == 1234.56
    assert lappars._parse_amount("1.234,56 €") == 1234.56
    assert lappars._parse_amount("12.999 lei") == 12999.0
    assert lappars._parse_amount("1,234") == 1234.0
    assert lappars._parse_amount("1500.5") == 1500.5
    assert lappars._parse_amount("9\xa0999 lei") == 9999.0
    assert lappars._parse_amount("договорная") == 0.0


def test_price_mdl_from_structured_and_numeric_values():
    eur = lappars._price_mdl_from_ad({"price": {"value": {"value": 1000, "unit": "UNIT_EUR"}}})
    assert eur == 1000 * lappars.EUR_TO_MDL
    assert lappars._price_mdl_from_ad({"price": {"value": 7500}}) == 7500.0
    # Decimals must not be glued onto the integer part (old bug: 1500.5 -> 15005).
    assert lappars._price_mdl_from_ad({"price": {"value": "1500.5 lei"}}) == 1500.5
