"""观察池出池规则：最近入选距今超过 N 个交易日则出池（N 见 rule_config screening.watchlist）。

依据（2026-12-18 盘中实测）：只有"当天刚被选中"的股票能持续拿到行情（13/13），
隔 1 天降到 2/6，2–3 天 1/11，4 天以上 0/16；而池子只进不出，已涨到 144 只。
规则只依赖 last_selected_date 与交易日历，不看价格、阶段或评分。
"""

import unittest
from datetime import date

from screening import watchlist as wl

# 2026-10 深交所官方日历的休市日（2026-12-21 从本机缓存核对）：国庆 10-01..10-07，其余为周末。
# 10-08（周四）已经开市——不要凭印象把假期写长一天。
HOLIDAYS = {date(2026, 10, d) for d in range(1, 8)}


def is_open(d: date):
    if d.weekday() >= 5 or d in HOLIDAYS:
        return False
    return True


def _item(code, last):
    return {"code": code, "last_selected_date": last, "phase": "WATCHING"}


class TradingDaysSinceTests(unittest.TestCase):
    def test_counts_only_open_days_after_the_selected_day(self):
        # 周一入选 → 周二 1、周三 2、周四 3、周五 4
        self.assertEqual(wl.trading_days_since("2026-12-14", date(2026, 12, 14), is_open), 0)
        self.assertEqual(wl.trading_days_since("2026-12-14", date(2026, 12, 15), is_open), 1)
        self.assertEqual(wl.trading_days_since("2026-12-14", date(2026, 12, 17), is_open), 3)
        self.assertEqual(wl.trading_days_since("2026-12-14", date(2026, 12, 18), is_open), 4)

    def test_weekend_does_not_count(self):
        # 周五入选，周一才是第 1 个交易日
        self.assertEqual(wl.trading_days_since("2026-12-11", date(2026, 12, 13), is_open), 0)
        self.assertEqual(wl.trading_days_since("2026-12-11", date(2026, 12, 14), is_open), 1)

    def test_a_long_holiday_does_not_age_the_pool(self):
        # 9-30（周三）入选，国庆休市 10-01..10-07：10-08（周四）才是第 1 个交易日，10-09 是第 2 个。
        # 若错用"工作日"，10-09 会被数成第 7 个，整池被误杀。
        self.assertEqual(wl.trading_days_since("2026-09-30", date(2026, 10, 7), is_open), 0)
        self.assertEqual(wl.trading_days_since("2026-09-30", date(2026, 10, 8), is_open), 1)
        self.assertEqual(wl.trading_days_since("2026-09-30", date(2026, 10, 9), is_open), 2)

    def test_the_same_span_counted_as_weekdays_would_be_wrong(self):
        weekdays = lambda d: d.weekday() < 5
        self.assertEqual(wl.trading_days_since("2026-09-30", date(2026, 10, 9), weekdays), 7)   # 错：整池误杀
        self.assertEqual(wl.trading_days_since("2026-09-30", date(2026, 10, 9), is_open), 2)    # 对

    def test_unavailable_calendar_returns_none(self):
        self.assertIsNone(wl.trading_days_since("2026-12-14", date(2026, 12, 18), lambda d: None))

    def test_bad_or_missing_date_returns_none(self):
        for bad in (None, "", "not-a-date", 20261214):
            with self.subTest(bad=bad):
                self.assertIsNone(wl.trading_days_since(bad, date(2026, 12, 18), is_open))

    def test_a_date_in_the_future_is_not_negative_age(self):
        self.assertEqual(wl.trading_days_since("2026-12-20", date(2026, 12, 18), is_open), 0)


class PruneStaleTests(unittest.TestCase):
    TODAY = date(2026, 12, 18)          # 周五

    def _prune(self, items, **kw):
        kw.setdefault("is_open", is_open)
        return wl.prune_stale_watchlist_state(items, self.TODAY, max_trading_days=3, **kw)

    def test_boundary_three_trading_days_is_kept_four_is_dropped(self):
        items = {"keep3": _item("keep3", "2026-12-15"),      # 周二入选，到周五：周三1 周四2 周五3
                 "drop4": _item("drop4", "2026-12-14")}      # 周一入选，到周五：周二1 周三2 周四3 周五4
        kept, dropped = self._prune(items)
        self.assertEqual(sorted(kept), ["keep3"])
        self.assertEqual(sorted(dropped), ["drop4"])

    def test_selected_today_or_yesterday_is_kept(self):
        items = {"a": _item("a", "2026-12-18"), "b": _item("b", "2026-12-17")}
        kept, dropped = self._prune(items)
        self.assertEqual(sorted(kept), ["a", "b"])
        self.assertEqual(dropped, {})

    def test_missing_date_is_dropped(self):
        items = {"old": {"code": "old", "phase": "WATCHING"}, "none": _item("none", None)}
        kept, dropped = self._prune(items)
        self.assertEqual(kept, {})
        self.assertEqual(sorted(dropped), ["none", "old"])

    def test_holdings_and_todays_candidates_are_never_dropped(self):
        items = {"held": _item("held", "2026-01-05"), "picked": _item("picked", "2026-01-05"),
                 "stale": _item("stale", "2026-01-05")}
        kept, dropped = self._prune(items, keep_codes={"held", "picked"})
        self.assertEqual(sorted(kept), ["held", "picked"])
        self.assertEqual(sorted(dropped), ["stale"])

    def test_unavailable_calendar_drops_nothing(self):
        items = {"x": _item("x", "2026-01-05"), "y": {"code": "y"}}
        kept, dropped = self._prune(items, is_open=lambda d: None)
        self.assertEqual(sorted(kept), ["x", "y"])
        self.assertEqual(dropped, {})

    def test_unparseable_date_with_a_working_calendar_is_dropped(self):
        kept, dropped = self._prune({"z": _item("z", "garbage")})
        self.assertEqual(kept, {})
        self.assertEqual(sorted(dropped), ["z"])

    def test_zero_or_negative_limit_disables_the_rule(self):
        items = {"x": _item("x", "2020-01-01")}
        for n in (0, -1, None):
            with self.subTest(n=n):
                kept, dropped = wl.prune_stale_watchlist_state(items, self.TODAY, max_trading_days=n, is_open=is_open)
                self.assertEqual(sorted(kept), ["x"])
                self.assertEqual(dropped, {})

    def test_kept_items_are_not_modified(self):
        original = _item("a", "2026-12-17")
        kept, _ = self._prune({"a": original})
        self.assertIs(kept["a"], original)


class PartialCalendarTests(unittest.TestCase):
    TODAY = date(2026, 12, 18)

    def test_a_gap_in_the_calendar_keeps_the_entry_instead_of_guessing(self):
        """日历只缓存了部分月份：区间内某天查不到，无法确知年龄，保守保留而不是误杀。"""
        def patchy(d):
            return None if d.month == 11 else is_open(d)
        items = {"x": _item("x", "2026-11-20")}          # 区间跨越 11 月（查不到）
        kept, dropped = wl.prune_stale_watchlist_state(items, self.TODAY, max_trading_days=3, is_open=patchy)
        self.assertEqual(sorted(kept), ["x"])
        self.assertEqual(dropped, {})

    def test_the_entry_is_judged_normally_when_its_range_is_fully_covered(self):
        def patchy(d):
            return None if d.month == 11 else is_open(d)
        items = {"x": _item("x", "2026-12-01")}          # 区间只在 12 月（查得到）：12-02..12-18 远超 3
        kept, dropped = wl.prune_stale_watchlist_state(items, self.TODAY, max_trading_days=3, is_open=patchy)
        self.assertEqual(kept, {})
        self.assertEqual(sorted(dropped), ["x"])


class PruneDoesNotChangeTheSurvivorsTests(unittest.TestCase):
    """出池只能减少行：留下来的股票，状态机输出必须与不剔除时逐项相同。"""

    def test_survivor_rows_are_identical_with_and_without_pruning(self):
        from datetime import datetime
        import a_share_daily_screen as screen
        from test_risk_policy import STATS, _breakout_enriched, _watchlist_item
        now = datetime(2026, 12, 18, 10, 5)
        prev = lambda c, last: {"code": c, "phase": "WATCHING", "confirm_count": 0, "trigger_price": 12.0,
                                "no_chase_price": 12.3, "buy_zone": "11.8-12.1", "invalid": 11.6,
                                "no_chase": ">12.3不追", "industry": "半导体", "structure": "突破前观察",
                                "reason": "合成", "last_selected_date": last}
        previous = {"600401": prev("600401", "2026-12-17"), "600402": prev("600402", "2026-12-10"),
                    "600403": prev("600403", "2026-12-15")}
        new = [_watchlist_item("600301")]
        enriched = {"600301": _breakout_enriched("600301")}
        risk = {c: "clean" for c in ("600301", "600401", "600402", "600403")}
        full, _ = screen.evaluate_watchlist_breakout_states(new, enriched, STATS, None, previous, now, risk_map=risk)
        kept, dropped = wl.prune_stale_watchlist_state(
            previous, now.date(), max_trading_days=3, is_open=is_open, keep_codes={"600301"})
        pruned, _ = screen.evaluate_watchlist_breakout_states(new, enriched, STATS, None, kept, now, risk_map=risk)
        self.assertEqual(sorted(dropped), ["600402"])
        self.assertEqual({r["code"] for r in pruned}, {r["code"] for r in full} - {"600402"})
        by = lambda rows: {r["code"]: r for r in rows}
        for code, row in by(pruned).items():
            self.assertEqual(row, by(full)[code], code)


class CalendarAdapterTests(unittest.TestCase):
    """trading_calendar_is_open：只读本地缓存，不联网；过去日期允许过期缓存。"""

    def setUp(self):
        import tempfile
        from pathlib import Path
        from tools.data_sources.cache import JsonCache
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cache = JsonCache("szse_calendar", path=Path(self.tmp.name) / "cal.json")
        rows = [{"date": f"2026-10-{d:02d}", "is_open": is_open(date(2026, 10, d))} for d in range(1, 32)]
        self.cache.set(self.cache.key({"year": 2026, "month": 10}), {"rows": rows}, ttl=60, data_date="2026-10")
        wl._CALENDAR_CACHE = self.cache
        self.addCleanup(lambda: setattr(wl, "_CALENDAR_CACHE", None))

    def _expire(self):
        import time
        entry = self.cache._read_disk()
        for v in entry.values():
            # 有效期按 stored_at + ttl 判断（调用方传了 ttl 时会覆盖 expires_at），所以要把写入时间改旧
            v["stored_at"] = time.time() - 30 * 24 * 3600
            v["expires_at"] = time.time() - 23 * 24 * 3600
        import json
        self.cache.path.write_text(json.dumps(entry), encoding="utf-8")
        self.cache._load()

    def test_reads_the_cached_month(self):
        today = date(2026, 10, 20)
        self.assertIs(wl.trading_calendar_is_open(date(2026, 10, 5), today=today), False)
        self.assertIs(wl.trading_calendar_is_open(date(2026, 10, 8), today=today), True)

    def test_a_month_that_is_not_cached_is_unavailable(self):
        self.assertIsNone(wl.trading_calendar_is_open(date(2026, 11, 3), today=date(2026, 12, 1)))

    def test_expired_entries_still_answer_for_past_dates(self):
        self._expire()
        self.assertIs(wl.trading_calendar_is_open(date(2026, 10, 5), today=date(2026, 12, 21)), False)
        self.assertIs(wl.trading_calendar_is_open(date(2026, 10, 8), today=date(2026, 12, 21)), True)

    def test_expired_entries_do_not_answer_for_today_or_the_future(self):
        self._expire()
        self.assertIsNone(wl.trading_calendar_is_open(date(2026, 10, 8), today=date(2026, 10, 8)))
        self.assertIsNone(wl.trading_calendar_is_open(date(2026, 10, 9), today=date(2026, 10, 8)))

    def test_it_never_touches_the_network(self):
        import socket
        from unittest import mock
        with mock.patch.object(socket.socket, "connect", side_effect=AssertionError("network")):
            self.assertIsNone(wl.trading_calendar_is_open(date(2027, 1, 4), today=date(2026, 12, 21)))
            self.assertIs(wl.trading_calendar_is_open(date(2026, 10, 8), today=date(2026, 12, 21)), True)


class AsymmetricCalendarTests(unittest.TestCase):
    """真实适配器对"今天"严格、对过去宽松：缓存刚过期或在月初时两者会给出相反的答案。
    出池判断不能依赖"今天能不能查到"这类探针。"""

    def test_today_unavailable_but_the_past_is_known_still_judges_by_age(self):
        today = date(2026, 12, 18)
        known = lambda d: None if d >= today else is_open(d)        # 今天查不到，过去都查得到
        items = {"old": _item("old", "2026-12-14"), "new": _item("new", "2026-12-16")}
        kept, dropped = wl.prune_stale_watchlist_state(items, today, max_trading_days=3, is_open=known)
        # 区间含"今天"：算不出年龄 → 保守保留（今天自身不在 12-14 之后的已知区间内）
        self.assertEqual(sorted(kept), ["new", "old"])
        self.assertEqual(dropped, {})

    def test_the_first_day_of_a_month_does_not_flip_the_decision(self):
        today = date(2026, 12, 1)                                    # 月初；11 月缓存仍在
        items = {"stale": _item("stale", "2026-11-20"), "fresh": _item("fresh", "2026-11-27")}
        kept, dropped = wl.prune_stale_watchlist_state(items, today, max_trading_days=3, is_open=is_open)
        self.assertEqual(sorted(dropped), ["stale"])                 # 11-20 → 12-01 远超 3 个交易日
        self.assertEqual(sorted(kept), ["fresh"])                    # 11-27(周五) → 12-01(周二)=2

    def test_one_entry_with_an_unknown_range_does_not_block_the_others(self):
        today = date(2026, 12, 18)
        patchy = lambda d: None if d.month == 11 else is_open(d)
        items = {"gap": _item("gap", "2026-11-20"), "stale": _item("stale", "2026-12-01")}
        kept, dropped = wl.prune_stale_watchlist_state(items, today, max_trading_days=3, is_open=patchy)
        self.assertEqual(sorted(kept), ["gap"])                      # 区间含 11 月 → 保守保留
        self.assertEqual(sorted(dropped), ["stale"])                 # 区间只在 12 月 → 正常判过期


class PipelineWiringTests(unittest.TestCase):
    """端到端：run_screening_core 在并入结果与核验公告之前剔除过期的老股票。"""

    def _run(self, prior_items, *, holdings=(), calendar=None):
        from unittest.mock import patch
        import a_share_daily_screen as screen
        import testing_fixtures as fx
        from test_watchlist_announcement_coverage import watchlist_row

        current = "600301"
        codes = [current] + list(prior_items)
        prices = [fx.make_enriched(c, "测试", price=12.1) for c in codes]
        env = fx.SyntheticEnvironment(
            prices, risk_by_code={c: "clean" for c in codes},
            breakout_state={"date": "2026-10-02", "items": prior_items},
        )
        requested = []
        real = None
        with env.active(), patch.object(screen, "build_watchlist", return_value=[watchlist_row(current)]), \
                patch.object(screen, "low_open_wash_rows", return_value=[]), \
                patch.object(screen, "load_holding_codes", return_value=set(holdings)), \
                patch.object(screen, "trading_calendar_is_open", calendar or (lambda d: d.weekday() < 5)):
            result = screen.run_screening_core(
                screen.ScreeningParams(modes=frozenset({"watchlist"}), workers=1, top=50),
                screen.ScreeningHooks(),
            )
        return result

    @staticmethod
    def _old(code, last):
        return {"code": code, "trigger_price": 12.0, "no_chase": ">12.3不追", "last_selected_date": last}

    def test_expired_stocks_leave_the_watchlist_and_the_announcement_check(self):
        # 夹具时间 2026-10-02（周五）：10-01 入选 → 年龄 1 保留；09-25（周五）→ 年龄 5 出池
        result = self._run({"600302": self._old("600302", "2026-10-01"),
                            "600303": self._old("600303", "2026-09-25")})
        codes = {r["code"] for r in result["watchlist"]}
        self.assertEqual(codes, {"600301", "600302"})
        self.assertNotIn("600303", result["announcement_risk_map"])
        self.assertTrue(any("观察池出池：1 只" in w for w in result["warnings"]), result["warnings"])

    def test_a_registered_holding_is_never_expired(self):
        result = self._run({"600303": self._old("600303", "2026-09-25")}, holdings={"600303"})
        self.assertIn("600303", {r["code"] for r in result["watchlist"]})

    def test_unavailable_calendar_expires_nothing(self):
        result = self._run({"600303": self._old("600303", "2026-09-25")}, calendar=lambda d: None)
        self.assertIn("600303", {r["code"] for r in result["watchlist"]})
        self.assertFalse(any("观察池出池" in w for w in result["warnings"]))

    def test_the_rule_can_be_switched_off_in_the_shared_config(self):
        from unittest.mock import patch
        import a_share_daily_screen as screen
        with patch.dict(screen.SCREENING_CONFIG["watchlist"], {"max_stale_trading_days": 0}):
            result = self._run({"600303": self._old("600303", "2026-09-25")})
        self.assertIn("600303", {r["code"] for r in result["watchlist"]})


if __name__ == "__main__":
    unittest.main()
