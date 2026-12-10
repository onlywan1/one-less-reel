# G2 真实未改版开源板闭环证据（`bioboard`）

- **上游工程**：[`MX-Liu/Bio-impedance-sensing-board`](https://github.com/MX-Liu/Bio-impedance-sensing-board)（原 2022 年 `.epro` 工程，共 68 颗 BOM 器件；实测导出 PCB/CPL 为 4 层板、68/68 顶层单面贴装）
- **协议合规说明**：原仓库未附带 `LICENSE` 文件，因此原始 `.epro`/`.eprj3`/Gerber/BOM/CPL 文件**仅保存在本地用于实测验证，未纳入本 MIT 开源仓库**；本目录仅归档脱敏后的计划摘要、关闭重开无损复验 JSON/Markdown 与单行 BOM 差异记录。
- **测试环境**：`one-less-reel v0.1.0`（commit `5c6af19`）· 嘉立创 EDA 专业版 `4.1.126.e878aa07`（`HALF_OFFLINE`）
- **本地复现命令**（先在本地导入上游 `.epro` 另存为 `.eprj3`）：
  ```bash
  one-less-reel scan <local_bioboard_dir> --out scan.json --md scan.md
  one-less-reel plan --scan scan.json --profile jlc_cn_economy --verify-targets --out plan.json --md plan.md
  one-less-reel apply <local_bioboard_dir> --plan plan.json --out-dir <local_bioboard_lowcost> --report apply.json --md verify.md
  one-less-reel plan <local_bioboard_lowcost> --profile jlc_cn_economy --out after_plan.json
  ```

## 核心核验结果
- **触发 5 类核心决策**：`R2`（`C60491 → C25741` 替换）、`R1`（`U2.PROG` 安全硬锁）、`R4/R11/R14/R19`（同料号 `C60490` 部分锁定零收益跳过）、`R10`（`±0.01%` 薄膜电阻拒换）、`R9`（`0402 2.2Ω` 无合格基础/优选候选）。
- **替换路径**：旧版 `.epro` 导入器件无 v4.1 符号绑定，自动触发严格回退 `legacy_pin_verified_swap`（2 引脚端点重合误差 `≤ 0.1`，角度 `270°`，保留原 `Unique ID = UNIQUER4`）。
- **双端无损复验**：`APPLIED_AND_VERIFIED`；原工程 5 文件 SHA-256 零变动；原理图 ERC `3→3`（新增 `0`）、网表引脚逐一一致；PCB `R2` 封装 `R0402`、坐标 `(1040, -60)`、角度 `0°`、层 `1` 零偏移，`SupplierId` 更新为 `C25741`；走线 `626→626`，过孔 `144→144`，DRC `1→1`；按 `Unique ID` 原样保留原板既有的 5 处无关器件位号漂移（`Batt+/CN1`、`POWER/LED1`、`FULL/LED2`、`RESET/SW2`、`BOOT/SW3`）。
- **二次运行幂等**：`KEEP_ORIGINAL`（剩余计划替换数 `0`）。
- **官网实单核价**：详见 [../G6_real_quote/README.md](../G6_real_quote/README.md)（经济型换料费 `¥560 → ¥540`，总价 `¥718.89 → ¥698.92`）。

## 证据文件
- [bioboard_verify_redacted.md](./bioboard_verify_redacted.md)
- [bioboard_apply_summary.json](./bioboard_apply_summary.json)
