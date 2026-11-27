#!/usr/bin/env python3
"""Верификация дюрации: сравнение ISS DURATION с расчётом Маколея по потокам.

Бумаги со скриншота + эталонная ОФЗ:
  SU26247RMFS5  ОФЗ 26247   — без оферты, без амортизации (ISS dur 5.98)
  RU000A0JX1S1  РЖД-41      — пут-оферта 07.12.26 (ISS dur 0.02)
  RU000A10A3Z4  ГТЛК 2P-04  — пут-оферта 10.11.27 (ISS dur 0.84)
  RU000A10BQR6  СБСекьюр2А  — амортизация, без оферты (ISS dur 0.41)
  RU000A10ASC6  Европлн1Р9  — амортизация, без оферты (ISS dur 0.80)

Маколей: D = Σ t_i·PV_i / Σ PV_i, дисконт по эффективной годовой ставке,
t_i — дни/365.25. Потоки: купоны ISS (при пробеле — синтез равных купонов
от coupon_value с шагом coupon_period_days) + амортизация + остаток номинала.
"""
import json
import os
import sys
from datetime import date, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import fetch_bonds as fb  # noqa: E402 — авто-фолбэк SSL внутри http_get

TODAY = date(2026, 11, 27)
Y2D = 365.25
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def iss_flows(secid):
    """График купонов и амортизации из ISS; если эндпойнт недоступен/не отдаёт
    блоки — возвращаем пустые графики (build_cashflows синтезирует купоны)."""
    base = f"https://iss.moex.com/iss/securities/{secid}"
    cp, am = [], []
    try:
        c = json.loads(fb.http_get(base + "/coupons.json?iss.meta=off&iss.only=coupons").decode("utf-8-sig"))
        if "coupons" in c:
            cp = [dict(zip(c["coupons"]["columns"], r)) for r in c["coupons"]["data"]]
        else:
            print(f"   (!) ISS не отдал купоны {secid} — синтезирую из coupon_value/period")
    except Exception as e:  # noqa: BLE001
        print(f"   (!) ISS купоны {secid} недоступны ({type(e).__name__}) — синтез")
    try:
        a = json.loads(fb.http_get(base + "/amortizations.json?iss.meta=off&iss.only=amortizations").decode("utf-8-sig"))
        if "amortizations" in a:
            am = [dict(zip(a["amortizations"]["columns"], r)) for r in a["amortizations"]["data"]]
    except Exception as e:  # noqa: BLE001
        print(f"   (!) ISS амортизация {secid} недоступна ({type(e).__name__})")
    return cp, am


def d10(v):
    return date.fromisoformat(v[:10]) if v else None


def build_cashflows(cp, am, end, face, coupon_value, period_days, coupon_next):
    """Потоки до end (date): [(date, ₽)] — купоны, амортизация, остаток номинала."""
    fl = []
    for c in cp:
        sd = d10(c.get("startdate"))
        v = float(c.get("value") or 0)
        if sd and TODAY <= sd <= end and v > 0:
            fl.append([sd, v])
    # пробелы в графике (fix_unknown) — синтез равных купонов
    known = {d0 for d0, _ in fl}
    if period_days and coupon_next:
        cur = d10(coupon_next)
        amt = float(coupon_value or 0)
        while cur and cur <= end:
            if not any(abs((cur - d0).days) < 7 for d0 in known):
                fl.append([cur, amt])
            cur += timedelta(days=period_days)
    # амортизация
    rest = face
    for a in am:
        sd = d10(a.get("startdate"))
        v = float(a.get("value") or 0)
        if sd and TODAY <= sd <= end and v > 0:
            fl.append([sd, v])
            rest -= v
    merged = {}
    for d0, v in fl:
        merged[d0] = merged.get(d0, 0.0) + v
    merged[end] = merged.get(end, 0.0) + rest
    return sorted(merged.items())


def macaulay(flows, y_eff):
    num = den = 0.0
    for d0, amt in flows:
        yrs = (d0 - TODAY).days / Y2D
        pv = amt / (1.0 + y_eff) ** yrs
        num += yrs * pv
        den += pv
    return num / den if den else None


data = json.load(open(os.path.join(REPO, "data", "bonds.json")))
bonds = {b["secid"]: b for b in data["bonds"]}

CASES = [
    ("SU26247RMFS5", 0.1698),
    ("RU000A0JX1S1", 0.250928),
    ("RU000A10A3Z4", 0.185725),
    ("RU000A10BQR6", 0.1646),
    ("RU000A10ASC6", 0.1636),
]

for secid, y_eff in CASES:
    b = bonds[secid]
    cp, am = iss_flows(secid)
    face = float(b["facevalue"])
    mat = date.fromisoformat(b["maturity"])
    offer = b.get("offer_date")
    print(f"\n== {b['shortname']} ({secid}) mat={b['maturity']} offer={offer} "
          f"ISS_dur={b['duration_years']} amort={b['amortizing']} y_eff={y_eff:.4f}")
    fut = sum(1 for c in cp if d10(c.get("startdate")) and TODAY <= d10(c["startdate"]) <= mat)
    print(f"   купонов ISS до погашения: {fut}, записей амортизации: {len(am)}")
    dm = macaulay(build_cashflows(cp, am, mat, face, b["coupon_value"],
                                  b["coupon_period_days"], b["coupon_next"]), y_eff)
    print(f"   Маколей до ПОГАШЕНИЯ: {dm:.2f} лет" if dm else "   до погашения: n/a")
    if offer:
        do = macaulay(build_cashflows(cp, am, date.fromisoformat(offer), face,
                                      b["coupon_value"], b["coupon_period_days"],
                                      b["coupon_next"]), y_eff)
        print(f"   Маколей до ОФЕРТЫ  : {do:.2f} лет" if do else "   до оферты: n/a")
