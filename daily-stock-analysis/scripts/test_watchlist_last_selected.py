"""观察池"最近入选日期"（last_selected_date）：只记录，不影响任何筛选或状态流转。

背景：观察池状态只进不出，且 `last_updated` 每轮都会被刷新，无法区分"今天刚被筛选条件
选中"与"几周前入池后一直沿用旧价位"。这个字段只在股票出现在本轮 `build_watchlist`
的新候选里时才更新，供以后做出池规则时使用（本字段本身不剔除任何股票）。
"""

import unittest
from datetime import datetime

import a_share_daily_screen as screen
from test_risk_policy import STATS, _breakout_enriched, _watchlist_item

NOW = datetime(2026, 10, 12, 10, 5)
TODAY = "2026-10-12"


def _prev(code: str, **extra) -> dict:
    base = {
        "code": code, "phase": "WATCHING", "confirm_count": 0, "trigger_price": 12.0,
        "no_chase_price": 12.3, "buy_zone": "11.8-12.1", "invalid": 11.6, "no_chase": ">12.3不追",
        "industry": "半导体", "structure": "突破前观察", "reason": "合成",
    }
    base.update(extra)
    return base


def _evaluate(candidates, previous, *, enriched=None, now=NOW):
    codes = {c["code"] for c in candidates} | set(previous)
    enriched = enriched if enriched is not None else {c: _breakout_enriched(c) for c in codes}
    return screen.evaluate_watchlist_breakout_states(
        candidates, enriched, STATS, None, previous, now, risk_map={c: "clean" for c in codes},
    )


class LastSelectedDateTests(unittest.TestCase):
    def test_new_candidate_is_stamped_with_today(self):
        rows, state = _evaluate([_watchlist_item("600301")], {})
        self.assertEqual(state["600301"]["last_selected_date"], TODAY)
        self.assertEqual(rows[0]["last_selected_date"], TODAY)

    def test_carried_over_stock_keeps_its_previous_date(self):
        previous = {"600302": _prev("600302", last_selected_date="2026-10-08")}
        rows, state = _evaluate([_watchlist_item("600301")], previous)
        self.assertEqual(state["600302"]["last_selected_date"], "2026-10-08")
        carried = next(r for r in rows if r["code"] == "600302")
        self.assertEqual(carried["last_selected_date"], "2026-10-08")

    def test_stock_selected_again_is_updated_to_today(self):
        previous = {"600301": _prev("600301", last_selected_date="2026-09-20")}
        _rows, state = _evaluate([_watchlist_item("600301")], previous)
        self.assertEqual(state["600301"]["last_selected_date"], TODAY)

    def test_old_state_without_the_field_stays_unknown_not_invented(self):
        """旧状态文件没有这个字段：沿用的股票保持"未知"（None），不能凭空当成今天。"""
        previous = {"600302": _prev("600302")}
        _rows, state = _evaluate([_watchlist_item("600301")], previous)
        self.assertIsNone(state["600302"]["last_selected_date"])

    def test_date_comes_from_the_round_time_not_the_wall_clock(self):
        later = datetime(2026, 11, 3, 9, 41)
        _rows, state = _evaluate([_watchlist_item("600301")], {}, now=later)
        self.assertEqual(state["600301"]["last_selected_date"], "2026-11-03")

    def test_recording_the_date_does_not_change_phase_or_membership(self):
        """只记录、不剔除：老股票不管多久没入选都仍在池里，状态流转与不带字段时一致。"""
        stale = {"600302": _prev("600302", last_selected_date="2020-01-01")}
        rows, state = _evaluate([_watchlist_item("600301")], stale)
        self.assertEqual({r["code"] for r in rows}, {"600301", "600302"})
        self.assertEqual(set(state), {"600301", "600302"})
        bare = {"600302": _prev("600302")}
        rows2, _ = _evaluate([_watchlist_item("600301")], bare)
        pick = lambda rs: {r["code"]: (r["breakout_phase"], r["confirm_count"], r["status_note"]) for r in rs}
        self.assertEqual(pick(rows), pick(rows2))


if __name__ == "__main__":
    unittest.main()
