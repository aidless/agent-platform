#!/usr/bin/env python3
"""M1 网关的 span/请求落盘契约（回归用；见 notes/five-questions-2026-12-04.md 第 1/3 条）。

为什么需要这个文件：`make smoke-offline` 只验证「10 个模块各自的断言 PASS」，
但 M1 的 span 落盘有两条**只在并发或落盘失败时才暴露**的契约，冒烟跑不到：

  1. 一条 chat 的 span 必须在返回前落盘（否则 M2 立刻读库会少 span，
     而 M2 自己的断言只查 `spans >= traces*2`，丢一半也能过）。
  2. 并发下 span 的 trace_id 不能串线（serve() 用的是 ThreadingHTTPServer，
     旧实现在 200 并发请求里出现 37 条 trace 的 span 数 != 2、7 条 trace 丢失）。

跑法：`make gateway-test`（等价 `python3 -m unittest tests/test_gateway_spans.py -v`）。
只用 stdlib + src/aplat，不引入 pytest。
"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from aplat import common as C                      # noqa: E402
from aplat.gateway import ChatRequest, LLMGateway  # noqa: E402
from aplat.ollama_client import OllamaClient       # noqa: E402


class OkClient(OllamaClient):
    """不联网的确定性上游：返回非空内容，避免走空回答/降级分支。"""

    def __init__(self) -> None:
        super().__init__(offline=True)

    def chat(self, **kw):  # noqa: ANN003
        return {"content": "好的，这是回答" * 3,
                "prompt_eval_count": 12, "eval_count": 30}


def _req(text: str = "q") -> ChatRequest:
    return ChatRequest(messages=[{"role": "user", "content": text}],
                       model="", route="default")


class GatewayPersistenceTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "g.db"
        self.gw = LLMGateway(self.db, OkClient())

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _rows(self, sql: str):
        with C.db(self.db) as conn:
            return conn.execute(sql).fetchall()

    def test_span_visible_immediately_after_chat(self) -> None:
        """chat 返回时 span 与请求行都已经在库里（M2 立刻读的契约）。"""
        self.gw.chat(_req())
        spans = self._rows("SELECT trace_id, name, status FROM span")
        self.assertEqual(len(spans), 2, f"一次 chat 应落 2 个 span，实际 {len(spans)}")
        self.assertEqual({r["name"] for r in spans}, {"cache", "upstream"})
        self.assertEqual(len({r["trace_id"] for r in spans}), 1, "两个 span 必须同 trace")
        self.assertEqual(len(self._rows("SELECT request_id FROM gateway_request")), 1)

    def test_concurrent_chats_do_not_mix_traces(self) -> None:
        """8 线程 × 25 请求：trace 数 == 请求数，每个 trace 恰好 2 个 span。

        旧实现（共享实例属性 _current_trace）在本机实测 200 并发时只剩 193 个
        trace、37 个 trace 的 span 数 != 2、upstream span 只落 159/200。
        """
        n = 200

        def one(i: int) -> str:
            return self.gw.chat(_req(f"q{i}")).request_id

        with ThreadPoolExecutor(max_workers=8) as ex:
            rids = list(ex.map(one, range(n)))
        self.assertEqual(len(set(rids)), n)
        rows = self._rows(
            "SELECT trace_id, COUNT(*) c, SUM(name='upstream') up FROM span GROUP BY trace_id")
        self.assertEqual(len(rows), n, f"trace 数应等于请求数 {n}，实际 {len(rows)}")
        bad = [(r["trace_id"], r["c"]) for r in rows if r["c"] != 2]
        self.assertEqual(bad, [], f"有 trace 的 span 数不是 2：{bad[:5]}")
        self.assertEqual(sum(r["up"] for r in rows), n)
        self.assertEqual(len(self._rows("SELECT request_id FROM gateway_request")), n)

    def test_span_flush_failure_does_not_break_business(self) -> None:
        """span/请求行的落盘失败只降级：chat 必须照常返回。

        注意口径：不带 idempotency_key 时，落库只发生在 `_flush_spans()`，
        它自己吞异常；带 key 时 `_lookup_idem()` 在业务路径上且**故意不吞**
        （见下一个用例：存储不可用时宁可 500 也不冒重复扣费的风险）。
        """
        real_db = C.db

        def broken_db(*a, **kw):  # noqa: ANN002, ANN003
            raise sqlite3.OperationalError("disk I/O error")

        C.db = broken_db
        try:
            resp = self.gw.chat(_req())          # 无 idempotency_key
        finally:
            C.db = real_db
        self.assertEqual(resp.status, "ok")
        self.assertTrue(resp.content)

    def test_idempotency_lookup_fails_closed(self) -> None:
        """存储不可用时幂等查询失败要上抛（fail-closed，不静默当成「没命中」）。

        这是一条**有意为之**的策略而不是事故：幂等查询在业务路径上，
        吞掉异常就等于在存储坏掉时放弃「同一 key 只执行一次」的承诺，
        可能重复扣费。改成 fail-open 属于产品决策，不该在审计里顺手改；
        本用例把当前行为钉住，避免以后悄悄变成「静默重复执行」。
        """
        real_db = C.db

        def broken_db(*a, **kw):  # noqa: ANN002, ANN003
            raise sqlite3.OperationalError("disk I/O error")

        C.db = broken_db
        try:
            with self.assertRaises(sqlite3.OperationalError):
                self.gw.chat(ChatRequest(messages=[{"role": "user", "content": "q"}],
                                         model="", route="default",
                                         idempotency_key="k-on-broken-db"))
        finally:
            C.db = real_db

    def test_replay_path_writes_its_spans(self) -> None:
        """幂等命中（cache/upstream 两个 span + 一条请求行）在返回前落盘。"""
        req = ChatRequest(messages=[{"role": "user", "content": "q"}],
                          model="", route="default", idempotency_key="same-key")
        first = self.gw.chat(req)
        second = self.gw.chat(req)
        self.assertTrue(second.cache_hit)
        self.assertEqual(second.replay_of, first.request_id)
        names = [r["name"] for r in self._rows(
            "SELECT name FROM span WHERE trace_id=(SELECT trace_id FROM span "
            "ORDER BY start_mono DESC, name LIMIT 1)")]
        self.assertIn("cache", names)
        self.assertEqual(len(self._rows("SELECT request_id FROM gateway_request")), 2)


if __name__ == "__main__":
    unittest.main()
