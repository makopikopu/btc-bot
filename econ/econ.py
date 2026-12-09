"""経済指標の記録（からっかぜ 情報部の道具）

ボット（bot.py）・安全管理部（safety.py）・取引所の窓口（exchange.py）からは独立している。
それらを読み込まないし、それらからも読み込まれない。ボットの監査記録は「読むだけ」。
ここが止まっても失敗しても、ボットの売買と安全管理部には何も届かない（別のワークフロー・別のブランチ）。

仕事
  1. 予定     公式の発表元から、重要な経済指標の日時を集める（無料・登録なし）
               FOMC: 米連邦準備制度（FRB）の会合の予定ページ
               CPI・雇用統計・PPI・JOLTS: 米労働統計局は自動の読み込みを断るので読まない（情報部の検索で記録）
               GDP・PCE: 米経済分析局（BEA）の発表予定（ics）
               新規失業保険申請件数・ISM: 決まった曜日・営業日のきまりから計算
               日銀の金融政策決定会合: 日本銀行の会合の予定ページ
  2. 値動き   重要度「高」の発表の前後のBTCの値動きを、HyperLiquid の公開価格（1分足、読むだけ）から計算する
               発表前30分、発表後5分・15分・30分・1時間・2時間の変化と、前後の最高値・最安値・最大の値幅
  3. 取引     ボットの監査記録（読むだけ）から、発表の前後2時間に建てた・決済した取引を拾う
  4. 予定表   毎朝の要約メールに載せる、今日・明日の重要な発表の一覧を作る

予想と結果の数字は、ここでは扱わない（本社ページの情報部が、出典つきで調べて載せる）。
米労働統計局は自動の読み込みを断る（403）ので、CPI・雇用統計・PPI・JOLTS の予定は、
情報部が公式の発表予定を検索して出典つきで記録する（下の「情報部の道具」。econ.json は本社ページの元データ）。

使い方（GitHub）
  python econ/econ.py update   --data 置き場 [--botlog ボットの監査記録]
  python econ/econ.py upcoming --data 置き場        今日・明日の一覧（メール用。取得失敗も書く）
使い方（情報部の巡回）
  python econ.py pull    --data 置き場                         econ-data ブランチの記録を取ってくる
  python econ.py merge   --data 置き場 --old 前のecon.json --out econ.json
  python econ.py add-bls --file econ.json --name CPI|雇用統計|PPI|JOLTS --date YYYY-MM-DD --src-name 名前 --src-url URL
  python econ.py forecast-update --file econ.json --id 発表のid --value 予想 --src-name 名前 --src-url URL
                                                              発表前の最新の予想を履歴に足す（最初の予想は残る）
  python econ.py check   --before merge直後のecon.json --after 書き足したecon.json
  python econ.py react   --file econ.json                     検索で記録した発表の値動き（失敗は次の巡回でやり直す）
"""
import json
import os
import re
import sys
import time
import urllib.request
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
JST = ZoneInfo("Asia/Tokyo")
UTC = timezone.utc
UA = "Mozilla/5.0 (compatible; karakkaze-econ/1.0; personal research)"
HL_INFO = "https://api.hyperliquid.xyz/info"   # 公開の価格だけを読む（口座・鍵は使わない。注文もしない）
WD = "月火水木金土日"

KEEP_PAST_DAYS = 45
KEEP_AHEAD_DAYS = 60
REACT_DAYS = 3           # HyperLiquid の1分足は数日分（約5000本）しか取れない。それより古い発表は5分足で計算する
RETRY_DAYS = 17          # 値動きが取れなかった発表は、この日数まで毎回やり直す（5分足は約17日分）
NEAR_TRADE_MIN = 120     # 発表の前後この分の取引を拾う
STEPS = (5, 15, 30, 60, 120)


# ================= 取ってくる =================
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def hl_candles(start_ms, end_ms, interval="1m", coin="BTC"):
    body = json.dumps({"type": "candleSnapshot", "req": {"coin": coin, "interval": interval,
                                                         "startTime": start_ms, "endTime": end_ms}}).encode()
    req = urllib.request.Request(HL_INFO, data=body, headers={"Content-Type": "application/json", "User-Agent": UA})
    with urllib.request.urlopen(req, timeout=30) as r:
        rows = json.loads(r.read())
    return sorted(({"t": int(c["t"]), "o": float(c["o"]), "h": float(c["h"]), "l": float(c["l"]),
                    "c": float(c["c"])} for c in rows), key=lambda x: x["t"])


def ev(at, name, importance, source, approx=False, country="米国"):
    """発表1件。at は時刻つきの datetime"""
    at_utc = at.astimezone(UTC)
    j = at.astimezone(JST)
    return {"id": f"{source}:{name}:{at_utc:%Y%m%dT%H%M}", "at": j.isoformat(timespec="minutes"),
            "at_ms": int(at_utc.timestamp() * 1000), "name": name, "country": country,
            "importance": importance, "source": source, "time_approx": approx}


# ================= 1. 予定 =================
MONTHS = {m: i + 1 for i, m in enumerate(["January", "February", "March", "April", "May", "June", "July",
                                          "August", "September", "October", "November", "December"])}
MONTHS.update({m[:3]: i for m, i in list(MONTHS.items())})


def parse_fomc(html):
    """FRB の会合予定のページ。会合の最終日の14:00（米東部）に声明、14:30から議長の会見。議事録は14:00"""
    out = []
    parts = re.split(r"(\d{4}) FOMC Meetings", html)
    for i in range(1, len(parts) - 1, 2):
        year = int(parts[i])
        body = parts[i + 1]
        rows = re.findall(r'fomc-meeting__month[^>]*>\s*(?:<strong>)?\s*([A-Za-z/]+)\s*(?:</strong>)?\s*</div>\s*'
                          r'<div[^>]*fomc-meeting__date[^>]*>\s*([^<]+)</div>(.*?)(?=fomc-meeting__month|$)',
                          body, re.S)
        for mon, days, rest in rows:
            text = days.strip()
            if re.search(r"notation|unscheduled|cancel", text + rest[:300], re.I):
                continue
            m = re.match(r"(\d{1,2})(?:\s*-\s*(\d{1,2}))?", text)
            if not m:
                continue
            last_day = int(m.group(2) or m.group(1))
            mons = mon.split("/")
            month = MONTHS.get(mons[-1] if m.group(2) else mons[0])
            if not month:
                continue
            if m.group(2) and len(mons) == 1 and int(m.group(2)) < int(m.group(1)):
                continue   # 形がおかしい
            sep = "*" in text
            day = datetime(year, month, last_day, 14, 0, tzinfo=ET)
            out.append(ev(day, "FOMC 政策金利・声明" + ("（経済見通しあり）" if sep else ""), "高", "fomc"))
            out.append(ev(day + timedelta(minutes=30), "FOMC 議長の会見", "高", "fomc"))
            mm = re.search(r"Released\s+([A-Za-z]+)\s+(\d{1,2}),\s*(\d{4})", rest[:600])
            if mm and MONTHS.get(mm.group(1)):
                d = datetime(int(mm.group(3)), MONTHS[mm.group(1)], int(mm.group(2)), 14, 0, tzinfo=ET)
                out.append(ev(d, "FOMC 議事録", "中", "fomc"))
    return out


def _ics_events(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\n[ \t]", "", text)   # 折り返しを戻す
    for block in re.findall(r"BEGIN:VEVENT(.*?)END:VEVENT", text, re.S):
        summ = re.search(r"^SUMMARY[^:]*:(.*)$", block, re.M)
        start = re.search(r"^DTSTART([^:]*):(\d{8}(?:T\d{4,6}Z?)?)$", block, re.M)
        if not summ or not start:
            continue
        params, v = start.group(1), start.group(2)
        if "T" not in v:
            continue     # 時刻の無い予定は使わない
        hhmm = v[9:13]
        base = datetime(int(v[:4]), int(v[4:6]), int(v[6:8]), int(hhmm[:2]), int(hhmm[2:]))
        if v.endswith("Z"):
            at = base.replace(tzinfo=UTC)
        else:
            tz = re.search(r"TZID=([^;:]+)", params)
            name = tz.group(1) if tz else "America/New_York"
            at = base.replace(tzinfo=ET if "Eastern" in name or "New_York" in name else ZoneInfo(name))
        yield summ.group(1).replace("\\,", ",").strip(), at


BLS_MAP = (("Consumer Price Index", "CPI（消費者物価指数）", "高"),
           ("Employment Situation", "雇用統計", "高"),
           ("Producer Price Index", "PPI（生産者物価指数）", "中"),
           ("Job Openings and Labor Turnover", "JOLTS（求人件数）", "中"))
BEA_MAP = (("Personal Income and Outlays", "PCE（個人消費支出・物価）", "高"),
           ("GDP", "GDP", "高"))


def parse_ics(text, mapping, source):
    out = []
    for summ, at in _ics_events(text):
        for key, name, imp in mapping:
            if summ.startswith(key) or (key == "GDP" and re.match(r"(Gross Domestic Product|GDP)\b", summ)):
                out.append(ev(at, name, imp, source))
                break
    return out


def us_holidays(year):
    def nth(month, wd, n):
        d = date(year, month, 1)
        d += timedelta(days=(wd - d.weekday()) % 7)
        return d + timedelta(weeks=n - 1)

    def last(month, wd):
        d = date(year, month + 1, 1) - timedelta(days=1) if month < 12 else date(year, 12, 31)
        return d - timedelta(days=(d.weekday() - wd) % 7)

    def observed(d):
        return d - timedelta(days=1) if d.weekday() == 5 else d + timedelta(days=1) if d.weekday() == 6 else d
    return {observed(date(year, 1, 1)), nth(1, 0, 3), nth(2, 0, 3), last(5, 0), observed(date(year, 6, 19)),
            observed(date(year, 7, 4)), nth(9, 0, 1), nth(10, 0, 2), observed(date(year, 11, 11)),
            nth(11, 3, 4), observed(date(year, 12, 25))}


def business_days(year, month):
    hol = us_holidays(year)
    d = date(year, month, 1)
    while d.month == month:
        if d.weekday() < 5 and d not in hol:
            yield d
        d += timedelta(days=1)


def rule_events(start, end):
    """決まった曜日・営業日の発表（start〜end の日付の範囲）"""
    out = []
    d = start
    while d <= end:
        if d.weekday() == 3:   # 木曜の8:30。祝日なら前の日（水曜）
            day = d - timedelta(days=1) if d in us_holidays(d.year) else d
            out.append(ev(datetime(day.year, day.month, day.day, 8, 30, tzinfo=ET), "新規失業保険申請件数", "中", "rule"))
        d += timedelta(days=1)
    m = date(start.year, start.month, 1)
    while m <= end:
        bd = list(business_days(m.year, m.month))
        for idx, name in ((0, "ISM 製造業景況指数"), (2, "ISM 非製造業（サービス業）景況指数")):
            if len(bd) > idx and start <= bd[idx] <= end:
                b = bd[idx]
                out.append(ev(datetime(b.year, b.month, b.day, 10, 0, tzinfo=ET), name, "中", "rule"))
        m = date(m.year + (m.month == 12), m.month % 12 + 1, 1)
    return out


def parse_boj(html):
    """日本銀行の会合予定のページ。年ごとの見出し（id="p2026"）の下の表に「1月22日（木）・23日（金）」の形で並ぶ。
    結果の発表は会合の最終日の昼ごろ（時刻は決まっていない）"""
    out = []
    html = html.translate(str.maketrans("０１２３４５６７８９", "0123456789"))
    parts = re.split(r'<h2[^>]*id="p(\d{4})"[^>]*>', html)
    for k in range(1, len(parts) - 1, 2):
        year = int(parts[k])
        text = re.sub(r"\s+", "", re.sub(r"<[^>]+>", " ", parts[k + 1]))
        seen = set()
        for m in re.finditer(r"(\d{1,2})月(\d{1,2})日[（(].[）)][・、～〜\-]+(?:(\d{1,2})月)?(\d{1,2})日[（(].[）)]", text):
            mo, d1, mo2, d2 = int(m.group(1)), int(m.group(2)), m.group(3), int(m.group(4))
            mo_last = int(mo2) if mo2 else (mo % 12 + 1 if d2 < d1 else mo)
            y_last = year + 1 if mo_last < mo else year
            try:
                at = datetime(y_last, mo_last, d2, 12, 0, tzinfo=JST)
            except ValueError:
                continue
            if at in seen:
                continue
            seen.add(at)
            out.append(ev(at, "日銀 金融政策決定会合の結果", "高", "boj", approx=True, country="日本"))
    return out


SOURCES = {
    "fomc": ("https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm", parse_fomc),
    "bea": ("https://apps.bea.gov/API/signup/release_dates.ics", lambda t: parse_ics(t, BEA_MAP, "bea")),
    "boj": ("https://www.boj.or.jp/mopo/mpmsche_minu/index.htm", parse_boj),
}
BEA_ALT = ("https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics",)
# 米労働統計局（https://www.bls.gov/schedule/news_release/bls.ics）は自動の読み込みを 403 で断り続けたので、
# 2026-12-10 に社長の判断で定期的な読み込みをやめた。CPI・雇用統計・PPI・JOLTS は情報部の検索（add-bls）で記録する。
BLS_STOPPED = {"ok": False, "stopped": True,
               "error": "自動の読み込みは停止中（米労働統計局が 403 で断り続けたため。2026-12-10 に停止）"}


def _excerpt(text, n=700):
    """読めなかったページの形を後で確かめるための、短い抜き出し（公開のページなので秘密は無い）"""
    for key in ("BEGIN:VEVENT", "2026年", "2027年", "2026", "<body"):
        i = text.find(key)
        if i >= 0:
            break
    else:
        i = 0
    return re.sub(r"\s+", " ", text[max(0, i - 100):i + n])


def collect(old_events, now, fetch=http_get):
    """予定を集め直す。取れなかった発表元は、前の予定をそのまま残す。(予定, 発表元ごとの結果)"""
    lo, hi = now - timedelta(days=KEEP_PAST_DAYS), now + timedelta(days=KEEP_AHEAD_DAYS)
    status, fresh = {}, {}
    for key, (url, parse) in SOURCES.items():
        urls = (url,) + (BEA_ALT if key == "bea" else ())
        err = None
        for u in urls:
            try:
                text = fetch(u)
                got = parse(text)
                if not got:
                    raise ValueError("予定が1件も読めない（ページの形が変わった可能性）。読めた中身の一部: " + _excerpt(text))
                fresh[key] = got
                err = None
                break
            except Exception as e:
                err = f"{type(e).__name__}: {e}"[:1000]
        status[key] = {"ok": err is None, "error": err, "at": now.astimezone(JST).isoformat(timespec="minutes")}
    status["bls"] = dict(BLS_STOPPED, at=now.astimezone(JST).isoformat(timespec="minutes"))
    fresh["rule"] = rule_events(lo.astimezone(ET).date(), hi.astimezone(ET).date())
    status["rule"] = {"ok": True, "error": None, "at": now.astimezone(JST).isoformat(timespec="minutes")}
    events = {}
    for e in old_events:
        if e["source"] not in fresh:
            events[e["id"]] = e      # 取れなかった発表元は前のまま
    for got in fresh.values():
        for e in got:
            events[e["id"]] = e
    mark_moves(old_events, events, now)
    lo_ms, hi_ms = int(lo.timestamp() * 1000), int(hi.timestamp() * 1000)
    keep = sorted((e for e in events.values() if lo_ms <= e["at_ms"] <= hi_ms), key=lambda e: (e["at_ms"], e["name"]))
    return keep, status


def mark_moves(old_events, events, now):
    """発表の日時が変わったら、新しい予定に前の日時（moved_from）を付ける。前に付いた印は残す"""
    old_by_id = {e["id"]: e for e in old_events}
    now_ms = int(now.timestamp() * 1000)
    gone = [e for e in old_events if e["id"] not in events and e["at_ms"] > now_ms - 86_400_000]
    for e in events.values():
        if e["id"] in old_by_id:
            if old_by_id[e["id"]].get("moved_from") and not e.get("moved_from"):
                e["moved_from"] = old_by_id[e["id"]]["moved_from"]
            continue
        if not old_events:
            continue
        cand = [g for g in gone if g["source"] == e["source"] and g["name"] == e["name"]
                and abs(g["at_ms"] - e["at_ms"]) < 45 * 86_400_000]
        if cand:
            g = min(cand, key=lambda g: abs(g["at_ms"] - e["at_ms"]))
            e["moved_from"] = g["at"]
            gone.remove(g)


# ================= 2. 値動き =================
def reaction(candles, at_ms, step_min=1):
    """足（時刻の古い順。1分足か5分足）から、発表の前後の値動きを計算する。足りなければ None"""
    by_t = {c["t"]: c for c in candles}
    m, step = 60_000, step_min * 60_000
    t0 = at_ms - at_ms % step
    pre, start = by_t.get(t0 - 30 * m), by_t.get(t0)
    if not pre or not start:
        return None
    p_pre, p0 = pre["o"], start["o"]
    out = {"price_before30": p_pre, "price_at": p0, "pre30_pct": round((p0 / p_pre - 1) * 100, 3),
           "interval": f"{step_min}m", "base_price": p0, "base_candle_t": t0,
           "base_desc": f"発表の時刻を含む{step_min}分足の始値（HyperLiquid BTC 先物）。発表前30分は、その30分前の足の始値と比べる",
           "price_source": "HyperLiquid BTC perp candleSnapshot"}
    for k in STEPS:
        c = by_t.get(t0 + k * m - step)
        out[f"after{k}_pct"] = round((c["c"] / p0 - 1) * 100, 3) if c else None
    win = [c for c in candles if t0 - 30 * m <= c["t"] < t0 + 120 * m]
    post = [c for c in candles if t0 <= c["t"] < t0 + 120 * m]
    need = 150 // step_min
    out["candles"] = len(win)
    out["complete"] = len(win) >= need * 0.95 and all(out[f"after{k}_pct"] is not None for k in STEPS)
    if post:
        hi, lo = max(c["h"] for c in win), min(c["l"] for c in win)
        out.update(high=hi, low=lo, range_pct=round((hi - lo) / p0 * 100, 3),
                   max_up_pct=round((max(c["h"] for c in post) / p0 - 1) * 100, 3),
                   max_down_pct=round((min(c["l"] for c in post) / p0 - 1) * 100, 3))
    return out


def update_reactions(events, reactions, now_ms, candles_fn=hl_candles):
    """重要度「高」の発表で、2時間たったものの値動きを計算する（同じ時刻の発表はまとめて1回）。
    取れなかったとき・途中までのときは、失敗の印を残して次の回にやり直す（RETRY_DAYS まで。3日を過ぎたら5分足）"""
    errors = []
    for e in events:
        if e["importance"] != "高" or e.get("time_approx"):
            continue
        at, rid = e["at_ms"], e["id"]
        cur = reactions.get(rid) or {}
        if cur.get("complete") or cur.get("gave_up"):
            continue
        if now_ms < at + 125 * 60_000:
            continue
        if now_ms > at + RETRY_DAYS * 86_400_000:
            if cur:
                reactions[rid] = dict(cur, gave_up=True)
            continue
        same = next((r for r in reactions.values() if r.get("at_ms") == at and r.get("complete")), None)
        if same:
            reactions[rid] = dict(same, event=e["name"])
            continue
        step = 1 if now_ms <= at + REACT_DAYS * 86_400_000 else 5
        base = {"at_ms": at, "at": e["at"], "event": e["name"], "attempts": cur.get("attempts", 0) + 1,
                "last_try": datetime.fromtimestamp(now_ms / 1000, JST).isoformat(timespec="minutes")}
        try:
            r = reaction(candles_fn(at - 35 * 60_000, at + 125 * 60_000, f"{step}m"), at, step)
        except Exception as ex:
            msg = f"{type(ex).__name__}: {ex}"[:200]
            errors.append(f"{e['name']}: {msg}")
            reactions[rid] = dict(cur, **base, complete=False, last_error=msg)
            continue
        if r:
            reactions[rid] = dict(r, **base, last_error=None if r["complete"] else "足が足りない（次の回にやり直す）")
        else:
            reactions[rid] = dict(cur, **base, complete=False, last_error="発表の時刻の足が無い（次の回にやり直す）")
    return errors


# ================= 3. 取引 =================
TRADE_HEADS = ("建てた:", "決済:", "決済の約定", "損切りを動かしました", "全部決済")


def near_trades(events, botlog_lines):
    """発表の前後2時間に、ボットが建てた・決済した記録（読むだけ）"""
    recs = []
    for line in botlog_lines:
        try:
            r = json.loads(line)
            t = datetime.fromisoformat(r["t"])
        except (ValueError, KeyError, TypeError):
            continue
        if r.get("msg", "").startswith(TRADE_HEADS):
            recs.append((int(t.timestamp() * 1000), r))
    out = []
    for e in events:
        if e["importance"] != "高":
            continue
        span = NEAR_TRADE_MIN * 60_000 * (2 if e.get("time_approx") else 1)
        hits = [{"t": r["t"], "min_from_event": round((ms - e["at_ms"]) / 60_000), "msg": r["msg"],
                 **({"fill": r["fill"]} if r.get("fill") else {}), **({"pnl": r["pnl"]} if "pnl" in r else {})}
                for ms, r in recs if abs(ms - e["at_ms"]) <= span]
        if hits:
            out.append({"event_id": e["id"], "event": e["name"], "at": e["at"], "records": hits})
    return out


# ================= 4. 予定表 =================
SOURCE_LABEL = {"fomc": "FRB（FOMC）", "bls": "米労働統計局（CPI・雇用統計・PPI・JOLTS）",
                "bea": "米経済分析局（GDP・PCE）", "boj": "日本銀行（金融政策決定会合）"}


def failure_lines(status):
    """取れなかった発表元。予定が無いと思われないように、はっきり書く"""
    out = []
    for k, v in (status or {}).items():
        if isinstance(v, dict) and v.get("ok") is False:
            if v.get("stopped"):
                out.append(f"- {SOURCE_LABEL.get(k, k)}：公式の予定の自動取得は停止中（断られるため）。ここには載りません。"
                           "予定が無いという意味ではありません（本社ページの経済指標の窓で、情報部が公式の予定を検索して出典つきで載せます）")
                continue
            extra = "本社ページの経済指標の窓で、情報部が公式の予定を検索して出典つきで載せます" if k == "bls" else "前に読めた予定のまま表示しています"
            out.append(f"- 取得失敗：{SOURCE_LABEL.get(k, k)} の予定を読めませんでした。予定が無いという意味ではありません（{extra}）")
    return out


def upcoming_lines(events, now):
    """今日・明日（日本時間）の重要な発表を1行ずつ"""
    today = now.astimezone(JST).date()
    rows = []
    for e in events:
        j = datetime.fromisoformat(e["at"]).astimezone(JST)
        if j.date() not in (today, today + timedelta(days=1)):
            continue
        when = "今日" if j.date() == today else "明日"
        hm = "昼ごろ" if e.get("time_approx") else f"{j:%H:%M}"
        moved = ""
        if e.get("moved_from"):
            mj = datetime.fromisoformat(e["moved_from"]).astimezone(JST)
            moved = f"【日時変更：前は {mj:%m/%d %H:%M}】"
        rows.append(f"- {when} {j:%m/%d}（{WD[j.weekday()]}）{hm} {e['country']} {e['name']}（{e['importance']}）{moved}")
    return rows


# ================= 情報部の道具（本社ページの econ.json） =================
RAW = "https://raw.githubusercontent.com/makopikopu/btc-bot/econ-data/"
DATA_FILES = ("events.json", "reactions.json", "trades_near_events.json", "status.json")
BLS_NAMES = {   # 検索で記録してよい米労働統計局の発表と、決まった時刻（米東部）
    "CPI": ("CPI（消費者物価指数）", "高", 8, 30),
    "雇用統計": ("雇用統計", "高", 8, 30),
    "PPI": ("PPI（生産者物価指数）", "中", 8, 30),
    "JOLTS": ("JOLTS（求人件数）", "中", 10, 0),
}
SEARCH_SRC = "search_bls"
FILLABLE = ("prev", "forecast", "actual", "unit", "sources", "note")
KEPT = ("forecast_at", "forecast_history")       # 道具と check が書く（手では書かない）
FIXED = ("at", "at_ms", "name", "importance", "source", "country", "time_approx", "moved_from", "reaction", "trades")


def pull(data_dir, fetch=http_get):
    os.makedirs(data_dir, exist_ok=True)
    for n in DATA_FILES:
        text = fetch(RAW + n)
        json.loads(text)
        with open(os.path.join(data_dir, n), "w", encoding="utf-8") as f:
            f.write(text)


def merge(data_dir, old, now):
    """GitHub の記録と、前の econ.json（予想・結果・検索で記録した予定）を合わせる"""
    p = lambda n: os.path.join(data_dir, n)
    ev = load(p("events.json"), {})
    rx = load(p("reactions.json"), {}).get("reactions", {})
    tr = load(p("trades_near_events.json"), {}).get("items", [])
    st = load(p("status.json"), {}).get("sources", {})
    old_events = (old or {}).get("events", [])
    old_by_id = {e["id"]: e for e in old_events}
    old_by_key = {(e.get("source"), e["name"], e["at"]): e for e in old_events}
    lo = int((now - timedelta(days=14)).timestamp() * 1000)
    hi = int((now + timedelta(days=KEEP_AHEAD_DAYS)).timestamp() * 1000)
    tmap = {it["event_id"]: [f'{r["msg"][:40]}（発表の{r["min_from_event"]:+d}分）' for r in it["records"]] for it in tr}
    out = []
    for e in ev.get("events", []):
        if not lo <= e["at_ms"] <= hi:
            continue
        o = old_by_id.get(e["id"]) or (old_by_key.get((e["source"], e["name"], e["moved_from"])) if e.get("moved_from") else None) or {}
        x = dict(e)
        for k in FILLABLE + KEPT:
            if o.get(k) is not None:
                x[k] = o[k]
        if e["id"] in rx:
            x["reaction"] = {k: v for k, v in rx[e["id"]].items() if k not in ("event", "at", "at_ms")}
        if e["id"] in tmap:
            x["trades"] = tmap[e["id"]]
        out.append(x)
    for e in old_events:     # 検索で記録した予定（GitHub には無い）はそのまま引き継ぐ
        if e.get("source") == SEARCH_SRC and e["at_ms"] >= lo:
            out.append(e)
    out.sort(key=lambda e: (e["at_ms"], e["name"]))
    status = dict(st)
    if status.get("bls", {}).get("ok") is False:
        n = sum(1 for e in out if e.get("source") == SEARCH_SRC and e["at_ms"] >= int(now.timestamp() * 1000))
        status["bls"] = dict(status["bls"], fallback="情報部の検索（公式の発表予定、出典つき）", fallback_upcoming=n)
    return {"updated": now.astimezone(JST).isoformat(timespec="minutes"), "schedule_updated": ev.get("updated"),
            "status": status, "events": out}


def add_bls(doc, key, day, src_name, src_url, now, time_hm=None):
    """検索で確かめた米労働統計局の発表を1件記録する。同じ指標で日時が違う予定があれば、日時変更として置き換える"""
    if key not in BLS_NAMES:
        raise ValueError(f"記録できるのは {', '.join(BLS_NAMES)} だけ")
    if not re.match(r"^https://([a-z0-9-]+\.)*bls\.gov/", src_url or ""):
        raise ValueError("出典は米労働統計局（bls.gov）の公式のページにする")
    name, imp, hh, mm = BLS_NAMES[key]
    if time_hm:
        hh, mm = map(int, time_hm.split(":"))
    y, mo, d = map(int, day.split("-"))
    at = datetime(y, mo, d, hh, mm, tzinfo=ET)
    e = ev(at, name, imp, SEARCH_SRC)
    e["sources_schedule"] = [{"name": src_name, "url": src_url}]
    e["recorded_at"] = now.astimezone(JST).isoformat(timespec="minutes")
    evs = doc.setdefault("events", [])
    same = next((x for x in evs if x["id"] == e["id"]), None)
    if same:
        same["sources_schedule"] = e["sources_schedule"]
        return "同じ予定がもうあります（出典だけ更新）"
    now_ms = int(now.timestamp() * 1000)
    near = [x for x in evs if x.get("source") == SEARCH_SRC and x["name"] == name and x["at_ms"] > now_ms
            and abs(x["at_ms"] - e["at_ms"]) < 20 * 86_400_000]
    msg = "記録しました"
    if near:
        g = min(near, key=lambda x: abs(x["at_ms"] - e["at_ms"]))
        evs.remove(g)
        e["moved_from"] = g["at"]
        for k in FILLABLE + KEPT:
            if g.get(k) is not None and k != "sources":
                e[k] = g[k]
        msg = f"日時変更として置き換えました（前は {g['at']}）"
    evs.append(e)
    evs.sort(key=lambda x: (x["at_ms"], x["name"]))
    return msg


def forecast_update(doc, event_id, value, now, src_name=None, src_url=None):
    """発表前の最新の予想を、取得した時刻つきで履歴に足す。最初の予想（forecast）は変えない。発表後は断る"""
    e = next((x for x in doc.get("events", []) if x["id"] == event_id), None)
    if e is None:
        raise ValueError(f"{event_id} という発表はありません")
    if int(now.timestamp() * 1000) >= e["at_ms"]:
        raise ValueError("発表の後なので、予想は変えられません")
    if src_url and not src_url.startswith("https://"):
        raise ValueError("出典は https のURL")
    hist = e.setdefault("forecast_history", [])
    if not hist and e.get("forecast") is not None:    # 履歴を作る前に記録した最初の予想を、先頭に入れる
        hist.append({"value": e["forecast"], "at": e.get("forecast_at"), "sources": e.get("sources") or [], "first": True})
    if hist and hist[-1]["value"] == value:
        return "前回と同じ予想なので、足しませんでした"
    stamp = now.astimezone(JST).isoformat(timespec="minutes")
    hist.append({"value": str(value), "at": stamp, "sources": [{"name": src_name, "url": src_url}] if src_url else []})
    if e.get("forecast") is None:
        e["forecast"] = str(value)
        e["forecast_at"] = stamp
        return "最初の予想として記録しました"
    return "最新の予想として履歴に足しました（最初の予想はそのまま）"


def check(before, after, now):
    """情報部が書き足した econ.json を確かめる。(直したもの, 問題の一覧)
    - GitHub が作った予定・値動き・取引は変えない。予定を消さない
    - 予想は発表の前にだけ書ける。一度書いた予想は変えない（発表後に上書きしない）
    - 結果は発表の後にだけ書ける。数字は文字列。出典は https のURL"""
    probs = []
    now_ms = int(now.timestamp() * 1000)
    b_by = {e["id"]: e for e in before.get("events", [])}
    a_by = {e["id"]: e for e in after.get("events", [])}
    moved = {(e["name"], e.get("moved_from")) for e in a_by.values() if e.get("source") == SEARCH_SRC}
    for i, b in b_by.items():
        if i not in a_by and not (b.get("source") == SEARCH_SRC and (b["name"], b["at"]) in moved):
            probs.append(f"{i}: 予定が消えている")
    for i, a in a_by.items():
        b = b_by.get(i)
        if b is None:
            if a.get("source") != SEARCH_SRC:
                probs.append(f"{i}: GitHub の記録に無い予定は、add-bls でだけ足せる")
                continue
            names = {v[0] for v in BLS_NAMES.values()}
            sched = a.get("sources_schedule") or []
            if a["name"] not in names or not any(re.match(r"^https://([a-z0-9-]+\.)*bls\.gov/", str(x.get("url", ""))) for x in sched):
                probs.append(f"{i}: 検索で足す予定は add-bls で、米労働統計局の公式ページを出典にする")
            b = {k: v for k, v in a.items() if k not in FILLABLE + KEPT}
            if a.get("moved_from"):    # 日時変更で引き継いだ予想は、前の予定の値として扱う
                prev = next((x for x in b_by.values() if x["name"] == a["name"] and x["at"] == a["moved_from"]), None)
                if prev:
                    b.update({k: prev.get(k) for k in FILLABLE + KEPT})
        for k in FIXED:
            if k in ("reaction",) and a.get("source") == SEARCH_SRC:
                continue
            if a.get(k) != b.get(k):
                probs.append(f"{i}: {k} は変えられない")
        extra = set(a) - set(b) - set(FILLABLE) - set(KEPT) - {"sources_schedule", "recorded_at", "reaction"}
        if extra:
            probs.append(f"{i}: 知らない項目 {sorted(extra)}")
        for k in ("prev", "forecast", "actual", "unit", "note"):
            v = a.get(k)
            if v is not None and not isinstance(v, str):
                probs.append(f"{i}: {k} は文字列にする")
        if b.get("forecast") is not None and a.get("forecast") != b.get("forecast"):
            probs.append(f"{i}: 予想は一度書いたら変えない（発表前の値を残す）")
        if a.get("forecast_at") != b.get("forecast_at") and not (b.get("forecast") is None and a.get("forecast") is not None):
            probs.append(f"{i}: 最初の予想の記録時刻は変えない")
        if b.get("forecast") is None and a.get("forecast") is not None:
            if now_ms >= a["at_ms"]:
                probs.append(f"{i}: 発表の後に予想を書いている（発表前の値だけを残す。分からなければ空のまま）")
            else:
                stamp = now.astimezone(JST).isoformat(timespec="minutes")
                a["forecast_at"] = stamp
                if not a.get("forecast_history"):
                    a["forecast_history"] = [{"value": a["forecast"], "at": stamp, "sources": a.get("sources") or []}]
        hb, ha = b.get("forecast_history") or [], a.get("forecast_history") or []
        if ha[:len(hb)] != hb:
            probs.append(f"{i}: 予想の履歴は足すだけ（前の記録は変えない・消さない）")
        for n, h in enumerate(ha[len(hb):], start=len(hb)):
            if n == 0 and isinstance(h, dict) and h.get("first") and h.get("value") == b.get("forecast") and h.get("at") == b.get("forecast_at"):
                continue     # 最初の予想を履歴の先頭に写しただけ
            if not (isinstance(h, dict) and isinstance(h.get("value"), str) and h.get("at")):
                probs.append(f"{i}: 予想の履歴は forecast-update で足す")
                continue
            t = datetime.fromisoformat(h["at"])
            if t.timestamp() * 1000 >= a["at_ms"] or now_ms >= a["at_ms"]:
                probs.append(f"{i}: 発表の後に予想の履歴を足している（発表後の変更は禁止）")
            elif abs(t.timestamp() - now.timestamp()) > 6 * 3600:
                probs.append(f"{i}: 予想の履歴の時刻が今と合わない（forecast-update で足す）")
        if b.get("actual") is None and a.get("actual") is not None and now_ms < a["at_ms"]:
            probs.append(f"{i}: 発表の前に結果を書いている")
        for s in a.get("sources") or []:
            if not (isinstance(s, dict) and str(s.get("url", "")).startswith("https://") and s.get("name")):
                probs.append(f"{i}: 出典は名前と https のURL")
    return after, probs


def react_file(doc, now, candles_fn=hl_candles):
    """検索で記録した発表の値動きを計算する（GitHub の記録に無いので、ここで）。失敗は印を残して次の巡回でやり直す"""
    evs = [e for e in doc.get("events", []) if e.get("source") == SEARCH_SRC]
    reactions = {e["id"]: dict(e["reaction"], at_ms=e["at_ms"]) for e in evs if e.get("reaction")}
    errs = update_reactions(evs, reactions, int(now.timestamp() * 1000), candles_fn)
    for e in evs:
        if e["id"] in reactions:
            e["reaction"] = {k: v for k, v in reactions[e["id"]].items() if k not in ("event", "at", "at_ms")}
    return errs


# ================= まとめ =================
def load(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def save(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=1)
    os.replace(tmp, path)


def update(data_dir, botlog=None, now=None, fetch=http_get, candles_fn=hl_candles):
    now = now or datetime.now(UTC)
    os.makedirs(data_dir, exist_ok=True)
    p = lambda n: os.path.join(data_dir, n)
    events, status = collect(load(p("events.json"), {}).get("events", []), now, fetch)
    reactions = load(p("reactions.json"), {}).get("reactions", {})
    for r in reactions.values():     # 基準価格を記録する前に計算した分にも書き足す（値は計算に使ったものと同じ）
        if r.get("price_at") is not None and "base_price" not in r:
            step = int(str(r.get("interval", "1m")).rstrip("m") or 1)
            r.update(interval=r.get("interval", "1m"), base_price=r["price_at"],
                     base_candle_t=r["at_ms"] - r["at_ms"] % (step * 60_000),
                     base_desc=f"発表の時刻を含む{step}分足の始値（HyperLiquid BTC 先物）。発表前30分は、その30分前の足の始値と比べる",
                     price_source="HyperLiquid BTC perp candleSnapshot")
    status["reactions_errors"] = update_reactions(events, reactions, int(now.timestamp() * 1000), candles_fn)
    lines = []
    if botlog and os.path.exists(botlog):
        lines = open(botlog, encoding="utf-8").read().splitlines()
    stamp = now.astimezone(JST).isoformat(timespec="minutes")
    save(p("events.json"), {"updated": stamp, "events": events})
    save(p("reactions.json"), {"updated": stamp, "reactions": reactions})
    save(p("trades_near_events.json"), {"updated": stamp, "items": near_trades(events, lines)})
    save(p("status.json"), {"updated": stamp, "sources": status})
    return events, status


def main():
    args = sys.argv[1:]
    cmd = args[0] if args else "upcoming"
    opt = {args[i]: args[i + 1] for i in range(1, len(args) - 1, 2)}
    data = opt.get("--data", "econdata")
    if cmd == "update":
        events, status = update(data, opt.get("--botlog"))
        ok = [k for k, v in status.items() if isinstance(v, dict) and v.get("ok")]
        bad = {k: v["error"] for k, v in status.items() if isinstance(v, dict) and not v.get("ok")}
        print(f"予定 {len(events)} 件。取れた発表元: {', '.join(ok)}")
        for k, v in bad.items():
            print(f"::warning::{k} の予定が取れませんでした（前の予定のまま）: {v}")
        for e in status.get("reactions_errors") or []:
            print(f"::warning::値動きを計算できませんでした: {e}")
    elif cmd == "upcoming":
        ev_doc = load(os.path.join(data, "events.json"), None)
        st = load(os.path.join(data, "status.json"), {}).get("sources", {})
        if ev_doc is None:
            print("- 取得失敗：経済指標の予定を読めませんでした。予定が無いという意味ではありません")
            return
        rows = upcoming_lines(ev_doc.get("events", []), datetime.now(UTC))
        fails = failure_lines(st)
        print("\n".join(rows + fails) if rows or fails else "- 今日・明日の重要な発表はありません")
    elif cmd == "pull":
        pull(data)
        print("econ-data の記録を取ってきました")
    elif cmd == "merge":
        doc = merge(data, load(opt["--old"], {}) if opt.get("--old") else {}, datetime.now(UTC))
        save(opt.get("--out", "econ.json"), doc)
        print(f"予定 {len(doc['events'])} 件")
    elif cmd == "add-bls":
        f = opt["--file"]
        doc = load(f, {"events": []})
        print(add_bls(doc, opt["--name"], opt["--date"], opt["--src-name"], opt["--src-url"], datetime.now(UTC), opt.get("--time")))
        save(f, doc)
    elif cmd == "forecast-update":
        f = opt["--file"]
        doc = load(f, {"events": []})
        print(forecast_update(doc, opt["--id"], opt["--value"], datetime.now(UTC), opt.get("--src-name"), opt.get("--src-url")))
        save(f, doc)
    elif cmd == "check":
        doc, probs = check(load(opt["--before"], {}), load(opt["--after"], {}), datetime.now(UTC))
        if probs:
            print("問題があります。直すか、その発表の書き足しをやめてください:")
            print("\n".join("- " + x for x in probs))
            raise SystemExit(1)
        save(opt["--after"], doc)
        print("問題なし")
    elif cmd == "react":
        f = opt["--file"]
        doc = load(f, {"events": []})
        errs = react_file(doc, datetime.now(UTC))
        save(f, doc)
        print("値動き: " + ("; ".join(errs) if errs else "問題なし（取れなかったものは次の巡回でやり直す）"))
    else:
        print(__doc__)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
