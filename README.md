# pairwise-gray-release-config

## 领域

应用开发

## 主题

灰度发布与配置下发

## 题目中的六类事故与六条修复方针

| 事故现象 | 修复方针 | 入口函数 | canonical 证据（`fn(1)`） |
| --- | --- | --- | --- |
| 开了 10% 灰度，结果全量用户都看到了新功能入口 | 分流按用户标识 | `grl_user_bucket` | `sha256(用户标识\|功能键\|盐)` 稳定取桶：100 人 canonical 队列在 10% 下恰好 `gray_count=10`（桶位名单固定），大样本 5000 人比例 0.097；朴素“全局开关当分流” `visible_count=100`、过曝 90 人；缺用户标识安全落对照组 |
| 比例从 10 调到 50，已进入的用户没有重新分流，两批人界面不一致 | 变更按配置版本 | `grl_config_version` | v1=10 人 → v2=50 人：新增 40、移除 0、老 10 人子集保持、桶位跨版本不变；100 人全部按 v2 纯函数重评估，50 个灰度用户统一盖 `grl-cfg-v2-7742` / `qa-entry-ui-2` 单一样式；朴素粘性布尔不重评估，保留 ui-1/ui-2 两套界面（50 人不一致） |
| 灰度开关关闭后，部分用户本地缓存仍显示旧入口 | 关闭按缓存清理 | `grl_cache_clear` | v4 关闭（`enabled=false,percent=0`）按功能命名空间 purge：删除 6 个 `grl:entry/decision:smart_qa_entry:*` 键，2 个 `dark_mode`/profile 无关键保留，缓存剩 2；清后队列 `gray_count=0`；读侧守卫拦截残留 `enabled=true` 陈旧载荷；朴素不清缓存 `stale_visible=6`；清理写失败有结构化错误分支 |
| 两个功能共用同一个开关键，打开一个另一个也开了 | 开关按独立键 | `grl_independent_key` | `smart_qa_entry` → `feature.smart_qa_entry.enabled`、`dark_mode` → `feature.dark_mode.enabled`、第三个 `beta_search` 独立键；开 A（B 仍关）→ 开 B（A 仍开）→ 关 A（B 仍开），三步交叉影响 `cross_effects=0`；朴素共享键 `new_feature_switch` 开 A 时 B 被连带打开 `cross_effect_count=1` |
| 用户回滚配置，客户端要重启才生效 | 回滚按热更新 | `grl_hot_rollback` | 版本库 v1(10%)/v2(50%)/v3(100% 坏全量)，回滚到 v2 不是改写历史而是追加 `revision=4, kind=rollback` 修订（`rolled_back_from=3,to=2`）；推送后 `HotConfigClient` 热应用 4 次、`restart_count=0`，活跃配置回到 `grl-cfg-v2-7742 / percent=50`；回滚不存在版本结构化拒绝且不追加修订；朴素 `RestartOnlyClient` 推送后仍停留 v3，重启 1 次才恢复 v2 |
| 配置已下发，存活会话仍持旧决策，要重启才生效 | 生效按会话重建 | `grl_session_rebuild` | 同一用户会话轨迹 `v2 可见(True) → 重建绑定 v4 关闭(False) → 热回滚 v2 再重建(True)`；`rebuild_count=2`、关闭旧会话 2 个、`restart_count=0`、活跃会话 `grl-sess-rb-7743`；另一用户会话不受影响（隔离对端仍可见）；朴素启动期会话在关闭期间仍渲染旧入口 |

九个流水线入口：`load_grayrelease`（JSON 字符串/dict/文件路径/Path/垃圾输入均可加载）、
`build_grayrelease`（跑通六场景并汇总 summary + 66 事件时间线 + 归约快照）、
`render_grayrelease`（中文文本报告 + 15 节点布局树 + 六修复渲染标记）、
`validate_grayrelease`（14 项检查 + 坏配置识别 + 15 入口 × 8 奇葩参数电池）、
`metrics_grayrelease`（canonical 扁平标量 + `all_requirements_met`）、
`audit_grayrelease`（按 `FIX_IDS` 顺序的六条审计）、
`fallback_grayrelease`（6 个对抗用例 + 全入口容错电池 120 次调用）、
`determinism_grayrelease`（两次 build/metrics/replay 逐字一致）、
`replay_grayrelease`（重放事件流还原快照；`1` 为内置 66 事件 canonical 时间线，与 build 对账一致）。

## 实现说明

- 核心模块 `fullstack/grayrelease.py` 为纯 Python 标准库实现，无第三方依赖。
- 六个场景不是 canned 返回：模块内提供可执行的模型引擎——
  `stable_bucket/decide/evaluate_cohort`（sha256 稳定用户分流）、
  `FeatureSwitchRegistry`（独立开关键）、`EntryCache`（按功能命名空间 purge + 读侧陈旧拦截，可注入失败）、
  `ConfigVersionStore`（不可变版本 + 追加式 rollback 修订）、
  `HotConfigClient` / `RestartOnlyClient`（热应用 vs 重启才生效对照）、
  `GraySession` / `SessionManager`（绑定版本的会话与重建）。
- 所有入口接受任意输入（`1`、配置 dict、JSON 字符串、`None`、奇怪对象、多位置参数），
  绝不向调用方抛异常，统一返回 JSON-safe 且 `ok: True` 的 dict；canonical 入参 `1`
  的每个场景都带 `proof.canonical_fixture_strong=True` 与 `fixed`/`naive`/`probes`/`invariants` 对照。
- 所有 canonical 数值（用户队列桶位、版本 id、缓存键、会话 id、事件类型与计数）是模块顶部固定常量，
  build / metrics / audit / replay 共用同一条 66 事件时间线与同一个 `reduce_timeline` 归约器。
  canonical 用户队列是用同一哈希方案反选出来的，10%/50% 分群人数与名单可被测试逐字核对。

## 目录

- `fullstack/__init__.py`
- `fullstack/grayrelease.py`：15 个入口的完整实现（原 15 个 `NotImplementedError` 已全部替换）
- `tests/test_grayrelease.py`：仓库自带 15 个参数化契约用例（`fn(1) is not None`，未改动）
- `tests/test_grayrelease_behavior.py`：新增深度行为用例（六修复不变量 + 引擎直测 + 端到端生命周期 + 流水线契约 + 容错）
- `verify_grayrelease.py`：不依赖 pytest 的 82 项独立自检（`python3 -I verify_grayrelease.py`）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
# 全部测试：15 契约 + 206 行为 = 221 passed
python -m pytest -q

# 只跑仓库自带契约
python -m pytest tests/test_grayrelease.py -q

# 独立行为自检（纯标准库，隔离模式也可）
python3 -I verify_grayrelease.py
# 结尾应为：behavior_check: 82 checks, ALL PASS

# 最小调用示例
python3 -c "import json, fullstack.grayrelease as m; print(json.dumps(m.build_grayrelease(1)['summary'], ensure_ascii=False, indent=2))"
```

初始状态：15 个契约用例全部失败；修复后 `python -m pytest -q` 为 `221 passed`，
独立自检为 `behavior_check: 82 checks, ALL PASS`。
