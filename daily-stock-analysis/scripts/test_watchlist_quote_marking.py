"""观察池报告：把"本轮有行情"与"本轮无行情"的行区分开（只改展示，不改筛选）。

2026-12-18 盘中实测：池里约 3/4 的股票整天拿不到行情，当前价显示 0.00、涨幅 0.00%，
公告风险全是 unknown，状态说明却写"公告检查不可用"（把原因说反了：公告没查是因为
没有行情）。它们和有行情的行混在一起，读者无法区分。

约束（下游依赖报告表格）：仍是同一张表、同一组表头；数值列的占位符必须是 `-`，
这样 shadow_tracker.parse_val 得到 0.0、verify_t1 的 float() 失败后回退 0.0，
与改动前的 "0.00" 行为一致。
"""

import re
import unittest
from datetime import datetime

import a_share_daily_screen as screen
import testing_fixtures as fx
from test_risk_policy import STATS, _breakout_enriched, _watchlist_item

NOW = datetime(2026, 10, 12, 10, 5)
HEAD = ["代码", "名称", "交易板", "当前价", "涨幅", "区间分位", "板块", "结构", "触发价", "突破状态",
        "确认次数", "超单主导", "低吸区", "失效", "追高禁区", "状态说明", "公告风险"]


def _evaluate(with_quote, without_quote):
    """with_quote 的股票本轮有行情；without_quote 的只在上一轮状态里（本轮不在预筛范围）。"""
    enriched = {c: _breakout_enriched(c) for c in with_quote}
    previous = {c: {"code": c, "name": f"旧{c}", "phase": "WATCHING", "confirm_count": 0, "trigger_price": 12.0,
                    "no_chase_price": 12.3, "buy_zone": "11.8-12.1", "invalid": 11.6, "no_chase": ">12.3不追",
                    "industry": "半导体", "structure": "突破前观察", "reason": "合成"} for c in without_quote}
    rows, _ = screen.evaluate_watchlist_breakout_states(
        [_watchlist_item(c) for c in with_quote], enriched, STATS, None, previous, NOW,
        risk_map={c: "clean" for c in with_quote},
    )
    return rows


def _render(rows):
    result = {
        "meta": {"timestamp": "2026-10-12 10:05:00", "status": "盘中", "source": "test",
                 "enabled_boards": ["main"], "enabled_boards_label": "main"},
        "breadth": {"adv": 1, "dec": 0, "flat": 0, "total_rows": 1, "valid_change": 1, "invalid_change": 0},
        "market_fetch_status": {"complete": True}, "indices": [], "errors": [], "warnings": [],
        "announcement_errors": [], "strict_enabled": True, "watchlist": rows,
        "board_scope_status": "ok", "board_scope_candidates": 1, "board_scope_note": "",
    }
    for k in ("strict_ultra", "trend_observation", "strict_trend", "trend_diagnostics", "dual_pool",
              "dual_pool_raw", "pre_intersection", "intersection_states", "capital_rank", "low_ultra",
              "low_trend", "sector_indices", "flow_detail", "low_open_wash"):
        result.setdefault(k, [])
    result.update({"intersection_config": {}, "intersection_config_meta": {}})
    screen.stamp_board_fields(result)
    return screen.render_markdown(result)


def _table(md):
    sec = re.search(r"## 明日观察池[^\n]*\n(.*?)(?=\n## |\Z)", md, re.S)
    lines = [l for l in sec.group(1).splitlines() if l.startswith("|")]
    cells = lambda l: [c.strip() for c in l.strip().strip("|").split("|")]
    head = cells(lines[0])
    return sec.group(0).splitlines()[0], head, [dict(zip(head, cells(l))) for l in lines[2:]]


class QuoteMarkingTests(unittest.TestCase):
    def setUp(self):
        self.rows = _evaluate(["600301", "600302"], ["600401", "600402", "600403"])

    def test_result_rows_say_whether_the_round_had_a_quote(self):
        got = {r["code"]: r["has_quote"] for r in self.rows}
        self.assertEqual(got, {"600301": True, "600302": True, "600401": False, "600402": False, "600403": False})

    def test_table_header_is_unchanged_and_there_is_still_one_table(self):
        title, head, _ = _table(_render(self.rows))
        self.assertEqual(head, HEAD)
        self.assertEqual(_render(self.rows).count("## 明日观察池"), 1)

    def test_rows_without_a_quote_show_dash_not_zero(self):
        _, _, body = _table(_render(self.rows))
        for r in body:
            if r["代码"].startswith("6004"):
                self.assertEqual((r["当前价"], r["涨幅"]), ("-", "-"))
            else:
                self.assertNotEqual(r["当前价"], "-")

    def test_downstream_parsers_read_the_marked_rows_as_before(self):
        """改动前这些行是 0.00；shadow_tracker.parse_val 与 verify_t1 的 float()→0.0 回退结果必须不变。"""
        from tools.shadow_tracker import parse_val
        _, _, body = _table(_render(self.rows))
        for r in body:
            if r["代码"].startswith("6004"):
                self.assertEqual(parse_val(r["当前价"]), 0.0)
                with self.assertRaises(ValueError):
                    float(r["当前价"])          # verify_t1 在 except ValueError 里回退为 0.0

    def test_status_note_names_the_real_cause_for_rows_without_a_quote(self):
        _, _, body = _table(_render(self.rows))
        for r in body:
            if r["代码"].startswith("6004"):
                self.assertTrue(r["状态说明"].startswith("【本轮无行情】"), r["状态说明"])
            else:
                self.assertNotIn("本轮无行情", r["状态说明"])

    def test_rows_with_a_quote_come_first_and_the_title_counts_both(self):
        title, _, body = _table(_render(self.rows))
        codes = [r["代码"] for r in body]
        self.assertEqual(sorted(codes[:2]), ["600301", "600302"])
        self.assertIn("本轮有行情 2 只", title)
        self.assertIn("无行情 3 只", title)

    def test_the_marking_does_not_change_phase_or_membership(self):
        before = {r["code"]: (r["breakout_phase"], r["confirm_count"]) for r in self.rows}
        _render(self.rows)                       # 渲染不得回写结果行
        after = {r["code"]: (r["breakout_phase"], r["confirm_count"]) for r in self.rows}
        self.assertEqual(before, after)
        self.assertEqual(len(self.rows), 5)

    def test_a_report_with_only_quoted_rows_keeps_the_original_title(self):
        title, _, _ = _table(_render(_evaluate(["600301"], [])))
        self.assertEqual(title.strip(), "## 明日观察池（含突破升级状态机）")


if __name__ == "__main__":
    unittest.main()
