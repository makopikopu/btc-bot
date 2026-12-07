"""線（ゾーン）の計算。バックテストと本番ボットで同じものを使う。

  L = ショートの線（いちばん新しいスイング安値）
  U = ロングの線（直前に割れた線）
  L を割る → U ← 古い L、L は次のスイング安値が確定するまで空き
  U を抜く → L ← 古い U、U は次のスイング高値が確定するまで空き
  線の内側で足が引けたら、その向きのエントリーを「準備OK（armed）」にする
"""
from collections import deque


class ZoneTracker:
    def __init__(self, trigger="touch", pivot_k=3, init_n=20):
        self.trigger = trigger
        self.k = pivot_k
        self.init_n = init_n
        self.L = self.U = None
        self.armed_s = self.armed_l = True
        self.lows = deque(maxlen=2 * pivot_k + 1)
        self.highs = deque(maxlen=2 * pivot_k + 1)

    # 最初の線：直近 init_n 本の最安値・最高値
    def seed(self, highs, lows):
        self.L = min(lows[-self.init_n:])
        self.U = max(highs[-self.init_n:])
        self.armed_s = self.armed_l = True
        for h, l in zip(highs[-2 * self.k:], lows[-2 * self.k:]):
            self.highs.append(h)
            self.lows.append(l)

    def broke_down(self, low, close, lvl=None):
        lvl = self.L if lvl is None else lvl
        return lvl is not None and (low < lvl if self.trigger == "touch" else close < lvl)

    def broke_up(self, high, close, lvl=None):
        lvl = self.U if lvl is None else lvl
        return lvl is not None and (high > lvl if self.trigger == "touch" else close > lvl)

    def entry_signal(self, high, low, close):
        """この足（または今の価格）で入るなら (向き, 線)。向き: -1 ショート / 1 ロング"""
        if self.armed_s and self.broke_down(low, close):
            return -1, self.L
        if self.armed_l and self.broke_up(high, close):
            return 1, self.U
        return None, None

    def disarm(self, side):
        if side == -1:
            self.armed_s = False
        else:
            self.armed_l = False

    def update(self, o, h, l, c):
        """足が確定したら呼ぶ。線を引き直す。変わったら True"""
        before = (self.L, self.U)
        down, up = self.broke_down(l, c), self.broke_up(h, c)
        if down and up:  # 同じ足で両方 → 足の向きで判断
            down, up = c < o, c >= o
        if down:
            self.U, self.L, self.armed_s = self.L, None, False
        elif up:
            self.L, self.U, self.armed_l = self.U, None, False

        self.lows.append(l)
        self.highs.append(h)
        k = self.k
        if len(self.lows) == 2 * k + 1:
            lows, highs = list(self.lows), list(self.highs)
            pl, ph = lows[k], highs[k]
            if self.L is None and pl < min(lows[:k]) and pl <= min(lows[k + 1:]) \
                    and (self.U is None or pl < self.U):
                self.L = pl
            if self.U is None and ph > max(highs[:k]) and ph >= max(highs[k + 1:]) \
                    and (self.L is None or ph > self.L):
                self.U = ph

        if self.L is not None and c > self.L:
            self.armed_s = True
        if self.U is not None and c < self.U:
            self.armed_l = True
        return (self.L, self.U) != before

    def state(self):
        return dict(L=self.L, U=self.U, armed_short=self.armed_s, armed_long=self.armed_l)
