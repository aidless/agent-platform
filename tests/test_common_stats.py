#!/usr/bin/env python3
"""`C.bootstrap_ci` 的统计口径契约（见 notes/five-questions-2026-12-04.md 第 3/5 条）。

旧实现：`stat` 不是 "mean" 时一律 percentile(a, 0.5)，且没有任何参数能改分位点。
于是一个想报 p95 的调用方写 `bootstrap_ci(xs, "p95")` 会拿到**中位数**，
而报告里印的仍是 "p95"。这里把「未知 stat 必须报错」钉住。
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aplat import common as C  # noqa: E402


class BootstrapCITest(unittest.TestCase):
    def test_median_ci_brackets_sample_median(self) -> None:
        xs = [10.0, 11.0, 12.0, 13.0, 99.0]
        lo, hi = C.bootstrap_ci(xs, "median")
        self.assertLessEqual(lo, hi)
        self.assertGreaterEqual(hi, 10.0)
        self.assertLessEqual(lo, 99.0)

    def test_unknown_stat_fails_closed(self) -> None:
        """p95/p99 这类没实现的分位点必须报错，不能静默退化成中位数。"""
        for stat in ("p95", "p99", "median-ish", ""):
            with self.assertRaises(ValueError, msg=stat):
                C.bootstrap_ci([1.0, 2.0, 3.0], stat)

    def test_small_sample_returns_zero_pair(self) -> None:
        self.assertEqual(C.bootstrap_ci([1.0, 2.0], "median"), (0.0, 0.0))

    def test_deterministic_for_same_seed(self) -> None:
        a = C.bootstrap_ci([1.0, 2.0, 3.0, 4.0], "mean")
        b = C.bootstrap_ci([1.0, 2.0, 3.0, 4.0], "mean")
        self.assertEqual(a, b)


if __name__ == "__main__":
    unittest.main()
