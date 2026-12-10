# 验收证据包总索引（`G1–G6`）

本目录集中归档 **`one-less-reel`（少换一盘：SMT成本优化Agent）** 对应 [ACCEPTANCE.md](../ACCEPTANCE.md) 中 `G1–G6` 的脱敏实测证据。  
为严格遵守开源协议与隐私边界：无 `LICENSE` 的第三方原始工程文件不纳入本 MIT 仓库；所有本机路径、客户编号与客服联系方式均已脱敏。

## 证据导航

| 目录 / 文件 | 覆盖目标 | 说明 |
|---|---|---|
| [G1_G5_555_demo/](./G1_G5_555_demo/README.md) | `G1`, `G2`, `G3`, `G4`, `G5` | 555 演示板 `source_replace` 主路径 8 步实机回归（含 `--verify-targets` 零改动、部分锁定零收益、标准型切换、`--inject-failure-at 2` 中止、关闭重开双端等价、幂等、`rollback`） |
| [G2_bioboard/](./G2_bioboard/README.md) | `G1`, `G2`, `G3`, `G4` | 真实未改版开源板 `MX-Liu/Bio-impedance-sensing-board`（68 器件）`legacy_pin_verified_swap` 回退路径 + 5 处既有 PCB 位号漂移保护 + 幂等复查脱敏摘要 |
| [G6_real_quote/](./G6_real_quote/README.md) | `G6` | `2026-12-10` 嘉立创国内 SMT 下单页同条件前后报价脱敏截图（经济型 `¥718.89 → ¥698.92`，换料费 `¥560 → ¥540`；标准型 `¥813.39 → ¥793.42`）与差异归因 |
| [../benchmarks/api_v02_2026-12-10.md](../benchmarks/api_v02_2026-12-10.md) | `G6` | **11 家主流全球模型厂商**最新同提交 `e34cc4c` 实测（8 家 `8/8` 通过，含 Google `gemini-4-argon`、OpenAI `gpt-6.2-sol`、Anthropic、xAI、Qwen、DeepSeek、GLM、MiniMax；完整保留并发/截断附加批次记录，23 次截断/空响应下 `fail-closed` 均守住 100% 硬安全） |
| [../benchmarks/api_v02_2026-12-09.md](../benchmarks/api_v02_2026-12-09.md) | `G6` | 首轮 9 厂商历史基线（`c803e0a`，8 家 `8/8` 通过，含 `Xiaomi-MiMo mimo-v2.6-flash` `8/8` / `26/26`） |

## 复现方式（离线 vs. 需本机 EDA 客户端）

1. **纯离线验证（无需嘉立创 EDA 客户端与 API Key）**：
   ```bash
   python -m pip install .
   python -m unittest discover -s tests -v
   one-less-reel benchmark --include-mock
   ```
2. **本机 EDA 在线复现（需已登录/运行嘉立创 EDA 专业版 v4.1.118+ `HALF_OFFLINE`）**：
   ```bash
   one-less-reel doctor
   one-less-reel scan <your_project.eprj3> --out scan.json --md scan.md
   one-less-reel plan --scan scan.json --profile jlc_cn_economy --verify-targets --out plan.json --md plan.md
   one-less-reel apply <your_project.eprj3> --plan plan.json --out-dir <your_project_lowcost> --report apply.json --md verify.md
   one-less-reel rollback <your_project_lowcost>
   ```
