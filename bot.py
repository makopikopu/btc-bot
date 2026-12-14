"""BTCパーペチュアル 自動売買ボット（HyperLiquid）

  python bot.py                 # ペーパー取引（お金は動かない）。価格は HyperLiquid 本番から取る
  python bot.py --live          # 実際に注文する。config.json の network（testnet / mainnet）に出す

実際に注文するときは、環境変数に入れる（ファイルには書かない）:
  HL_SECRET_KEY       APIウォレット（出金できない鍵）の秘密鍵
  HL_ACCOUNT_ADDRESS  本体ウォレットのアドレス
任意:
  DISCORD_WEBHOOK_URL 通知先

止めたいとき: python safety.py stop（新しく建てなくなる。持っているポジションと、
取引所に置いた損切り・利確はそのまま）。解除は python safety.py resume。
"""
import argparse
import csv
import json
import logging
import math
import os
import time
from datetime import datetime, timezone

import pandas as pd
import requests

from safety import Limits, SafetyGuard
from strategy import ZoneTracker

log = logging.getLogger("bot")

DEFAULT_CONFIG = {
    "network": "testnet",      # testnet / mainnet（--live のときの注文先）
    "coin": "BTC",
    "tf": "4h",                # 4時間足（2020〜2026年の検証で、1時間足は売買が多すぎて手数料で負けた）
    "trigger": "close",        # close: 足が確定した終値で判断（GitHub で5分おきに動かすのに向く）/ touch
    "pivot_k": 3,
    "init_n": 20,
    "stop_pct": 0.02,
    "rr": 2.0,
    "exit": "trail",           # trail: 利確を置かず、損切りを直近 trail_n 本の安値（高値）まで追いかけて動かす / fixed: 損切り stop_pct・利確 stop_pct×rr
    "trail_n": 10,
    "risk": 0.01,              # 1回の損失 = 資金のこの割合（まず1%で堅実に。勝ちが続いたら資金を足す）
    "max_lev": 5,              # レバレッジ5倍（分離マージン。急変でも失うのは証拠金まで）
    "daily_loss_limit": 0.04,  # その日の損失がこれを超えたら、その日はもう建てない
    "min_notional": 11,        # HyperLiquid の最小注文は $10
    "poll_sec": 5,
    "max_chase": 0.005,        # タッチ判定で、線からこれ以上離れていたら入らない
    "paper_equity": 130,       # 約2万円
    "history_bars": 500,
    "level_approval": "auto",
    "settings_path": "settings.json",  # 本社ページから申請された設定（安全管理部が検査してから使う）
    "require_state": False,    # 本番（GitHub）では True: 安全管理部の状態ファイルが無ければ止める  # auto: 提案を通知して自動で使う / manual: 決裁してから使う（今後作る）
}


class Bot:
    def __init__(self, cfg, market, broker, notify=print, state_dir="."):
        self.cfg, self.m, self.notify = cfg, market, notify
        # 注文はすべて安全管理部（safety.py）を通す。ボットは取引所に直接注文しない
        self.guard = SafetyGuard(broker, Limits(risk=cfg["risk"], max_lev=cfg["max_lev"],
                                                daily_loss=cfg["daily_loss_limit"],
                                                loss_run_rest=cfg.get("loss_run_rest", 2),
                                                max_drawdown=cfg.get("max_drawdown", 0.20)),
                                 state_dir, notify, market.now_ms,
                                 require_state=cfg.get("require_state", False))
        # ボットが持つのは読み取り専用の窓口だけ。注文は self.guard を通すしかない
        self.b = self.guard.readonly()
        # 設定（settings.json）は安全管理部が検査して、承認した値だけを使う
        sp = cfg.get("settings_path")
        if sp and os.path.exists(sp):
            with open(sp, encoding="utf-8") as f:
                ok = self.guard.review_settings(json.load(f))
            cfg.update(risk=ok["risk_pct"] / 100, max_lev=ok["max_leverage"], stop_pct=ok["stop_pct"] / 100,
                       rr=ok["rr"], daily_loss_limit=ok["daily_loss_pct"] / 100, trigger=ok["trigger"])
        self.zt = ZoneTracker(cfg["trigger"], cfg["pivot_k"], cfg["init_n"])
        self.last_bar = None
        self.cooldown_until_bar = None   # 決済した足の間は建て直さない
        self.pos_side = 0
        self.pos_info = {}
        self.trades_path = os.path.join(state_dir, "trades.csv")
        self.state_path = os.path.join(state_dir, "bot_state.json")
        self.last_check_ms = None

    # ---------- 起動 ----------
    def start(self):
        bars = self.m.closed_candles(self.cfg["tf"], self.cfg["history_bars"])
        n0 = self.cfg["init_n"]
        self.zt.seed(bars.high.values[:n0], bars.low.values[:n0])
        for _, r in bars.iloc[n0:].iterrows():
            self.zt.update(r.open, r.high, r.low, r.close)
        self.last_bar = bars.index[-1]
        sz, entry = self.b.position()
        if sz:
            self.pos_side = 1 if sz > 0 else -1
            self.pos_info = dict(entry=entry, sz=abs(sz))
        self.guard.audit()  # 損切りが無ければ安全管理部が置き直す
        self.notify(f"起動しました（{self.cfg['tf']}・{self.cfg['trigger']}）。線: {self._lv()}")

    # ---------- GitHub 用: 起動 → 1回分の処理 → 保存して終わる ----------
    def run_once(self):
        """5分おきに起動される形。前回どこまで処理したかを bot_state.json から読み、
        線はその足までを並べ直して作る（毎回同じ足から同じ線になる）。新しい足だけを処理して保存する。"""
        st = {}
        if os.path.exists(self.state_path):
            with open(self.state_path) as f:
                st = json.load(f)
        last = pd.Timestamp(st["last_bar"]) if st.get("last_bar") else None
        bars = self.m.closed_candles(self.cfg["tf"], self.cfg["history_bars"])
        hist = bars if last is None else bars[bars.index <= last]
        n0 = self.cfg["init_n"]
        self.zt.seed(hist.high.values[:n0], hist.low.values[:n0])
        for _, r in hist.iloc[n0:].iterrows():
            self.zt.update(r.open, r.high, r.low, r.close)
        self.last_bar = hist.index[-1]
        self.cooldown_until_bar = pd.Timestamp(st["cooldown_until_bar"]) if st.get("cooldown_until_bar") else None
        self.pos_side = st.get("pos_side", 0)
        self.pos_info = st.get("pos_info", {})
        self.last_check_ms = st.get("last_check_ms")
        if last is None:
            self.notify(f"初めて起動しました（{self.cfg['tf']}・{self.cfg['trigger']}）。線: {self._lv()}")
        self.step()
        with open(self.state_path, "w") as f:
            json.dump({"last_bar": str(self.last_bar),
                       "cooldown_until_bar": str(self.cooldown_until_bar) if self.cooldown_until_bar is not None else None,
                       "pos_side": self.pos_side, "pos_info": self.pos_info,
                       "last_check_ms": self.last_check_ms, "lines": self.zt.state()}, f, ensure_ascii=False)

    def _lv(self):
        s = self.zt.state()
        f = lambda v: "空き" if v is None else f"${v:,.0f}"
        return f"ショート {f(s['L'])}割れ / ロング {f(s['U'])}奪回"

    # ---------- 1回分の処理 ----------
    def step(self):
        self._position_check()
        self.guard.audit()

        # 確定した新しい足
        bars = self.m.closed_candles(self.cfg["tf"], 48)  # 起動が遅れても、取りこぼした足をまとめて処理する
        new = bars[bars.index > self.last_bar]
        for t, r in new.iterrows():
            if self.cfg["trigger"] == "close" and self._can_enter(t):
                side, lvl = self.zt.entry_signal(r.high, r.low, r.close)
                if side:
                    self._enter(side, lvl, why=f"終値 ${r.close:,.0f}", bars=bars[bars.index <= t])
            before = self._lv()
            if self.zt.update(r.open, r.high, r.low, r.close):
                # 今は自動承認。慣れてきたら level_approval を "manual" にして決裁する形に切り替える
                self.notify(f"🗂 線の提案（自動承認）: {self._lv()}\n   変更前: {before}")
            self.last_bar = t

        # タッチ判定は今の価格で
        if self.cfg["trigger"] == "touch" and self._can_enter(None):
            px = self.m.mid()
            side, lvl = self.zt.entry_signal(px, px, px)
            if side and abs(px / lvl - 1) > self.cfg["max_chase"]:
                # 起動直後や急な動きで、線からもう離れている → 追いかけない
                self.zt.disarm(side)
                self.notify(f"線 ${lvl:,.0f} から {abs(px / lvl - 1):.1%} 離れているので見送り（追いかけない）")
            elif side:
                self._enter(side, lvl, why=f"価格 ${px:,.0f} が線にタッチ", bars=bars)

        # 損切りを追いかける（確定した足の安値・高値まで。利益を守る方にだけ動く）
        if self.cfg["exit"] == "trail" and self.pos_side and len(bars):
            lvl = self._trail_level(self.pos_side, bars)
            if lvl is not None:
                self.guard.move_stop(lvl, self.m.mid(), why=f"直近{self.cfg['trail_n']}本の{'安値' if self.pos_side == 1 else '高値'}")

    def _trail_level(self, side, bars):
        w = bars.tail(self.cfg["trail_n"])
        if len(w) < self.cfg["trail_n"]:
            return None
        return float(w.low.min()) if side == 1 else float(w.high.max())

    def _can_enter(self, bar_t):
        """bar_t: 終値判定のときはその足の開始時刻。タッチ判定のときは None（今つくられている足）"""
        if self.pos_side or self.guard.kill_mode() != "normal" or self.guard.st["day_halted"]:
            return False
        if self.cooldown_until_bar is not None:
            ref = bar_t if bar_t is not None else self.last_bar + _tf_delta(self.cfg["tf"])
            if ref <= self.cooldown_until_bar:
                return False
        return True

    # ---------- 建てる ----------
    def _enter(self, side, lvl, why, bars=None):
        c = self.cfg
        eq = self.b.equity()
        px = self.m.mid()
        stop_pct, rr = c["stop_pct"], c["rr"]
        if c["exit"] == "trail":
            t = self._trail_level(side, bars) if bars is not None else None
            if t is None:
                self.notify("足が足りないので、損切りの位置が決められず見送り")
                return
            # 損切りは直近の安値（高値）。0.5%〜5%の範囲に収める（安全管理部の決まり）
            stop_pct, rr = min(max((px - t) * side / px, 0.005), 0.05), None
        sz = self.guard.size_for(px, stop_pct)  # 量は安全管理部が手数料・滑り込みで計算する
        self.zt.disarm(side)
        if sz * px < c["min_notional"]:
            self.notify(f"資金が少なく最小注文に届かないので見送り（{sz * px:.1f} USD）")
            return
        intent = f"{'L' if side == 1 else 'S'}-{lvl:.1f}-{self.last_bar}"
        r = self.guard.open_position(side, sz, px, stop_pct, rr, intent)
        if r is None:
            return
        self.pos_side = side
        # 損益の出発点は、安全管理部が注文を出す前に記録した値にそろえる（建てる手数料なども損益に入る）
        g = self.guard.st.get("plan") or {}
        before = g.get("tpnl_before") if g.get("tpnl_before") is not None else self.guard.trade_pnl()
        self.pos_info = dict(entry=r["entry"], sz=r["sz"], level=lvl, t=self.m.now_ms(),
                             eq_before=g.get("eq_before") or eq, tpnl_before=before)
        name = "ロング" if side == 1 else "ショート"
        tp = f"利確 ${r['tp']:,.0f}" if r.get("tp") else "利確なし（損切りを追いかけます）"
        self.notify(f"📈 {name} {r['sz']:.5f} BTC @ ${r['entry']:,.0f}（{why}）"
                    f"損切り ${r['sl']:,.0f} / {tp}")

    # ---------- 決済の検知 ----------
    def _position_check(self):
        if hasattr(self.b, "check"):  # ペーパー取引は手元で発動させる
            rng = None
            if self.last_check_ms and hasattr(self.m, "range_since"):
                rng = self.m.range_since(self.last_check_ms)  # 前回から今までの高値・安値
            self.b.check(*rng) if rng else self.b.check()
            self.last_check_ms = self.m.now_ms()
        if not self.pos_side:
            return
        sz, _ = self.b.position()
        if sz:
            return
        # 取引所で損切りか利確が発動して、ポジションがなくなった
        self.guard.audit()  # 残った片方の注文は安全管理部が消す
        eq = self.b.equity()
        tp, before = self.guard.trade_pnl(), self.pos_info.get("tpnl_before")
        # 取引の損益が取れれば、持っている間の入金・出金を除いて数える
        pnl = tp - before if tp is not None and before is not None else eq - self.pos_info.get("eq_before", eq)
        self.notify(f"{'✅ 利益で決済' if pnl > 0 else '❌ 損失で決済'}  損益 {pnl:+.2f} USD / 資金 {eq:,.2f} USD")
        self._record(pnl, eq)
        self.pos_side = 0
        # 決済が起きた足（今つくられている足）の間は建て直さない
        self.cooldown_until_bar = self.last_bar + _tf_delta(self.cfg["tf"])

    def _record(self, pnl, eq):
        new = not os.path.exists(self.trades_path)
        with open(self.trades_path, "a", newline="") as f:
            w = csv.writer(f)
            if new:
                w.writerow(["closed_at", "side", "entry", "size", "pnl_usd", "equity"])
            w.writerow([datetime.fromtimestamp(self.m.now_ms() / 1000, timezone.utc).isoformat(),
                        "long" if self.pos_side == 1 else "short", round(self.pos_info["entry"], 1),
                        self.pos_info["sz"], round(pnl, 2), round(eq, 2)])


def _tf_delta(tf):
    import pandas as pd
    return pd.Timedelta(tf)


def make_notifier():
    url = os.environ.get("DISCORD_WEBHOOK_URL")

    def notify(msg):
        log.info(msg)
        if url:
            try:
                requests.post(url, json={"content": msg}, timeout=10)
            except Exception as e:
                log.warning(f"通知に失敗: {e}")
    return notify


def load_config(path):
    cfg = dict(DEFAULT_CONFIG)
    if os.path.exists(path):
        with open(path) as f:
            cfg.update(json.load(f))
    return cfg


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--config", default="config.json")
    ap.add_argument("--live", action="store_true", help="実際に注文する（config の network に）")
    ap.add_argument("--once", action="store_true", help="1回分だけ処理して終わる（GitHub Actions 用）")
    ap.add_argument("--audit-only", action="store_true", help="安全管理部の見回りだけ（緊急ボタンの直後など）")
    ap.add_argument("--state", default=".", help="状態ファイルを置くフォルダ")
    a = ap.parse_args()
    os.makedirs(a.state, exist_ok=True)
    handlers = [logging.StreamHandler()]
    if not (a.once or a.audit_only):  # GitHub では画面の記録で足りる（状態のブランチを大きくしない）
        handlers.append(logging.FileHandler(os.path.join(a.state, "bot.log")))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", handlers=handlers)
    cfg = load_config(a.config)
    if cfg["level_approval"] != "auto":
        raise SystemExit("level_approval は今は auto だけ使えます（manual はこれから作ります）")

    from exchange import HLBroker, HLMarket, PaperBroker
    paper_path = os.path.join(a.state, "paper.json")
    if a.live:
        if cfg["network"] not in ("testnet", "mainnet"):
            raise SystemExit(f"network は testnet か mainnet だけです（{cfg['network']!r}）。書き間違いで本番に出ないように止めます")
        if cfg["network"] == "mainnet" and os.environ.get("OWNER_ALLOW_LIVE") != "yes":
            raise SystemExit("本番（mainnet）は、社長が GitHub に OWNER_ALLOW_LIVE=yes を置くまで動かしません")
        testnet = cfg["network"] == "testnet"
        market = HLMarket(testnet=testnet, coin=cfg["coin"])
        broker = HLBroker(os.environ["HL_SECRET_KEY"], os.environ["HL_ACCOUNT_ADDRESS"], testnet, cfg["coin"])
        log.info(f"実際に注文します: {cfg['network']}")
    else:
        market = HLMarket(testnet=False, coin=cfg["coin"])
        broker = PaperBroker(market, cfg["paper_equity"]).load(paper_path)
        log.info("ペーパー取引です（お金は動きません）")

    bot = Bot(cfg, market, broker, make_notifier(), state_dir=a.state)
    try:
        if a.audit_only:
            bot.guard.audit()
        elif a.once:
            bot.run_once()
        else:
            bot.start()
            while True:
                try:
                    bot.step()
                except Exception as e:
                    log.exception(f"エラー（続行します）: {e}")
                time.sleep(cfg["poll_sec"])
    finally:
        if not a.live:
            broker.save(paper_path)


if __name__ == "__main__":
    main()
