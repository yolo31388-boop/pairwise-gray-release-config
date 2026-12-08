#!/usr/bin/env python3
"""pairwise-gray-release-config 六项修复的独立行为自检（纯标准库，不依赖 pytest）。

运行：
    python3 -I verify_grayrelease.py

它与仓库自带契约测试（15 个 fn(1) is not None）及 tests/test_grayrelease_behavior.py
互补：按工单六条修复方针逐条验证返回结构与关键不变量，并覆盖自定义输入、
奇葩输入路径与事件回放一致性。全部通过时退出码为 0。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent
sys.path.insert(0, str(REPO))

import fullstack.grayrelease as mod  # noqa: E402

ok = True
checks_run = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok, checks_run
    checks_run += 1
    status = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
    print(f"[{status}] {name} {detail}")


def main() -> int:
    entries = mod.ALL_ENTRY_NAMES
    six = mod.SIX_ENTRY_NAMES

    # 0. 全部入口 f(1) -> ok dict 且可 JSON 序列化；源码无 NotImplementedError。
    src = Path(mod.__file__).read_text(encoding="utf-8")
    check("no NotImplementedError stub", "raise NotImplementedError" not in src)
    for name in entries:
        r = getattr(mod, name)(1)
        good = isinstance(r, dict) and r.get("ok") is True
        try:
            json.dumps(r, ensure_ascii=False, default=str)
            serializable = True
        except (TypeError, ValueError):
            serializable = False
        check(f"{name}(1) ok-json-dict", good and serializable,
              "" if good else str(r)[:120])

    # 1. 分流按用户标识。
    ub = mod.grl_user_bucket(1)
    check("user_bucket proof strong", ub["proof"]["canonical_fixture_strong"] is True)
    uf = ub["fixed"]
    check("user_bucket exact 10/100", uf["gray_count"] == 10 and uf["cohort_size"] == 100,
          f"gray={uf['gray_count']}")
    check("user_bucket gray ids = V1 cohort", uf["gray_user_ids"] == mod.CANONICAL_V1_USERS)
    check("user_bucket known vectors",
          mod.stable_bucket(mod.USER_OLD, mod.FEATURE_A) == 1
          and mod.stable_bucket(mod.USER_NEW, mod.FEATURE_A) == 36
          and mod.stable_bucket(mod.USER_CTRL, mod.FEATURE_A) == 76)
    check("user_bucket stable repeat",
          all(mod.stable_bucket(u, mod.FEATURE_A) == mod.stable_bucket(u, mod.FEATURE_A)
              for u in mod.CANONICAL_USERS))
    check("user_bucket distribution probe", uf["distribution_probe"]["within_tolerance"],
          f"ratio={uf['distribution_probe']['ratio']}")
    check("user_bucket missing identity closed",
          mod.decide(None, mod.QA_V1_CFG)["visible"] is False)
    check("user_bucket bounds 0/100",
          mod.evaluate_cohort(mod.CANONICAL_USERS, mod._qa_feature(0, True, mod.QA_UI_V1))["gray_count"] == 0
          and mod.evaluate_cohort(mod.CANONICAL_USERS, mod._qa_feature(100, True, mod.QA_UI_V1))["gray_count"] == 100)
    check("user_bucket naive global sees 100", ub["naive"]["visible_count"] == 100
          and ub["naive"]["over_exposed"] == 90)
    check("user_bucket all probes passed", all(p["passed"] for p in ub["probes"]))
    check("user_bucket feature partition independent",
          mod.stable_bucket(mod.USER_OLD, mod.FEATURE_A) != mod.stable_bucket(mod.USER_OLD, mod.FEATURE_B))

    # 2. 变更按配置版本。
    cv = mod.grl_config_version(1)
    check("config_version proof strong", cv["proof"]["canonical_fixture_strong"] is True)
    vf = cv["fixed"]
    check("config_version 10->50 additive",
          vf["versions"]["v1"]["gray_count"] == 10 and vf["versions"]["v2"]["gray_count"] == 50
          and vf["added_count"] == 40 and vf["removed_count"] == 0 and vf["subset_held"] is True)
    check("config_version added ids", vf["added_user_ids"] == mod.CANONICAL_EXPANSION_USERS)
    check("config_version buckets stable", vf["bucket_positions_unchanged"] is True)
    check("config_version reevaluated all", vf["reevaluated_users"] == 100)
    check("config_version single ui", vf["ui_consistency"]["consistent"]
          and vf["ui_consistency"]["ui_versions"] == [mod.QA_UI_V2])
    check("config_version naive ui split",
          vf["naive_sticky_contrast"]["ui_variants"] == [mod.QA_UI_V1, mod.QA_UI_V2]
          and vf["naive_sticky_contrast"]["inconsistent_gray_users"] == 50)
    check("config_version stale clients", len(vf["stale_clients"]) == 2)
    check("config_version all probes passed", all(p["passed"] for p in cv["probes"]))

    # 3. 关闭按缓存清理。
    cc = mod.grl_cache_clear(1)
    check("cache_clear proof strong", cc["proof"]["canonical_fixture_strong"] is True)
    cf = cc["fixed"]
    check("cache_clear purges 6 feature keys", cf["removed_count"] == 6
          and set(cf["removed_keys"]) == set(mod.CACHE_FIXTURE_KEYS))
    check("cache_clear keeps 2 unrelated", cf["unrelated_kept_count"] == 2
          and set(cf["unrelated_keys_kept"]) == set(mod.CACHE_UNRELATED_KEYS)
          and cf["cache_size_after"] == 2)
    check("cache_clear cohort all hidden", cf["post_purge_cohort"]["gray_count"] == 0)
    check("cache_clear read guard rejects stale", cf["read_guard"]["rejected"] is True)
    check("cache_clear naive stale 6", cf["naive_stale_visible_count"] == 6)
    check("cache_clear all probes passed", all(p["passed"] for p in cc["probes"]))
    fail_cc = mod.grl_cache_clear({"cache_purge_failure": True})
    check("cache_clear failure structured",
          fail_cc["fixed"]["branches"]["purge_failure_experiment"]["error"] == "cache_purge_failed")

    # 4. 开关按独立键。
    ik = mod.grl_independent_key(1)
    check("independent_key proof strong", ik["proof"]["canonical_fixture_strong"] is True)
    kf = ik["fixed"]
    check("independent_key naming", kf["keys"][mod.FEATURE_A] == mod.KEY_A
          and kf["keys"][mod.FEATURE_B] == mod.KEY_B)
    check("independent_key sequence isolation",
          kf["sequence"][0]["states"] == {mod.FEATURE_A: True, mod.FEATURE_B: False}
          and kf["sequence"][1]["states"] == {mod.FEATURE_A: True, mod.FEATURE_B: True}
          and kf["sequence"][2]["states"] == {mod.FEATURE_A: False, mod.FEATURE_B: True})
    check("independent_key zero cross effects", kf["cross_effects"] == 0
          and len(kf["distinct_keys"]) == 3)
    check("independent_key naive shared cross", ik["naive"]["cross_effect_count"] == 1
          and ik["naive"]["cross_affected"] == [mod.FEATURE_B])
    check("independent_key all probes passed", all(p["passed"] for p in ik["probes"]))
    reg = mod.FeatureSwitchRegistry()
    reg.register(mod.FEATURE_A); reg.register(mod.FEATURE_B)
    reg.set_enabled(mod.FEATURE_A, True)
    check("registry direct isolation", reg.is_enabled(mod.FEATURE_A) and not reg.is_enabled(mod.FEATURE_B))

    # 5. 回滚按热更新。
    hr = mod.grl_hot_rollback(1)
    check("hot_rollback proof strong", hr["proof"]["canonical_fixture_strong"] is True)
    rf = hr["fixed"]
    check("hot_rollback revision metadata",
          rf["rollback"]["new_revision"] == 4 and rf["rollback"]["kind"] == "rollback"
          and rf["rollback"]["rolled_back_from"] == 3 and rf["rollback"]["rolled_back_to"] == 2)
    check("hot_rollback active v2 50%",
          rf["rollback"]["active_config_version"] == mod.CFG_V2
          and rf["rollback"]["active_qa_percent"] == 50)
    check("hot_rollback no restart", rf["hot_client"]["hot_apply_count"] == 4
          and rf["hot_client"]["restart_count"] == 0
          and rf["hot_client"]["applied_without_restart"] is True)
    check("hot_rollback unknown target structured",
          rf["unknown_target_probe"]["handled"] is True
          and rf["unknown_target_probe"]["revision_count_unchanged"] is True)
    check("hot_rollback naive restart then recover",
          rf["naive_restart_contrast"]["stale_after_rollback"] is True
          and rf["naive_restart_contrast"]["restarts_required"] == 1
          and rf["naive_restart_contrast"]["after_restart_config_version"] == mod.CFG_V2)
    check("hot_rollback all probes passed", all(p["passed"] for p in hr["probes"]))
    store = mod.ConfigVersionStore([mod.DOC_V1, mod.DOC_V2, mod.DOC_V3])
    try:
        store.rollback(99)
        check("hot_rollback missing raises structured", False)
    except mod.GrayReleaseError as e:
        check("hot_rollback missing raises structured", e.code == "version_not_found"
              and len(store.history()) == 3)

    # 6. 生效按会话重建。
    sr = mod.grl_session_rebuild(1)
    check("session_rebuild proof strong", sr["proof"]["canonical_fixture_strong"] is True)
    sf = sr["fixed"]
    check("session trajectory T/F/T",
          [t["visible"] for t in sf["trajectory"]] == [True, False, True]
          and [t["config_version"] for t in sf["trajectory"]] == [mod.CFG_V2, mod.CFG_V4, mod.CFG_V2])
    check("session rebuild/close/restart counts",
          sf["rebuild_count"] == 2 and sf["closed_count"] == 2 and sf["restart_count"] == 0
          and sf["active_session_id"] == mod.SID_RB)
    check("session peer isolated", sf["isolation_peer"]["closed"] is False
          and sf["isolation_peer"]["visible"] is True)
    check("session all probes passed", all(p["passed"] for p in sr["probes"]))
    mgr = mod.SessionManager()
    s0 = mgr.open(mod.USER_OLD, mod.USER_OLD, mod.DOC_V2, session_id="s0")
    _old, s1 = mgr.rebuild(mod.USER_OLD, mod.DOC_V4, session_id="s1")
    check("session manager rebuild closes old", s0.closed and not s1.closed
          and s1.entry_view()["visible"] is False and mgr.rebuild_count == 1)

    # 7. 流水线契约。
    check("load json string", mod.load_grayrelease(json.dumps({"seed": 9}))["seed"] == 9)
    check("load garbage safe", mod.load_grayrelease("垃圾输入")["ok"] is True
          and mod.load_grayrelease(object())["ok"] is True and mod.load_grayrelease(None)["ok"] is True)
    built = mod.build_grayrelease(1)
    summary = built["summary"]
    check("build summary", summary["all_fixes_ok"] is True
          and summary["canonical_strong_count"] == 6 and summary["fixes"] == mod.FIX_IDS)
    check("build timeline 66", summary["timeline_events"] == 66 == len(built["timeline"]))
    check("build replay invariants", summary["replay_invariants_ok"] is True)
    rendered = mod.render_grayrelease(1)
    check("render report tree", rendered["node_count"] == 15
          and len(rendered["layout_tree"]) == 15 and rendered["all_rendered"] is True
          and all(t in rendered["text"] for t in mod.FIX_TITLES.values()))
    validated = mod.validate_grayrelease(1)
    check("validate all checks passed", validated["check_count"] >= 12
          and all(c["passed"] for c in validated["checks"]),
          f"failed={[c['id'] for c in validated['checks'] if not c['passed']]}")
    check("validate battery 120", validated["weird_input_cases"] == 15 * 8
          and validated["weird_battery_ok"] is True)
    check("validate bad config errors", len(mod._validate_config_dict(
        {"percent": 999, "enabled": "x", "feature": 1, "users": "n", "seed": "s", "mod": 1})) >= 5)
    metrics = mod.metrics_grayrelease(1)
    check("metrics all requirements", metrics["all_requirements_met"] is True
          and metrics["user_bucket_gray_at_10"] == 10
          and metrics["config_version_added"] == 40
          and metrics["cache_keys_purged"] == 6
          and metrics["independent_cross_effects"] == 0
          and metrics["rollback_new_revision"] == 4
          and (metrics["session_initial_visible"], metrics["session_off_visible"],
               metrics["session_rollback_visible"]) == (True, False, True))
    audited = mod.audit_grayrelease(1)
    check("audit six ids in order", [c["id"] for c in audited["checks"]] == mod.FIX_IDS
          and audited["all_checks_passed"] is True)
    fallback = mod.fallback_grayrelease(1)
    check("fallback six cases + battery", fallback["passed_cases"] == 6
          and fallback["total_cases"] == 6 and fallback["all_safe"] is True
          and fallback["weird_battery"]["calls"] == 15 * 8 and fallback["weird_battery"]["ok"])
    det = mod.determinism_grayrelease(1)
    check("determinism", det["deterministic"] and det["build_equal"]
          and det["metrics_equal"] and det["replay_equal"])
    replay = mod.replay_grayrelease(1)
    check("replay canonical matches build", replay["matches_built_snapshot"] is True
          and replay["replayed_events"] == 66 and replay["ignored_events"] == 0)
    custom_replay = mod.replay_grayrelease([{"type": "sessions_rebuilt"}, {"type": "x"}, 1])
    check("replay custom tolerant", custom_replay["replayed_events"] == 1
          and custom_replay["ignored_events"] == 2
          and custom_replay["snapshot"]["sessions_rebuilt"] == 1)
    red = mod.reduce_timeline(mod.canonical_timeline())
    check("reducer conservation", sum(red["counters"].values()) == red["applied_events"] == 66
          and red["counters"]["cache_keys_purged"] == 6
          and red["counters"]["sessions_rebuilt"] == 2
          and red["counters"]["rollbacks_published"] == 1)

    # 8. 奇葩输入全入口电池（独立再跑一遍，确保无异常）。
    battery_args = [None, "x", [], {}, object(), -1, 1.5, {"a": [1, 2]}]
    battery_failures = []
    for name in entries:
        for arg in battery_args:
            try:
                r = getattr(mod, name)(arg)
                if not (isinstance(r, dict) and r.get("ok") is True):
                    battery_failures.append(name)
            except Exception as exc:  # noqa: BLE001
                battery_failures.append(f"{name}:{exc!r}")
    check("all entries weird battery", not battery_failures, str(battery_failures[:5]))

    print()
    if ok:
        print(f"behavior_check: {checks_run} checks, ALL PASS")
        return 0
    print(f"behavior_check: {checks_run} checks, HAS FAILURES")
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
