"""排程判斷的測試（不需要遊戲或網路）。

跑法：python tests/test_schedule.py
"""
import datetime
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "src"))
import dst_gift_bot as bot


def state_with_gifts(n):
    """造一個「本週已有 n 件計時掉落」的 state。"""
    start, _ = bot.week_bounds()
    gifts = [{"time": start + 60 + i, "source": "tick", "key": i, "item": "X"} for i in range(n)]
    return {"ticks": 0, "gifts": gifts, "last_tick": 0, "item_count": 0}


EMPTY = state_with_gifts(0)
FULL = state_with_gifts(bot.WEEKLY_CAP)


def at(weekday, hour, minute=0):
    """以「本週」為基準造一個指定星期與時間的 datetime（本機時區）。"""
    base = datetime.datetime.now()
    monday = base - datetime.timedelta(days=base.weekday())
    return (monday + datetime.timedelta(days=weekday)).replace(
        hour=hour, minute=minute, second=0, microsecond=0)


class ScheduleTest(unittest.TestCase):
    def test_before_open_hour_is_idle(self):
        self.assertIsNone(bot.schedule_mode(EMPTY, at(0, 5, 59)))

    def test_daily_window(self):
        self.assertEqual(bot.schedule_mode(EMPTY, at(0, 6, 0)), "daily")
        self.assertEqual(bot.schedule_mode(EMPTY, at(2, 6, 9)), "daily")

    def test_daily_window_closes(self):
        self.assertIsNone(bot.schedule_mode(EMPTY, at(1, 6, 11)))

    def test_friday_runs_long(self):
        self.assertEqual(bot.schedule_mode(EMPTY, at(4, 6, 0)), "friday")
        self.assertEqual(bot.schedule_mode(EMPTY, at(4, 15, 30)), "friday")

    def test_friday_capped_falls_back_to_daily_window(self):
        # 已經 8/8 就不用掛長窗，但仍會在 06:00 開 10 分鐘拿每日禮物
        self.assertEqual(bot.schedule_mode(FULL, at(4, 6, 0)), "daily")
        self.assertIsNone(bot.schedule_mode(FULL, at(4, 12, 0)))

    def test_friday_stops_after_max_hours(self):
        cfg = bot._schedule_cfg()
        late = at(4, 6, 0) + datetime.timedelta(hours=float(cfg["friday_max_hours"]) + 1)
        self.assertIsNone(bot.schedule_mode(EMPTY, late))

    def test_friday_window_crosses_midnight(self):
        # 上限 20 小時時，週六凌晨 1 點仍在週五的長窗內
        sat_1am = at(5, 1, 0)
        self.assertEqual(bot.schedule_mode(EMPTY, sat_1am), "friday")

    def test_saturday_morning_returns_to_daily(self):
        self.assertEqual(bot.schedule_mode(EMPTY, at(5, 6, 2)), "daily")

    def test_other_days_do_not_run_long(self):
        self.assertIsNone(bot.schedule_mode(EMPTY, at(3, 9, 0)))   # 週四 09:00

    def test_next_window_is_six_am(self):
        now = at(0, 3, 0)
        wait = bot.seconds_to_next_window(now)
        self.assertAlmostEqual(wait, 3 * 3600, delta=2)

    def test_next_window_rolls_to_tomorrow(self):
        now = at(0, 9, 0)
        wait = bot.seconds_to_next_window(now)
        self.assertAlmostEqual(wait, 21 * 3600, delta=2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
