"""BTCの過去の1時間足を取ってきて data/btc_1h.csv に保存する。

使い方:
    python fetch_data.py binance --start 2020-01   # Binance先物の月別データ（長い期間向け）
    python fetch_data.py hyperliquid               # HyperLiquidの直近（1時間足で最大5000本 ≒ 7か月）

どちらもAPIキーは不要。保存形式: time(UTC, ISO), open, high, low, close
"""
import argparse
import os
import io
import sys
import time
import zipfile
from datetime import datetime, timezone

import pandas as pd
import requests

OUT = "data/btc_1h.csv"


def fetch_hyperliquid(coin="BTC", interval="1h"):
    url = "https://api.hyperliquid.xyz/info"
    end = int(time.time() * 1000)
    rows = []
    # 1回で最大5000本。古い方へさかのぼって取れるだけ取る
    for _ in range(10):
        body = {"type": "candleSnapshot",
                "req": {"coin": coin, "interval": interval, "startTime": 0, "endTime": end}}
        r = requests.post(url, json=body, timeout=30)
        r.raise_for_status()
        data = r.json()
        if not data:
            break
        rows.extend(data)
        first = min(c["t"] for c in data)
        if first >= end:
            break
        end = first - 1
        if len(data) < 5000:
            break
    df = pd.DataFrame(rows)
    df = pd.DataFrame({
        "time": pd.to_datetime(df["t"], unit="ms", utc=True),
        "open": df["o"].astype(float), "high": df["h"].astype(float),
        "low": df["l"].astype(float), "close": df["c"].astype(float),
    })
    return df


def fetch_binance(start="2020-01", symbol="BTCUSDT"):
    s = datetime.strptime(start, "%Y-%m")
    now = datetime.now(timezone.utc)
    frames = []
    y, m = s.year, s.month
    while (y, m) < (now.year, now.month):
        url = (f"https://data.binance.vision/data/futures/um/monthly/klines/"
               f"{symbol}/1h/{symbol}-1h-{y}-{m:02d}.zip")
        r = requests.get(url, timeout=60)
        if r.status_code == 200:
            with zipfile.ZipFile(io.BytesIO(r.content)) as z:
                raw = z.read(z.namelist()[0]).decode()
            df = pd.read_csv(io.StringIO(raw), header=None)
            if not str(df.iloc[0, 0]).isdigit():  # 新しいファイルは見出し行あり
                df = df.iloc[1:]
            df = df.iloc[:, :5].astype(float)
            df.columns = ["t", "open", "high", "low", "close"]
            frames.append(df)
            print(f"  {y}-{m:02d} ok", file=sys.stderr)
        else:
            print(f"  {y}-{m:02d} skip ({r.status_code})", file=sys.stderr)
        m += 1
        if m > 12:
            y, m = y + 1, 1
    df = pd.concat(frames)
    df.insert(0, "time", pd.to_datetime(df.pop("t"), unit="ms", utc=True))
    return df


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("source", choices=["binance", "hyperliquid"])
    ap.add_argument("--start", default="2020-01")
    a = ap.parse_args()
    df = fetch_binance(a.start) if a.source == "binance" else fetch_hyperliquid()
    df = df.drop_duplicates("time").sort_values("time").reset_index(drop=True)
    os.makedirs(os.path.dirname(OUT) or ".", exist_ok=True)
    df.to_csv(OUT, index=False)
    print(f"saved {len(df)} bars: {df.time.iloc[0]} → {df.time.iloc[-1]} → {OUT}")


if __name__ == "__main__":
    main()
