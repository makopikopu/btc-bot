"""ネットにつながずにボットを確かめるテスト。  python test_bot.py

1. 作り物の1分足を再生してボットを動かし、同じデータのバックテストと売買が一致するか
2. 損切り・利確の注文が失敗したら、すぐ決済するか
3. 緊急停止（safety.py stop）で新しく建てなくなるか
4. HyperLiquid に送る注文の中身（決済専用・逆指値・価格の丸め）
"""
import os
import tempfile

import numpy as np
import pandas as pd

from backtest import Params, run
from bot import DEFAULT_CONFIG, Bot
from exchange import PaperBroker, round_px


class SimMarket:
    """1分ごとの価格を再生する。closed_candles は確定済みの1時間足だけを返す"""

    def __init__(self, minutes: pd.Series, tf="1h"):
        self.px = minutes
        self.bars = minutes.resample(tf).ohlc()
        self.step_td = pd.Timedelta(tf)
        self.i = 0

    @property
    def now(self):
        return self.px.index[self.i] + pd.Timedelta(minutes=1)  # この1分が終わった時点

    def now_ms(self):
        return int(self.now.timestamp() * 1000)

    def mid(self):
        return float(self.px.iloc[self.i])

    def range_since(self, since_ms):
        t0 = pd.Timestamp(since_ms, unit="ms", tz="UTC")
        seg = self.px[(self.px.index >= t0) & (self.px.index < self.now)]
        return (float(seg.max()), float(seg.min())) if len(seg) else None

    def closed_candles(self, tf, n):
        b = self.bars[self.bars.index + self.step_td <= self.now]
        return b.tail(n)


def make_minutes(seed=7, days=90):
    rng = np.random.default_rng(seed)
    n = 60 * 24 * days
    p = 50000 * np.exp(np.cumsum(rng.normal(0, 0.0008, n)))
    return pd.Series(p, pd.date_range("2025-01-01", periods=n, freq="min", tz="UTC"))


def run_bot(minutes, cfg, warm_bars=60):
    m = SimMarket(minutes)
    m.i = warm_bars * 60 - 1
    b = PaperBroker(m, equity=cfg["paper_equity"], slip=0.0005)
    msgs = []
    d = tempfile.mkdtemp()
    bot = Bot(cfg, m, b, notify=msgs.append, state_dir=d)
    bot.start()
    while m.i < len(minutes) - 1:
        m.i += 1
        bot.step()
    return bot, b, msgs, d


def test_matches_backtest():
    minutes = make_minutes()
    # 売買の判断だけを比べるので、バックテストに無い守り（連敗の休み・減り幅の停止）は外す
    cfg = dict(DEFAULT_CONFIG, tf="1h", exit="fixed", history_bars=60, risk=0.01, daily_loss_limit=1.0, max_chase=1.0,
               paper_equity=100_000, max_lev=40, loss_run_rest=10**9, max_drawdown=0.5, trigger="touch",
               settings_path=None)
    bot, broker, msgs, _ = run_bot(minutes, cfg)
    bot_entries = [f for f in broker.fills if f["kind"] == "open"]

    bars = minutes.resample("1h").ohlc()
    _, tr = run(bars, Params(trigger="touch", risk=0.01, init_n=20))
    # バックテストは60本目より前から始まるので、ボットが動き出した後のものだけ比べる
    start = bars.index[60]
    bt = tr[tr.open >= start]
    bot_times = {pd.Timestamp(f["t"], unit="ms", tz="UTC").floor("1h") for f in bot_entries}
    bt_times = set(bt.open)
    common = bot_times & bt_times
    print(f"  ボット {len(bot_times)} 回 / バックテスト {len(bt_times)} 回 / 同じ足で建てた {len(common)} 回")
    assert len(bt_times) > 10
    # 線の始まりが少しずれる（ボットは60本分の履歴から計算）ので、ほぼ一致すればよい
    assert len(common) >= 0.8 * max(len(bot_times), len(bt_times)), (bot_times ^ bt_times)


class FailingTPSL(PaperBroker):
    def place_tpsl(self, *a, **k):
        raise RuntimeError("テスト用の失敗")


def test_tpsl_failure_closes():
    minutes = make_minutes(days=20)
    cfg = dict(DEFAULT_CONFIG, tf="1h", exit="fixed", history_bars=60, max_chase=1.0)
    m = SimMarket(minutes)
    m.i = 60 * 60 - 1
    b = FailingTPSL(m, equity=1000)
    msgs = []
    bot = Bot(cfg, m, b, notify=msgs.append, state_dir=tempfile.mkdtemp())
    bot.start()
    while m.i < len(minutes) - 1 and not any("全部決済しました" in x for x in msgs):
        m.i += 1
        bot.step()
    assert any("全部決済しました" in x for x in msgs)
    assert b.position()[0] == 0
    print("  損切りが置けないときはすぐ決済: OK")


def test_stop_file():
    minutes = make_minutes(days=20)
    cfg = dict(DEFAULT_CONFIG, tf="1h", exit="fixed", history_bars=60, max_chase=1.0)
    m = SimMarket(minutes)
    m.i = 60 * 60 - 1
    b = PaperBroker(m, equity=1000)
    d = tempfile.mkdtemp()
    from safety import HALT_NEW, SafetyGuard
    SafetyGuard(b, state_dir=d, notify=lambda x: None, now_ms=m.now_ms).halt(HALT_NEW, "テスト")
    bot = Bot(cfg, m, b, notify=lambda x: None, state_dir=d)
    bot.start()
    while m.i < len(minutes) - 1:
        m.i += 1
        bot.step()
    assert not b.fills
    print("  緊急停止中は建てない: OK")


def test_hl_order_payload():
    from exchange import HLBroker

    class FakeEx:
        def __init__(self):
            self.sent = None

        def bulk_orders(self, orders, builder=None, grouping="na"):
            self.sent = orders
            return {"status": "ok", "response": {"data": {"statuses": [{"resting": {"oid": 1}}] * 2}}}

    hb = HLBroker.__new__(HLBroker)
    hb.ex, hb.coin, hb.szd = FakeEx(), "BTC", 5
    with hb.gate():  # テストなので門を開けて直接呼ぶ
        hb.place_tpsl(True, 0.0123456, 44123.456, 41034.9)  # ショートの決済 = 買い
    sl, tp = hb.ex.sent
    assert sl["reduce_only"] and tp["reduce_only"]
    assert sl["order_type"]["trigger"]["tpsl"] == "sl" and sl["order_type"]["trigger"]["isMarket"]
    assert sl["sz"] == 0.01234 and sl["limit_px"] == 44123.0 and tp["limit_px"] == 41035.0
    assert round_px(98765.4321) == 98765.0
    print("  HyperLiquid の注文の中身: OK")


def test_run_once_matches_continuous():
    """GitHub のように5分おきに起動し直しても、ずっと動かし続けたときと同じ売買になるか（終値判定）"""
    import shutil
    minutes = make_minutes(seed=11, days=40)
    base = dict(DEFAULT_CONFIG, tf="1h", exit="fixed", history_bars=200, trigger="close", loss_run_rest=10**9, max_drawdown=0.5,
                daily_loss_limit=0.10, paper_equity=1000, settings_path=None)
    # ずっと動かし続ける（5分ごとに step）
    m = SimMarket(minutes)
    m.i = 200 * 60 - 1
    b = PaperBroker(m, equity=1000)
    bot = Bot(dict(base), m, b, notify=lambda x: None, state_dir=tempfile.mkdtemp())
    bot.start()
    while m.i < len(minutes) - 6:
        m.i += 5
        bot.step()
    cont = [(f["kind"], f["t"]) for f in b.fills]
    # 5分ごとに、毎回まっさらな Bot と取引所を作り直す（状態はファイルから）
    m2 = SimMarket(minutes)
    m2.i = 200 * 60 - 1
    d = tempfile.mkdtemp()
    pp = os.path.join(d, "paper.json")
    fills = []
    first = True
    while m2.i < len(minutes) - 6:
        if not first:
            m2.i += 5
        b2 = PaperBroker(m2, equity=1000).load(pp)
        Bot(dict(base), m2, b2, notify=lambda x: None, state_dir=d).run_once()
        fills += [(f["kind"], f["t"]) for f in b2.fills]
        b2.save(pp)
        first = False
    opens_c = [t for k, t in cont if k == "open"]
    opens_o = [t for k, t in fills if k == "open"]
    print(f"  ずっと動かす {len(opens_c)} 回 / 起動し直す {len(opens_o)} 回 / 同じ時刻 {len(set(opens_c) & set(opens_o))} 回")
    assert len(opens_c) >= 5
    assert len(set(opens_c) & set(opens_o)) >= 0.8 * max(len(opens_c), len(opens_o))
    shutil.rmtree(d, ignore_errors=True)


def _trail_cfg(**k):
    return dict(DEFAULT_CONFIG, tf="4h", exit="trail", trail_n=10, history_bars=60, risk=0.01,
                daily_loss_limit=1.0, paper_equity=100_000, loss_run_rest=10**9, max_drawdown=0.9,
                trigger="close", settings_path=None, **k)


def test_trail_matches_research():
    """4時間足・損切りを追いかける形で、ボットと research.py（戦略探しの計算）の入る足が一致するか"""
    from research import run as rrun
    minutes = make_minutes(seed=3, days=200)
    m = SimMarket(minutes, tf="4h")
    m.i = 60 * 240 - 1
    b = PaperBroker(m, equity=100_000)
    bot = Bot(_trail_cfg(), m, b, notify=lambda x: None, state_dir=tempfile.mkdtemp())
    bot.start()
    stops_ok, last = True, None
    while m.i < len(minutes) - 6:
        m.i += 5
        bot.step()
        sl = [o["px"] for o in b.orders if o["kind"] == "sl"]
        if b.sz and not sl:
            stops_ok = False            # ポジションがあるのに損切りが無い時間があってはいけない
        if b.sz and sl:
            side = 1 if b.sz > 0 else -1
            if last and last[0] == side and last[2] == b.entry:
                assert (sl[0] - last[1]) * side >= -1e-9, "損切りが損の大きくなる方へ動いた"
            last = (side, sl[0], b.entry)
        if not b.sz:
            last = None
        assert not any(o["kind"] == "tp" for o in b.orders), "追いかける形では利確を置かない"
    assert stops_ok
    bars = minutes.resample("4h").ohlc()
    # 線の始まりと売買を始める足をボットにそろえる（ボットは最初の20本で線を引き、60本目から売買する）
    pad = pd.concat([bars.iloc[:1].set_axis([bars.index[0] - pd.Timedelta("4h")]), bars])
    _, tr = rrun(pad, np.zeros(len(pad)), "zone", 20, "none", "dexit", 0.01, "4h", m=10, trade_from=61)
    bt = set(zip(tr.open, tr.side))
    # ボットは合図の足が確定した後（次の足の中）で入る → 合図の足に直して比べる
    bot_t = {(pd.Timestamp(f["t"], unit="ms", tz="UTC").floor("4h") - pd.Timedelta("4h"), 1 if f["sz"] > 0 else -1)
             for f in b.fills if f["kind"] == "open"}
    common = bot_t & bt
    print(f"  ボット {len(bot_t)} 回 / 戦略探し {len(bt)} 回 / 同じ足で建てた {len(common)} 回")
    assert len(bt) >= 8
    assert len(common) >= 0.9 * max(len(bot_t), len(bt)), sorted(bot_t ^ bt)[:10]


def test_move_stop_rules():
    """安全管理部: 損切りは利益を守る方にだけ動かす。今の価格に近すぎる位置には置かない"""
    from safety import SafetyGuard
    minutes = make_minutes(days=5)
    m = SimMarket(minutes)
    m.i = 100
    b = PaperBroker(m, equity=10_000)
    g = SafetyGuard(b, state_dir=tempfile.mkdtemp(), notify=lambda x: None, now_ms=m.now_ms)
    px = m.mid()
    sz = g.size_for(px, 0.02)
    r = g.open_position(1, sz, px, 0.02, None, "t-1")
    assert r and r["tp"] is None and [o["kind"] for o in b.orders] == ["sl"]
    sl0 = r["sl"]
    assert not g.move_stop(sl0 * 0.99, px), "損が大きくなる方へ動いた"
    assert not g.move_stop(px * 0.9995, px), "今の価格に近すぎる位置に置いた"
    assert g.move_stop(sl0 * 1.005, px)
    assert [o["px"] for o in b.orders if o["kind"] == "sl"] == [sl0 * 1.005]
    assert g.st["plan"]["sl"] == sl0 * 1.005
    print("  損切りは守る方にだけ動く: OK")


def test_startup_retry():
    """起動のとき、取引所の一時的な不調（5xx・つながらない）だけ待ってやり直す。4xx やほかの間違いはすぐ止まる"""
    import requests
    from exchange import startup_call
    from hyperliquid.utils.error import ClientError, ServerError
    slept = []

    def flaky(errs):
        it = iter(errs)
        def f():
            e = next(it, None)
            if e:
                raise e
            return "ok"
        return f
    assert startup_call(flaky([ServerError(502, "Bad Gateway")]), sleep=slept.append) == "ok" and slept == [3]
    slept.clear()
    assert startup_call(flaky([requests.ConnectionError(), ServerError(503, "")]), sleep=slept.append) == "ok" and slept == [3, 6]
    slept.clear()
    try:
        startup_call(flaky([ServerError(502, "")] * 3), sleep=slept.append); assert False, "3回目の失敗で止まらない"
    except ServerError:
        assert slept == [3, 6], slept
    for bad in (ClientError(429, None, "rate", None), ValueError("x")):
        slept.clear()
        try:
            startup_call(flaky([bad]), sleep=slept.append); assert False
        except type(bad):
            assert slept == [], "一時的でない間違いをやり直した"
    print("  起動のときの一時的な不調は2回までやり直す: OK")


def test_record_matches_safety():
    """取引の記録表（trades.csv）の損益が、安全管理部の損益（注文前の出発点。建てる手数料も入る）と同じか"""
    import csv, json
    minutes = make_minutes(seed=11, days=40)
    cfg = dict(DEFAULT_CONFIG, tf="1h", exit="fixed", history_bars=200, trigger="close", loss_run_rest=10**9, max_drawdown=0.5,
               daily_loss_limit=0.10, paper_equity=1000, settings_path=None)
    bot, b, msgs, d = run_bot(minutes, cfg, warm_bars=200)
    rows = list(csv.DictReader(open(os.path.join(d, "trades.csv"))))
    logs = [json.loads(l) for l in open(os.path.join(d, "safety_log.jsonl")) if l.strip()]
    guard = [x["pnl"] for x in logs if "pnl" in x and x.get("msg", "").startswith("決済:")]
    assert len(rows) >= 5 and len(rows) == len(guard), (len(rows), len(guard))
    for r, g in zip(rows, guard):
        assert abs(float(r["pnl_usd"]) - round(g, 2)) < 0.006, (r["pnl_usd"], g)
    print(f"  記録表と安全管理部の損益が {len(rows)} 回とも一致: OK")


if __name__ == "__main__":
    for t in [test_record_matches_safety, test_startup_retry, test_hl_order_payload, test_stop_file, test_tpsl_failure_closes, test_move_stop_rules,
              test_trail_matches_research, test_run_once_matches_continuous, test_matches_backtest]:
        print(t.__name__)
        t()
    print("すべて通りました")
