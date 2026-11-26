"""Hand-built fixture days. Bar i starts at 09:30 + i minutes."""
import numpy as np

from orbfvg.sessions import Day


class DayBuilder:
    """Quiet day around 100.00 (range 99.95-100.05) you can edit bar by bar."""

    def __init__(self, n=390, price=100.0):
        self.o = np.full(n, price)
        self.c = np.full(n, price)
        self.h = np.full(n, price + 0.05)
        self.l = np.full(n, price - 0.05)
        self.n = n

    def bar(self, i, o, h, l, c):
        self.o[i], self.h[i], self.l[i], self.c[i] = o, h, l, c
        return self

    def flat_from(self, i, price):
        """Every bar from i on sits quietly at price."""
        self.o[i:] = price
        self.c[i:] = price
        self.h[i:] = price + 0.02
        self.l[i:] = price - 0.02
        return self

    def build(self, date="2024-03-05"):
        m = 570 + np.arange(self.n)
        return Day(date, m, self.o.copy(), self.h.copy(), self.l.copy(), self.c.copy(),
                   np.full(self.n, 1000.0))


def long_setup_day():
    """OR 99.95-100.05. 1-min breakout at bar 16 (09:46), FVG c1=16,c2=17,c3=18.

    c1: closes above range  (h 100.10, l 100.00)
    c2: big bull body 100.10 -> 100.60
    c3: low 100.30 > c1 high 100.10  => gap. Entry limit 100.10, stop 100.00 - 0.01.
    """
    b = DayBuilder()
    b.bar(15, 100.00, 100.05, 99.98, 100.02)
    b.bar(16, 100.02, 100.10, 100.00, 100.08)
    b.bar(17, 100.10, 100.62, 100.08, 100.60)
    b.bar(18, 100.55, 100.70, 100.30, 100.65)
    return b
