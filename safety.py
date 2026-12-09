"""安全管理部（独立したプログラム）

売買ボットやClaude（AI）とは切り離した、資金を守るための門番。
注文はすべてここを通る。ここが「だめ」と言った注文は出ない。

このファイルは strategy.py / bot.py / AI のどれも読み込まない（独立させるため）。
取引所とのやり取りは broker（exchange.py の HLBroker / PaperBroker）だけを使う。

仕事
  1. 資金管理      1回の損失・建てる量・レバレッジの上限を超える注文を止める
  2. 日次損失      その日の損失が上限を超えたら、その日はもう建てない
  3. 注文重複      同じ合図で二度建てない。ポジションや注文が残っていたら建てない
  4. 損切り監視    ポジションに損切り注文が無ければ置き直す。置けなければ決済する
  5. 緊急停止      新規停止 / 全部決済。理由と時刻を状態ファイルに保存し、再起動しても解除されない。
                   解除は社長の操作（resume）だけ。20%停止は resume では外れず、
                   社長が新しい運用期間を承認（new-period）したときだけ外れる
  6. 線の検査      Claude などが出した線がおかしくないか調べる（遠すぎ・逆転・頻繁すぎ など）
  7. 設定の検査    社長の申請記録があるか・範囲内か。危ない方への変更は一度に少しずつ、翌朝から
  8. 監査記録      許可・拒否・停止・対処を、理由と検査した数字つきで safety_log.jsonl に残す
  9. 生存確認      見回りのたびに時刻を残す。間が空いていたら様子見。見張り役が heartbeat で確かめる

使い方（コマンド）
  python safety.py stop      新しく建てるのを止める（持っているポジションと損切りはそのまま）
  python safety.py flatten   全部決済して止める
  python safety.py resume    止めたのを解除する（社長だけが使う）
  python safety.py new-period 理由 [--reverified]
                             新しい運用期間を始める（社長だけが使う）。今の期間の損益を記録に残し、
                             次の見回りの資金を新しい基準にする。20%停止はこれでだけ外れる。
                             20%停止が2期間続いたら、--reverified（戦略の再検証が済んだ印）が無いと断る
  python safety.py rebase    廃止（過去の損失を消さないため）。何もせず new-period を案内する
  python safety.py status    いまの状態を表示
  python safety.py summary   毎日の要約（運用期間・損益・停止）を表示
  python safety.py init      状態ファイルを最初に1回だけ作る
  python safety.py log [件数] 監査記録（許可・拒否・停止・対処）の新しいものを表示
  python safety.py heartbeat ボットが動いているか（止まっていたら終了コード1）。見張り役が使う
  python safety.py drill     テストストップ（お金を使わずに、止める仕組みが本当に動くか確かめる）
"""
import json
import math
import os
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta, timezone

JST = timezone(timedelta(hours=9))
DAY_START_HOUR = 7   # 1日の区切りは日本時間の朝7時

# ---------------------------------------------------------------
# 絶対に超えない上限。設定やClaudeからは変えられない（このファイルを書き換えるしかない）
# 設定で選べる値はこの範囲の中に丸められる。
# ---------------------------------------------------------------
HARD = {
    "risk": 0.05,            # 1回の損失は資金の5%まで
    "max_lev": 10,           # レバレッジ10倍まで
    "daily_loss": 0.10,      # 1日の損失は10%まで
    "stop_min": 0.005,       # 損切り幅 0.5%〜5%
    "stop_max": 0.05,
    "level_max_dist": 0.15,  # 線は今の価格から15%以内
    "level_changes_per_day": 12,
    "max_drawdown": 0.50,    # 始めた時からの減り幅で止める基準は50%まで
}

NORMAL, HALT_NEW, FLATTEN = "normal", "halt_new", "flatten"
DRAWDOWN = "drawdown"   # 20%停止の印。resume では外れず、新しい運用期間の承認でだけ外れる
DD_RUN_REVERIFY = 2     # 20%停止で終わった運用期間がこの数だけ続いたら、戦略の再検証が済むまで再開しない


@dataclass
class Limits:
    risk: float = 0.01
    max_lev: float = 10
    daily_loss: float = 0.03
    stop_min: float = 0.005
    stop_max: float = 0.05
    level_max_dist: float = 0.10
    level_changes_per_day: int = 6
    loss_tolerance: float = 1.02   # 端数の丸め分だけ許す（手数料・滑りは下で別に見積もる）
    fee: float = 0.00045           # 成行の手数料（入るときと損切りのとき）
    stop_slip: float = 0.001       # 損切りの成行で滑る分の見積もり
    maint: float = 0.0125          # 維持証拠金率（BTC 最大40倍 → 1/80）
    liq_buffer: float = 1.5        # 清算価格は、損切りまでの距離のこの倍以上遠いこと
    margin_use: float = 0.9        # 使える証拠金のうち、この割合までしか使わない
    max_drawdown: float = 0.20     # 始めた時の資金からこれだけ減ったら新規停止（解除は社長だけ）
    loss_run_rest: int = 2         # この回数続けて負けたら、翌朝7時まで新しく建てない
    # 資産が始めた時の何倍になったら、1回の損失をどこまで下げるか（攻め → 守り）
    growth_tiers: tuple = ((5.0, 0.015), (7.5, 0.01), (10.0, 0.0075), (15.0, 0.005))
    level_lookback: int = 200      # 線は直近この本数の足の値幅の中にあること
    api_fail_halt: int = 6         # 取引所に続けてこの回数届かなかったら新規停止（5分おきなら30分）

    def clamped(self):
        """上限 HARD を超えた値は HARD に丸める（設定ミスやAIの変な値から守る）"""
        d = asdict(self)
        for k in ("risk", "max_lev", "daily_loss", "level_max_dist", "level_changes_per_day", "max_drawdown"):
            d[k] = min(d[k], HARD[k])
        d["stop_min"] = max(d["stop_min"], HARD["stop_min"])
        d["stop_max"] = min(d["stop_max"], HARD["stop_max"])
        return Limits(**d)


class SafetyGuard:
    def __init__(self, broker, limits=None, state_dir=".", notify=print, now_ms=None, require_state=False):
        """require_state: 状態ファイルが必ずあるはずの本番（GitHub）では True。
        見つからない・壊れているときは、停止が消えた可能性があるので安全側に倒して止める。"""
        self.require_state = require_state
        self.b = broker
        self.lim = (limits or Limits()).clamped()
        self.dir = state_dir
        self.notify = notify
        self.now_ms = now_ms or (lambda: int(time.time() * 1000))
        self.state_path = os.path.join(state_dir, "safety_state.json")
        self.log_path = os.path.join(state_dir, "safety_log.jsonl")
        self._pending_alert = None
        self._last_checks = {}
        self._eq_before = None
        self.st = self._load()
        # ファイルに書いてある生存の記録（ハートビート）の時刻。保存するかどうかはこれと比べる
        self._hb_on_disk = self.st.get("heartbeat") or 0
        if self._pending_alert:
            self._save()
            self._log("stop", f"緊急停止: {self._pending_alert}。社長が確認して解除するまで止めます")

    # ================= 状態の保存（GitHub で毎回起動し直しても覚えている） =================
    def _load(self):
        base = {"day": None, "day_start_eq": None, "day_halted": False, "intents": [],
                "plan": None, "level_changes": [], "unknown_fill": False,
                "halts": [],              # 停止の記録 [{mode, reason, at}]。resume するまで消えない
                "loss_streak": 0,         # 日次損失上限で止まった日が何日続いているか
                "last_halt_day": None,
                "api_fails": 0,           # 取引所に続けて届かなかった回数
                "start_equity": None,     # 始めた時の資金（資産の倍率・減り幅の基準）
                "start_ms": None,         # 始めた時刻。取引の損益はここから数える（入金・出金は含めない）
                "day_start_tpnl": None,   # その日の始めの、取引の損益の累計
                "loss_run": 0,            # 続けて負けた回数
                "rest_until": 0,          # 連敗で休む期限（ミリ秒）
                # ---- 運用期間（20%停止の後は、社長が新しい期間を承認するまで再開しない） ----
                "period_no": 1,           # 今の運用期間の番号
                "periods": [],            # 終わった運用期間の記録（消さない）
                "period_dd_hit": False,   # 今の期間で20%停止に達したか
                "dd_run": 0,              # 20%停止で終わった期間が何回続いているか
                "pending_period": None,   # 社長が承認した新しい期間（次の見回りで始める）
                "first_equity": None,     # 最初の運用期間の始めの資金（リスクの段階の基準）
                "life_pnl_before": 0.0,   # 終わった期間の取引の損益の合計（入金・出金を含めない）
                "risk_cap": None,         # 段階で下げた1回の損失の割合。自動では上げない
                "data_blind": False,      # 取引の損益も入出金も取れない（新しく建てない）
                "last_seen": None}        # 最後に見た資金と取引の損益（毎日の要約に使う）
        problem = None
        if os.path.exists(self.state_path):
            try:
                with open(self.state_path) as f:
                    loaded = json.load(f)
                if not isinstance(loaded, dict) or not isinstance(loaded.get("halts", []), list):
                    raise ValueError("形がおかしい")
                base.update(loaded)
            except Exception as e:
                problem = f"状態ファイルが壊れている（{e}）"
        elif self.require_state:
            problem = "状態ファイルが見つからない"
        if problem is None and not os.path.exists(self.state_path) and _log_has_records(self.log_path):
            problem = "状態ファイルが無いのに監査記録が残っている（作り直された可能性）"
        if problem:
            got = _recover_from_log(self.log_path)
            for k in ("start_equity", "start_ms", "start_tpnl_offset", "rest_until", "period_no", "periods",
                      "period_dd_hit", "dd_run", "pending_period", "first_equity", "life_pnl_before", "risk_cap"):
                if got.get(k) is not None:
                    base[k] = got[k]
            for h in got.get("halts", []):
                if h not in base["halts"]:
                    base["halts"].append(h)
            if got:
                problem += "。監査記録から、始めた時の資金・停止を戻しました"
            at = datetime.fromtimestamp(self.now_ms() / 1000, JST).isoformat(timespec="seconds")
            base["halts"].append({"mode": HALT_NEW, "reason": problem + "。停止が消えた可能性があるので止めます", "at": at})
            base["baseline_unknown"] = base["start_equity"] is None and _log_has_records(self.log_path)
            self._pending_alert = problem
        return base

    def _save(self):
        tmp = self.state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, self.state_path)
        self._hb_on_disk = self.st.get("heartbeat") or 0

    def _log(self, kind, msg, **kw):
        rec = {"t": datetime.fromtimestamp(self.now_ms() / 1000, JST).isoformat(timespec="seconds"),
               "kind": kind, "msg": msg, **kw}
        with open(self.log_path, "a") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        if kind in ("block", "alert", "action", "stop"):
            self.notify(f"🛡 安全管理部: {msg}")

    # ================= 緊急停止 =================
    # 停止は safety_state.json に「理由と時刻つき」で残す。プログラムが再起動しても消えない。
    # 解除できるのは resume（社長の操作）だけ。安全管理部が自分で解除することはない。
    # 新規停止は新しく建てないだけで、持っているポジションと損切り注文には触らない。
    def kill_mode(self):
        modes = {h["mode"] for h in self.st["halts"]}
        if FLATTEN in modes:
            return FLATTEN
        return HALT_NEW if modes else NORMAL

    def halt(self, mode, why, tag=None):
        if mode not in (HALT_NEW, FLATTEN):
            raise ValueError(mode)
        if any(h["mode"] == mode and (h["reason"] == why or (tag and h.get("tag") == tag))
               for h in self.st["halts"]):
            return  # 同じ理由ですでに止まっている
        at = datetime.fromtimestamp(self.now_ms() / 1000, JST).isoformat(timespec="seconds")
        h = {"mode": mode, "reason": why, "at": at, **({"tag": tag} if tag else {})}
        self.st["halts"].append(h)
        self._save()
        self._log("stop", f"緊急停止: {'新規停止' if mode == HALT_NEW else '全部決済'}（{why}）", halt=h)

    def resume(self, by="社長"):
        """停止を解除する。20%停止だけは外さない（新しい運用期間の承認でだけ外れる）"""
        kept = [h for h in self.st["halts"] if h.get("tag") == DRAWDOWN]
        old = [h for h in self.st["halts"] if h.get("tag") != DRAWDOWN]
        self.st["halts"] = kept
        self.st["loss_streak"] = 0
        self._save()
        note = "。20%停止は解除できません（新しい運用期間の承認 new-period が必要）" if kept else ""
        self._log("action", f"{by}が停止を解除しました（解除した停止: {len(old)} 件）{note}",
                  released=old, kept=kept, resumed=True)

    # ================= 運用期間 =================
    # 20%停止で、その運用期間は終わり。再開は、社長が新しい運用期間を承認したときだけ。
    # 前の期間の損益は消さずに periods と監査記録に残す（rebase のような帳消しはしない）。
    def request_new_period(self, reason, by="社長", reverified=False):
        """社長の承認を受け付ける。(True, 説明) か (False, 断った理由)。
        今の資金は次の見回りで取引所から読み、そこで新しい期間を始める"""
        reason = (reason or "").strip()
        if not reason:
            return False, "理由が書かれていません（記録に残すため必要です）"
        if self.st.get("pending_period"):
            return False, "承認済みの新しい運用期間が、まだ始まっていません（次の見回りで始まります）"
        run = self.st.get("dd_run", 0) + (1 if self.st.get("period_dd_hit") else 0)
        if run >= DD_RUN_REVERIFY and not reverified:
            return False, (f"20%停止で終わった運用期間が {run} 回続いています。戦略の再検証が済むまで再開しません"
                           "（済んだら「再検証済み」の印をつけて承認してください）")
        at = datetime.fromtimestamp(self.now_ms() / 1000, JST).isoformat(timespec="seconds")
        self.st["pending_period"] = {"by": by, "reason": reason, "reverified": bool(reverified), "at": at}
        self._save()
        self._log("action", f"{by}が新しい運用期間（第{self.st['period_no'] + 1}期）を承認しました（{reason}）"
                            f"{'。戦略の再検証済み' if reverified else ''}。次の見回りで始めます",
                  pending_period=self.st["pending_period"])
        return True, "承認を受け付けました。次の見回りで新しい運用期間を始めます"

    def _start_new_period(self, eq):
        """承認された新しい運用期間を始める（見回りの中で、取引所の資金を読んだ後に呼ぶ）"""
        req = self.st["pending_period"]
        tp = self.trade_pnl()
        pnl, basis = (tp, "取引の損益") if tp is not None else (eq - self.st["start_equity"], "資金の増減")
        now_at = datetime.fromtimestamp(self.now_ms() / 1000, JST).isoformat(timespec="seconds")
        done = {"no": self.st["period_no"], "start_equity": self.st["start_equity"], "start_ms": self.st["start_ms"],
                "end_at": now_at, "end_equity": round(eq, 4), "pnl": round(pnl, 4), "basis": basis,
                "dd_hit": bool(self.st.get("period_dd_hit")), "next_by": req["by"], "next_reason": req["reason"],
                "reverified": req["reverified"]}
        self.st["periods"] = self.st.get("periods", []) + [done]
        if basis == "取引の損益":
            self.st["life_pnl_before"] = round(self.st.get("life_pnl_before", 0.0) + pnl, 6)
        self.st["dd_run"] = 0 if req["reverified"] else (self.st.get("dd_run", 0) + 1 if done["dd_hit"] else 0)
        if tp is not None and self.st.get("day_start_tpnl") is not None:
            # 今日の損失は続けて数える（新しい基準では、ここでの取引の損益がほぼ0になるため、ずらす）
            self.st["day_start_tpnl"] = self.st["day_start_tpnl"] - tp
        else:
            self.st["day_start_tpnl"] = None
        self.st.update(period_no=done["no"] + 1, period_dd_hit=False, pending_period=None,
                       start_equity=eq, start_ms=self.now_ms(), start_tpnl_offset=0.0)
        self.st["start_tpnl_offset"] = self._baseline_offset(eq)
        self.st["halts"] = [h for h in self.st["halts"] if h.get("tag") != DRAWDOWN]
        self._save()
        self._log("action", f"第{done['no']}期を終え、第{self.st['period_no']}期を始めました"
                            f"（第{done['no']}期の損益 {pnl:+,.2f} USD〔{basis}〕、新しい基準 {eq:,.2f} USD。"
                            f"20%停止で終わった期間の連続 {self.st['dd_run']} 回）",
                  closed_period=done, start_equity=eq, start_ms=self.st["start_ms"],
                  start_tpnl_offset=self.st["start_tpnl_offset"], period=self._period_snapshot())

    def _period_snapshot(self):
        return {k: self.st.get(k) for k in ("period_no", "periods", "period_dd_hit", "dd_run", "first_equity",
                                            "life_pnl_before", "risk_cap", "pending_period")}

    # ================= 取引の損益（入金・出金を含めない） =================
    # 口座の資金は入金・出金でも増減する。損失の判定（20%停止・日次損失・連敗）は、
    # 取引所の約定・資金調達料・含み損益から数えた「取引の損益」で行う。
    # 取れないときは、これまでどおり資金の増減で判断する（出金も損に見えるが、損を見逃すよりよい）。
    def trade_pnl(self):
        """始めた時からの取引の損益（USD）。取れなければ None"""
        since = self.st.get("start_ms")
        if not since or not hasattr(self.b, "trading_pnl"):
            return None
        try:
            v = self.b.trading_pnl(since)
            if not isinstance(v, (int, float)) or not math.isfinite(v):
                raise ValueError(f"数字でない（{v}）")
        except Exception as e:
            if not self.st.get("tpnl_failing"):
                self.st["tpnl_failing"] = True
                self._save()
                self._log("alert", f"取引の損益が取れません（{e}）。取れるまで、入出金を除いた資金の増減で損失を判断します"
                                   "（入出金も取れなければ、新しく建てません）")
            return None
        if self.st.get("tpnl_failing"):
            self.st["tpnl_failing"] = False
            self._save()
            self._log("info", "取引の損益がまた取れるようになりました")
        return float(v) + self.st.get("start_tpnl_offset", 0.0)

    def net_flows(self):
        """今の運用期間の始めからの入金 − 出金（USD）。取れなければ None"""
        if not hasattr(self.b, "net_flows") or not self.st.get("start_ms"):
            return None
        try:
            v = self.b.net_flows(self.st["start_ms"])
            return float(v) if isinstance(v, (int, float)) and math.isfinite(v) else None
        except Exception:
            return None

    def _period_loss(self, eq, tp):
        """今の運用期間の損失（USD、プラスが損）と、何で数えたか。
        取引の損益 → 取れなければ、資金の増減から入出金を引いたもの → それも取れなければ資金の増減（出金も損に見える）。
        取引の損益も入出金も取れないときは、新しく建てない（持っているポジションの損切りの管理は続ける）"""
        start = self.st["start_equity"]
        if tp is not None:
            lost, basis, blind = -tp, "取引の損益", False
        else:
            flows = self.net_flows()
            if flows is not None:
                lost, basis, blind = start + flows - eq, "資金の増減（入出金を除く）", False
            else:
                # 取引の損益を数えられない取引所（古いテスト用など）は、これまでどおり資金の増減で見る
                blind = hasattr(self.b, "trading_pnl")
                lost, basis = start - eq, "資金の増減"
        if blind != bool(self.st.get("data_blind")):
            self.st["data_blind"] = blind
            self._save()
            if blind:
                self._log("alert", "取引の損益も入出金も取れません。取れるまで新しく建てません"
                                   "（持っているポジションの損切りは見回りを続けます）", data_blind=True)
            else:
                self._log("info", "損失を数えられるようになったので、新しく建てるのを再開します", data_blind=False)
        return lost, basis

    def _baseline_offset(self, eq):
        """数え始めの時点で、取引の損益が (資金 − 始めた時の資金) になるように合わせる数。
        数え始めにポジションを持っていても、その含み損益を二重に数えないため"""
        try:
            raw = self.b.trading_pnl(self.st["start_ms"]) if hasattr(self.b, "trading_pnl") else 0.0
            raw = raw if isinstance(raw, (int, float)) and math.isfinite(raw) else 0.0
        except Exception:
            raw = 0.0
        return round((eq - self.st["start_equity"]) - raw, 6)

    def set_kill(self, mode, why=""):
        """古い呼び方。NORMAL は resume と同じ"""
        if mode == NORMAL:
            self.resume()
        else:
            self.halt(mode, why)

    # ================= 日次損失 =================
    # 1日 = 日本時間の朝7時から翌朝7時まで。
    # 上限に達したらその日は建てない → 翌朝7時に自動で再開して知らせる。
    # ただし2日続けて上限に達したら、社長が解除するまで止めたまま（立ち止まって見直す）。
    def _trading_day(self):
        t = datetime.fromtimestamp(self.now_ms() / 1000, JST) - timedelta(hours=DAY_START_HOUR)
        return t.date()

    def _day_check(self, eq, tp=None):
        today = self._trading_day()
        d = today.isoformat()
        if d != self.st["day"]:
            was_halted = self.st["day_halted"]
            self.st.update(day=d, day_start_eq=eq, day_start_tpnl=tp, day_halted=False, level_changes=[])
            last = self.st["last_halt_day"]
            if last and last != (today - timedelta(days=1)).isoformat():
                self.st["loss_streak"] = 0   # 上限で止まらなかった日を挟んだら数え直し
            self._save()
            if was_halted and self.kill_mode() == NORMAL:
                self._log("action", f"日付が変わったので再開します（資金 {eq:,.2f} USD から）")
        elif not self.st["day_halted"] and self._day_lost(eq, tp) > self.st["day_start_eq"] * self.lim.daily_loss:
            last = self.st["last_halt_day"]
            yesterday = (today - timedelta(days=1)).isoformat()
            self.st["loss_streak"] = self.st["loss_streak"] + 1 if last == yesterday else 1
            self.st.update(day_halted=True, last_halt_day=d)
            self._save()
            if self.st["loss_streak"] >= 2:
                self.halt(HALT_NEW, f"{self.st['loss_streak']}日続けて日次損失 {self.lim.daily_loss:.0%} に達した。"
                                    "社長が見直して解除するまで止めます")
            else:
                self._log("stop", f"今日の損失が {self.lim.daily_loss:.0%} を超えたので、今日はもう建てません"
                                  f"（明朝{DAY_START_HOUR}時に再開）")

    def _day_lost(self, eq, tp):
        """今日の損失（USD、プラスが損）。取引の損益が取れれば入金・出金を除いて数える"""
        if tp is not None and self.st.get("day_start_tpnl") is not None:
            return self.st["day_start_tpnl"] - tp
        return self.st["day_start_eq"] - eq

    # ================= 建てる前の検査 =================
    # ---- 損失の見積もり（手数料・滑り込み） ----
    def loss_per_btc(self, entry_px, stop_px):
        """1 BTC あたり、損切りまで行ったときの損失（値幅＋入る手数料＋出る手数料＋損切りの滑り）"""
        return abs(entry_px - stop_px) + entry_px * self.lim.fee + stop_px * (self.lim.fee + self.lim.stop_slip)

    def size_for(self, px, stop_pct, sz_decimals=5):
        """損切りまで行っても損失が資金の risk % に収まる量（BTC）。端数は切り捨て"""
        eq = self.b.equity()
        if not _good(eq) or not _good(px):
            return 0.0
        stop_px = px * (1 - stop_pct)
        sz = eq * self.risk_now(eq) / self.loss_per_btc(px, stop_px)
        sz = min(sz, eq * self.lim.max_lev / px)
        f = 10 ** sz_decimals
        return math.floor(sz * f) / f

    # ---- レバレッジの決め方 ----
    def plan_leverage(self, notional, avail, stop_dist):
        """(レバレッジ, "") か (None, 理由)。
        設定したレバレッジの上限（例: 5倍）を使う。分離マージンでは、急変で損切りを飛び越えても
        失うのはその証拠金までなので、倍率を上限に合わせて証拠金を小さくしておく。
        ただし清算価格が損切りに近すぎるなら、清算が遠くなる倍率まで下げる。
        分離マージンでは、清算までの距離 ≒ 1/レバレッジ − 維持証拠金率。"""
        if not avail > 0:
            return None, "使える証拠金がない"
        safe = math.floor(1 / (stop_dist * self.lim.liq_buffer + self.lim.maint))
        lev = int(min(self.lim.max_lev, safe))
        if lev < 1:
            return None, f"清算価格が近すぎる（損切り {stop_dist:.1%} に対して、1倍でも余裕が足りない）"
        if notional / lev > avail * self.lim.margin_use:
            why = "清算価格を遠ざけるために倍率を下げると、" if lev < self.lim.max_lev else ""
            return None, f"{why}証拠金が足りない（{lev}倍で {notional / lev:,.2f} USD 必要、使えるのは {avail:,.2f} USD）"
        return lev, ""

    # ---- 攻め → 守り（取引で増えた倍率で1回の損失を下げる） ----
    def growth_mult(self):
        """取引の利益で、最初の資金の何倍になったか。入金・出金は含めない。取れなければ None"""
        base = self.st.get("first_equity") or self.st.get("start_equity")
        tp = self.trade_pnl()
        if not base or tp is None:
            return None
        return (base + self.st.get("life_pnl_before", 0.0) + tp) / base

    def risk_now(self, eq=None):
        """今の1回の損失の割合。設定の値・取引の利益の倍率で決まる段階・前に下げた段階の、いちばん小さい値。
        段階で一度下げたら、自動では上げない（取引の損益が取れないときも、前に下げた段階のまま）。
        設定の値（今は1%）を超えることはない"""
        r = self.lim.risk
        mult = self.growth_mult()
        tier_r = None
        if mult is not None:
            for m, tier in self.lim.growth_tiers:
                if mult >= m:
                    tier_r = tier if tier_r is None else min(tier_r, tier)
        cap = self.st.get("risk_cap")
        if tier_r is not None and tier_r < r and (cap is None or tier_r < cap):
            self.st["risk_cap"] = tier_r
            self._save()
            self._log("action", f"取引の利益が最初の資金の {mult:.2f} 倍になったので、1回の損失を {tier_r:.2%} に下げます"
                                "（自動では上げません）", risk_cap=tier_r)
            cap = tier_r
        if tier_r is not None:
            r = min(r, tier_r)
        if cap is not None:
            r = min(r, cap)
        return r

    def check_entry(self, side, sz, entry_px, stop_px, intent_id):
        """建ててよいか。(True, "", レバレッジ) か (False, 理由, None)"""
        mode = self.kill_mode()
        if mode != NORMAL:
            return False, "緊急停止中", None
        if self.st["unknown_fill"]:
            return False, "前の注文が通ったか分からないまま（確認が取れるまで建てない）", None
        if self.st.get("data_blind"):
            return False, "取引の損益も入出金も取れない（損失を正しく数えられるまで建てない）", None
        if self.st.get("pending_period"):
            return False, "新しい運用期間が始まる前（次の見回りで始まる）", None
        eq = self.b.equity()
        avail = self.b.available()
        if (not _good(eq) or not _good(entry_px) or not isinstance(avail, (int, float))
                or not math.isfinite(avail) or not (isinstance(sz, (int, float)) and math.isfinite(sz))):
            self.halt(HALT_NEW, f"資金管理の計算がおかしい（資金 {eq}, 使える額 {avail}, 価格 {entry_px}, 量 {sz}）")
            return False, "計算の異常", None
        self._day_check(eq, self.trade_pnl())
        if self.st["day_halted"]:
            return False, "今日の損失上限に達している", None
        if self.now_ms() < self.st.get("rest_until", 0):
            t = datetime.fromtimestamp(self.st["rest_until"] / 1000, JST)
            return False, f"{self.lim.loss_run_rest}連敗したので休み中（{t:%m/%d %H:%M} まで）", None
        if intent_id in self.st["intents"]:
            return False, f"同じ合図で建てようとした（二重注文）: {intent_id}", None
        pos, _ = self.b.position()
        if pos:
            return False, f"すでにポジションがある（{pos} BTC）", None
        if any(not o.get("reduce_only", True) for o in self._orders()):
            return False, "建てる注文がすでに取引所に残っている（二重注文）", None
        if side not in (1, -1) or not (sz > 0):
            return False, f"量や向きがおかしい（{side}, {sz}）", None
        if not (stop_px > 0):
            return False, "損切りの値がない", None
        if (stop_px - entry_px) * side >= 0:
            return False, "損切りが逆側にある", None
        dist = abs(entry_px - stop_px) / entry_px
        if not (self.lim.stop_min - 1e-9 <= dist <= self.lim.stop_max + 1e-9):   # 計算の端数は許す
            return False, f"損切り幅 {dist:.2%} が範囲外（{self.lim.stop_min:.1%}〜{self.lim.stop_max:.1%}）", None
        loss = sz * self.loss_per_btc(entry_px, stop_px)
        risk = self.risk_now(eq)
        if loss > eq * risk * self.lim.loss_tolerance:
            return False, (f"損切りでの損失 {loss:.2f} USD（手数料・滑り込み）が"
                           f"上限 {eq * risk:.2f} USD（資金の {risk:.2%}）を超える"), None
        notional = sz * entry_px
        if notional > eq * self.lim.max_lev:
            return False, f"建てる額が資金の {self.lim.max_lev:g} 倍を超える", None
        lev, why = self.plan_leverage(notional, avail, dist)
        if lev is None:
            return False, why, None
        if self.now_ms() < self.st.get("cool_until", 0):
            return False, "止まっていた後の様子見中（損切りなどの確認が終わるまで）", None
        # 許可した理由を残す（監査記録）
        self._last_checks = {
            "資金": round(eq, 2), "使える証拠金": round(avail, 2),
            "損切りでの損失の見積もり": round(loss, 2), "損失の上限": round(eq * risk, 2), "1回の損失の割合": risk,
            "建てる額": round(notional, 2), "資金に対する倍率": round(notional / eq, 2),
            "レバレッジ": lev, "損切り幅": round(dist, 4),
            "清算までの距離の見積もり": round(1 / lev - self.lim.maint, 4),
            "今日の損失": round(self._day_lost(eq, self.trade_pnl()) / self.st["day_start_eq"], 4)
            if self.st.get("day_start_eq") else 0,
            "今日の損失の上限": self.lim.daily_loss,
        }
        return True, "", lev

    # ================= 建てる（損切りを置くところまでが1セット） =================
    def open_position(self, side, sz, ref_px, stop_pct, rr, intent_id):
        """戻り値: dict(entry, sz, sl, tp, lev) か None（建てなかった）"""
        stop_px = ref_px * (1 - side * stop_pct)
        ok, why, lev = self.check_entry(side, sz, ref_px, stop_px, intent_id)
        req = {"合図": intent_id, "向き": "ロング" if side == 1 else "ショート", "量": sz, "価格": ref_px,
               "損切り幅": stop_pct}
        if not ok:
            self._log("block", f"建てるのを止めました: {why}", decision="block", request=req, reason=why)
            return None
        self._log("allow", f"建てるのを許可: {req['向き']} {sz} BTC（{lev}倍）", decision="allow",
                  request=req, checks=self._last_checks)

        # 送る前に「この合図は使った」と記録する（途中で落ちても、起動し直して二度送らない）
        self.st["intents"] = (self.st["intents"] + [intent_id])[-100:]
        self._save()

        self._eq_before = self.b.equity()
        self._tpnl_before = self.trade_pnl()
        try:
            self._do("set_leverage", lev)
        except Exception as e:
            self._log("block", f"レバレッジを設定できないので建てません: {e}")
            return None

        try:
            fill, filled = self._do("market_open", side == 1, sz)
        except Exception as e:
            # 通信が切れた等。注文が通ったかどうか分からない → 送り直さず、取引所の状態を確かめる
            self._log("alert", f"注文の返事が来ません（{e}）。取引所の状態を確認します")
            try:
                pos, entry = self.b.position()
            except Exception as e2:
                self.st["unknown_fill"] = True
                self._save()
                self._log("alert", f"確認もできません（{e2}）。確認が取れるまで新しく建てません")
                return None
            if not pos:
                self._log("info", "注文は通っていませんでした")
                return None
            fill, filled = entry, abs(pos)
            self._log("alert", f"注文は通っていました（{pos} BTC @ {entry}）")

        sl = fill * (1 - side * stop_pct)
        tp = fill * (1 + side * stop_pct * rr) if rr else None   # rr が無い → 利確なし（損切りを追いかける）
        self.st["plan"] = {"side": side, "entry": fill, "sz": filled, "sl": sl, "tp": tp, "lev": lev,
                           "eq_before": self._eq_before, "tpnl_before": self._tpnl_before,
                           "opened_ms": self.now_ms()}
        self._save()
        if not self._place_exits_or_flatten(side, filled, sl, tp):
            return None
        self._log("info", f"建てた: {'ロング' if side == 1 else 'ショート'} {filled} @ {fill:.1f} "
                          f"損切り {sl:.1f}（{lev}倍）")
        return dict(entry=fill, sz=filled, sl=sl, tp=tp, lev=lev)

    # ================= 損切りを動かす（利益を守る方にだけ） =================
    def move_stop(self, new_sl, price, why=""):
        """損切りを new_sl に動かす（price は今の価格）。True: 動かした / False: 動かさなかった。
        守り: 損が大きくなる方には動かさない。今の価格に近すぎる（すぐ発動する）位置には置かない。
        新しい損切りを置いてから古いのを消すので、損切りが無い時間を作らない。"""
        if self.kill_mode() == FLATTEN:
            return False
        plan = self.st.get("plan")
        try:
            pos, _ = self.b.position()
        except Exception as e:
            self._log("alert", f"損切りを動かす前の確認ができません: {e}")
            return False
        if not pos or not plan:
            return False
        side = 1 if pos > 0 else -1
        if plan["side"] != side or not _good(new_sl):
            return False
        old = plan["sl"]
        if (new_sl - old) * side <= 0:
            return False                       # 損が大きくなる方・同じ位置には動かさない
        if not _good(price):
            return False
        if (price - new_sl) * side < price * MOVE_STOP_GAP:
            self._log("block", f"損切りを {new_sl:,.1f} に動かすのを止めました（今の価格 {price:,.1f} に近すぎる）")
            return False
        try:
            self._do("replace_sl", side == -1, abs(pos), new_sl)
        except Exception as e:
            self._log("alert", f"損切りを動かせませんでした（前の損切り {old:,.1f} のまま）: {e}")
            if not self._stops():
                self._place_exits_or_flatten(side, abs(pos), old, plan.get("tp"))
            return False
        plan["sl"] = new_sl
        self.st["plan"] = plan
        self._save()
        self._log("action", f"損切りを動かしました: {old:,.1f} → {new_sl:,.1f}{('（' + why + '）') if why else ''}",
                  decision="allow", request={"損切り": new_sl, "前の損切り": old})
        return True

    def _place_exits_or_flatten(self, side, sz, sl, tp):
        for attempt in (1, 2):
            try:
                self._do("place_tpsl", side == -1, sz, sl, tp)
                if self._stops():
                    return True
                raise RuntimeError("注文を出したのに損切りが取引所に見当たらない")
            except Exception as e:
                self._log("alert", f"損切りが置けません（{attempt}回目）: {e}")
        self._flatten("損切りが置けないポジションは持たない")
        self.halt(HALT_NEW, "損切り注文が置けなかった")
        return False

    def _flatten(self, why):
        """全部決済。順番が大事: 先に決済専用の成行で閉じ、閉じたのを確かめてから残りの注文を消す。
        閉じられなかったときは、損切り注文を絶対に消さない（無ければ置き直す）。"""
        for attempt in (1, 2, 3):
            try:
                pos, _ = self.b.position()
                if pos:
                    self._do("market_close")  # 決済専用（reduce-only）
                    pos, _ = self.b.position()
                if not pos:
                    try:
                        self._do("cancel_all")  # 閉じた後なので、残った損切り・利確を消しても安全
                    except Exception as e:
                        self._log("alert", f"決済はできたが残った注文を消せません（次の見回りで消します）: {e}")
                    self._closed(why)
                    self._log("action", f"全部決済しました（{why}）")
                    return True
            except Exception as e:
                self._log("alert", f"決済に失敗（{attempt}回目）: {e}")
        # 決済できない → 損切りだけは必ず残す。新規は止めて、人に知らせる
        self._keep_stop()
        self.set_kill(HALT_NEW, f"決済できない: {why}")
        self._log("alert", "🚨 決済できません。手で確認してください（新規は止めました。損切りは残しています）")
        return False

    def _keep_stop(self):
        """決済できなかったポジションに、損切り注文があることを確かめる。無ければ置く。"""
        try:
            pos, entry = self.b.position()
            if not pos or self._stops():
                return
            side = 1 if pos > 0 else -1
            plan = self.st.get("plan")
            if plan and plan["side"] == side:
                sl, tp = plan["sl"], plan["tp"]
            else:
                sl = entry * (1 - side * self.lim.stop_max)
                tp = entry * (1 + side * self.lim.stop_max * 2)
            self._do("place_tpsl", side == -1, abs(pos), sl, tp)
            self._log("action", f"決済できなかったので、損切り {sl:.1f} を置き直しました")
        except Exception as e:
            self._log("alert", f"損切りも置けません: {e}")

    def _closed(self, why, eq=None):
        """ポジションが無くなったときの記録。連敗を数え、続いたら翌朝7時まで休む"""
        plan = self.st.get("plan")
        self.st["plan"] = None
        if plan and plan.get("eq_before"):
            try:
                eq = eq if eq is not None else self.b.equity()
            except Exception:
                eq = None
            tp = self.trade_pnl() if plan.get("tpnl_before") is not None else None
            if eq is not None or tp is not None:
                # 取引の損益が取れれば、持っている間の入金・出金を除いて数える
                pnl = tp - plan["tpnl_before"] if tp is not None else eq - plan["eq_before"]
                self.st["loss_run"] = self.st.get("loss_run", 0) + 1 if pnl < 0 else 0
                self._log("info", f"決済: 損益 {pnl:+.2f} USD（{why}）。続けて負けた回数 {self.st['loss_run']}",
                          pnl=round(pnl, 4))
                self._log_stop_slip(plan, why)
                if self.st["loss_run"] >= self.lim.loss_run_rest:
                    until = _next_morning(datetime.fromtimestamp(self.now_ms() / 1000, JST))
                    self.st.update(rest_until=int(until.timestamp() * 1000), loss_run=0)
                    self._save()
                    self._log("stop", f"{self.lim.loss_run_rest}連敗したので、{until:%m/%d %H:%M} まで新しく建てません",
                              rest_until=self.st["rest_until"])
        self._save()

    def _log_stop_slip(self, plan, why):
        """損切りの設定価格と、実際の決済の約定価格の差を記録する（記録だけ。判断には使わない。
        読めなくても何も止めない）"""
        try:
            since = plan.get("opened_ms") or self.now_ms() - 7 * 86_400_000
            got = self.b.last_close_fill(since) if hasattr(self.b, "last_close_fill") else None
            if not got:
                return
            px, at = got
            side, sl = plan["side"], plan["sl"]
            slip = (sl - px) * side / sl            # プラスなら、損切りの値より悪い値で約定した
            self._log("info", f"決済の約定: {px:,.1f}（損切りの設定 {sl:,.1f}、差 {slip:+.3%}"
                              f"{'・損切りより悪い' if slip > 0 else ''}）",
                      fill={"sl_px": sl, "fill_px": round(px, 2), "slip_pct": round(slip * 100, 4),
                            "slip_usd": round((sl - px) * side * plan["sz"], 4), "side": side,
                            "sz": plan["sz"], "at": at, "why": why})
        except Exception as e:
            self._log("info", f"決済の約定価格を読めませんでした（記録だけなので続けます）: {e}")

    # ================= 毎回の見回り =================
    def audit(self):
        """ボットが動くたびに呼ぶ。ボットが無くても単独で動かせる。"""
        # 生存の記録（ハートビート）。前回から間が空いていたら、GitHub が止まっていた可能性がある
        now = self.now_ms()
        last = self.st.get("heartbeat")
        gap = bool(last and now - last > HEARTBEAT_GAP_MIN * 60_000)
        if gap:
            self.st["cool_until"] = now + COOL_MIN * 60_000
            self._log("alert", f"前回の見回りから {(now - last) / 60_000:.0f} 分空いていました（GitHub が止まっていた可能性）。"
                               f"損切りを確かめ、{COOL_MIN}分は新しく建てません")
        self.st["heartbeat"] = now
        # ファイルの時刻が4分以上古ければ書く（つなぎっぱなしで数秒おきに動くときに書きすぎないため）。
        # 「最後に保存した時刻」ではなく「ファイルにある時刻」と比べる。GitHub では毎回起動し直し、
        # 見回りの前に設定の検査などで保存が起きるので、前者と比べると時刻が書かれないままになっていた
        hb_due = gap or now - self._hb_on_disk >= HB_SAVE_MIN * 60_000
        if hb_due:
            self._save()
        try:
            eq = self.b.equity()
            pos, entry = self.b.position()
            orders = self._orders()
        except Exception as e:
            self.st["api_fails"] += 1
            self._save()
            self._log("alert", f"取引所に届きません（{self.st['api_fails']}回続けて: {e}）。取引所に置いた損切りが守ります")
            if self.st["api_fails"] >= self.lim.api_fail_halt:
                self.halt(HALT_NEW, f"HyperLiquid との通信の異常が続いている（{self.st['api_fails']}回）")
            return
        if self.st["api_fails"]:
            self.st["api_fails"] = 0
            self._save()
        if not _good(eq):
            self.halt(HALT_NEW, f"資金の値がおかしい（{eq}）")
            return
        if not self.st.get("start_equity"):
            self.st.update(start_equity=eq, start_ms=self.now_ms(), start_tpnl_offset=0.0)
            self.st["start_tpnl_offset"] = self._baseline_offset(eq)
            self._save()
            kind = "alert" if self.st.get("baseline_unknown") else "info"
            note = "（前の基準が分からないため。それまでの損失はここに含まれません）" if kind == "alert" else ""
            self._log(kind, f"始めた時の資金を記録しました: {eq:,.2f} USD{note}",
                      start_equity=eq, start_ms=self.st["start_ms"])
            self.st["baseline_unknown"] = False
            if not self.st.get("first_equity"):
                self.st["first_equity"] = eq
                self._save()
                self._log("info", f"最初の運用期間の資金を記録しました: {eq:,.2f} USD（リスクの段階の基準）",
                          first_equity=eq)
        elif not self.st.get("start_ms"):
            # この修正より前に始めた状態ファイル: ここから取引の損益を数える（それまでの取引は無い前提で、記録に残す）
            self.st["start_ms"] = self.now_ms()
            self.st["start_tpnl_offset"] = self._baseline_offset(eq)
            self._save()
            self._log("info", f"取引の損益をここから数えます（始めた時の資金 {self.st['start_equity']:,.2f} USD、"
                              f"それまでの増減 {self.st['start_tpnl_offset']:+,.2f} USD は損益に含めます）",
                      start_equity=self.st["start_equity"], start_ms=self.st["start_ms"],
                      start_tpnl_offset=self.st["start_tpnl_offset"])
        if not self.st.get("first_equity"):
            # この修正より前の状態ファイル: 今の運用期間の始めの資金を、リスクの段階の基準にする
            self.st["first_equity"] = self.st["start_equity"]
            self._save()
            self._log("info", f"リスクの段階の基準を記録しました: {self.st['first_equity']:,.2f} USD",
                      first_equity=self.st["first_equity"])
        if self.st.get("pending_period"):
            self._start_new_period(eq)
        tp = self.trade_pnl()
        self._day_check(eq, tp)
        lost, basis = self._period_loss(eq, tp)
        self.st["last_seen"] = {"eq": round(eq, 4), "tp": None if tp is None else round(tp, 4),
                                "at": datetime.fromtimestamp(self.now_ms() / 1000, JST).isoformat(timespec="seconds")}
        if hb_due:   # 生存の記録を書くとき（4分おき）に、最後に見た資金も書いておく（毎日の要約に使う）
            self._save()
        if lost >= self.st["start_equity"] * self.lim.max_drawdown - 1e-9:   # ちょうど20%でも止める
            if not self.st.get("period_dd_hit"):
                self.st["period_dd_hit"] = True
                self._save()
            self.halt(HALT_NEW, f"始めた時の資金 {self.st['start_equity']:,.2f} USD から {self.lim.max_drawdown:.0%} 以上の損失"
                                f"（{basis}で {-lost:+,.2f} USD）。第{self.st['period_no']}期はここで終わり。"
                                "社長が新しい運用期間を承認するまで再開しません", tag=DRAWDOWN)
        if self.st["unknown_fill"]:
            self.st["unknown_fill"] = False
            self._save()
            self._log("info", "取引所と連絡が戻りました")

        if self.kill_mode() == FLATTEN and (pos or orders):
            self._flatten("FLATTEN（全部決済）が出ている")
            return

        if not pos:
            if self.st["plan"] is not None:   # 取引所で損切りか利確が発動して、ポジションが無くなった
                self._closed("損切りか利確が発動", eq)
            if orders:  # ポジションが無いのに決済用の注文が残っている → 消す
                try:
                    self._do("cancel_all")
                    self._log("action", f"ポジションが無いのに残っていた注文 {len(orders)} 件を消しました")
                except Exception as e:
                    self._log("alert", f"残った注文を消せません: {e}")
            if self.st["plan"] is not None:
                self.st["plan"] = None
                self._save()
            return

        side = 1 if pos > 0 else -1
        # 大きすぎるポジション（手で建てた・二重に約定した 等）
        if abs(pos) * entry > eq * self.lim.max_lev * 1.05:
            self._flatten(f"ポジションが大きすぎる（資金の {abs(pos) * entry / eq:.1f} 倍）")
            self.halt(HALT_NEW, "ポジションと注文の記録が一致しない（大きすぎるポジション）")
            return
        plan = self.st.get("plan")
        if plan and abs(pos) > plan["sz"] * 1.05:
            self._flatten(f"予定より大きいポジション（{abs(pos)} > {plan['sz']}）。二重約定の疑い")
            self.halt(HALT_NEW, "ポジションと注文の記録が一致しない（二重約定の疑い）")
            return
        if not plan or plan["side"] != side:
            # 安全管理部が知らないポジション（手で建てた・記録が消えた 等）。損切りは下で確かめる
            self.halt(HALT_NEW, "ポジションと注文の記録が一致しない（安全管理部の知らないポジション）")

        stops = self._stops()
        if not stops:
            sl = plan["sl"] if plan and plan["side"] == side else entry * (1 - side * self.lim.stop_max)
            tp = plan["tp"] if plan and plan["side"] == side else entry * (1 + side * self.lim.stop_max * 2)
            self._log("alert", "損切り注文がありません。置き直します")
            self._place_exits_or_flatten(side, abs(pos), sl, tp)
            return
        # 損切りが遠すぎる（上限より大きく損する位置）。利益の側に動いた損切り（追いかけた後）は問題ない
        worst = min(stops) if side == 1 else max(stops)
        if (entry - worst) * side / entry > self.lim.stop_max * 1.01:
            self._log("alert", f"損切り {worst} が遠すぎます")
            self._flatten("損切りが上限より遠い")
            return
        # 清算価格が損切りより手前にある → 損切りの前に清算されてしまう
        try:
            liq = self.b.liquidation_px()
        except Exception:
            liq = None
        if liq and _good(liq) and (liq >= worst * 0.997 if side == 1 else liq <= worst * 1.003):
            self._log("alert", f"清算価格 {liq:,.1f} が損切り {worst:,.1f} より手前にあります")
            self._flatten("清算価格が損切りより手前")
            self.halt(HALT_NEW, "清算価格が損切りより手前にあった")

    # ================= 線の検査（Claude などの提案） =================
    def check_levels(self, new, price, highs, lows, old=None, source="auto"):
        """new: {"short": 値 or None, "long": 値 or None}。(True, []) か (False, [理由...])
        source="claude" のとき、おかしな線が来たら新規停止もする（AIの異常を疑う）"""
        bad = []
        s, l = new.get("short"), new.get("long")
        for name, v in (("ショート", s), ("ロング", l)):
            if v is None:
                continue
            if not isinstance(v, (int, float)) or not math.isfinite(v) or v <= 0:
                bad.append(f"{name}の線が数字でない（{v}）")
                continue
            if abs(v / price - 1) > self.lim.level_max_dist:
                bad.append(f"{name}の線 {v:,.0f} が今の価格から {abs(v / price - 1):.0%} 離れている")
            hs, ls = highs[-self.lim.level_lookback:], lows[-self.lim.level_lookback:]
            if len(hs) and not (min(ls) * 0.995 <= v <= max(hs) * 1.005):
                bad.append(f"{name}の線 {v:,.0f} が直近 {len(hs)} 本の値幅の外（実在しない価格）")
        if isinstance(s, (int, float)) and isinstance(l, (int, float)) and s >= l:
            bad.append(f"ショートの線 {s:,.0f} がロングの線 {l:,.0f} 以上（逆転）")
        if old is not None and new != old:
            changes = self.st["level_changes"]
            if len(changes) >= self.lim.level_changes_per_day:
                bad.append(f"今日はもう {len(changes)} 回線を変えている（多すぎ）")
        if bad:
            self._log("block", "線の変更を止めました: " + " / ".join(bad), decision="block",
                      source=source, request=new, reason=bad)
            if source == "claude":
                self.halt(HALT_NEW, "Claude から異常な線の変更が届いた: " + " / ".join(bad))
            return False, bad
        if old is not None and new != old:
            self.st["level_changes"].append(self.now_ms())
            self._save()
            self._log("allow", f"線の変更を許可: {old} → {new}", decision="allow", source=source,
                      checks={"今の価格": price, "今日の変更回数": len(self.st["level_changes"])})
        return True, []

    # ================= 設定の検査 =================
    def review_settings(self, proposed):
        """proposed: settings.json の中身 {"values": {...}, "changes": [{id, key, from, to, requested_by, requested_at}]}
        承認済みの設定を返す。検査に通った変更だけが入る。安全管理部の上限もこれに合わせる。"""
        now = datetime.fromtimestamp(self.now_ms() / 1000, JST)
        cur = dict(self.st.get("settings") or DEFAULT_SETTINGS)
        pending = [p for p in self.st.get("settings_pending", [])]
        done = set(self.st.get("settings_done", []))

        # 1. 待っていた「緩める変更」で、時刻が来たものを効かせる
        still = []
        for p in pending:
            if datetime.fromisoformat(p["effective_at"]) <= now:
                if cur.get(p["key"]) == p["from"]:
                    cur[p["key"]] = p["to"]
                    self._log("action", f"設定を変えました: {p['key']} {p['from']} → {p['to']}（申請 {p['id']}、待ち時間が過ぎた）")
                else:
                    self._log("block", f"設定 {p['key']} は待っている間にほかの変更があったので、申請 {p['id']} は取り消しました")
            else:
                still.append(p)
        pending = still

        values = (proposed or {}).get("values", {}) if isinstance(proposed, dict) else {}
        changes = (proposed or {}).get("changes", []) if isinstance(proposed, dict) else []
        unapproved = []
        for key, v in values.items():
            if key not in SETTINGS:
                self._log("block", f"知らない設定 {key} は使いません")
                continue
            if v == cur.get(key) or any(p["key"] == key and p["to"] == v for p in pending):
                continue
            rec = next((c for c in reversed(changes) if isinstance(c, dict) and c.get("key") == key
                        and c.get("to") == v and c.get("id") not in done), None)
            why = self._check_change(key, cur.get(key), v, rec, now)
            if rec is None:
                unapproved.append(f"{key}: {cur.get(key)} → {v}")
                continue
            done.add(rec["id"])
            if why:
                self._log("block", f"設定の変更を断りました: {key} {cur.get(key)} → {v}（{why}、申請 {rec['id']}）")
                continue
            if _is_looser(key, cur[key], v):
                eff = _next_morning(datetime.fromisoformat(rec["requested_at"]) + timedelta(hours=LOOSEN_WAIT_H))
                pending = [p for p in pending if p["key"] != key] + [
                    {"id": rec["id"], "key": key, "from": cur[key], "to": v, "effective_at": eff.isoformat()}]
                self._log("action", f"設定 {key} {cur[key]} → {v} は危ない方への変更なので、"
                                    f"{eff:%m/%d %H:%M} から効かせます（申請 {rec['id']}）")
            else:
                pending = [p for p in pending if p["key"] != key]   # 締める変更が来たら、待っていた緩める変更は取り消す
                self._log("action", f"設定を変えました: {key} {cur[key]} → {v}（申請 {rec['id']}）")
                cur[key] = v
        if unapproved:
            self.halt(HALT_NEW, "社長の申請記録が無い設定変更が届いた: " + " / ".join(unapproved))

        self.st.update(settings=cur, settings_pending=pending, settings_done=sorted(done)[-500:])
        self._save()
        self.lim = limits_from_settings(cur, self.lim)
        return dict(cur)

    def _check_change(self, key, old, new, rec, now):
        if rec is None:
            return "申請記録が無い"
        bad = _check_value(key, new)
        if bad:
            return bad
        if rec.get("requested_by") != "社長":
            return f"申請したのが社長ではない（{rec.get('requested_by')}）"
        if rec.get("from") != old:
            return f"申請の「変更前」{rec.get('from')} が今の値 {old} と違う（古い申請）"
        try:
            t = datetime.fromisoformat(rec["requested_at"])
            if t.tzinfo is None:
                raise ValueError("時差が無い")
        except Exception as e:
            return f"申請の時刻が読めない（{e}）"
        if t > now + timedelta(minutes=5):
            return "申請の時刻が未来"
        if now - t > timedelta(hours=REQUEST_MAX_AGE_H):
            return "1週間より古い申請"
        rule = SETTINGS[key]
        if _is_looser(key, old, new):
            if "max_step" in rule and new - old > rule["max_step"] + 1e-9:
                return f"一度に緩められるのは {rule['max_step']:g} まで"
            if "max_ratio" in rule and new > old * rule["max_ratio"]:
                return f"一度に増やせるのは {rule['max_ratio']:g} 倍まで"
            if key == "mode" and os.environ.get("OWNER_ALLOW_LIVE") != "yes":
                return "実取引への切り替えは、社長が GitHub に OWNER_ALLOW_LIVE=yes を手で置いてから"
        return None

    # ================= 注文はここからしか出ない =================
    def _do(self, name, *a):
        with self.b.gate():
            return getattr(self.b, name)(*a)

    def readonly(self):
        """ボットなど、ほかの部署に渡す窓口。見ることはできるが注文はできない"""
        return ReadOnlyBroker(self.b)

    # ================= 取引所の注文を共通の形で見る =================
    def _orders(self):
        return self.b.open_orders_std()

    def _stops(self):
        return [o["px"] for o in self._orders() if o["kind"] == "sl"]

    def status(self):
        return {"mode": self.kill_mode(), "limits": asdict(self.lim), **self.st}

    def summary(self, since_hours=24):
        """毎日の要約（GitHub の Issue に書いて、社長にメールで届ける）。秘密の値は入れない"""
        st = self.st
        seen = st.get("last_seen") or {}
        tp = seen.get("tp")
        start = st.get("start_equity")
        first = st.get("first_equity") or start
        life = st.get("life_pnl_before", 0.0) + (tp or 0.0)
        halts = st.get("halts") or []
        rows = [
            f"- 状態: {'止まっている' if halts else '動いている'}（{self.kill_mode()}）",
            f"- 運用期間: 第{st.get('period_no', 1)}期（始めの資金 {'未記録' if start is None else f'{start:,.2f} USD'}）",
            f"- 今の資金: {'不明' if seen.get('eq') is None else format(seen['eq'], ',.2f') + ' USD'}"
            f"（{(seen.get('at') or '記録なし')[:16].replace('T', ' ')} 時点）",
            f"- 今の期間の取引の損益: {'不明' if tp is None else f'{tp:+,.2f} USD'}",
            f"- 全期間の取引の損益: {life:+,.2f} USD（最初の資金 {'未記録' if first is None else f'{first:,.2f} USD'}）",
            f"- 1回の損失の割合: 設定 {self.lim.risk:.2%}" + (f"・段階で {st['risk_cap']:.2%} に下げ済み" if st.get("risk_cap") else ""),
            f"- 20%停止で終わった期間の連続: {st.get('dd_run', 0)} 回",
            f"- 損失を数えられない状態: {'はい（新しく建てない）' if st.get('data_blind') else 'いいえ'}",
        ]
        for h in halts:
            rows.append(f"- 停止: {h.get('reason')}（{h.get('at')}）")
        for p in (st.get("periods") or [])[-3:]:
            rows.append(f"- 第{p['no']}期: 損益 {p['pnl']:+,.2f} USD〔{p['basis']}〕、"
                        f"{'20%停止で終了' if p['dd_hit'] else '社長の承認で終了'}（{p['end_at']}）")
        plan = st.get("plan")
        if plan:
            rows.append(f"- 持っているポジション: {'ロング' if plan['side'] == 1 else 'ショート'} {plan['sz']} BTC"
                        f" @ {plan['entry']:,.1f}、損切り {plan['sl']:,.1f}（{plan.get('lev')}倍）")
        else:
            rows.append("- 持っているポジション: なし")
        rows += ["", f"**この{since_hours}時間の取引と出来事**"] + (self._recent_events(since_hours) or ["- なし"])
        return "\n".join(rows)

    # 要約に載せる出来事（建てた・損切りを動かした・決済・停止・警告など）。許可の記録や生存の記録は載せない
    _EVENT_HEADS = ("建てた:", "損切りを動かしました", "決済:", "決済の約定", "全部決済", "緊急停止", "建てるのを止めました",
                    "連敗", "今日の損失", "日付が変わったので再開", "第", "決済できません", "決済に失敗")

    def _recent_events(self, since_hours=24, limit=20):
        """監査記録から、直近 since_hours 時間の出来事を1行ずつ。同じ種類の警告が続いたら1行にまとめる"""
        import re
        since = datetime.fromtimestamp(self.now_ms() / 1000, JST) - timedelta(hours=since_hours)
        out, last_key = [], None
        try:
            lines = open(self.log_path, encoding="utf-8").read().splitlines()
        except OSError:
            return out
        for line in lines:
            try:
                r = json.loads(line)
                t = datetime.fromisoformat(r["t"])
            except (ValueError, KeyError, TypeError):
                continue
            msg = r.get("msg", "")
            if t < since or not (msg.startswith(self._EVENT_HEADS) or r.get("kind") in ("stop", "alert")):
                continue
            key = (r.get("kind"), re.sub(r"[\d,.:+-]+", "#", msg))
            if key == last_key:
                out[-1][1] += 1
                continue
            last_key = key
            out.append([f"- {t:%m/%d %H:%M} {msg}", 1])
        rows = [line + (f"（同じ知らせがほか {n - 1} 回）" if n > 1 else "") for line, n in out]
        if len(rows) > limit:
            rows = [f"- ほか {len(rows) - limit} 件（古い方は省略。全部は safety_log.jsonl）"] + rows[-limit:]
        return rows


# ================= 設定の検査 =================
# 設定は「本社ページで社長が申請 → 秘書（Claude）が settings.json に書く」流れで変わる。
# 秘書はAIなので、書いた内容をそのまま信じない。安全管理部が1件ずつ検査してから使う。
#
#   範囲   決められた範囲・刻み・選択肢の中か
#   申請   社長の申請記録（id・時刻・変更前→変更後）があるか。無い変更はAIの異常を疑って新規停止
#   向き   危ない方へ緩める変更は、一度に大きく変えられない。12時間以上たった次の朝7時から効く
#          安全な方へ締める変更は、すぐ効く
#   実取引 ペーパー→実取引の切り替えは、社長が GitHub に手で置く印（OWNER_ALLOW_LIVE=yes）が無いと通さない
SETTINGS = {
    "risk_pct":        dict(min=0.5, max=5, step=0.5, looser="up", max_step=1.0),
    "capital_cap_jpy": dict(min=10000, max=1000000, step=10000, looser="up", max_ratio=2.0),
    "max_leverage":    dict(min=1, max=10, step=1, looser="up", max_step=3),
    "stop_pct":        dict(min=0.5, max=5, step=0.5, looser=None),
    "rr":              dict(min=1, max=4, step=0.5, looser=None),
    "daily_loss_pct":  dict(min=1, max=10, step=1, looser="up", max_step=2),
    "alert_15m_pct":   dict(min=1, max=10, step=0.5, looser="up", max_step=2),
    "alert_1h_pct":    dict(min=2, max=15, step=0.5, looser="up", max_step=3),
    "trigger":         dict(choices=("touch", "close"), looser=None),
    "level_approval":  dict(choices=("auto", "manual"), looser_to="auto"),
    "mode":            dict(choices=("paper", "live"), looser_to="live"),
}
DEFAULT_SETTINGS = {"risk_pct": 2, "capital_cap_jpy": 20000, "max_leverage": 5, "stop_pct": 2, "rr": 2,
                    "daily_loss_pct": 4, "alert_15m_pct": 3, "alert_1h_pct": 5, "trigger": "close",
                    "level_approval": "auto", "mode": "paper"}
REQUEST_MAX_AGE_H = 24 * 7   # 1週間より古い申請は使わない
LOOSEN_WAIT_H = 12           # 緩める変更は12時間以上たった次の朝7時から
MOVE_STOP_GAP = 0.002        # 損切りは今の価格から0.2%以上離す（置いた瞬間に発動しないように）
HEARTBEAT_GAP_MIN = 30       # 見回りの間がこれより空いたら「止まっていた」とみなす（5分おきの予定）
COOL_MIN = 10                # 止まっていた後、新しく建てない時間
HB_SAVE_MIN = 4              # 生存の記録をファイルに書くのは、ファイルの時刻がこれより古いとき


def _check_value(key, v):
    rule = SETTINGS[key]
    if "choices" in rule:
        return None if v in rule["choices"] else f"選べない値（{v}）"
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return f"数字でない（{v}）"
    if not (rule["min"] <= v <= rule["max"]):
        return f"範囲外（{rule['min']:g}〜{rule['max']:g}）"
    if abs(round((v - rule["min"]) / rule["step"]) * rule["step"] + rule["min"] - v) > 1e-9:
        return f"刻みが合わない（{rule['step']:g}ごと）"
    return None


def _is_looser(key, old, new):
    rule = SETTINGS[key]
    if rule.get("looser") == "up":
        return new > old
    if "looser_to" in rule:
        return new == rule["looser_to"] and old != new
    return False


def limits_from_settings(values, base=None):
    """承認済みの設定から、安全管理部の上限を作る"""
    d = asdict(base or Limits())
    d.update(risk=values["risk_pct"] / 100, max_lev=values["max_leverage"],
             daily_loss=values["daily_loss_pct"] / 100)
    return Limits(**d).clamped()


class ReadOnlyBroker:
    """読み取り専用の窓口。資金・ポジション・注文を見るだけ。注文の操作は PermissionError"""
    _ALLOWED = ("equity", "available", "position", "liquidation_px", "open_orders_std", "open_orders", "trading_pnl",
                "net_flows", "last_close_fill")

    def __init__(self, broker):
        object.__setattr__(self, "_b", broker)

    def __getattr__(self, name):
        if name in self._ALLOWED:
            return getattr(self._b, name)
        if name == "check":
            # ペーパー取引だけ: 取引所の代わりに損切り・利確を発動させる（注文を出すわけではない）
            # 本物の取引所には無いので「無い」と答える（hasattr が False になるように）
            if hasattr(self._b, "check"):
                return self._b.check
            raise AttributeError("check")
        raise PermissionError(f"{name}: この窓口では注文できません（安全管理部を通してください）")

    def __setattr__(self, name, value):
        raise PermissionError("読み取り専用です")


def heartbeat_status(state, now_ms, max_gap_min=HEARTBEAT_GAP_MIN):
    """見張り役（Claude の巡回など）が使う。状態ファイルから、ボットが動いているかを判定する"""
    hb = (state or {}).get("heartbeat")
    if not hb:
        return {"ok": False, "reason": "一度も動いた記録がない", "last": None, "gap_min": None}
    gap = (now_ms - hb) / 60_000
    last = datetime.fromtimestamp(hb / 1000, JST).isoformat(timespec="minutes")
    halts = (state or {}).get("halts", [])
    if gap > max_gap_min:
        return {"ok": False, "reason": f"{gap:.0f}分動いていない（GitHub が止まっている可能性）",
                "last": last, "gap_min": round(gap), "halts": halts}
    return {"ok": True, "reason": "動いている", "last": last, "gap_min": round(gap), "halts": halts}


def _log_has_records(path):
    try:
        return os.path.getsize(path) > 0
    except OSError:
        return False


def _recover_from_log(path):
    """監査記録から、始めた時の資金・停止・連敗の休みを戻す（状態ファイルが消えた・壊れたとき）"""
    import re
    got, halts = {}, []
    try:
        lines = open(path, encoding="utf-8").read().splitlines()
    except OSError:
        return got
    for line in lines:
        try:
            r = json.loads(line)
        except ValueError:
            continue
        if "start_equity" in r:
            got["start_equity"], got["start_ms"] = r["start_equity"], r.get("start_ms")
            if "start_tpnl_offset" in r:
                got["start_tpnl_offset"] = r["start_tpnl_offset"]
        else:
            m = re.match(r"始めた時の資金を記録しました: ([\d,.]+) USD", r.get("msg", ""))
            if m:   # この修正より前の記録（時刻は記録の時刻を使う）
                got["start_equity"] = float(m.group(1).replace(",", ""))
                got["start_ms"] = int(datetime.fromisoformat(r["t"]).timestamp() * 1000)
            elif r.get("msg", "").startswith("始めた時の資金を記録し直します"):
                got.pop("start_equity", None)
                got.pop("start_ms", None)
        snap = r.get("period")
        if isinstance(snap, dict):
            got.update({k: v for k, v in snap.items() if v is not None or k in ("pending_period", "risk_cap")})
        for k in ("first_equity", "risk_cap", "pending_period"):
            if k in r:
                got[k] = r[k]
        if r.get("halt"):
            halts.append(r["halt"])
            if r["halt"].get("tag") == DRAWDOWN:
                got["period_dd_hit"] = True
        elif r.get("kind") == "stop" and r.get("msg", "").startswith("緊急停止: "):
            m = re.match(r"緊急停止: (新規停止|全部決済)（(.*)）$", r["msg"])
            halts.append({"mode": HALT_NEW if not m or m.group(1) == "新規停止" else FLATTEN,
                          "reason": m.group(2) if m else r["msg"], "at": r.get("t")})
        if r.get("resumed") or (r.get("kind") == "action" and "停止を解除しました" in r.get("msg", "")):
            halts = list(r.get("kept") or [])
        if r.get("closed_period"):   # 新しい運用期間が始まった: 20%停止は外れた
            halts = [h for h in halts if h.get("tag") != DRAWDOWN]
            got["period_dd_hit"] = False
        if r.get("rest_until"):
            got["rest_until"] = r["rest_until"]
    if halts:
        got["halts"] = halts
    return got


def _next_morning(t):
    """t 以降で最初の朝7時（日本時間）"""
    t = t.astimezone(JST)
    m = t.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    return m if m >= t else m + timedelta(days=1)


def _good(x):
    return isinstance(x, (int, float)) and math.isfinite(x) and x > 0


# ================= テストストップ（お金を使わない訓練） =================
def drill(notify=print):
    """作り物の取引所でポジションを持ち、止める仕組みが本当に動くか確かめる。"""
    import tempfile
    from exchange import PaperBroker

    class M:
        px = 50000.0

        def mid(self):
            return self.px

        def now_ms(self):
            return int(time.time() * 1000)

    d = tempfile.mkdtemp()
    m = M()
    b = PaperBroker(m, equity=1000)
    g = SafetyGuard(b, Limits(), d, notify=lambda x: None, now_ms=m.now_ms)
    out = []

    def item(name, ok):
        out.append((name, ok))
        notify(f"  {'✅' if ok else '❌'} {name}")

    r = g.open_position(1, g.size_for(50000, 0.02), 50000, 0.02, 2, "drill-1")
    item("建てると同時に損切りが置かれる", r is not None and bool(g._stops()))
    g.set_kill(HALT_NEW, "訓練")
    item("新規停止中は新しく建てない", g.open_position(1, g.size_for(50000, 0.02), 50000, 0.02, 2, "drill-2") is None)
    item("新規停止中もポジションと損切りは残る", b.position()[0] != 0 and bool(g._stops()))
    g2 = SafetyGuard(b, Limits(), d, notify=lambda x: None, now_ms=m.now_ms)
    item("再起動しても停止が残る（理由と時刻つき）",
         g2.kill_mode() == HALT_NEW and g2.st["halts"][0]["reason"] == "訓練" and g2.st["halts"][0]["at"])
    g.set_kill(FLATTEN, "訓練")
    g.audit()
    item("全部決済の指示で決済され、注文も消える", b.position()[0] == 0 and not g._orders())
    g.set_kill(NORMAL)
    item("解除すると止まっていない状態に戻る", g.kill_mode() == NORMAL)
    ok = all(x for _, x in out)
    notify("テストストップ: " + ("すべて正常" if ok else "異常あり"))
    return ok


def main():
    import sys
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    # 状態ファイルの場所。GitHub では SAFETY_STATE_DIR=state（bot-state ブランチを取り出した場所）
    here = os.environ.get("SAFETY_STATE_DIR") or os.path.dirname(os.path.abspath(__file__))
    if cmd == "drill":
        raise SystemExit(0 if drill() else 1)

    class _NoBroker:  # 状態ファイルを触るだけなので取引所は不要
        pass
    g = SafetyGuard(_NoBroker(), state_dir=here)
    why = " ".join(sys.argv[2:]) or "手動"
    if cmd == "heartbeat":
        st = json.load(open(g.state_path)) if os.path.exists(g.state_path) else {}
        r = heartbeat_status(st, int(time.time() * 1000), float(sys.argv[2]) if len(sys.argv) > 2 else HEARTBEAT_GAP_MIN)
        print(json.dumps(r, ensure_ascii=False, indent=1))
        raise SystemExit(0 if r["ok"] else 1)
    if cmd == "summary":
        print(g.summary())
        return
    if cmd == "log":
        n = int(sys.argv[2]) if len(sys.argv) > 2 else 20
        if os.path.exists(g.log_path):
            for line in open(g.log_path, encoding="utf-8").readlines()[-n:]:
                r = json.loads(line)
                print(f"{r['t'][:16]} {r['kind']:6} {r['msg']}")
        return
    if cmd == "init":
        if os.path.exists(g.state_path):
            print("状態ファイルはもうあります")
        else:
            g._save()
            print("状態ファイルを作りました（リポジトリに保存してください）")
    elif cmd == "stop":
        g.halt(HALT_NEW, why)
    elif cmd == "flatten":
        g.halt(FLATTEN, why + "（次の見回りで全部決済）")
    elif cmd == "rebase":
        # 廃止: 始めた時の資金を記録し直すと、それまでの損失が消えてしまうため
        print("rebase は廃止しました（過去の損失を消さないため）。入金・出金は損失の計算から自動で除かれます。"
              "基準を新しくしたいときは、新しい運用期間（new-period）を社長が承認してください")
        raise SystemExit(1)
    elif cmd == "new-period":
        args = [a for a in sys.argv[2:] if a != "--reverified"]
        ok, msg = g.request_new_period(" ".join(args), reverified="--reverified" in sys.argv[2:])
        print(msg)
        if not ok:
            raise SystemExit(1)
    elif cmd == "resume":
        g.resume()
    print(json.dumps(g.status(), ensure_ascii=False, indent=1))


if __name__ == "__main__":
    main()
