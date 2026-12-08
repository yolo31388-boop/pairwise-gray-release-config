"""pairwise-gray-release-config 六项修复的深度行为测试。

仓库自带的 ``tests/test_grayrelease.py`` 只保证 15 个入口 ``fn(1) is not None``；
本文件把题面六条修复方针（分流按用户标识 / 变更按配置版本 / 关闭按缓存清理 /
开关按独立键 / 回滚按热更新 / 生效按会话重建）的关键不变量固化为断言，
并覆盖自定义输入、引擎类直测与奇葩输入容错。运行：``python -m pytest -q``。
"""

import json

import pytest

import fullstack.grayrelease as m

ENTRIES = m.ALL_ENTRY_NAMES
SIX = m.SIX_ENTRY_NAMES


# ---------------------------------------------------------------------------
# 0. 入口契约：f(1) -> ok dict，JSON 安全，无残留 NotImplementedError
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("name", ENTRIES)
def test_entry_f1_returns_ok_json_dict(name):
    r = getattr(m, name)(1)
    assert isinstance(r, dict)
    assert r.get("ok") is True
    json.dumps(r, ensure_ascii=False, default=str)


def test_no_not_implemented_stub_remains():
    src = open(m.__file__, encoding="utf-8").read()
    assert "raise NotImplementedError" not in src
    for name in ENTRIES:
        assert callable(getattr(m, name))


WEIRD_ARGS = ["garbage", None, [1, 2, 3], object(), -5, 3.14, {"x": [1, 2]}, b"bytes",
              float("nan"), float("inf")]


@pytest.mark.parametrize("arg", WEIRD_ARGS)
@pytest.mark.parametrize("name", SIX + ("load_grayrelease", "build_grayrelease",
                                        "render_grayrelease", "validate_grayrelease",
                                        "metrics_grayrelease", "audit_grayrelease",
                                        "fallback_grayrelease", "determinism_grayrelease",
                                        "replay_grayrelease"))
def test_robust_entries_never_raise(name, arg):
    r = getattr(m, name)(arg)
    assert isinstance(r, dict) and r.get("ok") is True
    json.dumps(r, ensure_ascii=False, default=str)


# ---------------------------------------------------------------------------
# 1. 分流按用户标识
# ---------------------------------------------------------------------------


def test_stable_bucket_known_vectors_and_stability():
    assert m.stable_bucket("grl-user-0001", m.FEATURE_A) == 1
    assert m.stable_bucket("grl-user-0003", m.FEATURE_A) == 36
    assert m.stable_bucket("grl-user-0002", m.FEATURE_A) == 76
    for uid in m.CANONICAL_USERS:
        assert m.stable_bucket(uid, m.FEATURE_A) == m.stable_bucket(uid, m.FEATURE_A)


def test_bucket_does_not_use_python_randomized_hash():
    # 同一标识在显式调用下结果是确定性整数且落在 [0,100)。
    for uid in ("u-中文-7741", "user@example.com", 42, 10086):
        b = m.stable_bucket(uid, m.FEATURE_A)
        assert isinstance(b, int) and 0 <= b < 100


def test_user_bucket_canonical_exact_cohort():
    r = m.grl_user_bucket(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    assert f["cohort_size"] == 100
    assert f["gray_count"] == 10
    assert f["control_count"] == 90
    assert f["gray_user_ids"] == m.CANONICAL_V1_USERS
    assert f["gray_count"] == 10 and f["observed_ratio"] == 0.1
    # 50% 规则下同一稳定桶序恰好 50 人，且是 10% 组的超集。
    v2 = m.evaluate_cohort(m.CANONICAL_USERS, m.DOC_V2["features"][m.FEATURE_A])
    assert v2["gray_count"] == 50
    assert set(m.CANONICAL_V1_USERS) <= set(v2["gray_user_ids"])
    # 大样本分布贴近 10%（确定性探针）。
    assert f["distribution_probe"]["within_tolerance"] is True
    assert abs(f["distribution_probe"]["ratio"] - 0.10) <= 0.02


def test_user_bucket_naive_global_flag_exposes_everyone():
    r = m.grl_user_bucket(1)
    assert r["naive"]["visible_count"] == 100
    assert r["naive"]["over_exposed"] == 90
    assert r["fixed"]["gray_count"] == 10  # 正确实现只暴露 10 人
    assert all(p["passed"] for p in r["probes"])


def test_user_bucket_missing_identity_fails_closed():
    d = m.decide(None, m.QA_V1_CFG, feature_key=m.FEATURE_A)
    assert d["visible"] is False and d["in_gray"] is False
    assert d["reason"] == "missing_user_identity"
    d2 = m.decide({"user_id": "  "}, m.QA_V1_CFG)
    assert d2["visible"] is False


def test_user_bucket_percent_bounds():
    zero = m.evaluate_cohort(m.CANONICAL_USERS, m._qa_feature(0, True, m.QA_UI_V1))
    full = m.evaluate_cohort(m.CANONICAL_USERS, m._qa_feature(100, True, m.QA_UI_V1))
    assert zero["gray_count"] == 0
    assert full["gray_count"] == 100
    # 关闭开关优先于比例。
    off = m.decide(m.USER_OLD, m.QA_V4_CFG, feature_key=m.FEATURE_A)
    assert off["visible"] is False and off["reason"] == "switch_disabled"


def test_user_bucket_feature_keys_partition_independently():
    assert m.stable_bucket(m.USER_OLD, m.FEATURE_A) == 1
    assert m.stable_bucket(m.USER_OLD, m.FEATURE_B) == 83
    assert m.stable_bucket(m.USER_OLD, m.FEATURE_A) != m.stable_bucket(m.USER_OLD, m.FEATURE_B)


def test_user_bucket_custom_single_decision():
    r = m.grl_user_bucket({"user_id": m.USER_OLD, "percent": 20})
    d = r["fixed"]["branches"]["custom_decision"]
    assert d["user_id"] == m.USER_OLD
    assert d["bucket"] == 1 and d["in_gray"] is True
    assert r["proof"]["canonical_fixture_strong"] is True  # canonical 证据不受自定义影响


def test_user_bucket_custom_cohort_and_positional_args():
    r = m.grl_user_bucket("grl-user-0001", 50, m.FEATURE_A)
    d = r["fixed"]["branches"]["custom_decision"]
    assert d["percent"] == 50 and d["in_gray"] is True
    rc = m.grl_user_bucket({"users": m.CANONICAL_V1_USERS, "percent": 10})
    assert rc["fixed"]["branches"]["custom_cohort"]["gray_count"] == 10


# ---------------------------------------------------------------------------
# 2. 变更按配置版本
# ---------------------------------------------------------------------------


def test_config_version_canonical_expansion():
    r = m.grl_config_version(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    assert f["versions"]["v1"]["gray_count"] == 10
    assert f["versions"]["v2"]["gray_count"] == 50
    assert f["added_count"] == 40
    assert f["removed_count"] == 0
    assert f["subset_held"] is True
    assert f["added_user_ids"] == m.CANONICAL_EXPANSION_USERS
    assert f["bucket_positions_unchanged"] is True
    assert f["reevaluated_users"] == 100
    assert f["ui_consistency"]["consistent"] is True
    assert f["ui_consistency"]["ui_versions"] == [m.QA_UI_V2]
    assert all(p["passed"] for p in r["probes"])


def test_config_version_naive_sticky_ui_split():
    f = m.grl_config_version(1)["fixed"]
    naive = f["naive_sticky_contrast"]
    assert naive["reevaluated_existing_users"] == 0
    assert naive["ui_variants"] == [m.QA_UI_V1, m.QA_UI_V2]
    assert naive["inconsistent_gray_users"] == 50
    # 正确实现里老用户也被重评估并盖 v2 戳。
    stamped = [d for d in m.evaluate_cohort(
        m.CANONICAL_USERS, m.DOC_V2["features"][m.FEATURE_A],
        m.FEATURE_A, m.CFG_V2)["decisions"] if d["in_gray"]]
    assert all(d["config_version"] == m.CFG_V2 for d in stamped)


def test_config_version_stale_clients_flagged():
    f = m.grl_config_version(1)["fixed"]
    assert len(f["stale_clients"]) == 2
    assert all(c["stale"] and c["on_config_version"] == m.CFG_V1 for c in f["stale_clients"])


def test_config_version_custom_ratio_change():
    r = m.grl_config_version({"from_percent": 10, "to_percent": 30})
    b = r["fixed"]["branches"]["custom_ratio_change"]
    assert b["from_gray"] == 10
    assert b["to_gray"] >= b["from_gray"]
    assert b["removed"] == 0  # 扩容方向始终是稳定桶序前缀
    r2 = m.grl_config_version({"percent_from": "bad", "percent_to": 200})
    assert r2["ok"] is True


# ---------------------------------------------------------------------------
# 3. 关闭按缓存清理
# ---------------------------------------------------------------------------


def test_cache_clear_canonical_purge_scope():
    r = m.grl_cache_clear(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    assert f["feature_cached_count"] == 6
    assert f["removed_count"] == 6
    assert set(f["removed_keys"]) == set(m.CACHE_FIXTURE_KEYS)
    assert f["unrelated_kept_count"] == 2
    assert set(f["unrelated_keys_kept"]) == set(m.CACHE_UNRELATED_KEYS)
    assert f["cache_size_after"] == 2
    assert f["post_purge_cohort"]["gray_count"] == 0
    assert f["read_guard"]["rejected"] is True
    assert f["naive_stale_visible_count"] == 6
    assert all(p["passed"] for p in r["probes"])


def test_entry_cache_purge_and_read_guard_direct():
    cache = m.EntryCache()
    cache.put("grl:entry:a:u1", {"enabled": True}, feature=m.FEATURE_A, config_version=2)
    cache.put("grl:entry:b:u2", {"enabled": True}, feature=m.FEATURE_B, config_version=1)
    assert cache.purge_feature(m.FEATURE_A) == ["grl:entry:a:u1"]
    assert len(cache) == 1
    # 陈旧关闭载荷在读侧被拦截。
    cache.put("grl:entry:a:u3", {"enabled": True, "percent": 50}, feature=m.FEATURE_A,
              config_version=2)
    guarded = cache.get("grl:entry:a:u3", current_feature=m.QA_V4_CFG, current_version=4)
    assert guarded["_rejected"] == "feature_disabled_after_update"
    assert cache.get("missing-key") is None


def test_cache_clear_failure_is_structured():
    r = m.grl_cache_clear({"cache_purge_failure": True})
    receipt = r["fixed"]["branches"]["purge_failure_experiment"]
    assert receipt["error"] == "cache_purge_failed"
    assert receipt["structured"] is True
    probe = next(p for p in r["probes"] if p["name"] == "purge_failure_is_structured")
    assert probe["passed"] is True
    # canonical 强证据不受失败分支影响。
    assert r["proof"]["canonical_fixture_strong"] is True


# ---------------------------------------------------------------------------
# 4. 开关按独立键
# ---------------------------------------------------------------------------


def test_independent_key_canonical_isolation_sequence():
    r = m.grl_independent_key(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    assert f["keys"][m.FEATURE_A] == m.KEY_A
    assert f["keys"][m.FEATURE_B] == m.KEY_B
    assert len(f["distinct_keys"]) == 3  # 含第三个 beta_search
    assert f["cross_effects"] == 0
    assert f["sequence"][0]["states"] == {m.FEATURE_A: True, m.FEATURE_B: False}
    assert f["sequence"][1]["states"] == {m.FEATURE_A: True, m.FEATURE_B: True}
    assert f["sequence"][2]["states"] == {m.FEATURE_A: False, m.FEATURE_B: True}
    assert f["final_states"] == {m.FEATURE_A: False, m.FEATURE_B: True}
    assert all(p["passed"] for p in r["probes"])


def test_independent_key_naive_shared_switch_cross_effect():
    naive = m.grl_independent_key(1)["naive"]
    assert naive["shared_key"] == m.SHARED_LEGACY_KEY
    assert naive["cross_effect_count"] == 1
    assert naive["cross_affected"] == [m.FEATURE_B]
    assert naive["effective_states_after"][m.FEATURE_B] is True


def test_feature_switch_registry_direct():
    reg = m.FeatureSwitchRegistry()
    assert reg.register(m.FEATURE_A) == m.KEY_A
    assert reg.register(m.FEATURE_B) == m.KEY_B
    reg.set_enabled(m.FEATURE_A, True)
    assert reg.is_enabled(m.FEATURE_A) is True
    assert reg.is_enabled(m.FEATURE_B) is False
    reg.set_enabled(m.FEATURE_B, True)
    assert reg.is_enabled(m.FEATURE_A) is True and reg.is_enabled(m.FEATURE_B) is True
    assert len(set(reg.distinct_keys())) == 2


def test_independent_key_custom_features():
    r = m.grl_independent_key({"features": ["feat_x", "feat_y", "feat_x"]})
    branch = r["fixed"]["branches"]["custom_features"]
    keys = [c["key"] for c in branch]
    assert all(k.startswith("feature.") and k.endswith(".enabled") for k in keys)
    assert r["ok"] is True


# ---------------------------------------------------------------------------
# 5. 回滚按热更新
# ---------------------------------------------------------------------------


def test_hot_rollback_canonical():
    r = m.grl_hot_rollback(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    rb = f["rollback"]
    assert rb["new_revision"] == 4
    assert rb["kind"] == "rollback"
    assert rb["rolled_back_from"] == 3
    assert rb["rolled_back_to"] == 2
    assert rb["active_config_version"] == m.CFG_V2
    assert rb["active_qa_percent"] == 50
    assert f["hot_client"]["hot_apply_count"] == 4
    assert f["hot_client"]["restart_count"] == 0
    assert f["hot_client"]["applied_without_restart"] is True
    assert f["unknown_target_probe"]["handled"] is True
    assert f["unknown_target_probe"]["revision_count_unchanged"] is True
    naive = f["naive_restart_contrast"]
    assert naive["stale_after_rollback"] is True
    assert naive["restarts_required"] == 1
    assert naive["after_restart_config_version"] == m.CFG_V2
    assert all(p["passed"] for p in r["probes"])


def test_config_store_rollback_appends_revision():
    store = m.ConfigVersionStore([m.DOC_V1, m.DOC_V2, m.DOC_V3])
    assert store.active()["version_no"] == 3
    try:
        store.rollback(99)
        assert False, "expected GrayReleaseError"
    except m.GrayReleaseError as e:
        assert e.code == "version_not_found"
    assert len(store.history()) == 3  # 失败回滚不追加
    rb = store.rollback(2)
    assert rb["revision"] == 4 and rb["kind"] == "rollback"
    assert store.active()["config"]["config_version"] == m.CFG_V2
    assert len(store.history()) == 4  # 历史保留，不抹掉 v3


def test_hot_client_applies_without_restart():
    client = m.HotConfigClient()
    receipt = client.apply(m.DOC_V3)
    assert receipt["hot"] is True and receipt["restart_required"] is False
    assert client.restart_count == 0 and client.current["config_version"] == m.CFG_V3
    out = client.restart(m.ConfigVersionStore([m.DOC_V1, m.DOC_V2]))
    assert out["restart_count"] == 1 and client.current["config_version"] == m.CFG_V2


def test_hot_rollback_custom_target_error_branch():
    r = m.grl_hot_rollback({"target_version": 999})
    branch = r["fixed"]["branches"]["custom_rollback"]
    assert branch["error"] == "version_not_found" and branch["handled"] is True
    r2 = m.grl_hot_rollback({"target_version": 1})
    branch2 = r2["fixed"]["branches"]["custom_rollback"]
    assert branch2["rollback"]["new_revision"] == 4
    assert branch2["rollback"]["active_config_version"] == m.CFG_V1


# ---------------------------------------------------------------------------
# 6. 生效按会话重建
# ---------------------------------------------------------------------------


def test_session_rebuild_canonical_trajectory():
    r = m.grl_session_rebuild(1)
    assert r["proof"]["canonical_fixture_strong"] is True
    f = r["fixed"]
    assert [t["visible"] for t in f["trajectory"]] == [True, False, True]
    assert [t["config_version"] for t in f["trajectory"]] == [m.CFG_V2, m.CFG_V4, m.CFG_V2]
    assert f["rebuild_count"] == 2
    assert f["closed_count"] == 2
    assert f["restart_count"] == 0
    assert f["active_session_id"] == m.SID_RB
    assert f["session_ids_distinct"] is True
    assert f["same_config_redecision_equal"] is True
    # 隔离对端用户的会话不受重建影响。
    peer = f["isolation_peer"]
    assert peer["user_id"] == m.USER_NEW and peer["closed"] is False and peer["visible"] is True
    assert all(p["passed"] for p in r["probes"])


def test_session_manager_rebuild_closes_old_and_binds_new():
    manager = m.SessionManager()
    s0 = manager.open(m.USER_OLD, m.USER_OLD, m.DOC_V2, session_id="s0")
    assert s0.entry_view()["visible"] is True
    old, s1 = manager.rebuild(m.USER_OLD, m.DOC_V4, session_id="s1")
    assert old is s0 and s0.closed is True and s1.closed is False
    assert s1.entry_view()["visible"] is False
    assert manager.rebuild_count == 1 and manager.closed_count == 1
    # 另一个用户的会话独立。
    other = manager.open(m.USER_NEW, m.USER_NEW, m.DOC_V2, session_id="s-other")
    manager.rebuild(m.USER_OLD, m.DOC_V2, session_id="s2")
    assert other.closed is False and other.entry_view()["visible"] is True


def test_gray_session_entry_carries_version_and_bucket():
    s = m.GraySession("sess-x", m.USER_OLD, m.DOC_V2)
    view = s.entry_view()
    assert view["visible"] is True
    entry = view["entry"]
    assert entry["config_version"] == m.CFG_V2 and entry["bucket"] == 1
    assert entry["key"] == m.KEY_A and entry["ui_version"] == m.QA_UI_V2


def test_session_rebuild_custom_unknown_key():
    r = m.grl_session_rebuild({"rebuild_missing_session": True})
    created = r["fixed"]["branches"]["rebuild_unknown_key"]["created"]
    assert created.startswith("grl-sess-") and r["ok"] is True


# ---------------------------------------------------------------------------
# 7. 端到端生命周期：六条方针串成一次真实灰度运营
# ---------------------------------------------------------------------------


def test_end_to_end_lifecycle_six_fixes_compose():
    # 版本库：v1 10% -> v2 50% -> v3 误推 100%
    store = m.ConfigVersionStore([m.DOC_V1, m.DOC_V2, m.DOC_V3])
    client = m.HotConfigClient()
    for rec in store.history():
        client.apply(rec)
    # 分流按用户标识：老用户在 10%/50% 都命中，扩容用户在 50% 命中。
    d_old_v2 = m.decide(m.USER_OLD, m.DOC_V2["features"][m.FEATURE_A], m.FEATURE_A, m.CFG_V2)
    d_new_v2 = m.decide(m.USER_NEW, m.DOC_V2["features"][m.FEATURE_A], m.FEATURE_A, m.CFG_V2)
    assert d_old_v2["visible"] and d_new_v2["visible"]
    # 两个功能独立键。
    reg = m.FeatureSwitchRegistry()
    reg.register(m.FEATURE_A, m.KEY_A)
    reg.register(m.FEATURE_B, m.KEY_B)
    reg.set_enabled(m.FEATURE_A, True)
    assert reg.is_enabled(m.FEATURE_B) is False
    # 坏配置回滚到 v2（热更新，无重启）。
    rb = store.rollback(2)
    receipt = client.apply(rb)
    assert receipt["hot"] and client.restart_count == 0
    assert client.current["config_version"] == m.CFG_V2
    # 随后 kill switch 关闭 v4：清缓存 + 会话重建。
    cache = m.EntryCache()
    cache.put(m.CACHE_FIXTURE_KEYS[0], {"enabled": True}, feature=m.FEATURE_A, config_version=2)
    assert cache.purge_feature(m.FEATURE_A) == [m.CACHE_FIXTURE_KEYS[0]]
    manager = m.SessionManager()
    s0 = manager.open(m.USER_OLD, m.USER_OLD, client.current)
    assert s0.entry_view()["visible"] is True
    _, s1 = manager.rebuild(m.USER_OLD, m.DOC_V4)
    assert s1.entry_view()["visible"] is False
    # 全程不需要重启。
    assert client.restart_count == 0 and manager.rebuild_count == 1


# ---------------------------------------------------------------------------
# 8. 流水线契约
# ---------------------------------------------------------------------------


def test_load_pipeline_tolerant():
    ld = m.load_grayrelease(json.dumps({"seed": 9}, ensure_ascii=False))
    assert ld["ok"] is True and ld["seed"] == 9 and ld["source_kind"] == "json_string"
    assert m.load_grayrelease(object())["ok"] is True
    assert m.load_grayrelease("not-json-and-not-a-path")["ok"] is True
    assert m.load_grayrelease(None)["ok"] is True
    assert m.load_grayrelease({"seed": 2})["seed"] == 2
    assert m.load_grayrelease(1)["seed"] == 1 and m.load_grayrelease(1)["source_kind"] == "seed"


def test_build_summary_contract():
    b = m.build_grayrelease(1)
    s = b["summary"]
    assert s["topic"] == m.TOPIC
    assert s["fixes"] == m.FIX_IDS
    assert s["all_fixes_ok"] is True
    assert s["canonical_strong_count"] == 6
    assert s["timeline_events"] == len(b["timeline"]) == 66
    assert s["replay_invariants_ok"] is True
    json.dumps(b, ensure_ascii=False)


def test_render_report_contract():
    r = m.render_grayrelease(1)
    assert r["ok"] is True
    assert m.TOPIC in r["text"]
    assert r["node_count"] == 15 and len(r["layout_tree"]) == r["node_count"]
    assert all(r["rendered_fixes"].values())
    assert all(title in r["text"] for title in m.FIX_TITLES.values())
    # 传入 build 结果直接渲染。
    assert m.render_grayrelease(m.build_grayrelease(1))["node_count"] == 15


def test_validate_pipeline():
    v = m.validate_grayrelease(1)
    assert v["ok"] is True
    assert v["errors"] == []
    assert v["check_count"] >= 12
    assert all(c["passed"] for c in v["checks"])
    assert v["bad_config_rejected"] is True
    assert v["weird_input_cases"] == len(m.ALL_ENTRY_NAMES) * 8
    assert v["weird_battery_ok"] is True
    bad = m._validate_config_dict({"percent": 999, "enabled": "x", "feature": 1,
                                    "users": "nope", "seed": "s", "mod": 1})
    assert len(bad) >= 5
    assert m._validate_config_dict({}) == []
    # 重入调用返回轻量 ok 信封而不是递归爆炸。
    assert m.validate_grayrelease(1)["ok"] is True


def test_metrics_pipeline_canonical_values():
    mm = m.metrics_grayrelease(1)
    assert mm["all_requirements_met"] is True
    assert mm["canonical_strong_count"] == 6
    assert mm["timeline_events"] == 66
    assert mm["user_bucket_gray_at_10"] == 10
    assert mm["user_bucket_gray_at_50"] == 50
    assert mm["user_bucket_naive_visible"] == 100
    assert mm["config_version_added"] == 40
    assert mm["config_version_removed"] == 0
    assert mm["config_version_reevaluated"] == 100
    assert mm["config_version_ui_variants_fixed"] == 1
    assert mm["config_version_naive_ui_variants"] == 2
    assert mm["cache_keys_purged"] == 6
    assert mm["cache_unrelated_kept"] == 2
    assert mm["cache_fixed_stale_visible"] == 0
    assert mm["cache_naive_stale_visible"] == 6
    assert mm["independent_cross_effects"] == 0
    assert mm["independent_naive_cross_effects"] == 1
    assert mm["rollback_new_revision"] == 4
    assert mm["rollback_active_percent"] == 50
    assert mm["rollback_restart_count"] == 0
    assert mm["rollback_naive_restarts"] == 1
    assert mm["session_rebuild_count"] == 2
    assert mm["session_closed_count"] == 2
    assert mm["session_restart_count"] == 0
    assert (mm["session_initial_visible"], mm["session_off_visible"],
            mm["session_rollback_visible"]) == (True, False, True)


def test_audit_pipeline_six_fix_ids():
    au = m.audit_grayrelease(1)
    assert au["ok"] is True
    assert au["all_stages_ran"] is True
    assert [c["id"] for c in au["checks"]] == m.FIX_IDS
    assert len(au["checks"]) == 6
    assert all(c["passed"] for c in au["checks"])


def test_fallback_pipeline_six_cases_and_battery():
    fb = m.fallback_grayrelease(1)
    assert fb["ok"] is True
    assert fb["passed_cases"] == fb["total_cases"] == 6
    assert fb["all_safe"] is True
    assert fb["all_errors_structured"] is True
    assert fb["weird_battery"]["ok"] is True
    assert fb["weird_battery"]["calls"] == len(m.ALL_ENTRY_NAMES) * 8
    # 重入安全。
    assert m.fallback_grayrelease(1)["ok"] is True


def test_determinism_pipeline():
    d = m.determinism_grayrelease(1)
    assert d["ok"] is True
    assert d["deterministic"] is True
    assert d["build_equal"] and d["metrics_equal"] and d["replay_equal"]
    d2 = m.determinism_grayrelease({"seed": 7})
    assert d2["deterministic"] is True


def test_replay_canonical_matches_build():
    rp = m.replay_grayrelease(1)
    assert rp["ok"] is True
    assert rp["canonical_timeline"] is True
    assert rp["matches_built_snapshot"] is True
    assert rp["replayed_events"] == 66
    assert rp["ignored_events"] == 0
    built_counters = m.build_grayrelease(1)["snapshot"]["counters"]
    assert rp["snapshot"]["cache_keys_purged"] == built_counters["cache_keys_purged"] == 6
    assert rp["snapshot"]["sessions_rebuilt"] == built_counters["sessions_rebuilt"] == 2
    assert rp["snapshot"]["rollbacks_published"] == 1


def test_replay_custom_events_tolerant():
    custom = m.replay_grayrelease([{"type": "sessions_rebuilt"}, {"type": "unknown"}, "bad"])
    assert custom["ok"] is True
    assert custom["replayed_events"] == 1
    assert custom["ignored_events"] == 2
    assert custom["snapshot"]["sessions_rebuilt"] == 1
    assert m.replay_grayrelease("not-a-list")["ok"] is True
    assert m.replay_grayrelease([])["ok"] is True
    r = m.replay_grayrelease({"events": [{"type": "flag_toggled"}, {"type": "flag_toggled"}]})
    assert r["snapshot"]["flag_toggles"] == 2
    assert m.replay_grayrelease(3)["replayed_events"] == 0


def test_timeline_reducer_counter_conservation():
    red = m.reduce_timeline(m.canonical_timeline())
    assert red["applied_events"] == 66
    assert red["ignored_events"] == 0
    assert sum(red["counters"].values()) == red["applied_events"]
    c = red["counters"]
    assert c["config_published"] == 5
    assert c["user_bucketings"] == 3
    assert c["cache_entries_seeded"] == 6
    assert c["cache_keys_purged"] == 6
    assert c["flag_toggles"] == 3
    assert c["config_hot_applies"] == 4
    assert c["rollbacks_published"] == 1
    assert c["sessions_opened"] == 4
    assert c["sessions_closed"] == 2
    assert c["sessions_rebuilt"] == 2
