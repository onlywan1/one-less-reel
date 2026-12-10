# G1–G5 端到端主路径实机回归证据（555 锂电呼吸灯演示板）

- **测试日期**：`2026-12-10`
- **代码基线**：`one-less-reel v0.1.0`（基线 `d7ade8e` + 本次 `pricing/` 与 `alternative_profile_hint` 口径校准）
- **EDA 环境**：嘉立创 EDA 专业版 `4.1.126.e878aa07`（`HALF_OFFLINE`）
- **测试夹具**：复制本地 `555 锂电呼吸灯演示` 工程到独立临时副本，在临时副本中种入 3 颗扩展库电阻：`R1`（连接 `CC1`）→ `C269716`（5.1kΩ 50V 扩展库），`R4` / `R5`（LED 限流）→ `C22548`（1kΩ 75V 扩展库）。原工程目录全程 SHA-256 零变动。

## 8 步实机核验结果（详见 [summary.json](./summary.json)）

| 验收项 | 检查内容 | 实测结果 | 证据文件 |
|---|---|---|---|
| **G1** | `scan` + `lib_Device.getByLcscIds` 核真 + 原工程零改动 | `23/23` 全部一致，经济型基线 `160.0 CNY`，夹具哈希零变动 | [g1_555_scan.md](./g1_555_scan.md) / [g1_555_scan_summary.json](./g1_555_scan_summary.json) |
| **G2** | `plan --verify-targets`（隔离只读副本）→ `apply`（`source_replace` 主路径）→ 关闭重开复验 → 二次幂等 | `R4/R5` 替换为 `C21190`（`0603WAF1001T5E`，基础库），方法 `["source_replace", "source_replace"]`；ERC `0→0`、网表引脚逐一一致；PCB 走线 `350→350`、过孔 `54→54`、DRC `0→0`、位置/角度/封装偏移 `0` 处；二次 `plan` 返回 `KEEP_ORIGINAL`（`140.0 CNY`） | [g2_555_plan_economy.md](./g2_555_plan_economy.md) / [g2_555_verify.md](./g2_555_verify.md) / [g2_555_apply.json](./g2_555_apply.json) / [g2_555_after_plan.md](./g2_555_after_plan.md) |
| **G3** | `--lock R5` 部分锁定零收益 + 切换 `jlc_cn_standard` | 两者均返回 `KEEP_ORIGINAL`，省额 `0.0 CNY` | [g3_555_plan_partial_lock_R5.md](./g3_555_plan_partial_lock_R5.md) / [g3_555_plan_standard.md](./g3_555_plan_standard.md) |
| **G4** | 高危引脚硬锁 | `R1`（`CC1`）判定 `REJECTED_SAFETY` 并保留原料号 | [g2_555_plan_economy.md](./g2_555_plan_economy.md) |
| **G5** | `--inject-failure-at 2` 故障中止 + `rollback` 回滚 | 返回 `ABORTED_AND_DISCARDED`，`output_dir_polluted: false`，`staging_discarded: true`，输出目录未创建；正式变体 `rollback` 成功删除并确认原夹具 SHA-256 零变动；退出后残留会话 `0 alive` | [g5_555_fault_inject.json](./g5_555_fault_inject.json) / [g5_555_rollback.json](./g5_555_rollback.json) |
