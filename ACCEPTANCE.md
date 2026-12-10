# 目标验收表（`one-less-reel` / 少换一盘：SMT成本优化Agent）

> 对应参赛话题：`#嘉立创EDA AI生态热身赛`（AI Agent 赛道）  
> 所有核心目标均对应固定案例、可复现命令与客观量化判定标准。

## 核心目标（G1–G6）

| 编号 | 状态 | 核心验收目标 | 对应案例 / 命令 | 量化通过标准 | 预期证据产物 |
|---|:---:|---|---|---|---|
| **G1** | ✅ | 扫描准确：识别全板真实装机物料与扩展料种 | 对固定 `.eprj3` 工程运行 `one-less-reel scan` | 100% 检出经器件库继承解析后的有效贴片位号与去重料号，`Basic / Extended` 分类与 `lib_Device.getByLcscIds` 一致率 100% | 已归档：[G1_G5_555_demo](./acceptance/G1_G5_555_demo/README.md)（`23/23`）、[G2_bioboard](./acceptance/G2_bioboard/README.md)（`66/66`，自动纠偏陈旧网表分类） |
| **G2** | ✅ | 正常替换闭环：独立副本派生、原子替换与跨端无损复验 | 案例 A（含真实可换扩展库普通电阻的已布线 `.eprj3`，含至少 1 例真实开源工程） | 输出独立 `_lowcost` 副本；原工程全部文件 SHA-256 零变动；关闭重开回读后 BOM 出现目标 `Cxxxx`、ERC / PCB DRC 新增错误与警告为 `0`、网表一致率 `100%`、受替换器件 PCB 封装/坐标/角度及整板走线/过孔零新增差异；二次运行幂等（修改数 = `0`） | 已归档：[G1_G5_555_demo](./acceptance/G1_G5_555_demo/README.md)（`source_replace` 主路径）与 [G2_bioboard](./acceptance/G2_bioboard/README.md)（真实开源板 `legacy_pin_verified_swap` 回退路径） |
| **G3** | ✅ | 零收益识别：整单去重净收益核算与工艺口径切换 | 案例 B（共用扩展料号部分位号被用户锁定）+ 经济型/标准型配置切换 | 准确识别残留料号导致该料种换料费节省为 `0`；支持切换标准型规则重算差额 | 已归档：[部分锁定报告](./acceptance/G1_G5_555_demo/g3_555_plan_partial_lock_R5.md)、[标准型报告](./acceptance/G1_G5_555_demo/g3_555_plan_standard.md) 及 52 项单元测试 |
| **G4** | ✅ | 安全拒换：电路角色识别与电气不降级护栏 | 案例 C（`FB/CC1/CC2` 高危引脚、耐压降额 `75V→50V`、阻值不等 `5.1kΩ→10kΩ`、关键规格缺失反例） | 上述反例拒换率 **100%**，每条拒换附具体引脚或字段证据，零误改 | 已归档：[555 方案](./acceptance/G1_G5_555_demo/g2_555_plan_economy.md)、[bioboard 摘要](./acceptance/G2_bioboard/bioboard_apply_summary.json) 及 `tests/` |
| **G5** | 🟨 | 故障保护与回滚：中途异常中止与原工程零改动 | 案例 D（两步批量替换中第 2 步注入无效图元触发 `REPLACE_REJECTED`） | 捕获失败并中止提交、丢弃临时副本；原工程 SHA-256 零变动；无半成品污染输出目录；已生成变体支持一键回滚 | 日志已归档：[故障注入 JSON](./acceptance/G1_G5_555_demo/g5_555_fault_inject.json)、[回滚 JSON](./acceptance/G1_G5_555_demo/g5_555_rollback.json)；**待补**：演示视频片段 |
| **G6** | 🟨 | 多模型复现与实单对照 | 同一作品版本 + 同一组固定案例（A/B/C/D） | 至少完成 3 家以上不同厂商大模型实测通过（记录完整模型名/版本/命令/输出）；附至少 1 份真实工程在嘉立创 SMT 下单页同条件前后报价截图对照；README 与视频均含 `#嘉立创EDA AI生态热身赛` | 已归档：[11 厂商评测](./benchmarks/api_v02_2026-12-10.md)（`e34cc4c`，8 家 `8/8` 通过，含 Google `gemini-4-argon` 与 OpenAI `gpt-6.2-sol`；历史基线 [api_v02_2026-12-09.md](./benchmarks/api_v02_2026-12-09.md) 中 `Xiaomi-MiMo` 亦 `8/8`，累计 9 家满分）、[官网实单报价对照截图](./acceptance/G6_real_quote/README.md)；**待补**：演示视频链接 |

> 状态图例：`⬜` 未开始 · `🟨` 技术证据已归档，仅待补最终演示视频 · `✅` 验收证据已全部归档。证据总索引见 [acceptance/README.md](./acceptance/README.md)。

## 进阶扩展（非核心验收项）

- [ ] **E1**：常见 0402 / 0603 / 0805 MLCC 贴片电容同容值、耐压与介质（C0G/NP0、X7R、X5R）严格不降级替换
- [ ] **E2**：非关键上拉/下拉/LED 限流电阻的同类阻值合并（附阻值与电流变化量说明）
- [ ] **E3**：OSHWHub 开源工程复刻体检快捷入口与 HTML 可视化报告
