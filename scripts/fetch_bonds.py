#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Сбор данных по облигациям Московской биржи: TQCB (рублёвые корпоративные) + TQOB (ОФЗ).
Облигации с плавающим купоном (флоатеры) исключаются из выборки по умолчанию (--include-floaters отменяет).

Источники:
  1. ISS MOEX (iss.moex.com) — цены, номинал, погашение, купоны, доходности, дюрация, объёмы.
  2. moex.com страница облигации /ru/bonds/<secid> — кредитные рейтинги выпуска и эмитента
     (встроенный JSON: issueCreditRatingData / creditRatingData) и флаг «для квалифицированных
     инвесторов» (isQualifiedInvestors). Рейтинги меняются редко — кэшируются в data/ratings_cache.json,
     ежедневно обновляется ротация (старые записи первыми) и новые бумаги.

Выход:
  data/bonds.json            — свежий слепок для страницы
  data/history/bonds-YYYY-MM-DD.json — ежедневные слепки (хранятся HISTORY_DAYS дней)
  data/ratings_cache.json    — кэш рейтингов (коммитится в репозиторий)

Только стандартная библиотека Python — без зависимостей.
"""
import argparse
import datetime as dt
import gzip
import json
import os
import re
import ssl
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

# ----------------------------------------------------------------------------- константы
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(REPO, "data")
HIST_DIR = os.path.join(DATA_DIR, "history")

UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) "
      "Chrome/124.0 Safari/537.36 moex-bond-screener/1.0 (+github-pages)")
ISS_BOARD_URL_TMPL = ("https://iss.moex.com/iss/engines/stock/markets/bonds/boards/{board}/"
                      "securities.json?iss.meta=off&iss.only=securities,marketdata")
BOARDS = ("TQCB", "TQOB")   # TQCB — корпоративные, TQOB — гособлигации (ОФЗ)
BOARD_LABEL = {"TQCB": "корпоративные облигации", "TQOB": "государственные облигации (ОФЗ)"}
SOVEREIGN_RATING = {"agency": "Минфин России", "level": "ОФЗ", "date": None,
                    "ordinal": 105, "book": None}
BOND_PAGE_URL = "https://www.moex.com/ru/bonds/{secid}"
ISS_COUPONS_URL = ("https://iss.moex.com/iss/securities/{secid}/coupons.json"
                   "?iss.meta=off&iss.only=coupons")
ISS_HISTORY_URL = ("https://iss.moex.com/iss/history/engines/stock/markets/bonds/boards/{board}/"
                   "securities/{secid}.json?iss.meta=off&iss.only=history"
                   "&from={frm}&until={until}&limit=25")
HISTORY_WINDOW_DAYS = 21   # календарных дней ≈ 15 торговых сессий

HISTORY_DAYS = 180          # сколько дневных слепков хранить
ROTATION_DEFAULT = 80       # сколько cached-рейтингов обновлять за запуск
PAGE_THREADS = 8
PAGE_RETRIES = 2

# Национальная рейтинговая шкала (moex.com): ruAAA..ruD; АКРА пишет "AAA(RU)", Эксперт РА "ruAAA".
LEVEL_ORDINAL = {
    "AAA": 100, "AA+": 95, "AA": 90, "AA-": 85,
    "A+": 80, "A": 75, "A-": 70,
    "BBB+": 65, "BBB": 60, "BBB-": 55,
    "BB+": 50, "BB": 45, "BB-": 40,
    "B+": 35, "B": 30, "B-": 25,
    "C+": 20, "C": 15, "C-": 10, "D": 5,
}
MIN_ORDINAL = LEVEL_ORDINAL["A"]     # порог «A и выше» по умолчанию (ruA- уже не проходит)

_CYR = str.maketrans("АВЕКМНОРСТУХ", "ABEKMHOPCTYX")


# ----------------------------------------------------------------------------- http
CA_DIR = os.path.join(REPO, "certs")  # корень и Sub CA НУЦ Минцифры (см. certs/README.md)

_FALLBACK_CTX = None
_FALLBACK_LOOKED = False


def _fallback_ctx():
    """SSL-контекст с сертификатами НУЦ Минцифры из certs/ (ленивый, кэшируется).

    Нужен там, где системное хранилище доверия не содержит Russian Trusted Root CA
    (GitHub Actions runner, свежие Linux-контейнеры): с 2026-04 сертификаты *.moex.com
    выпущены НУЦ Минцифры, без этого корня проверка TLS падает с CERTIFICATE_VERIFY_FAILED.
    """
    global _FALLBACK_CTX, _FALLBACK_LOOKED
    if not _FALLBACK_LOOKED:
        _FALLBACK_LOOKED = True
        if os.path.isdir(CA_DIR):
            ctx = ssl.create_default_context()
            loaded = False
            for name in sorted(os.listdir(CA_DIR)):
                if name.lower().endswith((".crt", ".pem")):
                    try:
                        ctx.load_verify_locations(os.path.join(CA_DIR, name))
                        loaded = True
                    except (ssl.SSLError, ValueError, OSError):
                        pass
            if loaded:
                _FALLBACK_CTX = ctx
    return _FALLBACK_CTX


def _ctx(insecure: bool):
    if insecure:
        return ssl._create_unverified_context()
    return None


def http_get(url: str, timeout: int = 40, insecure: bool = False, retries: int = 2) -> bytes:
    last_err = None
    ctx = _ctx(insecure)
    for attempt in range(retries + 1):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "*/*",
                "Accept-Encoding": "gzip",
                "Accept-Language": "ru-RU,ru;q=0.9",
            })
            with urllib.request.urlopen(req, timeout=timeout, context=ctx) as r:
                raw = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    raw = gzip.decompress(raw)
                return raw
        except Exception as e:  # noqa: BLE001 - сетевые ошибки любого рода ретраим
            last_err = e
            # Системное хранилище не доверяет корню НУЦ Минцифры (self-signed certificate
            # in certificate chain) — следующая попытка идёт с сертификатами из certs/.
            if (not insecure and "CERTIFICATE_VERIFY_FAILED" in str(e)
                    and _fallback_ctx() is not None):
                ctx = _fallback_ctx()
                print("SSL: системное хранилище не содержит корень НУЦ Минцифры — "
                      "применяю сертификаты из certs/ (см. certs/README.md)", file=sys.stderr)
            time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(f"GET {url} failed: {last_err}")


def iss_json(url: str, insecure: bool) -> dict:
    return json.loads(http_get(url, insecure=insecure).decode("utf-8-sig"))


# ----------------------------------------------------------------------------- iss board
def fetch_board(board: str, insecure: bool):
    d = iss_json(ISS_BOARD_URL_TMPL.format(board=board), insecure)
    sec_cols = d["securities"]["columns"]
    md_cols = d["marketdata"]["columns"]
    secs = [dict(zip(sec_cols, r)) for r in d["securities"]["data"]]
    mds = {dict(zip(md_cols, r))["SECID"]: dict(zip(md_cols, r)) for r in d["marketdata"]["data"]}
    return secs, mds


def first_positive(*vals):
    for v in vals:
        try:
            v = float(v)
        except (TypeError, ValueError):
            continue
        if v and v > 0:
            return v
    return None


# ----------------------------------------------------------------------------- moex.com page
def _extract_json_array(html: str, key: str):
    """Достаёт значение ключа-массива из встроенного в HTML JSON (скобочный баланс)."""
    i = html.find('"%s":' % key)
    if i < 0:
        return None
    j = html.find("[", i)
    if j < 0:
        return None
    depth, in_str, esc = 0, False, False
    for k in range(j, min(len(html), j + 400000)):
        c = html[k]
        if in_str:
            if esc:
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                in_str = False
        else:
            if c == '"':
                in_str = True
            elif c == "[":
                depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0:
                    try:
                        return json.loads(html[j:k + 1])
                    except json.JSONDecodeError:
                        return None
    return None


def _extract_json_scalar(html: str, key: str):
    m = __import__("re").search(r'"%s":\s*(true|false|null|[-0-9.]+)' % key, html)
    if not m:
        return None
    v = m.group(1)
    if v == "true":
        return True
    if v == "false":
        return False
    if v == "null":
        return None
    try:
        return float(v) if "." in v else int(v)
    except ValueError:
        return v


def _pack_rating_records(recs):
    out = []
    for r in recs or []:
        if not isinstance(r, dict):
            continue
        out.append({
            "agency": r.get("agency_name_short_ru"),
            "level": r.get("rating_level_name_short_ru"),
            "date": (r.get("rating_date") or r.get("rating_publicate_date") or "")[:10],
            "book": r.get("rating_book_name_short_ru"),
        })
    return out


def _schedule_kind(rows):
    """Тип купона по графику выплат со страницы moex.com: у фиксированных
    ставка (valueprc) одинакова по всем купонам, у плавающих различается."""
    vals = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        v = r.get("valueprc", r.get("value_prc"))
        try:
            v = float(v) if v is not None else None
        except (TypeError, ValueError):
            v = None
        if v:
            vals.append(v)
    if len(vals) >= 2:
        return "fix" if max(vals) == min(vals) else "float"
    return "unknown"


def parse_bond_page(html: str) -> dict:
    issue = _pack_rating_records(_extract_json_array(html, "issueCreditRatingData"))
    issuer = _pack_rating_records(_extract_json_array(html, "creditRatingData"))
    kind = _schedule_kind(_extract_json_array(html, "paymentSchedule"))
    return {
        "issue_ratings": issue,
        "issuer_ratings": issuer,
        "qualified_only": bool(_extract_json_scalar(html, "isQualifiedInvestors")),
        "coupon_kind": kind,
    }


def fetch_rating_for(secid: str, insecure: bool) -> dict:
    html = http_get(BOND_PAGE_URL.format(secid=secid), insecure=insecure,
                    retries=PAGE_RETRIES).decode("utf-8", "replace")
    return parse_bond_page(html)


# ----------------------------------------------------------------------------- ratings
def norm_level(raw):
    """'AAA(RU)' / 'ruAA-' / 'АА-' -> ('AA-', 90) или (None, None)."""
    if not raw:
        return None, None
    t = str(raw).strip().upper().translate(_CYR)
    t = t.replace("(RU)", "").replace("|RU", "")
    t = t.split(".")[0].strip()
    if t.startswith("RU"):
        t = t[2:]
    if t == "A++":        # НРА-подобная запись высшей категории
        t = "AAA"
    if t in LEVEL_ORDINAL:
        return t, LEVEL_ORDINAL[t]
    return None, None


def best_rating(records):
    """Максимальный (по шкале) валидный рейтинг из набора записей."""
    best = None
    for r in records or []:
        lvl, ordn = norm_level(r.get("level"))
        if ordn is None:
            continue
        cand = {"agency": r.get("agency"), "level": "ru" + lvl,
                "level_raw": r.get("level"), "date": r.get("date"),
                "ordinal": ordn, "book": r.get("book")}
        if best is None or ordn > best["ordinal"] or (
                ordn == best["ordinal"] and (cand["date"] or "") > (best["date"] or "")):
            best = cand
    return best


# ----------------------------------------------------------------------------- coupon type
def coupon_type(sec: dict) -> str:
    cd = sec.get("COUPON_DETAILS") or ""
    bt = sec.get("BONDTYPE") or ""
    if "Фиксированный с известными" in cd:
        return "fix"
    if "Фиксированный с неизвестными" in cd:
        return "fix_unknown"
    if any(x in cd for x in ("Ключевая ставка", "RUONIA", "ИПЦ")):
        return "float"
    if "плавающим купоном" in bt:
        return "float"
    if "фиксированным (известным)" in bt:
        return "fix"
    if "фиксированным (неизвестным)" in bt:
        return "fix_unknown"
    if "Дисконтная" in bt:
        return "none"
    if not (sec.get("COUPONVALUE") or 0):
        return "none"
    return "unknown"


COUPON_TYPE_LABEL = {
    "fix": "Фиксированный",
    "fix_unknown": "Фикс. (будущие купоны не объявлены)",
    "float": "Плавающий",
    "none": "Без купона",
    "unknown": "Нет данных",
}


def coupon_kind_from_schedule(secid: str, insecure: bool) -> str:
    """Для бумаг без признака типа купона смотрим график купонов ISS:
    все будущие купоны равны и объявлены -> fix; различаются -> float."""
    try:
        d = iss_json(ISS_COUPONS_URL.format(secid=secid), insecure)
    except Exception:  # noqa: BLE001
        return "unknown"
    cols = d["coupons"]["columns"]
    rows = [dict(zip(cols, r)) for r in d["coupons"]["data"]]
    vals = []
    for r in rows:
        v = r.get("value_rub") or r.get("value") or 0
        try:
            v = float(v)
        except (TypeError, ValueError):
            v = 0.0
        vals.append(v)
    vals = [v for v in vals if v]
    if len(vals) >= 2:
        if max(vals) == min(vals):
            return "fix"
        return "float"
    if len(vals) == 1:
        return "fix"   # остался один купон до конца обращения — он известен
    return "unknown"


# ----------------------------------------------------------------------------- liquidity history
def fetch_history_stats(secid: str, board: str, insecure: bool, frm: str, until: str):
    """Устойчивая ликвидность по ISS history: число сделок и оборот за последние
    ~15 торговых дней (подход М. Шардина: сделки должны идти регулярно, а не
    разовым всплеском; habr.com/ru/articles/893006)."""
    d = iss_json(ISS_HISTORY_URL.format(board=board, secid=secid, frm=frm, until=until), insecure)
    hist = d.get("history") or {}
    cols = hist.get("columns") or []
    rows = hist.get("data") or []
    n = act = 0
    trades_sum = 0
    value_sum = 0.0
    for r in rows:
        m = dict(zip(cols, r))
        t = m.get("NUMTRADES") or 0
        n += 1
        trades_sum += t
        value_sum += (m.get("VALUE") or 0)
        if t > 0:
            act += 1
    if not n:
        return None
    return {
        "hist_days": n,
        "avg_trades_15d": round(trades_sum / n, 1),
        "avg_volume_mln_15d": round(value_sum / n / 1e6, 2),
        "active_days_ratio": round(act / n, 2),
    }


def _median(vals):
    v = sorted(vals)
    n = len(v)
    if not n:
        return None
    return v[n // 2] if n % 2 else (v[n // 2 - 1] + v[n // 2]) / 2


# ----------------------------------------------------------------------------- main
def build_record(sec, md, cached, board="TQCB"):
    isin = sec.get("ISIN") or sec.get("SECID")
    price = first_positive(md.get("LAST"), md.get("WAPRICE"), md.get("MARKETPRICE"),
                           sec.get("PREVPRICE"))
    ytm = first_positive(md.get("YIELD"), md.get("YIELDATWAPRICE"),
                         sec.get("YIELDATPREVWAPRICE"), md.get("CLOSEYIELD"))
    mat = sec.get("MATDATE")
    today = dt.date.today()
    mat_years = None
    if mat:
        try:
            mat_years = round((dt.date.fromisoformat(mat) - today).days / 365.25, 2)
        except ValueError:
            mat = None
    offer = sec.get("OFFERDATE") or sec.get("PUTOPTIONDATE") or sec.get("CALLOPTIONDATE")
    subtype = sec.get("BONDTYPE") or ""
    duration_days = md.get("DURATION") or 0
    issuesize = sec.get("ISSUESIZE") or 0
    face = sec.get("FACEVALUE") or 0
    period = sec.get("COUPONPERIOD") or 0

    ctype = coupon_type(sec)
    if ctype == "unknown" and cached:
        ctype = cached.get("coupon_kind") or "unknown"

    if board == "TQOB":
        # ОФЗ: суверенный кредитный риск — вместо рейтинга выпуска ставим метку ОФЗ
        issue_best = dict(SOVEREIGN_RATING)
        issuer_best = dict(SOVEREIGN_RATING)
    else:
        issue_best = best_rating(cached.get("issue_ratings")) if cached else None
        issuer_best = best_rating(cached.get("issuer_ratings")) if cached else None

    return {
        "secid": sec.get("SECID"),
        "isin": isin,
        "kind": "ofz" if board == "TQOB" else "corp",
        "shortname": sec.get("SHORTNAME"),
        "secname": sec.get("SECNAME"),
        "listlevel": sec.get("LISTLEVEL"),
        "facevalue": face,
        "price": round(price, 3) if price is not None else None,
        "price_prev": round(float(sec["PREVPRICE"]), 3) if sec.get("PREVPRICE") else None,
        "price_change_pct": md.get("LASTCHANGEPRCNT"),
        "accint": round(float(sec["ACCRUEDINT"]), 2) if sec.get("ACCRUEDINT") else 0,
        "coupon_value": sec.get("COUPONVALUE"),
        "coupon_percent": sec.get("COUPONPERCENT"),
        "coupon_period_days": period if period else None,
        "coupon_next": sec.get("NEXTCOUPON"),
        "coupon_type": ctype,
        "coupon_details": cd if (cd := sec.get("COUPON_DETAILS")) else None,
        "maturity": mat,
        "years_to_maturity": mat_years,
        "offer_date": offer,
        "offer_kind": ("put" if "put" in (sec.get("BONDSUBTYPE") or "").lower() else
                       "call" if "call" in (sec.get("BONDSUBTYPE") or "").lower() else None),
        "ytm": round(ytm, 2) if ytm is not None else None,
        "yield_to_offer": md.get("YIELDTOOFFER"),
        "duration_years": round(duration_days / 365.25, 2) if duration_days else None,
        "valtoday_mln": round((md.get("VALTODAY_RUR") or 0) / 1e6, 1),
        "numtrades": md.get("NUMTRADES") or 0,
        "bid": md.get("BID"),
        "offer_price": md.get("OFFER"),
        "issuesize": issuesize,
        "issue_value_bln": round(issuesize * face / 1e9, 2) if issuesize and face else None,
        "spread_pct": (lambda b, o: round((o - b) / ((o + b) / 2) * 100, 2)
                       if b and o and b > 0 and o > 0 and o > b else None)(md.get("BID"), md.get("OFFER")),
        "subordinated": bool(re.search(r"субор|subor", (sec.get("SECNAME") or "") + " " +
                                       (sec.get("SHORTNAME") or ""), re.IGNORECASE)),
        "amortizing": "Амортизируемая" in subtype,
        "bondtype": subtype or None,
        "qualified_only": bool(cached.get("qualified_only")) if cached else None,
        "rating_issue": issue_best,
        "rating_issuer": issuer_best,
        "hist_days": None,
        "avg_trades_15d": None,
        "avg_volume_mln_15d": None,
        "active_days_ratio": None,
        "top": False,
    }


def passes_min_rating(rec, min_ordinal):
    r = rec.get("rating_issue")
    return bool(r and r.get("ordinal") is not None and r["ordinal"] >= min_ordinal)


def load_cache(path):
    if os.path.exists(path):
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        except (json.JSONDecodeError, OSError):
            pass
    return {}


def save_json(path, obj, compact=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        if compact:
            json.dump(obj, f, ensure_ascii=False, separators=(",", ":"))
        else:
            json.dump(obj, f, ensure_ascii=False, indent=1)


def main():
    ap = argparse.ArgumentParser(description="MOEX TQCB bonds -> data/bonds.json")
    ap.add_argument("--rotation", type=int, default=ROTATION_DEFAULT,
                    help="сколько кэшированных рейтингов обновлять за запуск")
    ap.add_argument("--threads", type=int, default=PAGE_THREADS)
    ap.add_argument("--limit", type=int, default=0, help="ограничить число бумаг (для теста)")
    ap.add_argument("--insecure", action="store_true", help="не проверять SSL-сертификаты")
    ap.add_argument("--min-ordinal", type=int, default=MIN_ORDINAL,
                    help="минимальный порог рейтинга в итоговом bonds.json")
    ap.add_argument("--include-unrated", action="store_true",
                    help="включать в bonds.json бумаги без данных о рейтинге (со rating=null)")
    ap.add_argument("--include-floaters", action="store_true",
                    help="не исключать облигации с плавающим купоном из выборки")
    ap.add_argument("--coupon-cap", type=int, default=80,
                    help="сколько бумаг за запуск уточнять по купонному графику ISS")
    ap.add_argument("--skip-history", action="store_true")
    ap.add_argument("--top-trades", type=float, default=3.0,
                    help="пресет «лучшие»: среднее число сделок в день за окно")
    ap.add_argument("--top-volume", type=float, default=5.0,
                    help="пресет «лучшие»: средний оборот в день, млн ₽")
    ap.add_argument("--top-active", type=float, default=0.6,
                    help="пресет «лучшие»: доля дней со сделками в окне")
    ap.add_argument("--top-issue", type=float, default=1.0,
                    help="пресет «лучшие»: минимальный объём выпуска, млрд ₽")
    ap.add_argument("--top-spread", type=float, default=3.0,
                    help="пресет «лучшие»: максимальный спред bid/ask, %% (если есть котировки)")
    ap.add_argument("--top-ytm-gap", type=float, default=5.0,
                    help="пресет «лучшие»: потолок YTM над медианой выборки, пп")
    args = ap.parse_args()

    print("1/5 ISS: загрузка режимов TQCB (корпоративные) и TQOB (ОФЗ) ...", flush=True)
    secs, mds, boards = [], {}, {}
    for board in BOARDS:
        b_secs, b_mds = fetch_board(board, args.insecure)
        b_secs = [s for s in b_secs if s.get("FACEUNIT") == "SUR"]  # только рублёвый номинал
        for s in b_secs:
            boards[s["SECID"]] = board
        secs.extend(b_secs)
        mds.update(b_mds)
        print(f"    {board} ({BOARD_LABEL[board]}): {len(b_secs)} бумаг с рублёвым номиналом", flush=True)
    if args.limit:
        secs = secs[:args.limit]
    secids = [s["SECID"] for s in secs]

    cache_path = os.path.join(DATA_DIR, "ratings_cache.json")
    cache = load_cache(cache_path)
    now_iso = dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    missing = [s for s in secids if s not in cache]
    by_ts = sorted((s for s in secids if s in cache),
                   key=lambda s: cache[s].get("ts") or "")
    rotation = by_ts[:max(0, args.rotation)]
    targets = [s for s in dict.fromkeys(missing + rotation) if boards.get(s) != "TQOB"]
    # ОФЗ — суверенный кредитный риск, рейтинг выпуска не нужен: фиксируем метку в кэше
    n_sovereign = 0
    for s in secids:
        if boards.get(s) == "TQOB" and not (cache.get(s) or {}).get("sovereign"):
            cache[s] = {"ts": now_iso, "sovereign": True, "issue_ratings": [],
                        "issuer_ratings": [], "qualified_only": False}
            n_sovereign += 1
    print(f"2/5 Рейтинги: новых бумаг {len(missing)}, ротация {len(rotation)}, "
          f"запросов к moex.com: {len(targets)} (ОФЗ без запросов: {n_sovereign})", flush=True)

    ok, fail = 0, 0

    def work(secid):
        time.sleep(0.05)
        return secid, fetch_rating_for(secid, args.insecure)

    def work_iss(secid, insecure):
        time.sleep(0.05)
        return coupon_kind_from_schedule(secid, insecure)

    with ThreadPoolExecutor(max_workers=args.threads) as pool:
        futs = {pool.submit(work, s): s for s in targets}
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                secid, parsed = fut.result()
                if parsed.get("coupon_kind") == "unknown":
                    parsed.pop("coupon_kind", None)   # пусть попытается ISS-график купонов
                cache[secid] = {"ts": now_iso, **parsed}
                ok += 1
            except Exception as e:  # noqa: BLE001
                fail += 1
                if fail <= 5:
                    print(f"    !! {futs[fut]}: {e}", flush=True)
            if i % 100 == 0:
                print(f"    {i}/{len(targets)} (ok={ok}, fail={fail})", flush=True)
    print(f"    страницы: ok={ok}, fail={fail}", flush=True)

    # --- тип купона по графику ISS для бумаг, у которых признаков типа нет
    coupon_week = dt.timedelta(days=14)
    refresh_c = []
    for s in secs:
        if coupon_type(s) != "unknown":
            continue
        c = cache.get(s["SECID"]) or {}
        if c.get("coupon_kind") in ("fix", "float", "fix_unknown"):
            continue
        kind_ts = (c.get("coupon_kind_ts") or "")
        if not kind_ts or kind_ts < (dt.datetime.now(dt.timezone.utc) - coupon_week).strftime("%Y-%m-%dT%H:%M:%SZ"):
            refresh_c.append(s["SECID"])
    refresh_c = refresh_c[:max(0, args.coupon_cap)]
    if refresh_c:
        print(f"2b/5 Купонный график (ISS): {len(refresh_c)} бумаг без признака типа ...", flush=True)
        with ThreadPoolExecutor(max_workers=args.threads) as pool:
            futs = {pool.submit(work_iss, s, args.insecure): s for s in refresh_c}
            for fut in as_completed(futs):
                try:
                    kind = fut.result()
                    if kind != "unknown":
                        cache.setdefault(futs[fut], {})
                        cache[futs[fut]]["coupon_kind"] = kind
                        cache[futs[fut]]["coupon_kind_ts"] = now_iso
                except Exception:  # noqa: BLE001
                    pass

    # чистка кэша от бумаг, исчезнувших из режима, старше 60 дней
    stale_cutoff = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
    for s in [s for s in cache if s not in set(secids) and (cache[s].get("ts") or "") < stale_cutoff]:
        del cache[s]
    save_json(cache_path, cache)
    print(f"3/5 Кэш рейтингов сохранён ({len(cache)} записей)", flush=True)

    print("4/5 Формирование records ...", flush=True)
    records = []
    for s in secs:
        rec = build_record(s, mds.get(s["SECID"], {}), cache.get(s["SECID"]),
                           boards.get(s["SECID"], "TQCB"))
        if passes_min_rating(rec, args.min_ordinal):
            records.append(rec)
        elif args.include_unrated and rec["rating_issue"] is None:
            rec = dict(rec, rating_issue=None)
            records.append(rec)
    n_float_raw = sum(1 for r in records if r["coupon_type"] == "float")
    if args.include_floaters:
        print(f"    флоатеры оставлены в выборке (флаг --include-floaters): {n_float_raw}", flush=True)
    else:
        records = [r for r in records if r["coupon_type"] != "float"]
        print(f"    флоатеры исключены из выборки: {n_float_raw} бумаг", flush=True)
    records.sort(key=lambda r: (-(r["ytm"] or 0)))

    # 4b/5 устойчивая ликвидность за ~15 торговых дней (1 запрос на бумагу к ISS history)
    frm = (dt.date.today() - dt.timedelta(days=HISTORY_WINDOW_DAYS)).isoformat()
    until = dt.date.today().isoformat()
    hist = {}
    with ThreadPoolExecutor(max_workers=args.threads) as pool:
        futs = {pool.submit(fetch_history_stats, r["secid"], r["kind"] == "ofz" and "TQOB" or "TQCB",
                            args.insecure, frm, until): r["secid"]
                for r in records}
        for i, fut in enumerate(as_completed(futs), 1):
            try:
                st = fut.result()
                if st:
                    hist[futs[fut]] = st
            except Exception:  # noqa: BLE001
                pass
            if i % 100 == 0:
                print(f"    {i}/{len(records)}", flush=True)
    for r in records:
        r.update(hist.get(r["secid"]) or {})
    print(f"    историю торгов получили по {len(hist)} бумагам", flush=True)

    # 4c/5 пресет «лучшие» — критерии и источники в README и meta.top_criteria
    med = _median([r["ytm"] for r in records if r.get("ytm")]) or 0
    ytm_cap = med + args.top_ytm_gap
    for r in records:
        r["top"] = bool(
            r["coupon_type"] in ("fix", "fix_unknown")
            and (r.get("avg_trades_15d") or 0) >= args.top_trades
            and (r.get("avg_volume_mln_15d") or 0) >= args.top_volume
            and (r.get("active_days_ratio") or 0) >= args.top_active
            and (r.get("issue_value_bln") or 0) >= args.top_issue
            and not r.get("subordinated")
            and (r.get("spread_pct") is None or r.get("spread_pct") <= args.top_spread)
            and r.get("ytm") is not None and 0 < r["ytm"] <= ytm_cap
        )
    n_top = sum(1 for r in records if r["top"])
    print(f"    пресет «лучшие»: {n_top} бумаг (медиана YTM {med:.2f}%, потолок {ytm_cap:.2f}%)", flush=True)

    bonds_doc = {
        "meta": {
            "generated_at": now_iso,
            "board": "TQCB + TQOB",
            "market": ("Мосбиржа, режим Т+: облигации — безадресные; TQCB — корпоративные, "
                       "TQOB — государственные (ОФЗ); рублёвый номинал"),
            "boards": dict(BOARD_LABEL),
            "min_rating": "ruA и выше для корпоративных (национальная шкала; порог ordinal >= %d); ОФЗ — без рейтинга (суверенный риск)" % args.min_ordinal,
            "floaters": {"excluded_from_sample": not args.include_floaters,
                         "count_excluded": n_float_raw},
            "top_criteria": {
                "description": ("Пресет «лучшие»: фиксированный купон (флоатеры исключены из выборки целиком); "
                                "устойчивая "
                                "ликвидность — в среднем ≥%.0f сделки/день и ≥%.1f млн ₽/день за последние "
                                "~15 торговых дней, сделки в ≥%.0f%% дней; объём выпуска ≥%.1f млрд ₽; не "
                                "субординированная; спред bid/ask ≤%.0f%% (если есть котировки); YTM не выше "
                                "медианы выборки +%.0f пп (отсечение аномальных котировок)."
                                % (args.top_trades, args.top_volume, args.top_active * 100,
                                   args.top_issue, args.top_spread, args.top_ytm_gap)),
                "thresholds": {"avg_trades_15d": args.top_trades, "avg_volume_mln_15d": args.top_volume,
                               "active_days_ratio": args.top_active, "issue_value_bln": args.top_issue,
                               "spread_pct": args.top_spread, "ytm_cap_over_median": args.top_ytm_gap,
                               "median_ytm": round(med, 2)},
                "count_top": n_top,
                "based_on": [
                    "https://habr.com/ru/articles/893006/ (М. Шардин, поиск ликвидных облигаций: сделки каждый день, оборот за окно)",
                    "https://smart-lab.ru/blog/1303306.php (чек-лист риска: объём выпуска, оферта/амортизация, красные флаги)",
                    "https://gazprombank.investments/blog/bonds/top-4-strategii-dlya-investitsiy-v-obligatsii (фиксированный купон, предсказуемый срок)",
                    "https://www.alfacapital.ru/analytics/subordy-chto-ehto (субординированные — только для квалов, повышенный риск)",
                ],
            },
            "count": len(records),
            "count_ofz": sum(1 for r in records if r["kind"] == "ofz"),
            "count_corp": sum(1 for r in records if r["kind"] == "corp"),
            "sources": {
                "iss": {b: ISS_BOARD_URL_TMPL.format(board=b) for b in BOARDS},
                "ratings": "https://www.moex.com/ru/bonds/<SECID> (встроенный JSON issueCreditRatingData)",
            },
            "legend": {
                "kind": {"corp": "Корпоративная облигация", "ofz": "Государственная облигация (ОФЗ)"},
                "coupon_type": COUPON_TYPE_LABEL,
                "ytm": "Доходность к погашению (эффективная), % годовых",
                "price": "Цена, %% от номинала",
                "accint": "НКД, руб.",
                "valtoday_mln": "Объём торгов за день, млн руб.",
                "issue_value_bln": "Объём выпуска, млрд руб.",
                "duration_years": "Дюрация Маколея, лет (у бумаг с пут-офертой — до ближайшей оферты, у амортизируемых — с учётом возврата номинала; так считает сама биржа)",
            },
        },
        "bonds": records,
    }
    bonds_path = os.path.join(DATA_DIR, "bonds.json")
    save_json(bonds_path, bonds_doc, compact=True)
    size_kb = os.path.getsize(bonds_path) // 1024
    print(f"    bonds.json: {len(records)} бумаг, {size_kb} КБ", flush=True)

    if not args.skip_history:
        today = dt.date.today().isoformat()
        save_json(os.path.join(HIST_DIR, f"bonds-{today}.json"), bonds_doc, compact=True)
        try:
            old = sorted(os.listdir(HIST_DIR))
            for fn in old[:-HISTORY_DAYS]:
                if fn.startswith("bonds-") and fn < f"bonds-{(dt.date.today() - dt.timedelta(days=HISTORY_DAYS)).isoformat()}":
                    os.remove(os.path.join(HIST_DIR, fn))
        except OSError:
            pass
        print(f"    history: {today}.json, всего файлов: {len(os.listdir(HIST_DIR))}", flush=True)

    n_ofz = sum(1 for r in records if r["kind"] == "ofz")
    n_fix = sum(1 for r in records if r["coupon_type"].startswith("fix"))
    n_qual = sum(1 for r in records if r["qualified_only"])
    n_offer = sum(1 for r in records if r["offer_date"])
    print(f"5/5 Готово. всего: {len(records)} (корп: {len(records) - n_ofz}, ОФЗ: {n_ofz}), "
          f"«лучших»: {n_top}, флоатеров исключено: {n_float_raw}, "
          f"с офертой: {n_offer}, только для квалов: {n_qual}", flush=True)


if __name__ == "__main__":
    sys.exit(main())
