"""安全管理部のテスト。わざと異常を起こして、資金が守られるか確かめる。  python test_safety.py

起こす異常
  通信断（注文の返事が来ない / 取引所に届かない）
  二重注文（同じ合図・ポジションが残っている・二重に約定した）
  損切り失敗（置けない / 置いたのに見当たらない / 決済もできない）
  GitHub停止（ボットが止まったまま価格が急変する）
  Claude の異常な線（遠すぎ・逆転・数字でない・実在しない価格・変えすぎ）
  資金管理（大きすぎる量・レバレッジ超え・損切りが逆側・日次損失）
"""
import os
import subprocess
import sys
import tempfile

from exchange import PaperBroker

HERE = os.path.dirname(os.path.abspath(__file__))
from safety import FLATTEN, HALT_NEW, HARD, NORMAL, Limits, SafetyGuard


class Mkt:
    def __init__(self, px=50000.0):
        self.px = px
        self.t = 1_765_000_000_000  # 固定の時刻（日付が変わらないように）

    def mid(self):
        return self.px

    def now_ms(self):
        return self.t


class Faulty(PaperBroker):
    """好きなところで失敗させられるペーパー取引所"""

    def __init__(self, m, **kw):
        super().__init__(m, equity=1000, **kw)
        self.fail = set()   # "open_lost": 約定したのに返事が消える / "open_down" / "tpsl" / "tpsl_silent" / "close" / "read"
        self.sent_opens = 0

    def _maybe(self, name):
        if name in self.fail:
            raise ConnectionError(f"わざと起こした障害: {name}")

    def equity(self):
        self._maybe("read")
        return super().equity()

    def position(self):
        self._maybe("read")
        return super().position()

    def open_orders_std(self):
        self._maybe("read")
        return super().open_orders_std()

    def market_open(self, is_buy, sz):
        self._maybe("open_down")
        self.sent_opens += 1
        r = super().market_open(is_buy, sz)
        if "open_lost" in self.fail:  # 注文は通ったが、返事が届かない
            raise TimeoutError("返事が届かない")
        return r

    def place_tpsl(self, *a):
        self._maybe("tpsl")
        if "tpsl_silent" in self.fail:  # エラーは出ないが、実は置かれていない
            return
        return super().place_tpsl(*a)

    def market_close(self):
        self._maybe("close")
        return super().market_close()


def setup(**lim):
    m = Mkt()
    b = Faulty(m)
    msgs = []
    g = SafetyGuard(b, Limits(**lim), tempfile.mkdtemp(), notify=msgs.append, now_ms=m.now_ms)
    return m, b, g, msgs


def open_ok(g, side=1, sz=None, intent="a"):
    # 資金1000ドル・損切り2% → 1%リスク（10ドル）に収まる量。手数料・滑り込みで約 0.0091 BTC
    if sz is None:
        sz = g.size_for(50000, 0.02)
    return g.open_position(side, sz, 50000, 0.02, 2, intent)


CASES = []


def case(f):
    CASES.append(f)
    return f


# ---------------- 資金管理 ----------------
@case
def 量が大きすぎたら建てない():
    m, b, g, _ = setup()
    assert open_ok(g, sz=0.05) is None          # 損切りで50ドル（5%）の損 → 上限1%を超える
    assert b.position()[0] == 0 and b.sent_opens == 0


@case
def レバレッジ上限を超えたら建てない():
    m, b, g, _ = setup(risk=0.05, max_lev=2)
    # 0.05 BTC = 2500ドル = 資金の2.5倍 > 2倍
    assert g.open_position(1, 0.05, 50000, 0.01, 2, "x") is None
    assert b.sent_opens == 0


@case
def 設定で上限を超える値を入れても丸められる():
    _, _, g, _ = setup(risk=0.5, max_lev=100, daily_loss=0.9)
    assert g.lim.risk == HARD["risk"] and g.lim.max_lev == HARD["max_lev"]
    assert g.lim.daily_loss == HARD["daily_loss"]


@case
def 損切りが逆側や狭すぎ広すぎなら建てない():
    _, _, g, _ = setup()
    assert not g.check_entry(1, 0.009, 50000, 51000, "a")[0]   # ロングの損切りが上
    assert not g.check_entry(1, 0.009, 50000, 49990, "a")[0]   # 0.02%（狭すぎ）
    assert not g.check_entry(1, 0.001, 50000, 40000, "a")[0]  # 20%（広すぎ）
    assert g.check_entry(1, 0.009, 50000, 49000, "a")[0]


@case
def 日次損失を超えたらその日は建てない():
    m, b, g, _ = setup(daily_loss=0.03)
    assert open_ok(g, intent="1")
    m.px = 48000                       # 損切り（49000）を割る
    b.check()
    trade_loss(b, m, 30)                # ほかの損も足して3%超えに
    g.audit()
    assert g.st["day_halted"]
    m.px = 50000
    assert open_ok(g, intent="2") is None


HOUR = 3_600_000


def at_jst(m, y, mo, d, h, mi=0):
    from datetime import datetime, timedelta, timezone
    m.t = int(datetime(y, mo, d, h, mi, tzinfo=timezone(timedelta(hours=9))).timestamp() * 1000)


def trade_loss(b, m, usd):
    """取引で usd だけ損した（入金・出金ではない）。ペーパー取引所の記録にも残す"""
    b.cash -= usd
    b.pnl_log.append([m.t, -usd])


def set_trade_equity(b, m, eq):
    """取引の損益で、資金が eq になった"""
    trade_loss(b, m, b.equity() - eq)


def lose_today(m, b, g, intent):
    """損切りで負けて、さらにほかの損も足して日次上限3%を超えさせる"""
    m.t += 11 * 60_000                   # 日をまたいで間が空いた後の様子見（10分）を過ぎてから
    m.px = 50000
    assert open_ok(g, intent=intent)
    m.px = 48000
    b.check()
    trade_loss(b, m, 30)
    m.px = 50000
    g.audit()


@case
def 日次停止は再起動しても解除されない():
    m, b, g, _ = setup(daily_loss=0.03)
    at_jst(m, 2026, 12, 8, 10)
    g.audit()
    lose_today(m, b, g, "1")
    assert g.st["day_halted"]
    g2 = SafetyGuard(b, Limits(daily_loss=0.03), g.dir, notify=lambda x: None, now_ms=m.now_ms)
    assert open_ok(g2, intent="2") is None


@case
def 日次停止は翌朝7時に自動で再開する():
    m, b, g, msgs = setup(daily_loss=0.03)
    at_jst(m, 2026, 12, 8, 10)
    g.audit()
    lose_today(m, b, g, "1")
    at_jst(m, 2026, 12, 9, 6, 59)        # 翌朝6時59分はまだ前の日
    g.audit()
    assert open_ok(g, intent="2") is None
    at_jst(m, 2026, 12, 9, 7, 0)
    g.audit()
    assert any("再開" in x for x in msgs)
    m.t += 11 * 60_000
    assert open_ok(g, intent="3")


@case
def 二日続けて日次上限なら社長が解除するまで止まる():
    m, b, g, msgs = setup(daily_loss=0.03)
    at_jst(m, 2026, 12, 8, 10)
    g.audit()
    lose_today(m, b, g, "1")
    at_jst(m, 2026, 12, 9, 8)
    g.audit()
    lose_today(m, b, g, "2")             # 2日目も上限
    assert g.kill_mode() == HALT_NEW and "2日続けて" in g.st["halts"][0]["reason"]
    at_jst(m, 2026, 12, 10, 8)           # 3日目の朝になっても
    g.audit()
    assert open_ok(g, intent="3") is None
    g.resume()
    m.t += 11 * 60_000
    assert open_ok(g, intent="4")


@case
def 一日空けば連続とは数えない():
    m, b, g, _ = setup(daily_loss=0.03)
    at_jst(m, 2026, 12, 8, 10)
    g.audit()
    lose_today(m, b, g, "1")
    at_jst(m, 2026, 12, 9, 8)
    g.audit()                            # 9日は負けなかった
    at_jst(m, 2026, 12, 10, 8)
    g.audit()
    lose_today(m, b, g, "2")
    assert g.kill_mode() == NORMAL and g.st["loss_streak"] == 1


@case
def 緊急停止は再起動しても残り理由と時刻がある():
    m, b, g, _ = setup()
    g.halt(HALT_NEW, "テストで止めた")
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms)
    assert g2.kill_mode() == HALT_NEW
    h = g2.st["halts"][0]
    assert h["reason"] == "テストで止めた" and h["at"].endswith("+09:00")
    m.t += 48 * HOUR
    g2.audit()                           # 日付が変わっても勝手に解除されない
    assert g2.kill_mode() == HALT_NEW
    g2.resume()
    assert g2.kill_mode() == NORMAL


# ---------------- 手数料・証拠金・清算価格 ----------------
@case
def 手数料と滑りを入れても損切りの損失は1パーセント以内():
    m, b, g, _ = setup()
    sz = g.size_for(50000, 0.02)
    assert g.check_entry(1, sz, 50000, 49000, "a")[0]
    # 手数料を無視して計算した量（0.01 BTC）は、手数料込みだと上限を超えるので止める
    ok, why, _ = g.check_entry(1, 0.01, 50000, 49000, "a")
    assert not ok and "手数料" in why
    assert open_ok(g)
    m.px = 49000
    b.check()                                  # 損切り（滑り・手数料つき）
    assert 1000 - b.equity() <= 10.0 + 1e-9, 1000 - b.equity()


@case
def 証拠金が足りなければ建てない():
    m, b, g, _ = setup(risk=0.05, max_lev=10)

    class Poor(Faulty):
        def available(self):
            return 30.0                         # ほかに使っていて、ほとんど残っていない
    b = Poor(m)
    g = SafetyGuard(b, Limits(risk=0.05), tempfile.mkdtemp(), notify=lambda x: None, now_ms=m.now_ms)
    sz = g.size_for(50000, 0.02)                # 約 2300 ドル分 → 30ドルの証拠金では 10倍でも足りない
    ok, why, _ = g.check_entry(1, sz, 50000, 49000, "a")
    assert not ok and "証拠金" in why, why


@case
def レバレッジは設定の上限ちょうどで証拠金を小さくする():
    m, b, _, _ = setup()
    g = SafetyGuard(b, Limits(risk=0.02, max_lev=5), tempfile.mkdtemp(), notify=lambda x: None, now_ms=m.now_ms)
    r = open_ok(g)
    assert r and r["lev"] == 5 and b.lev == 5
    # 急変で損切りを飛び越えても、失うのは証拠金（建玉の5分の1）まで
    assert b.liquidation_px() < r["sl"]


@case
def 清算価格が損切りに近すぎるなら建てない():
    m, b, _, _ = setup()
    g = SafetyGuard(b, Limits(risk=0.05, max_lev=10), tempfile.mkdtemp(), notify=lambda x: None,
                    now_ms=m.now_ms)
    # 損切り5%・リスク5%なら資金と同額 → 1倍で足りる → OK
    assert g.check_entry(1, g.size_for(50000, 0.05), 50000, 47500, "a")[0]
    # 10倍・損切り5%: 清算まで約8.75%（損切りの1.75倍）→ 1.5倍以上あるので通る
    assert g.plan_leverage(notional=9000, avail=1000, stop_dist=0.05)[0] == 10
    # 余裕を2.5倍に厳しくすると、清算が近すぎるので止める
    g2 = SafetyGuard(b, Limits(liq_buffer=2.5), tempfile.mkdtemp(), notify=lambda x: None, now_ms=m.now_ms)
    lev, why = g2.plan_leverage(notional=9000, avail=1000, stop_dist=0.05)
    assert lev is None and "清算" in why, why


@case
def 建てた後に清算価格が損切りより手前なら決済して止める():
    m, b, g, _ = setup()
    assert open_ok(g)
    b.lev = 40                                  # 誰かが取引所でレバレッジを40倍に上げた
    g.audit()
    assert b.position()[0] == 0 and g.kill_mode() == HALT_NEW


# ---------------- 攻め → 守り、連敗、減り幅 ----------------
def guard_with(m, b, **lim):
    return SafetyGuard(b, Limits(**lim), tempfile.mkdtemp(), notify=lambda x: None, now_ms=m.now_ms)


@case
def 二連敗したら翌朝7時まで建てない_勝てば数え直し():
    m, b, _, _ = setup()
    g = guard_with(m, b, risk=0.02, max_lev=5, daily_loss=0.5)
    at_jst(m, 2026, 12, 8, 10)
    g.audit()

    def trade(intent, win):
        m.px = 50000
        assert open_ok(g, intent=intent), intent
        m.px = 52500 if win else 48000
        b.check()
        g.audit()
        m.px = 50000
    trade("1", False)
    trade("2", True)            # 勝ったので数え直し
    trade("3", False)
    assert g.st["loss_run"] == 1
    trade("4", False)           # 2連敗
    assert open_ok(g, intent="5") is None
    assert "連敗" in g.check_entry(1, 0.001, 50000, 49000, "x")[1]
    at_jst(m, 2026, 12, 9, 7, 0)
    g.audit()
    m.t += 11 * 60_000
    assert open_ok(g, intent="6")


@case
def 始めた時から20パーセント減ったら社長が解除するまで止める():
    m, b, _, _ = setup()
    g = guard_with(m, b)
    g.audit()
    assert g.st["start_equity"] == 1000
    set_trade_equity(b, m, 810)
    g.audit()
    assert g.kill_mode() == NORMAL
    set_trade_equity(b, m, 790)
    g.audit()
    assert g.kill_mode() == HALT_NEW and "20%" in g.st["halts"][0]["reason"]
    set_trade_equity(b, m, 1000)  # 戻っても勝手に解除しない
    g.audit()
    assert g.kill_mode() == HALT_NEW


@case
def 取引の利益が増えたら1回の損失を段階的に下げる():
    m, b, _, _ = setup()
    g = guard_with(m, b, risk=0.02)
    g.audit()                    # 始めた時 1000
    for eq, want in [(1000, 0.02), (4999, 0.02), (5000, 0.015), (7500, 0.01), (10000, 0.0075), (15000, 0.005)]:
        set_trade_equity(b, m, eq)
        assert abs(g.risk_now() - want) < 1e-12, (eq, g.risk_now())


@case
def 入金では段階が進まない():
    m, b, g, _ = started(risk=0.02)
    b.deposit(9000)              # 資金は10倍だが、取引の利益ではない
    assert abs(g.risk_now() - 0.02) < 1e-12
    set_trade_equity(b, m, 15000)   # 取引の利益 +5000 → 最初の資金の6倍
    assert abs(g.risk_now() - 0.015) < 1e-12
    sz = g.size_for(50000, 0.02)
    loss = sz * g.loss_per_btc(50000, 49000)
    assert loss <= 15000 * 0.015 + 1e-6 and loss > 15000 * 0.014, "量は今の資金に段階の割合をかけて決める"


@case
def 一度下げた段階は自動で上げない():
    m, b, g, msgs = started(risk=0.02)
    set_trade_equity(b, m, 7600)     # 7.6倍 → 1%
    assert abs(g.risk_now() - 0.01) < 1e-12
    set_trade_equity(b, m, 3000)     # 負けて3倍に戻っても
    assert abs(g.risk_now() - 0.01) < 1e-12 and g.st["risk_cap"] == 0.01
    g2 = SafetyGuard(b, Limits(risk=0.02), g.dir, notify=lambda x: None, now_ms=m.now_ms, require_state=True)
    assert abs(g2.risk_now() - 0.01) < 1e-12, "起動し直しても上げない"
    g3, _ = regen(m, b, g2)
    assert g3.st["risk_cap"] == 0.01, "状態ファイルが消えても監査記録から戻す"
    b.trading_pnl = lambda since: (_ for _ in ()).throw(ConnectionError("x"))
    assert abs(g2.risk_now() - 0.01) < 1e-12, "取引の損益が取れなくても上げない"


@case
def どんな値でも1回の損失は設定の1パーセントを超えない():
    import random
    rnd = random.Random(1)
    m, b, g, _ = started()           # 設定は1%
    for _ in range(300):
        set_trade_equity(b, m, rnd.choice([1, 500, 999, 1000, 1001, 4999, 5000, 7500, 1e4, 1e5, 1e7]))
        if rnd.random() < 0.3:
            b.deposit(rnd.choice([-500, 100, 5000, 1e6]))
        assert g.risk_now() <= 0.01 + 1e-15
        assert g.risk_now(rnd.choice([0, 1, 1e9])) <= 0.01 + 1e-15
    g.st["risk_cap"] = 0.05          # 状態ファイルにおかしな値が入っていても
    assert g.risk_now() <= 0.01 + 1e-15


@case
def 設定で下げた損失はそのまま使う():
    m, b, _, _ = setup()
    g = guard_with(m, b, risk=0.005)
    g.audit()
    assert g.risk_now(6000) == 0.005


@case
def rebaseは廃止して基準も損失も変えない():
    m, b, g, _ = started()
    trade_loss(b, m, 150)
    g.audit()
    before = open(g.state_path).read()
    env = dict(os.environ, SAFETY_STATE_DIR=g.dir)
    r = subprocess.run([sys.executable, os.path.join(HERE, "safety.py"), "rebase"], env=env,
                       capture_output=True, text=True)
    assert r.returncode == 1 and "廃止" in r.stdout, r.stdout + r.stderr
    assert open(g.state_path).read() == before, "状態ファイルを変えない"
    wf = open(os.path.join(HERE, ".github", "workflows", "safety.yml"), encoding="utf-8").read()
    opts = [l for l in wf.splitlines() if "options:" in l]
    assert opts and "rebase" not in opts[0], "緊急ボタンから rebase を外す"


# ---------------- 二重注文 ----------------
@case
def 同じ合図では二度建てない():
    m, b, g, _ = setup()
    assert open_ok(g, intent="L-49000-10時")
    m.px = 48000
    b.check()                           # 損切りで決済
    m.px = 50000
    assert open_ok(g, intent="L-49000-10時") is None
    assert b.sent_opens == 1


@case
def 起動し直しても同じ合図を覚えている():
    m, b, g, _ = setup()
    open_ok(g, intent="z")
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms)
    with b.gate():
        b.cancel_all(); b.market_close()
    assert g2.open_position(1, 0.01, 50000, 0.02, 2, "z") is None


@case
def ポジションがあれば建て増ししない():
    _, b, g, _ = setup()
    assert open_ok(g, intent="1")
    assert open_ok(g, intent="2") is None
    assert b.sent_opens == 1


@case
def 二重に約定して大きくなったら全部決済():
    _, b, g, _ = setup()
    assert open_ok(g, intent="1")
    b.sz *= 3                           # 何かの理由で3倍に約定していた
    g.audit()
    assert b.position()[0] == 0


# ---------------- 通信断 ----------------
@case
def 注文の返事が消えても送り直さず損切りを置く():
    _, b, g, msgs = setup()
    b.fail = {"open_lost"}
    r = open_ok(g)
    assert b.sent_opens == 1            # 送り直していない
    assert r is not None and b.position()[0] > 0 and g._stops()


@case
def 注文が届かなかったら何もしない():
    _, b, g, _ = setup()
    b.fail = {"open_down"}
    assert open_ok(g) is None and b.position()[0] == 0


@case
def 確認もできないときは確認が取れるまで建てない():
    m, b, g, _ = setup()

    class Worse(Faulty):
        def market_open(self, is_buy, sz):
            PaperBroker.market_open(self, is_buy, sz)
            self.fail = {"read"}         # 約定した直後に取引所と連絡が取れなくなる
            raise TimeoutError("返事が届かない")
    b2 = Worse(m)
    g = SafetyGuard(b2, Limits(), tempfile.mkdtemp(), notify=lambda x: None, now_ms=m.now_ms)
    assert open_ok(g) is None
    assert g.st["unknown_fill"]
    g.audit()                            # まだつながらない → 何もしない（落ちない）
    b2.fail = set()
    assert open_ok(g, intent="次") is None   # 確認が取れていないので建てない
    g.audit()                            # 連絡が戻った → 損切りの無いポジションを見つけて置く
    assert b2.position()[0] > 0 and g._stops()
    assert not g.st["unknown_fill"]


@case
def 通信断の間も取引所の損切りが発動する():
    m, b, g, _ = setup()
    assert open_ok(g)
    b.fail = {"read"}
    g.audit()                            # 届かないが落ちない
    m.px = 45000
    b.fail = set()
    b.check()                            # 取引所側で損切り
    assert b.position()[0] == 0


# ---------------- 損切り失敗 ----------------
@case
def 損切りが置けなかったらすぐ決済():
    _, b, g, _ = setup()
    b.fail = {"tpsl"}
    assert open_ok(g) is None
    assert b.position()[0] == 0


@case
def 損切りがエラー無しで置かれていなくても気づいて決済():
    _, b, g, _ = setup()
    b.fail = {"tpsl_silent"}
    assert open_ok(g) is None
    assert b.position()[0] == 0


@case
def 損切りも決済もできなければ新規を止めて知らせる():
    _, b, g, msgs = setup()
    b.fail = {"tpsl", "close"}
    assert open_ok(g) is None
    assert g.kill_mode() == HALT_NEW
    assert any("手で確認" in x for x in msgs)


@case
def 損切りが消されていたら置き直す():
    _, b, g, _ = setup()
    assert open_ok(g)
    b.orders = []                        # 誰かが取引所で損切りを消した
    g.audit()
    assert g._stops() and abs(g._stops()[0] - g.st["plan"]["sl"]) < 1e-6


@case
def 損切りが遠すぎたら決済():
    _, b, g, _ = setup()
    assert open_ok(g)
    b.orders = [dict(kind="sl", px=30000)]
    g.audit()
    assert b.position()[0] == 0


@case
def ポジションが無いのに残った注文は消す():
    _, b, g, _ = setup()
    b.orders = [dict(kind="sl", px=49000), dict(kind="tp", px=52000)]
    g.audit()
    assert not b.orders


# ---------------- GitHub停止 ----------------
@case
def ボットが止まっても損失は1回分で止まる():
    m, b, g, _ = setup()
    assert open_ok(g)
    eq0 = 1000
    for px in [49500, 48000, 45000, 40000]:   # ボットは一度も動かない。取引所だけ動く
        m.px = px
        b.check()
    assert b.position()[0] == 0
    loss = eq0 - b.equity()
    assert loss < eq0 * 0.01 * 1.15, loss    # 1%（10ドル）＋滑り・手数料まで


# ---------------- 緊急停止 ----------------
@case
def STOPで新規だけ止まりFLATTENで全部決済():
    _, b, g, _ = setup()
    assert open_ok(g, intent="1")
    g.set_kill(HALT_NEW, "テスト")
    g.audit()
    assert b.position()[0] != 0 and g._stops()
    g.set_kill(FLATTEN, "テスト")
    g.audit()
    assert b.position()[0] == 0 and not b.orders
    g.set_kill(NORMAL)
    assert open_ok(g, intent="2")


@case
def FLATTENで決済できなくても止まったまま():
    _, b, g, _ = setup()
    assert open_ok(g)
    b.fail = {"close"}
    g.set_kill(FLATTEN, "テスト")
    g.audit()
    assert g.kill_mode() != NORMAL
    assert b.position()[0] != 0 and g._stops()   # 閉じられなくても、損切りは消えていない


@case
def 全部決済が失敗しても損切りは残り損失は1回分():
    m, b, g, _ = setup()
    assert open_ok(g)
    b.fail = {"close"}
    g.set_kill(FLATTEN, "テスト")
    for _ in range(3):
        g.audit()                        # 何度やり直しても閉じられない
    assert g._stops()
    b.fail = set()
    m.px = 40000                         # その間に急落
    b.check()
    assert b.position()[0] == 0 and 1000 - b.equity() < 1000 * 0.01 * 1.15


@case
def 損切りを消された状態で決済も失敗したら損切りを置き直す():
    _, b, g, _ = setup()
    assert open_ok(g)
    b.orders = []
    b.fail = {"close"}
    g._flatten("テスト")
    assert g._stops()


# ---------------- 自動で新規停止する条件 ----------------
@case
def 通信の異常が続いたら新規停止_一度だけなら止めない():
    _, b, g, _ = setup()
    b.fail = {"read"}
    for _ in range(5):
        g.audit()
    b.fail = set()
    g.audit()                            # 5回で戻った → 数え直し
    assert g.kill_mode() == NORMAL and g.st["api_fails"] == 0
    b.fail = {"read"}
    for _ in range(6):
        g.audit()
    assert g.kill_mode() == HALT_NEW and "通信" in g.st["halts"][0]["reason"]
    assert len(g.st["halts"]) == 1      # 同じ理由で何度も積まない
    b.fail = set()
    g.audit()
    assert g.kill_mode() == HALT_NEW    # 通信が戻っても勝手に解除しない


@case
def 知らないポジションがあれば新規停止して損切りを置く():
    _, b, g, _ = setup()
    with b.gate():
        b.market_open(True, 0.01)        # 安全管理部を通さずに建った（手で建てた 等）
    g.audit()
    assert g.kill_mode() == HALT_NEW and g._stops()


@case
def 二重約定の疑いなら全部決済して新規停止():
    _, b, g, _ = setup()
    assert open_ok(g)
    b.sz *= 2
    g.audit()
    assert b.position()[0] == 0 and g.kill_mode() == HALT_NEW


@case
def 損切りが置けなかったら新規停止():
    _, b, g, _ = setup()
    b.fail = {"tpsl"}
    open_ok(g)
    assert g.kill_mode() == HALT_NEW and "損切り" in g.st["halts"][0]["reason"]


@case
def 計算がおかしければ新規停止():
    _, b, g, _ = setup()
    assert g.open_position(1, float("nan"), 50000, 0.02, 2, "x") is None
    assert g.kill_mode() == HALT_NEW and b.sent_opens == 0
    _, b, g, _ = setup()
    b.cash = float("nan")
    g.audit()
    assert g.kill_mode() == HALT_NEW


@case
def Claudeの異常な線で新規停止_自動計算の線なら拒否だけ():
    _, _, g, _ = setup()
    assert not g.check_levels({"short": 30000, "long": 51500}, 50000, H, L)[0]
    assert g.kill_mode() == NORMAL
    assert not g.check_levels({"short": 30000, "long": 51500}, 50000, H, L, source="claude")[0]
    assert g.kill_mode() == HALT_NEW and "Claude" in g.st["halts"][0]["reason"]


# ---------------- 状態ファイル ----------------
@case
def 本番で状態ファイルが無ければ止める():
    m, b, _, msgs = setup()
    d = tempfile.mkdtemp()
    g = SafetyGuard(b, Limits(), d, notify=msgs.append, now_ms=m.now_ms, require_state=True)
    assert g.kill_mode() == HALT_NEW and "見つからない" in g.st["halts"][0]["reason"]
    assert open_ok(g) is None


@case
def 状態ファイルが壊れていたら止める():
    m, b, _, _ = setup()
    d = tempfile.mkdtemp()
    open(os.path.join(d, "safety_state.json"), "w").write("{こわれた")
    g = SafetyGuard(b, Limits(), d, notify=lambda x: None, now_ms=m.now_ms)
    assert g.kill_mode() == HALT_NEW and "壊れて" in g.st["halts"][0]["reason"]


@case
def 状態ファイルがあれば普通に動く():
    m, b, g, _ = setup()
    g._save()
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms, require_state=True)
    assert g2.kill_mode() == NORMAL and open_ok(g2)


H = [50500, 51000, 52000, 51500] * 50
L = [49500, 48000, 47500, 49000] * 50


# ---------------- 直接注文の禁止 ----------------
@case
def 門を通さない注文は取引所の窓口で止まる():
    from exchange import ORDER_METHODS
    _, b, _, _ = setup()
    for name in ORDER_METHODS:
        try:
            getattr(b, name)(*([True, 0.01] if name == "market_open" else
                               [True, 0.01, 49000, 52000] if name == "place_tpsl" else
                               [5] if name == "set_leverage" else []))
            raise AssertionError(f"{name} が通ってしまった")
        except PermissionError:
            pass
    assert b.position()[0] == 0


@case
def HyperLiquidの窓口も門を通さないと注文できない():
    from exchange import ORDER_METHODS, HLBroker

    class Ex:
        def __getattr__(self, n):
            raise AssertionError(f"取引所に {n} が届いてしまった")
    hb = HLBroker.__new__(HLBroker)
    hb.ex, hb.coin, hb.szd = Ex(), "BTC", 5
    for name in ORDER_METHODS:
        try:
            getattr(hb, name)(*([True, 0.01] if name == "market_open" else
                                [True, 0.01, 49000, 52000] if name == "place_tpsl" else
                                [5] if name == "set_leverage" else []))
            raise AssertionError(name)
        except PermissionError:
            pass


@case
def ボットに渡す窓口は読み取り専用():
    from exchange import ORDER_METHODS
    _, b, g, _ = setup()
    ro = g.readonly()
    assert ro.equity() == 1000 and ro.position() == (0.0, None)
    for name in ORDER_METHODS + ("gate", "ex", "_gate"):
        try:
            getattr(ro, name)
            raise AssertionError(f"{name} が見えてしまった")
        except PermissionError:
            pass
    try:
        ro.foo = 1
        raise AssertionError("書き換えられた")
    except PermissionError:
        pass


@case
def ボットのプログラムに注文の操作が書かれていない():
    import ast
    from exchange import ORDER_METHODS
    here = os.path.dirname(os.path.abspath(__file__))
    tree = ast.parse(open(os.path.join(here, "bot.py"), encoding="utf-8").read())
    banned = set(ORDER_METHODS) | {"gate", "_gate", "_do", "bulk_orders", "order", "update_leverage", "cancel"}
    found = []
    for n in ast.walk(tree):
        if isinstance(n, ast.Attribute):
            if n.attr in banned:
                found.append(f"{n.attr}（{n.lineno}行目）")
            # self.guard.b のように、安全管理部が持っている本物の窓口を取り出すのも禁止
            if n.attr == "b" and isinstance(n.value, ast.Attribute) and n.value.attr == "guard":
                found.append(f"guard.b（{n.lineno}行目）")
        if isinstance(n, (ast.Import, ast.ImportFrom)):
            mod = getattr(n, "module", None) or ""
            names = [a.name for a in n.names]
            if mod.startswith("hyperliquid") or any(x.startswith("hyperliquid") for x in names):
                found.append(f"hyperliquid を直接読み込んでいる（{n.lineno}行目）")
    assert not found, found


@case
def ボットを動かしても注文はすべて安全管理部から出る():
    from exchange import PaperBroker
    calls = []

    class Spy(PaperBroker):
        pass
    for name in ("market_open", "place_tpsl", "market_close", "cancel_all", "set_leverage"):
        orig = getattr(PaperBroker, name)

        def make(orig, name):
            def f(self, *a, **k):
                calls.append((name, self._gate))
                return orig(self, *a, **k)
            return f
        setattr(Spy, name, make(orig, name))
    import test_bot
    from bot import DEFAULT_CONFIG, Bot
    minutes = test_bot.make_minutes(days=15)
    m = test_bot.SimMarket(minutes)
    m.i = 60 * 60 - 1
    b = Spy(m, equity=1000)
    bot = Bot(dict(DEFAULT_CONFIG, history_bars=60, max_chase=1.0), m, b, notify=lambda x: None,
              state_dir=tempfile.mkdtemp())
    bot.start()
    while m.i < len(minutes) - 1:
        m.i += 1
        bot.step()
    assert any(n == "market_open" for n, _ in calls), "一度も建てていない（テストにならない）"
    assert all(gate > 0 for _, gate in calls), calls


# ---------------- 設定の検査 ----------------
def req(key, frm, to, at="2026-12-08T10:00:00+09:00", by="社長", rid=None):
    return {"id": rid or f"req-{key}-{to}", "key": key, "from": frm, "to": to,
            "requested_by": by, "requested_at": at}


def setting_guard():
    from safety import DEFAULT_SETTINGS
    m, b, g, msgs = setup()
    at_jst(m, 2026, 12, 8, 10, 5)
    # テストの基準（初期値が変わってもテストが変わらないように固定）
    g.st["settings"] = dict(DEFAULT_SETTINGS, risk_pct=1, max_leverage=10, daily_loss_pct=3, capital_cap_jpy=100000, trigger="touch")
    return m, b, g, msgs


@case
def 申請のある締める変更はすぐ効く():
    _, _, g, _ = setting_guard()
    v = g.review_settings({"values": {"risk_pct": 0.5}, "changes": [req("risk_pct", 1, 0.5)]})
    assert v["risk_pct"] == 0.5 and abs(g.lim.risk - 0.005) < 1e-12
    assert g.kill_mode() == NORMAL


@case
def 申請記録の無い変更は断って新規停止():
    _, _, g, _ = setting_guard()
    v = g.review_settings({"values": {"risk_pct": 3}, "changes": []})
    assert v["risk_pct"] == 1 and g.kill_mode() == HALT_NEW and "申請記録" in g.st["halts"][0]["reason"]


@case
def 範囲外や刻み違いや社長以外の申請は断る():
    for key, frm, to, by in [("risk_pct", 1, 8, "社長"), ("risk_pct", 1, 1.3, "社長"), ("max_leverage", 10, 20, "社長"),
                             ("trigger", "touch", "yolo", "社長"), ("risk_pct", 1, 0.5, "秘書"),
                             ("stop_pct", 2, float("nan"), "社長")]:
        _, _, g, _ = setting_guard()
        v = g.review_settings({"values": {key: to}, "changes": [req(key, frm, to, by=by)]})
        assert v[key] == frm, (key, to, by)


@case
def 古い申請や未来の申請や変更前が違う申請は断る():
    for r in [req("risk_pct", 1, 0.5, at="2026-11-20T10:00:00+09:00"),
              req("risk_pct", 1, 0.5, at="2026-12-09T10:00:00+09:00"),
              req("risk_pct", 2, 0.5),
              req("risk_pct", 1, 0.5, at="2026-12-08T10:00:00")]:
        _, _, g, _ = setting_guard()
        assert g.review_settings({"values": {"risk_pct": 0.5}, "changes": [r]})["risk_pct"] == 1, r


@case
def 緩める変更は翌朝7時まで待ち一度に少しだけ():
    m, _, g, msgs = setting_guard()
    p = {"values": {"risk_pct": 2}, "changes": [req("risk_pct", 1, 2)]}   # 10時の申請 → 22時以降の最初の7時
    assert g.review_settings(p)["risk_pct"] == 1
    at_jst(m, 2026, 12, 9, 6, 59)
    assert g.review_settings(p)["risk_pct"] == 1
    at_jst(m, 2026, 12, 9, 7, 0)
    assert g.review_settings(p)["risk_pct"] == 2 and abs(g.lim.risk - 0.02) < 1e-12
    _, _, g, _ = setting_guard()
    assert g.review_settings({"values": {"risk_pct": 3}, "changes": [req("risk_pct", 1, 3)]})["risk_pct"] == 1
    at_jst(m, 2026, 12, 20, 8)
    assert g.review_settings({"values": {"risk_pct": 3}, "changes": [req("risk_pct", 1, 3)]})["risk_pct"] == 1


@case
def 締める変更が来たら待っていた緩める変更は取り消す():
    m, _, g, _ = setting_guard()
    g.review_settings({"values": {"daily_loss_pct": 5}, "changes": [req("daily_loss_pct", 3, 5)]})
    at_jst(m, 2026, 12, 8, 12)
    v = g.review_settings({"values": {"daily_loss_pct": 2},
                           "changes": [req("daily_loss_pct", 3, 5), req("daily_loss_pct", 3, 2, at="2026-12-08T11:50:00+09:00")]})
    assert v["daily_loss_pct"] == 2
    at_jst(m, 2026, 12, 9, 8)
    assert g.review_settings({"values": {"daily_loss_pct": 2}, "changes": []})["daily_loss_pct"] == 2


@case
def 実取引への切り替えは社長のGitHubの印が無いと通らない():
    m, _, g, _ = setting_guard()
    p = {"values": {"mode": "live"}, "changes": [req("mode", "paper", "live")]}
    os.environ.pop("OWNER_ALLOW_LIVE", None)
    g.review_settings(p)
    at_jst(m, 2026, 12, 10, 8)
    assert g.review_settings(p)["mode"] == "paper"
    m, _, g, _ = setting_guard()
    os.environ["OWNER_ALLOW_LIVE"] = "yes"
    try:
        g.review_settings(p)
        at_jst(m, 2026, 12, 9, 7)
        assert g.review_settings(p)["mode"] == "live"
    finally:
        os.environ.pop("OWNER_ALLOW_LIVE", None)


@case
def 同じ申請は二度使えず承認済みは再起動しても残る():
    m, b, g, _ = setting_guard()
    g.review_settings({"values": {"risk_pct": 0.5}, "changes": [req("risk_pct", 1, 0.5)]})
    g.review_settings({"values": {"risk_pct": 1}, "changes": [req("risk_pct", 0.5, 1, rid="req-risk_pct-1")]})
    at_jst(m, 2026, 12, 9, 8)
    g.review_settings({"values": {"risk_pct": 1}, "changes": [req("risk_pct", 0.5, 1, rid="req-risk_pct-1")]})
    # ここまでで 1 → 0.5 → 1（翌朝）。同じ申請 req-risk_pct-0.5 を使い回して 0.5 にはできない
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms)
    v = g2.review_settings({"values": {"risk_pct": 0.5}, "changes": [req("risk_pct", 1, 0.5)]})
    assert v["risk_pct"] == 1 and g2.kill_mode() == HALT_NEW


@case
def 設定で緩めても絶対上限は超えない():
    _, _, g, _ = setting_guard()
    g.st["settings"] = dict(g.st.get("settings") or {}, **{"risk_pct": 5, "max_leverage": 10, "daily_loss_pct": 10,
                                                           "capital_cap_jpy": 100000, "stop_pct": 2, "rr": 2,
                                                           "alert_15m_pct": 3, "alert_1h_pct": 5, "trigger": "touch",
                                                           "level_approval": "auto", "mode": "paper"})
    g.review_settings({"values": {}, "changes": []})
    assert g.lim.risk <= HARD["risk"] and g.lim.max_lev <= HARD["max_lev"] and g.lim.daily_loss <= HARD["daily_loss"]


@case
def ボットは承認された設定だけを使う():
    import json
    import test_bot
    from bot import DEFAULT_CONFIG, Bot
    minutes = test_bot.make_minutes(days=4)
    m = test_bot.SimMarket(minutes)
    m.i = 60 * 60 - 1
    d = tempfile.mkdtemp()
    sp = os.path.join(d, "settings.json")
    at = m.now.tz_convert("Asia/Tokyo").isoformat()
    json.dump({"values": {"risk_pct": 1, "max_leverage": 4},
               "changes": [req("risk_pct", 2, 1, at=at)]}, open(sp, "w"))   # レバレッジ4の申請は無い
    cfg = dict(DEFAULT_CONFIG, history_bars=60, settings_path=sp)
    bot = Bot(cfg, m, PaperBroker(m, equity=1000), notify=lambda x: None, state_dir=d)
    assert bot.cfg["risk"] == 0.01 and bot.cfg["max_lev"] == 5
    assert bot.guard.kill_mode() == HALT_NEW


# ---------------- 監査記録 ----------------
def read_log(g):
    import json
    return [json.loads(x) for x in open(g.log_path, encoding="utf-8")]


@case
def 許可も拒否も理由と数字つきで記録される():
    _, _, g, _ = setup()
    assert open_ok(g, intent="1")
    assert open_ok(g, intent="2") is None      # ポジションがあるので拒否
    log = read_log(g)
    allow = [r for r in log if r.get("decision") == "allow"]
    block = [r for r in log if r.get("decision") == "block"]
    assert allow and allow[0]["request"]["合図"] == "1"
    c = allow[0]["checks"]
    assert c["損切りでの損失の見積もり"] <= c["損失の上限"] and c["レバレッジ"] >= 1
    assert block and block[0]["request"]["合図"] == "2" and "ポジション" in block[0]["reason"]


@case
def 線の許可と拒否も記録される():
    _, _, g, _ = setup()
    g.check_levels({"short": 48000, "long": 51500}, 50000, H, L, old={"short": 47500, "long": 51500})
    g.check_levels({"short": 30000, "long": 51500}, 50000, H, L)
    kinds = [r.get("decision") for r in read_log(g)]
    assert "allow" in kinds and "block" in kinds


@case
def 許可は通知しないが拒否は通知する():
    _, _, g, msgs = setup()
    assert open_ok(g, intent="1")
    assert not any("許可" in x for x in msgs)
    open_ok(g, intent="2")
    assert any("止めました" in x for x in msgs)


# ---------------- 生存確認（GitHub停止） ----------------
@case
def 見回りの間が空いたら様子見して損切りを確かめる():
    m, b, g, msgs = setup()
    g.audit()
    assert open_ok(g, intent="1")
    b.orders = []                              # 止まっている間に損切りが消えていた
    m.t += 3 * HOUR                            # GitHub が3時間止まっていた
    g.audit()
    assert any("空いていました" in x for x in msgs) and g._stops()
    with b.gate():
        b.market_close()
    g.audit()
    assert open_ok(g, intent="2") is None      # 様子見の10分は建てない
    m.t += 11 * 60_000
    g.audit()
    assert open_ok(g, intent="3")


@case
def 五分おきなら様子見にならない():
    m, b, g, msgs = setup()
    for _ in range(5):
        g.audit()
        m.t += 5 * 60_000
    assert not any("空いて" in x for x in msgs) and open_ok(g)


# ---- GitHub と同じく、毎回起動し直す形（安全管理部を毎回作り直す） ----
def restart_run(m, b, d, msgs):
    """GitHub の1回分: 起動 → 設定の検査（ここで保存が起きる）→ 見回り。安全管理部を返す"""
    from safety import DEFAULT_SETTINGS
    g = SafetyGuard(b, Limits(), d, notify=msgs.append, now_ms=m.now_ms, require_state=True)
    g.review_settings({"values": dict(DEFAULT_SETTINGS), "changes": []})
    g.audit()
    return g


def restart_setup():
    m, b = Mkt(), None
    b = Faulty(m)
    d = tempfile.mkdtemp()
    SafetyGuard(b, Limits(), d, notify=lambda x: None, now_ms=m.now_ms)._save()   # init と同じ
    return m, b, d, []


def disk_state(d):
    import json
    return json.load(open(os.path.join(d, "safety_state.json")))


@case
def 起動し直す五分おきでも様子見にならない():
    m, b, d, msgs = restart_setup()
    for _ in range(24):                        # 2時間分
        g = restart_run(m, b, d, msgs)
        assert disk_state(d)["heartbeat"] == m.t, "生存の記録がファイルに書かれていない"
        m.t += 5 * 60_000
    m.t -= 5 * 60_000
    assert not any("空いて" in x for x in msgs), msgs
    assert open_ok(g, intent="1")


@case
def 起動の間が四分より短くても様子見にならない():
    m, b, d, msgs = restart_setup()
    for step in [3, 6, 3, 3, 3, 7, 2, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3, 3]:   # 不ぞろいな間隔（分）
        g = restart_run(m, b, d, msgs)
        m.t += step * 60_000
    g = restart_run(m, b, d, msgs)
    assert not any("空いて" in x for x in msgs), msgs
    assert m.t - disk_state(d)["heartbeat"] < 4 * 60_000 + 1
    assert open_ok(g, intent="1")


@case
def 起動し直しても本当に止まっていたら十分は建てない():
    m, b, d, msgs = restart_setup()
    restart_run(m, b, d, msgs)
    m.t += 45 * 60_000                         # GitHub が45分止まっていた
    g = restart_run(m, b, d, msgs)
    assert sum("空いて" in x for x in msgs) == 1
    assert disk_state(d)["cool_until"] == m.t + 10 * 60_000   # 様子見の期限もファイルに残る
    assert open_ok(g, intent="1") is None
    m.t += 5 * 60_000                          # 次の回（起動し直し）でも様子見は続く
    g = restart_run(m, b, d, msgs)
    assert sum("空いて" in x for x in msgs) == 1, "1回の停止で警告が続いてはいけない"
    assert open_ok(g, intent="2") is None
    m.t += 5 * 60_000                          # 止まってから10分たった回
    g = restart_run(m, b, d, msgs)
    assert open_ok(g, intent="3")


@case
def 生存確認の境目():
    # 30分ちょうどは止まっていたとみなさない。30分を1ミリ秒でも超えたら様子見
    for gap, alert in [(30 * 60_000, False), (30 * 60_000 + 1, True)]:
        m, b, d, msgs = restart_setup()
        restart_run(m, b, d, msgs)
        m.t += gap
        restart_run(m, b, d, msgs)
        assert any("空いて" in x for x in msgs) == alert, (gap, msgs)
    # 様子見の期限の1ミリ秒前は建てない、期限ちょうどからは建てる（起動し直しても同じ）
    m, b, d, msgs = restart_setup()
    restart_run(m, b, d, msgs)
    m.t += HOUR
    restart_run(m, b, d, msgs)
    until = disk_state(d)["cool_until"]
    m.t = until - 1
    assert open_ok(restart_run(m, b, d, msgs), intent="1") is None
    m.t = until
    assert open_ok(restart_run(m, b, d, msgs), intent="2")


@case
def 生存確認の修正で停止は解除されない():
    m, b, d, msgs = restart_setup()
    g = restart_run(m, b, d, msgs)
    g.halt(HALT_NEW, "社長が止めた")
    for _ in range(4):
        m.t += 5 * 60_000
        g = restart_run(m, b, d, msgs)
    m.t += 2 * HOUR                            # 間が空いた後も
    g = restart_run(m, b, d, msgs)
    m.t += 11 * 60_000
    g = restart_run(m, b, d, msgs)
    assert g.kill_mode() == HALT_NEW and disk_state(d)["halts"][0]["reason"] == "社長が止めた"
    assert open_ok(g, intent="1") is None


@case
def つなぎっぱなしで数秒おきでも書きすぎない():
    m, b, g, _ = setup()
    g.audit()
    writes = []
    real = g._save
    g._save = lambda: (writes.append(m.t), real())
    for _ in range(120):                       # 5秒おきに10分
        m.t += 5_000
        g.audit()
    assert 1 <= len(set(writes)) <= 3, writes   # 書く回数（同じ見回りの中で2回書くのは1回と数える）
    assert len(writes) <= 6, writes


@case
def 見張り役は止まったボットに気づける():
    from safety import heartbeat_status
    m, b, g, _ = setup()
    assert not heartbeat_status({}, m.t)["ok"]
    g.audit()
    g._save()
    import json
    st = json.load(open(g.state_path))
    assert heartbeat_status(st, m.t + 10 * 60_000)["ok"]
    r = heartbeat_status(st, m.t + 45 * 60_000)
    assert not r["ok"] and "GitHub" in r["reason"] and r["gap_min"] == 45


# ---------------- Claude の線の検査 ----------------
H = [50500, 51000, 52000, 51500] * 50
L = [49500, 48000, 47500, 49000] * 50


@case
def まともな線は通る():
    _, _, g, _ = setup()
    assert g.check_levels({"short": 48000, "long": 51500}, 50000, H, L)[0]


@case
def おかしな線は止める():
    _, _, g, _ = setup()
    for bad in [{"short": 30000, "long": 51500},          # 遠すぎ
                {"short": 51000, "long": 49000},          # 逆転
                {"short": float("nan"), "long": 51500},   # 数字でない
                {"short": "48000", "long": 51500},        # 文字
                {"short": 48000, "long": 54500}]:         # 値幅の外（実在しない価格）
        ok, why = g.check_levels(bad, 50000, H, L)
        assert not ok, bad


@case
def 線を一日に変えすぎたら止める():
    _, _, g, _ = setup(level_changes_per_day=3)
    old = {"short": 48000, "long": 51500}
    for i in range(3):
        new = {"short": 48000 + i * 10 + 10, "long": 51500}
        assert g.check_levels(new, 50000, H, L, old)[0]
        old = new
    assert not g.check_levels({"short": 47600, "long": 51500}, 50000, H, L, old)[0]


@case
def テストストップの訓練が通る():
    from safety import drill
    assert drill(notify=lambda x: None)


@case
def 安全管理部はボットやAIを読み込まない():
    import ast
    src = open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "safety.py"), encoding="utf-8").read()
    mods = set()
    for n in ast.walk(ast.parse(src)):
        if isinstance(n, ast.Import):
            mods |= {a.name.split(".")[0] for a in n.names}
        elif isinstance(n, ast.ImportFrom):
            mods.add((n.module or "").split(".")[0])
    # 読み込んでよいのは標準ライブラリと取引所とのやり取り（exchange）だけ
    assert mods <= {"json", "math", "os", "time", "dataclasses", "datetime", "sys", "tempfile", "exchange", "re"}, mods


@case
def HyperLiquidの注文を正しく読み分ける():
    from exchange import HLBroker
    hb = HLBroker.__new__(HLBroker)
    hb.open_orders = lambda: [
        {"orderType": "Stop Market", "isTrigger": True, "reduceOnly": True, "triggerPx": "49000.0", "limitPx": "49000.0"},
        {"orderType": "Limit", "isTrigger": False, "reduceOnly": True, "limitPx": "52000.0"},
        {"orderType": "Limit", "isTrigger": False, "reduceOnly": False, "limitPx": "50000.0"}]
    kinds = [(o["kind"], o["px"]) for o in hb.open_orders_std()]
    assert kinds == [("sl", 49000.0), ("tp", 52000.0), ("entry", 50000.0)], kinds


@case
def 本物の取引所の窓口ではcheckが無いと答える():
    # ボットは hasattr(b, "check") でペーパー取引かを見分ける。本物の窓口で例外にならないこと
    from safety import ReadOnlyBroker

    class Real:
        def equity(self): return 1.0
        def market_open(self, *a): raise AssertionError("ここまで届いてはいけない")
    r = ReadOnlyBroker(Real())
    assert not hasattr(r, "check")
    try:
        r.market_open
        raise AssertionError("注文の窓口が開いている")
    except PermissionError:
        pass


# ---------------- 入金・出金と取引の損益を分ける ----------------
def started(daily_loss=0.04, **kw):
    """始めた時の資金を記録した状態（1000 USD）"""
    m, b, _, msgs = setup(daily_loss=daily_loss, **kw)
    g = guard_with(m, b, daily_loss=daily_loss, **kw)
    g.notify = msgs.append
    g.audit()
    assert g.st["start_equity"] == 1000 and g.st["start_ms"]
    return m, b, g, msgs


@case
def 入金で取引の損失は消えず二十パーセントで止まる():
    # 仕様書の例: 2万円から取引で4千円負けたら止まる。2万円入金しても止まったまま
    m, b, g, _ = started()
    trade_loss(b, m, 150)
    b.deposit(1000)              # 停止の前に入金（資金は 1850。資金だけ見ると増えている）
    g.audit()
    assert g.kill_mode() == NORMAL
    trade_loss(b, m, 50)         # 取引の損失の合計が 200（20%）
    g.audit()
    assert g.kill_mode() == HALT_NEW and "取引の損益" in g.st["halts"][0]["reason"]
    b.deposit(1000)              # 停止中に入金
    g.audit()
    assert g.kill_mode() == HALT_NEW
    assert open_ok(g, intent="1") is None


@case
def 出金しても損失と数えない():
    m, b, g, _ = started()
    b.deposit(-500)              # 半分出金（資金だけ見ると50%減）
    g.audit()
    assert g.kill_mode() == NORMAL and not g.st["day_halted"]
    assert open_ok(g, intent="1")


@case
def 持っている間の入金で負けを勝ちと数えない():
    m, b, g, _ = started(loss_run_rest=2)
    for i in range(2):
        m.t += HOUR
        assert open_ok(g, intent=f"L{i}")
        b.deposit(300)               # 持っている間に入金
        m.px = 48000                 # 損切りに届く
        b.check()
        m.px = 50000
        g.audit()
        assert g.st["plan"] is None
    assert g.now_ms() < g.st["rest_until"], "2回とも負けなので休みに入るはず"


@case
def ちょうど二十パーセントで止まる():
    for loss, want in [(199.99, NORMAL), (200.0, HALT_NEW)]:
        m, b, g, _ = started()
        trade_loss(b, m, loss)
        g.audit()
        assert g.kill_mode() == want, (loss, g.kill_mode())


@case
def 解除しても取引の損失が二十パーセント以上ならまた止まる():
    m, b, g, _ = started()
    trade_loss(b, m, 250)
    g.audit()
    b.deposit(2000)
    g.resume()                   # 社長が解除しても、基準は変わらない（損失は消えない）
    g.audit()
    assert g.kill_mode() == HALT_NEW


def broken(since):
    raise ConnectionError("わざと起こした障害")


@case
def 取引の損益が取れないときは入出金を除いた資金の増減で判断する():
    m, b, g, msgs = started()
    b.trading_pnl = broken
    b.deposit(-250)              # 出金は損失と数えない
    for _ in range(3):
        g.audit()
    assert g.kill_mode() == NORMAL and not g.st["data_blind"]
    assert sum("取引の損益が取れません" in x for x in msgs) == 1, "警告は続けて出さない"
    b.deposit(2000)              # 入金で損失は隠れない
    trade_loss(b, m, 200)
    g.audit()
    assert g.kill_mode() == HALT_NEW and "入出金を除く" in g.st["halts"][0]["reason"]


@case
def 取引の損益も入出金も取れなければ新しく建てないが損切りは守る():
    m, b, g, msgs = started()
    assert open_ok(g, intent="P")
    b.trading_pnl = broken
    b.net_flows = broken
    g.audit()
    assert g.st["data_blind"] and any("入出金も取れません" in x for x in msgs)
    b.orders = []                # 損切りが消えても
    g.audit()
    assert any(o["kind"] == "sl" for o in b.orders), "持っているポジションの損切りは置き直す"
    m.px = 48000
    b.check()
    m.px = 50000
    g.audit()
    m.t += 11 * 60_000
    assert open_ok(g, intent="Q") is None, "新しくは建てない"
    ok, why, _ = g.check_entry(1, 0.001, 50000, 49000, "R")
    assert not ok and "入出金も取れない" in why
    assert g.kill_mode() == NORMAL, "社長の解除が要る停止にはしない"
    del b.trading_pnl, b.net_flows   # 取れるようになったら
    g.audit()
    assert not g.st["data_blind"] and open_ok(g, intent="S"), "自動で再開する"


@case
def 日次損失も入金出金を除いて数える():
    m, b, g, _ = started(daily_loss=0.03)
    b.deposit(-100)              # 出金だけ（取引の損失ではない）
    g.audit()
    assert not g.st["day_halted"]
    b.deposit(500)               # 入金で、取引の損失が隠れないこと
    trade_loss(b, m, 31)
    g.audit()
    assert g.st["day_halted"]


# ---------------- 再起動・状態ファイルの作り直し ----------------
def regen(m, b, g, corrupt=False):
    """状態ファイルを消す（壊す）→ GitHub と同じく、状態ファイル必須で起動し直す"""
    if corrupt:
        open(g.state_path, "w").write("{壊れた")
    else:
        os.remove(g.state_path)
    msgs = []
    g2 = SafetyGuard(b, Limits(), g.dir, notify=msgs.append, now_ms=m.now_ms, require_state=True)
    return g2, msgs


@case
def 再起動しても二十パーセント停止と基準は残る():
    m, b, g, _ = started()
    trade_loss(b, m, 200)
    g.audit()
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms, require_state=True)
    assert g2.kill_mode() == HALT_NEW and g2.st["start_equity"] == 1000 and g2.st["start_ms"] == g.st["start_ms"]


@case
def 状態ファイルを消しても監査記録から停止と基準を戻す():
    for corrupt in (False, True):
        m, b, g, _ = started()
        trade_loss(b, m, 200)
        g.audit()
        reason = g.st["halts"][0]["reason"]
        g2, msgs = regen(m, b, g, corrupt)
        assert g2.st["start_equity"] == 1000 and g2.st["start_ms"] == g.st["start_ms"], corrupt
        assert any(h["reason"] == reason for h in g2.st["halts"]), "20%停止が戻っていない"
        assert g2.kill_mode() == HALT_NEW
        g2.resume()              # 社長が解除しても、基準が今の資金に置き換わらない
        g2.audit()
        assert g2.st["start_equity"] == 1000 and g2.kill_mode() == HALT_NEW


@case
def 解除した停止は作り直しても戻らないが新規停止はかかる():
    m, b, g, _ = started()
    g.halt(HALT_NEW, "社長が止めた")
    g.resume()
    g2, _ = regen(m, b, g)
    reasons = [h["reason"] for h in g2.st["halts"]]
    assert "社長が止めた" not in reasons and len(reasons) == 1 and "状態ファイル" in reasons[0]


@case
def 連敗の休みも作り直しで消えない():
    m, b, g, _ = started(loss_run_rest=2)
    for i in range(2):
        m.t += HOUR
        assert open_ok(g, intent=f"L{i}")
        m.px = 48000
        b.check()
        m.px = 50000
        g.audit()
    until = g.st["rest_until"]
    assert until > m.t
    g2, _ = regen(m, b, g)
    assert g2.st["rest_until"] == until


@case
def 状態ファイルだけ消えて監査記録が残っていたら必須でなくても止める():
    m, b, g, _ = started()
    os.remove(g.state_path)
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms)   # safety.py init と同じ
    assert g2.kill_mode() == HALT_NEW and g2.st["start_equity"] == 1000


@case
def 監査記録まで消えたら止めて基準の記録し直しを知らせる():
    m, b, g, _ = started()
    trade_loss(b, m, 100)
    g.audit()
    os.remove(g.state_path)
    os.remove(g.log_path)
    msgs = []
    g2 = SafetyGuard(b, Limits(), g.dir, notify=msgs.append, now_ms=m.now_ms, require_state=True)
    assert g2.kill_mode() == HALT_NEW


@case
def この修正より前の状態ファイルから引き継ぐ():
    m, b, g, _ = started()
    import json
    st = json.load(open(g.state_path))
    for k in ("start_ms", "start_tpnl_offset", "day_start_tpnl"):
        st.pop(k, None)
    st["start_equity"] = 1000
    json.dump(st, open(g.state_path, "w"))
    trade_loss(b, m, 50)         # 前の版のときにあった損失（資金 950）
    m.t += 60_000                # 新しい版で初めて動くのは、その後
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms, require_state=True)
    g2.audit()
    assert g2.st["start_ms"] and abs(g2.st["start_tpnl_offset"] + 50) < 1e-9
    assert abs(g2.trade_pnl() + 50) < 1e-9, "前の版の損失も数える"
    trade_loss(b, m, 150)        # 合わせて200（20%）
    g2.audit()
    assert g2.kill_mode() == HALT_NEW


@case
def HyperLiquidの取引の損益を記録から数える():
    from exchange import HLBroker
    hb = HLBroker.__new__(HLBroker)
    hb.addr = "0xtest"
    fills = [{"time": 1000 + i, "tid": i, "closedPnl": "1.0", "fee": "0.1", "feeToken": "USDC"} for i in range(2000)]
    fills += [{"time": 2999, "tid": 5000, "closedPnl": "-3.0", "fee": "0.2", "feeToken": "USDC"}]
    calls = []

    class Info:
        def user_fills_by_time(self, addr, t, now):
            calls.append(t)
            got = [f for f in fills if f["time"] >= t]
            return got[:2000]

        def user_funding_history(self, addr, t, now):
            return [{"time": 1500, "delta": {"coin": "BTC", "usdc": "-0.5"}}] if t <= 1500 else []

        def user_state(self, addr):
            return {"assetPositions": [{"position": {"coin": "BTC", "unrealizedPnl": "2.5"}}]}
    hb.info = Info()
    want = 2000 * 0.9 + (-3.2) - 0.5 + 2.5
    assert abs(hb.trading_pnl(0) - want) < 1e-6, hb.trading_pnl(0)
    assert len(calls) >= 2, "2000件を超えたら続きを取る"
    fills.append({"time": 3000, "tid": 6000, "closedPnl": "0", "fee": "1", "feeToken": "HYPE"})
    try:
        hb.trading_pnl(0)
        raise AssertionError("USDC 以外の手数料は数えられないので例外にする")
    except ValueError:
        pass


@case
def 持っている間に数え始めても含み損益を二重に数えない():
    m, b, _, _ = setup()
    g = guard_with(m, b)
    with b.gate():
        b.market_open(True, 0.01)      # 始めた時の記録より前から持っていた
    m.px = 49000                       # 含み損 約10 USD
    g.audit()                          # ここで始めた時の資金を記録
    assert abs(g.trade_pnl()) < 1e-6, g.trade_pnl()
    m.px = 48000                       # さらに 10 USD の含み損
    assert abs(g.trade_pnl() + 10) < 0.2, g.trade_pnl()



# ---------------- 運用期間（20%停止の後は社長が新しい期間を承認するまで再開しない） ----------------
def hit_dd(m, b, g, usd=200):
    trade_loss(b, m, usd)
    g.audit()
    assert g.kill_mode() == HALT_NEW and g.st["period_dd_hit"]


@case
def 二十パーセント停止はresumeでは外れない():
    m, b, g, msgs = started()
    hit_dd(m, b, g)
    g.halt(HALT_NEW, "社長が止めた")
    g.resume()
    assert [h.get("tag") for h in g.st["halts"]] == ["drawdown"], "ほかの停止だけ外れる"
    assert any("new-period" in x for x in msgs)
    trade_loss(b, m, -500)       # 取引で取り戻しても
    g.audit()
    assert g.kill_mode() == HALT_NEW and open_ok(g, intent="X") is None


@case
def 新しい運用期間の承認でだけ再開し前の期間の損失は残る():
    m, b, g, msgs = started()
    hit_dd(m, b, g, 210)
    ok, why = g.request_new_period("")
    assert not ok and "理由" in why
    ok, why = g.request_new_period("見直し済み")
    assert ok
    assert open_ok(g, intent="X") is None, "見回りで新しい期間が始まるまでは建てない"
    ok, why = g.request_new_period("二度押し")
    assert not ok
    m.t += 60_000
    g.audit()
    assert g.kill_mode() == NORMAL and g.st["period_no"] == 2
    assert g.st["start_equity"] == 790 and abs(g.trade_pnl()) < 1e-6
    p = g.st["periods"][0]
    assert p["no"] == 1 and abs(p["pnl"] + 210) < 1e-6 and p["dd_hit"] and p["start_equity"] == 1000
    assert abs(g.st["life_pnl_before"] + 210) < 1e-6 and g.st["first_equity"] == 1000
    assert g.st["dd_run"] == 1
    assert g.st["day_halted"], "同じ日の損失は日次上限にも数える"
    m.t += 24 * HOUR             # 翌日
    g.audit()
    m.t += 11 * 60_000
    assert open_ok(g, intent="Y"), "再開して建てられる"
    log = read_log(g)
    assert any(r.get("closed_period") for r in log), "前の期間の記録が監査記録に残る"


@case
def 二十パーセント停止が二期間続いたら再検証済みでないと再開しない():
    m, b, g, _ = started()
    hit_dd(m, b, g)
    assert g.request_new_period("1回目")[0]
    m.t += 60_000
    g.audit()
    hit_dd(m, b, g, 0.2 * g.st["start_equity"])
    ok, why = g.request_new_period("2回目")
    assert not ok and "再検証" in why
    g2, _ = regen(m, b, g)       # 状態ファイルが消えても数は戻る
    assert not g2.request_new_period("2回目")[0]
    g2.resume()
    ok, _ = g2.request_new_period("再検証が終わった", reverified=True)
    assert ok
    m.t += 60_000
    g2.audit()
    assert g2.kill_mode() == NORMAL and g2.st["period_no"] == 3 and g2.st["dd_run"] == 0
    assert len(g2.st["periods"]) == 2


@case
def 停止なしで期間を変えても連続は数え直す():
    m, b, g, _ = started()
    hit_dd(m, b, g)
    assert g.request_new_period("1回目")[0]
    m.t += 60_000
    g.audit()
    assert g.request_new_period("練習から本番の準備")[0]   # 20%停止が無い期間の終わり
    m.t += 60_000
    g.audit()
    assert g.st["dd_run"] == 0 and g.st["period_no"] == 3


@case
def 新しい運用期間でも今日の損失は続けて数える():
    m, b, g, _ = started(daily_loss=0.04)
    g.audit()
    trade_loss(b, m, 30)
    g.audit()
    assert g.request_new_period("途中で切り替え")[0]
    m.t += 60_000
    g.audit()
    trade_loss(b, m, 15)         # 今日の合計 45（始めの資金 1000 の 4.5%）
    g.audit()
    assert g.st["day_halted"], "期間を変えても今日の損失は消えない"


@case
def 期間の記録は状態ファイルが消えても監査記録から戻る():
    m, b, g, _ = started()
    hit_dd(m, b, g)
    assert g.request_new_period("見直し済み")[0]
    m.t += 60_000
    g.audit()
    trade_loss(b, m, 50)
    g.audit()
    g2, _ = regen(m, b, g)
    for k in ("period_no", "first_equity", "life_pnl_before", "dd_run", "start_equity", "start_ms"):
        assert g2.st[k] == g.st[k], (k, g2.st[k], g.st[k])
    assert len(g2.st["periods"]) == 1
    assert not any(h.get("tag") == "drawdown" for h in g2.st["halts"]), "外れた20%停止を戻さない"
    hit_dd(m, b, g2, 0.2 * g2.st["start_equity"])
    g3, _ = regen(m, b, g2)
    assert any(h.get("tag") == "drawdown" for h in g3.st["halts"]) and g3.st["period_dd_hit"]


@case
def 承認待ちの新しい期間も作り直しで消えない():
    m, b, g, _ = started()
    hit_dd(m, b, g)
    assert g.request_new_period("見直し済み")[0]
    g2, _ = regen(m, b, g)
    assert g2.st["pending_period"] and g2.st["pending_period"]["reason"] == "見直し済み"


@case
def 毎日の要約に期間と損益と停止が入り秘密は入らない():
    m, b, g, _ = started()
    hit_dd(m, b, g)
    s = g.summary()
    assert "第1期" in s and "止まっている" in s and "20%" in s
    for word in ("HL_SECRET", "0x", "KEY"):
        assert word not in s


@case
def HyperLiquidの入出金を記録から数える():
    from exchange import HLBroker
    hb = HLBroker.__new__(HLBroker)
    hb.addr = "0xMe"
    recs = [
        {"time": 1, "hash": "a", "delta": {"type": "deposit", "usdc": "100"}},
        {"time": 2, "hash": "b", "delta": {"type": "withdraw", "usdc": "30", "fee": "1"}},
        {"time": 3, "hash": "c", "delta": {"type": "accountClassTransfer", "usdc": "10", "toPerp": False}},
        {"time": 4, "hash": "d", "delta": {"type": "internalTransfer", "usdc": "5", "user": "0xother",
                                           "destination": "0xme", "fee": "0"}},
        {"time": 5, "hash": "e", "delta": {"type": "internalTransfer", "usdc": "7", "user": "0xme",
                                           "destination": "0xother", "fee": "1"}},
    ]

    class Info:
        def user_non_funding_ledger_updates(self, addr, t, now):
            return [r for r in recs if r["time"] >= t]
    hb.info = Info()
    assert abs(hb.net_flows(0) - (100 - 30 - 10 + 5 - 7)) < 1e-9, hb.net_flows(0)
    recs.append({"time": 6, "hash": "f", "delta": {"type": "vaultDeposit", "usdc": "1"}})
    try:
        hb.net_flows(0)
        raise AssertionError("数え方の分からない記録は例外にする")
    except ValueError:
        pass



@case
def 最後に見た資金がファイルに残り要約に出る():
    m, b, g, _ = started()
    trade_loss(b, m, 12.5)
    m.t += 5 * 60_000
    g.audit()
    g2 = SafetyGuard(b, Limits(), g.dir, notify=lambda x: None, now_ms=m.now_ms, require_state=True)
    assert g2.st["last_seen"]["eq"] == 987.5 and abs(g2.st["last_seen"]["tp"] + 12.5) < 1e-9
    assert "987.5" in g2.summary() and "-12.50" in g2.summary()


@case
def 毎日の要約に前の日の取引が載る():
    m, b, g, _ = started()
    m.t += 11 * 60_000
    assert open_ok(g, intent="T1")
    s = g.summary()
    assert "建てた: ロング" in s and "持っているポジション: ロング" in s
    m.t += HOUR
    m.px = 52000
    g.move_stop(50500, 52000, why="直近10本の安値")
    m.px = 50400
    b.check()
    m.px = 50000
    g.audit()
    s = g.summary()
    assert "損切りを動かしました" in s and "決済: 損益" in s and "持っているポジション: なし" in s
    assert "建てるのを許可" not in s, "許可の記録までは載せない"
    for _ in range(5):
        g._log("alert", f"テストの警告 {_ + 40} 回目")
    s = g.summary()
    assert s.count("テストの警告") == 1 and "ほか 4 回" in s, "同じ警告は1行にまとめる"
    m.t += 25 * HOUR
    assert "建てた:" not in g.summary(), "24時間より前の出来事は載せない"


@case
def 損切りの設定価格と実際の約定価格の差を記録する():
    m, b, g, _ = started()
    m.t += 11 * 60_000
    assert open_ok(g, intent="S1")
    sl = g.st["plan"]["sl"]
    m.px = sl - 100              # 窓を開けて損切りを飛び越えた
    b.check(low=sl - 100)
    m.px = 50000
    g.audit()
    rec = [r for r in read_log(g) if r.get("fill")]
    assert rec, "記録が無い"
    f = rec[-1]["fill"]
    assert f["sl_px"] == sl and f["fill_px"] < sl and f["slip_pct"] > 0
    assert "決済の約定" in g.summary()


@case
def 約定価格が読めなくても決済の記録と連敗は続く():
    m, b, g, _ = started()
    m.t += 11 * 60_000
    assert open_ok(g, intent="S2")
    b.last_close_fill = broken
    m.px = 48000
    b.check()
    m.px = 50000
    g.audit()
    assert g.st["plan"] is None and g.st["loss_run"] == 1 and g.kill_mode() == NORMAL


@case
def HyperLiquidの決済の約定価格を読む():
    from exchange import HLBroker
    hb = HLBroker.__new__(HLBroker)
    hb.addr, hb.coin = "0xme", "BTC"
    fills = [{"time": 10, "tid": 1, "coin": "BTC", "dir": "Open Long", "px": "50000", "sz": "0.01"},
             {"time": 20, "tid": 2, "coin": "BTC", "dir": "Close Long", "px": "48900", "sz": "0.004"},
             {"time": 21, "tid": 3, "coin": "BTC", "dir": "Close Long", "px": "48800", "sz": "0.006"},
             {"time": 22, "tid": 4, "coin": "ETH", "dir": "Close Long", "px": "1", "sz": "1"}]

    class Info:
        def user_fills_by_time(self, addr, t, now):
            return [f for f in fills if f["time"] >= t]
    hb.info = Info()
    px, at = hb.last_close_fill(0)
    assert abs(px - 48840) < 1e-6 and at == 21
    assert hb.last_close_fill(30) is None

if __name__ == "__main__":
    bad = 0
    for f in CASES:
        try:
            f()
            print(f"  ✅ {f.__name__}")
        except Exception as e:
            bad += 1
            print(f"  ❌ {f.__name__}: {type(e).__name__} {e}")
    print(f"{len(CASES) - bad}/{len(CASES)} 通りました")
    raise SystemExit(1 if bad else 0)
