"""econ.py の確認（ネットにはつながない）。python econ/test_econ.py"""
import json
import os
import sys
import tempfile
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import econ  # noqa: E402

UTC = timezone.utc
ok = 0


def check(cond, what):
    global ok
    if not cond:
        raise SystemExit(f"NG: {what}")
    ok += 1


FOMC_HTML = """
<h4>2026 FOMC Meetings</h4>
<div class="fomc-meeting__month"><strong>January</strong></div>
<div class="fomc-meeting__date">27-28</div><div>(Released February 18, 2026)</div>
<div class="fomc-meeting__month"><strong>December</strong></div>
<div class="fomc-meeting__date">8-9*</div>
<div class="fomc-meeting__month"><strong>Oct/Nov</strong></div>
<div class="fomc-meeting__date">31-1</div>
<div class="fomc-meeting__month"><strong>March</strong></div>
<div class="fomc-meeting__date">5 (notation vote)</div>
"""

ICS = """BEGIN:VCALENDAR
BEGIN:VEVENT
SUMMARY:Consumer Price Index for November 2026
DTSTART;TZID=US-Eastern:20261210T083000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Employment Situation for November
DTSTART:20261204T133000Z
END:VEVENT
BEGIN:VEVENT
SUMMARY:Some Other Release
DTSTART;TZID=US-Eastern:20261210T100000
END:VEVENT
BEGIN:VEVENT
SUMMARY:Gross Domestic Product, 3rd Quarter 2026 (Second Estimate)
DTSTART;TZID=America/New_York:20261223T083000
END:VEVENT
END:VCALENDAR
"""

BOJ_HTML = """<li><a href="#p2026">2026年</a></li>
<h2 id="p2026">2026年</h2><table><tr><td>12月17日（木）・<br>18日（金）<br><a href="x">結果</a></td><td>12月26日（土）</td></tr>
<tr><td>12月30日（水）・1月1日（金）</td></tr></table>
<h2 id="p2027">2027年</h2><table><tr><td>１月21日（木）・22日（金）</td></tr></table>"""


def jst(e):
    return datetime.fromisoformat(e["at"])


# --- FOMC
f = econ.parse_fomc(FOMC_HTML)
names = [(e["name"], jst(e).strftime("%m/%d %H:%M")) for e in f]
check(("FOMC 政策金利・声明（経済見通しあり）", "12/10 04:00") in names, f"FOMC 12月の声明（日本時間 12/10 04:00）: {names}")
check(("FOMC 議長の会見", "12/10 04:30") in names, "FOMC 議長の会見 04:30")
check(("FOMC 政策金利・声明", "01/29 04:00") in names, "FOMC 1月")
check(("FOMC 議事録", "02/19 04:00") in names, "議事録")
check(any(n[1] == "11/02 04:00" for n in names), f"10/11月またぎ: {names}")
check(not any(n[1].startswith("03/0") for n in names), "notation vote は入れない")

# --- ics
b = econ.parse_ics(ICS, econ.BLS_MAP, "bls")
check([(e["name"], jst(e).strftime("%m/%d %H:%M")) for e in b] ==
      [("CPI（消費者物価指数）", "12/10 22:30"), ("雇用統計", "12/04 22:30")], f"BLS: {b}")
g = econ.parse_ics(ICS, econ.BEA_MAP, "bea")
check([e["name"] for e in g] == ["GDP"] and jst(g[0]).strftime("%H:%M") == "22:30", f"BEA GDP: {g}")
BEA_CRLF = ("BEGIN:VCALENDAR\r\nBEGIN:VEVENT\r\nSUMMARY:Gross Domestic Product\\, 4th Quarter and Year 2024 (Advance Estima\r\n te)\r\n"
            "DTSTART;VALUE=DATE-TIME:20250130T133000Z\r\nEND:VEVENT\r\nBEGIN:VEVENT\r\nSUMMARY:Personal Income and Outlays\\, December 2024\r\n"
            "DTSTART;VALUE=DATE-TIME:20250131T133000Z\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n")
g2 = econ.parse_ics(BEA_CRLF, econ.BEA_MAP, "bea")
check([(e["name"], jst(e).strftime("%m/%d %H:%M")) for e in g2] == [("GDP", "01/30 22:30"), ("PCE（個人消費支出・物価）", "01/31 22:30")], f"BEA（改行がCRLF）: {g2}")

# --- 決まりの計算
r = econ.rule_events(date(2026, 11, 1), date(2026, 12, 31))
claims = sorted(jst(e).strftime("%m/%d") for e in r if e["name"] == "新規失業保険申請件数")
check("11/25" in claims and "11/26" not in claims, f"感謝祭（11/26 木）は水曜 11/25 に前倒し: {claims}")
ism = {(e["name"], jst(e).strftime("%m/%d %H:%M")) for e in r if e["name"].startswith("ISM")}
check(("ISM 製造業景況指数", "12/02 00:00") in ism, f"ISM 12月は12/1(火)10:00ET: {ism}")
check(("ISM 非製造業（サービス業）景況指数", "12/04 00:00") in ism, f"ISM サービス 12/3: {ism}")

# --- 日銀
j = econ.parse_boj(BOJ_HTML)
check([jst(e).strftime("%Y/%m/%d") for e in j] == ["2026/12/18", "2027/01/01", "2027/01/22"], f"日銀: {j}")
check(all(e["time_approx"] for e in j), "日銀は時刻が決まっていない印")

# --- 集め直し（1つ取れなくても前の予定を残す）
now = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)


def fake(url):
    if "federalreserve" in url:
        return FOMC_HTML
    if "bls" in url:
        return ICS
    if "boj" in url:
        return BOJ_HTML
    raise OSError("つながらない")


old = [{"id": "bea:PCE:x", "at": "2026-12-23T00:30+09:00", "at_ms": int(datetime(2026, 12, 22, 15, 30, tzinfo=UTC).timestamp() * 1000),
        "name": "PCE（個人消費支出・物価）", "country": "米国", "importance": "高", "source": "bea", "time_approx": False}]
evs, st = econ.collect(old, now, fake)
check(not st["bea"]["ok"] and st["fomc"]["ok"], f"発表元の結果: {st}")
check(any(e["id"] == "bea:PCE:x" for e in evs), "取れなかった BEA は前の予定のまま")
check(all(evs[i]["at_ms"] <= evs[i + 1]["at_ms"] for i in range(len(evs) - 1)), "時刻の順")

# --- 値動き
at = int(datetime(2026, 12, 10, 13, 30, tzinfo=UTC).timestamp() * 1000)
cs = []
for k in range(-32, 122):
    t = at + k * 60_000
    p = 100.0 if k < 0 else 100.0 + k * 0.1
    cs.append({"t": t, "o": p, "h": p + 0.5, "l": p - 0.5, "c": p + 0.1})
rx = econ.reaction(cs, at)
check(rx["complete"] and rx["pre30_pct"] == 0.0, f"値動き: {rx}")
check(abs(rx["after5_pct"] - 0.5) < 1e-9, f"5分後 +0.5%: {rx['after5_pct']}")
check(abs(rx["after120_pct"] - 12.0) < 1e-9, f"2時間後: {rx['after120_pct']}")
check(rx["low"] == 99.5 and rx["high"] == 112.4, f"最高・最安: {rx['high']} {rx['low']}")
check(econ.reaction(cs[40:], at) is None, "前30分が無ければ計算しない")
part = econ.reaction([c for c in cs if c["t"] < at + 40 * 60_000], at)
check(part and not part["complete"] and part["after60_pct"] is None, "途中までなら未完成の印")

ev_list = [dict(econ.ev(datetime(2026, 12, 10, 8, 30, tzinfo=econ.ET), "CPI（消費者物価指数）", "高", "bls")),
           dict(econ.ev(datetime(2026, 12, 10, 8, 30, tzinfo=econ.ET), "新規失業保険申請件数", "中", "rule"))]
calls = []


def fake_candles(a, b):
    calls.append((a, b))
    return cs


reacts = {}
errs = econ.update_reactions(ev_list, reacts, at + 60 * 60_000, fake_candles)
check(not reacts and not calls, "2時間たつ前は計算しない")
econ.update_reactions(ev_list, reacts, at + 130 * 60_000, fake_candles)
check(len(reacts) == 1 and len(calls) == 1, f"重要度「高」だけ: {list(reacts)}")
econ.update_reactions(ev_list, reacts, at + 140 * 60_000, fake_candles)
check(len(calls) == 1, "計算済みはもう取りに行かない")
errs = econ.update_reactions([dict(ev_list[0], id="x")], {}, at + 130 * 60_000, lambda a, b: (_ for _ in ()).throw(OSError("落ちた")))
check(errs and "落ちた" in errs[0], "価格が取れなくても止まらず、記録だけ")

# --- 取引の照らし合わせ
log = [json.dumps({"t": "2026-12-10T22:50:00+09:00", "msg": "建てた: 買い 0.01 BTC"}, ensure_ascii=False),
       json.dumps({"t": "2026-12-11T03:00:00+09:00", "msg": "決済: 損切り", "pnl": -1.2}, ensure_ascii=False),
       json.dumps({"t": "2026-12-10T22:40:00+09:00", "msg": "心拍"}, ensure_ascii=False),
       "こわれた行"]
nt = econ.near_trades(ev_list, log)
check(len(nt) == 1 and len(nt[0]["records"]) == 1 and nt[0]["records"][0]["min_from_event"] == 20, f"近くの取引: {nt}")

# --- 今日・明日
rows = econ.upcoming_lines(ev_list + j, datetime(2026, 12, 9, 15, 30, tzinfo=UTC))   # 日本 12/10 00:30
check(len(rows) == 2 and rows[0].startswith("- 今日 12/10（木）22:30 米国 CPI"), f"今日・明日: {rows}")
rows = econ.upcoming_lines(j, datetime(2026, 12, 17, 0, 0, tzinfo=UTC))
check(rows == ["- 明日 12/18（金）昼ごろ 日本 日銀 金融政策決定会合の結果（高）"], f"日銀の表示: {rows}")

# --- まとめ（ファイルに書く）
with tempfile.TemporaryDirectory() as d:
    bl = os.path.join(d, "log.jsonl")
    open(bl, "w", encoding="utf-8").write("\n".join(log))
    econ.update(os.path.join(d, "out"), bl, now, fake, fake_candles)
    for n in ("events.json", "reactions.json", "trades_near_events.json", "status.json"):
        check(os.path.exists(os.path.join(d, "out", n)), n)
    st = json.load(open(os.path.join(d, "out", "status.json"), encoding="utf-8"))
    check(st["sources"]["bea"]["ok"] is False, "失敗は status に残る")

# --- ボットから独立していること
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "econ.py"), encoding="utf-8").read()
for mod in ("bot", "safety", "strategy", "exchange", "hyperliquid"):
    check(f"import {mod}" not in src and f"from {mod}" not in src, f"econ.py は {mod} を読み込まない")
check("/exchange" not in src and "order" not in src.lower(), "注文の道を持たない")

print(f"ok {ok}")
