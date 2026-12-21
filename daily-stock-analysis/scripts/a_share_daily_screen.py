#!/usr/bin/env python3
"""A-share daily screening helper for daily-stock-analysis.

This script fetches current A-share snapshots and daily K lines, then emits
structured Markdown or JSON for Codex/Hermes analysis. It is intentionally a
query and classification tool, not an auto-trading tool.
"""
from __future__ import annotations

import argparse
import concurrent.futures as futures
import csv
import json
import math
import os
import random
import re
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple
from zoneinfo import ZoneInfo

SCRIPT_DIR = Path(__file__).resolve().parent
# The screener is also run directly as a script.  Add the project root before
# importing the shared executable-parameter registry so both direct execution
# and test/module imports use the same configuration.
PROJECT_ROOT = SCRIPT_DIR.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))
from tools.rule_config import RULE_CONFIG, get_rule_config, hhmm_to_minutes  # noqa: E402
from tools.data_sources.announcements import (  # noqa: E402
    classify_announcement_risk as _canonical_announcement_risk,
    extract_primary_announcement_container,
    extract_primary_announcement_total,
    fetch_announcement_evidence,
    validate_primary_announcement_page,
)
from tools.data_sources.cninfo import CNInfoAnnouncementSource  # noqa: E402
from tools.data_sources.background import build_market_background  # noqa: E402
from tools.data_sources.http import project_http_client  # noqa: E402

if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))
import eastmoney_registry  # noqa: E402  东财端点注册表 + 全局请求预算/429冷却
import tencent_kline  # noqa: E402
import runtime_paths  # noqa: E402  运行状态路径唯一来源（A_SHARE_STATE_DIR 可定向到临时目录）
import state_commit  # noqa: E402  回合状态提交门（超时轮不得提交运行状态）
import tls_context  # noqa: E402  TLS 校验上下文唯一来源（默认校验证书）

# 东财每轮请求预算（登记簿 GLOBAL_EM_BUDGET 在每轮开始时按此重置）
EM_MAX_REQUESTS_PER_ROUND = 400
EM_FAST_TRACK_RESERVED_REQUESTS = 8

RISK_CONFIG = RULE_CONFIG["risk"]
SCREENING_CONFIG = RULE_CONFIG["screening"]
EXECUTION_CONFIG = RULE_CONFIG["execution"]
# 公告风险状态常量的唯一来源是 screening/risk.py
from screening.risk import (  # noqa: E402,F401
    RISK_AVOID,
    RISK_CHECKED_VALUES,
    RISK_CLEAN,
    RISK_STATUS_VALUES,
    RISK_STATUSES,
    RISK_UNKNOWN,
    RISK_WATCH,
)

TZ = ZoneInfo("Asia/Shanghai")
# 网络核心（会话、主机熔断、东财冷却、代理与网络模式、fetch_json）已拆到
# screening/net.py；这里重新导出，既有调用方式不变。注意 NETWORK_MODE 由
# set_network_mode 改写 net 模块里的值，门面上的同名属性只是导入时的副本。
import network_path  # noqa: E402,F401  与 screening.net 中是同一个模块对象
from screening.net import (  # noqa: E402,F401
    NETWORK_MODE,
    REQUESTS_DIRECT_SESSION,
    REQUESTS_SESSION,
    SSL_CONTEXT,
    UA,
    NetworkUnavailable,
    _BUDGET_CTX,
    _BudgetCategoryScope,
    _EM_COOLDOWN_BACKOFF,
    _EM_COOLDOWN_FILE,
    _HOST_COOLDOWN,
    _HOST_FAILURES,
    _current_budget_category,
    _em_clear_cooldown,
    _em_in_cooldown,
    _em_read_cooldown,
    _em_set_cooldown,
    _get_thread_session,
    _is_eastmoney_url,
    _mark_host_failed,
    _mark_host_ok,
    _rank_urls,
    _reset_thread_session,
    _system_proxy_url,
    build_url_opener,
    fetch_json,
    format_network_failure,
    requests,
    set_network_mode,
)

# 20 日资金日线取数（低开洗盘用）在 screening/sources/flow.py；这里重新导出。
from screening.sources.flow import (  # noqa: E402,F401
    EM_FFLOW_DAILY_URLS,
    LOW_OPEN_DAILY_FLOW_CACHE_SECONDS,
    LOW_OPEN_DAILY_FLOW_ENDPOINT_DEGRADE_SECONDS,
    LOW_OPEN_DAILY_FLOW_MAX_CODES_PER_ROUND,
    LOW_OPEN_DAILY_FLOW_SESSIONS,
    LOW_OPEN_WASH_MAX_SECONDS,
    fetch_daily_main_flow_history,
)

# 本轮警告列表与各数据源模块共用同一对象，定义在 screening/market_warnings.py
from screening.market_warnings import MARKET_WARNINGS  # noqa: E402,F401


# 数据模型、数值格式化与交易板分类已拆到 screening/model.py；这里重新导出，
# ``screen.Enriched`` / ``screen.board_of`` 等既有调用方式不变。
from screening.model import (  # noqa: E402,F401
    BOARD_CHINEXT,
    BOARD_LABELS,
    BOARD_MAIN,
    BOARD_ORDER,
    BOARD_STAR,
    BOARD_UNKNOWN,
    Enriched,
    _flow_number,
    _fmt,
    amount_yi,
    avg,
    board_of,
    current_status,
    is_a_share_row,
    is_number,
    normalize_boards,
    normalize_row,
    pct,
    secid_for,
    tencent_code,
    valid_board_row,
    valid_main_board,
)


# 行情快照、大盘指数与行业板块取数已拆到 screening/sources/market.py；这里重新导出。
# MARKET_FETCH_STATUS / SECTOR_BOARDS_STATUS 是同一个字典对象（只原地更新）。
from screening.sources.market import (  # noqa: E402,F401
    CLIST_FIELDS,
    CLIST_STARTUP_URLS,
    CLIST_URLS,
    EASTMONEY_UT,
    INDEX_SECIDS,
    INDEX_URLS,
    MARKET_FETCH_MAX_SPAN_SECONDS,
    MARKET_FETCH_STATUS,
    SECTOR_BOARDS_STATUS,
    SECTOR_BOARD_FIELDS,
    SECTOR_BOARD_MAX_PAGES,
    SECTOR_BOARD_PAGE_SIZE,
    SECTOR_BOARD_SORT_FIELD,
    SINA_MARKET_URL,
    SINA_MAX_PAGES,
    SINA_PAGE_SIZE,
    _fetch_sector_page,
    _normalize_sina_row,
    _sector_board_params,
    _sina_number,
    fetch_indices,
    fetch_market,
    fetch_sector_indices,
    fetch_sina_market,
    get_market_fetch_status,
)


# 公告抓取、风险缓存、风险挂载与池门禁已拆到 screening/sources/announcements.py；
# 这里重新导出。进程内缓存 _ANNOUNCEMENT_RISK_CACHE（global 重新绑定）不导出。
from screening.sources.announcements import (  # noqa: E402,F401
    ANNOUNCEMENT_CACHE_FILE,
    ANNOUNCEMENT_CACHE_TTL_SECONDS,
    ANNOUNCEMENT_CONFIG,
    ANNOUNCEMENT_IGNORE_KEYWORDS,
    ANNOUNCEMENT_REQUEST_TIMEOUT_SECONDS,
    ANNOUNCEMENT_SECTIONS,
    ANNOUNCEMENT_URL,
    HARD_ANNOUNCEMENT_KEYWORDS,
    WATCH_ANNOUNCEMENT_KEYWORDS,
    _announcement_business_failure,
    _announcement_container,
    _announcement_row_title,
    _announcement_total,
    _announcement_total_from_response,
    _has_announcement_container,
    _load_announcement_risk_cache,
    _save_announcement_risk_cache,
    _validate_announcement_page_count,
    _validate_primary_announcement_response,
    apply_announcement_pool_gates,
    attach_announcement_risks,
    classify_announcement_risk,
    collect_announcement_titles,
    fetch_announcements,
)


# 公告风险政策（_row_risk_status、一票否决判定、风险标注）已拆到 screening/risk.py；
# 这里重新导出，既有调用方式不变。
from screening.risk import (  # noqa: E402,F401
    RISK_HARD_VETO,
    _row_risk_status,
    announcement_label,
    append_risk_text,
    risk_allows_state_qualification,
    risk_blocks_formal_qualification,
    risk_note_text,
)


# 日 K 取数链与 enrich / enrich_all 已拆到 screening/sources/kline.py；这里重新导出。
# 腾讯熔断计数等 global 标量不导出（门面上只会是导入时的旧副本），请用 kline 模块属性。
from screening.sources.kline import (  # noqa: E402,F401
    EM_KLINE_FIELDS1,
    EM_KLINE_FIELDS2,
    EM_KLINE_URL,
    EM_KLINE_URLS,
    KLINE_MIN_BARS,
    KLINE_QFQ_DEVIATION_LIMIT,
    KLINE_SOURCE_LABELS,
    SINA_KLINE_URL,
    TENCENT_KLINE_COOLDOWN_SECONDS,
    TENCENT_KLINE_FAIL_STREAK_LIMIT,
    TENCENT_KLINE_URL,
    TENCENT_KLINE_URLS,
    _kline_fallback_codes,
    _kline_mismatch_codes,
    _kline_reference,
    _note_sina_fallback_code,
    _note_sina_kline_fallback,
    _note_tencent_kline_result,
    _parse_sina_kline,
    _parse_tencent_qfq_kline,
    _record_kline_reference,
    _tencent_kline_ready,
    enrich,
    enrich_all,
    enrich_with_kline,
    fetch_kline,
    kline_source_summary,
    parse_k_rows,
)


# 候选池规则（共振、严格超短/趋势、趋势观察、低吸分级与排序）已拆到
# screening/rules.py；这里重新导出，既有调用方式不变。
from screening.rules import (  # noqa: E402,F401
    _trend_quality_checks,
    has_resonance,
    is_after_tail_risk,
    low_trend_class,
    low_trend_output_eligible,
    low_trend_sort_key,
    low_ultra_class,
    low_ultra_output_eligible,
    low_ultra_sort_key,
    sector_stats,
    strict_trend,
    strict_ultra,
    trend_condition_diagnosis,
    trend_confirm_relaxed,
    trend_observation,
)


def market_summary(
    rows: List[Dict[str, Any]],
    provider_total: Optional[int] = None,
    fetch_status: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Summarise A-share breadth without treating missing fields as flat."""
    a_share_rows = [r for r in rows if is_a_share_row(r)]
    valid_change = [r for r in a_share_rows if is_number(r.get("f3"))]
    invalid_change = len(a_share_rows) - len(valid_change)
    main_board_prefixes = tuple(str(prefix) for prefix in SCREENING_CONFIG["resonance"]["main_board_prefixes"])
    main = [r for r in valid_change if str(r.get("f12", "")).startswith(main_board_prefixes)]
    adv = sum(1 for r in valid_change if r["f3"] > 0)
    dec = sum(1 for r in valid_change if r["f3"] < 0)
    flat = sum(1 for r in valid_change if r["f3"] == 0)
    provider_complete = (
        bool(fetch_status.get("complete"))
        if fetch_status and fetch_status.get("complete") is not None
        else provider_total is None or provider_total <= len(rows)
    )
    quality_reasons: List[str] = []
    fallback_source = fetch_status.get("source") == "sina_fallback" if fetch_status else False
    if fallback_source:
        quality_reasons.append("备用行情未提供可校验总数、兼容量比、主力资金和行业字段")
    elif fetch_status and fetch_status.get("complete") is False:
        extra_reasons = fetch_status.get("integrity_reasons") or []
        detail_suffix = f"：{'；'.join(extra_reasons)}" if extra_reasons else ""
        quality_reasons.append(
            "行情全量快照不完整"
            f"（{fetch_status.get('received_pages', 0)}/{fetch_status.get('expected_pages', '?')}页{detail_suffix}）"
        )
    if not provider_complete and not fallback_source:
        quality_reasons.append(f"服务端总数{provider_total}，本次仅取得{len(rows)}条")
    snapshot_cfg = SCREENING_CONFIG["market_snapshot"]
    if (
        a_share_rows
        and invalid_change / len(a_share_rows) > float(snapshot_cfg["invalid_change_ratio_max_exclusive"])
    ):
        quality_reasons.append(
            f"A股涨跌幅缺失{invalid_change}条，超过{float(snapshot_cfg['invalid_change_ratio_max_exclusive'])*100:g}%"
        )
    if valid_change and dec == 0:
        quality_reasons.append("下跌数为0，疑似仅取得涨幅排序的部分样本")
    degraded = bool(quality_reasons)
    return {
        "adv": adv,
        "dec": dec,
        "flat": flat,
        "total_rows": len(a_share_rows),
        "raw_total_rows": len(rows),
        "provider_total": provider_total,
        "valid_change": len(valid_change),
        "invalid_change": invalid_change,
        "breadth": adv / len(valid_change) if valid_change else None,
        "main_limit_up": sum(1 for r in main if r["f3"] >= float(snapshot_cfg["limit_up_change_min_inclusive"])),
        "main_limit_down": sum(1 for r in main if r["f3"] <= float(snapshot_cfg["limit_down_change_max_inclusive"])),
        "degraded": degraded,
        "resonance_usable": not degraded,
        "quality_reason": "；".join(quality_reasons),
    }


def filter_prefetch(
    rows: List[Dict[str, Any]],
    modes: List[str],
    boards: Any = (BOARD_MAIN,),
) -> List[Dict[str, Any]]:
    """按模块与交易板预筛候选。

    ``boards`` 默认只含沪深主板，因此默认输出与历史基线逐行一致。所选的创业板／
    科创板行与主板行**同样进入正式链路**（资金增量与状态 → 超短池／趋势池 →
    双池交集 → 资金优选／低吸／明日观察池 → 状态机），使用同一套门槛与排名：
    本文只负责按范围放行，不放宽也不收紧任何策略条件。未选的交易板在这里就被
    挡掉，正式池因此不会混入未选交易板的股票。
    """
    ultra_cfg = SCREENING_CONFIG["strict_ultra"]
    trend_cfg = SCREENING_CONFIG["strict_trend"]
    observation_cfg = SCREENING_CONFIG["trend_observation"]
    valid = [r for r in rows if valid_board_row(r, boards)]
    has_all = "all" in modes
    has_strict = has_all or "strict" in modes
    has_low = has_all or "low" in modes
    has_wl = has_all or "watchlist" in modes
    selected = []
    for r in valid:
        price = r["f2"]
        amount = r["f6"]
        chg = r["f3"]
        if has_strict:
            ultra_prefilter = (
                float(ultra_cfg["price_min_inclusive"]) <= price <= float(ultra_cfg["price_max_inclusive"])
                and r["f21"] < float(ultra_cfg["float_mv_max_exclusive"])
                and r["f8"] > float(ultra_cfg["turnover_min_exclusive"])
                and is_number(r.get("f10")) and r["f10"] > float(ultra_cfg["volume_ratio_min_exclusive"])
                and amount > float(ultra_cfg["amount_min_exclusive"])
                and float(ultra_cfg["change_min_inclusive"]) <= chg <= float(ultra_cfg["change_max_inclusive"])
            )
            confirmation_prefilter = (
                float(trend_cfg["price_min_inclusive"]) <= price <= float(trend_cfg["price_max_inclusive"])
                and float(trend_cfg["float_mv_min_inclusive"]) <= r["f21"] <= float(trend_cfg["float_mv_max_inclusive"])
                and float(trend_cfg["turnover_min_inclusive"]) <= r["f8"] <= float(trend_cfg["turnover_max_inclusive"])
                and float(trend_cfg["change_min_inclusive"]) <= chg <= float(trend_cfg["change_max_inclusive"])
            )
            observation_prefilter = (
                float(observation_cfg["price_min_inclusive"]) <= price <= float(observation_cfg["price_max_inclusive"])
                and float(observation_cfg["float_mv_min_inclusive"]) <= r["f21"] <= float(observation_cfg["float_mv_max_inclusive"])
                and amount > float(observation_cfg["amount_min_exclusive"])
                and float(observation_cfg["turnover_min_inclusive"]) <= r["f8"] <= float(observation_cfg["turnover_max_inclusive"])
                and float(observation_cfg["change_min_inclusive"]) <= chg <= float(observation_cfg["change_max_inclusive"])
            )
            if ultra_prefilter or confirmation_prefilter or observation_prefilter:
                selected.append(r)
                continue
        if has_low or has_wl:
            if (
                float(ultra_cfg["price_min_inclusive"]) <= price <= float(SCREENING_CONFIG["watchlist"]["price_max_inclusive"])
                and amount > float(ultra_cfg["amount_min_exclusive"])
                and float(SCREENING_CONFIG["low_absorb"]["prefetch_change_min_inclusive"]) <= chg
                <= float(SCREENING_CONFIG["low_absorb"]["prefetch_change_max_inclusive"])
            ):
                selected.append(r)
    dedup = {r["f12"]: r for r in selected}
    return list(dedup.values())


# 资金快照历史与分钟资金序列已拆到 screening/sources/flow.py；这里重新导出。
# global 重新绑定的标量（每轮日期、最近请求时刻、低吸未核验计数）不导出。
from screening.sources.flow import (  # noqa: E402,F401
    EM_FFLOW_MINUTE_URLS,
    FLOW_MINUTE_MAX_CODES_PER_ROUND,
    FLOW_MINUTE_MIN_INTERVAL_SECONDS,
    FLOW_MINUTE_SAFETY_RESERVE,
    FLOW_MINUTE_TTL_SECONDS,
    FLOW_SNAPSHOT_PATH,
    _FLOW_MINUTE_CACHE,
    _FLOW_MINUTE_LOCK,
    _FLOW_MINUTE_ROUND_CODES,
    _FLOW_MINUTE_ROUND_LOCK,
    _LOW_OPEN_DAILY_FLOW_CACHE,
    _LOW_OPEN_DAILY_FLOW_CACHE_LOCK,
    _column_values,
    _contiguous_tail_start,
    _flow_minute_budget_ok,
    _flow_minute_series_for,
    _is_intraday_now,
    _minutes_of_hhmm,
    _note_low_absorb_unverified,
    _pace_flow_minute_request,
    apply_flow_increments,
    compute_buy_ratio,
    fetch_flow_minutes,
    fill_flow_increments_from_fflow,
    flow_continuity_from_minutes,
    flow_increments_from_minutes,
    flow_negative_samples_from_minutes,
    flow_window_deltas,
    load_flow_history,
    low_absorb_unverified_count,
    reset_flow_minute_round,
    round_series_date,
    save_flow_history,
)


# 资金规则（低吸排除、低开洗盘、一票否决、分类、主导判定、排名、负超单观察）
# 已拆到 screening/capital.py；这里重新导出。
from screening.capital import (  # noqa: E402,F401
    HARD_BLACKLIST,
    _low_open_wash_current_conditions,
    _qualifies_low_open_wash,
    _should_exclude_from_low_absorb,
    build_negative_super_observations,
    capital_data_label,
    classify_flow,
    count_negative_super_observations,
    evaluate_dominance_type,
    flow_veto_reason,
    is_negative_super,
    low_open_wash_rows,
    rank_capital_candidates,
)


# Markdown 渲染（render_markdown、表格与单元格格式化）已拆到 screening/render.py；
# 这里重新导出，既有调用方式不变。
from screening.render import (  # noqa: E402,F401
    RANGE_POSITION_TOP_PCT,
    RANGE_POSITION_WARN_PCT,
    flow_amount_str,
    flow_status_cell,
    flow_veto_suffix,
    markdown_table,
    range_position_cell,
    render_markdown,
    shadow_badge_text,
)


# 双池交集状态机（配置/相位/准交集/状态推进/持久化）已拆到 screening/intersection.py；
# 这里重新导出，既有调用方式不变。状态文件路径请改 intersection 模块上的属性。
from screening.intersection import (  # noqa: E402,F401
    DEFAULT_INTERSECTION_CONFIG,
    INTERSECTION_CALIBRATION_FILE,
    INTERSECTION_CONFIG_VERSION,
    INTERSECTION_STATE_FILE,
    PHASE_ENTRY,
    PHASE_EXPIRED,
    PHASE_INVALID,
    PHASE_LABELS,
    PHASE_LATCHED,
    PHASE_LATE,
    PHASE_OBSERVING,
    PHASE_ORDER,
    PHASE_PRE,
    PHASE_RETEST_READY,
    PHASE_WAIT_RETEST,
    _LEGACY_PHASE_MAP,
    _breakout_snapshot_epoch,
    _canonical_phase,
    _clock_minutes,
    _config_is_safe,
    _format_clock,
    _intersection_rejection_reasons,
    _late_filter_reasons,
    _minute_freshness,
    _parse_intersection_datetime,
    _pre_gates,
    _predict_trigger_price,
    _pullback_zone,
    compute_pre_intersection,
    evaluate_intersection_states,
    load_intersection_calibration,
    load_intersection_state,
    resolve_intersection_config,
    resolve_market_mode,
    save_intersection_state,
)


def _sanitize_for_json(obj: Any) -> Any:
    """Recursively replace NaN/Inf with None for JSON serialization."""
    if isinstance(obj, dict):
        return {k: _sanitize_for_json(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_for_json(v) for v in obj]
    if isinstance(obj, float) and (math.isnan(obj) or math.isinf(obj)):
        return None
    return obj


# 明日观察池构建与观察池突破状态机已拆到 screening/watchlist.py；这里重新导出。
# 状态文件路径请改 watchlist 模块上的属性（改门面不会生效）。
from screening.watchlist import (  # noqa: E402,F401
    WATCHLIST_BREAKOUT_STATE_PATH,
    build_watchlist,
    evaluate_watchlist_breakout_states,
    load_watchlist_breakout_state,
    prune_stale_watchlist_state,
    save_watchlist_breakout_state,
    trading_calendar_is_open,
)


# 需要在每行标注交易板的正式栏目（与公告检查的可见栏目清单一致，另含双池明细与状态机）
BOARD_STAMPED_SECTIONS = (
    "strict_ultra", "trend_observation", "strict_trend", "dual_pool", "dual_pool_raw",
    "capital_rank", "low_ultra", "low_trend", "watchlist", "pre_intersection",
    "intersection_states", "negative_super_observations",
)


def stamp_board_fields(result: Dict[str, Any]) -> None:
    """给各正式栏目每一行补上「交易板」字段（由代码判定，不依赖行内已有值）。

    创业板/科创板加入正式筛选后，同一张表里会同时出现三板的股票，
    因此每行都必须能看出它属于哪个交易板；用 setdefault 保留既有值，
    便于历史快照按原样渲染。
    """
    for section in BOARD_STAMPED_SECTIONS:
        for row in result.get(section) or []:
            if not isinstance(row, dict):
                continue
            board = board_of(row.get("code") or row.get("f12"))
            row.setdefault("board", board)
            row.setdefault("board_label", BOARD_LABELS.get(board, board))


def board_scope_note(status: str, selected: Any, candidate_total: int) -> str:
    """本轮范围的结论说明：必须能区分「未符合条件」与「数据不可用」。

    ``candidate_total`` 是本轮所选交易板范围内各候选池**去重后的候选股票数**
    （CLI 与实时引擎同一口径）。数据完整且为 0 时才是「没有符合现有门槛的候选」；
    数据降级/不完整时无论是否为 0 都只能报「本轮结果不完整」。
    """
    boards = normalize_boards(selected)
    label = " + ".join(BOARD_LABELS.get(board, board) for board in boards)
    if status != "ok":
        reason = {"degraded": "行情降级（备用源，字段不完整）", "incomplete": "行情快照不完整"}.get(status, status)
        return f"筛选范围：{label}；{reason}，本轮结果不完整——无候选不等于「未符合条件」。"
    if candidate_total == 0:
        return f"筛选范围：{label}；数据完整，本轮该范围内没有符合现有门槛的候选（正常筛选结果）。"
    return f"筛选范围：{label}；数据完整，本轮范围内产生 {candidate_total} 条候选。"


def load_holding_codes() -> set:
    """读取本机持仓文件里的股票代码。

    只用于「取消某个交易板后，已持仓股票的监控不能停」这一条；不参与任何买入判定。
    文件结构可能变化，因此递归找 6 位代码，而不是依赖固定字段名。
    """
    path = SCRIPT_DIR / "holdings.json"
    codes: set = set()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return codes

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)
        elif isinstance(node, str):
            text = node.strip()
            if text.isdigit() and len(text) == 6:
                codes.add(text)

    walk(payload)
    return codes


def prune_state_by_boards(
    items: Dict[str, Any], boards: Any = (BOARD_MAIN,), keep_codes: Any = ()
) -> Dict[str, Any]:
    """把**不在所选交易板内**的旧候选从连续状态里剔除。

    切换交易板范围后，旧范围留下的锁存/等待回踩/突破状态不能继续生效（否则等于绕过了
    本次范围设置）；但已持仓股票必须保留——监控不能因为取消某个交易板而停止。
    """
    selected = set(normalize_boards(boards))
    keep = {str(code) for code in (keep_codes or ())}
    return {
        str(code): item
        for code, item in (items or {}).items()
        if str(code) in keep or board_of(code) in selected
    }


def count_by_board(rows: List[Any]) -> Dict[str, int]:
    """按板别计数；命中不了的归入 unknown（用于报告/meta 的口径记录）。"""
    counts = {board: 0 for board in BOARD_ORDER}
    counts[BOARD_UNKNOWN] = 0
    for item in rows:
        code = item.get("f12") if isinstance(item, dict) else getattr(item, "code", None)
        counts[board_of(code)] = counts.get(board_of(code), 0) + 1
    return counts


def board_scope_status_for(
    fallback_snapshot: bool, fetch_status: Optional[Dict[str, Any]] = None
) -> str:
    """本轮交易板范围结果的可用性判定（CLI 与引擎共用同一口径，避免各自缺省成 ok）。

    - ``degraded``：行情走了新浪备用源（字段降级）；
    - ``incomplete``：快照分页不完整；
    - ``ok``：可产出所选交易板的正式筛选结果。

    降级/不完整时结果不可用，报告要区分「未符合条件」与「数据不可用」。
    """
    if fallback_snapshot:
        return "degraded"
    if (fetch_status or {}).get("complete") is False:
        return "incomplete"
    return "ok"



# ══════════════════════════════════════════════════════════════════════════
# 共享筛选核心
#
# CLI（本文件 main）与看板/工作台（realtime_engine.run_screening）都调用
# run_screening_core。规则计算、公告门禁、资金排名、两条状态机只在这里跑一次，
# 避免两套实现漂移。入口差异（网络模式、K 线缓存、进度回调、分钟量能、温度计）
# 通过 ScreeningHooks 显式注入，不靠调用方身份分支，也不 monkey-patch 全局函数。
#
# ``top`` 只影响本函数最后的展示裁剪；完整候选集合、公告核验范围、双池交集、
# 准交集、观察池突破与交集状态推进一律读全量内部集合。
# ══════════════════════════════════════════════════════════════════════════


@dataclass(frozen=True)
class ScreeningParams:
    """一次筛选的机器参数（CLI、看板、工作台共用同一套）。"""

    modes: frozenset
    workers: int = 6
    top: int = 10
    skip_announcements: bool = False
    skip_capital_ranking: bool = False
    network_mode: str = "auto"
    announcement_page_size: int = 8
    enabled_boards: Tuple[str, ...] = (BOARD_MAIN,)


@dataclass
class ScreeningHooks:
    """入口差异注入点。

    - ``state_commit``：运行状态提交门。非空时资金基准/交集状态/观察池突破状态
      只暂存，由调度器在确认本轮有效后统一提交；超时/失败的一轮不得落盘。
    - ``fetch_kline_fn``：K 线取数（看板注入带缓存与限速的实现）。
    - ``build_extras``：公告核验前追加的看板专有列表（如负超单观察），其行会被
      同一份公告查询覆盖。
    - ``minute_map_provider``：状态机分钟线输入（看板专有）。市场环境分级在核心内
      统一计算，不再由入口注入。
    """

    announce_progress: Optional[Callable[[int, int, str, str, str], None]] = None
    state_commit: Optional[state_commit.RoundCommit] = None
    fetch_kline_fn: Optional[Callable[..., Any]] = None
    snapshot_kline_fn: Optional[Callable[..., Any]] = None
    source_suffix: str = ""
    extra_meta: Any = None                      # dict 或返回 dict 的可调用对象
    build_extras: Optional[Callable[..., Dict[str, Any]]] = None
    save_kline_cache: Optional[Callable[[], None]] = None
    minute_map_provider: Optional[Callable[..., Dict[str, Any]]] = None
    on_enriched: Optional[Callable[[Dict[str, "Enriched"]], None]] = None
    snapshot_id: Optional[str] = None
    log: Optional[Callable[[str], None]] = None

    def log_line(self, message: str) -> None:
        if self.log is not None:
            try:
                self.log(message)
            except Exception:
                pass


def _display_rows(rows: Optional[List[Dict[str, Any]]], top: int) -> List[Dict[str, Any]]:
    """展示截取：只改变可见行数，不改变任何上游计算结果。"""
    if not rows:
        return []
    return list(rows[: max(0, int(top))])


def run_screening_core(
    params: ScreeningParams,
    hooks: Optional[ScreeningHooks] = None,
) -> Dict[str, Any]:
    """执行一次完整筛选并返回核心结果。

    阶段固定为：行情与质量判定 → 丰富数据 → 资金基准/否决 → 完整候选池 →
    公告核验及风险映射 → 资金排名 → 观察池突破 → 双池交集/准交集 →
    交集状态机 → 展示裁剪。看板专有的分钟量能、温度计、进出场建议由调用方附加。

    行情不可用时抛 ``NetworkUnavailable``，由调用方决定输出形式。
    """
    hooks = hooks or ScreeningHooks()
    modes = set(params.modes)
    if "all" in modes:
        modes = {"strict", "low", "watchlist"}
    if not modes:
        modes = {"strict"}

    set_network_mode(params.network_mode)
    MARKET_WARNINGS.clear()
    eastmoney_registry.GLOBAL_EM_BUDGET.reset(
        max_requests=EM_MAX_REQUESTS_PER_ROUND,
        clear_cooldown=False,
        fast_track_reserve=EM_FAST_TRACK_RESERVED_REQUESTS,
    )

    t0 = time.time()
    stage_timings: Dict[str, float] = {}

    t_stage = time.time()
    market, total = fetch_market()
    market_fetch_status = get_market_fetch_status()
    fallback_snapshot = market_fetch_status.get("source") == "sina_fallback"
    stage_timings["market_pagination"] = round(time.time() - t_stage, 2)
    capture_dir = os.environ.get("A_SHARE_FUNDS_CAPTURE_DIR", "").strip()
    hooks.log_line(f"[计时] 行情分页: {stage_timings['market_pagination']:.1f}s  ({len(market)} 条)")

    t_stage = time.time()
    if fallback_snapshot:
        indices_raw: List[Dict[str, Any]] = []
        sector_boards: List[Dict[str, Any]] = []
        MARKET_WARNINGS.append("备用行情模式跳过东方财富指数和板块接口，避免主源故障导致二次等待")
    else:
        indices_raw = fetch_indices()
        sector_boards = fetch_sector_indices()
    stage_timings["indices_and_boards"] = round(time.time() - t_stage, 2)
    hooks.log_line(f"[计时] 指数板块: {stage_timings['indices_and_boards']:.1f}s")

    if capture_dir:
        from fund_market_replay import append_capture

        from sector_funds import normalize
        try:
            append_capture(
                capture_dir, market, market_fetch_status, total,
                normalize_boards(params.enabled_boards), board_of, time.time(),
                sectors=normalize(sector_boards, SECTOR_BOARDS_STATUS),
            )
        except OSError as exc:
            hooks.log_line(f"资金回放录制失败: {exc}")
    boards_in_use = normalize_boards(params.enabled_boards)
    mode_list = ["all"] if modes == {"strict", "low", "watchlist"} else sorted(modes)
    prefetch = filter_prefetch(market, mode_list, boards=boards_in_use)
    t_stage = time.time()
    if (hooks.snapshot_kline_fn and market_fetch_status.get("complete")
            and market_fetch_status.get("source") == "eastmoney_push2"):
        enriched, errors = enrich_all(prefetch, max(1, params.workers), hooks.fetch_kline_fn, hooks.snapshot_kline_fn)
    else:
        enriched, errors = enrich_all(prefetch, max(1, params.workers), hooks.fetch_kline_fn)
    if hooks.on_enriched is not None:
        hooks.on_enriched({e.code: e for e in enriched})
    if hooks.save_kline_cache is not None:
        hooks.save_kline_cache()
    stage_timings["kline_enrich"] = round(time.time() - t_stage, 2)
    hooks.log_line(f"[计时] K线增强: {stage_timings['kline_enrich']:.1f}s  ({len(enriched)} 只)")

    if fallback_snapshot:
        MARKET_WARNINGS.append(
            "备用行情缺少兼容量比、主力资金和行业字段：趋势池仅供观察；"
            "超短池、双池交集、资金优选和低吸买点不会输出。"
        )
    breadth = market_summary(market, total, market_fetch_status)
    stats = sector_stats(market, breadth, boards=boards_in_use)

    # --- capital flow: load history, compute increments, classify ---
    t_stage = time.time()
    flow_history = load_flow_history()
    has_snapshot = bool(flow_history)
    latest_ts = max([r.get("f124") or 0 for r in market] or [0])
    ts = datetime.fromtimestamp(latest_ts, TZ) if latest_ts else datetime.now(TZ)
    reset_flow_minute_round(ts.strftime("%Y-%m-%d"))
    apply_flow_increments(enriched, flow_history)
    # 快照基准缺失时（冷启动/断点重启/隔日首轮）用东财分钟序列补齐，否则资金门槛无法评估。
    flow_minute_filled = fill_flow_increments_from_fflow(
        enriched, expected_date=ts.strftime("%Y-%m-%d")
    )
    if flow_minute_filled:
        MARKET_WARNINGS.append(
            f"本地快照无可用基准，已用东财当日累计分钟序列为 {flow_minute_filled} 只候选补齐 5/15 分钟增量"
            "（来源 eastmoney_fflow_minutes）；分钟序列不足 15 根时 15 分钟增量仍记基准不足。"
        )
    for e in enriched:
        e.flow_veto = flow_veto_reason(e)
        e.flow_status = classify_flow(e, stats, has_snapshot)
    vetoed_codes = sorted({e.code for e in enriched if e.flow_veto})
    if vetoed_codes:
        MARKET_WARNINGS.append(
            "超大单为负（框架一票否决，禁止正式买入建议）：" + "、".join(vetoed_codes)
        )
    incomplete_snapshot = market_fetch_status.get("complete") is False
    if incomplete_snapshot or fallback_snapshot:
        flow_history_saved = False
        MARKET_WARNINGS.append(
            "行情快照不完整或已降级，已跳过写入正式 5/15 分钟资金基准，避免污染后续增量计算。"
        )
    else:
        save_flow_history(enriched, flow_history, hooks.state_commit)
        flow_history_saved = True
    stage_timings["flow_baseline"] = round(time.time() - t_stage, 2)
    hooks.log_line(
        f"[计时] 资金流向: {stage_timings['flow_baseline']:.1f}s  "
        f"历史{'有' if has_snapshot else '无'} ({len(flow_history)} 只)"
        f"；分钟序列补齐 {flow_minute_filled} 只"
    )

    t_pool_start = time.time()
    after_1420 = is_after_tail_risk(ts)

    # ── 完整候选池：排序后保留全量，top 只在最后裁剪展示 ──────────────
    strict_ultra_all = (
        []
        if fallback_snapshot
        else sorted([e for e in enriched if strict_ultra(e)], key=lambda e: e.change, reverse=True)
    )
    trend_observation_all = sorted(
        [e for e in enriched if trend_observation(e)],
        key=lambda e: (not strict_trend(e), -e.change, e.dist60),
    )
    strict_trend_all = sorted(
        [e for e in enriched if strict_trend(e)], key=lambda e: e.change, reverse=True
    )

    strict_ultra_all_rows: List[Dict[str, Any]] = [
        {**asdict(e), "resonance": "是" if has_resonance(e, stats) else "否"}
        for e in strict_ultra_all
    ] if "strict" in modes else []
    trend_observation_all_rows: List[Dict[str, Any]] = [
        {
            **asdict(e),
            "ma_state": "MA5/10/20上方" if e.price > e.ma5 and e.price > e.ma10 and e.price > e.ma20 else "MA20上方，短均线修复中",
        }
        for e in trend_observation_all
    ] if "strict" in modes else []
    strict_trend_all_rows: List[Dict[str, Any]] = [
        asdict(e) for e in strict_trend_all
    ] if "strict" in modes else []
    trend_diagnostics = [
        trend_condition_diagnosis(e, stats) for e in strict_ultra_all
    ] if "strict" in modes else []

    low_ultra_all_rows: List[Dict[str, Any]] = []
    low_trend_all_rows: List[Dict[str, Any]] = []
    if "low" in modes and not fallback_snapshot:
        for e in enriched:
            exclude, _reason = _should_exclude_from_low_absorb(e, flow_history)
            if exclude:
                continue  # 硬黑名单或高位派发降权，不进入低吸候选
            cls, tags, score = low_ultra_class(e, stats, after_1420)
            dom_type, dom_label = evaluate_dominance_type(e, flow_history)
            if low_ultra_output_eligible(e, cls):
                low_ultra_all_rows.append({
                    **asdict(e),
                    "class": cls,
                    "risk": "/".join(tags) if tags else "无",
                    "score": score,
                    "resonance": "是" if has_resonance(e, stats) else "否",
                    "dominance_type": dom_type,
                    "dominance_label": dom_label,
                    "super_lead": dom_label,
                })
            cls2, tags2, score2 = low_trend_class(e, stats, after_1420)
            if low_trend_output_eligible(e, cls2):
                low_trend_all_rows.append({
                    **asdict(e),
                    "class": cls2,
                    "risk": "/".join(tags2) if tags2 else "无",
                    "score": score2,
                    "ma_state": f"MA5/10/20上方,5日{'上行' if e.ma5 > e.prev_ma5 else '未上行'},10日{'走平上行' if e.ma10 >= e.prev_ma10 else '下行'}",
                    "dominance_type": dom_type,
                    "dominance_label": dom_label,
                    "super_lead": dom_label,
                })
        unverified = low_absorb_unverified_count()
        if unverified:
            MARKET_WARNINGS.append(
                f"低吸高位派发核验：{unverified} 只满足高位条件但既无本地快照也无分钟序列，"
                "派发信号未能核验、按未触发处理，建议人工复查。"
            )
        low_ultra_all_rows = sorted(low_ultra_all_rows, key=low_ultra_sort_key)
        low_trend_all_rows = sorted(low_trend_all_rows, key=low_trend_sort_key)

    raw_watchlist = build_watchlist(enriched, stats) if "watchlist" in modes else []

    ultra_codes = {r["code"] for r in strict_ultra_all_rows}
    observation_codes = {r["code"] for r in trend_observation_all_rows}
    confirmation_codes = {r["code"] for r in strict_trend_all_rows}
    relaxed_confirm_codes = {e.code for e in enriched if trend_confirm_relaxed(e)}
    enriched_by_code_for_pool = {e.code: e for e in enriched}

    # 双池交集基准：超短池 ∩ 趋势确认池(strict_trend)。交集即启动事件。
    board_by_code_for_pool = {b["name"]: b for b in sector_boards if b.get("name")}
    dual_pool_rows = [
        {
            **r,
            "resonance": "是" if has_resonance(enriched_by_code_for_pool[r["code"]], stats) else "否",
            "sector_change": (board_by_code_for_pool.get(r.get("industry"), {}) or {}).get("change"),
        }
        for r in strict_ultra_all_rows
        if r["code"] in relaxed_confirm_codes
    ]
    dual_pool_raw_rows = [dict(r) for r in dual_pool_rows]

    relevant_industries: set = set()
    for r in strict_ultra_all_rows + trend_observation_all_rows + strict_trend_all_rows:
        ind = r.get("industry", "")
        if ind and ind != "-":
            relevant_industries.add(ind)
    board_by_name = {b["name"]: b for b in sector_boards}
    sector_indices: List[Dict[str, Any]] = []
    for ind in sorted(relevant_industries):
        board = board_by_name.get(ind)
        if not board:
            for bn, bd in board_by_name.items():
                if ind in bn or bn in ind:
                    board = bd
                    break
        if board:
            sector_indices.append({
                "name": board["name"],
                "change": board["change"],
                "price": board["price"],
                "up_count": board["up_count"],
                "down_count": board["down_count"],
                "turnover": board["turnover"],
                "source": "筛选",
            })

    intersection_config, intersection_config_meta = resolve_intersection_config(
        load_intersection_calibration()
    )
    intersection_runtime_config = {
        **intersection_config,
        "version": intersection_config_meta["version"],
        "source": intersection_config_meta["source"],
    }

    diag_by_code = {d["code"]: d for d in trend_diagnostics} if "strict" in modes else {}
    pre_intersection_rows = (
        compute_pre_intersection(
            strict_ultra_all_rows, relaxed_confirm_codes, diag_by_code, intersection_runtime_config
        )
        if "strict" in modes else []
    )

    # 范围结论：区分「未符合条件」与「数据不可用」（与引擎共用同一判定）。
    # 候选数读**完整**内部集合，不能被 top 截短（否则 top 小的时候会误报"无候选"）。
    board_scope_status = board_scope_status_for(fallback_snapshot, market_fetch_status)
    board_scope_candidates = len({
        str(row.get("code"))
        for rows in (
            strict_ultra_all_rows, trend_observation_all_rows, strict_trend_all_rows,
            low_ultra_all_rows, low_trend_all_rows, raw_watchlist,
        )
        for row in (rows or [])
        if row.get("code")
    })

    stage_timings["pool_build"] = round(time.time() - t_pool_start, 2)
    t_wash_start = time.time()
    low_open_wash = low_open_wash_rows(enriched, expected_date=ts.strftime("%Y-%m-%d"))
    stage_timings["low_open_wash"] = round(time.time() - t_wash_start, 2)
    hooks.log_line(f"[计时] 候选池构建: {stage_timings['pool_build']:.1f}s；低开洗盘: {stage_timings['low_open_wash']:.1f}s")

    extra_meta = hooks.extra_meta
    if callable(extra_meta):
        extra_meta = extra_meta()
    result: Dict[str, Any] = {
        "meta": {
            "timestamp": ts.strftime("%Y-%m-%d %H:%M:%S"),
            "status": current_status(ts),
            "source": (
                "新浪财经实时备用快照（字段降级）"
                if fallback_snapshot else "东方财富push2实时/快照"
            ) + " + " + kline_source_summary(enriched) + hooks.source_suffix,
            "total_rows": len(market),
            "provider_total": total,
            "market_fetch_complete": market_fetch_status.get("complete"),
            "prefetch_rows": len(prefetch),
            "enriched_rows": len(enriched),
            "elapsed_seconds": round(time.time() - t0, 1),
            "market_data_degraded": fallback_snapshot,
            # 交易板范围：本轮实际筛选范围（只决定筛哪些股票供观察，不授予买入资格）
            "enabled_boards": list(boards_in_use),
            "enabled_boards_label": " + ".join(BOARD_LABELS.get(b, b) for b in boards_in_use),
            "board_counts": {
                "market": count_by_board(market),
                "prefetch": count_by_board(prefetch),
                "strict_rows": count_by_board(enriched),
            },
            **(extra_meta or {}),
        },
        "breadth": breadth,
        "market_fetch_status": market_fetch_status,
        "indices": [{"code": x.get("f12"), "name": x.get("f14"), "price": x.get("f2"), "change": x.get("f3")} for x in indices_raw],
        "errors": errors,
        "warnings": MARKET_WARNINGS,
        "announcement_errors": [],
        "board_scope_status": board_scope_status,
        "board_scope_candidates": board_scope_candidates,
        "board_scope_note": board_scope_note(board_scope_status, boards_in_use, board_scope_candidates),
        "strict_enabled": "strict" in modes,
        # 以下候选池在公告核验期间保持全量；展示裁剪在函数末尾统一进行。
        "strict_ultra": strict_ultra_all_rows,
        "trend_observation": trend_observation_all_rows,
        "strict_trend": strict_trend_all_rows,
        "trend_diagnostics": trend_diagnostics,
        "dual_pool": dual_pool_rows,
        "dual_pool_raw": dual_pool_raw_rows,
        "pre_intersection": pre_intersection_rows,
        "intersection_states": [],
        "intersection_config": intersection_runtime_config,
        "intersection_config_meta": intersection_config_meta,
        "capital_rank": [],
        "low_ultra": low_ultra_all_rows,
        "low_trend": low_trend_all_rows,
        "watchlist": raw_watchlist,
        "sector_indices": sector_indices,
        "has_snapshot": has_snapshot,
        "flow_history_saved": flow_history_saved,
        "flow_minute_filled": flow_minute_filled,
        "low_open_wash": low_open_wash,
    }

    # 看板专有列表（负超单观察等）在公告核验前并入，确保它们与正式池读到同一份风险结果。
    if hooks.build_extras is not None:
        extras = hooks.build_extras(
            enriched=enriched,
            stats=stats,
            flow_history=flow_history,
            ts=ts,
            fallback_snapshot=fallback_snapshot,
            market_fetch_status=market_fetch_status,
        )
        if extras:
            result.update(extras)

    # --- flow detail for key candidates (strict top 5 + low A-class top 5 + holdings) ---
    detail_codes: set = set()
    flow_detail: List[Dict[str, Any]] = []
    for e in (strict_ultra_all[:5] + trend_observation_all[:5] + strict_trend_all[:5]):
        if e.code not in detail_codes:
            detail_codes.add(e.code)
            flow_detail.append(asdict(e))
    for r in low_ultra_all_rows if "low" in modes else []:
        if r.get("class") == "A" and r["code"] not in detail_codes:
            detail_codes.add(r["code"])
            flow_detail.append(r)
            if len([d for d in flow_detail if d.get("class") == "A"]) >= 5:
                break
    holdings_file = SCRIPT_DIR / "holdings.json"
    enriched_by_code = {e.code: e for e in enriched}
    try:
        if holdings_file.exists():
            holdings_data = json.loads(holdings_file.read_text(encoding="utf-8"))
            for h in holdings_data:
                code = h.get("code", "")
                if code and code not in detail_codes:
                    detail_codes.add(code)
                    e = enriched_by_code.get(code)
                    if e:
                        d = asdict(e)
                        d["_holding"] = True
                        flow_detail.append(d)
    except Exception:
        pass
    result["flow_detail"] = flow_detail

    # Yesterday's retained watchlist is also evaluated below. Include its
    # codes in the same announcement check before evaluating that state.
    holding_codes = load_holding_codes()
    wl_state_payload = load_watchlist_breakout_state()
    prev_wl_items = prune_state_by_boards(
        wl_state_payload.get("items") or {}, boards_in_use, holding_codes
    )
    raw_watchlist_codes = {str(row.get("code")) for row in raw_watchlist}
    # 出池：最近入选距今超过 N 个交易日的老股票不再沿用。必须在并入 result["watchlist"]
    # （并随后查公告）之前执行，否则被剔除的股票仍会白白消耗公告请求。登记持仓与本轮新候选
    # 不受此规则约束；日历不可用时不剔除任何条目。
    prev_wl_items, expired_wl_items = prune_stale_watchlist_state(
        prev_wl_items, ts.date(),
        max_trading_days=int(SCREENING_CONFIG["watchlist"].get("max_stale_trading_days") or 0),
        is_open=trading_calendar_is_open,
        keep_codes=set(holding_codes) | raw_watchlist_codes,
    )
    if expired_wl_items:
        MARKET_WARNINGS.append(
            f"观察池出池：{len(expired_wl_items)} 只最近入选已超过 "
            f"{int(SCREENING_CONFIG['watchlist']['max_stale_trading_days'])} 个交易日，不再沿用旧价位"
        )
    result["watchlist"] = raw_watchlist + [
        {"code": code, "name": item.get("name") or code}
        for code, item in prev_wl_items.items()
        if code not in raw_watchlist_codes
    ]

    # --- 公告风控查询与统一门槛处理 ---
    if not params.skip_announcements:
        t_ann_start = time.time()
        result["announcement_errors"] = attach_announcement_risks(
            result,
            params.announcement_page_size,
            params.workers,
            progress_callback=hooks.announce_progress,
        )
        apply_announcement_pool_gates(result)
        stage_timings["announcements"] = round(time.time() - t_ann_start, 2)
        hooks.log_line(f"[计时] 公告检查: {stage_timings['announcements']:.1f}s")
    else:
        stage_timings["announcements"] = 0.0
        result["announcement_check_available"] = False
        result["announcement_unknown_codes"] = sorted({
            str(row.get("code"))
            for section in ANNOUNCEMENT_SECTIONS
            for row in (result.get(section) or [])
            if _row_risk_status(row) == RISK_UNKNOWN
        })
        apply_announcement_pool_gates(result)
    t_post_start = time.time()

    # 汇总统一公告风控字典。公告查询结果是唯一权威来源；其它池子只
    # 用来补齐查询结果缺失的代码，且缺失状态一律 unknown（fail-closed）。
    risk_map: Dict[str, str] = {
        str(code): (status if isinstance(status, str) and status in RISK_STATUS_VALUES else RISK_UNKNOWN)
        for code, status in (result.get("announcement_risk_map") or {}).items()
        if code
    }
    for section in ANNOUNCEMENT_SECTIONS:
        for row in (result.get(section) or []):
            code = str(row.get("code") or "")
            if code:
                risk_map.setdefault(code, _row_risk_status(row))

    # 将确切的公告风控状态同步赋给 Enriched 实例（资金排名读它判 clean 加分）。
    for e in enriched:
        e.risk_status = risk_map.get(e.code, RISK_UNKNOWN)

    # --- 在公告检查之后统一执行主力资金优选排序（确保 clean 硬门槛生效） ---
    # 候选集合读**完整**内部池；avoid/unknown 一票否决不进排名，watch_risk 保留。
    strict_candidate_codes = {
        r["code"]
        for r in (result.get("strict_ultra") or []) + (result.get("trend_observation") or [])
        if not risk_blocks_formal_qualification(_row_risk_status(r))
    }
    capital_rank_full = [] if params.skip_capital_ranking or fallback_snapshot else rank_capital_candidates(
        [e for e in enriched if e.code in strict_candidate_codes], stats, flow_history
    )
    for row in capital_rank_full:
        in_ultra = row["code"] in ultra_codes
        in_observation = row["code"] in observation_codes
        in_confirmation = row["code"] in confirmation_codes
        if in_ultra and in_observation:
            row["pool_source"] = "双池交集 + 趋势确认" if in_confirmation else "双池交集"
        elif in_ultra:
            row["pool_source"] = "超短池"
        else:
            row["pool_source"] = "趋势确认池" if in_confirmation else "趋势观察池"
    result["capital_rank"] = capital_rank_full
    # capital_rank 是公告查询完成后新生成的派生池，必须再次走同一套
    # fail-closed 门槛，避免 avoid/unknown 通过重新排名重新出现。
    apply_announcement_pool_gates(result)

    # 观察池构建与突破状态机评估（在公告检查之后执行，接入真实风控）
    # 持仓代码只用于状态剔除时保留监控（取消交易板不等于停止监控已持仓）
    is_today = (wl_state_payload.get("date") == ts.strftime("%Y-%m-%d"))
    if not is_today and prev_wl_items:
        # 跨日：保留昨日设定的触发价基准，重置日内确认计数为0
        for _code, itm in prev_wl_items.items():
            itm["confirm_count"] = 0
            itm["phase"] = "WATCHING"
            itm["breakout_class"] = "WATCHING"
    watchlist_evaluated, next_wl_items = evaluate_watchlist_breakout_states(
        raw_watchlist, enriched_by_code_for_pool, stats, flow_history, prev_wl_items, ts, risk_map
    )
    result["watchlist"] = watchlist_evaluated
    save_watchlist_breakout_state(next_wl_items, ts.strftime("%Y-%m-%d"), hooks.state_commit)

    if result.get("strict_enabled"):
        state_payload = load_intersection_state()
        previous_items = prune_state_by_boards(
            state_payload.get("items") or {}, boards_in_use, holding_codes
        )
        if state_payload.get("date") != ts.strftime("%Y-%m-%d"):
            previous_items = {}
        minute_map: Dict[str, Dict[str, Any]] = {}
        if hooks.minute_map_provider is not None and not fallback_snapshot:
            try:
                minute_map = hooks.minute_map_provider(result, previous_items) or {}
            except Exception as exc:  # noqa: BLE001
                result.setdefault("warnings", []).append(f"状态机分钟线拉取失败：{exc}")
        # 市场环境分级（宽度/指数极端）在核心内统一计算：CLI 与看板必须用同一
        # 口径判定 NORMAL/LIGHT/DOWNGRADE/CASH，CASH 一律禁止新开仓。
        market_context = resolve_market_mode(
            breadth, result.get("indices") or [], intersection_runtime_config
        )
        result["market_context"] = market_context
        state_rows, next_items = evaluate_intersection_states(
            result.get("dual_pool_raw") or [],
            result.get("pre_intersection") or [],
            previous_items,
            ts,
            intersection_runtime_config,
            snapshot_id=hooks.snapshot_id or ts.strftime("%Y-%m-%d %H:%M:%S"),
            risk_map=risk_map,
            minute_map=minute_map,
            market_context=market_context,
        )
        result["intersection_states"] = state_rows
        if minute_map:
            result["minute_fetch_log"] = minute_map
        save_intersection_state(next_items, ts.strftime("%Y-%m-%d"), hooks.state_commit)

    # ── 展示裁剪：top 至此才生效，只改变可见行数 ──────────────────────
    result["strict_ultra"] = _display_rows(result.get("strict_ultra"), params.top)
    result["trend_observation"] = _display_rows(result.get("trend_observation"), params.top)
    result["strict_trend"] = _display_rows(result.get("strict_trend"), params.top)
    result["low_ultra"] = _display_rows(result.get("low_ultra"), max(params.top, 15))
    result["low_trend"] = _display_rows(result.get("low_trend"), max(params.top, 15))
    result["capital_rank"] = _display_rows(result.get("capital_rank"), params.top)

    # 每行标注交易板（三板同表时必须可辨）。放在最后：资金优选、交集状态机、
    # 观察池突破升级后的观察池都是在此之后才生成的派生栏目，早标注会漏掉它们。
    stamp_board_fields(result)
    stage_timings["post_processing"] = round(time.time() - t_post_start, 2)
    stage_timings["total"] = round(time.time() - t0, 2)
    accounted = sum(v for k, v in stage_timings.items() if k != "total")
    stage_timings["other_overhead"] = round(max(0.0, stage_timings["total"] - accounted), 2)
    result["meta"]["stage_timings"] = stage_timings
    result["meta"]["eastmoney_budget"] = eastmoney_registry.GLOBAL_EM_BUDGET.snapshot()
    result["meta"]["elapsed_seconds"] = round(stage_timings["total"], 1)
    hooks.log_line(f"[计时] 排名状态机: {stage_timings['post_processing']:.1f}s")
    hooks.log_line(f"[计时] 总计: {result['meta']['elapsed_seconds']:.1f}s")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description="A-share screening query helper for daily-stock-analysis")
    parser.add_argument("--mode", nargs="+", choices=["all", "strict", "low", "watchlist"], default=["strict"], help="screening modules to output (default: original dual screen)")
    parser.add_argument("--format", choices=["md", "json"], default="md", help="output format")
    parser.add_argument("--workers", type=int, default=6, help="concurrent K-line workers")
    parser.add_argument("--top", type=int, default=10, help="max display rows per section")
    parser.add_argument("--save", type=Path, help="also save output to file")
    parser.add_argument("--skip-announcements", action="store_true", help="skip latest-announcement risk check")
    parser.add_argument("--skip-capital-ranking", action="store_true", help="skip capital-flow secondary ranking")
    parser.add_argument("--announcement-page-size", type=int, default=8, help="latest announcement rows per stock")
    parser.add_argument("--network-mode", choices=["auto", "direct", "proxy"], default="auto",
                        help="network mode: auto (measured fastest) / direct / proxy")
    parser.add_argument("--boards", nargs="+", choices=list(BOARD_ORDER), default=[BOARD_MAIN],
                        help="交易板范围（默认 main=仅沪深主板）。可任意非空组合；所选交易板"
                             "统一参与完整筛选（同一门槛/排名/状态机）。未勾选的交易板不进入新增候选。"
                             "本参数只决定筛选范围，不授予任何买入资格。")
    args = parser.parse_args()

    modes = set(args.mode)
    if "all" in modes:
        modes = {"strict", "low", "watchlist"}

    params = ScreeningParams(
        modes=frozenset(modes),
        workers=args.workers,
        top=args.top,
        skip_announcements=args.skip_announcements,
        skip_capital_ranking=args.skip_capital_ranking,
        network_mode=args.network_mode,
        announcement_page_size=args.announcement_page_size,
        enabled_boards=tuple(args.boards),
    )

    def announcement_progress(done: int, total: int, code: str, status: str, source: str) -> None:
        source_label = "缓存" if source == "cache" else "查询"
        print(f"[公告] {done}/{total} {code} {source_label}={status}", file=sys.stderr, flush=True)

    hooks = ScreeningHooks(
        announce_progress=announcement_progress,
        source_suffix="" if args.skip_announcements else " + 东方财富公告",
        log=lambda message: print(message, file=sys.stderr),
    )

    try:
        result = run_screening_core(params, hooks)
    except NetworkUnavailable as exc:
        print(format_network_failure(exc), file=sys.stderr)
        return 2

    # 背景数据在核心筛选、公告门禁和状态机完成后按独立缓存请求；任何失败只
    # 影响报告顶部证据，不改变候选池、排序或状态提交语义。
    try:
        result["market_background"] = build_market_background(
            (result.get("meta") or {}).get("timestamp", "")[:10] or None
        )
    except Exception as exc:
        result.setdefault("warnings", []).append(f"市场背景查询失败：{type(exc).__name__}: {exc}")

    if args.format == "json":
        output = json.dumps(_sanitize_for_json(result), ensure_ascii=False, indent=2)
    else:
        output = render_markdown(result)
    if args.save:
        args.save.parent.mkdir(parents=True, exist_ok=True)
        args.save.write_text(output, encoding="utf-8")
    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
