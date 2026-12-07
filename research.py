"""戦略探し。過去の1時間足で、エントリー・絞り込み・決済の組み合わせを比べる。

選ぶ期間（2020〜2023）と確かめる期間（2024〜）を分け、選ぶ期間だけで良いものを選んで、
確かめる期間の成績を見る（過去データへの合わせすぎを防ぐため）。

エントリー（足の終値で判定し、終値で入る）
  - donchian N : 終値が直前N本の最高値を上抜け → ロング、最安値を下抜け → ショート
  - zone       : 今のボットの型（strategy.ZoneTracker、終値判定）
絞り込み
  - none  : なし
  - trend : 日足の終値が日足EMA200より上ならロングだけ、下ならショートだけ（確定した日足だけ使う）
  - long  : ロングだけ
決済（損切りはすべて取引所に置く逆指値。足の終値ごとに置き直す前提）
  - fixed  : 損切り2%・利確4%（今のルール）
  - atr_rr : 損切り ATR×2、利確はその3倍
  - chand  : 損切り ATR×3 を、高値（安値）から後ろについて動かす。利確なし
  - dexit  : 損切りを直前M本の最安値（最高値）に動かす（M = N/2）。利確なし

使い方: python research.py   （data/btc_1h.csv が必要。fetch_data.py で取得）
"""
import argparse
import itertools

import numpy as np
import pandas as pd

from strategy import ZoneTracker

FEE_T, FEE_M, SLIP, FUND_H = 0.00045, 0.00015, 0.0005, 0.0000125
SPLIT = pd.Timestamp("2024-01-01", tz="UTC")


def load(csv, tf):
    df = pd.read_csv(csv, parse_dates=["time"]).set_index("time").sort_index()
    if tf != "1h":
        df = df.resample(tf, label="left", closed="left").agg(
            {"open": "first", "high": "max", "low": "min", "close": "last"}).dropna()
    return df


def atr(df, n=14):
    pc = df.close.shift()
    tr = pd.concat([df.high - df.low, (df.high - pc).abs(), (df.low - pc).abs()], axis=1).max(axis=1)
    return tr.rolling(n).mean()


def daily_trend(h1, idx, tf, n=200):
    """足の終わり（判定の時刻）までに確定している日足の、終値 - EMA の符号。"""
    d = h1.close.resample("1D").last().dropna()
    ema = d.ewm(span=n, adjust=False).mean()
    sig = np.sign(d - ema)
    sig.iloc[:n] = 0
    avail = pd.DataFrame({"t": d.index + pd.Timedelta("1D"), "s": sig.values})
    q = pd.DataFrame({"t": idx + pd.Timedelta(tf)})
    m = pd.merge_asof(q, avail, on="t", direction="backward")
    return m.s.fillna(0).to_numpy()


def run(df, trend, entry, n, filt, exit_, risk, tf, max_lev=5.0, eq0=100_000, m=None, trade_from=0):
    o, h, l, c = (df[x].to_numpy() for x in ("open", "high", "low", "close"))
    a = atr(df).to_numpy()
    hours = pd.Timedelta(tf).total_seconds() / 3600
    hh = pd.Series(h).rolling(n).max().shift().to_numpy()   # 直前N本（今の足を含まない）
    ll = pd.Series(l).rolling(n).min().shift().to_numpy()
    m = m or max(2, n // 2)
    xl = pd.Series(l).rolling(m).min().to_numpy()            # 今の足まで（終値の時点で確定）
    xh = pd.Series(h).rolling(m).max().to_numpy()
    zt = None
    start = max(n, m, 20) + 1
    if entry == "zone":
        zt = ZoneTracker("close", 3, 20)
        zt.seed(h[:start], l[:start])
    eq, pos, trades = eq0, None, []
    curve = np.full(len(df), np.nan)

    def close(px, why, i):
        nonlocal eq
        s, q = pos["side"], pos["qty"]
        fee = q * pos["entry"] * FEE_T + q * px * (FEE_M if why == "TP" else FEE_T)
        fund = -s * q * pos["entry"] * FUND_H * (i - pos["i"]) * hours
        pnl = q * (px - pos["entry"]) * s - fee + fund
        eq += pnl
        trades.append((df.index[pos["i"]], df.index[i], s, pnl, pnl / pos["risk_usd"]))

    for i in range(start, len(df)):
        done = False
        if pos is not None:                       # 1. 決済（損切りを先に＝悲観的）
            s = pos["side"]
            if (s == 1 and l[i] <= pos["sl"]) or (s == -1 and h[i] >= pos["sl"]):
                px = (min(pos["sl"], o[i]) if s == 1 else max(pos["sl"], o[i])) * (1 - s * SLIP)
                close(px, "SL", i); pos = None; done = True
            elif pos["tp"] and ((s == 1 and h[i] >= pos["tp"]) or (s == -1 and l[i] <= pos["tp"])):
                px = max(pos["tp"], o[i]) if s == 1 else min(pos["tp"], o[i])
                close(px, "TP", i); pos = None; done = True
            else:                                 # 損切りを動かす（有利な方にだけ）
                if exit_ == "chand":
                    pos["ext"] = max(pos["ext"], h[i]) if s == 1 else min(pos["ext"], l[i])
                    new = pos["ext"] - s * 3 * a[i]
                elif exit_ == "dexit":
                    new = xl[i] if s == 1 else xh[i]
                else:
                    new = pos["sl"]
                pos["sl"] = max(pos["sl"], new) if s == 1 else min(pos["sl"], new)

        if zt is not None:
            sig = zt.entry_signal(h[i], l[i], c[i])
            zt.update(o[i], h[i], l[i], c[i])
        if pos is None and not done and eq > 0 and not np.isnan(a[i]) and i >= trade_from:   # 2. エントリー
            side = None
            if entry == "donchian":
                if c[i] > hh[i]: side = 1
                elif c[i] < ll[i]: side = -1
            else:
                side = sig[0]
            if side is not None:
                if filt == "trend" and trend[i] != side: side = None
                elif filt == "long" and side != 1: side = None
            if side is not None:
                px = c[i] * (1 + side * SLIP)
                if exit_ == "fixed": dist = 0.02 * px
                elif exit_ == "atr_rr": dist = 2 * a[i]
                elif exit_ == "chand": dist = 3 * a[i]
                else: dist = abs(px - (xl[i] if side == 1 else xh[i]))
                dist = min(max(dist, 0.005 * px), 0.05 * px)   # 安全管理部の決まり（0.5〜5%）に合わせる
                qty = min(eq * risk / dist, eq * max_lev / px)
                tp = px + side * 2 * dist if exit_ == "fixed" else (px + side * 3 * dist if exit_ == "atr_rr" else None)
                pos = dict(side=side, entry=px, qty=qty, sl=px - side * dist, tp=tp, i=i, ext=px,
                           risk_usd=qty * dist)
        curve[i] = eq + (pos["qty"] * (c[i] - pos["entry"]) * pos["side"] if pos else 0)
    tr = pd.DataFrame(trades, columns=["open", "close", "side", "pnl", "R"])
    return pd.Series(curve, index=df.index).ffill().dropna(), tr


def stats(curve, tr, lo, hi):
    cv = curve[(curve.index >= lo) & (curve.index < hi)]
    if len(cv) < 2:
        return {}
    t = tr[(tr.close >= lo) & (tr.close < hi)]
    yrs = (cv.index[-1] - cv.index[0]).days / 365.25
    growth = cv.iloc[-1] / cv.iloc[0]
    dd = (cv / cv.cummax() - 1).min()
    gw, gl = t.pnl[t.pnl > 0].sum(), -t.pnl[t.pnl <= 0].sum()
    return dict(n=len(t), cagr=round((growth ** (1 / yrs) - 1) * 100, 1) if growth > 0 else -100.0,
                dd=round(dd * 100, 1), pf=round(gw / gl, 2) if gl else np.inf,
                win=round((t.pnl > 0).mean() * 100) if len(t) else 0,
                avgR=round(t.R.mean(), 2) if len(t) else 0)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--csv", default="data/btc_1h.csv")
    ap.add_argument("--risk", type=float, default=0.01)
    ap.add_argument("--out", default="results/research.csv")
    a = ap.parse_args()
    h1 = pd.read_csv(a.csv, parse_dates=["time"]).set_index("time").sort_index()
    lo, hi = h1.index[0], h1.index[-1] + pd.Timedelta("1h")
    rows = []
    for tf in ["1h", "4h", "1D"]:
        df = load(a.csv, tf)
        tr_sig = daily_trend(h1, df.index, tf)
        combos = [("zone", 20)] + [("donchian", n) for n in (20, 55)]
        for (entry, n), filt, exit_ in itertools.product(combos, ["none", "trend", "long"],
                                                          ["fixed", "atr_rr", "chand", "dexit"]):
            curve, tr = run(df, tr_sig, entry, n, filt, exit_, a.risk, tf)
            r = dict(tf=tf, entry=entry if entry == "zone" else f"don{n}", filt=filt, exit=exit_)
            for tag, (x, y) in {"all": (lo, hi), "train": (lo, SPLIT), "test": (SPLIT, hi)}.items():
                r.update({f"{tag}_{k}": v for k, v in stats(curve, tr, x, y).items()})
            rows.append(r)
            print(r, flush=True)
    res = pd.DataFrame(rows)
    res.to_csv(a.out, index=False)


if __name__ == "__main__":
    main()
