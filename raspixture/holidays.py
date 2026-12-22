"""Multi-country public holidays and world religious holiday provider with offline fallback."""

from __future__ import annotations

import json
import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import requests

logger = logging.getLogger("raspixture.holidays")

COUNTRY_LABELS: dict[str, str] = {
    "US": "United States",
    "CA": "Canada",
    "GB": "United Kingdom",
    "AU": "Australia",
    "NZ": "New Zealand",
    "IE": "Ireland",
    "DE": "Germany",
    "FR": "France",
    "ES": "Spain",
    "IT": "Italy",
    "NL": "Netherlands",
    "SE": "Sweden",
    "NO": "Norway",
    "JP": "Japan",
    "KR": "South Korea",
    "CN": "China",
    "TW": "Taiwan",
    "IN": "India",
    "SG": "Singapore",
    "PH": "Philippines",
    "MX": "Mexico",
    "BR": "Brazil",
    "IL": "Israel",
}

RELIGION_LABELS: dict[str, str] = {
    "christian": "Christian",
    "islamic": "Islamic",
    "jewish": "Jewish",
    "hindu": "Hindu",
    "buddhist": "Buddhist",
    "lunar": "Lunar / East Asian",
}


def _easter_sunday(year: int) -> date:
    """Meeus/Jones/Butcher Gregorian Easter algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    """Return the nth occurrence (1-indexed) of weekday (0=Mon..6=Sun) in month."""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year: int, month: int, weekday: int) -> date:
    """Return the last occurrence of weekday (0=Mon..6=Sun) in month."""
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    last = nxt - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _passover_gregorian(year: int) -> date:
    """Gauss algorithm for 15 Nisan (Passover Day 1) in the Gregorian calendar."""
    h_year = year + 3760
    a = (12 * h_year + 17) % 19
    b = h_year % 4
    q = 32.044093161144 + 1.5542417966212 * a + 0.25 * b - 0.0031777940220923 * h_year
    int_q = int(q)
    frac = q - int_q
    c = (int_q + 3 * h_year + 5 * b + 5) % 7
    if c in (2, 4, 6):
        int_q += 1
    elif c == 1 and a > 6 and frac >= 0.63287037:
        int_q += 2
    elif c == 0 and a > 11 and frac >= 0.897723765:
        int_q += 1
    # int_q is the Julian March day of 15 Nisan; convert Julian -> Gregorian
    julian_to_greg = (year // 100) - (year // 400) - 2
    day_of_march = int_q + julian_to_greg
    return date(year, 3, 1) + timedelta(days=day_of_march - 1)


def _islamic_to_jdn(hy: int, hm: int, hd: int) -> int:
    """Tabular Islamic calendar (Kuwaiti algorithm) to Julian Day Number."""
    return (
        int((11 * hy + 3) // 30)
        + 354 * hy
        + 30 * hm
        - int((hm - 1) // 2)
        + hd
        + 1948440
        - 385
    )


def _jdn_to_gregorian(jdn: int) -> date:
    """Convert Julian Day Number to Gregorian date."""
    a = jdn + 32044
    b = (4 * a + 3) // 146097
    c = a - (146097 * b) // 4
    d = (4 * c + 3) // 1461
    e = c - (1461 * d) // 4
    m = (5 * e + 2) // 153
    day = e - (153 * m + 2) // 5 + 1
    month = m + 3 - 12 * (m // 10)
    year = 100 * b + d - 4800 + (m // 10)
    return date(year, month, day)


# Verified lunar / lunisolar festival tables (2024–2032) for high accuracy
_LUNAR_EVENTS: dict[int, list[tuple[str, str]]] = {
    2024: [("2024-02-10", "Lunar New Year"), ("2024-02-24", "Lantern Festival"), ("2024-04-04", "Qingming Festival"), ("2024-06-10", "Dragon Boat Festival"), ("2024-09-17", "Mid-Autumn Festival")],
    2025: [("2025-01-29", "Lunar New Year"), ("2025-02-12", "Lantern Festival"), ("2025-04-04", "Qingming Festival"), ("2025-05-31", "Dragon Boat Festival"), ("2025-10-06", "Mid-Autumn Festival")],
    2026: [("2026-02-17", "Lunar New Year"), ("2026-03-03", "Lantern Festival"), ("2026-04-05", "Qingming Festival"), ("2026-06-19", "Dragon Boat Festival"), ("2026-09-25", "Mid-Autumn Festival")],
    2027: [("2027-02-06", "Lunar New Year"), ("2027-02-20", "Lantern Festival"), ("2027-04-05", "Qingming Festival"), ("2027-06-09", "Dragon Boat Festival"), ("2027-09-15", "Mid-Autumn Festival")],
    2028: [("2028-01-26", "Lunar New Year"), ("2028-02-09", "Lantern Festival"), ("2028-04-04", "Qingming Festival"), ("2028-05-28", "Dragon Boat Festival"), ("2028-10-03", "Mid-Autumn Festival")],
    2029: [("2029-02-13", "Lunar New Year"), ("2029-02-27", "Lantern Festival"), ("2029-04-04", "Qingming Festival"), ("2029-06-16", "Dragon Boat Festival"), ("2029-09-22", "Mid-Autumn Festival")],
    2030: [("2030-02-03", "Lunar New Year"), ("2030-02-17", "Lantern Festival"), ("2030-04-05", "Qingming Festival"), ("2030-06-05", "Dragon Boat Festival"), ("2030-09-12", "Mid-Autumn Festival")],
    2031: [("2031-01-23", "Lunar New Year"), ("2031-02-06", "Lantern Festival"), ("2031-04-05", "Qingming Festival"), ("2031-06-24", "Dragon Boat Festival"), ("2031-10-01", "Mid-Autumn Festival")],
    2032: [("2032-02-11", "Lunar New Year"), ("2032-02-25", "Lantern Festival"), ("2032-04-04", "Qingming Festival"), ("2032-06-12", "Dragon Boat Festival"), ("2032-09-19", "Mid-Autumn Festival")],
}

_HINDU_EVENTS: dict[int, list[tuple[str, str]]] = {
    2024: [("2024-03-08", "Maha Shivaratri"), ("2024-03-25", "Holi"), ("2024-04-17", "Rama Navami"), ("2024-08-26", "Janmashtami"), ("2024-09-07", "Ganesh Chaturthi"), ("2024-10-03", "Navaratri"), ("2024-10-12", "Dussehra"), ("2024-11-01", "Diwali")],
    2025: [("2025-02-26", "Maha Shivaratri"), ("2025-03-14", "Holi"), ("2025-04-06", "Rama Navami"), ("2025-08-16", "Janmashtami"), ("2025-08-27", "Ganesh Chaturthi"), ("2025-09-22", "Navaratri"), ("2025-10-02", "Dussehra"), ("2025-10-20", "Diwali")],
    2026: [("2026-02-15", "Maha Shivaratri"), ("2026-03-04", "Holi"), ("2026-03-27", "Rama Navami"), ("2026-09-04", "Janmashtami"), ("2026-09-14", "Ganesh Chaturthi"), ("2026-10-11", "Navaratri"), ("2026-10-20", "Dussehra"), ("2026-11-08", "Diwali")],
    2027: [("2027-03-06", "Maha Shivaratri"), ("2027-03-22", "Holi"), ("2027-04-15", "Rama Navami"), ("2027-08-25", "Janmashtami"), ("2027-09-04", "Ganesh Chaturthi"), ("2027-09-30", "Navaratri"), ("2027-10-09", "Dussehra"), ("2027-10-29", "Diwali")],
    2028: [("2028-02-23", "Maha Shivaratri"), ("2028-03-11", "Holi"), ("2028-04-03", "Rama Navami"), ("2028-08-13", "Janmashtami"), ("2028-08-23", "Ganesh Chaturthi"), ("2028-09-19", "Navaratri"), ("2028-09-28", "Dussehra"), ("2028-10-17", "Diwali")],
    2029: [("2029-02-12", "Maha Shivaratri"), ("2029-03-01", "Holi"), ("2029-03-24", "Rama Navami"), ("2029-09-01", "Janmashtami"), ("2029-09-11", "Ganesh Chaturthi"), ("2029-10-08", "Navaratri"), ("2029-10-17", "Dussehra"), ("2029-11-05", "Diwali")],
    2030: [("2030-03-02", "Maha Shivaratri"), ("2030-03-20", "Holi"), ("2030-04-12", "Rama Navami"), ("2030-08-21", "Janmashtami"), ("2030-09-01", "Ganesh Chaturthi"), ("2030-09-28", "Navaratri"), ("2030-10-06", "Dussehra"), ("2030-10-26", "Diwali")],
    2031: [("2031-02-20", "Maha Shivaratri"), ("2031-03-09", "Holi"), ("2031-04-01", "Rama Navami"), ("2031-08-11", "Janmashtami"), ("2031-08-21", "Ganesh Chaturthi"), ("2031-09-17", "Navaratri"), ("2031-09-26", "Dussehra"), ("2031-10-15", "Diwali")],
    2032: [("2032-02-09", "Maha Shivaratri"), ("2032-02-27", "Holi"), ("2032-03-20", "Rama Navami"), ("2032-08-29", "Janmashtami"), ("2032-09-08", "Ganesh Chaturthi"), ("2032-10-05", "Navaratri"), ("2032-10-14", "Dussehra"), ("2032-11-02", "Diwali")],
}

_BUDDHIST_EVENTS: dict[int, list[tuple[str, str]]] = {
    2024: [("2024-02-24", "Magha Puja"), ("2024-05-23", "Vesak (Buddha's Birthday)"), ("2024-07-20", "Asalha Puja")],
    2025: [("2025-02-12", "Magha Puja"), ("2025-05-12", "Vesak (Buddha's Birthday)"), ("2025-07-10", "Asalha Puja")],
    2026: [("2026-03-03", "Magha Puja"), ("2026-05-31", "Vesak (Buddha's Birthday)"), ("2026-07-29", "Asalha Puja")],
    2027: [("2027-02-21", "Magha Puja"), ("2027-05-20", "Vesak (Buddha's Birthday)"), ("2027-07-18", "Asalha Puja")],
    2028: [("2028-02-10", "Magha Puja"), ("2028-05-09", "Vesak (Buddha's Birthday)"), ("2028-07-06", "Asalha Puja")],
    2029: [("2029-02-28", "Magha Puja"), ("2029-05-27", "Vesak (Buddha's Birthday)"), ("2029-07-25", "Asalha Puja")],
    2030: [("2030-02-17", "Magha Puja"), ("2030-05-17", "Vesak (Buddha's Birthday)"), ("2030-07-15", "Asalha Puja")],
    2031: [("2031-02-06", "Magha Puja"), ("2031-05-06", "Vesak (Buddha's Birthday)"), ("2031-07-04", "Asalha Puja")],
    2032: [("2032-02-25", "Magha Puja"), ("2032-05-24", "Vesak (Buddha's Birthday)"), ("2032-07-22", "Asalha Puja")],
}


def compute_religious_holidays(year: int, religion: str) -> list[dict[str, Any]]:
    """Compute religious holidays for a given Gregorian year offline."""
    rel = religion.lower().strip()
    label = RELIGION_LABELS.get(rel, rel.title())
    entries: list[tuple[date, str]] = []

    if rel == "christian":
        easter = _easter_sunday(year)
        entries = [
            (date(year, 1, 6), "Epiphany"),
            (easter - timedelta(days=46), "Ash Wednesday"),
            (easter - timedelta(days=7), "Palm Sunday"),
            (easter - timedelta(days=2), "Good Friday"),
            (easter, "Easter Sunday"),
            (easter + timedelta(days=39), "Ascension Day"),
            (easter + timedelta(days=49), "Pentecost"),
            (date(year, 11, 1), "All Saints' Day"),
            (date(year, 12, 24), "Christmas Eve"),
            (date(year, 12, 25), "Christmas Day"),
        ]
    elif rel == "jewish":
        # Rosh Hashanah is always 163 days after Passover Day 1 (15 Nisan -> 1 Tishrei)
        passover = _passover_gregorian(year)
        prev_passover = _passover_gregorian(year - 1)
        rosh = passover + timedelta(days=163)
        prev_rosh = prev_passover + timedelta(days=163)
        # Hanukkah is 25 Kislev (~83-84 days after 1 Tishrei); exact offset via Hebrew month lengths
        next_passover = _passover_gregorian(year + 1)
        year_len = (next_passover + timedelta(days=163) - rosh).days
        kislev_offset = 83 if year_len in (353, 383) else 84
        hanukkah = rosh + timedelta(days=kislev_offset)
        prev_len = (rosh - prev_rosh).days
        prev_hanukkah = prev_rosh + timedelta(days=83 if prev_len in (353, 383) else 84)

        candidates = [
            (passover - timedelta(days=59), "Tu BiShvat"),
            (passover - timedelta(days=30), "Purim"),
            (passover, "Passover (Pesach)"),
            (passover + timedelta(days=33), "Lag BaOmer"),
            (passover + timedelta(days=50), "Shavuot"),
            (passover + timedelta(days=113), "Tisha B'Av"),
            (rosh, "Rosh Hashanah"),
            (rosh + timedelta(days=9), "Yom Kippur"),
            (rosh + timedelta(days=14), "Sukkot"),
            (rosh + timedelta(days=22), "Simchat Torah"),
            (hanukkah, "Hanukkah"),
            (prev_hanukkah, "Hanukkah"),
        ]
        entries = [(d, name) for d, name in candidates if d.year == year]
    elif rel == "islamic":
        # Approximate Hijri year spanning Gregorian `year`
        est_hy = int((year - 622) * 33 / 32)
        islamic_defs = [
            (1, 1, "Islamic New Year"),
            (1, 10, "Ashura"),
            (3, 12, "Mawlid al-Nabi"),
            (9, 1, "Start of Ramadan"),
            (9, 27, "Laylat al-Qadr"),
            (10, 1, "Eid al-Fitr"),
            (12, 9, "Day of Arafah"),
            (12, 10, "Eid al-Adha"),
        ]
        for hy in (est_hy - 1, est_hy, est_hy + 1):
            for hm, hd, name in islamic_defs:
                g_date = _jdn_to_gregorian(_islamic_to_jdn(hy, hm, hd))
                if g_date.year == year:
                    entries.append((g_date, name))
    elif rel == "hindu":
        entries.append((date(year, 1, 14), "Makar Sankranti / Pongal"))
        for iso, name in _HINDU_EVENTS.get(year, []):
            entries.append((date.fromisoformat(iso), name))
    elif rel == "buddhist":
        for iso, name in _BUDDHIST_EVENTS.get(year, []):
            entries.append((date.fromisoformat(iso), name))
        entries.append((date(year, 12, 8), "Bodhi Day"))
    elif rel == "lunar":
        for iso, name in _LUNAR_EVENTS.get(year, []):
            entries.append((date.fromisoformat(iso), name))

    return [
        {
            "date": d.isoformat(),
            "name": name,
            "kind": "religion",
            "source": rel,
            "source_label": label,
        }
        for d, name in entries
    ]


def compute_offline_country_holidays(year: int, country_code: str) -> list[dict[str, Any]]:
    """Offline fallback for major public holidays per country."""
    cc = country_code.upper().strip()
    label = COUNTRY_LABELS.get(cc, cc)
    easter = _easter_sunday(year)
    entries: list[tuple[date, str]] = []

    if cc == "US":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (_nth_weekday(year, 1, 0, 3), "Martin Luther King Jr. Day"),
            (_nth_weekday(year, 2, 0, 3), "Presidents' Day"),
            (_last_weekday(year, 5, 0), "Memorial Day"),
            (date(year, 6, 19), "Juneteenth"),
            (date(year, 7, 4), "Independence Day"),
            (_nth_weekday(year, 9, 0, 1), "Labor Day"),
            (_nth_weekday(year, 10, 0, 2), "Indigenous Peoples' / Columbus Day"),
            (date(year, 11, 11), "Veterans Day"),
            (_nth_weekday(year, 11, 3, 4), "Thanksgiving Day"),
            (date(year, 12, 25), "Christmas Day"),
        ]
    elif cc == "CA":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (easter - timedelta(days=2), "Good Friday"),
            (_last_weekday(year, 5, 0) if date(year, 5, 25).weekday() == 0 else _last_weekday(year, 5, 0) - timedelta(days=7 if _last_weekday(year, 5, 0).day >= 25 else 0), "Victoria Day"),
            (date(year, 7, 1), "Canada Day"),
            (_nth_weekday(year, 9, 0, 1), "Labour Day"),
            (date(year, 9, 30), "Truth and Reconciliation Day"),
            (_nth_weekday(year, 10, 0, 2), "Thanksgiving Day"),
            (date(year, 11, 11), "Remembrance Day"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "Boxing Day"),
        ]
    elif cc == "GB":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (easter - timedelta(days=2), "Good Friday"),
            (easter + timedelta(days=1), "Easter Monday"),
            (_nth_weekday(year, 5, 0, 1), "Early May Bank Holiday"),
            (_last_weekday(year, 5, 0), "Spring Bank Holiday"),
            (_last_weekday(year, 8, 0), "Summer Bank Holiday"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "Boxing Day"),
        ]
    elif cc == "AU":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (date(year, 1, 26), "Australia Day"),
            (easter - timedelta(days=2), "Good Friday"),
            (easter + timedelta(days=1), "Easter Monday"),
            (date(year, 4, 25), "Anzac Day"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "Boxing Day"),
        ]
    elif cc == "NZ":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (date(year, 2, 6), "Waitangi Day"),
            (easter - timedelta(days=2), "Good Friday"),
            (easter + timedelta(days=1), "Easter Monday"),
            (date(year, 4, 25), "Anzac Day"),
            (_nth_weekday(year, 10, 0, 4), "Labour Day"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "Boxing Day"),
        ]
    elif cc == "IE":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (date(year, 3, 17), "St. Patrick's Day"),
            (easter + timedelta(days=1), "Easter Monday"),
            (_nth_weekday(year, 5, 0, 1), "May Day"),
            (_nth_weekday(year, 6, 0, 1), "June Bank Holiday"),
            (_nth_weekday(year, 8, 0, 1), "August Bank Holiday"),
            (_last_weekday(year, 10, 0), "October Bank Holiday"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "St. Stephen's Day"),
        ]
    elif cc == "DE":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (easter - timedelta(days=2), "Good Friday"),
            (easter + timedelta(days=1), "Easter Monday"),
            (date(year, 5, 1), "Labour Day"),
            (easter + timedelta(days=39), "Ascension Day"),
            (easter + timedelta(days=50), "Whit Monday"),
            (date(year, 10, 3), "German Unity Day"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "St. Stephen's Day"),
        ]
    elif cc == "FR":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (easter + timedelta(days=1), "Easter Monday"),
            (date(year, 5, 1), "Labour Day"),
            (date(year, 5, 8), "Victory in Europe Day"),
            (easter + timedelta(days=39), "Ascension Day"),
            (date(year, 7, 14), "Bastille Day"),
            (date(year, 8, 15), "Assumption Day"),
            (date(year, 11, 1), "All Saints' Day"),
            (date(year, 11, 11), "Armistice Day"),
            (date(year, 12, 25), "Christmas Day"),
        ]
    elif cc == "ES":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (date(year, 1, 6), "Epiphany"),
            (easter - timedelta(days=2), "Good Friday"),
            (date(year, 5, 1), "Labour Day"),
            (date(year, 8, 15), "Assumption Day"),
            (date(year, 10, 12), "National Day of Spain"),
            (date(year, 11, 1), "All Saints' Day"),
            (date(year, 12, 6), "Constitution Day"),
            (date(year, 12, 8), "Immaculate Conception"),
            (date(year, 12, 25), "Christmas Day"),
        ]
    elif cc == "IT":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (date(year, 1, 6), "Epiphany"),
            (easter + timedelta(days=1), "Easter Monday"),
            (date(year, 4, 25), "Liberation Day"),
            (date(year, 5, 1), "Labour Day"),
            (date(year, 6, 2), "Republic Day"),
            (date(year, 8, 15), "Ferragosto"),
            (date(year, 11, 1), "All Saints' Day"),
            (date(year, 12, 8), "Immaculate Conception"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "St. Stephen's Day"),
        ]
    elif cc in ("NL", "SE", "NO"):
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (easter - timedelta(days=2), "Good Friday"),
            (easter + timedelta(days=1), "Easter Monday"),
            (easter + timedelta(days=39), "Ascension Day"),
            (easter + timedelta(days=50), "Whit Monday"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 26), "Second Day of Christmas"),
        ]
        if cc == "NL":
            entries.append((date(year, 4, 27), "King's Day"))
        elif cc == "SE":
            entries.extend([(date(year, 5, 1), "May Day"), (date(year, 6, 6), "National Day of Sweden")])
        elif cc == "NO":
            entries.extend([(date(year, 5, 1), "Labour Day"), (date(year, 5, 17), "Constitution Day")])
    elif cc == "JP":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (_nth_weekday(year, 1, 0, 2), "Coming of Age Day"),
            (date(year, 2, 11), "National Foundation Day"),
            (date(year, 2, 23), "Emperor's Birthday"),
            (date(year, 3, 20), "Vernal Equinox Day"),
            (date(year, 4, 29), "Showa Day"),
            (date(year, 5, 3), "Constitution Memorial Day"),
            (date(year, 5, 4), "Greenery Day"),
            (date(year, 5, 5), "Children's Day"),
            (_nth_weekday(year, 7, 0, 3), "Marine Day"),
            (date(year, 8, 11), "Mountain Day"),
            (_nth_weekday(year, 9, 0, 3), "Respect for the Aged Day"),
            (date(year, 9, 23), "Autumnal Equinox Day"),
            (_nth_weekday(year, 10, 0, 2), "Sports Day"),
            (date(year, 11, 3), "Culture Day"),
            (date(year, 11, 23), "Labor Thanksgiving Day"),
        ]
    elif cc == "KR":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (date(year, 3, 1), "Independence Movement Day"),
            (date(year, 5, 5), "Children's Day"),
            (date(year, 6, 6), "Memorial Day"),
            (date(year, 8, 15), "Liberation Day"),
            (date(year, 10, 3), "National Foundation Day"),
            (date(year, 10, 9), "Hangul Day"),
            (date(year, 12, 25), "Christmas Day"),
        ]
        for iso, name in _LUNAR_EVENTS.get(year, []):
            if name == "Lunar New Year":
                entries.append((date.fromisoformat(iso), "Seollal (Lunar New Year)"))
            elif name == "Mid-Autumn Festival":
                entries.append((date.fromisoformat(iso), "Chuseok"))
    elif cc in ("CN", "TW", "SG"):
        entries = [(date(year, 1, 1), "New Year's Day"), (date(year, 5, 1), "Labour Day")]
        if cc == "CN":
            entries.append((date(year, 10, 1), "National Day"))
        elif cc == "TW":
            entries.extend([(date(year, 2, 28), "Peace Memorial Day"), (date(year, 10, 10), "National Day")])
        elif cc == "SG":
            entries.extend([(date(year, 8, 9), "National Day"), (date(year, 12, 25), "Christmas Day")])
        for iso, name in _LUNAR_EVENTS.get(year, []):
            if name in ("Lunar New Year", "Qingming Festival", "Dragon Boat Festival", "Mid-Autumn Festival"):
                entries.append((date.fromisoformat(iso), name))
    elif cc == "IN":
        entries = [
            (date(year, 1, 26), "Republic Day"),
            (date(year, 8, 15), "Independence Day"),
            (date(year, 10, 2), "Gandhi Jayanti"),
            (date(year, 12, 25), "Christmas Day"),
        ]
        for iso, name in _HINDU_EVENTS.get(year, []):
            if name in ("Holi", "Dussehra", "Diwali"):
                entries.append((date.fromisoformat(iso), name))
    elif cc == "PH":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (easter - timedelta(days=3), "Maundy Thursday"),
            (easter - timedelta(days=2), "Good Friday"),
            (date(year, 4, 9), "Day of Valor"),
            (date(year, 5, 1), "Labor Day"),
            (date(year, 6, 12), "Independence Day"),
            (_last_weekday(year, 8, 0), "National Heroes Day"),
            (date(year, 11, 30), "Bonifacio Day"),
            (date(year, 12, 25), "Christmas Day"),
            (date(year, 12, 30), "Rizal Day"),
        ]
    elif cc == "MX":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (_nth_weekday(year, 2, 0, 1), "Constitution Day"),
            (_nth_weekday(year, 3, 0, 3), "Benito Juárez's Birthday"),
            (date(year, 5, 1), "Labor Day"),
            (date(year, 9, 16), "Independence Day"),
            (_nth_weekday(year, 11, 0, 3), "Revolution Day"),
            (date(year, 12, 25), "Christmas Day"),
        ]
    elif cc == "BR":
        entries = [
            (date(year, 1, 1), "New Year's Day"),
            (easter - timedelta(days=47), "Carnival"),
            (easter - timedelta(days=2), "Good Friday"),
            (date(year, 4, 21), "Tiradentes Day"),
            (date(year, 5, 1), "Labour Day"),
            (date(year, 9, 7), "Independence Day"),
            (date(year, 10, 12), "Our Lady of Aparecida"),
            (date(year, 11, 2), "All Souls' Day"),
            (date(year, 11, 15), "Republic Proclamation Day"),
            (date(year, 12, 25), "Christmas Day"),
        ]
    elif cc == "IL":
        for h in compute_religious_holidays(year, "jewish"):
            if h["name"] in ("Passover (Pesach)", "Shavuot", "Rosh Hashanah", "Yom Kippur", "Sukkot", "Simchat Torah"):
                entries.append((date.fromisoformat(h["date"]), h["name"]))
        passover = _passover_gregorian(year)
        entries.append((passover + timedelta(days=20), "Yom Ha'atzmaut (Independence Day)"))
    else:
        entries = [(date(year, 1, 1), "New Year's Day"), (date(year, 12, 25), "Christmas Day")]

    return [
        {
            "date": d.isoformat(),
            "name": name,
            "kind": "country",
            "source": cc,
            "source_label": label,
        }
        for d, name in entries
    ]


class HolidayService:
    """Provides combined country + religious holidays with disk-cached Nager.Date enrichment."""

    CACHE_TTL_SECONDS = 30 * 86400

    def __init__(
        self,
        cache_path: Path,
        session: requests.Session | None = None,
        timeout: int = 8,
    ) -> None:
        self.cache_path = cache_path
        self.cache_path.parent.mkdir(parents=True, exist_ok=True)
        self.session = session or requests.Session()
        self.timeout = timeout
        self._lock = threading.Lock()
        self._cache: dict[str, Any] = self._load_cache()

    def _load_cache(self) -> dict[str, Any]:
        if not self.cache_path.is_file():
            return {}
        try:
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save_cache(self) -> None:
        try:
            with self._lock:
                snapshot = json.dumps(self._cache, indent=2)
            tmp = self.cache_path.with_suffix(".tmp")
            tmp.write_text(snapshot, encoding="utf-8")
            tmp.replace(self.cache_path)
        except OSError:
            pass

    def _get_country_holidays(
        self, year: int, country_code: str, allow_network: bool = True
    ) -> list[dict[str, Any]]:
        cc = country_code.upper().strip()
        key = f"{year}:{cc}"
        with self._lock:
            cached = self._cache.get(key)
        now = time.time()
        if isinstance(cached, dict) and (now - float(cached.get("ts", 0))) < self.CACHE_TTL_SECONDS:
            items = cached.get("items")
            if isinstance(items, list):
                return items

        if allow_network:
            try:
                resp = self.session.get(
                    f"https://date.nager.at/api/v3/PublicHolidays/{year}/{cc}",
                    timeout=self.timeout,
                    headers={"Accept": "application/json", "User-Agent": "RasPixture/1.0"},
                )
                if resp.status_code == 200:
                    raw = resp.json()
                    if isinstance(raw, list) and raw:
                        label = COUNTRY_LABELS.get(cc, cc)
                        parsed: list[dict[str, Any]] = []
                        seen: set[tuple[str, str]] = set()
                        for entry in raw:
                            if not isinstance(entry, dict):
                                continue
                            # Include nationwide public holidays (global=True or counties=None)
                            if entry.get("global") is False and entry.get("counties"):
                                continue
                            d_str = str(entry.get("date") or "").strip()
                            name = str(entry.get("name") or entry.get("localName") or "").strip()
                            if not d_str or not name:
                                continue
                            sig = (d_str, name.lower())
                            if sig in seen:
                                continue
                            seen.add(sig)
                            parsed.append(
                                {
                                    "date": d_str,
                                    "name": name,
                                    "kind": "country",
                                    "source": cc,
                                    "source_label": label,
                                }
                            )
                        if parsed:
                            with self._lock:
                                self._cache[key] = {"ts": now, "items": parsed}
                            self._save_cache()
                            return parsed
            except Exception as exc:
                logger.debug("Nager.Date lookup skipped for %s/%s (using offline rules): %s", year, cc, exc)

        return compute_offline_country_holidays(year, cc)

    def get_holidays(
        self,
        year: int,
        countries: list[str] | None = None,
        religions: list[str] | None = None,
        allow_network: bool = True,
    ) -> list[dict[str, Any]]:
        """Return deduplicated, chronologically sorted holidays for the given year, countries, and religions."""
        merged: dict[tuple[str, str], dict[str, Any]] = {}

        def _add_item(item: dict[str, Any]) -> None:
            d_str = str(item["date"])
            norm_name = str(item["name"]).strip().lower()
            sig = (d_str, norm_name)
            existing = merged.get(sig)
            if existing is None:
                merged[sig] = {
                    "date": d_str,
                    "name": str(item["name"]).strip(),
                    "kind": item["kind"],
                    "sources": [str(item["source_label"])],
                }
            else:
                if existing["kind"] != item["kind"]:
                    existing["kind"] = "both"
                lbl = str(item["source_label"])
                if lbl not in existing["sources"]:
                    existing["sources"].append(lbl)

        for cc in countries or []:
            if cc in COUNTRY_LABELS:
                for item in self._get_country_holidays(year, cc, allow_network=allow_network):
                    _add_item(item)

        for rel in religions or []:
            if rel in RELIGION_LABELS:
                for item in compute_religious_holidays(year, rel):
                    _add_item(item)

        return sorted(merged.values(), key=lambda x: (x["date"], x["name"]))
