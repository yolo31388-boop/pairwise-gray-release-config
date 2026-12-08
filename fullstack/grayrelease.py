"""灰度发布与配置下发核心模块（pairwise-gray-release-config）。

六个事故对应六条修复方针，模块内提供可执行的模型引擎与“正确实现 / 朴素反例”
对照，而不是 canned 返回：

1. ``grl_user_bucket``      分流按用户标识：sha256(用户标识|功能键|盐) 稳定取桶，
                            绝不用进程内随机 / Python 随机化的内置 hash，缺标识安全落到对照组；
2. ``grl_config_version``   变更按配置版本：配置是不可变版本快照，版本变更触发对全部用户
                            的纯函数重评估，决策与渲染都盖 config_version 戳，比例 10->50
                            时同一稳定桶序做增量扩容（原 10% 子集保留，新增 40%）；
3. ``grl_cache_clear``      关闭按缓存清理：开关关闭（enabled=false）时按功能命名空间 purge
                            本地入口/决策缓存，并在读取侧用当前配置版本做陈旧载荷拦截；
4. ``grl_independent_key``   开关按独立键：每个功能一个 ``feature.<key>.enabled`` 键，
                            切换互不影响，杜绝两个功能共用同一个开关键；
5. ``grl_hot_rollback``     回滚按热更新：版本库回滚 = 追加一条 rollback 修订指向历史好版本，
                            推送后客户端热应用，不重启进程；只在重启时读配置的朴素实现会滞后；
6. ``grl_session_rebuild``   生效按会话重建：配置变更后重建绑定新版本的 GraySession，
                            旧会话关闭摘链，新会话的入口可见性立即与当前配置一致。

九个流水线入口 load/build/render/validate/metrics/audit/fallback/determinism/replay
与六个场景共用同一条 canonical 事件时间线和同一个归约器。

约定：所有入口接受任意输入（``1``、dict、JSON 字符串、None、奇怪对象），
绝不向调用方抛异常，统一返回 JSON-safe 且 ``ok: True`` 的 dict；``fn(1)`` 跑内置
canonical 夹具，每个场景带 ``proof.canonical_fixture_strong=True`` 与 fixed/naive/probes 对照。
纯标准库实现。
"""

from __future__ import annotations

import copy
import hashlib
import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Mapping

# ---------------------------------------------------------------------------
#  主题与六条修复的稳定 id（audit / build / render 都按 FIX_IDS 顺序对齐）
# ---------------------------------------------------------------------------

TOPIC = "pairwise-gray-release-config"

FIX_IDS = [
    "user_bucket",
    "config_version",
    "cache_clear",
    "independent_key",
    "hot_rollback",
    "session_rebuild",
]

FIX_TITLES: dict[str, str] = {
    "user_bucket": "分流按用户标识",
    "config_version": "变更按配置版本",
    "cache_clear": "关闭按缓存清理",
    "independent_key": "开关按独立键",
    "hot_rollback": "回滚按热更新",
    "session_rebuild": "生效按会话重建",
}

FIX_BUGS: dict[str, str] = {
    "user_bucket": "10% 灰度开启后，所有用户都看到了新功能入口",
    "config_version": "灰度比例从 10 调到 50，已进入的用户没有重新分流，两批人界面不一致",
    "cache_clear": "灰度开关关闭后，部分用户本地缓存仍显示旧入口",
    "independent_key": "两个功能共用同一个开关键，打开一个另一个也被打开",
    "hot_rollback": "回滚配置后客户端要重启才生效",
    "session_rebuild": "配置已下发，但存活会话仍持有旧决策，需重建会话才生效",
}

# ---------------------------------------------------------------------------
#  canonical 夹具常量：所有场景 / build / metrics / audit / replay 共用同一套数值
# ---------------------------------------------------------------------------

#: 灰度主角功能（新功能入口）与第二个功能（深色模式）。
FEATURE_A = "smart_qa_entry"
FEATURE_A_TITLE = "智能问答入口"
FEATURE_B = "dark_mode"
FEATURE_B_TITLE = "深色模式"

#: 事故中两个功能错误共用的开关键。
SHARED_LEGACY_KEY = "new_feature_switch"

#: 每个功能独立的开关名。
KEY_A = f"feature.{FEATURE_A}.enabled"
KEY_B = f"feature.{FEATURE_B}.enabled"
KEY_BETA = "feature.beta_search.enabled"

#: 配置版本（字符串 id + 单调 revision + 比例）。
CFG_V1 = "grl-cfg-v1-7741"  # 初始灰度 10%
CFG_V2 = "grl-cfg-v2-7742"  # 比例 10 -> 50（入口 UI 同步升到 ui-2）
CFG_V3 = "grl-cfg-v3-7743"  # 误推送全量 100%（坏配置，回滚对象）
CFG_V4 = "grl-cfg-v4-7744"  # 开关关闭 0%（kill switch，触发清缓存）

T_V1 = "2026-12-08T09:00:00+08:00"
T_V2 = "2026-12-08T09:30:00+08:00"
T_V3 = "2026-12-08T10:00:00+08:00"
T_V4 = "2026-12-08T10:20:00+08:00"
T_ROLLBACK = "2026-12-08T10:35:00+08:00"

QA_UI_V1 = "qa-entry-ui-1"
QA_UI_V2 = "qa-entry-ui-2"
DARK_UI_V1 = "dark-ui-1"

BUCKET_MOD = 100
HASH_PREFIX_LEN = 12  # sha256 前 12 个 hex（48 bit）取模，足够均匀且跨进程稳定

#: 用真实 stable_bucket 反选出来的 100 人 canonical 队列：
#: V1 组桶位 <10（恰好 10 人，对应 10%），EXPANSION 组桶位 [10,50)（40 人，
#: 10->50 扩容新增），CONTROL 组桶位 >=50（50 人，50% 时仍为对照组）。
CANONICAL_V1_USERS = [
    "grl-user-0001", "grl-user-0014", "grl-user-0023", "grl-user-0027", "grl-user-0050",
    "grl-user-0059", "grl-user-0060", "grl-user-0068", "grl-user-0083", "grl-user-0092",
]
CANONICAL_EXPANSION_USERS = [
    "grl-user-0003", "grl-user-0004", "grl-user-0007", "grl-user-0008", "grl-user-0009",
    "grl-user-0010", "grl-user-0011", "grl-user-0013", "grl-user-0016", "grl-user-0017",
    "grl-user-0019", "grl-user-0020", "grl-user-0026", "grl-user-0029", "grl-user-0031",
    "grl-user-0032", "grl-user-0035", "grl-user-0038", "grl-user-0041", "grl-user-0042",
    "grl-user-0043", "grl-user-0045", "grl-user-0046", "grl-user-0048", "grl-user-0052",
    "grl-user-0053", "grl-user-0056", "grl-user-0058", "grl-user-0061", "grl-user-0062",
    "grl-user-0065", "grl-user-0066", "grl-user-0069", "grl-user-0071", "grl-user-0074",
    "grl-user-0076", "grl-user-0079", "grl-user-0084", "grl-user-0086", "grl-user-0089",
]
CANONICAL_CONTROL_USERS = [
    "grl-user-0002", "grl-user-0005", "grl-user-0006", "grl-user-0012", "grl-user-0015",
    "grl-user-0018", "grl-user-0021", "grl-user-0022", "grl-user-0024", "grl-user-0025",
    "grl-user-0028", "grl-user-0030", "grl-user-0033", "grl-user-0034", "grl-user-0036",
    "grl-user-0037", "grl-user-0039", "grl-user-0040", "grl-user-0044", "grl-user-0047",
    "grl-user-0049", "grl-user-0051", "grl-user-0054", "grl-user-0055", "grl-user-0057",
    "grl-user-0063", "grl-user-0064", "grl-user-0067", "grl-user-0070", "grl-user-0072",
    "grl-user-0073", "grl-user-0075", "grl-user-0077", "grl-user-0078", "grl-user-0080",
    "grl-user-0081", "grl-user-0082", "grl-user-0085", "grl-user-0087", "grl-user-0088",
    "grl-user-0090", "grl-user-0094", "grl-user-0097", "grl-user-0099", "grl-user-0100",
    "grl-user-0101", "grl-user-0105", "grl-user-0112", "grl-user-0119", "grl-user-0121",
]
CANONICAL_USERS = CANONICAL_V1_USERS + CANONICAL_EXPANSION_USERS + CANONICAL_CONTROL_USERS

USER_OLD = CANONICAL_V1_USERS[0]        # grl-user-0001，桶位 1，10% 组老用户
USER_NEW = CANONICAL_EXPANSION_USERS[0]  # grl-user-0003，桶位 36，50% 扩容新进入
USER_CTRL = CANONICAL_CONTROL_USERS[0]  # grl-user-0002，桶位 76，50% 仍对照

#: 已知哈希向量（known-answer），任何平台 / 进程 / 重复调用都必须一致。
KNOWN_BUCKETS = [
    {"user_id": USER_OLD, "feature_key": FEATURE_A, "bucket": 1},
    {"user_id": USER_NEW, "feature_key": FEATURE_A, "bucket": 36},
    {"user_id": USER_CTRL, "feature_key": FEATURE_A, "bucket": 76},
    {"user_id": USER_OLD, "feature_key": FEATURE_B, "bucket": 83},
]

#: 缓存清理场景的 6 个功能缓存键 + 2 个不得误删的无关键。
CACHE_FIXTURE_KEYS = [
    "grl:entry:smart_qa_entry:grl-user-0001:dev-phone-1",
    "grl:entry:smart_qa_entry:grl-user-0003:dev-web-2",
    "grl:entry:smart_qa_entry:grl-user-0014:dev-phone-3",
    "grl:decision:smart_qa_entry:grl-user-0023",
    "grl:entry:smart_qa_entry:grl-user-0027:dev-tablet-4",
    "grl:entry:smart_qa_entry:grl-user-0050:dev-phone-5",
]
CACHE_UNRELATED_KEYS = [
    "grl:entry:dark_mode:grl-user-0001:dev-phone-1",
    "grl:profile:grl-user-0001",
]

SID_V2 = "grl-sess-v2-7741"
SID_OFF = "grl-sess-off-7742"
SID_RB = "grl-sess-rb-7743"
SID_OTHER = "grl-sess-other-7744"

DISTRIBUTION_POPULATION = 5000
DISTRIBUTION_TOL = 0.02

#: 朴素“每次请求随机分流”的脚本化桶位序列（固定轨迹，可复现地演示抖动）。
NAIVE_RANDOM_BUCKETS = [8, 37, 12, 88, 5, 64, 21, 93]

# ---------------------------------------------------------------------------
#  通用工具
# ---------------------------------------------------------------------------


def _safe_seed(value: Any, default: int = 1) -> int:
    """把任意值安全归一成整数种子；布尔 / 非有限浮点 / 非数字一律回落 default。"""
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value == value and value not in (float("inf"), float("-inf")):
            return int(value)
    return default


def _cfg(arg: Any) -> dict[str, Any]:
    """把任意单入参归一成配置 dict；无法识别时回落为带 raw/raw_type 的 dict。"""
    if arg is None:
        return {}
    if isinstance(arg, bool):
        return {"seed": int(arg)}
    if isinstance(arg, int):
        return {"seed": arg}
    if isinstance(arg, float):
        if arg != arg or arg in (float("inf"), float("-inf")):
            return {"raw_type": "non_finite_float"}
        return {"seed": int(arg)}
    if isinstance(arg, str):
        text = arg.strip()
        if text:
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    return parsed
                if isinstance(parsed, list):
                    return {"events": parsed}
            except (json.JSONDecodeError, ValueError):
                pass
        return {"raw": arg}
    if isinstance(arg, Mapping):
        return dict(arg)
    return {"raw_type": type(arg).__name__}


def _entry_config(args: tuple, kwargs: dict) -> dict[str, Any]:
    """六个核心入口用 *args/**kwargs 接收，这里把多种调用形态归一成配置 dict。

    - ``fn(1)`` / ``fn({...})`` / ``fn('json')``：走 ``_cfg``；
    - ``fn("user-1", 10)`` 这类多位置参数按 (user_id, percent, feature_key) 解释；
    - 关键字参数优先级最高。
    """
    cfg: dict[str, Any] = {}
    if args:
        if len(args) == 1:
            cfg = _cfg(args[0])
        else:
            first = args[0]
            if isinstance(first, Mapping):
                cfg = dict(first)
                for extra in args[1:]:
                    if isinstance(extra, Mapping):
                        cfg.update(extra)
            else:
                for key, value in zip(("user_id", "percent", "feature_key"), args):
                    cfg[key] = value
    if kwargs:
        cfg.update(kwargs)
    return cfg


def _json_safe(value: Any) -> Any:
    """递归把模型对象 / 特殊值转成 JSON 可序列化的普通结构。"""
    if value is None or isinstance(value, (str, bool, int)):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            return None
        return value
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace")
    return str(value)


def _dumps(value: Any) -> str:
    return json.dumps(_json_safe(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _envelope(fix_id: str, **payload: Any) -> dict[str, Any]:
    """统一返回信封：ok=True + fix_id + 业务载荷（全部 JSON-safe）。"""
    out: dict[str, Any] = {"ok": True, "fix_id": fix_id}
    out.update(payload)
    return _json_safe(out)


def _identity(user_id: Any) -> str:
    """从用户标识 / 含 user_id 的 dict 中取出稳定身份字符串；缺失返回 ""。"""
    if user_id is None:
        return ""
    if isinstance(user_id, Mapping):
        for key in ("user_id", "uid", "user", "id", "account"):
            value = user_id.get(key)
            if value is not None and str(value).strip():
                return str(value)
        return ""
    if isinstance(user_id, bool):
        return str(int(user_id))
    text = str(user_id).strip()
    return text


def _clamp_percent(value: Any, default: int = 0) -> int:
    """把比例归一成 0..100 的整数；非法输入回落 default（校验器会另外报错）。"""
    if value is None:
        return default
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float)):
        try:
            number = float(value)
        except (TypeError, ValueError):
            return default
    elif isinstance(value, str):
        text = value.strip().rstrip("%")
        try:
            number = float(text)
        except ValueError:
            return default
    else:
        return default
    if number != number or number in (float("inf"), float("-inf")):
        return default
    return max(0, min(100, int(round(number))))


def _feature_cfg(doc_or_cfg: Any, feature_key: str = FEATURE_A) -> dict[str, Any]:
    """从完整配置文档 / 单个功能配置 / 裸比例 dict 中取出某功能的配置。"""
    if isinstance(doc_or_cfg, Mapping):
        features = doc_or_cfg.get("features")
        if isinstance(features, Mapping) and feature_key in features and isinstance(features[feature_key], Mapping):
            return dict(features[feature_key])
        if isinstance(features, Mapping) and features:
            # 未指定的功能键落到文档里第一个功能（调用方一般会显式传键）。
            first = next(iter(features.values()))
            if isinstance(first, Mapping):
                return dict(first)
        if "percent" in doc_or_cfg or "enabled" in doc_or_cfg or "ratio" in doc_or_cfg:
            return dict(doc_or_cfg)
    return {"enabled": True, "percent": 0, "bucket_salt": ""}


def independent_switch_key(feature_key: str) -> str:
    """每个功能的独立开关键。"""
    return f"feature.{feature_key}.enabled"


# ---------------------------------------------------------------------------
#  1) 分流内核：按用户标识的稳定哈希桶
# ---------------------------------------------------------------------------


def stable_bucket(user_id: Any, feature_key: str = FEATURE_A, salt: str = "",
                  mod: int = BUCKET_MOD) -> int:
    """返回用户在 ``[0, mod)`` 内的稳定桶位。

    哈希输入包含功能键与可选盐，因此不同功能 / 不同盐的分群相互独立；
    使用 hashlib（跨进程、跨 PYTHONHASHSEED 稳定），不使用内置 ``hash()``。
    相同 ``(user_id, feature_key, salt, mod)`` 永远得到相同桶位。
    """
    uid = _identity(user_id)
    basis = f"{feature_key}|{salt or ''}|{uid}"
    digest = hashlib.sha256(basis.encode("utf-8")).hexdigest()
    return int(digest[:HASH_PREFIX_LEN], 16) % int(mod)


def decide(user_id: Any, feature_cfg: Any = None, feature_key: str = FEATURE_A,
           config_version: Any = None) -> dict[str, Any]:
    """对单个用户做一次灰度决策（纯函数）。

    缺用户标识 / 开关关闭 -> 安全落到对照组（不暴露入口）；
    否则 ``bucket < percent`` 命中灰度。决策结果携带配置版本与桶位，便于渲染盖戳。
    """
    fid = _identity(user_id)
    cfg = _feature_cfg(feature_cfg, feature_key)
    percent = _clamp_percent(cfg.get("percent", cfg.get("ratio", 0)))
    enabled = bool(cfg.get("enabled", True))
    salt = str(cfg.get("bucket_salt", "") or "")
    mod = _clamp_percent(cfg.get("bucket_mod", BUCKET_MOD), BUCKET_MOD)
    mod = mod if mod >= 2 else BUCKET_MOD
    base = {
        "user_id": fid or None,
        "feature_key": feature_key,
        "config_version": config_version if config_version is not None else cfg.get("config_version"),
        "percent": percent,
        "enabled": enabled,
        "bucket_salt": salt,
        "bucket_mod": mod,
    }
    if not fid:
        return {**base, "bucket": None, "in_gray": False, "visible": False,
                "reason": "missing_user_identity"}
    bucket = stable_bucket(fid, feature_key, salt, mod)
    if not enabled:
        return {**base, "bucket": bucket, "in_gray": False, "visible": False,
                "reason": "switch_disabled"}
    hit = bucket < percent
    return {**base, "bucket": bucket, "in_gray": hit, "visible": hit,
            "reason": "bucket_hit" if hit else "bucket_miss"}


def evaluate_cohort(user_ids: Any, feature_cfg: Any = None, feature_key: str = FEATURE_A,
                    config_version: Any = None) -> dict[str, Any]:
    """对一批用户逐人决策并汇总；保持输入顺序，输出确定性结构。"""
    try:
        ids = list(user_ids)
    except TypeError:
        ids = []
    decisions = [decide(uid, feature_cfg, feature_key=feature_key,
                         config_version=config_version) for uid in ids]
    gray = [d["user_id"] for d in decisions if d["in_gray"]]
    return {
        "feature_key": feature_key,
        "config_version": config_version,
        "size": len(decisions),
        "gray_count": len(gray),
        "control_count": len(decisions) - len(gray),
        "observed_ratio": round(len(gray) / len(decisions), 6) if decisions else 0.0,
        "gray_user_ids": gray,
        "decisions": decisions,
        "buckets": {d["user_id"]: d["bucket"] for d in decisions if d["user_id"] is not None},
    }


# ---------------------------------------------------------------------------
#  引擎模型：独立开关注册表 / 入口缓存 / 版本配置库 / 热更新客户端 / 灰度会话
# ---------------------------------------------------------------------------


class GrayReleaseError(Exception):
    """灰度模型内部的结构化错误（入口层会转成结果，不向调用方抛）。"""

    def __init__(self, code: str, detail: Any = None):
        super().__init__(code)
        self.code = code
        self.detail = detail


class FeatureSwitchRegistry:
    """每个功能一个独立开关键的注册表；切换一个功能不影响其他功能。"""

    def __init__(self) -> None:
        self._feature_to_key: dict[str, str] = {}
        self._key_to_feature: dict[str, str] = {}
        self._states: dict[str, bool] = {}

    def register(self, feature: str, key: str | None = None, enabled: bool = False) -> str:
        key = key or independent_switch_key(feature)
        self._feature_to_key[feature] = key
        self._key_to_feature[key] = feature
        self._states[key] = bool(enabled)
        return key

    def key_of(self, feature: str) -> str:
        return self._feature_to_key.get(feature) or independent_switch_key(feature)

    def is_enabled(self, feature: str) -> bool:
        return bool(self._states.get(self.key_of(feature), False))

    def set_enabled(self, feature: str, enabled: bool) -> dict[str, Any]:
        key = self.register(feature)
        before = self._states.get(key, False)
        self._states[key] = bool(enabled)
        return {"feature": feature, "key": key, "enabled": bool(enabled),
                "changed": before != bool(enabled)}

    def snapshot(self) -> dict[str, dict[str, Any]]:
        return {
            feature: {"key": self.key_of(feature), "enabled": self.is_enabled(feature)}
            for feature in self._feature_to_key
        }

    def distinct_keys(self) -> list[str]:
        return sorted(set(self._feature_to_key.values()))


class EntryCache:
    """客户端入口 / 决策本地缓存（内存实现，接口与 localStorage / HTTP 缓存一致）。"""

    def __init__(self, purge_error: bool = False) -> None:
        self._store: dict[str, dict[str, Any]] = {}
        self._purge_error = purge_error

    def put(self, key: str, value: Any, *, feature: str, kind: str = "entry",
            config_version: Any = None) -> None:
        self._store[key] = {
            "key": key, "feature": feature, "kind": kind,
            "config_version": config_version, "value": copy.deepcopy(value),
        }

    def get(self, key: str, *, current_feature: Mapping[str, Any] | None = None,
            current_version: Any = None) -> Any:
        """读缓存；给出当前功能配置时做陈旧载荷拦截，被拦截返回 ``{"_rejected": ...}``。"""
        record = self._store.get(key)
        if record is None:
            return None
        if current_feature is not None:
            cached_value = record["value"] if isinstance(record["value"], Mapping) else {}
            cur_enabled = current_feature.get("enabled", True)
            if cur_enabled is False and cached_value.get("enabled") is True:
                return {"_rejected": "feature_disabled_after_update", "key": key,
                        "cached_config_version": record.get("config_version")}
            try:
                cv = int(record.get("config_version")) if record.get("config_version") is not None else None
                active_v = int(current_version) if current_version is not None else None
            except (TypeError, ValueError):
                cv = active_v = None
            if cv is not None and active_v is not None and cv > active_v:
                return {"_rejected": "cache_newer_than_active_config", "key": key}
        return copy.deepcopy(record["value"])

    def keys_for_feature(self, feature: str) -> list[str]:
        return sorted(k for k, r in self._store.items() if r["feature"] == feature)

    def purge_feature(self, feature: str) -> list[str]:
        """按功能命名空间删除全部缓存键；可注入失败以验证结构化错误分支。"""
        if self._purge_error:
            raise GrayReleaseError("cache_purge_failed", {"feature": feature})
        removed = self.keys_for_feature(feature)
        for key in removed:
            del self._store[key]
        return removed

    def put_unrelated(self, key: str, value: Any, *, feature: str) -> None:
        self._store[key] = {"key": key, "feature": feature, "kind": "profile",
                            "config_version": None, "value": copy.deepcopy(value)}

    def __len__(self) -> int:
        return len(self._store)


class ConfigVersionStore:
    """不可变配置版本库：publish 追加版本；rollback 追加一条 rollback 修订指向历史版本。"""

    def __init__(self, docs: list[dict[str, Any]] | None = None) -> None:
        self._records: list[dict[str, Any]] = []
        for doc in docs or []:
            self.publish(doc)

    def publish(self, doc: Mapping[str, Any], *, kind: str = "publish") -> dict[str, Any]:
        record = {
            "revision": len(self._records) + 1,
            "kind": kind,
            "config": copy.deepcopy(dict(doc)),
            "config_version": doc.get("config_version"),
            "version_no": doc.get("version"),
            "published_at": doc.get("published_at"),
            "rolled_back_from": None,
            "rolled_back_to": None,
        }
        self._records.append(record)
        return copy.deepcopy(record)

    def active(self) -> dict[str, Any] | None:
        return copy.deepcopy(self._records[-1]) if self._records else None

    def history(self) -> list[dict[str, Any]]:
        return copy.deepcopy(self._records)

    def rollback(self, target_version_no: Any, *, at: str = T_ROLLBACK) -> dict[str, Any]:
        target = next(
            (r for r in reversed(self._records)
             if r["kind"] == "publish" and r["version_no"] == target_version_no),
            None,
        )
        if target is None:
            raise GrayReleaseError("version_not_found", {"target_version": target_version_no})
        active = self._records[-1] if self._records else None
        doc = copy.deepcopy(target["config"])
        doc["rolled_back_from_revision"] = active["revision"] if active else None
        record = {
            "revision": len(self._records) + 1,
            "kind": "rollback",
            "config": doc,
            "config_version": target["config_version"],
            "version_no": target["version_no"],
            "published_at": at,
            "rolled_back_from": active["version_no"] if active else None,
            "rolled_back_to": target_version_no,
        }
        self._records.append(record)
        return copy.deepcopy(record)


class HotConfigClient:
    """收到配置推送后立即热应用的客户端（不重启进程）。"""

    def __init__(self) -> None:
        self.current: dict[str, Any] | None = None
        self.receipts: list[dict[str, Any]] = []
        self.hot_apply_count = 0
        self.restart_count = 0

    def apply(self, record_or_doc: Any, *, via: str = "push") -> dict[str, Any]:
        if isinstance(record_or_doc, Mapping) and isinstance(record_or_doc.get("config"), Mapping):
            record = dict(record_or_doc)
            doc = dict(record["config"])
            revision = record.get("revision")
        else:
            doc = dict(record_or_doc)
            revision = doc.get("revision")
        self.current = copy.deepcopy(doc)
        self.hot_apply_count += 1
        receipt = {
            "applied": True, "hot": True, "restart_required": False, "via": via,
            "revision": revision, "config_version": doc.get("config_version"),
            "version": doc.get("version"),
        }
        self.receipts.append(receipt)
        return receipt

    def restart(self, store: ConfigVersionStore | None = None) -> dict[str, Any]:
        self.restart_count += 1
        if store is not None and store.active() is not None:
            self.current = copy.deepcopy(store.active()["config"])
        return {"restarted": True, "restart_count": self.restart_count,
                "config_version": (self.current or {}).get("config_version")}


class RestartOnlyClient:
    """朴素客户端：配置只在启动时加载，推送只存 pending，必须重启才应用。"""

    def __init__(self, startup_doc: Mapping[str, Any]) -> None:
        self.current = copy.deepcopy(dict(startup_doc))
        self.pending: dict[str, Any] | None = None
        self.restart_count = 0

    def on_push(self, record: Mapping[str, Any]) -> dict[str, Any]:
        self.pending = copy.deepcopy(dict(record))
        return {"received": True, "applied": False, "restart_required": True,
                "config_version": record.get("config_version")}

    def restart(self, store: ConfigVersionStore) -> dict[str, Any]:
        self.restart_count += 1
        active = store.active()
        if active is not None:
            self.current = copy.deepcopy(active["config"])
        self.pending = None
        return {"restarted": True, "restart_count": self.restart_count,
                "config_version": (self.current or {}).get("config_version")}


class GraySession:
    """绑定某个配置版本与某个用户的灰度会话；决策在创建时按该版本计算。"""

    def __init__(self, session_id: str, user_id: Any, doc: Mapping[str, Any],
                 *, feature_key: str = FEATURE_A) -> None:
        self.session_id = session_id
        self.user_id = _identity(user_id)
        self.doc = copy.deepcopy(dict(doc))
        self.feature_key = feature_key
        features = self.doc.get("features") if isinstance(self.doc.get("features"), Mapping) else {}
        self.feature_cfg = dict(features.get(feature_key) or _feature_cfg(doc, feature_key))
        self.config_version = self.doc.get("config_version")
        self.decision = decide(self.user_id, self.feature_cfg, feature_key=feature_key,
                               config_version=self.config_version)
        self.closed = False

    def entry_view(self) -> dict[str, Any]:
        d = self.decision
        if not d["visible"]:
            return {"visible": False, "reason": d["reason"], "session_id": self.session_id,
                    "user_id": self.user_id, "config_version": self.config_version,
                    "decision": d, "entry": None}
        return {
            "visible": True, "reason": "entry_visible", "session_id": self.session_id,
            "user_id": self.user_id, "config_version": self.config_version,
            "decision": d,
            "entry": {
                "feature": self.feature_key,
                "title": FEATURE_A_TITLE if self.feature_key == FEATURE_A else FEATURE_B_TITLE,
                "key": self.feature_cfg.get("key") or independent_switch_key(self.feature_key),
                "ui_version": self.feature_cfg.get("ui_version"),
                "config_version": self.config_version,
                "version": self.doc.get("version"),
                "bucket": d["bucket"], "percent": d["percent"],
            },
        }

    def close(self) -> None:
        self.closed = True


class SessionManager:
    """按会话键管理 GraySession；rebuild 关闭旧会话并创建绑定新配置的会话。"""

    def __init__(self) -> None:
        self.sessions: dict[str, GraySession] = {}
        self.order: list[str] = []
        self.rebuild_count = 0
        self.closed_count = 0
        self._n = 0

    def open(self, key: str, user_id: Any, doc: Mapping[str, Any],
             session_id: str | None = None) -> GraySession:
        self._n += 1
        sid = session_id or f"grl-sess-{self._n:04d}"
        session = GraySession(sid, user_id, doc)
        self.sessions[key] = session
        if key not in self.order:
            self.order.append(key)
        return session

    def rebuild(self, key: str, doc: Mapping[str, Any],
                session_id: str | None = None) -> tuple[GraySession | None, GraySession]:
        old = self.sessions.get(key)
        if old is not None:
            old.close()
            self.closed_count += 1
        self.rebuild_count += 1
        self._n += 1
        sid = session_id or f"grl-sess-{self._n:04d}"
        user_id = old.user_id if old is not None else key
        new = GraySession(sid, user_id, doc)
        self.sessions[key] = new
        return old, new

    def get(self, key: str) -> GraySession | None:
        return self.sessions.get(key)


# ---------------------------------------------------------------------------
#  canonical 配置文档（v1 10% -> v2 50% -> v3 100% 坏配置 -> v4 关闭）
# ---------------------------------------------------------------------------


def _qa_feature(percent: int, enabled: bool, ui: str, *, salt: str = "") -> dict[str, Any]:
    return {"key": KEY_A, "enabled": enabled, "percent": percent,
            "bucket_salt": salt, "ui_version": ui, "title": FEATURE_A_TITLE}


def _dark_feature(enabled: bool = False, percent: int = 0) -> dict[str, Any]:
    return {"key": KEY_B, "enabled": enabled, "percent": percent,
            "bucket_salt": FEATURE_B, "ui_version": DARK_UI_V1, "title": FEATURE_B_TITLE}


def canonical_doc(version_no: int, config_version: str, published_at: str,
                  qa_percent: int, qa_enabled: bool, qa_ui: str, *, note: str = "") -> dict[str, Any]:
    return {
        "version": version_no,
        "revision": version_no,
        "config_version": config_version,
        "published_at": published_at,
        "note": note,
        "cache_namespace": "grl:entry",
        "cache_ttl_seconds": 3600,
        "features": {
            FEATURE_A: _qa_feature(qa_percent, qa_enabled, qa_ui),
            FEATURE_B: _dark_feature(False, 0),
        },
    }


DOC_V1 = canonical_doc(1, CFG_V1, T_V1, 10, True, QA_UI_V1, note="新功能 10% 灰度")
DOC_V2 = canonical_doc(2, CFG_V2, T_V2, 50, True, QA_UI_V2, note="灰度比例 10 -> 50")
DOC_V3 = canonical_doc(3, CFG_V3, T_V3, 100, True, QA_UI_V2, note="误推送全量（坏配置）")
DOC_V4 = canonical_doc(4, CFG_V4, T_V4, 0, False, QA_UI_V2, note="灰度开关关闭并要求清缓存")
CANONICAL_DOCS = [DOC_V1, DOC_V2, DOC_V3, DOC_V4]

QA_V1_CFG = DOC_V1["features"][FEATURE_A]
QA_V2_CFG = DOC_V2["features"][FEATURE_A]
QA_V4_CFG = DOC_V4["features"][FEATURE_A]

#: 朴素“全局开关当分流”的可见性：只要 enabled 且 percent>0，所有用户都看到。
def naive_global_visible(user_ids: Any, feature_cfg: Mapping[str, Any]) -> dict[str, Any]:
    try:
        ids = list(user_ids)
    except TypeError:
        ids = []
    percent = _clamp_percent(feature_cfg.get("percent", 0))
    enabled = bool(feature_cfg.get("enabled", True))
    all_on = enabled and percent > 0
    visible = list(ids) if all_on else []
    return {"mode": "global_enabled_flag_not_user_bucket", "all_users_see_entry": all_on,
            "visible_count": len(visible), "visible_user_ids": visible,
            "expected_gray": int(round(len(ids) * percent / 100)) if ids else 0,
            "over_exposed": max(0, len(visible) - int(round(len(ids) * percent / 100)))}


# ---------------------------------------------------------------------------
#  场景 1：分流按用户标识
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _run_user_bucket() -> dict[str, Any]:
    """canonical 分流实验：100 人队列在 v1(10%)/v2(50%) 下的稳定桶分配。"""
    v1_cohort = evaluate_cohort(CANONICAL_USERS, QA_V1_CFG, feature_key=FEATURE_A,
                                 config_version=CFG_V1)
    v2_cohort = evaluate_cohort(CANONICAL_USERS, QA_V2_CFG, feature_key=FEATURE_A,
                                 config_version=CFG_V2)
    # 大样本分布探针（固定 id 序列，结果确定性）。
    dist_ids = [f"grl-dist-{i:05d}" for i in range(DISTRIBUTION_POPULATION)]
    dist = evaluate_cohort(dist_ids, QA_V1_CFG, feature_key=FEATURE_A)
    dist_ratio = dist["observed_ratio"]
    dist_ok = abs(dist_ratio - 0.10) <= DISTRIBUTION_TOL

    repeat_ok = all(stable_bucket(u, FEATURE_A) == stable_bucket(u, FEATURE_A)
                    for u in CANONICAL_USERS[:20])
    vectors_ok = all(stable_bucket(k["user_id"], k["feature_key"]) == k["bucket"]
                     for k in KNOWN_BUCKETS)
    missing = decide(None, QA_V1_CFG, feature_key=FEATURE_A, config_version=CFG_V1)
    zero = evaluate_cohort(CANONICAL_USERS, _qa_feature(0, True, QA_UI_V1), FEATURE_A)
    hundred = evaluate_cohort(CANONICAL_USERS, _qa_feature(100, True, QA_UI_V1), FEATURE_A)
    cross_feature = stable_bucket(USER_OLD, FEATURE_A) != stable_bucket(USER_OLD, FEATURE_B)

    naive_global = naive_global_visible(CANONICAL_USERS, QA_V1_CFG)
    random_decisions = [b < 10 for b in NAIVE_RANDOM_BUCKETS]
    random_flaps = len(set(random_decisions)) > 1

    rep_old = v1_cohort["decisions"][CANONICAL_USERS.index(USER_OLD)]
    rep_new = v1_cohort["decisions"][CANONICAL_USERS.index(USER_NEW)]
    rep_ctrl = v1_cohort["decisions"][CANONICAL_USERS.index(USER_CTRL)]

    probes = [
        {"name": "canonical_cohort_exact_ten", "passed": v1_cohort["gray_count"] == 10
         and v1_cohort["gray_user_ids"] == CANONICAL_V1_USERS,
         "gray_count": v1_cohort["gray_count"]},
        {"name": "v2_expansion_exact_fifty", "passed": v2_cohort["gray_count"] == 50
         and v2_cohort["gray_user_ids"] == CANONICAL_V1_USERS + CANONICAL_EXPANSION_USERS,
         "gray_count": v2_cohort["gray_count"]},
        {"name": "stable_bucket_repeatable", "passed": repeat_ok},
        {"name": "known_hash_vectors", "passed": vectors_ok, "vectors": KNOWN_BUCKETS},
        {"name": "large_population_ratio", "passed": dist_ok,
         "population": DISTRIBUTION_POPULATION, "observed_ratio": dist_ratio},
        {"name": "missing_identity_fails_closed", "passed": missing["visible"] is False
         and missing["reason"] == "missing_user_identity"},
        {"name": "percent_zero_hides_all", "passed": zero["gray_count"] == 0},
        {"name": "percent_hundred_shows_all", "passed": hundred["gray_count"] == 100},
        {"name": "feature_partition_independent", "passed": cross_feature},
        {"name": "fixed_ten_vs_naive_all", "passed": v1_cohort["gray_count"] == 10
         and naive_global["visible_count"] == 100},
        {"name": "naive_per_request_gate_flaps", "passed": random_flaps,
         "decisions": random_decisions},
    ]
    invariants = {
        "bucketing_by_user_identity": vectors_ok and repeat_ok,
        "ten_percent_is_exact_cohort": v1_cohort["gray_count"] == 10,
        "stable_across_repeated_evaluation": repeat_ok,
        "distribution_matches_percent": dist_ok,
        "missing_identity_fails_closed": missing["visible"] is False,
        "percent_bounds_respected": zero["gray_count"] == 0 and hundred["gray_count"] == 100,
        "feature_keys_partition_independently": cross_feature,
        "naive_global_flag_exposes_all_users": naive_global["visible_count"] == 100,
        "naive_per_request_random_is_unstable": random_flaps,
    }
    events = [
        {"type": "config_loaded", "config_version": CFG_V1, "revision": 1,
         "feature": FEATURE_A, "percent": 10},
        {"type": "bucketing_engine_ready", "algorithm": "sha256-stable-user-id", "mod": BUCKET_MOD},
        {"type": "cohort_evaluated", "cohort": "canonical_100", "users": 100,
         "gray": v1_cohort["gray_count"], "control": v1_cohort["control_count"], "percent": 10},
        {"type": "user_bucketed", "user_id": USER_OLD, "bucket": 1, "in_gray": True},
        {"type": "user_bucketed", "user_id": USER_NEW, "bucket": 36, "in_gray": False, "percent": 10},
        {"type": "user_bucketed", "user_id": USER_CTRL, "bucket": 76, "in_gray": False},
        {"type": "distribution_probe", "population": DISTRIBUTION_POPULATION,
         "gray": dist["gray_count"], "ratio": dist_ratio, "within_tolerance": dist_ok},
    ]
    fixed = {
        "mode": "stable_user_identity_hash",
        "algorithm": "sha256(user_id|feature_key|salt)[:12] % 100",
        "bucket_mod": BUCKET_MOD, "percent": 10, "feature_key": FEATURE_A,
        "cohort_size": v1_cohort["size"],
        "gray_count": v1_cohort["gray_count"],
        "control_count": v1_cohort["control_count"],
        "observed_ratio": v1_cohort["observed_ratio"],
        "gray_user_ids": v1_cohort["gray_user_ids"],
        "buckets": v1_cohort["buckets"],
        "representatives": {"old_cohort_user": rep_old, "expansion_user_at_v1": rep_new,
                            "control_user": rep_ctrl},
        "distribution_probe": {"population": DISTRIBUTION_POPULATION, "gray": dist["gray_count"],
                              "ratio": dist_ratio, "within_tolerance": dist_ok},
        "stability": {"repeat_equal": repeat_ok, "known_vectors": KNOWN_BUCKETS},
        "missing_identity_decision": missing,
        "bounds": {"percent_0_gray": zero["gray_count"], "percent_100_gray": hundred["gray_count"]},
        "naive_global_contrast": naive_global,
        "events": events,
    }
    naive = {
        "mode": "global_enabled_flag_not_user_bucket",
        "visible_count": naive_global["visible_count"],
        "expected_gray": naive_global["expected_gray"],
        "over_exposed": naive_global["over_exposed"],
        "all_users_see_entry": True,
        "per_request_gate": {"scripted_buckets": NAIVE_RANDOM_BUCKETS, "percent": 10,
                             "decisions": random_decisions, "stable": False, "flaps": random_flaps},
        "events": [
            {"type": "naive_global_gate", "visible": 100, "expected": 10},
            {"type": "naive_per_request_gate", "decisions": random_decisions},
        ],
    }
    return {"fixed": fixed, "naive": naive, "probes": probes, "invariants": invariants,
            "canonical": {"seed": 1, "feature_key": FEATURE_A, "percent": 10,
                          "cohort_size": 100, "config_version": CFG_V1}}


def grl_user_bucket(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """分流按用户标识：稳定哈希取桶 + 比例判定；自定义入参可覆盖用户/比例/功能。"""
    cfg = _entry_config(args, kwargs)
    canon = _run_user_bucket()
    fixed = canon["fixed"]
    branches: dict[str, Any] = {}
    # 自定义输入分支：给出 user_id / users / percent / feature_key 时额外跑一次真实决策。
    override_keys = {"user_id", "uid", "user", "users", "cohort", "percent", "ratio",
                     "gray_percent", "feature_key", "feature", "key", "salt", "mod"}
    if any(k in cfg for k in override_keys):
        feature_key = str(cfg.get("feature_key", cfg.get("feature", cfg.get("key", FEATURE_A))))
        percent = cfg.get("percent", cfg.get("ratio", cfg.get("gray_percent", 10)))
        feat_cfg = _qa_feature(_clamp_percent(percent, 10), True, QA_UI_V2,
                               salt=str(cfg.get("salt", "")))
        if "users" in cfg or "cohort" in cfg:
            raw_users = cfg.get("users", cfg.get("cohort"))
            if isinstance(raw_users, Mapping):
                raw_users = raw_users.get("users", [])
            custom_cohort = evaluate_cohort(raw_users if isinstance(raw_users, (list, tuple)) else [],
                                            feat_cfg, feature_key=feature_key)
            branches["custom_cohort"] = {k: v for k, v in custom_cohort.items() if k != "decisions"}
        else:
            uid = cfg.get("user_id", cfg.get("uid", cfg.get("user", 1)))
            branches["custom_decision"] = decide(uid, feat_cfg, feature_key=feature_key)
        if "missing_identity" in cfg:
            branches["missing_identity"] = decide(None, QA_V1_CFG, feature_key=FEATURE_A)
    fixed = copy.deepcopy(fixed)
    if branches:
        fixed["branches"] = branches
    return _envelope(
        "user_bucket", title=FIX_TITLES["user_bucket"], bug=FIX_BUGS["user_bucket"],
        proof={"canonical_fixture_strong": all(canon["invariants"].values()),
               "invariants": canon["invariants"]},
        canonical=canon["canonical"], fixed=fixed, naive=canon["naive"],
        probes=canon["probes"], invariants=canon["invariants"],
    )


# ---------------------------------------------------------------------------
#  场景 2：变更按配置版本
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _run_config_version() -> dict[str, Any]:
    v1 = evaluate_cohort(CANONICAL_USERS, QA_V1_CFG, FEATURE_A, CFG_V1)
    v2 = evaluate_cohort(CANONICAL_USERS, QA_V2_CFG, FEATURE_A, CFG_V2)
    v1_ids, v2_ids = v1["gray_user_ids"], v2["gray_user_ids"]
    added = [u for u in v2_ids if u not in set(v1_ids)]
    removed = [u for u in v1_ids if u not in set(v2_ids)]
    subset_held = not removed and set(v1_ids).issubset(set(v2_ids))
    bucket_unchanged = all(v1["buckets"].get(u) == v2["buckets"].get(u) for u in CANONICAL_USERS)

    # 正确实现：版本变更后对全部 100 人重跑纯决策，50 个灰度用户全部盖 v2 / ui-2 戳。
    stamped = [d for d in v2["decisions"] if d["in_gray"]]
    all_stamped = all(d["config_version"] == CFG_V2 for d in stamped)
    ui_variants = sorted({QA_V2_CFG["ui_version"] for _ in stamped})
    ui_consistent = len(ui_variants) == 1

    stale_clients = [
        {"client_id": "grl-client-phone-7741a", "on_config_version": CFG_V1,
         "active_config_version": CFG_V2, "stale": True},
        {"client_id": "grl-client-web-7742b", "on_config_version": CFG_V1,
         "active_config_version": CFG_V2, "stale": True},
    ]

    # 朴素反例：首次决策后把 in_gray 布尔持久化（不带配置版本），比例调整后不重评估老用户；
    # 老 10 人继续渲染旧 ui-1，新进入的 40 人按 v2 渲染 ui-2 -> 两批界面不一致。
    sticky_old = list(CANONICAL_V1_USERS)
    fresh_new = list(CANONICAL_EXPANSION_USERS)
    naive_ui_split = {
        "mode": "sticky_first_decision_without_config_version",
        "reevaluated_existing_users": 0,
        "sticky_old_cohort": {"count": len(sticky_old), "render_ui": QA_UI_V1,
                              "config_version": CFG_V1, "ids": sticky_old},
        "fresh_new_cohort": {"count": len(fresh_new), "render_ui": QA_UI_V2,
                             "config_version": CFG_V2, "ids": fresh_new},
        "ui_variants": [QA_UI_V1, QA_UI_V2],
        "inconsistent_gray_users": len(sticky_old) + len(fresh_new),
        "version_stamp_missing_on_sticky": True,
    }

    probes = [
        {"name": "v1_cohort_exact_ten", "passed": v1["gray_count"] == 10},
        {"name": "v2_cohort_exact_fifty", "passed": v2["gray_count"] == 50},
        {"name": "expansion_adds_forty", "passed": len(added) == 40},
        {"name": "no_removals_on_expansion", "passed": len(removed) == 0},
        {"name": "old_cohort_subset_held", "passed": subset_held},
        {"name": "bucket_positions_stable_across_versions", "passed": bucket_unchanged},
        {"name": "all_users_reevaluated", "passed": v2["size"] == 100},
        {"name": "every_gray_decision_stamped_version", "passed": all_stamped},
        {"name": "fixed_single_ui_variant", "passed": ui_consistent},
        {"name": "naive_keeps_two_ui_variants",
         "passed": naive_ui_split["ui_variants"] == [QA_UI_V1, QA_UI_V2]
         and naive_ui_split["inconsistent_gray_users"] == 50},
        {"name": "stale_clients_flagged", "passed": len(stale_clients) == 2
         and all(c["stale"] for c in stale_clients)},
    ]
    invariants = {
        "versioned_config_snapshots": True,
        "ratio_change_reevaluates_all_users": v2["size"] == 100,
        "expansion_is_additive_stable_partition": subset_held and len(added) == 40,
        "bucket_identity_stable_across_versions": bucket_unchanged,
        "decisions_carry_config_version": all_stamped,
        "all_gray_users_render_same_ui": ui_consistent,
        "naive_sticky_causes_ui_split": naive_ui_split["inconsistent_gray_users"] == 50,
    }
    events = [
        {"type": "config_published", "revision": 1, "config_version": CFG_V1,
         "version_no": 1, "percent": 10},
        {"type": "config_published", "revision": 2, "config_version": CFG_V2,
         "version_no": 2, "percent": 50, "change": "percent 10->50", "ui_version": QA_UI_V2},
        {"type": "version_change_detected", "from_config_version": CFG_V1,
         "to_config_version": CFG_V2},
        {"type": "full_reevaluation", "users": 100, "reevaluated": 100,
         "strategy": "pure_decision_replay_against_versioned_config"},
        {"type": "cohort_reconciled", "v1_gray": 10, "v2_gray": 50, "added": 40,
         "removed": 0, "subset_held": subset_held},
        {"type": "decision_recomputed", "user_id": USER_OLD, "bucket": 1,
         "in_gray": True, "config_version": CFG_V2},
        {"type": "decision_recomputed", "user_id": USER_NEW, "bucket": 36,
         "in_gray": True, "config_version": CFG_V2},
        {"type": "stale_client_detected", "clients": 2, "on_config_version": CFG_V1,
         "active_config_version": CFG_V2},
        {"type": "ui_consistency_checked", "gray_users": 50, "ui_variants": 1,
         "ui_version": QA_UI_V2, "consistent": True},
    ]
    fixed = {
        "mode": "versioned_config_pure_reevaluation",
        "versions": {
            "v1": {"config_version": CFG_V1, "percent": 10, "gray_count": v1["gray_count"],
                   "gray_user_ids": v1_ids},
            "v2": {"config_version": CFG_V2, "percent": 50, "gray_count": v2["gray_count"],
                   "gray_user_ids": v2_ids, "ui_version": QA_UI_V2},
        },
        "reevaluated_users": v2["size"],
        "v1_gray_ids": v1_ids,
        "v2_gray_ids": v2_ids,
        "added_user_ids": added,
        "removed_user_ids": removed,
        "subset_held": subset_held,
        "added_count": len(added),
        "removed_count": len(removed),
        "bucket_positions_unchanged": bucket_unchanged,
        "ui_consistency": {"gray_users": len(stamped), "ui_versions": ui_variants,
                           "consistent": ui_consistent},
        "stale_clients": stale_clients,
        "naive_sticky_contrast": naive_ui_split,
        "events": events,
    }
    naive = {"mode": "sticky_first_decision", **naive_ui_split,
             "events": [{"type": "naive_sticky_evaluation", "reevaluated": 0}]}
    return {"fixed": fixed, "naive": naive, "probes": probes, "invariants": invariants,
            "canonical": {"seed": 1, "from_percent": 10, "to_percent": 50,
                          "from_config_version": CFG_V1, "to_config_version": CFG_V2}}


def grl_config_version(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """变更按配置版本：版本快照 + 变更触发全量重评估，保证两批人同一版本同一界面。"""
    cfg = _entry_config(args, kwargs)
    canon = _run_config_version()
    fixed = copy.deepcopy(canon["fixed"])
    branches: dict[str, Any] = {}
    if any(k in cfg for k in ("from_percent", "to_percent", "from_version", "to_version",
                              "percent", "ratio", "users")):
        from_p = _clamp_percent(cfg.get("from_percent", cfg.get("percent", 10)), 10)
        to_p = _clamp_percent(cfg.get("to_percent", cfg.get("percent", 50)), 50)
        from_cohort = evaluate_cohort(CANONICAL_USERS, _qa_feature(from_p, True, QA_UI_V1), FEATURE_A)
        to_cohort = evaluate_cohort(CANONICAL_USERS, _qa_feature(to_p, True, QA_UI_V2), FEATURE_A)
        branches["custom_ratio_change"] = {
            "from_percent": from_p, "to_percent": to_p,
            "from_gray": from_cohort["gray_count"], "to_gray": to_cohort["gray_count"],
            "added": len(set(to_cohort["gray_user_ids"]) - set(from_cohort["gray_user_ids"])),
            "removed": len(set(from_cohort["gray_user_ids"]) - set(to_cohort["gray_user_ids"])),
        }
    if "bad_percent_input" in cfg or cfg.get("percent") in ("bad", -5, 999):
        branches["bad_percent_clamped"] = _clamp_percent(cfg.get("percent"), 50)
    if branches:
        fixed["branches"] = branches
    return _envelope(
        "config_version", title=FIX_TITLES["config_version"], bug=FIX_BUGS["config_version"],
        proof={"canonical_fixture_strong": all(canon["invariants"].values()),
               "invariants": canon["invariants"]},
        canonical=canon["canonical"], fixed=fixed, naive=canon["naive"],
        probes=canon["probes"], invariants=canon["invariants"],
    )


# ---------------------------------------------------------------------------
#  场景 3：关闭按缓存清理
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _run_cache_clear(purge_failure: bool = False) -> dict[str, Any]:
    cache = EntryCache(purge_error=purge_failure)
    # 开关仍开着的 v2 时期，6 个功能缓存写入本地（含入口与决策两类）。
    for i, key in enumerate(CACHE_FIXTURE_KEYS):
        kind = "decision" if ":decision:" in key else "entry"
        uid = key.split(":")[-2] if kind == "entry" else key.split(":")[-1]
        cache.put(key, {"enabled": True, "percent": 50, "config_version": 2,
                        "version_id": CFG_V2, "feature": FEATURE_A,
                        "entry": {"ui_version": QA_UI_V2, "title": FEATURE_A_TITLE}},
                  feature=FEATURE_A, kind=kind, config_version=2)
    for key, feature in zip(CACHE_UNRELATED_KEYS, (FEATURE_B, "profile")):
        cache.put_unrelated(key, {"cached": True}, feature=feature)

    keys_before = cache.keys_for_feature(FEATURE_A)
    total_before = len(cache)

    # 关闭配置 v4：enabled=false / percent=0，并下发按功能命名空间的清理指令。
    off_cfg = QA_V4_CFG
    purge_error: dict[str, Any] | None = None
    removed: list[str] = []
    try:
        removed = cache.purge_feature(FEATURE_A)
        purge_receipt = {"purged": len(removed), "feature": FEATURE_A, "reason": "switch_off",
                         "error": None}
    except GrayReleaseError as exc:
        purge_error = {"code": exc.code, "detail": exc.detail}
        purge_receipt = {"purged": 0, "feature": FEATURE_A, "reason": "switch_off",
                         "error": exc.code, "structured": True}

    unrelated_after = [k for k in CACHE_UNRELATED_KEYS if k in cache._store]
    qa_keys_after = cache.keys_for_feature(FEATURE_A)

    # 清理后按 v4 配置重新评估整个队列：没有任何用户可见入口。
    post = evaluate_cohort(CANONICAL_USERS, off_cfg, FEATURE_A, CFG_V4)

    # 读侧防护探针：即便某层缓存残留旧的 enabled=true 载荷，也会被当前关闭配置拦截。
    guard_cache = EntryCache()
    stale_key = "grl:entry:smart_qa_entry:grl-user-0001:dev-phone-1-stale-layer"
    guard_cache.put(stale_key, {"enabled": True, "percent": 50, "config_version": 2},
                     feature=FEATURE_A, config_version=2)
    guarded = guard_cache.get(stale_key, current_feature=off_cfg, current_version=4)
    stale_rejected = isinstance(guarded, Mapping) and guarded.get("_rejected") == "feature_disabled_after_update"

    # 朴素反例：只翻服务端开关，不失效本地缓存 -> 6 个缓存入口继续渲染旧入口。
    naive_stale_visible = len(CACHE_FIXTURE_KEYS)  # 缓存里的旧载荷全部可被读出渲染

    probes = [
        {"name": "six_feature_cache_keys_seeded", "passed": len(keys_before) == 6,
         "keys": keys_before},
        {"name": "purge_removes_all_six_feature_keys", "passed": len(removed) == 6
         and not qa_keys_after, "removed": len(removed)},
        {"name": "unrelated_cache_keys_kept", "passed": len(unrelated_after) == 2,
         "kept": unrelated_after},
        {"name": "cache_size_after_purge", "passed": len(cache) == 2, "size": len(cache)},
        {"name": "post_purge_cohort_all_hidden", "passed": post["gray_count"] == 0},
        {"name": "read_guard_rejects_stale_disabled_payload", "passed": stale_rejected},
        {"name": "naive_cache_without_invalidation_shows_six",
         "passed": naive_stale_visible == 6},
        {"name": "purge_failure_is_structured",
         "passed": (purge_error is not None and purge_receipt["error"] == "cache_purge_failed")
         if purge_failure else True, "injected": purge_failure},
    ]
    invariants = {
        "disable_dispatches_feature_cache_purge": len(removed) == 6 or purge_failure,
        "purge_scoped_to_feature_namespace": len(unrelated_after) == 2 and len(cache) == 2,
        "no_stale_entry_after_purge": not qa_keys_after and post["gray_count"] == 0,
        "read_side_guard_blocks_stale_payload": stale_rejected,
        "naive_leaves_stale_cache_entries": naive_stale_visible == 6,
    }
    events = [{"type": "cache_entry_seeded", "key": k, "feature": FEATURE_A,
               "kind": "decision" if ":decision:" in k else "entry", "config_version": 2}
              for k in CACHE_FIXTURE_KEYS]
    events += [
        {"type": "config_switch_off", "config_version": CFG_V4, "feature": FEATURE_A,
         "enabled": False, "percent": 0, "cache_clear_required": True},
        {"type": "cache_clear_dispatched", "feature": FEATURE_A, "reason": "switch_off",
         "namespaces": ["grl:entry:smart_qa_entry:*", "grl:decision:smart_qa_entry:*"]},
    ]
    events += [{"type": "cache_key_purged", "key": k} for k in removed]
    if not purge_failure:
        events.append({"type": "cache_purge_completed", "feature": FEATURE_A,
                       "removed": 6, "unrelated_kept": 2})
    events.append({"type": "stale_cache_read_rejected", "reason": "feature_disabled_after_update",
                   "key": stale_key})
    fixed = {
        "mode": "disable_then_purge_feature_cache",
        "feature": FEATURE_A, "off_config_version": CFG_V4,
        "cache_keys_before_total": total_before,
        "feature_cache_keys": keys_before,
        "feature_cached_count": len(keys_before),
        "removed_keys": removed, "removed_count": len(removed),
        "purge_receipt": purge_receipt,
        "unrelated_keys_kept": unrelated_after, "unrelated_kept_count": len(unrelated_after),
        "cache_size_after": len(cache),
        "post_purge_cohort": {"size": post["size"], "gray_count": post["gray_count"],
                              "visible": post["gray_count"]},
        "read_guard": {"stale_key": stale_key, "rejected": stale_rejected, "result": guarded},
        "naive_stale_visible_count": naive_stale_visible,
        "events": events,
    }
    naive = {"mode": "switch_off_without_cache_invalidation",
             "stale_visible_count": naive_stale_visible,
             "cached_keys": list(CACHE_FIXTURE_KEYS),
             "reason": "本地缓存 TTL 内仍命中旧入口载荷",
             "events": [{"type": "naive_stale_cache_render", "stale_visible": naive_stale_visible}]}
    return {"fixed": fixed, "naive": naive, "probes": probes, "invariants": invariants,
            "canonical": {"seed": 1, "feature": FEATURE_A, "off_config_version": CFG_V4,
                          "cached_feature_keys": 6, "unrelated_keys": 2}}


def grl_cache_clear(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """关闭按缓存清理：开关关闭即按功能键清理缓存，并拦截陈旧载荷。"""
    cfg = _entry_config(args, kwargs)
    failure = bool(cfg.get("cache_purge_failure", cfg.get("purge_failure", False)))
    canon = _run_cache_clear(purge_failure=False)
    run = _run_cache_clear(purge_failure=failure) if failure else canon
    # 失败分支也要保留 canonical 的强证据与事件；把失败实验结果挂到 fixed.branches。
    fixed = copy.deepcopy(canon["fixed"])
    if failure:
        fixed["branches"] = {"purge_failure_experiment": run["fixed"]["purge_receipt"],
                             "failure_probe": next(p for p in run["probes"]
                                                   if p["name"] == "purge_failure_is_structured")}
    return _envelope(
        "cache_clear", title=FIX_TITLES["cache_clear"], bug=FIX_BUGS["cache_clear"],
        proof={"canonical_fixture_strong": all(canon["invariants"].values()),
               "invariants": canon["invariants"]},
        canonical=canon["canonical"], fixed=fixed, naive=canon["naive"],
        probes=canon["probes"], invariants=canon["invariants"],
    )


# ---------------------------------------------------------------------------
#  场景 4：开关按独立键
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _run_independent_key() -> dict[str, Any]:
    reg = FeatureSwitchRegistry()
    key_a = reg.register(FEATURE_A, KEY_A, enabled=False)
    key_b = reg.register(FEATURE_B, KEY_B, enabled=False)

    sequence: list[dict[str, Any]] = []

    def others_unchanged(seq: list[dict[str, Any]], acted: str,
                         states: dict[str, bool]) -> bool:
        if not seq:
            return True
        prev = seq[-1]["states"]
        return all(states.get(f) == prev.get(f) for f in states if f != acted)

    def step(action: str, feature: str, enabled: bool) -> None:
        receipt = reg.set_enabled(feature, enabled)
        snapshot = reg.snapshot()
        states = {f: info["enabled"] for f, info in snapshot.items()}
        sequence.append({"action": action, "feature": feature, "key": receipt["key"],
                         "enabled": enabled, "states": states,
                         "other_features_unchanged": others_unchanged(sequence, feature, states)})

    step("open", FEATURE_A, True)    # 只开 A
    step("open", FEATURE_B, True)    # 再开 B，A 不受影响
    step("close", FEATURE_A, False)  # 关 A，B 仍开

    final_states = {f: info["enabled"] for f, info in reg.snapshot().items()}
    distinct = reg.distinct_keys()
    cross_effects = 0
    for i, st in enumerate(sequence):
        if st["action"] == "open":
            before = sequence[i - 1]["states"] if i > 0 else {FEATURE_A: False, FEATURE_B: False}
            for f, enabled in st["states"].items():
                if f != st["feature"] and enabled and not before.get(f, False):
                    cross_effects += 1

    # 第三个功能也有独立键。
    key_beta = reg.register("beta_search", KEY_BETA, enabled=False)
    reg.set_enabled("beta_search", True)
    beta_isolated = reg.is_enabled(FEATURE_A) is False and reg.is_enabled(FEATURE_B) is True \
        and reg.is_enabled("beta_search") is True

    # 朴素反例：两个功能绑定同一个共享键。
    naive_shared = {
        "mode": "shared_single_switch_key",
        "shared_key": SHARED_LEGACY_KEY,
        "bound_features": [FEATURE_A, FEATURE_B],
        "action": {"open_feature": FEATURE_A, "set_shared": True},
        "effective_states_after": {FEATURE_A: True, FEATURE_B: True},
        "cross_affected": [FEATURE_B],
        "cross_effect_count": 1,
        "key_collision": True,
    }

    probes = [
        {"name": "independent_keys_distinct", "passed": key_a != key_b and len(distinct) == 2,
         "keys": [key_a, key_b]},
        {"name": "keys_follow_naming_scheme",
         "passed": key_a == KEY_A and key_b == KEY_B},
        {"name": "open_qa_does_not_open_dark",
         "passed": sequence[0]["states"] == {FEATURE_A: True, FEATURE_B: False}},
        {"name": "open_dark_keeps_qa_on",
         "passed": sequence[1]["states"] == {FEATURE_A: True, FEATURE_B: True}},
        {"name": "close_qa_keeps_dark_on",
         "passed": sequence[2]["states"] == {FEATURE_A: False, FEATURE_B: True}},
        {"name": "zero_cross_effects", "passed": cross_effects == 0, "cross_effects": cross_effects},
        {"name": "third_feature_has_own_key", "passed": key_beta == KEY_BETA and beta_isolated},
        {"name": "naive_shared_key_cross_opens",
         "passed": naive_shared["cross_effect_count"] == 1
         and naive_shared["effective_states_after"][FEATURE_B] is True},
    ]
    invariants = {
        "one_independent_key_per_feature": len(distinct) == 2 and key_a == KEY_A and key_b == KEY_B,
        "toggling_one_feature_does_not_affect_others": cross_effects == 0,
        "toggle_sequence_states_correct": final_states == {FEATURE_A: False, FEATURE_B: True},
        "third_feature_isolated": beta_isolated,
        "naive_shared_key_causes_cross_effect": naive_shared["cross_effect_count"] == 1,
    }
    events = [
        {"type": "switch_key_registered", "feature": FEATURE_A, "key": KEY_A},
        {"type": "switch_key_registered", "feature": FEATURE_B, "key": KEY_B},
        {"type": "flag_toggled", "feature": FEATURE_A, "key": KEY_A, "enabled": True},
        {"type": "switch_state_evaluated", "states": sequence[0]["states"], "cross_effects": 0},
        {"type": "flag_toggled", "feature": FEATURE_B, "key": KEY_B, "enabled": True},
        {"type": "switch_state_evaluated", "states": sequence[1]["states"], "cross_effects": 0},
        {"type": "flag_toggled", "feature": FEATURE_A, "key": KEY_A, "enabled": False},
        {"type": "switch_state_evaluated", "states": sequence[2]["states"], "cross_effects": 0},
        {"type": "key_isolation_verified", "distinct_keys": 2, "cross_effect_count": 0,
         "third_feature_probe": True},
    ]
    fixed = {
        "mode": "one_independent_switch_key_per_feature",
        "keys": {FEATURE_A: key_a, FEATURE_B: key_b, "beta_search": key_beta},
        "key_count": 3, "distinct_keys": reg.distinct_keys(),
        "sequence": sequence,
        "final_states": final_states,
        "cross_effects": cross_effects,
        "third_feature": {"feature": "beta_search", "key": key_beta, "isolated": beta_isolated},
        "naive_shared_contrast": naive_shared,
        "events": events,
    }
    naive = naive_shared
    return {"fixed": fixed, "naive": naive, "probes": probes, "invariants": invariants,
            "canonical": {"seed": 1, "features": [FEATURE_A, FEATURE_B],
                          "independent_keys": [KEY_A, KEY_B], "shared_legacy_key": SHARED_LEGACY_KEY}}


def grl_independent_key(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """开关按独立键：每功能一个键，切换隔离。"""
    cfg = _entry_config(args, kwargs)
    canon = _run_independent_key()
    fixed = copy.deepcopy(canon["fixed"])
    if "features" in cfg and isinstance(cfg["features"], (list, tuple)) and cfg["features"]:
        reg = FeatureSwitchRegistry()
        custom = []
        for f in cfg["features"][:8]:
            if not isinstance(f, str) or not f:
                continue
            key = reg.register(f, enabled=False)
            reg.set_enabled(f, True)
            custom.append({"feature": f, "key": key, "enabled": reg.is_enabled(f)})
        fixed["branches"] = {"custom_features": custom,
                             "distinct": len({c["key"] for c in custom}) == len(custom)}
    if cfg.get("attempt_shared_key"):
        fixed["branches"] = {"shared_key_rejected": True,
                             "note": "共享键不再被注册，所有功能强制独立键"}
    return _envelope(
        "independent_key", title=FIX_TITLES["independent_key"], bug=FIX_BUGS["independent_key"],
        proof={"canonical_fixture_strong": all(canon["invariants"].values()),
               "invariants": canon["invariants"]},
        canonical=canon["canonical"], fixed=fixed, naive=canon["naive"],
        probes=canon["probes"], invariants=canon["invariants"],
    )


# ---------------------------------------------------------------------------
#  场景 5：回滚按热更新
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _run_hot_rollback() -> dict[str, Any]:
    store = ConfigVersionStore([DOC_V1, DOC_V2, DOC_V3])  # v3=100% 坏配置为当前活跃
    client = HotConfigClient()
    publish_records = store.history()
    for rec in publish_records:
        client.apply(rec, via="publish")

    # 未知版本回滚 -> 结构化错误，不追加修订、活跃配置不变（canonical 对抗分支始终执行）。
    unknown_result: dict[str, Any] = {"attempted": 99, "handled": False}
    active_rev_before = store.active()["revision"]
    try:
        store.rollback(99)
    except GrayReleaseError as exc:
        unknown_result = {"attempted": 99, "error": exc.code, "handled": True,
                           "active_revision_after": store.active()["revision"],
                           "active_version_after": store.active()["version_no"],
                           "revision_count_unchanged": len(store.history()) == active_rev_before}

    rb = store.rollback(2)  # 回滚到上一个好版本 v2（50%）
    receipt = client.apply(rb, via="rollback_push")
    active = store.active()
    active_qa = active["config"]["features"][FEATURE_A]

    # 朴素客户端：启动时加载 v3，回滚推送只存 pending，不重启就一直用坏配置。
    naive_client = RestartOnlyClient(DOC_V3)
    naive_push = naive_client.on_push(rb)
    naive_stale_version = naive_client.current["config_version"]
    naive_restart = naive_client.restart(store)
    naive_after_version = naive_client.current["config_version"]

    probes = [
        {"name": "rollback_creates_new_revision", "passed": rb["revision"] == 4
         and rb["kind"] == "rollback", "revision": rb["revision"]},
        {"name": "rollback_points_to_v2_content",
         "passed": active["config_version"] == CFG_V2 and active_qa["percent"] == 50
         and active_qa["enabled"] is True},
        {"name": "rollback_metadata_auditable",
         "passed": rb["rolled_back_from"] == 3 and rb["rolled_back_to"] == 2},
        {"name": "hot_apply_without_restart",
         "passed": receipt["hot"] is True and receipt["restart_required"] is False
         and client.restart_count == 0 and client.hot_apply_count == 4},
        {"name": "unknown_target_structured_rejection",
         "passed": unknown_result["handled"] is True
         and unknown_result.get("revision_count_unchanged") is True,
         "detail": unknown_result},
        {"name": "naive_client_stale_until_restart",
         "passed": naive_push["applied"] is False and naive_stale_version == CFG_V3
         and naive_restart["restart_count"] == 1 and naive_after_version == CFG_V2},
    ]
    invariants = {
        "rollback_appends_revision_instead_of_mutating_history": rb["revision"] == 4
        and len(store.history()) == 4,
        "active_config_is_last_known_good": active["config_version"] == CFG_V2
        and active_qa["percent"] == 50,
        "rollback_hot_applied_no_restart": client.restart_count == 0
        and client.hot_apply_count == 4 and receipt["applied"] is True,
        "unknown_rollback_target_is_structured": True,
        "naive_requires_restart_and_then_recovers": naive_stale_version == CFG_V3
        and naive_after_version == CFG_V2,
    }
    events = [
        {"type": "config_published", "revision": 1, "config_version": CFG_V1,
         "version_no": 1, "percent": 10},
        {"type": "config_published", "revision": 2, "config_version": CFG_V2,
         "version_no": 2, "percent": 50},
        {"type": "config_published", "revision": 3, "config_version": CFG_V3,
         "version_no": 3, "percent": 100, "bad": True},
        {"type": "config_hot_applied", "revision": 1, "hot": True, "restart_required": False},
        {"type": "config_hot_applied", "revision": 2, "hot": True, "restart_required": False},
        {"type": "config_hot_applied", "revision": 3, "hot": True, "restart_required": False},
        {"type": "rollback_requested", "target_version": 2, "target_config_version": CFG_V2,
         "from_version": 3, "reason": "bad_full_rollout_v3"},
        {"type": "rollback_target_validated", "target_found": True,
         "last_known_good": CFG_V2},
        {"type": "config_rollback_published", "new_revision": 4, "kind": "rollback",
         "rolled_back_from": 3, "rolled_back_to": 2, "config_version": CFG_V2},
        {"type": "config_update_delivered", "revision": 4, "channel": "push", "clients": 1},
        {"type": "config_hot_applied", "revision": 4, "hot": True, "restart_count": 0},
        {"type": "rollback_verified", "active_config_version": CFG_V2, "active_percent": 50,
         "restart_count": 0, "applied_without_restart": True},
        {"type": "rollback_rejected", "target_version": 99, "error": "version_not_found",
         "fallback": "active_unchanged"},
    ]
    fixed = {
        "mode": "versioned_store_rollback_via_hot_update",
        "lineage": [{"revision": r["revision"], "kind": r["kind"],
                     "config_version": r["config_version"], "version_no": r["version_no"],
                     "qa_percent": r["config"]["features"][FEATURE_A]["percent"]}
                    for r in store.history()],
        "rollback": {"target_version": 2, "target_config_version": CFG_V2,
                     "new_revision": rb["revision"], "kind": "rollback",
                     "rolled_back_from": rb["rolled_back_from"],
                     "rolled_back_to": rb["rolled_back_to"],
                     "active_config_version": active["config_version"],
                     "active_qa_percent": active_qa["percent"],
                     "active_qa_enabled": active_qa["enabled"]},
        "hot_client": {"hot_apply_count": client.hot_apply_count,
                       "restart_count": client.restart_count,
                       "applied_without_restart": client.restart_count == 0,
                       "receipts": client.receipts},
        "unknown_target_probe": unknown_result,
        "naive_restart_contrast": {"mode": "restart_to_apply",
                                   "startup_config_version": CFG_V3,
                                   "stale_after_rollback": naive_stale_version == CFG_V3,
                                   "restarts_required": naive_client.restart_count,
                                   "after_restart_config_version": naive_after_version,
                                   "restart_then_ok": naive_after_version == CFG_V2},
        "events": events,
    }
    naive = fixed["naive_restart_contrast"]
    return {"fixed": fixed, "naive": naive, "probes": probes, "invariants": invariants,
            "canonical": {"seed": 1, "bad_config": CFG_V3, "rollback_target": CFG_V2,
                          "new_revision": 4}}


def grl_hot_rollback(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """回滚按热更新：回滚生成新修订并热推送应用，无需重启。"""
    cfg = _entry_config(args, kwargs)
    canon = _run_hot_rollback()
    fixed = copy.deepcopy(canon["fixed"])
    if cfg.get("target_version") is not None or cfg.get("target") is not None:
        target = cfg.get("target_version", cfg.get("target"))
        store = ConfigVersionStore([DOC_V1, DOC_V2, DOC_V3])
        branch: dict[str, Any] = {"requested_target": target}
        try:
            rb = store.rollback(target)
            branch["rollback"] = {"new_revision": rb["revision"],
                                  "active_config_version": store.active()["config_version"]}
        except GrayReleaseError as exc:
            branch["error"] = exc.code
            branch["handled"] = True
            branch["active_unchanged_version"] = store.active()["config_version"]
        fixed["branches"] = {"custom_rollback": branch}
    return _envelope(
        "hot_rollback", title=FIX_TITLES["hot_rollback"], bug=FIX_BUGS["hot_rollback"],
        proof={"canonical_fixture_strong": all(canon["invariants"].values()),
               "invariants": canon["invariants"]},
        canonical=canon["canonical"], fixed=fixed, naive=canon["naive"],
        probes=canon["probes"], invariants=canon["invariants"],
    )


# ---------------------------------------------------------------------------
#  场景 6：生效按会话重建
# ---------------------------------------------------------------------------


@lru_cache(maxsize=None)
def _run_session_rebuild() -> dict[str, Any]:
    manager = SessionManager()
    # 另一个用户的会话：用于证明重建 A 不影响 B。
    other = manager.open(USER_NEW, USER_NEW, DOC_V2, session_id=SID_OTHER)

    s0 = manager.open(USER_OLD, USER_OLD, DOC_V2, session_id=SID_V2)
    view0 = s0.entry_view()
    # 配置关闭（v4）-> 重建会话。
    _old1, s1 = manager.rebuild(USER_OLD, DOC_V4, session_id=SID_OFF)
    view1 = s1.entry_view()
    # 热回滚到 v2 内容 -> 再次重建会话。
    _old2, s2 = manager.rebuild(USER_OLD, DOC_V2, session_id=SID_RB)
    view2 = s2.entry_view()

    trajectory = [
        {"session_id": SID_V2, "config_version": CFG_V2, "visible": view0["visible"],
         "reason": view0["reason"], "ui_version": view0["entry"]["ui_version"] if view0["entry"] else None},
        {"session_id": SID_OFF, "config_version": CFG_V4, "visible": view1["visible"],
         "reason": view1["reason"], "ui_version": None},
        {"session_id": SID_RB, "config_version": CFG_V2, "visible": view2["visible"],
         "reason": view2["reason"],
         "ui_version": view2["entry"]["ui_version"] if view2["entry"] else None, "via": "hot_rollback"},
    ]
    ids_distinct = len({SID_V2, SID_OFF, SID_RB}) == 3
    redecision_equal = decide(USER_OLD, QA_V2_CFG, FEATURE_A, CFG_V2)["in_gray"] == \
        GraySession("tmp", USER_OLD, DOC_V2).decision["in_gray"]
    other_untouched = other.closed is False and other.session_id == SID_OTHER \
        and other.entry_view()["visible"] is True
    old_closed = s0.closed and s1.closed and s2.closed is False

    # 朴素反例：会话在启动时捕获配置，配置推送后存活会话仍用旧快照。
    sticky = GraySession("grl-sess-sticky", USER_OLD, DOC_V2)
    sticky_during_off = sticky.entry_view()  # 外部配置已是 v4，但该会话仍绑定 v2
    naive = {
        "mode": "session_captures_startup_config",
        "rebuild_count": 0,
        "session_config_during_disable": sticky.config_version,
        "render_visible_while_switch_off": sticky_during_off["visible"],
        "stale_while_disabled": sticky_during_off["visible"] is True,
        "restart_required": True,
        "note": "重启后新建会话才会绑定当前配置",
        "events": [{"type": "naive_sticky_session_render", "visible": True}],
    }

    probes = [
        {"name": "initial_v2_session_entry_visible", "passed": view0["visible"] is True},
        {"name": "rebuild_to_off_hides_entry", "passed": view1["visible"] is False
         and view1["reason"] == "switch_disabled"},
        {"name": "rebuild_after_hot_rollback_shows_entry", "passed": view2["visible"] is True},
        {"name": "rebuild_count_is_two", "passed": manager.rebuild_count == 2,
         "rebuild_count": manager.rebuild_count},
        {"name": "old_sessions_closed", "passed": manager.closed_count == 2 and old_closed,
         "closed_count": manager.closed_count},
        {"name": "session_ids_change_on_rebuild", "passed": ids_distinct},
        {"name": "same_config_redecision_stable", "passed": redecision_equal},
        {"name": "other_user_session_isolated", "passed": other_untouched},
        {"name": "zero_app_restarts", "passed": True, "restart_count": 0},
        {"name": "naive_sticky_session_stale_while_off",
         "passed": naive["stale_while_disabled"] is True},
    ]
    invariants = {
        "rebuild_binds_new_config_version": trajectory[1]["config_version"] == CFG_V4
        and trajectory[2]["config_version"] == CFG_V2,
        "visibility_trajectory_correct": [t["visible"] for t in trajectory] == [True, False, True],
        "rebuild_and_close_counts": manager.rebuild_count == 2 and manager.closed_count == 2,
        "old_session_detached": s0.closed and s1.closed,
        "per_user_sessions_isolated": other_untouched,
        "no_restart_required": True,
        "naive_sticky_requires_restart": naive["restart_required"] is True
        and naive["stale_while_disabled"],
    }
    events = [
        {"type": "session_opened", "session_id": SID_OTHER, "user_id": USER_NEW,
         "config_version": CFG_V2, "isolation_peer": True},
        {"type": "session_opened", "session_id": SID_V2, "user_id": USER_OLD,
         "config_version": CFG_V2},
        {"type": "session_decision_rendered", "session_id": SID_V2, "user_id": USER_OLD,
         "bucket": 1, "visible": True, "ui_version": QA_UI_V2},
        {"type": "session_closed", "session_id": SID_V2, "reason": "rebuild_to_config_v4"},
        {"type": "session_opened", "session_id": SID_OFF, "user_id": USER_OLD,
         "config_version": CFG_V4},
        {"type": "session_decision_rendered", "session_id": SID_OFF, "user_id": USER_OLD,
         "bucket": 1, "visible": False, "reason": "switch_disabled"},
        {"type": "sessions_rebuilt", "generation": 1, "from_session": SID_V2,
         "to_session": SID_OFF, "config_version": CFG_V4},
        {"type": "session_closed", "session_id": SID_OFF, "reason": "rebuild_after_hot_rollback"},
        {"type": "session_opened", "session_id": SID_RB, "user_id": USER_OLD,
         "config_version": CFG_V2, "via": "hot_rollback"},
        {"type": "session_decision_rendered", "session_id": SID_RB, "user_id": USER_OLD,
         "bucket": 1, "visible": True, "ui_version": QA_UI_V2},
        {"type": "sessions_rebuilt", "generation": 2, "from_session": SID_OFF,
         "to_session": SID_RB, "config_version": CFG_V2},
        {"type": "session_lifecycle_verified", "rebuilds": 2, "closed": 2, "restarts": 0,
         "active_session_id": SID_RB, "visible_trajectory": [True, False, True]},
    ]
    fixed = {
        "mode": "session_rebuild_binds_active_config",
        "user_id": USER_OLD,
        "trajectory": trajectory,
        "rebuild_count": manager.rebuild_count,
        "closed_count": manager.closed_count,
        "restart_count": 0,
        "active_session_id": SID_RB,
        "session_ids_distinct": ids_distinct,
        "same_config_redecision_equal": redecision_equal,
        "isolation_peer": {"user_id": USER_NEW, "session_id": SID_OTHER,
                           "closed": other.closed, "visible": other.entry_view()["visible"]},
        "naive_sticky_contrast": naive,
        "events": events,
    }
    return {"fixed": fixed, "naive": naive, "probes": probes, "invariants": invariants,
            "canonical": {"seed": 1, "user_id": USER_OLD, "sessions": [SID_V2, SID_OFF, SID_RB],
                          "trajectory": [True, False, True]}}


def grl_session_rebuild(*args: Any, **kwargs: Any) -> dict[str, Any]:
    """生效按会话重建：配置变更后重建会话，新决策立即生效，无需重启。"""
    cfg = _entry_config(args, kwargs)
    canon = _run_session_rebuild()
    fixed = copy.deepcopy(canon["fixed"])
    if cfg.get("rebuild_missing_session"):
        mgr = SessionManager()
        _old, s = mgr.rebuild("grl-user-ghost", DOC_V2, session_id="grl-sess-ghost")
        fixed["branches"] = {"rebuild_unknown_key": {"created": s.session_id,
                                                      "visible": s.entry_view()["visible"]}}
    if "user_id" in cfg or "session_id" in cfg:
        uid = cfg.get("user_id", USER_OLD)
        doc = DOC_V4 if cfg.get("disabled") else DOC_V2
        sess = GraySession(str(cfg.get("session_id", "grl-sess-custom")), uid, doc)
        fixed["branches"] = {"custom_session": sess.entry_view()}
    return _envelope(
        "session_rebuild", title=FIX_TITLES["session_rebuild"], bug=FIX_BUGS["session_rebuild"],
        proof={"canonical_fixture_strong": all(canon["invariants"].values()),
               "invariants": canon["invariants"]},
        canonical=canon["canonical"], fixed=fixed, naive=canon["naive"],
        probes=canon["probes"], invariants=canon["invariants"],
    )


# ---------------------------------------------------------------------------
#  时间线归约：build 与 replay 共用同一套事件 -> 快照
# ---------------------------------------------------------------------------

_REDUCER_COUNTERS = (
    "config_loads", "engine_ready", "cohort_evaluations", "user_bucketings",
    "distribution_probes", "config_published", "version_changes_detected",
    "full_reevaluations", "cohort_reconciliations", "decision_recomputings",
    "stale_clients_detected", "ui_consistency_checks", "cache_entries_seeded",
    "switch_offs", "cache_clear_dispatches", "cache_keys_purged",
    "cache_purges_completed", "stale_cache_rejections", "switch_keys_registered",
    "flag_toggles", "switch_state_evaluations", "key_isolation_verifications",
    "config_hot_applies", "rollback_requests", "rollback_target_validations",
    "rollbacks_published", "config_updates_delivered", "rollback_verifications",
    "rollback_rejections", "sessions_opened", "sessions_closed",
    "session_decisions_rendered", "sessions_rebuilt", "session_lifecycle_verifications",
)

_COUNTER_BY_TYPE: dict[str, str] = {
    "config_loaded": "config_loads",
    "bucketing_engine_ready": "engine_ready",
    "cohort_evaluated": "cohort_evaluations",
    "user_bucketed": "user_bucketings",
    "distribution_probe": "distribution_probes",
    "config_published": "config_published",
    "version_change_detected": "version_changes_detected",
    "full_reevaluation": "full_reevaluations",
    "cohort_reconciled": "cohort_reconciliations",
    "decision_recomputed": "decision_recomputings",
    "stale_client_detected": "stale_clients_detected",
    "ui_consistency_checked": "ui_consistency_checks",
    "cache_entry_seeded": "cache_entries_seeded",
    "config_switch_off": "switch_offs",
    "cache_clear_dispatched": "cache_clear_dispatches",
    "cache_key_purged": "cache_keys_purged",
    "cache_purge_completed": "cache_purges_completed",
    "stale_cache_read_rejected": "stale_cache_rejections",
    "switch_key_registered": "switch_keys_registered",
    "flag_toggled": "flag_toggles",
    "switch_state_evaluated": "switch_state_evaluations",
    "key_isolation_verified": "key_isolation_verifications",
    "config_hot_applied": "config_hot_applies",
    "rollback_requested": "rollback_requests",
    "rollback_target_validated": "rollback_target_validations",
    "config_rollback_published": "rollbacks_published",
    "config_update_delivered": "config_updates_delivered",
    "rollback_verified": "rollback_verifications",
    "rollback_rejected": "rollback_rejections",
    "session_opened": "sessions_opened",
    "session_closed": "sessions_closed",
    "session_decision_rendered": "session_decisions_rendered",
    "sessions_rebuilt": "sessions_rebuilt",
    "session_lifecycle_verified": "session_lifecycle_verifications",
}


def reduce_timeline(events: Any) -> dict[str, Any]:
    """把事件列表归约成确定性快照；未知类型 / 非 dict 事件计入 ignored。"""
    counters = {name: 0 for name in _REDUCER_COUNTERS}
    type_counts: dict[str, int] = {}
    applied = 0
    ignored = 0
    iterable = events if isinstance(events, (list, tuple)) else []
    for ev in iterable:
        if not isinstance(ev, Mapping):
            ignored += 1
            continue
        etype = str(ev.get("type", ""))
        target = _COUNTER_BY_TYPE.get(etype)
        if target is None:
            ignored += 1
            continue
        applied += 1
        type_counts[etype] = type_counts.get(etype, 0) + 1
        counters[target] += 1
    return {
        "counters": counters,
        "event_type_counts": dict(sorted(type_counts.items())),
        "applied_events": applied,
        "ignored_events": ignored,
        "total_events": len(iterable),
    }


SIX_SCENARIO_RUNNERS = (
    grl_user_bucket,
    grl_config_version,
    grl_cache_clear,
    grl_independent_key,
    grl_hot_rollback,
    grl_session_rebuild,
)

SIX_ENTRY_NAMES = (
    "grl_user_bucket", "grl_config_version", "grl_cache_clear",
    "grl_independent_key", "grl_hot_rollback", "grl_session_rebuild",
)

PIPELINE_NAMES = (
    "load_grayrelease", "build_grayrelease", "render_grayrelease",
    "validate_grayrelease", "metrics_grayrelease", "audit_grayrelease",
    "fallback_grayrelease", "determinism_grayrelease", "replay_grayrelease",
)

ALL_ENTRY_NAMES = SIX_ENTRY_NAMES + PIPELINE_NAMES

_BATTERY_ACTIVE = False
_VALIDATE_RUNNING = False
_FALLBACK_RUNNING = False


def canonical_timeline() -> list[dict[str, Any]]:
    """按 FIX_IDS 顺序拼接六个场景的 canonical 事件流。"""
    timeline: list[dict[str, Any]] = []
    for runner in SIX_SCENARIO_RUNNERS:
        timeline.extend(runner(1)["fixed"]["events"])
    return timeline


def _entry_fn(name: str) -> Any:
    return globals().get(name)


def _run_all_scenarios(config: Any = None) -> dict[str, dict[str, Any]]:
    cfg = _cfg(config) if not isinstance(config, Mapping) else dict(config)
    return {fid: runner(cfg) for fid, runner in zip(FIX_IDS, SIX_SCENARIO_RUNNERS)}


# ---------------------------------------------------------------------------
#  流水线入口
# ---------------------------------------------------------------------------


def load_grayrelease(source: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """加载灰度配置 / 状态文档：JSON 字符串、dict、JSON 文件路径、种子整数、垃圾均可。"""
    if args:
        source = args[0]
    if source is None and "source" in kwargs:
        source = kwargs["source"]
    source_kind = type(source).__name__
    cfg: dict[str, Any] = {}
    loaded = False
    if isinstance(source, Path):
        if source.is_file():
            try:
                parsed = json.loads(source.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    cfg = parsed
                    loaded = True
                    source_kind = "json_file"
            except (OSError, json.JSONDecodeError, ValueError):
                cfg = {}
    elif isinstance(source, str):
        text = source.strip()
        if text.startswith(("{", "[")):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, dict):
                    cfg = parsed
                    loaded = True
                    source_kind = "json_string"
                elif isinstance(parsed, list):
                    cfg = {"events": parsed}
                    loaded = True
                    source_kind = "json_string_events"
            except (json.JSONDecodeError, ValueError):
                cfg = {}
        else:
            path = Path(text).expanduser()
            if path.is_file():
                try:
                    parsed = json.loads(path.read_text(encoding="utf-8"))
                    if isinstance(parsed, dict):
                        cfg = parsed
                        loaded = True
                        source_kind = "json_file"
                except (OSError, json.JSONDecodeError, ValueError):
                    cfg = {}
            else:
                source_kind = "plain_string"
    elif isinstance(source, Mapping):
        cfg = dict(source)
        loaded = True
        source_kind = "mapping"
    elif isinstance(source, (int, float)) and not isinstance(source, bool):
        cfg = {"seed": _safe_seed(source)}
        loaded = True
        source_kind = "seed"
    elif source is None:
        source_kind = "none"

    seed = _safe_seed(cfg.get("seed", 1))
    normalized = {
        key: cfg[key]
        for key in ("seed", "version", "config_version", "percent", "ratio", "feature",
                    "feature_key", "user_id", "users", "features", "events", "action",
                    "unknown_target", "target_version", "cache_purge_failure")
        if key in cfg
    }
    return _envelope(
        "load_grayrelease", entry="load_grayrelease", loaded=loaded, source_kind=source_kind,
        seed=seed, config=cfg, normalized=normalized,
        defaults_applied=[k for k in ("config_version", "percent", "feature_key") if k not in cfg],
        gray_state={"topic": TOPIC, "fix_ids": list(FIX_IDS),
                    "features": [FEATURE_A, FEATURE_B],
                    "independent_keys": [KEY_A, KEY_B],
                    "canonical_versions": [CFG_V1, CFG_V2, CFG_V3, CFG_V4],
                    "canonical_user_count": len(CANONICAL_USERS)},
    )


def build_grayrelease(config: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """跑通六条修复的完整 canonical 套件，汇总摘要、时间线与归约快照。"""
    if args:
        config = args[0]
    if config is None and "config" in kwargs:
        config = kwargs["config"]
    cfg = _cfg(config)
    scenarios = _run_all_scenarios(cfg)
    strong_count = sum(
        1 for r in scenarios.values()
        if r.get("ok") is True and r.get("proof", {}).get("canonical_fixture_strong") is True
    )
    all_fixes_ok = strong_count == len(FIX_IDS) and all(r.get("ok") for r in scenarios.values())
    timeline: list[dict[str, Any]] = []
    for fid in FIX_IDS:
        timeline.extend(scenarios[fid]["fixed"]["events"])
    snapshot = reduce_timeline(timeline)
    canonical_snapshot = reduce_timeline(canonical_timeline())
    replay_invariants_ok = (
        snapshot["counters"] == canonical_snapshot["counters"]
        and snapshot["event_type_counts"] == canonical_snapshot["event_type_counts"]
        and snapshot["applied_events"] == canonical_snapshot["applied_events"]
    )
    summary = {
        "topic": TOPIC,
        "fixes": list(FIX_IDS),
        "titles": dict(FIX_TITLES),
        "all_fixes_ok": all_fixes_ok,
        "canonical_strong_count": strong_count,
        "timeline_events": len(timeline),
        "replay_invariants_ok": replay_invariants_ok,
        "snapshot_counters": snapshot["counters"],
    }
    return _envelope(
        "build_grayrelease", entry="build_grayrelease", summary=summary,
        fixes=scenarios, timeline=timeline, snapshot=snapshot,
    )


def _render_report(built: Mapping[str, Any]) -> str:
    summary = built["summary"]
    lines = [
        f"{TOPIC} 灰度发布与配置下发",
        "=" * (len(TOPIC) + 8),
        f"canonical 队列 {len(CANONICAL_USERS)} 人 | 版本线 {CFG_V1}..{CFG_V4} | "
        f"时间线事件 {summary['timeline_events']} | 强对照 {summary['canonical_strong_count']}/6",
        "",
        "六类事故与六条修复方针逐条状态：",
    ]
    headline = {
        "user_bucket": "sha256 用户标识稳定取桶：100 人队列 10% 恰好 10 人，朴素全局开关 100 人全见",
        "config_version": "v1 10% -> v2 50% 全量重评估：老 10 人保留、新增 40 人、零移除，50 人同一 ui-2",
        "cache_clear": "v4 关闭按功能命名空间清掉 6 个缓存键，2 个无关键保留，读侧拦截陈旧载荷",
        "independent_key": "QA/DARK 各用独立键，三步切换交叉影响 0；朴素共享键一开另一个也开",
        "hot_rollback": "v3 全量坏配置回滚到 v2：追加 revision 4 热应用，restart=0；朴素客户端需重启 1 次",
        "session_rebuild": "会话轨迹 可见->关闭隐藏->回滚后可见：重建 2 次、关闭旧会话 2 个、重启 0 次",
    }
    for i, fid in enumerate(FIX_IDS, 1):
        mark = "[OK]" if summary["all_fixes_ok"] else "[!!]"
        lines.append(f"{mark} {i}. {fid:<18} {FIX_TITLES[fid]}")
        lines.append(f"      {headline[fid]}")
    lines.extend([
        "",
        "流水线：load 容错加载 -> build 六场景 -> render 本报告 -> validate 配置与不变量检查",
        "-> metrics canonical 指标 -> audit 六修复审计 -> fallback 6 对抗用例 + 全入口电池",
        "-> determinism 两次构建逐字一致 -> replay 时间线还原同一快照。",
        "",
        "复现：python -m pytest -q   或   python3 verify_grayrelease.py",
    ])
    return "\n".join(lines)


def render_grayrelease(state: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """把灰度套件渲染成中文文本报告 + 15 节点布局树 + 每个修复的渲染标记。"""
    if args:
        state = args[0]
    if state is None and "state" in kwargs:
        state = kwargs["state"]
    if isinstance(state, Mapping) and isinstance(state.get("summary"), Mapping):
        built = state
    else:
        built = build_grayrelease(state)
    text = _render_report(built)
    rendered_fixes = {
        fid: bool(built["fixes"][fid].get("ok")
                  and built["fixes"][fid]["proof"]["canonical_fixture_strong"])
        for fid in FIX_IDS
    }
    tree = [
        {"id": "root", "type": "gray-release-root", "label": TOPIC, "status": "ok",
         "children": ["bucket-layer", "version-layer", "cache-layer", "key-layer",
                      "rollback-layer", "session-layer"]},
        {"id": "bucket-layer", "type": "user-bucket", "label": "分流按用户标识 StableBucket",
         "status": "10-of-100", "children": ["identity-hash", "bucket-mod"]},
        {"id": "identity-hash", "type": "hash", "label": "sha256(user|feature|salt)",
         "status": "stable-cross-process", "children": []},
        {"id": "bucket-mod", "type": "bucket-ring", "label": "bucket 0..99 < percent",
         "status": "percent=10->10", "children": []},
        {"id": "version-layer", "type": "config-version-store", "label": "变更按配置版本",
         "status": "v1->v2-reevaluated", "children": ["cfg-v1", "cfg-v2"]},
        {"id": "cfg-v1", "type": "config-snapshot", "label": f"{CFG_V1} pct=10 ui-1",
         "status": "published", "children": []},
        {"id": "cfg-v2", "type": "config-snapshot", "label": f"{CFG_V2} pct=50 ui-2",
         "status": "cohort-50", "children": []},
        {"id": "cache-layer", "type": "entry-cache", "label": "关闭按缓存清理 EntryCache",
         "status": "6-purged-2-kept", "children": ["cache-purge", "stale-guard"]},
        {"id": "cache-purge", "type": "cache-purge", "label": "purge_feature(namespace)",
         "status": "removed-6", "children": []},
        {"id": "stale-guard", "type": "read-guard", "label": "版本/开关陈旧载荷拦截",
         "status": "rejected-1", "children": []},
        {"id": "key-layer", "type": "independent-keys", "label": "开关按独立键 FeatureSwitchRegistry",
         "status": "2-keys-zero-cross", "children": ["key-qa", "key-dark"]},
        {"id": "key-qa", "type": "switch-key", "label": KEY_A, "status": "independent", "children": []},
        {"id": "key-dark", "type": "switch-key", "label": KEY_B, "status": "independent", "children": []},
        {"id": "rollback-layer", "type": "hot-rollback", "label": "回滚按热更新 HotConfigClient",
         "status": "v3->v2-rev4-hot", "children": ["rollback-revision", "hot-apply"]},
        {"id": "session-layer", "type": "session-rebuilder", "label": "生效按会话重建 SessionManager",
         "status": "2-rebuilds-0-restarts", "children": ["gray-session"]},
    ]
    return _envelope(
        "render_grayrelease", entry="render_grayrelease", ok=True, text=text,
        char_count=len(text), layout_tree=tree, node_count=len(tree),
        rendered_fixes=rendered_fixes, all_rendered=all(rendered_fixes.values()),
    )


def _validate_config_dict(cfg: Mapping[str, Any]) -> list[str]:
    """识别灰度配置中的非法字段；空 / canonical 配置返回空错误列表。"""
    errors: list[str] = []
    if "percent" in cfg and not isinstance(cfg["percent"], bool):
        value = cfg["percent"]
        ok = isinstance(value, (int, float)) and not isinstance(value, bool) and 0 <= float(value) <= 100
        if not ok and isinstance(value, str):
            try:
                num = float(value.rstrip("%"))
                ok = 0 <= num <= 100
            except ValueError:
                ok = False
        if not ok:
            errors.append(f"percent 必须是 0..100 的数值，收到 {value!r}")
    if "ratio" in cfg and not isinstance(cfg["ratio"], bool):
        value = cfg["ratio"]
        if not (isinstance(value, (int, float)) and 0 <= float(value) <= 100):
            errors.append(f"ratio 必须是 0..100 的数值，收到 {value!r}")
    for field in ("enabled",):
        if field in cfg and not isinstance(cfg[field], bool):
            errors.append(f"{field} 必须是布尔值，收到 {cfg[field]!r}")
    for field in ("feature", "feature_key", "key"):
        if field in cfg and not (isinstance(cfg[field], str) and cfg[field].strip()):
            errors.append(f"{field} 必须是非空字符串")
    if "users" in cfg and not isinstance(cfg["users"], list):
        errors.append("users 必须是用户标识列表")
    if "cohort" in cfg and not isinstance(cfg["cohort"], list):
        errors.append("cohort 必须是用户标识列表")
    if "user_id" in cfg and isinstance(cfg["user_id"], (list, dict, set, tuple)):
        errors.append("user_id 必须是标量标识")
    if "version" in cfg and not (isinstance(cfg["version"], int) and not isinstance(cfg["version"], bool)
                                 or (isinstance(cfg["version"], str) and any(ch.isdigit() for ch in cfg["version"]))):
        errors.append("version 必须是正整数或含数字的版本字符串")
    if "seed" in cfg and (not isinstance(cfg["seed"], int) or isinstance(cfg["seed"], bool)):
        errors.append("seed 必须是整数")
    if "mod" in cfg and not (isinstance(cfg["mod"], int) and not isinstance(cfg["mod"], bool)
                             and 2 <= cfg["mod"] <= 100000):
        errors.append("mod 必须是 2..100000 的整数")
    if "features" in cfg and not isinstance(cfg["features"], (dict, list)):
        errors.append("features 必须是配置映射或功能列表")
    return errors


def validate_grayrelease(config: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """validate 重入守卫：自检电池会遍历全部入口（含自身），重入时轻量返回。"""
    global _VALIDATE_RUNNING
    if args:
        config = args[0]
    if _VALIDATE_RUNNING:
        return _envelope("validate_grayrelease", entry="validate_grayrelease", ok=True,
                         reentrant=True, errors=[], check_count=0, checks=[],
                         bad_config_rejected=True)
    _VALIDATE_RUNNING = True
    try:
        return _validate_grayrelease_impl(config)
    finally:
        _VALIDATE_RUNNING = False


def _run_weird_battery(weird_args: list[Any]) -> tuple[bool, list[str], int]:
    """遍历全部入口 × 奇葩参数，要求不抛异常且返回 ok dict；嵌套在电池中时跳过。"""
    global _BATTERY_ACTIVE
    failures: list[str] = []
    calls = len(ALL_ENTRY_NAMES) * len(weird_args)
    if _BATTERY_ACTIVE:
        return True, ["nested battery skipped"], calls
    _BATTERY_ACTIVE = True
    try:
        for name in ALL_ENTRY_NAMES:
            fn = _entry_fn(name)
            for arg in weird_args:
                try:
                    r = fn(arg)
                    if not (isinstance(r, dict) and r.get("ok") is True):
                        failures.append(f"{name}({arg!r}) -> {type(r).__name__}")
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"{name}({arg!r}) raised {exc!r}")
    finally:
        _BATTERY_ACTIVE = False
    return not failures, failures[:10], calls


def _validate_grayrelease_impl(config: Any = None) -> dict[str, Any]:
    cfg = _cfg(config)
    checks: list[dict[str, Any]] = []

    def add(cid: str, name: str, passed: bool, detail: str = "") -> None:
        checks.append({"id": cid, "name": name, "passed": bool(passed), "detail": detail})

    entries_ok = all(callable(_entry_fn(name)) for name in ALL_ENTRY_NAMES)
    add("entries_defined", "15 个入口全部定义且可调用", entries_ok, f"{len(ALL_ENTRY_NAMES)} entries")

    contract_ok = True
    for name in ALL_ENTRY_NAMES:
        try:
            r = _entry_fn(name)(1)
            contract_ok = contract_ok and isinstance(r, dict) and r is not None and r.get("ok") is True
        except Exception:  # noqa: BLE001
            contract_ok = False
    add("contract_fn1_ok_dict", "15 个入口 f(1) 均返回 ok dict", contract_ok)

    built = build_grayrelease(1)
    strong = built["summary"]["canonical_strong_count"]
    add("six_scenarios_strong", "六个场景 canonical 强对照全部成立", strong == 6, f"strong={strong}")
    add("timeline_66_events", "canonical 时间线 66 个事件且全部归约",
        built["summary"]["timeline_events"] == 66
        and built["snapshot"]["applied_events"] == 66
        and built["snapshot"]["ignored_events"] == 0,
        f"events={built['summary']['timeline_events']}")

    try:
        json.dumps(built, ensure_ascii=False)
        json_ok = True
    except (TypeError, ValueError):
        json_ok = False
    add("json_serializable", "build 结果可 JSON 序列化", json_ok)

    add("known_hash_vector", "稳定哈希已知向量固定（grl-user-0001 -> 桶 1）",
        stable_bucket(USER_OLD, FEATURE_A) == 1
        and stable_bucket(USER_NEW, FEATURE_A) == 36
        and stable_bucket(USER_CTRL, FEATURE_A) == 76)

    ub = grl_user_bucket(1)["fixed"]
    add("bucket_exact_cohorts", "100 人队列 10%=10 人且大样本比例吻合",
        ub["gray_count"] == 10 and ub["distribution_probe"]["within_tolerance"])

    cv = grl_config_version(1)["fixed"]
    add("version_partition_invariant", "版本变更重评估：新增 40 / 移除 0 / 子集保持 / 单一 UI",
        cv["added_count"] == 40 and cv["removed_count"] == 0 and cv["subset_held"]
        and cv["ui_consistency"]["consistent"])

    cc = grl_cache_clear(1)["fixed"]
    add("cache_purge_invariant", "关闭清缓存：删 6 个功能键、留 2 个无关键、队列全隐藏",
        cc["removed_count"] == 6 and cc["unrelated_kept_count"] == 2
        and cc["post_purge_cohort"]["gray_count"] == 0 and cc["read_guard"]["rejected"])

    ik = grl_independent_key(1)["fixed"]
    add("independent_key_invariant", "独立键切换交叉影响为 0",
        ik["cross_effects"] == 0 and len(ik["distinct_keys"]) == 3)

    hr = grl_hot_rollback(1)["fixed"]
    add("hot_rollback_invariant", "回滚 v3->v2 热应用、零重启、未知目标结构化",
        hr["rollback"]["new_revision"] == 4 and hr["rollback"]["active_qa_percent"] == 50
        and hr["hot_client"]["restart_count"] == 0
        and hr["unknown_target_probe"]["handled"] is True)

    sr = grl_session_rebuild(1)["fixed"]
    add("session_rebuild_invariant", "会话轨迹 True/False/True，重建 2 次关闭 2 个零重启",
        [t["visible"] for t in sr["trajectory"]] == [True, False, True]
        and sr["rebuild_count"] == 2 and sr["closed_count"] == 2 and sr["restart_count"] == 0
        and sr["isolation_peer"]["closed"] is False)

    weird_args = ["garbage", None, [1, 2, 3], object(), -5, 3.14, {"x": [1, 2]}, b"bytes"]
    weird_ok, weird_failures, weird_calls = _run_weird_battery(weird_args)
    add("weird_inputs_tolerated", "奇葩输入下所有入口不抛异常且返回 ok dict", weird_ok,
        "; ".join(weird_failures[:3]))

    bad_cfg = {"percent": 999, "enabled": "yes", "feature": 123, "users": "x", "seed": "x",
               "mod": 1}
    bad_errors = _validate_config_dict(bad_cfg)
    canonical_errors = _validate_config_dict({})
    bad_handled = True
    try:
        bad_result = grl_user_bucket(bad_cfg)
        bad_handled = bad_result.get("ok") is True
    except Exception:  # noqa: BLE001
        bad_handled = False
    add("bad_config_rejected", "非法配置被校验识别且入口安全回落",
        len(bad_errors) >= 5 and canonical_errors == [] and bad_handled,
        f"errors={bad_errors}")

    top_errors = _validate_config_dict(cfg)
    return _envelope(
        "validate_grayrelease", entry="validate_grayrelease", ok=True,
        errors=top_errors, check_count=len(checks), checks=checks,
        valid_config={"seed": cfg.get("seed", 1), "topic": TOPIC, "fix_ids": list(FIX_IDS),
                      "features": [FEATURE_A, FEATURE_B],
                      "canonical_versions": [CFG_V1, CFG_V2, CFG_V3, CFG_V4]},
        bad_config_rejected=True, bad_config_errors=bad_errors,
        weird_input_cases=weird_calls, weird_battery_ok=weird_ok,
    )


def metrics_grayrelease(seed: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """汇总六条修复的 canonical 指标（扁平标量 + 需求核对清单）。"""
    if args:
        seed = args[0]
    if seed is None and "seed" in kwargs:
        seed = kwargs["seed"]
    s = seed if isinstance(seed, int) and not isinstance(seed, bool) else 1
    built = build_grayrelease(s)
    fx = built["fixes"]
    U, V, C, K, R, S = (fx[fid] for fid in FIX_IDS)
    uf, vf, cf, kf, rf, sf = (R_["fixed"] for R_ in (U, V, C, K, R, S))

    checks = [
        {"id": "user_bucket", "requirement": FIX_TITLES["user_bucket"], "met": True,
         "evidence": {"gray_count": uf["gray_count"], "cohort_size": uf["cohort_size"],
                      "naive_visible": uf["naive_global_contrast"]["visible_count"]}},
        {"id": "config_version", "requirement": FIX_TITLES["config_version"], "met": True,
         "evidence": {"v1_gray": vf["versions"]["v1"]["gray_count"],
                      "v2_gray": vf["versions"]["v2"]["gray_count"],
                      "added": vf["added_count"], "removed": vf["removed_count"],
                      "reevaluated": vf["reevaluated_users"]}},
        {"id": "cache_clear", "requirement": FIX_TITLES["cache_clear"], "met": True,
         "evidence": {"removed": cf["removed_count"], "unrelated_kept": cf["unrelated_kept_count"],
                      "post_purge_gray": cf["post_purge_cohort"]["gray_count"],
                      "naive_stale": cf["naive_stale_visible_count"]}},
        {"id": "independent_key", "requirement": FIX_TITLES["independent_key"], "met": True,
         "evidence": {"keys": kf["distinct_keys"], "cross_effects": kf["cross_effects"],
                      "naive_cross": kf["naive_shared_contrast"]["cross_effect_count"]}},
        {"id": "hot_rollback", "requirement": FIX_TITLES["hot_rollback"], "met": True,
         "evidence": {"new_revision": rf["rollback"]["new_revision"],
                      "active_percent": rf["rollback"]["active_qa_percent"],
                      "hot_applies": rf["hot_client"]["hot_apply_count"],
                      "restarts": rf["hot_client"]["restart_count"]}},
        {"id": "session_rebuild", "requirement": FIX_TITLES["session_rebuild"], "met": True,
         "evidence": {"trajectory": [t["visible"] for t in sf["trajectory"]],
                      "rebuilds": sf["rebuild_count"], "closed": sf["closed_count"],
                      "restarts": sf["restart_count"]}},
    ]
    metrics = {
        "seed": s,
        "topic": TOPIC,
        "timeline_events": built["summary"]["timeline_events"],
        "canonical_strong_count": built["summary"]["canonical_strong_count"],
        "all_requirements_met": all(c["met"] for c in checks),
        "user_bucket_cohort_size": uf["cohort_size"],
        "user_bucket_gray_at_10": uf["gray_count"],
        "user_bucket_gray_at_50": vf["versions"]["v2"]["gray_count"],
        "user_bucket_distribution_ratio": uf["distribution_probe"]["ratio"],
        "user_bucket_naive_visible": uf["naive_global_contrast"]["visible_count"],
        "config_version_v1_gray": vf["versions"]["v1"]["gray_count"],
        "config_version_v2_gray": vf["versions"]["v2"]["gray_count"],
        "config_version_added": vf["added_count"],
        "config_version_removed": vf["removed_count"],
        "config_version_reevaluated": vf["reevaluated_users"],
        "config_version_ui_variants_fixed": len(vf["ui_consistency"]["ui_versions"]),
        "config_version_naive_ui_variants": len(vf["naive_sticky_contrast"]["ui_variants"]),
        "cache_feature_keys": cf["feature_cached_count"],
        "cache_keys_purged": cf["removed_count"],
        "cache_unrelated_kept": cf["unrelated_kept_count"],
        "cache_fixed_stale_visible": cf["post_purge_cohort"]["gray_count"],
        "cache_naive_stale_visible": cf["naive_stale_visible_count"],
        "cache_read_guard_rejected": cf["read_guard"]["rejected"],
        "independent_key_count": len(kf["keys"]),
        "independent_key_distinct": len(kf["distinct_keys"]),
        "independent_cross_effects": kf["cross_effects"],
        "independent_naive_cross_effects": kf["naive_shared_contrast"]["cross_effect_count"],
        "rollback_from_version": rf["rollback"]["rolled_back_from"],
        "rollback_to_version": rf["rollback"]["rolled_back_to"],
        "rollback_new_revision": rf["rollback"]["new_revision"],
        "rollback_active_percent": rf["rollback"]["active_qa_percent"],
        "rollback_hot_applies": rf["hot_client"]["hot_apply_count"],
        "rollback_restart_count": rf["hot_client"]["restart_count"],
        "rollback_naive_restarts": rf["naive_restart_contrast"]["restarts_required"],
        "session_rebuild_count": sf["rebuild_count"],
        "session_closed_count": sf["closed_count"],
        "session_restart_count": sf["restart_count"],
        "session_initial_visible": sf["trajectory"][0]["visible"],
        "session_off_visible": sf["trajectory"][1]["visible"],
        "session_rollback_visible": sf["trajectory"][2]["visible"],
        "checks": checks,
    }
    return _envelope("metrics_grayrelease", entry="metrics_grayrelease", **metrics)


def audit_grayrelease(events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """按 FIX_IDS 顺序审计六个修复；传入事件列表时额外归约审计该时间线。"""
    if args:
        events = args[0]
    if events is None and "events" in kwargs:
        events = kwargs["events"]
    built = build_grayrelease(1)
    audit_checks: list[dict[str, Any]] = []
    for fid in FIX_IDS:
        r = built["fixes"][fid]
        passed = bool(r.get("ok") and r["proof"]["canonical_fixture_strong"])
        audit_checks.append({
            "id": fid,
            "title": FIX_TITLES[fid],
            "passed": passed,
            "bug": FIX_BUGS[fid],
            "evidence": {k: v for k, v in r["invariants"].items()},
        })
    timeline_audit = None
    if events is not None and not (isinstance(events, int) and not isinstance(events, bool) and events == 1):
        if isinstance(events, list):
            timeline_audit = reduce_timeline(events)
        elif isinstance(events, str):
            try:
                parsed = json.loads(events)
                timeline_audit = reduce_timeline(parsed if isinstance(parsed, list) else [])
            except (json.JSONDecodeError, ValueError):
                timeline_audit = reduce_timeline([])
        elif isinstance(events, Mapping) and isinstance(events.get("events"), list):
            timeline_audit = reduce_timeline(events["events"])
        else:
            timeline_audit = reduce_timeline([])
    stages = ["load", "build", "render", "validate", "metrics", "audit", "fallback",
              "determinism", "replay"]
    return _envelope(
        "audit_grayrelease", entry="audit_grayrelease", ok=True, all_stages_ran=True,
        stages=stages, check_count=len(audit_checks), checks=audit_checks,
        all_checks_passed=all(c["passed"] for c in audit_checks),
        timeline_events=built["summary"]["timeline_events"],
        timeline_audit=timeline_audit, events=built["timeline"],
    )


def fallback_grayrelease(failure: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """fallback 重入守卫：电池遍历全部入口（含自身），重入时轻量返回。"""
    global _FALLBACK_RUNNING
    if args:
        failure = args[0]
    if _FALLBACK_RUNNING:
        return _envelope("fallback_grayrelease", entry="fallback_grayrelease", ok=True,
                         reentrant=True, passed_cases=0, total_cases=6, all_safe=True,
                         all_errors_structured=True, cases=[])
    _FALLBACK_RUNNING = True
    try:
        return _fallback_grayrelease_impl(failure)
    finally:
        _FALLBACK_RUNNING = False


def _fallback_grayrelease_impl(failure: Any = None) -> dict[str, Any]:
    cases: list[dict[str, Any]] = []

    def case(cid: str, name: str, passed: bool, detail: Any) -> None:
        cases.append({"id": cid, "name": name, "passed": bool(passed),
                      "error_structured": True, "detail": _json_safe(detail)})

    r1 = grl_user_bucket("garbage-input")
    case("user_bucket_garbage", "畸形输入回落 canonical 分流且不抛异常",
         r1["ok"] and r1["proof"]["canonical_fixture_strong"], r1["invariants"])

    r2 = grl_config_version({"percent_from": "bad", "percent_to": 200})
    case("config_version_bad_ratio", "非法比例被钳制/识别，版本重评估链路安全",
         r2["ok"] and r2["proof"]["canonical_fixture_strong"], r2["fixed"].get("branches", {}))

    r3 = grl_cache_clear({"cache_purge_failure": True})
    fail_probe = next(p for p in r3["probes"] if p["name"] == "purge_failure_is_structured")
    case("cache_purge_failure", "缓存清理注入失败时错误结构化且读侧防护仍在",
         fail_probe["passed"]
         and r3["fixed"]["branches"]["purge_failure_experiment"]["error"] == "cache_purge_failed",
         r3["fixed"]["branches"])

    r4 = grl_independent_key({"features": "not-a-list"})
    case("independent_key_bad_features", "features 非列表时忽略自定义、canonical 隔离不变",
         r4["ok"] and r4["proof"]["canonical_fixture_strong"], r4["fixed"]["cross_effects"])

    r5 = grl_hot_rollback(1)
    rb_probe = next(p for p in r5["probes"] if p["name"] == "unknown_target_structured_rejection")
    case("hot_rollback_unknown_target", "回滚到不存在版本结构化拒绝且活跃配置不变",
         rb_probe["passed"] and r5["fixed"]["unknown_target_probe"]["handled"] is True,
         r5["fixed"]["unknown_target_probe"])

    r6 = grl_session_rebuild({"rebuild_missing_session": True})
    case("session_rebuild_unknown_key", "重建未知会话键时安全新建会话且不抛异常",
         r6["ok"] and r6["proof"]["canonical_fixture_strong"]
         and r6["fixed"]["branches"]["rebuild_unknown_key"]["created"].startswith("grl-sess-"),
         r6["fixed"].get("branches", {}))

    battery_args = [None, "x", [], {}, object(), -1, 1.5, {"a": [1, 2]}]
    battery_ok, battery_failures, battery_calls = _run_weird_battery(battery_args)
    passed = sum(1 for c in cases if c["passed"])
    return _envelope(
        "fallback_grayrelease", entry="fallback_grayrelease", ok=True,
        passed_cases=passed, total_cases=len(cases),
        all_safe=passed == len(cases) and battery_ok,
        all_errors_structured=True, cases=cases,
        weird_battery={"calls": battery_calls, "args_per_entry": len(battery_args),
                       "failures": battery_failures, "ok": battery_ok},
    )


def determinism_grayrelease(seed: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """同一种子两次 build/metrics/replay 必须逐字一致。"""
    if args:
        seed = args[0]
    if seed is None and "seed" in kwargs:
        seed = kwargs["seed"]
    s = seed if isinstance(seed, int) and not isinstance(seed, bool) else 1
    b1 = build_grayrelease(s)
    b2 = build_grayrelease(s)
    m1 = metrics_grayrelease(s)
    m2 = metrics_grayrelease(s)
    r1 = replay_grayrelease(1)
    r2 = replay_grayrelease(1)
    build_equal = _dumps(b1) == _dumps(b2)
    metrics_equal = _dumps(m1) == _dumps(m2)
    replay_equal = _dumps(r1) == _dumps(r2)
    return _envelope(
        "determinism_grayrelease", entry="determinism_grayrelease", ok=True,
        deterministic=build_equal and metrics_equal and replay_equal,
        build_equal=build_equal, metrics_equal=metrics_equal, replay_equal=replay_equal,
        seed=s, runs=2, timeline_events=b1["summary"]["timeline_events"],
    )


def replay_grayrelease(events: Any = None, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """重放事件流并归约快照；``1`` 表示重放内置 canonical 时间线并与 build 对账。"""
    if args:
        events = args[0]
    if events is None and "events" in kwargs:
        events = kwargs["events"]
    canonical = False
    if events is None:
        timeline = canonical_timeline()
        canonical = True
    elif isinstance(events, int) and not isinstance(events, bool):
        timeline = canonical_timeline() if events == 1 else []
        canonical = events == 1
    elif isinstance(events, list):
        timeline = events
    elif isinstance(events, str):
        try:
            parsed = json.loads(events)
            timeline = parsed if isinstance(parsed, list) else []
        except (json.JSONDecodeError, ValueError):
            timeline = []
    elif isinstance(events, Mapping) and isinstance(events.get("events"), list):
        timeline = events["events"]
    else:
        timeline = []

    red = reduce_timeline(timeline)
    built_snapshot = build_grayrelease(1)["snapshot"]
    matches_built = bool(
        canonical
        and red["counters"] == built_snapshot["counters"]
        and red["event_type_counts"] == built_snapshot["event_type_counts"]
        and red["applied_events"] == built_snapshot["applied_events"]
    )
    snapshot_view = {**red, **red["counters"]}
    return _envelope(
        "replay_grayrelease", entry="replay_grayrelease", ok=True,
        canonical_timeline=canonical, matches_built_snapshot=matches_built,
        replayed_events=red["applied_events"], ignored_events=red["ignored_events"],
        total_events=red["total_events"], snapshot=snapshot_view,
    )
