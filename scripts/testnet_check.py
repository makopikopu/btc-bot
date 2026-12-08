"""テストネットでの動作確認（社長の承認を得てから、GitHub の testnet-check ワークフローで1回だけ動かす）。

本番には絶対に出さない: 接続先はテストネットに固定し、BOT_NETWORK が testnet でなければ何もしない。
注文はすべて安全管理部（SafetyGuard）を通す。ボットとは別の状態フォルダ（check_state）を使い、
ボットの状態（連敗の数・停止など）には触らない。ボットとは同時に動かない（ワークフローの concurrency）。

確かめること（最小の量 約12 USD 分のロング1回）
  1. 建てる前の確認: 接続先がテストネット、ポジション・注文が無い、止まっていない
  2. 安全管理部が止めるべき注文を止めるか（大きすぎる量 / 同じ合図の二度目）… 取引所には送らない
  3. 成行で建てる → 約定を検知 → 損切り注文が取引所にあり、値段が想定どおり
  4. 損切りを動かす（追いかけ）→ 新しい損切り1つだけになり、古いのは消える
  5. 起動し直し → 安全管理部を作り直して見回り → ポジション・損切り・計画がそのまま、停止が増えない
  6. 損切り注文が消えたとき → 見回りが置き直す
  7. 決済 → ポジションと注文が無くなり、損益が記録される。取引所の約定から数えた取引の損益と、資金の増減が合う
最後に必ずポジションを閉じる（途中で失敗しても）。閉じられなければ損切りを残して知らせる。
"""
import json
import os
import sys
import tempfile
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from hyperliquid.utils import constants  # noqa: E402

from exchange import HLBroker, HLMarket  # noqa: E402
from safety import NORMAL, Limits, SafetyGuard  # noqa: E402

NOTIONAL_USD = 12.0          # 最小注文（10 USD）より少し上
results = []


def ok(name, cond, detail=""):
    results.append((name, bool(cond), detail))
    print(f"{'✅' if cond else '❌'} {name} {detail}", flush=True)
    if not cond:
        raise AssertionError(name)


def make_broker():
    return HLBroker(os.environ["HL_SECRET_KEY"], os.environ["HL_ACCOUNT_ADDRESS"], testnet=True)


def main():
    net = (os.environ.get("BOT_NETWORK") or "").strip()
    if net != "testnet":
        raise SystemExit(f"BOT_NETWORK が testnet ではない（{net!r}）ので何もしません")
    market = HLMarket(testnet=True)
    broker = make_broker()
    # 注文の送り先も署名もテストネット（SDK は送り先が本番の住所のときだけ本番用に署名する）
    ok("接続先がテストネット", broker.ex.base_url == constants.TESTNET_API_URL
       and market.base_url == constants.TESTNET_API_URL and broker.ex.base_url != constants.MAINNET_API_URL,
       broker.ex.base_url)

    state = os.environ.get("CHECK_STATE_DIR") or tempfile.mkdtemp()
    os.makedirs(state, exist_ok=True)
    msgs = []
    mk = lambda: SafetyGuard(broker, Limits(risk=0.01, max_lev=5, daily_loss=0.04), state, notify=msgs.append)
    g = mk()
    g.audit()   # 始めた時の資金を記録（この確認用の状態フォルダの中だけ）
    eq0 = broker.equity()
    pos, _ = broker.position()
    ok("建てる前: ポジションが無い", pos == 0, f"資金 {eq0:,.2f} USD")
    ok("建てる前: 注文が無い", not broker.open_orders())
    ok("建てる前: 止まっていない", g.kill_mode() == NORMAL)
    t_start = int(time.time() * 1000)

    try:
        px = market.mid()
        sz = round(NOTIONAL_USD / px + 0.000005, 5)
        # 2. 止めるべき注文を止めるか（取引所には送らない）
        ok("大きすぎる量は止める", g.open_position(1, sz * 1000, px, 0.02, None, "CHECK-big") is None)
        # 3. 建てる
        r = g.open_position(1, sz, px, 0.02, None, f"CHECK-{t_start}")
        ok("成行で建てて約定を検知", r is not None and abs(broker.position()[0] - r["sz"]) < 1e-9,
           f"{r and r['sz']} BTC @ {r and r['entry']:,.1f}")
        ok("同じ合図の二度目は止める", g.open_position(1, sz, px, 0.02, None, f"CHECK-{t_start}") is None)
        stops = g._stops()
        ok("損切り注文が取引所にある（1つ）", len(stops) == 1, f"{stops}")
        ok("損切りの値段が想定どおり（建値の2%下）", abs(stops[0] / (r["entry"] * 0.98) - 1) < 0.001,
           f"{stops[0]:,.1f}")
        liq = broker.liquidation_px()
        ok("清算価格が損切りより遠い", liq is None or liq < stops[0], f"清算 {liq}")
        # 4. 追いかけ
        new_sl = r["entry"] * 0.985
        ok("損切りを動かす（追いかけ）", g.move_stop(new_sl, market.mid(), why="テストネット確認"))
        stops = g._stops()
        ok("新しい損切り1つだけ・古いのは消えた", len(stops) == 1 and abs(stops[0] / new_sl - 1) < 0.001, f"{stops}")
        ok("損が大きくなる方には動かさない", not g.move_stop(r["entry"] * 0.97, market.mid()))
        # 5. 起動し直し
        halts_before = len(g.st["halts"])
        g = mk()
        g.audit()
        ok("起動し直してもポジション・計画・損切りがそのまま",
           broker.position()[0] > 0 and g.st["plan"] and abs(g._stops()[0] / new_sl - 1) < 0.001)
        ok("起動し直しで停止が増えない", len(g.st["halts"]) == halts_before and g.kill_mode() == NORMAL)
        # 6. 損切りが消えたら置き直す
        for o in broker.open_orders():
            with broker.gate():
                broker.ex.cancel(broker.coin, o["oid"])
        ok("損切りを消した", not g._stops())
        g.audit()
        if not g._stops() and broker.position()[0]:
            g._flatten("損切りを置き直せなかったので、すぐ閉じる")   # 安全管理部が閉じていなければ、ここで閉じる
        ok("見回りが損切りを置き直した", len(g._stops()) == 1, f"{g._stops()}")
    finally:
        # 7. 決済（必ず。途中で失敗しても）
        if broker.position()[0]:
            g._flatten("テストネットでの動作確認の終わり")
        if broker.position()[0] == 0 and broker.open_orders():
            with broker.gate():
                broker.cancel_all()
    time.sleep(5)
    # 取引所に、新しくつなぎ直して確かめる（手元の記録ではなく、取引所の今の状態）
    fresh = make_broker()
    pos, _ = fresh.position()
    ok("決済してポジションが無い（取引所で再確認）", pos == 0, f"{pos}")
    left = fresh.open_orders()
    ok("未約定の注文が残っていない（取引所で再確認）", not left, f"{left}")
    eq1 = broker.equity()
    tp = broker.trading_pnl(t_start)
    ok("取引所の約定から数えた取引の損益と、資金の増減が合う", abs(tp - (eq1 - eq0)) < 0.01,
       f"取引の損益 {tp:+.4f} / 資金の増減 {eq1 - eq0:+.4f} USD")
    closed = [json.loads(x) for x in open(os.path.join(state, "safety_log.jsonl"), encoding="utf-8")
              if '"pnl"' in x]
    ok("決済の損益が監査記録に残る", bool(closed), f"{closed[-1]['msg'] if closed else ''}")


if __name__ == "__main__":
    try:
        main()
    finally:
        bad = [r for r in results if not r[1]]
        print(f"\n結果: {len(results) - len(bad)}/{len(results)} 通過")
        raise SystemExit(1 if bad or not results else 0)
