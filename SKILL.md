---
name: one-less-reel
description: >-
  少换一盘（one-less-reel）：面向嘉立创 EDA 专业版 (.eprj3) 的 SMT 小批量换料决策与低成本变体派生技能。
  结合电路角色识别、确定性安全降额闸门与整单去重料号换料费净收益核算，在独立副本中派生省钱版工程并复验无损。
  Trigger on: "少换一盘", "one-less-reel", "SMT换料", "基础库替换", "降低换料费", "低成本变体".
---

# one-less-reel（少换一盘：SMT成本优化Agent）

本 Skill 配合 `one-less-reel` Python CLI 工具与本机 **嘉立创 EDA 专业版 v4.1.118+**（`HALF_OFFLINE` 模式）使用。

## 执行原则

1. **绝不直接修改用户原工程**：所有替换与同步必须在隔离副本中完成，校验全部通过后再交付 `_lowcost` 变体。
2. **安全闸门优先级高于大模型判断**：任何命中 `rules/safety_policy.yaml` 高危引脚硬锁、关键额定参数缺失（阻值/精度/功率/耐压）、或发生电气降级的器件，必须拒换并向用户说明具体原因，不得绕过。
3. **按整单去重料号算净收益**：若同一扩展库料号因用户锁定或安全拒换仍残留在板上，该料种换料费节省记为 `0`，并在结论中明确提示。
4. **先探活再操作**：开始前先运行 `one-less-reel doctor` 确认本机客户端版本、桥接状态与运行模式；绝不调用 `lceda-pro stop` 或关闭用户打开的 `origin: user` 窗口。
5. **如实标注报价口径**：输出估算金额时必须注明所用 `pricing/*.yaml` 配置文件、`catalog/` 快照日期，并提示正式下单前以嘉立创 SMT 官网实时报价与库存为准。

## 标准工作流命令

```bash
# 1. 探活与版本检查
one-less-reel doctor

# 2. 只读扫描基线 BOM 与网络拓扑
one-less-reel scan <project.eprj3> --profile jlc_cn_economy --out scan.json --md scan.md

# 3. 结合自然语言约束与网表上下文生成方案（二选一）
#    3a. 直接由宿主 Agent 按下方 JSON 格式写出 roles.json 后调用 plan
one-less-reel plan --scan scan.json --profile jlc_cn_economy --boards 5 --lock R4,R5 --roles roles.json --verify-targets --out plan.json --md plan.md
#    3b. 或把宿主完整 JSON 回复（含 constraints + roles）交给 advise 统一校验并审计硬锁纠偏
one-less-reel advise --scan scan.json -r "按 10 块国内经济型评估，保留 R5" --dump-prompt
one-less-reel advise --scan scan.json -r "按 10 块国内经济型评估，保留 R5" --response-file host_reply.json --plan-out plan.json --md advise.md

# 4. 仅当 recommendation == APPLY_VARIANT 且用户确认后，在独立副本执行替换并关闭重开复验
one-less-reel apply <project.eprj3> --plan plan.json --out-dir <project_lowcost> --report apply.json --md verify.md

# 5. 如需独立复验或清理派生副本并核对原工程 SHA-256
one-less-reel verify <project.eprj3> <project_lowcost> --plan plan.json
one-less-reel rollback <project_lowcost>

# 可选：刷新离线基础库/优选库电阻快照
python scripts/build_catalog_snapshot.py
```

### 可选角色标注 JSON 格式（`--roles roles.json`）

大模型可结合 `scan.json` 中每个电阻的 `net_names` 与 `connected_peers` 生成如下文件；**仅允许收紧锁定，绝不能解锁 `rules/safety_policy.yaml` 的确定性硬锁**：

```json
{
  "R6": {
    "role": "rc_timing",
    "lock_recommended": true,
    "reason": "连接至 U2.TRIG 与 U2.THRES 构成 555 充放电定时网络，建议锁定维持原阻值与温漂特性。"
  }
}
```
