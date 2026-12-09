"""経済指標の記録（からっかぜ 情報部の道具）

ボット（bot.py）・安全管理部（safety.py）・取引所の窓口（exchange.py）からは独立している。
それらを読み込まないし、それらからも読み込まれない。ボットの監査記録は「読むだけ」。
ここが止まっても失敗しても、ボットの売買と安全管理部には何も届かない（別のワークフロー・別のブランチ）。

仕事
  1. 予定     公式の発表元から、重要な経済指標の日時を集める（無料・登録なし）
               FOMC: 米連邦準備制度（FRB）の会合の予定ページ
               CPI・雇用統計・PPI・JOLTS: 米労働統計局（BLS）の発表予定（ics）
               GDP・PCE: 米経済分析局（BEA）の発表予定（ics）
               新規失業保険申請件数・ISM: 決まった曜日・営業日のきまりから計算
               日銀の金融政策決定会合: 日本銀行の会合の予定ページ
  2. 値動き   重要度「高」の発表の前後のBTCの値動きを、HyperLiquid の公開価格（1分足、読むだけ）から計算する
               発表前30分、発表後5分・15分・30分・1時間・2時間の変化と、前後の最高値・最安値・最大の値幅
  3. 取引     ボットの監査記録（読むだけ）から、発表の前後2時間に建てた・決済した取引を拾う
  4. 予定表   毎朝の要約メールに載せる、今日・明日の重要な発表の一覧を作る

予想と結果の数字は、ここでは扱わない（本社ページの情報部が、出典つきで調べて載せる）。

使い方
  python econ/econ.py update   --data 置き場 [--botlog ボットの監査記録]
  python econ/econ.py upcoming --data 置き場        今日・明日の一覧（メール用）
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
REACT_DAYS = 3           # HyperLiquid の1分足は数日分しか取れないので、それまでに計算する
NEAR_TRADE_MIN = 120     # 発表の前後この分の取引を拾う
STEPS = (5, 15, 30, 60, 120)


# ================= 取ってくる =================
def http_get(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "replace")


def hl_candles(start_ms, end_ms, coin="BTC", interval="1m"):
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
    "bls": ("https://www.bls.gov/schedule/news_release/bls.ics", lambda t: parse_ics(t, BLS_MAP, "bls")),
    "bea": ("https://apps.bea.gov/API/signup/release_dates.ics", lambda t: parse_ics(t, BEA_MAP, "bea")),
    "boj": ("https://www.boj.or.jp/mopo/mpmsche_minu/index.htm", parse_boj),
}
BEA_ALT = ("https://www.bea.gov/news/schedule/ics/online-calendar-subscription.ics",)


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
    fresh["rule"] = rule_events(lo.astimezone(ET).date(), hi.astimezone(ET).date())
    status["rule"] = {"ok": True, "error": None, "at": now.astimezone(JST).isoformat(timespec="minutes")}
    events = {}
    for e in old_events:
        if e["source"] not in fresh:
            events[e["id"]] = e      # 取れなかった発表元は前のまま
    for got in fresh.values():
        for e in got:
            events[e["id"]] = e
    lo_ms, hi_ms = int(lo.timestamp() * 1000), int(hi.timestamp() * 1000)
    keep = sorted((e for e in events.values() if lo_ms <= e["at_ms"] <= hi_ms), key=lambda e: (e["at_ms"], e["name"]))
    return keep, status


# ================= 2. 値動き =================
def reaction(candles, at_ms):
    """1分足（時刻の古い順）から、発表の前後の値動きを計算する。足りなければ None"""
    by_t = {c["t"]: c for c in candles}
    m = 60_000
    t0 = at_ms - at_ms % m
    pre, start = by_t.get(t0 - 30 * m), by_t.get(t0)
    if not pre or not start:
        return None
    p_pre, p0 = pre["o"], start["o"]
    out = {"price_before30": p_pre, "price_at": p0, "pre30_pct": round((p0 / p_pre - 1) * 100, 3)}
    for k in STEPS:
        c = by_t.get(t0 + (k - 1) * m)
        out[f"after{k}_pct"] = round((c["c"] / p0 - 1) * 100, 3) if c else None
    win = [c for c in candles if t0 - 30 * m <= c["t"] < t0 + 120 * m]
    post = [c for c in candles if t0 <= c["t"] < t0 + 120 * m]
    need = 150
    out["candles"] = len(win)
    out["complete"] = len(win) >= need * 0.95 and all(out[f"after{k}_pct"] is not None for k in STEPS)
    if post:
        hi, lo = max(c["h"] for c in win), min(c["l"] for c in win)
        out.update(high=hi, low=lo, range_pct=round((hi - lo) / p0 * 100, 3),
                   max_up_pct=round((max(c["h"] for c in post) / p0 - 1) * 100, 3),
                   max_down_pct=round((min(c["l"] for c in post) / p0 - 1) * 100, 3))
    return out


def update_reactions(events, reactions, now_ms, candles_fn=hl_candles):
    """重要度「高」の発表で、2時間たったものの値動きを計算する（同じ時刻の発表はまとめて1回）"""
    errors = []
    done_at = {r["at_ms"] for r in reactions.values() if r.get("complete")}
    for e in events:
        if e["importance"] != "高" or e.get("time_approx"):
            continue
        at = e["at_ms"]
        if e["id"] in reactions and reactions[e["id"]].get("complete"):
            continue
        if not (at + 125 * 60_000 <= now_ms <= at + REACT_DAYS * 86_400_000):
            continue
        same = next((r for r in reactions.values() if r["at_ms"] == at and r.get("complete")), None)
        if at in done_at and same:
            reactions[e["id"]] = dict(same, event=e["name"])
            continue
        try:
            r = reaction(candles_fn(at - 32 * 60_000, at + 122 * 60_000), at)
        except Exception as ex:
            errors.append(f"{e['name']}: {type(ex).__name__}: {ex}"[:200])
            continue
        if r:
            reactions[e["id"]] = dict(r, at_ms=at, at=e["at"], event=e["name"])
            if r["complete"]:
                done_at.add(at)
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
        rows.append(f"- {when} {j:%m/%d}（{WD[j.weekday()]}）{hm} {e['country']} {e['name']}（{e['importance']}）")
    return rows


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
        events = load(os.path.join(data, "events.json"), {}).get("events", [])
        rows = upcoming_lines(events, datetime.now(UTC))
        print("\n".join(rows) if rows else "- 今日・明日の重要な発表はありません")
    else:
        print(__doc__)
        raise SystemExit(2)


if __name__ == "__main__":
    main()
