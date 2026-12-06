#!/usr/bin/env python3
"""盯盘 watchdog 单测: 去重/追加、叠加合并、状态跨日翻篇、降级计数、交易时段闸门、日报共享去重。

运行: python3 scripts/test_watchdog.py
"""
import json
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import watchdog  # noqa: E402


def _t(code, dr, cnt, price=10.0, name="测试股"):
    return {"stock_code": code, "stock_name": name, "direction": dr,
            "trades_count": cnt, "position_ratio": "9成以上", "price": price,
            "trade_date": "2026-09-17"}


class TestDecidePushes(unittest.TestCase):
    def test_new_op_pushed(self):
        pushed = {}
        new, known = watchdog.decide_pushes([_t("600371", "买入", 1)], pushed)
        self.assertEqual(len(new), 1)
        self.assertFalse(new[0][1])                      # 非追加
        self.assertEqual(known, [])
        self.assertEqual(pushed["600371"]["买入"], 1)     # 已记次数

    def test_same_count_suppressed(self):
        """次数不变 → 不推, 但进 known(消息里作台账展示, 不带 🆕)。"""
        pushed = {"600371": {"买入": 1}}
        new, known = watchdog.decide_pushes([_t("600371", "买入", 1)], pushed)
        self.assertEqual(new, [])
        self.assertEqual(len(known), 1)

    def test_count_growth_is_add(self):
        """盘中补量/回买: 次数增加 → 补推"追加"(盲区修正)。"""
        pushed = {"600371": {"买入": 1}}
        new, known = watchdog.decide_pushes([_t("600371", "买入", 2)], pushed)
        self.assertEqual(len(new), 1)
        self.assertTrue(new[0][1])
        self.assertEqual(known, [])
        self.assertEqual(pushed["600371"]["买入"], 2)

    def test_directions_independent(self):
        pushed = {"600371": {"买入": 2}}
        new, known = watchdog.decide_pushes([_t("600371", "卖出", 1)], pushed)
        self.assertEqual(len(new), 1)                    # 卖出首次出现, 与买入互不影响

    def test_count_never_regresses(self):
        pushed = {"600371": {"买入": 3}}
        watchdog.decide_pushes([_t("600371", "买入", 1)], pushed)
        self.assertEqual(pushed["600371"]["买入"], 3)


class TestMergePlayer(unittest.TestCase):
    def setUp(self):
        self.base = {"id": "900461598", "name": "大道可寻",
                     "p": [{"sn": "旧股", "sc": "000001", "cp": 1, "np": 1, "pr": 0, "rr": 0}],
                     "t": [{"td": "2026-09-16", "dr": "买入", "sn": "昨日股", "sc": "000002",
                            "tc": 1, "rr": "9成以上", "pr": 10.0, "_id": 7, "_k": "abc"},
                           {"td": "2026-09-17", "dr": "买入", "sn": "旧快照", "sc": "000003",
                            "tc": 1, "rr": "5成", "pr": 9.0, "_id": 8, "_k": "old"}],
                     "i": [{"sn": "推测"}]}
        self.positions = [{"stock_name": "万向德农", "stock_code": "600371",
                           "cost_price": 13.13, "current_price": 15.64,
                           "profit_ratio": 19.1, "position_ratio": 96.0}]
        self.today = [_t("600371", "买入", 1, 13.13)]

    def test_history_preserved_today_replaced(self):
        m = watchdog.merge_player(self.base, self.positions, self.today, "2026-09-17")
        tds = [x["td"] for x in m["t"]]
        self.assertEqual(tds, ["2026-09-17", "2026-09-16"])   # 新在前, 按日期倒序
        self.assertEqual(len(m["t"]), 2)                      # 旧的"今日"行被实时行替换
        self.assertEqual(m["t"][0]["sn"], "测试股")            # 今日行来自实时接口
        self.assertEqual(m["t"][1]["_k"], "abc")              # 历史 _k/_id 原样保留
        self.assertEqual(m["p"][0]["sn"], "万向德农")          # p 整体替换为实时持仓
        self.assertEqual(m["i"], [{"sn": "推测"}])             # i 无 DB 不重算, 保留底稿
        self.assertEqual((m["id"], m["name"]), ("900461598", "大道可寻"))


class TestStateRollover(unittest.TestCase):
    def test_date_mismatch_gives_fresh_state(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "st.json"
            f.write_text(json.dumps({"date": "2026-09-16", "pushed": {"x": {}},
                                     "fails": 3, "alerted": 1}), encoding="utf-8")
            st = watchdog.load_state("2026-09-17", f)
            self.assertEqual(st["date"], "2026-09-17")
            self.assertEqual(st["pushed"], {})
            self.assertEqual((st["fails"], st["alerted"]), (0, 0))

    def test_missing_file_gives_fresh_state(self):
        with tempfile.TemporaryDirectory() as td:
            st = watchdog.load_state("2026-09-17", Path(td) / "none.json")
            self.assertEqual(st, watchdog.fresh_state("2026-09-17"))


class TestNoStaleBaselineFetch(unittest.TestCase):
    """per-player JSON 已下线: 首轮不得再拉 Pages 底稿做 seed(09:26 9×3 次 404)。"""

    def test_first_cycle_never_fetches_per_player_pages(self):
        urls = []

        def fake_urlopen(url, *args, **kwargs):
            urls.append(str(url))
            raise AssertionError("不应再拉线上选手底稿")

        data = {zh: {"name": nm, "trades": [], "ok": True}
                for zh, nm in watchdog.WATCHED_PLAYERS}
        args = SimpleNamespace(dry_run=False)
        with unittest.mock.patch.object(watchdog, "fetch_all", return_value=data), \
             unittest.mock.patch.object(watchdog, "save_state"), \
             unittest.mock.patch.object(watchdog.urllib.request, "urlopen",
                                        side_effect=fake_urlopen):
            n = watchdog.run_cycle(args, watchdog.fresh_state("2026-09-17"),
                                   "2026-09-17", "/tmp/st.json", "/tmp/ch")

        self.assertEqual(n, 0)
        self.assertEqual(urls, [])


class TestTradingWindow(unittest.TestCase):
    def _dt(self, wd, hm):
        # 2026-09-14 是周一; 用任意周一构造
        return datetime(2026, 9, 14 + wd, int(hm[:2]), int(hm[2:]))

    def test_boundaries(self):
        # AQ4=A: 起点改为 09:26（>= 闭区间），开盘冲刺闸门另由 TestWindowGates 锁死
        self.assertTrue(watchdog.in_trading_window(self._dt(0, "0926")))
        self.assertTrue(watchdog.in_trading_window(self._dt(0, "1505")))
        self.assertFalse(watchdog.in_trading_window(self._dt(0, "0925")))
        self.assertFalse(watchdog.in_trading_window(self._dt(0, "1506")))
        self.assertFalse(watchdog.in_trading_window(self._dt(5, "1000")))   # 周六
        self.assertFalse(watchdog.in_trading_window(self._dt(6, "1000")))   # 周日

    def test_lunch_break_excluded(self):
        """午休 11:30-13:00 不开机(2026-09-18 用户拍板): 期间无成交, 空烧 runner。"""
        self.assertFalse(watchdog.in_trading_window(self._dt(0, "1130")))
        self.assertFalse(watchdog.in_trading_window(self._dt(0, "1200")))
        self.assertFalse(watchdog.in_trading_window(self._dt(0, "1259")))
        self.assertTrue(watchdog.in_trading_window(self._dt(0, "1301")))    # 13:00 复盘开盘
        self.assertTrue(watchdog.in_trading_window(self._dt(0, "1100")))    # 午休前正常


class TestVisibilityPath(unittest.TestCase):
    def test_state_path_points_at_tracked_file(self):
        """回归(2026-09-18): STATE 曾多拼一层 jiarenmens → CI 解析到不存在的路径,
        隐藏选手从不被识别(每班白拉), 可见性状态也从未被持久化。"""
        repo = Path(__file__).resolve().parents[2]
        # watchdog_state.py（日报去重模块）已随日报下线删除；
        # 这里改为断言**在跑的**常量 watchdog.STATE_FILE，保住原回归意图。
        self.assertEqual(Path(watchdog.STATE_FILE),
                         repo / "jiarenmens" / "data" / ".watchdog_state.json")
        import src.utils.visibility as vis
        self.assertEqual(vis.STATE,
                         repo / "jiarenmens" / "data" / "player_visibility.json")
        self.assertTrue(vis.STATE.exists())


class TestBuildMessage(unittest.TestCase):
    def test_full_list_format(self):
        """全员列表格式(快报同款): 有新操作出卡并标 🆕, 块间空行, 无操作归 💤, 隐藏归 🔇。"""
        t_a = _t("600371", "买入", 1)
        t_b = _t("000002", "买入", 1)
        data = {"900456476": {"name": "狼之行一", "ok": True, "trades": [t_a], "positions": []},
                "900458047": {"name": "点火的佩斯", "ok": True, "trades": [t_b], "positions": []},
                "900240956": {"name": "股得猫咛", "ok": True, "trades": [], "positions": []}}
        # 隐藏号样例从在册名单里任取一位(build_message 只渲染名单成员): 900438148、900439290
        # 两任固定样例已随名单移出而失效, 改为动态取, 名单再变不用改这里。
        hid_zh, hid_nm = next((z, n) for z, n in watchdog.WATCHED_PLAYERS if z not in data)
        data[hid_zh] = {"name": hid_nm, "hidden": True}
        new_mark = {"900456476": {id(t_a): False}}   # 只有甲有本轮新增
        msg = watchdog.build_message("2026-09-18", "10:00", data, new_mark, {})
        lines = msg.splitlines()
        i_a = next(i for i, l in enumerate(lines) if "狼之行一" in l)
        i_b = next(i for i, l in enumerate(lines) if "点火的佩斯" in l)
        self.assertEqual(lines[i_b - 1], "", "选手块之间必须有空行")
        self.assertIn("🆕", lines[i_a], "有本轮新增的选手名应标 🆕")
        self.assertNotIn("🆕", lines[i_b], "无新增的选手不标 🆕")
        self.assertTrue(any("🆕" in l and "买入" in l for l in lines[i_a:i_b]))
        self.assertTrue(any("💤 今日暂无操作" in l and "股得猫咛" in l for l in lines))
        self.assertTrue(any("🔇 隐藏号今日暂无操作" in l and hid_nm in l for l in lines))

    def test_hidden_player_with_trades_renders(self):
        """隐藏号调仓走流水通道(2026-11-07): 有当日操作时正常出卡带 🔇 角标,
        不进"暂无操作"脚注; 无 positions 也不叠页。"""
        t_h = {"stock_code": "600838", "stock_name": "上海九百", "direction": "买入",
               "trades_count": 1, "position_ratio": "9成以上", "price": 12.06}
        # 隐藏号样例从在册名单里动态取一位(固定样例 900438148/900439290 已先后随名单移出失效)
        hid_zh, hid_nm = next((z, n) for z, n in watchdog.WATCHED_PLAYERS if z != "900240956")
        data = {hid_zh: {"name": hid_nm, "hidden": True, "ok": True, "trades": [t_h]},
                "900240956": {"name": "股得猫咛", "ok": True, "trades": [], "positions": []}}
        new_mark = {hid_zh: {id(t_h): False}}
        msg = watchdog.build_message("2026-11-07", "10:00", data, new_mark, {})
        lines = msg.splitlines()
        i_h = next(i for i, l in enumerate(lines) if hid_nm in l)
        self.assertIn("🔇", lines[i_h], "隐藏号出卡带 🔇 角标")
        self.assertIn("🆕", lines[i_h])
        self.assertTrue(any("买入" in l and "上海九百" in l for l in lines[i_h:i_h+3]))
        self.assertFalse(any("🔇 隐藏号今日暂无操作" in l for l in lines),
                         "隐藏号有操作时不应出现在脚注")

    def test_fetch_hidden_trades_aggregates(self):
        """relocate 流水聚合: 同 (code,方向) 多笔→trades_count 累加, 价格取该方向最新一笔,
        非当日行剔除; 产出与 detail tradeSummary 同形。"""
        rows = [
            {"bizDate": 20261107, "relocateTime": "2026-11-07 10:01:18", "stkCode": "000530",
             "stkName": "冰山冷热", "bsMark": "B", "relocatePrice": "8.710", "positionRatio": "2成"},
            {"bizDate": 20261107, "relocateTime": "2026-11-07 09:47:54", "stkCode": "000530",
             "stkName": "冰山冷热", "bsMark": "B", "relocatePrice": "8.600", "positionRatio": "1成以下"},
            {"bizDate": 20261107, "relocateTime": "2026-11-07 09:49:20", "stkCode": "000530",
             "stkName": "冰山冷热", "bsMark": "S", "relocatePrice": "8.910", "positionRatio": "1成以下"},
            {"bizDate": 20261106, "relocateTime": "2026-11-06 14:00:00", "stkCode": "000530",
             "stkName": "冰山冷热", "bsMark": "B", "relocatePrice": "9.010", "positionRatio": "1成以下"},
        ]
        with unittest.mock.patch.object(watchdog, "_call_api", return_value={"pages": rows}):
            out = watchdog.fetch_hidden_trades("u", "z", "20261107")
        by = {(t["stock_code"], t["direction"]): t for t in out}
        self.assertEqual(by[("000530", "买入")]["trades_count"], 2)
        self.assertEqual(by[("000530", "买入")]["price"], 8.710)   # 首见=最新一笔
        self.assertEqual(by[("000530", "买入")]["position_ratio"], "2成")  # 最新档位先占位
        self.assertEqual(by[("000530", "卖出")]["trades_count"], 1)
        self.assertEqual(len(out), 2, "昨日行不入当日聚合")


class TestCostSegment(unittest.TestCase):
    """2026-12-03 推送带持仓成本: cbj=东财 App 成本价(摊薄口径); 清仓后接口清零 →
    卖出回溯当日状态里上一班的成本快照; 隐藏号无持仓数据不猜。"""

    @staticmethod
    def _pos(code, cbj, rate="97.300333", yk=-4.56, hold=97):
        return {"stock_code": code, "cost_price": cbj, "profit_ratio": yk,
                "position_ratio": hold, "position_rate_detail": rate}

    ZERO = {"stock_code": "002122", "cost_price": 0.0, "profit_ratio": 0.0,
            "position_ratio": 0, "position_rate_detail": "0.000000"}

    def test_持仓中_买入行带成本现仓浮盈(self):
        seg = watchdog.cost_segment(_t("600410", "买入", 1, price=26.19), [self._pos("600410", 26.194)], None)
        self.assertEqual(seg, "，持仓成本 26.194(现仓 97.3%，浮盈 -4.56%)")

    def test_部分卖出_用剩余仓位的成本(self):
        pos = self._pos("600103", 5.266, "19.079367", -32.78, 19)
        seg = watchdog.cost_segment(_t("600103", "卖出", 1), [pos], None)
        self.assertEqual(seg, "，持仓成本 5.266(现仓 19.1%，浮盈 -32.78%)")

    def test_仓位精确值缺失_退回整数档(self):
        pos = {"stock_code": "600410", "cost_price": 26.194, "profit_ratio": -4.56, "position_ratio": 97.0}
        self.assertIn("现仓 97.0%", watchdog.cost_segment(_t("600410", "买入", 1), [pos], None))

    def test_清仓卖出_用上一班快照算这一笔(self):
        seg = watchdog.cost_segment(_t("002122", "卖出", 1, price=3.60), [self.ZERO], {"cbj": 4.110})
        self.assertEqual(seg, "，清仓(成本 4.110，这笔 -12.4%)")

    def test_清仓卖出_无快照只标已清仓(self):
        self.assertEqual(watchdog.cost_segment(_t("002122", "卖出", 1, price=3.60), [], None), "，已清仓")

    def test_隐藏号无持仓数据_不猜(self):
        self.assertEqual(watchdog.cost_segment(_t("002122", "卖出", 1, price=3.60), None, None), "")

    def test_状态快照_只记有仓位的行(self):
        st = watchdog.fresh_state("2026-12-03")
        watchdog.record_costs(st, {"900329307": {"name": "x", "ok": True, "trades": [], "positions": [
            self._pos("600410", 26.194), self.ZERO]}})
        self.assertEqual(st["cost"], {"900329307": {"600410": {"cbj": 26.194}}})
        # 下一班该票清仓: 零仓尾仓不得覆盖上一班成本
        watchdog.record_costs(st, {"900329307": {"ok": True, "trades": [], "positions": [
            dict(self.ZERO, stock_code="600410")]}})
        self.assertEqual(st["cost"]["900329307"]["600410"], {"cbj": 26.194})

    def test_拉取失败的班不记快照(self):
        st = watchdog.fresh_state("2026-12-03")
        watchdog.record_costs(st, {"900329307": {"ok": False, "positions": [self._pos("600410", 26.194)]}})
        self.assertEqual(st["cost"], {})

    def test_上线首班_旧缓存状态无cost键不炸(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "st.json"
            f.write_text(json.dumps({"date": "2026-12-03", "pushed": {}, "fails": 0, "alerted": 0}),
                         encoding="utf-8")
            self.assertEqual(watchdog.load_state("2026-12-03", f)["cost"], {})

    def test_消息里每笔调仓带成本尾巴(self):
        t_buy, t_sell = _t("600410", "买入", 1, price=26.19), _t("002122", "卖出", 1, price=3.60)
        data = {"900456476": {"name": "狼之行一", "ok": True, "trades": [t_sell, t_buy],
                              "positions": [self._pos("600410", 26.194), self.ZERO]}}
        msg = watchdog.build_message("2026-12-03", "09:56", data,
                                     {"900456476": {id(t_sell): False, id(t_buy): False}}, {},
                                     {"900456476": {"002122": {"cbj": 4.110}}})
        self.assertTrue(any("卖出" in l and "清仓(成本 4.110，这笔 -12.4%)" in l for l in msg.splitlines()))
        self.assertTrue(any("买入" in l and "持仓成本 26.194(现仓 97.3%，浮盈 -4.56%)" in l
                            for l in msg.splitlines()))

    def test_同票先卖后买_持仓成本只标一次(self):
        """月儿兰 12-03 实况: 华东重机当天既有卖出(4成)又有买入(1成), 两行是同一个仓位。"""
        t_sell, t_buy = _t("002685", "卖出", 1, price=7.51), _t("002685", "买入", 1, price=7.50)
        pos = self._pos("002685", 5.749, "11.504364", 30.63, 12)
        data = {"900293400": {"name": "月儿兰", "ok": True, "trades": [t_sell, t_buy], "positions": [pos]}}
        msg = watchdog.build_message("2026-12-03", "15:01", data, {}, {}, {})
        lines = [l for l in msg.splitlines() if "002685" in l]   # 两条调仓行(卡片标题行不含票代码)
        self.assertEqual(len(lines), 2)
        self.assertEqual(sum("持仓成本 5.749" in l for l in lines), 1, "同一仓位不重复标成本")
        self.assertIn("持仓成本", lines[0])            # 首次出现的那行带成本


class TestHolidayCalendar(unittest.TestCase):
    """交易日历: 单一数据源=前端 tradingCalendar.js(上交所通知), 运行时解析。"""

    def test_parse_holidays_extracts_year_sets(self):
        js = ("const HOLIDAYS_2026 = new Set([\n"
              "  '2026-01-01', // 元旦\n"
              "  '2026-10-01', '2026-10-02', // 国庆\n"
              "])\nconst COVERAGE_YEAR = 2026")
        hol = watchdog.parse_holidays(js)
        self.assertEqual(hol, {2026: {"2026-01-01", "2026-10-01", "2026-10-02"}})

    def test_parse_garbage_gives_empty(self):
        self.assertEqual(watchdog.parse_holidays("不是日历"), {})

    def test_real_calendar_holidays_blocked(self):
        """真实日历: 09-25 中秋(周五)、10-01 国庆休市; 09-18、10-08 开市。"""
        f = lambda s: watchdog.is_trading_day(datetime.strptime(s, "%Y-%m-%d").date())
        self.assertFalse(f("2026-09-25"))   # 中秋(周五)
        self.assertFalse(f("2026-10-01"))   # 国庆(周四)
        self.assertFalse(f("2026-10-06"))   # 国庆(周二)
        self.assertTrue(f("2026-09-18"))    # 周五开市
        self.assertTrue(f("2026-10-08"))    # 节后首个交易日(周四)

    def test_out_of_coverage_falls_back_to_weekday(self):
        """未收录年份退回周末近似(与前端同语义), 不猜测。"""
        self.assertTrue(watchdog.is_trading_day(datetime(2027, 1, 4).date()))   # 周一
        self.assertFalse(watchdog.is_trading_day(datetime(2027, 1, 2).date()))  # 周六


class TestIncrementKeyMigration(unittest.TestCase):
    """增量键换算法的上线第一班: 历史 seen 只有旧键, 不得把历史操作判新增。"""

    def test_叠加文件今日行带同源增量键(self):
        from src.utils.trade_key import trade_keys
        base = {"id": "900461598", "name": "大道可寻", "p": [], "t": [], "i": []}
        m = watchdog.merge_player(base, [], [_t("600371", "买入", 1, 13.13)], "2026-09-17")
        row = m["t"][0]
        self.assertIn("_k", row)
        self.assertIn("_k_legacy", row)
        exp_new, exp_old = trade_keys(_t("600371", "买入", 1, 13.13), "900461598")
        self.assertEqual((row["_k"], row["_k_legacy"]), (exp_new, exp_old))

    # 注: 原 test_历史seen只有旧键时日报不标新增 / test_真正的新操作仍标新增
    # 测的是 notify_daily._trade_line(日报随 P2 下线), 随模块一并移除;
    # merge_player 的增量键语义仍由上方 test_叠加文件今日行带同源增量键 覆盖。


class TestWindowGates(unittest.TestCase):
    """AQ4=A: WINDOW_START="0926" 是唯一真源(>= 闭区间), 开盘冲刺闸门保持 0930–0935。"""

    def _dt(self, hm):
        return datetime(2026, 11, 13, int(hm[:2]), int(hm[2:]),
                        tzinfo=ZoneInfo("Asia/Shanghai"))

    def test_0926_in_window(self):
        self.assertEqual(watchdog.WINDOW_START, "0926")
        self.assertTrue(watchdog.in_trading_window(self._dt("0926")))
        self.assertFalse(watchdog.in_trading_window(self._dt("0925")))

    def test_0930_sprint_gate_unchanged(self):
        import inspect
        src = inspect.getsource(watchdog.main)
        self.assertIn('"0930" <= hm <= "0935"', src)
        self.assertIn('default="0935"', src)


class TestFlashSecondPageSameDayOnly(unittest.TestCase):
    """PRD-Q5=C 例外: flash 仍拉 2 页 HTTP, 但历史 40 条不进推送口径。"""

    def test_第二页仅当日增量(self):
        date = "2026-11-13"
        hist = [{"stock_code": str(600000 + i), "direction": "买入",
                 "trades_count": 1, "trade_date": "2026-11-12"} for i in range(40)]
        today = [{"stock_code": "600371", "direction": "买入",
                  "trades_count": 1, "trade_date": date}]
        with unittest.mock.patch.object(watchdog.visibility, "is_hidden",
                                        return_value=False), \
             unittest.mock.patch.object(watchdog, "crawl_player_all_data",
                                        return_value=({"api_ok": True}, [], hist + today)):
            out = watchdog.fetch_all([("900456476", "狼之行一")], date)
        got = out["900456476"]["trades"]
        self.assertEqual(len(got), 1, "历史 40 条必须被当日过滤掉")
        self.assertEqual(got[0]["stock_code"], "600371")
        self.assertTrue(all(t["trade_date"] == date for t in got))


if __name__ == "__main__":
    unittest.main(verbosity=2)

class TestStateAtomicWrite(unittest.TestCase):
    """2026-11-17 复核 P1-5: 状态非原子写 → 截断 → 已推集合丢失 → 全量重推钉钉。"""

    def test_save_state_原子写_无tmp残留且可回读(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "st.json"
            st = watchdog.fresh_state("2026-11-17")
            st["pushed"]["900456476"] = {"600000": {"买入": 1}}
            watchdog.save_state(st, f)
            self.assertFalse(Path(str(f) + ".tmp").exists(), "不得残留 .tmp")
            self.assertEqual(watchdog.load_state("2026-11-17", f)["pushed"],
                             {"900456476": {"600000": {"买入": 1}}})

    def test_save_state_新建目录也能写(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "nested" / "st.json"
            watchdog.save_state(watchdog.fresh_state("2026-11-17"), f)
            self.assertTrue(f.exists())

    def test_截断状态文件退化为全新状态_不抛错(self):
        with tempfile.TemporaryDirectory() as td:
            f = Path(td) / "st.json"
            f.write_text('{"date":"2026-11-17","pushed":{"900456476"', encoding="utf-8")
            st = watchdog.load_state("2026-11-17", f)
            self.assertEqual(st["pushed"], {})
            self.assertEqual(st["date"], "2026-11-17")
