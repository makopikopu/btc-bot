"""BTCパーペチュアル ブレイクアウト手法のバックテスト。

手法（会社ごっこアプリ v2〜v4 の型を機械化したもの）
  - ショートの線 L = いちばん新しい安値（確定したスイング安値）
  - ロングの線 U = 直前に割れた線
  - L を下抜け → ショート。その後 U ← 古い L、L は次の安値が確定するまで空き
  - U を上抜け → ロング。その後 L ← 古い U、U は次の高値が確定するまで空き
  - 線の内側（ゾーン内）に戻ってから再度ブレイクしたときだけ入る（追いかけない）
  - 損切り・利確は建値からの固定%（または ATR 連動）。注文は取引所に置く前提

比べるもの
  - trigger: touch（ヒゲで触れたら）/ close（足の終値で抜けたら）
  - stop:    fixed（2%固定）/ atr（ATR×倍率）
  - risk:    1回の損失を資金の何%にするか
  - 比較用の定番: donchian（直近N本の最高値・最安値ブレイク）

使い方:
    python backtest.py                 # data/btc_1h.csv で全パターンを比較
    python backtest.py --tf 4h --csv data/xxx.csv
"""
import argparse
import itertools
from dataclasses import dataclass, asdict

import numpy as np
import pandas as pd

from strategy import ZoneTracker


# ---------- 設定 ----------
@dataclass
class Params:
    name: str = "zone"
    tf: str = "1h"              # 判定に使う足
    trigger: str = "touch"      # touch / close
    stop_mode: str = "fixed"    # fixed / atr
    stop_pct: float = 0.02      # fixed のときの損切り幅
    rr: float = 2.0             # 利確 = 損切り幅 × rr（2%→4%）
    atr_len: int = 14
    atr_mult: float = 1.5
    pivot_k: int = 3            # 左右k本より低い（高い）足をスイング安値（高値）とみなす
    init_n: int = 20            # 最初の線 / donchian の本数
    risk: float = 0.02          # 1回の損失 = 資金のこの割合
    max_lev: float = 40.0
    taker_fee: float = 0.00045  # HyperLiquid 基本料率（成行・逆指値）
    maker_fee: float = 0.00015  # 指値（利確）
    slip: float = 0.0005        # 成行・逆指値で約定がずれる分
    funding_per_h: float = 0.0000125  # 1時間あたり。ロングが払い、ショートが受け取る（概算）
    start_equity: float = 100_000


# ---------- データ ----------
def load(csv, tf):
    df = pd.read_csv(csv, parse_dates=["time"]).set_index("time").sort_index()
    if tf != "1h":
        df = df.resample(tf, label="left", closed="left").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    return df


def atr(df, n):
    pc = df.close.shift()
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


# ---------- 本体 ----------
def run(df, p: Params):
    o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
    a = atr(df, p.atr_len).to_numpy()
    hours = pd.Timedelta(p.tf).total_seconds() / 3600
    n = len(df)

    eq = p.start_equity
    curve = np.full(n, np.nan)
    trades = []
    pos = None  # dict(side, entry, qty, sl, tp, i)

    start = max(p.init_n, p.atr_len)
    zt = ZoneTracker(p.trigger, p.pivot_k, p.init_n)
    zt.seed(h[:start], l[:start])

    def broke_down(i, lvl):
        return lvl is not None and (l[i] < lvl if p.trigger == "touch" else c[i] < lvl)

    def broke_up(i, lvl):
        return lvl is not None and (h[i] > lvl if p.trigger == "touch" else c[i] > lvl)

    for i in range(start, n):
        # --- 1. 持っているポジションの決済（損切りを先に判定＝悲観的） ---
        exited = False
        if pos is not None and pos["i"] < i:
            exit_px = None
            if pos["side"] == -1:
                if h[i] >= pos["sl"]:
                    exit_px, why = max(pos["sl"], o[i]) * (1 + p.slip), "SL"
                elif l[i] <= pos["tp"]:
                    exit_px, why = min(pos["tp"], o[i]), "TP"
            else:
                if l[i] <= pos["sl"]:
                    exit_px, why = min(pos["sl"], o[i]) * (1 - p.slip), "SL"
                elif h[i] >= pos["tp"]:
                    exit_px, why = max(pos["tp"], o[i]), "TP"
            if exit_px is not None:
                eq += close_pos(pos, exit_px, why, i, p, hours, trades, df)
                pos = None
                exited = True  # 同じ足では建て直さない（足の中の順番がわからないため）

        # --- 2. エントリー（この足が始まる前の線で判定） ---
        if pos is None and not exited and eq > 0 and not np.isnan(a[i]):
            side = entry_px = None
            if p.name == "donchian":
                dL, dU = l[i - p.init_n:i].min(), h[i - p.init_n:i].max()
                if broke_down(i, dL):
                    side, lvl = -1, dL
                elif broke_up(i, dU):
                    side, lvl = 1, dU
            else:
                side, lvl = zt.entry_signal(h[i], l[i], c[i])
            if side is not None:
                if p.trigger == "touch":
                    base = min(lvl, o[i]) if side == -1 else max(lvl, o[i])
                else:
                    base = c[i]
                entry_px = base * (1 - side * p.slip)
                s = p.stop_pct if p.stop_mode == "fixed" else p.atr_mult * a[i - 1] / entry_px
                notional = min(eq * p.risk / s, eq * p.max_lev)
                pos = dict(side=side, entry=entry_px, qty=notional / entry_px, s=s,
                           sl=entry_px * (1 - side * s), tp=entry_px * (1 + side * s * p.rr),
                           i=i, t=df.index[i])
                # 入った足のうちに損切りに届いていたら損切り（悲観的）
                if p.trigger == "touch":
                    hit = h[i] >= pos["sl"] if side == -1 else l[i] <= pos["sl"]
                    if hit:
                        eq += close_pos(pos, pos["sl"] * (1 - side * p.slip), "SL", i, p, hours, trades, df)
                        pos = None

        # --- 3. 線の更新（この足を見たあと） ---
        if p.name != "donchian":
            zt.update(o[i], h[i], l[i], c[i])

        # 含み損益込みの資金
        curve[i] = eq + (pos["qty"] * (c[i] - pos["entry"]) * pos["side"] if pos else 0)

    return pd.Series(curve, index=df.index).ffill().dropna(), pd.DataFrame(trades)


def close_pos(pos, px, why, i, p, hours, trades, df):
    side, qty = pos["side"], pos["qty"]
    gross = qty * (px - pos["entry"]) * side
    fee = qty * pos["entry"] * p.taker_fee + qty * px * (p.maker_fee if why == "TP" else p.taker_fee)
    held_h = (i - pos["i"]) * hours
    funding = -side * qty * pos["entry"] * p.funding_per_h * held_h
    pnl = gross - fee + funding
    trades.append(dict(open=pos["t"], close=df.index[i], side="long" if side == 1 else "short",
                       entry=round(pos["entry"], 1), exit=round(px, 1), why=why,
                       move_pct=round((px / pos["entry"] - 1) * 100 * side, 2), pnl=round(pnl, 0)))
    return pnl


# ---------- 集計 ----------
def stats(curve, tr, p):
    if curve.empty:
        return {}
    dd = (curve / curve.cummax() - 1).min()
    out = dict(trades=len(tr), final=round(curve.iloc[-1]), ret_pct=round((curve.iloc[-1] / p.start_equity - 1) * 100, 1),
               max_dd_pct=round(dd * 100, 1))
    if len(tr):
        w = tr.pnl > 0
        losses = (~w).astype(int)
        streak = losses.groupby((losses != losses.shift()).cumsum()).cumsum().max()
        gw, gl = tr.pnl[w].sum(), -tr.pnl[~w].sum()
        out.update(win_pct=round(w.mean() * 100, 1), pf=round(gw / gl, 2) if gl else np.inf,
                   max_loss_streak=int(streak))
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="data/btc_1h.csv")
    ap.add_argument("--tf", nargs="+", default=["1h", "4h"])
    ap.add_argument("--out", default="results")
    a = ap.parse_args()

    import os
    os.makedirs(a.out, exist_ok=True)
    rows, curves = [], {}
    for tf in a.tf:
        df = load(a.csv, tf)
        for name, trig, stop, risk in itertools.product(
                ["zone", "donchian"], ["touch", "close"], ["fixed", "atr"], [0.01, 0.02, 0.05, 0.10]):
            p = Params(name=name, tf=tf, trigger=trig, stop_mode=stop, risk=risk)
            curve, tr = run(df, p)
            key = f"{name}|{tf}|{trig}|{stop}|{int(risk*100)}%"
            rows.append(dict(strategy=name, tf=tf, trigger=trig, stop=stop, risk=f"{int(risk*100)}%",
                             **stats(curve, tr, p)))
            curves[key] = curve
            if not tr.empty:
                tr.to_csv(f"{a.out}/trades_{key.replace('|', '_').replace('%', 'pct')}.csv", index=False)
    res = pd.DataFrame(rows)
    res.to_csv(f"{a.out}/summary.csv", index=False)
    pd.DataFrame(curves).to_csv(f"{a.out}/equity.csv")
    with pd.option_context("display.width", 200, "display.max_rows", 200):
        print(res.to_string(index=False))


if __name__ == "__main__":
    main()
