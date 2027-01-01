# tests/

这个目录原本**有意留空**——验证主要靠 `make smoke-offline`，本仓库不用 pytest。

这里有三个 stdlib `unittest` 文件（见五问报告第 1/3 条），可用 `make unit-test` 跑：

- `test_db_init.py` —— 多线程首次打开数据库只初始化一次，重建后仍启用 WAL 和外键
- `test_gateway_spans.py` —— 网关 span 在返回前落盘、并发不串 trace、落盘失败只降级、幂等查询 fail-closed
- `test_common_stats.py` —— `bootstrap_ci` 只接受 mean/median，未知分位点报错而不是静默给中位数

它们覆盖的是**冒烟跑不到的契约**（时序与并发），不是把冒烟重写一遍。

## 那怎么验证？

门禁在 `Makefile` 里，不是在这个目录里：

```bash
make smoke-offline    # 逐个模块跑 --smoke 冒烟（10 个模块，各带超时）
make gates           # smoke-offline + compileall + check_contract + scan
make scan            # 跨仓"无证据数字"扫描（审计用，不阻断）
```

| 目标 | 作用 | 是否阻断 |
|---|---|---|
| `smoke-offline` | 遍历 `src/` 下模块，逐个以 `--smoke` 运行，超时 600s | 是 |
| `gates` | 上述冒烟 + `compileall` 静态编译 + `tools/check_contract.py` 契约检查 + `scan` | 是 |
| `scan` | 扫描仓库内"没有证据支撑的数字"（审计用途） | 否 |
| `unit-test` | 跑 `tests/` 下两个 unittest（网关落盘契约 / 统计口径） | 是（退出码） |

## 为什么不用 tests/ 放 pytest？

每个模块自带 `--smoke` 入口，冒烟即验证。再包一层 pytest 只是把同一件事写两遍。
真需要单元测试时，测试文件放在这里，命名 `test_*.py`。

## 相关

- 契约检查逻辑在 `tools/check_contract.py`，支持 `--selftest` 自证
- 冒烟不覆盖需要 Docker 的模块，见 `Makefile` 的 `NEEDS_DOCKER`
