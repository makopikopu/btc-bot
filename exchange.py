"""取引所とのやり取り。

  HLMarket   … HyperLiquid の価格・ローソク足（キー不要）
  HLBroker   … HyperLiquid に実際に注文を出す（APIウォレットの秘密鍵が必要）
  PaperBroker… 注文を出したことにして手元で計算する（お金は動かない）

ボットは Market と Broker を組み合わせて使う。どれも同じ形のメソッドを持つ。
"""
import functools
import json
import math
import os
import time
from contextlib import contextmanager

import pandas as pd

INTERVAL_MS = {"1m": 60_000, "5m": 300_000, "15m": 900_000, "1h": 3_600_000, "4h": 14_400_000, "1d": 86_400_000}


def round_px(px, sz_decimals=5):
    """HyperLiquid の価格ルール: 有効数字5桁、小数は (6 - szDecimals) 桁まで"""
    return round(float(f"{px:.5g}"), 6 - sz_decimals)


def round_sz(sz, sz_decimals=5):
    f = 10 ** sz_decimals
    return math.floor(sz * f) / f


# ---------------- 注文の門（安全管理部だけが開けられる） ----------------
ORDER_METHODS = ("set_leverage", "market_open", "market_close", "place_tpsl", "replace_sl", "cancel_all")


def guarded(fn):
    """注文系の操作。安全管理部が門を開けているとき（with broker.gate():）しか動かない"""
    @functools.wraps(fn)
    def wrap(self, *a, **k):
        if not getattr(self, "_gate", 0):
            raise PermissionError(f"{fn.__name__}: 安全管理部を通さない注文は禁止です")
        return fn(self, *a, **k)
    return wrap


class Gated:
    _gate = 0

    @contextmanager
    def gate(self):
        """安全管理部（safety.py）だけが使う。ほかのプログラムから呼ばないこと（テストで検査している）"""
        self._gate += 1
        try:
            yield
        finally:
            self._gate -= 1


# ---------------- 起動のときの一時的な不調 ----------------
STARTUP_WAITS = (3, 6)   # やり直す前に待つ秒数（最大2回やり直す）


def _transient(e):
    """取引所の一時的な不調か（5xx の応答・つながらない・時間切れ）。4xx（こちらの間違い）は含めない"""
    code = getattr(e, "status_code", None)
    if isinstance(code, int):
        return code >= 500
    try:
        import requests
        return isinstance(e, (requests.ConnectionError, requests.Timeout))
    except ImportError:
        return False


def startup_call(fn, waits=None, sleep=time.sleep):
    """起動のときの読み込みだけに使う。一時的な不調なら少し待ってやり直す。注文には使わない"""
    waits = STARTUP_WAITS if waits is None else waits
    for i in range(len(waits) + 1):
        try:
            return fn()
        except Exception as e:
            if i == len(waits) or not _transient(e):
                raise
            print(f"取引所が一時的に応答しません（{e.__class__.__name__}）。{waits[i]}秒待ってやり直します（{i + 1}/{len(waits)}）")
            sleep(waits[i])


# ---------------- HyperLiquid ----------------
class HLMarket:
    def __init__(self, testnet=False, coin="BTC"):
        from hyperliquid.info import Info
        from hyperliquid.utils import constants
        self.base_url = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
        self.info = startup_call(lambda: Info(self.base_url, skip_ws=True))
        self.coin = coin

    def now_ms(self):
        return int(time.time() * 1000)

    def mid(self):
        return float(self.info.all_mids()[self.coin])

    def range_since(self, since_ms):
        """since_ms から今までの高値・安値（1分足）。ペーパー取引で、起動の合間の損切り・利確を判定する"""
        now = self.now_ms()
        if now - since_ms < 60_000:
            return None
        raw = self.info.candles_snapshot(self.coin, "1m", since_ms, now)
        if not raw:
            return None
        return max(float(c["h"]) for c in raw), min(float(c["l"]) for c in raw)

    def closed_candles(self, interval, n):
        """確定済みの足だけを返す（作りかけの最新足は除く）"""
        step = INTERVAL_MS[interval]
        end = self.now_ms()
        raw = self.info.candles_snapshot(self.coin, interval, end - step * (n + 2), end)
        df = pd.DataFrame({
            "time": pd.to_datetime([c["t"] for c in raw], unit="ms", utc=True),
            "open": [float(c["o"]) for c in raw], "high": [float(c["h"]) for c in raw],
            "low": [float(c["l"]) for c in raw], "close": [float(c["c"]) for c in raw],
        }).set_index("time")
        cutoff = pd.Timestamp(end - step, unit="ms", tz="UTC")
        return df[df.index <= cutoff].tail(n)


class HLBroker(Gated):
    """APIウォレット（出金できない鍵）で注文する。account_address は本体ウォレットのアドレス。"""

    def __init__(self, secret_key, account_address, testnet=False, coin="BTC"):
        import eth_account
        from hyperliquid.exchange import Exchange
        from hyperliquid.utils import constants
        base = constants.TESTNET_API_URL if testnet else constants.MAINNET_API_URL
        wallet = eth_account.Account.from_key(secret_key)
        self.ex = startup_call(lambda: Exchange(wallet, base, account_address=account_address))
        self.info = self.ex.info
        self.addr = account_address
        self.coin = coin
        meta = startup_call(self.info.meta)
        self.szd = next(a["szDecimals"] for a in meta["universe"] if a["name"] == coin)

    def equity(self):
        return float(self.info.user_state(self.addr)["marginSummary"]["accountValue"])

    def available(self):
        """新しく証拠金に使える額（引き出せる額）"""
        return float(self.info.user_state(self.addr)["withdrawable"])

    def liquidation_px(self):
        """持っているポジションの清算価格。持っていなければ None"""
        for p in self.info.user_state(self.addr)["assetPositions"]:
            pos = p["position"]
            if pos["coin"] == self.coin and float(pos["szi"]) != 0:
                lp = pos.get("liquidationPx")
                return float(lp) if lp else None
        return None

    def position(self):
        """(数量: ロングは+ / ショートは-, 建値)。持っていなければ (0, None)"""
        for p in self.info.user_state(self.addr)["assetPositions"]:
            pos = p["position"]
            if pos["coin"] == self.coin and float(pos["szi"]) != 0:
                return float(pos["szi"]), float(pos["entryPx"])
        return 0.0, None

    @guarded
    def set_leverage(self, lev):
        r = self.ex.update_leverage(int(lev), self.coin, is_cross=False)  # 分離マージン
        _check(r)

    @guarded
    def market_open(self, is_buy, sz):
        r = self.ex.market_open(self.coin, is_buy, round_sz(sz, self.szd), slippage=0.01)
        st = _check(r)[0]
        if "filled" not in st:
            raise RuntimeError(f"約定しませんでした: {st}")
        return float(st["filled"]["avgPx"]), float(st["filled"]["totalSz"])

    @guarded
    def market_close(self):
        return _check(self.ex.market_close(self.coin, slippage=0.01))

    @guarded
    def place_tpsl(self, close_is_buy, sz, sl_px, tp_px):
        """損切り（逆指値の成行）と利確（指値）を、決済専用の注文として取引所に置く。
        tp_px が None なら損切りだけ（損切りを追いかけて動かす決済のとき）"""
        sz = round_sz(sz, self.szd)
        orders = [self._sl_order(close_is_buy, sz, sl_px)]
        if tp_px is not None:
            tp_px = round_px(tp_px, self.szd)
            orders.append({"coin": self.coin, "is_buy": close_is_buy, "sz": sz, "limit_px": tp_px,
                           "reduce_only": True, "order_type": {"limit": {"tif": "Gtc"}}})
        st = _check(self.ex.bulk_orders(orders))
        for s in st:
            if "error" in s:
                raise RuntimeError(f"損切り・利確の注文が通りませんでした: {s}")
        return st

    def _sl_order(self, close_is_buy, sz, sl_px):
        sl_px = round_px(sl_px, self.szd)
        return {"coin": self.coin, "is_buy": close_is_buy, "sz": sz, "limit_px": sl_px, "reduce_only": True,
                "order_type": {"trigger": {"triggerPx": sl_px, "isMarket": True, "tpsl": "sl"}}}

    @guarded
    def replace_sl(self, close_is_buy, sz, sl_px):
        """損切りを動かす。先に新しい損切りを置き、置けたのを確かめてから古い損切りを消す
        （途中で失敗しても、損切りが1つも無い時間を作らない）"""
        old = [o["oid"] for o in self.open_orders() if o.get("isTrigger") and o.get("reduceOnly")]
        st = _check(self.ex.bulk_orders([self._sl_order(close_is_buy, round_sz(sz, self.szd), sl_px)]))
        for s in st:
            if "error" in s:
                raise RuntimeError(f"新しい損切りが通りませんでした: {s}")
        for oid in old:
            self.ex.cancel(self.coin, oid)
        return st

    def open_orders(self):
        return [o for o in self.info.frontend_open_orders(self.addr) if o["coin"] == self.coin]

    def trading_pnl(self, since_ms):
        """since_ms から今までの「取引の損益」（USD）。入金・出金は含まない。
        = 約定の実現損益 − 手数料 ＋ 資金調達料 ＋ 今の含み損益（口座全体）。
        形が想定と違う・多すぎて数えきれないときは例外（安全管理部は資金の増減で判断し直す）"""
        now = int(time.time() * 1000)
        fills = _all_since(lambda t: self.info.user_fills_by_time(self.addr, t, now), since_ms,
                           key=lambda f: f["tid"])
        total = 0.0
        for f in fills:
            if f.get("feeToken", "USDC") != "USDC":
                raise ValueError(f"USDC 以外の手数料（{f.get('feeToken')}）")
            total += float(f["closedPnl"]) - float(f["fee"])
        funding = _all_since(lambda t: self.info.user_funding_history(self.addr, t, now), since_ms,
                             key=lambda r: (r["time"], r["delta"].get("coin")))
        total += sum(float(r["delta"]["usdc"]) for r in funding)
        for p in self.info.user_state(self.addr)["assetPositions"]:
            total += float(p["position"]["unrealizedPnl"])
        if not math.isfinite(total):
            raise ValueError(f"取引の損益が数字でない（{total}）")
        return total

    def last_close_fill(self, since_ms):
        """since_ms から後の、決済の約定（BTC）の平均価格と最後の時刻。無ければ None。
        損切りの設定価格と実際の約定価格の差を記録するために使う（読むだけ）"""
        now = int(time.time() * 1000)
        fills = _all_since(lambda t: self.info.user_fills_by_time(self.addr, t, now), since_ms,
                           key=lambda f: f["tid"])
        close = [f for f in fills if f.get("coin") == self.coin and str(f.get("dir", "")).startswith("Close")]
        if not close:
            return None
        sz = sum(float(f["sz"]) for f in close)
        px = sum(float(f["px"]) * float(f["sz"]) for f in close) / sz if sz else float(close[-1]["px"])
        return px, max(int(f["time"]) for f in close)

    def net_flows(self, since_ms):
        """since_ms から今までの、先物の口座への入金 − 出金（USD）。取引の損益が取れないときの代わりに使う。
        数え方の分からない記録があれば例外（分からないまま判断しない。安全管理部は新しく建てるのを止める）。
        入ってくる額は正確に数え、出ていく額の手数料は数えない（数え違えても損失が大きく見える側にする）"""
        now = int(time.time() * 1000)
        recs = _all_since(lambda t: self.info.user_non_funding_ledger_updates(self.addr, t, now), since_ms,
                          key=lambda r: (r["time"], r.get("hash"), json.dumps(r.get("delta"), sort_keys=True)))
        me = self.addr.lower()
        total = 0.0
        for r in recs:
            d = r["delta"]
            kind = d.get("type")
            if kind == "deposit":
                total += float(d["usdc"])
            elif kind == "withdraw":
                total -= float(d["usdc"])
            elif kind == "accountClassTransfer":       # 現物の口座 ⇄ 先物の口座
                total += float(d["usdc"]) if d["toPerp"] else -float(d["usdc"])
            elif kind in ("internalTransfer", "subAccountTransfer"):
                if str(d.get("destination", "")).lower() == me:
                    total += float(d["usdc"])
                elif str(d.get("user", "")).lower() == me:
                    total -= float(d["usdc"])
                else:
                    raise ValueError(f"誰の送金か分からない記録: {kind}")
            else:
                raise ValueError(f"数え方の分からない入出金の記録: {kind}")
        if not math.isfinite(total):
            raise ValueError(f"入出金が数字でない（{total}）")
        return total

    @guarded
    def cancel_all(self):
        for o in self.open_orders():
            self.ex.cancel(self.coin, o["oid"])

    def open_orders_std(self):
        """安全管理部が読む共通の形: kind=sl/tp/entry, px, reduce_only"""
        out = []
        for o in self.open_orders():
            trig = o.get("isTrigger", False)
            ro = o.get("reduceOnly", False)
            kind = "sl" if trig and "Stop" in o.get("orderType", "") and ro else ("tp" if ro else "entry")
            px = float(o.get("triggerPx") or 0) if trig else float(o["limitPx"])
            out.append(dict(kind=kind, px=px, reduce_only=ro))
        return out


def _all_since(fetch, since_ms, key, max_pages=50):
    """時刻で区切って返す記録を、since_ms から全部集める（1回に返る数に上限があるため、続きを取り直す）"""
    out, seen, t = [], set(), since_ms
    for _ in range(max_pages):
        page = fetch(t)
        if not isinstance(page, list):
            raise ValueError(f"記録の形がおかしい: {str(page)[:200]}")
        new = [r for r in page if key(r) not in seen]
        if not new:
            return out
        for r in new:
            seen.add(key(r))
        out += new
        t = max(r["time"] for r in page)   # 同じ時刻の記録の取りこぼしを防ぐため、最後の時刻から取り直す
    raise RuntimeError("記録が多すぎて数えきれません")


def _check(r):
    if not isinstance(r, dict) or r.get("status") != "ok":
        raise RuntimeError(f"取引所エラー: {r}")
    data = r.get("response", {}).get("data", {})
    return data.get("statuses", [])


# ---------------- ペーパー取引 ----------------
class PaperBroker(Gated):
    """手元で約定を計算する。check() を価格を見るたびに呼ぶと、損切り・利確が発動する。"""

    def __init__(self, market, equity=1000.0, taker_fee=0.00045, maker_fee=0.00015, slip=0.0005):
        self.m = market
        self.cash = equity
        self.taker, self.maker, self.slip = taker_fee, maker_fee, slip
        self.sz = 0.0
        self.entry = None
        self.orders = []  # dict(kind=sl/tp, px)
        self.fills = []
        self.pnl_log = []   # [時刻, 取引の損益]（手数料はマイナス）。入金・出金はここに入らない
        self.flow_log = []  # [時刻, 入金（プラス）・出金（マイナス）]
        self.lev = 10
        self.maint = 0.0125  # 維持証拠金率（BTC は最大40倍 → 1/80）

    def equity(self):
        px = self.m.mid()
        return self.cash + (self.sz * (px - self.entry) if self.sz else 0)

    def position(self):
        return self.sz, self.entry

    @guarded
    def set_leverage(self, lev):
        self.lev = lev

    def available(self):
        used = abs(self.sz) * self.entry / self.lev if self.sz else 0
        return self.equity() - used

    def liquidation_px(self):
        if not self.sz:
            return None
        side = 1 if self.sz > 0 else -1
        return self.entry * (1 - side * (1 / self.lev - self.maint))

    @guarded
    def market_open(self, is_buy, sz):
        px = self.m.mid() * (1 + self.slip if is_buy else 1 - self.slip)
        self.sz = sz if is_buy else -sz
        self.entry = px
        self.cash -= sz * px * self.taker
        self.pnl_log.append([self.m.now_ms(), -sz * px * self.taker])
        self.fills.append(dict(t=self.m.now_ms(), kind="open", px=px, sz=self.sz))
        return px, sz

    def _close(self, px, fee, kind):
        pnl = self.sz * (px - self.entry) - abs(self.sz) * px * fee
        self.cash += pnl
        self.pnl_log.append([self.m.now_ms(), pnl])
        self.fills.append(dict(t=self.m.now_ms(), kind=kind, px=px, sz=-self.sz))
        self.sz, self.entry, self.orders = 0.0, None, []

    @guarded
    def market_close(self):
        if self.sz:
            px = self.m.mid() * (1 - self.slip if self.sz > 0 else 1 + self.slip)
            self._close(px, self.taker, "close")

    @guarded
    def place_tpsl(self, close_is_buy, sz, sl_px, tp_px):
        self.orders = [dict(kind="sl", px=sl_px)] + ([dict(kind="tp", px=tp_px)] if tp_px is not None else [])

    @guarded
    def replace_sl(self, close_is_buy, sz, sl_px):
        self.orders = [o for o in self.orders if o["kind"] != "sl"] + [dict(kind="sl", px=sl_px)]

    def open_orders(self):
        return list(self.orders)

    def open_orders_std(self):
        return [dict(kind=o["kind"], px=o["px"], reduce_only=True) for o in self.orders]

    @guarded
    def cancel_all(self):
        self.orders = []

    def trading_pnl(self, since_ms):
        """since_ms から今までの取引の損益（実現＋含み）。入金・出金は含まない"""
        real = sum(v for t, v in self.pnl_log if t >= since_ms)
        return real + (self.sz * (self.m.mid() - self.entry) if self.sz else 0.0)

    def deposit(self, usd):
        """入金（マイナスなら出金）。ペーパー取引とテストのため"""
        self.cash += usd
        self.flow_log.append([self.m.now_ms(), usd])

    def last_close_fill(self, since_ms):
        """since_ms から後の、最後の決済の約定価格と時刻。無ければ None"""
        close = [f for f in self.fills if f["kind"] != "open" and f["t"] >= since_ms]
        return (close[-1]["px"], close[-1]["t"]) if close else None

    def net_flows(self, since_ms):
        """since_ms から今までの入金 − 出金（USD）"""
        return sum(v for t, v in self.flow_log if t >= since_ms)

    # GitHub では毎回起動し直すので、ペーパー取引の口座をファイルに保存する
    _KEEP = ("cash", "sz", "entry", "orders", "lev", "pnl_log", "flow_log")

    def save(self, path):
        with open(path, "w") as f:
            json.dump({k: getattr(self, k) for k in self._KEEP}, f)

    def load(self, path):
        if os.path.exists(path):
            with open(path) as f:
                for k, v in json.load(f).items():
                    if k in self._KEEP:
                        setattr(self, k, v)
        return self

    def check(self, high=None, low=None):
        """価格（または直近の高値・安値）で損切り・利確に届いたか見る。損切りを先に判定。"""
        if not self.sz or not self.orders:
            return
        px = self.m.mid()
        high = px if high is None else high
        low = px if low is None else low
        long = self.sz > 0
        for o in sorted(self.orders, key=lambda o: o["kind"] != "sl"):
            if o["kind"] == "sl" and (low <= o["px"] if long else high >= o["px"]):
                fill = o["px"] * (1 - self.slip if long else 1 + self.slip)
                return self._close(fill, self.taker, "SL")
            if o["kind"] == "tp" and (high >= o["px"] if long else low <= o["px"]):
                return self._close(o["px"], self.maker, "TP")
