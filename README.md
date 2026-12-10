# 少换一盘：SMT成本优化Agent（`one-less-reel`）

> `#嘉立创EDA AI生态热身赛` · **AI Agent 赛道**

面向 **嘉立创 EDA 专业版（v4.1.118+）** 与 **`.eprj3` 文件夹工程** 的 SMT 小批量换料决策与低成本变体派生 Agent。  
打样贴片前，先替你算清 **「这单到底值不值得换」**、拦截 **「绝不能乱动的器件」**，再在独立副本里安全替换、复验无损并导出可核对的 BOM 与差异报告。

## 核心解决什么问题

在嘉立创经济型 SMT 打样时，基础库 / 优选合作器件免收换料费，而扩展库物料按料种收费（参考规则见 `pricing/`，以官网下单页实时计费为准）。手工挑料或盲目替换常遇到 3 个问题：

1. **换料费远超元件本身**：随手混入几颗扩展库贴片电阻，样板总价直接翻倍。
2. **盲换容易暗埋隐患**：只比「封装 + 标称阻值」会误动电源反馈分压（`FB/ADJ`）、USB-C 协议下拉（`CC1/CC2`）、采样/晶振网络，或悄悄发生耐压/功率/精度降级（例如同为 0603 `5.1kΩ ±1% 100mW`，`C23186` 额定 75V 而 `C269716` 仅 50V）。
3. **“看似能省，其实一分没省”**：同一扩展料号全板共用了 8 处，若因锁定只替换 7 处，BOM 中仍残留该料号，该项换料费一分也消不掉。

## 与已有工具的区别

| 能力 | 官方 `eext-ai-device-standardization` | 官方 `eext-bom-compare` / 社区 `eda-diff-mcp` | 下单页人工替换 | **少换一盘 (`one-less-reel`)** |
|---|---|---|---|---|
| 定位 | 未绑定 BOM 的符号/封装绑定 | 静态差异对比 | 下单时手工选料 | 设计端评估并派生低成本 `.eprj3` 变体 |
| 整单去重料号全消除净收益 | ❌ | ❌ | 需人工试算 | ✅ 按工艺配置算账，识别“部分替换零收益” |
| 电路角色感知 + 高危引脚硬锁 | ❌ | ❌ | ❌ | ✅ AI 判读角色 + 代码硬锁高危引脚 |
| 严格不降级安全闸门 | ❌ | ❌ | 人工查手册 | ✅ 校验封装/阻值/精度/功率/耐压，缺参拒换 |
| 独立副本派生 + 跨端无损复验 | 原地编辑 | 只读对比 | 不写回 `.eprj3` | ✅ 副本替换 → 保留 `={Value}` → ERC/网表/PCB/DRC 复验 + 原工程零改动 |

## 架构设计

```text
自然语言约束 (用户 / Agent 宿主: DSH · Codex · Claude Code · Antigravity)
  │
  ▼
1. 决策与交互层 (LLM + SKILL.md)
   - 解析自然语言约束（工艺档位、板数、锁定特定位号）
   - 结合网表上下文标注器件电路角色并附连接证据
  │
  ▼
2. 确定性选型、安全闸门与算账层 (Python)
   - 离线带日期基础库目录快照 (catalog/) + eda.lib_Device.getByLcscIds 实机核真
   - 高危引脚硬锁 + 封装/阻值/精度/功率/耐压不降级拦截 (rules/safety_policy.yaml)
   - 整单去重料号全消除净收益核算 (pricing/*.yaml)
  │
  ▼
3. EDA 闭环执行与无损复验层 (JLCEDA Pro CLI)
   - 完整复制 .eprj3 到隔离副本（不动原工程，任一步失败即丢弃副本）
   - sch_SourcePrimitiveComponent.replace 批量替换并校验 ={Value}
   - 关闭重开回读校验：ERC 基线增量 / 网表一致性 / PCB 坐标·角度·走线·过孔·DRC / BOM Diff
```

> 即使不同大模型对电路角色的判断存在波动，确定性安全闸门也保证在**已知额定参数与 `rules/safety_policy.yaml` 规则护栏覆盖范围内**，最坏结果只是“少省钱”，不会换出参数降级或命中受保护引脚/网络/特殊器件规则的物料。

## 明确范围边界与免责声明

- **首版核心范围**：`.eprj3` 工程中 **0402 / 0603 / 0805 非关键贴片固定电阻、同封装同阻值严格不降级替换**，默认采用国内经济型 SMT 计费配置（可切换标准型与海外口径配置）；**适用**于数字电路与普通外围（如 LED 限流、按键/GPIO 上下拉等低精度场景），**不适用**于精密模拟/仪表、射频、高速阻抗匹配、医疗及车规级电路。
- **默认拒换并转人工**：连接 `FB/VFB/ADJ/CC1/CC2/PROG/ISET/ISENSE/OSC/XTAL` 等高危引脚的器件、精密/采样/熔断/脉冲/射频匹配器件、任一关键额定参数缺失的器件、跨封装及非 Pin-to-Pin 器件。
- **报价与库存说明**：嘉立创 EDA 本地 `LIB_Device` 接口不返回实时价格、库存与停产状态，所有降本金额均基于标注日期的离线目录快照与 `pricing/*.yaml` 配置估算，下单前请以嘉立创 SMT 官网实时报价与库存为准。
- **无净收益即如实劝阻**：若整单计算无法消除任何换料费，工具会明确建议维持原样、一颗不换。

### 真实开源板实测示例：三条决策路径对照

以未经修改的真实 68 器件开源板 `MX-Liu/Bio-impedance-sensing-board` 本地实测为例（因原仓库无 `LICENSE`，原始工程未纳入本 MIT 仓库；下表为 `2026-12-09` 参考换料费，不含电阻本体单价差及基础工程费/焊接费，最终以嘉立创 SMT 下单页为准）：

| 方案路径 | 工艺口径 | 扩展库电阻动作 | 参考换料费 | 说明 |
|---|---|---|---:|---|
| A. 原样直接下单 | 经济型 (`jlc_cn_economy`) | 不替换 | 620.0 CNY | 含 `R2`、`C60490`（5 颗）、`R10`、`R9` 等 31 种扩展料 |
| B. 本工具自动派生副本 | 经济型 (`jlc_cn_economy`) | 仅安全替换 `R2`（`C60491 → C25741`） | **600.0 CNY**（`-20.0 CNY`） | 自动拦截 `R1`（`U2.PROG`）、同料号零收益连带 4 颗（`R4/R11/R14/R19`）与 `±0.01%` 薄膜 `R10`；ERC `3→3`、DRC `1→1`、走线 `626→626`、过孔 `144→144`、原工程 SHA-256 零变动 |
| C. 采纳工具切档提示 | 标准型 (`jlc_cn_standard`) | 整单改走标准型参考口径 | **320.0 CNY**（较 A 低 `300.0 CNY` / 较 B 低 `280.0 CNY`） | 当扩展库料种占比较高时，相比硬抠单颗电阻，先提醒核对标准型总价往往更具降本价值 |

## 环境要求

- **嘉立创 EDA 专业版桌面客户端**：v4.1.70+（推荐 v4.1.118+，`HALF_OFFLINE` 半离线模式）
- **Python**：3.10+（仅依赖 `PyYAML`）

## 安装与使用命令

```bash
python -m pip install -e .
# 也支持非可编辑安装（pricing / rules / catalog / examples 已随 wheel 打包）：
# python -m pip install .

# 1. 检测本机嘉立创 EDA CLI 桥接与当前会话
one-less-reel doctor

# 2. 只读扫描当前打开的工程或指定 .eprj3 目录，生成基线 JSON 与换料费估算
one-less-reel scan <工程目录或.eprj3文件> --out scan.json --md scan.md

# 3. 基于安全闸门与整单去重净收益生成换料方案（支持锁定特定位号与切换工艺口径）
one-less-reel plan --scan scan.json --profile jlc_cn_economy --lock R4,R5 --out plan.json --md plan.md
one-less-reel plan --scan scan.json --profile jlc_cn_standard

# 4. 在独立副本中执行原子批量替换、同步 PCB 并关闭重开复验（绝不改动原工程）
one-less-reel apply <工程目录或.eprj3文件> --plan plan.json --out-dir <输出_lowcost目录> --report apply.json --md verify.md

# 5. 单独对比原工程与派生副本的跨端等价性，或回滚清理派生副本并核验原工程 SHA-256
one-less-reel verify <原工程目录> <派生副本目录> --plan plan.json
one-less-reel rollback <派生副本目录>

# 6. 用大模型解析自然语言约束与网表电路角色，并经确定性安全闸门出方案
#    支持任意 OpenAI 兼容接口（--provider-type openai_compatible）与原生 Anthropic 接口
one-less-reel advise --scan scan.json -r "按 10 块国内经济型评估，保留 R5，普通电阻换基础库" \
  --vendor DeepSeek --model deepseek-chat --base-url https://api.deepseek.com/v1 --api-key-env DEEPSEEK_API_KEY \
  --plan-out plan.json --md advise.md

#    无 API Key 时也可导出提示词或直接注入宿主 Agent（DSH/Codex/Claude Code/Antigravity）返回的 JSON
one-less-reel advise --scan scan.json -r "按 10 块国内经济型评估" --dump-prompt
one-less-reel advise --scan scan.json --response-file host_reply.json --plan-out plan.json

# 7. 在冻结用例集（examples/benchmark_cases.json）上横向跑多厂商模型（先复制 benchmarks/providers.example.yaml）
one-less-reel benchmark --providers benchmarks/providers.example.yaml --include-mock

# 8. 更新/重建本地 0402/0603/0805 基础库与优选库电阻快照（需要联网）
python scripts/build_catalog_snapshot.py

# 9. 运行全套单元与回归自测
python -m unittest discover -s tests -v
```

*(注：首轮 9 厂商模型实测结果已归档于 [benchmarks/api_v02_2026-12-09.md](./benchmarks/api_v02_2026-12-09.md)；真实未改版开源板端到端闭环已在本地跑通，后续还将补齐嘉立创 SMT 下单页同条件前后报价截图与演示视频，详见 [ACCEPTANCE.md](./ACCEPTANCE.md)。)*

## 当前进度

- [x] 项目初始化、范围边界与 [ACCEPTANCE.md](./ACCEPTANCE.md) 目标验收表（与立项申报编号 `G1–G6` 对齐）
- [x] `pricing/` 可配置换料费规则（`2026-12-09` 基线）与 `rules/safety_policy.yaml` 安全护栏
- [x] `jlcsearch` 离线基础库/优选库电阻快照构建脚本与单位严格解析器（含单元自测）
- [x] `eda_bridge.py` CLI 桥接基础层（Unicode 路径安全 + ASCII 临时 JS/隔离只读副本 + 清单 `profile.sheets` 就绪等待 + 共享分批重试 `fetch_lib_devices` + `doctor`）
- [x] `one-less-reel scan`：通过隔离只读副本读取 `.eprj3` 经器件库继承后的完整装机物料、网络对端引脚拓扑与换料费基线（支持位置参数 `<project.eprj3>` 或 `--session`）
- [x] `one-less-reel plan`：高危引脚硬锁（隔离 `GND/3V3/V3V3/VCC_SYS` 等全局电源轨防误锁）+ 严格不降级闸门 + 整单去重料号全消除净收益算账 + `--verify-targets` 隔离只读副本实机库核验
- [x] `one-less-reel apply` / `verify` / `rollback`：临时 staging 隔离副本原子替换（含旧版 `.epro` 无符号绑定 2 引脚精确重合回退 `legacy_pin_verified_swap`）、`={Value}` 模板保护、PCB `importChanges` 同步（按 `Unique ID` 保留非目标器件既有位号）、晋级与 manifest 原子回滚、关闭重开跨端无损复验、故障注入中止（`--inject-failure-at`）与 manifest 校验回滚
- [x] `one-less-reel advise` / `benchmark`：LLM 自然语言约束解析与网表电路角色判读层（兼容 OpenAI 协议、原生 Anthropic 与外部宿主 `--response-file` 注入，含硬锁纠偏审计与截断 JSON `fail-closed` 保护）+ 8 条冻结用例 `examples/benchmark_cases.json` 与分榜（API / Harness / 离线探针）评测 Runner
- [x] 首轮 9 家全球模型厂商同版本实测（历史评测提交 `c803e0a`：9 家参测，**8 家 8/8 全通过**，1 家 Moonshot `kimi-k3` 为 `5/8`、硬安全 `6/8`，源于上游输出截断，随后已在 `34a4834` 补齐截断 JSON `fail-closed` 保护；详见 [benchmarks/api_v02_2026-12-09.md](./benchmarks/api_v02_2026-12-09.md)）
- [x] 真实未改版开源板本地端到端闭环验证（`MX-Liu/Bio-impedance-sensing-board`，68 颗 BOM 器件；因原仓库无 `LICENSE`，原始工程文件仅在本地验证，不纳入本 MIT 仓库）
- [ ] 归档全套 `G1–G6` 最终证据包、嘉立创 SMT 下单页同条件前后报价核对截图与演示视频

## 开源协议

[MIT](./LICENSE)
