"""观察池状态说明：5 分钟资金增量"缺失"不能写成"量能不足"。

2026-12-18 盘中实测：002747 站上触发价，但 5 分钟增量是缺失值（nan，基准不足），
报告却写"突破但5分量能不足(nan万 < 500万)"，读者会误以为资金不够。两者都不升级，
但缺失与不足是不同的事实。本测试同时锁定"升级判定本身不受文案影响"。
"""

import unittest
from datetime import datetime

import a_share_daily_screen as screen
from test_risk_policy import STATS, _breakout_enriched, _watchlist_item

NOW = datetime(2026, 10, 12, 10, 5)
CODE = "600301"


def _run(flow_5m):
    enriched = {CODE: _breakout_enriched(CODE, flow_5m_inc=flow_5m)}
    enriched[CODE].timestamp = int(datetime(2026, 10, 12, 10, 4).timestamp())
    rows, _state = screen.evaluate_watchlist_breakout_states(
        [_watchlist_item(CODE)], enriched, STATS, None, {}, NOW, risk_map={CODE: "clean"},
    )
    return rows[0]


class FlowMissingNoteTests(unittest.TestCase):
    def test_missing_increment_is_reported_as_missing_not_as_insufficient(self):
        row = _run(float("nan"))
        self.assertIn("缺失", row["status_note"])
        self.assertNotIn("nan", row["status_note"])
        self.assertNotIn("量能不足", row["status_note"])

    def test_missing_increment_still_does_not_upgrade(self):
        row = _run(float("nan"))
        self.assertEqual(row["breakout_phase"], "WATCHING")
        self.assertEqual(row["confirm_count"], 0)

    def test_a_real_shortfall_keeps_the_original_wording_and_does_not_upgrade(self):
        row = _run(3_000_000.0)
        self.assertEqual(row["status_note"], "突破但5分量能不足(300万 < 500万)")
        self.assertEqual(row["breakout_phase"], "WATCHING")

    def test_enough_increment_still_triggers(self):
        row = _run(8_000_000.0)
        self.assertEqual(row["breakout_phase"], "TRIGGERED")


if __name__ == "__main__":
    unittest.main()
