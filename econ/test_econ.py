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


def fake_candles(a, b, iv="1m"):
    calls.append((a, b))
    return cs


reacts = {}
errs = econ.update_reactions(ev_list, reacts, at + 60 * 60_000, fake_candles)
check(not reacts and not calls, "2時間たつ前は計算しない")
econ.update_reactions(ev_list, reacts, at + 130 * 60_000, fake_candles)
check(len(reacts) == 1 and len(calls) == 1, f"重要度「高」だけ: {list(reacts)}")
econ.update_reactions(ev_list, reacts, at + 140 * 60_000, fake_candles)
check(len(calls) == 1, "計算済みはもう取りに行かない")
errs = econ.update_reactions([dict(ev_list[0], id="x")], {}, at + 130 * 60_000, lambda a, b, iv="1m": (_ for _ in ()).throw(OSError("落ちた")))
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

# --- 値動きのやり直し（失敗の印、3日を過ぎたら5分足、17日であきらめる）
cs5 = []
for k in range(-35, 125, 5):
    t = at + k * 60_000
    pp = 100.0 if k < 0 else 100.0 + k * 0.1
    cs5.append({"t": t, "o": pp, "h": pp + 0.5, "l": pp - 0.5, "c": pp + 0.5})
r5 = econ.reaction(cs5, at, 5)
check(r5 and r5["complete"] and r5["interval"] == "5m" and abs(r5["after5_pct"] - 0.5) < 1e-9, f"5分足: {r5}")
rr = {}
cpi = [dict(ev_list[0], id="cpi")]
econ.update_reactions(cpi, rr, at + 130 * 60_000, lambda a, b, iv="1m": (_ for _ in ()).throw(OSError("つながらない")))
check(rr["cpi"]["complete"] is False and rr["cpi"]["attempts"] == 1 and "つながらない" in rr["cpi"]["last_error"], f"失敗の印: {rr}")
econ.update_reactions(cpi, rr, at + 190 * 60_000, lambda a, b, iv="1m": [])
check(rr["cpi"]["attempts"] == 2 and rr["cpi"]["complete"] is False, "足が無くても印を残す")
ivs = []
econ.update_reactions(cpi, rr, at + 5 * 86_400_000, lambda a, b, iv="1m": ivs.append(iv) or cs5)
check(ivs == ["5m"] and rr["cpi"]["complete"] and rr["cpi"]["attempts"] == 3, f"3日を過ぎたら5分足でやり直す: {ivs} {rr['cpi']}")
rr2 = {"cpi": {"at_ms": at, "complete": False, "attempts": 9}}
econ.update_reactions(cpi, rr2, at + 18 * 86_400_000, lambda a, b, iv="1m": cs)
check(rr2["cpi"].get("gave_up") and not rr2["cpi"]["complete"], "17日を過ぎたらあきらめた印")

# --- 日時の変更
o1 = econ.ev(datetime(2026, 12, 16, 14, 0, tzinfo=econ.ET), "FOMC 政策金利・声明", "高", "fomc")
n1 = econ.ev(datetime(2026, 12, 17, 14, 0, tzinfo=econ.ET), "FOMC 政策金利・声明", "高", "fomc")
evd = {n1["id"]: dict(n1)}
econ.mark_moves([o1], evd, now)
check(evd[n1["id"]]["moved_from"] == o1["at"], f"日時変更の印: {evd}")
evd2 = {n1["id"]: dict(n1)}
econ.mark_moves([evd[n1["id"]]], evd2, now)
check(evd2[n1["id"]].get("moved_from") == o1["at"], "日時変更の印は次の回も残す")
rows = econ.upcoming_lines([evd[n1["id"]]], datetime(2026, 12, 17, 3, 0, tzinfo=UTC))
check("日時変更：前は 12/17 04:00" in rows[0], f"メールにも日時変更: {rows}")

# --- 取得失敗の表示
fl = econ.failure_lines({"bls": {"ok": False}, "fomc": {"ok": True}, "reactions_errors": []})
check(len(fl) == 1 and "取得失敗" in fl[0] and "予定が無いという意味ではありません" in fl[0], f"取得失敗: {fl}")
with tempfile.TemporaryDirectory() as d:
    import subprocess
    out = subprocess.run([sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "econ.py"), "upcoming", "--data", d],
                         capture_output=True, text=True).stdout
    check("取得失敗" in out, f"予定のファイルが無いときも取得失敗と書く: {out}")

# --- 情報部の道具：add-bls・merge・check・react
now2 = datetime(2026, 12, 8, 0, 0, tzinfo=UTC)
doc = {"events": []}
try:
    econ.add_bls(doc, "CPI", "2026-12-10", "x", "https://example.com/", now2)
    check(False, "bls.gov 以外の出典は断る")
except ValueError:
    check(True, "bls.gov 以外の出典は断る")
msg = econ.add_bls(doc, "CPI", "2026-12-10", "BLS Release Schedule", "https://www.bls.gov/schedule/2026/12_sched.htm", now2)
e0 = doc["events"][0]
check(jst(e0).strftime("%m/%d %H:%M") == "12/10 22:30" and e0["source"] == "search_bls" and e0["importance"] == "高", f"CPI は 8:30（米東部）: {e0}")
econ.add_bls(doc, "JOLTS", "2026-12-08", "BLS", "https://www.bls.gov/schedule/", now2)
check(jst(doc["events"][0]).strftime("%H:%M") == "00:00" and doc["events"][0]["importance"] == "中", "JOLTS は 10:00（米東部）")
before = json.loads(json.dumps(doc))
doc["events"][1]["forecast"] = "2.9"
fixed, probs = econ.check(before, json.loads(json.dumps(doc)), now2)
check(not probs and fixed["events"][1]["forecast_at"].startswith("2026-12-08"), f"発表前の予想は書ける: {probs}")
b2 = json.loads(json.dumps(fixed))
a2 = json.loads(json.dumps(fixed)); a2["events"][1]["forecast"] = "3.0"
check(any("変えない" in x for x in econ.check(b2, a2, now2)[1]), "一度書いた予想は変えない")
a3 = json.loads(json.dumps(before)); a3["events"][1]["forecast"] = "2.9"
check(any("発表の後に予想" in x for x in econ.check(before, a3, datetime(2026, 12, 11, tzinfo=UTC))[1]), "発表後に予想は書けない")
a4 = json.loads(json.dumps(b2)); a4["events"][1]["actual"] = "2.8"
check(any("発表の前に結果" in x for x in econ.check(b2, a4, now2)[1]), "発表前に結果は書けない")
a4b = json.loads(json.dumps(b2)); a4b["events"][1]["actual"] = "2.8"; a4b["events"][1]["sources"] = [{"name": "記事", "url": "https://news.example/a"}]
check(not econ.check(b2, a4b, datetime(2026, 12, 11, tzinfo=UTC))[1], "発表後の結果は書ける")
a5 = json.loads(json.dumps(b2)); a5["events"].append(dict(e0, id="search_bls:手で:1", name="CPI（消費者物価指数）", sources_schedule=[{"name": "x", "url": "https://example.com"}]))
check(any("add-bls" in x for x in econ.check(b2, a5, now2)[1]), "出典の無い手書きの予定は断る")
gh = econ.ev(datetime(2026, 12, 10, 14, 0, tzinfo=econ.ET), "FOMC 政策金利・声明", "高", "fomc")
a6b = {"events": [dict(gh)]}; a6 = {"events": [dict(gh, at="2026-12-12T04:00+09:00")]}
check(any("変えられない" in x for x in econ.check(a6b, a6, now2)[1]), "GitHub の予定の日時は変えられない")
check(any("消えている" in x for x in econ.check(a6b, {"events": []}, now2)[1]), "予定を消せない")
# 日時変更（検索）：予想は引き継ぎ、前の予定は置き換わる
b7 = json.loads(json.dumps(fixed))
m = econ.add_bls(b7, "CPI", "2026-12-11", "BLS", "https://www.bls.gov/schedule/", now2)
cpis = [e for e in b7["events"] if e["name"].startswith("CPI")]
check("日時変更" in m and len(cpis) == 1 and cpis[0]["forecast"] == "2.9" and cpis[0]["moved_from"] == fixed["events"][1]["at"], f"検索の日時変更: {m} {cpis}")
check(not econ.check(fixed, b7, now2)[1], f"日時変更は check を通る: {econ.check(fixed, b7, now2)[1]}")
# merge：予想と検索の予定を引き継ぐ
with tempfile.TemporaryDirectory() as d:
    econ.save(os.path.join(d, "events.json"), {"updated": "x", "events": [dict(n1, moved_from=o1["at"])]})
    econ.save(os.path.join(d, "reactions.json"), {"reactions": {}})
    econ.save(os.path.join(d, "trades_near_events.json"), {"items": []})
    econ.save(os.path.join(d, "status.json"), {"sources": {"bls": {"ok": False, "error": "403"}, "fomc": {"ok": True}}})
    old_doc = {"events": [dict(o1, forecast="据え置き", forecast_at="2026-12-07T09:00+09:00")] + b7["events"]}
    mg = econ.merge(d, old_doc, now2)
    f1 = next(e for e in mg["events"] if e["source"] == "fomc")
    check(f1["forecast"] == "据え置き" and f1["moved_from"] == o1["at"], f"日時が変わっても予想を引き継ぐ: {f1}")
    check(sum(e["source"] == "search_bls" for e in mg["events"]) == 2, "検索の予定を引き継ぐ")
    check(mg["status"]["bls"]["fallback"].startswith("情報部の検索") and mg["status"]["bls"]["fallback_upcoming"] == 2, f"BLS は代用中: {mg['status']}")
# react：検索の予定の値動き
docr = {"events": [dict(econ.ev(datetime(2026, 12, 10, 8, 30, tzinfo=econ.ET), "CPI（消費者物価指数）", "高", "search_bls"))]}
econ.react_file(docr, datetime.fromtimestamp((at + 130 * 60_000) / 1000, UTC), lambda a, b, iv="1m": cs)
check(docr["events"][0]["reaction"]["complete"], f"検索の予定の値動き: {docr}")
docf = {"events": [dict(docr["events"][0], reaction=None)]}
econ.react_file(docf, datetime.fromtimestamp((at + 130 * 60_000) / 1000, UTC), lambda a, b, iv="1m": (_ for _ in ()).throw(OSError("x")))
check(docf["events"][0]["reaction"]["complete"] is False and docf["events"][0]["reaction"]["attempts"] == 1, "失敗も残して次にやり直す")

# --- 米労働統計局は読みに行かない（停止）
asked = []
def fake2(url):
    asked.append(url)
    return fake(url)
evs2, st2 = econ.collect([], now, fake2)
check(not any("bls.gov" in u for u in asked), f"米労働統計局には取りに行かない: {asked}")
check(st2["bls"]["ok"] is False and st2["bls"]["stopped"], f"停止の印: {st2['bls']}")
fl2 = econ.failure_lines(st2)
stop = [x for x in fl2 if "米労働統計局" in x]
check(len(stop) == 1 and "停止中" in stop[0] and "予定が無いという意味ではありません" in stop[0], f"停止の表示: {fl2}")

# --- 値動きの足と基準価格
check(rx["interval"] == "1m" and rx["base_price"] == 100.0 and rx["base_candle_t"] == at and "始値" in rx["base_desc"], f"足と基準価格: {rx}")
check(r5["interval"] == "5m" and r5["base_price"] == 100.0, "5分足でも基準価格")

# --- 予想の履歴
docf = json.loads(json.dumps(fixed))       # CPI 12/10 22:30 の予想 2.9 が 12/8 に入っている
cid = next(e["id"] for e in docf["events"] if e["name"].startswith("CPI"))
b8 = json.loads(json.dumps(docf))
t1 = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
m1 = econ.forecast_update(docf, cid, "3.0", t1, "記事", "https://news.example/b")
ce = next(e for e in docf["events"] if e["id"] == cid)
check(ce["forecast"] == "2.9" and ce["forecast_history"][-1]["value"] == "3.0" and ce["forecast_history"][0]["value"] == "2.9", f"最初の予想は残り、最新は履歴に: {m1} {ce}")
check("同じ" in econ.forecast_update(json.loads(json.dumps(docf)), cid, "3.0", t1), "同じ予想は足さない")
check(not econ.check(b8, docf, t1)[1], f"履歴を足すのは check を通る: {econ.check(b8, docf, t1)[1]}")
try:
    econ.forecast_update(json.loads(json.dumps(docf)), cid, "3.1", datetime(2026, 12, 10, 14, 0, tzinfo=UTC))
    check(False, "発表後の予想は断る")
except ValueError:
    check(True, "発表後の予想は断る")
bad1 = json.loads(json.dumps(docf)); next(e for e in bad1["events"] if e["id"] == cid)["forecast_history"][0]["value"] = "2.5"
check(any("足すだけ" in x for x in econ.check(docf, bad1, t1)[1]), "前の履歴は変えられない")
bad2 = json.loads(json.dumps(docf)); next(e for e in bad2["events"] if e["id"] == cid)["forecast_history"].append({"value": "3.2", "at": "2026-12-10T23:00+09:00"})
check(any("発表の後" in x for x in econ.check(docf, bad2, t1)[1]), "発表後の時刻の履歴は断る")
bad3 = json.loads(json.dumps(docf)); next(e for e in bad3["events"] if e["id"] == cid)["forecast_history"].append({"value": "3.2", "at": "2026-12-01T09:00+09:00"})
check(any("時刻が今と合わない" in x for x in econ.check(docf, bad3, t1)[1]), "時刻をさかのぼった履歴は断る")
d0 = {"events": [dict(econ.ev(datetime(2026, 12, 12, 8, 30, tzinfo=econ.ET), "PPI（生産者物価指数）", "中", "search_bls"))]}
econ.forecast_update(d0, d0["events"][0]["id"], "0.2", t1)
check(d0["events"][0]["forecast"] == "0.2" and d0["events"][0]["forecast_at"] and len(d0["events"][0]["forecast_history"]) == 1, "最初の予想も道具で記録できる")
hand_b = json.loads(json.dumps(b8)); hand_a = json.loads(json.dumps(b8))
pe = next(e for e in hand_a["events"] if e["name"].startswith("JOLTS"))
pe2 = next(e for e in hand_b["events"] if e["name"].startswith("JOLTS"))
pe2["at_ms"] = pe["at_ms"] = int(datetime(2026, 12, 12, tzinfo=UTC).timestamp() * 1000)
pe["forecast"] = "7.1"
fx, pr = econ.check(hand_b, hand_a, t1)
check(not pr and next(e for e in fx["events"] if e["name"].startswith("JOLTS"))["forecast_history"][0]["value"] == "7.1", f"手で書いた最初の予想も履歴に入る: {pr}")

# 履歴を作る前に記録した予想（forecast_at が無い）も、更新のときに先頭に入る
legacy = {"events": [dict(econ.ev(datetime(2026, 12, 10, 8, 30, tzinfo=econ.ET), "CPI（消費者物価指数）", "高", "search_bls"), forecast="+3.7",
                          sources_schedule=[{"name": "BLS", "url": "https://www.bls.gov/schedule/"}])]}
lb = json.loads(json.dumps(legacy))
econ.forecast_update(legacy, legacy["events"][0]["id"], "+3.6", t1)
lh = legacy["events"][0]["forecast_history"]
check([h["value"] for h in lh] == ["+3.7", "+3.6"] and legacy["events"][0]["forecast"] == "+3.7", f"前の予想を先頭に: {lh}")
check(not econ.check(lb, legacy, t1)[1], f"それも check を通る: {econ.check(lb, legacy, t1)[1]}")

# --- ボットから独立していること
src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "econ.py"), encoding="utf-8").read()
for mod in ("bot", "safety", "strategy", "exchange", "hyperliquid"):
    check(f"import {mod}" not in src and f"from {mod}" not in src, f"econ.py は {mod} を読み込まない")
check("/exchange" not in src and "order" not in src.lower(), "注文の道を持たない")

print(f"ok {ok}")
