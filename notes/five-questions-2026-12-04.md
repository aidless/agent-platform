# agent-platform 五问审计（full 级，2026-12-04）

> 题面：`python3 scripts/five_questions.py prompt --project agent-platform`（五条 + 通用约束 1–7）。
> 对象：`agent-platform` @ `d78f3b1`（本地未 push）。所有数字来自本机实测，命令与输出原文在下面各节；
> 没测的部分显式写「未测量」，没有一条数字来自估算或记忆。
> 资源：`python3 scripts/resource-guard.py --check` → **exit 2 = crit**，唯一原因是磁盘
> （`/ 已用 96.1% > 95.0%且只剩 17.61G < 20.0G`，`extra: 磁盘 crit：只告警，不熔断 CPU`）。
> 按「非 0 就降规模」，本轮全部命令 `nice -n 15`（+ `timeout`），未跑 GPU / Docker 模块。

## 基线（改任何东西之前）

```
$ make smoke-offline
  PASS  src/m1_gateway.py  …  PASS  src/m9_exec_eval.py
smoke-offline: 10 passed, 0 failed        # rc=0

$ python3 -m unittest demo/test_demo.py
Ran 16 tests in 3.691s — OK

$ cd framework-agent && PYTHONPATH=src python3 -m pytest -q
40 passed in 8.25s
```

单模块 `--smoke` 墙钟/峰值 RSS（`/usr/bin/time -v`，nice -n 15）：m7_e2e 0.67 s / 24,552 KB、
m9_exec_eval 0.28 s / 24,316 KB、m8_scale 1.88 s / 47,192 KB、m3_context_compact 0.18 s / 18,160 KB、
m4_tool_sandbox 0.22 s / 17,896 KB、**m2_observability 9.86 s** —— 这 9.86 s 是合成延迟
（`src/m2_observability.py:57` `_t.sleep(ms / 1000)`），**不是性能缺陷**，写在这里防止被误读成瓶颈。

改动后同样三条命令：`smoke-offline: 10 passed, 0 failed`、`demo 16 tests OK (4.005s)`、`40 passed in 8.74s`，
`make gates` rc=0（smoke + compileall + `tools/check_contract.py` PASS「13 个 JSON 均有非空 findings+refutes」+ scan）。

---

## 第 1 条：性能 ×100 —— **采纳，实测 3.2×（中位），瓶颈定位到「每请求 7 次 SQLite commit + 每次 open 重跑 DDL」**

### 1.1 先测量：时间去哪了

题面要求先把 100 倍拆成可测的假设。cProfile（100 次 `LLMGateway.chat`，离线客户端，改前）：

```
100    0.009    2.911  chat                 # 2.911 s / 100 请求 = 29.1 ms
700    2.022    2.022  {method 'commit'}    # 69% 的时间花在 commit（fsync）
200    1.845    1.845  gateway.py:303(_span)
100    0.869    0.869  gateway.py:321(_record)
800    0.741    0.741  common.py:226(db)     # 每次 open 都 executescript(DDL) + commit
400    0.324    0.324  sqlite3.Connection.close
1200   0.230    0.230  sqlite3.Connection.execute
```

SQL 语句级计数（`/tmp/fq-a3/count.py`，用 `sqlite3.Connection.set_trace_callback` 统计一条 chat 的全部语句）：

```
OLD: connects/req=4.0  PRAGMA 8.0  '--'28  CREATE 32  BEGIN 3  INSERT 3  COMMIT 3  SELECT 1
NEW: connects/req=1.0  PRAGMA 1.0  CREATE 0   BEGIN 1  INSERT 3  COMMIT 1  SELECT 0
```

读法：改前**每个请求开 4 次连接、跑 32 条 DDL（11 张表的 CREATE）、提交 3 次**；
`_span()` 一个 span 一次 open+insert+commit，`_record()` 再一次，`C.db()` 又一次 open+DDL+commit。

瓶颈的 `path:line`：
- `src/aplat/gateway.py:303-320`（改前 `_span` 直接 `with C.db(...)` 落盘）与 `:321-350`（`_record` 同理）——粒度错在「一个 span 一个事务」；
- `src/aplat/common.py:226-260`（改前 `db()`）——DDL 是**进程级不变**的，却被放进**每次** open；
- `src/aplat/gateway.py:430` `serve()` 用 `http.server.ThreadingHTTPServer`，所以这些 IO 在并发下叠加。

单次 fsync 成本（本机 `/` 96.1% 满、ext4）：裸 `connect+insert+commit` **3.24 ms**，
`C.db()+insert+commit` 3.12 ms，`C.db()` 空开 0.70 ms → **1 次 commit ≈ 2.1–2.4 ms**。
这一条很重要：**收益随 fsync 成本缩放**，换台普通 NVMe 机器倍数会小，方向不变。

### 1.2 改法（两类，都是「同样的功能、更少的 IO」）

1. `src/aplat/common.py:226-260`：新增 `_DDL_READY/_WAL_READY: set[str]`，按 `str(path.resolve())` 记已初始化过的库；
   DDL 只在首次 open 执行，`PRAGMA journal_mode=WAL` 只在首次设置（WAL 是文件级持久属性），
   `foreign_keys=ON` 仍每次设置；`fresh=True` 时 `_DDL_READY.discard(key)` 保证重建。
2. `src/aplat/gateway.py:150-178 / 303-350`：span 与请求行**不再各自开库**，先缓存在线程本地
   （`self._tls.buf` / `self._tls.rec`），`chat()` 的 `finally` 里由 `_flush_spans()` 用**一个事务**
   `executemany` spans + `execute` 请求行再一次 `commit()`；落盘失败静默（可观测性不能拖垮业务，见第 3 条）。
3. `src/aplat/gateway.py:173`：幂等查询只在**调用方显式给了 key** 时才做。改前是 `key = req.idempotency_key or f"auto-{rid}"`
   之后**无条件** `_lookup_idem(key)` —— 自动 key 是刚生成的新 uuid，**永远不可能命中**，
   等于每个请求白搭一次 `SELECT` + 一次 open，还让「不用幂等」的请求凭空依赖存储可用性。

### 1.3 结果（A/B，同一进程、新旧实现交替各 50 次 × 4 轮，取中位）

```
=== ab.py ===
OLD per-request median=10.48ms p95=12.96ms  ->  95 req/s
NEW per-request median= 3.26ms p95= 4.43ms  -> 307 req/s
SPEEDUP median 3.21x   p95 2.93x
```

拆开看每一步贡献（同机不同轮次，供判断哪一刀最值）：只做「DDL 一次 + span 合并」是 1.47×（10.95→7.46 ms），
再做「请求行并入同一事务」到 2.30×（10.90→4.75 ms），最后「无 key 不查幂等」到 3.21×。
错误路径单独一测（离线客户端每个请求都 raise → 走 `_handle_error` 降级）：

```
改前（另一轮次，load≈22）：per-request median=24.08ms  p95=?  200 请求 4.49 s  45 req/s
改后（load≈12）          ：per-request median= 2.81ms  p95=3.30ms  200 请求 567 ms 353 req/s
```

**诚实标注**：24.08→2.81 不是同进程 A/B（改前那次是独立运行、且 load 更高），只能作方向性证据；
有对照的是 3.21× 那一行。**100 倍没做到**，原因是剩下的 3.26 ms 里 ~2.1 ms 是那条 commit 的 fsync、
~1.0 ms 是 open/close —— 想再×只能改持久化策略（见第 4 条，未实施）。

### 1.4 验证（可复算）

```
$ python3 tests/test_gateway_spans.py        # 新增，见第 3 节
Ran 5 tests — OK
$ make gates
smoke-offline: 10 passed, 0 failed / PASS 结果契约（13 个 JSON） / PASS compileall   # rc=0
```

---

## 第 2 条：删掉一半代码保留全部功能 —— **不采纳（实测可删量 0.7%），但给出度量**

题面禁止「删测试/砍功能」凑数，所以先量：

```
$ python3 /tmp/fq-a3/deadscan.py     # AST 扫 52 个 py，统计「被定义但全仓无引用」的函数
py files scanned: 52
never-referenced defs: 9  lines=52
    10 行  src/aplat/common.py:74  read_jsonl
     9 行  src/aplat/common.py:53  write_jsonl
     8 行  src/aplat/common.py:64  append_jsonl
     6 行  src/m9_exec_eval.py:142 next_action
     5 行  src/aplat/memory.py:143 add_and_read
     5 行  src/aplat/common.py:316 env_flag
     4 行  src/aplat/common.py:100 read_json
     3 行  src/aplat/tokenizer.py:41 count_messages_tokens
     2 行  framework-agent/src/framework_agent/graph_docker.py:8 run_docker_trace
```

```
$ python3 /tmp/fq-a3/dupscan.py      # AST 归一化后找「函数体完全相同」的重复
top-level dir line totals: {'src': 4661, 'framework-agent': 2477, 'demo': 1083, 'tools': 401, 'tests': 194}
identical function bodies (>=5 lines): 1 groups, redundant lines if collapsed = 6
    6 行 × 2: demo/modules_adapter.py:171 write_modules_payload, demo/pipeline_adapter.py:350 write_payload
```

全仓 py = **8,577 行**（改前 HEAD 统计，含 framework-agent/demo/tools；不含本轮新增的 194 行测试）。
可删上限 = 死代码 52 行 + 重复体 6 行 ≈ **58 行 = 0.68%**；另有 2 处「声明了但没人用」的字段
（`src/aplat/gateway.py:92` `idem_index`、`:244` 写后无人读的 `_last_status_note`），按 AGENTS 第 34 条
「死代码只提不删」，本审计**不删**、只登记。
要达到 4,288 行（一半）只能删 `src/` 一半功能或删 2,477 行 framework-agent —— 那正是题面第 2 条禁止的口径。
**裁决：不采纳「删一半」，实测可删 0.68%；结构上真正的重复是 demo 层对 `src/` 的薄封装（1,083 行），
它是「展示层」，删了 demo 就没了，不属于死代码。**

---

## 第 3 条：枚举边界与漏洞 —— **采纳，7 条复现（4 条已修并有测试钉住）**

| # | 类别 | 现象 | 复现/证据 | 状态 |
|---|---|---|---|---|
| B1 | 并发/时序 | `serve()` 是 `ThreadingHTTPServer`（`gateway.py:430`），但 trace id 与 span 缓冲是**实例属性** → 并发请求的 span 串到别人 trace、或整条丢 | 8 线程 × 200 请求：`traces=193（丢 7）good=156 bad=37 span names=[('cache',200),('upstream',159)]` | **已修**（线程本地 `_tls`，`gateway.py:85`）改后 `traces=200 good=200 bad=0` |
| B2 | 资源/IO | 每次 `C.db()` open 都重跑 11 张表 DDL 并 commit；一个请求 7 次 commit | SQL 计数 `CREATE 32 / COMMIT 3 / connects 4`（改前）→ `CREATE 0 / COMMIT 1 / connects 1`（改后） | **已修**（`common.py:226-260`） |
| B3 | 语义/依赖 | 无 `idempotency_key` 时仍执行幂等查询（`WHERE idempotency_key='auto-req_…'`，永不命中），且存储不可用会让普通请求 500 | `bounded_db` 场景：`sqlite3.OperationalError: disk I/O error` 从 `gateway.py:96` 冒出，直接打断 chat | **已修**（`gateway.py:173`），`test_span_flush_failure_does_not_break_business` 钉住 |
| B4 | 失败注入 | span/请求行落盘失败必须只降级、不影响业务；改前无此保证（写在 `_span` 里直接抛） | 同一用例：`C.db` 抛 `OperationalError` 时 chat 仍 `status=ok` | **已修**（`_flush_spans` 吞异常，`gateway.py:322-350`） |
| B5 | 幂等策略 | 存储不可用时幂等查询是 **fail-closed**（上抛而不是静默当成「没命中」）——这是对的，但**没写进文档**，容易被后人当 bug「顺手改成 fail-open」 | `test_idempotency_lookup_fails_closed` 用 `assertRaises(sqlite3.OperationalError)` 钉住 | **已用测试钉住 + 报告说明**（改语义属产品决策，不在审计里改） |
| B6 | 统计口径 | `bootstrap_ci(xs, "p95")` **静默返回中位数**（`q if (q := 0.5) is not None else 0.5` 是死代码，任何非 mean 都落到 0.5 分位），报告会印出「p95」标签下的 p50 数字 | RED：旧码 `AssertionError: ValueError not raised : p95` | **已修**（`common.py:299-302` 未知 stat 抛 `ValueError`） |
| B7 | 未修复（登记） | `_lookup_idem` 用 `ORDER BY ts_wall LIMIT 1`，同 key 两条记录 `ts_wall` 毫秒级并列时取哪条不确定；`_last_status_note` 是共享实例属性且无人读 | 代码阅读 `gateway.py:96-104`、`:244`；**未测量**并列概率 | 未修，见待办 |

RED→GREEN 证据（新增测试非空性的反证，逐个换回备份跑）：

```
$ cp /tmp/fq-a3/bk4/*/gateway.py.bak-* src/aplat/gateway.py && python3 tests/test_gateway_spans.py
FAIL: test_concurrent_chats_do_not_mix_traces
AssertionError: 193 != 200 : trace 数应等于请求数 200，实际 193
ERROR: test_span_flush_failure_does_not_break_business
FAILED (failures=1, errors=1)

$ cp …common.py.bak-…-before-fq-stats src/aplat/common.py && python3 tests/test_common_stats.py
FAIL: test_unknown_stat_fails_closed
AssertionError: ValueError not raised : p95
```

恢复后：`tests/test_gateway_spans.py` → `Ran 5 tests — OK`；`tests/test_common_stats.py` → `Ran 4 tests — OK`；
`make unit-test` 两条都 OK；`make gates` rc=0。

**为什么这些测试必须存在**：`make smoke-offline` 的 10 个模块各自只断言自己那部分，M2 的断言是
`spans >= traces*2` —— 丢一半 span 也能过，所以并发串线与「返回时未落盘」这两条契约在冒烟里**永远测不到**。

---

## 第 4 条：假设无限时间，重审方案 —— **采纳（给出最贵决定与迁移/回滚点，不实施）**

最贵的决定不是某个函数，而是 `src/aplat/common.py` 里那条隐含假设：

> **「SQLite 是廉价本地存储，随手 open、随手 commit 都无所谓，可观测性和业务可以共用一个库、一条连接池。」**

它一次性带来三个后果：①业务请求与 span 落盘共享 fsync（第 1 条 69% 的时间）；②DDL 生命周期绑在连接上，
于是「每次 open 重建 schema」看起来很自然；③并发模型没人定义，于是出现了 B1 的串线。
如果时间无限，正确的形状是：**一个写线程 + 一个 WAL 连接**（业务写与 span 写都进队列，批量提交）、
span 走**独立的库文件**（可观测性坏了不碰业务库）、幂等查询走内存索引 + 定期对账。
迁移成本：`db()` 与 `_flush_spans()` 是仅有的两个入口（本审计已把「每请求 4 open + 7 commit」压到
「1 open + 1 commit」，正是这个方向的第一步）；回滚点 = `git revert` 单个 commit，无数据迁移（表结构未变）。
交叉第 1/2 条：这条改造同时会消掉死代码 `idem_index`（B7）与 `_last_status_note`。
**未测量**：单写线程方案能到多少 req/s —— 需要实现后才能量，本文不做数字承诺。

---

## 第 5 条：顶级工程师打磨一遍 —— **采纳，做了 5 项（各带验证），留 3 项待办**

1. **并发口径写进文档**：`LLMGateway` 的 docstring 原本写「线程不安全——单进程本地使用」，而 `serve()`
   就是多线程服务器 —— 这个文档会让下一个开发者「顺手加个锁」或更糟「按单线程写缓存」。
   改成说清「trace/span 缓冲每线程一份，`breaker`/`idem_index` 仍是共享状态」。
2. **测试可发现性**：新增 `make unit-test` 目标（`Makefile:104-107`，`unit-test` 依赖两条 unittest），并在 `tests/README.md` 里把
   「本目录有意留空」改成「2026-12-04 起有两个 unittest，覆盖冒烟跑不到的时序/并发契约」。
   原来新测试放进 `tests/` 会**没人跑**（仓库只跑 smoke + demo-test）。
3. **失败语义显式化**：B4/B5 把「落盘失败降级」「幂等查询 fail-closed」两条策略各写一个用例，
   免得以后被当成 bug 改掉。
4. **统计口径 fail-closed**（B6）：未知分位点报错，而不是静默给中位数。
5. **去掉每请求一次无用查询**（B3）：无 key 不查幂等。

留待办的三项（不擅自改）：①`_lookup_idem` 的 `ORDER BY ts_wall` 并列不确定（改成
`ORDER BY ts_wall, rowid` 只需一行，但要先确认「首个结果」的定义）；②`idem_index`、`_last_status_note`
两处死状态（按第 34 条只提不删）；③`make unit-test` 还没接进 `.github/workflows/gates.yml`
（本轮没动 CI，避免「改了门禁再说自己绿」）。

---

## 待办 / 未做

1. **未测量**：真实 Ollama 后端下的端到端延迟（本机 ollama 可用但本轮按「不跑长跑」未接活模型）；
   HTTP 层（`serve()` 起真服务器 + 并发压测）的 traces 完整率 —— 目前的 200 并发证据是在进程内
   直接调 `LLMGateway.chat`，与 `ThreadingHTTPServer` 的线程模型同源但不是同一条链路。
2. `_lookup_idem` 并列时的首个结果未定义（B7）。
3. 死状态 `idem_index` / `_last_status_note` 只登记未删（AGENTS 第 34 条）。
4. `make unit-test` 未进 CI；`make gates` 若纳入 unit-test 需先确认 CI runner 有 `framework-agent` 之外无额外依赖。
5. 本轮跑 `make smoke-offline` / `make gates` 会改写被跟踪的 `results/*.json`（11 个）与
   `demo/public/{modules,runs}.json` —— 提交前已用 `git show HEAD:<f> > <f>` 恢复，工作树只剩
   `Makefile`、`src/aplat/{common,gateway}.py`、`tests/README.md`、两个新测试文件与本报告。
6. 第 1 条的 3.21× 是**同一磁盘/同一 fsync 成本**下的数字；换机器要用 `ab.py` 重测（一条命令）。
