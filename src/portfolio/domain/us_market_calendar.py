"""美股（NYSE/Nasdaq）官方交易日历与半日市（Early Close）规则模块。

零外部第三方依赖，严格遵循 NYSE/Nasdaq 官方休市与提前收盘制度：
- 休市日：周末 + 10 个美股法定休市日（含周末顺延/提前补休规则）+ 特殊历史休市日；
- 半日市（常规盘 13:00 ET 收盘、盘后 17:00 ET 结束）：感恩节次日（黑五）、平安夜（周一至周四）、独立日前一日（7/3 周一至周四）。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date, time, timedelta
from functools import lru_cache
from typing import Any, Dict, List, Optional

# 特殊非周期性美股全天休市日（如总统国葬等）
SPECIAL_MARKET_CLOSURES: Dict[date, str] = {
    date(2025, 1, 9): "前总统卡特国葬休市",
}

# 美联储 FOMC 利率决议公布日（每年 8 次议息会议第二天，官方日程）
FOMC_DECISION_DATES: Dict[int, tuple[tuple[int, int], ...]] = {
    2025: (
        (1, 29), (3, 19), (5, 7), (6, 18),
        (7, 30), (9, 17), (10, 29), (12, 10),
    ),
    2026: (
        (1, 28), (3, 18), (4, 29), (6, 17),
        (7, 29), (9, 16), (10, 28), (12, 9),
    ),
    2027: (
        (1, 27), (3, 17), (4, 28), (6, 9),
        (7, 28), (9, 22), (11, 3), (12, 15),
    ),
}

# 美国劳工统计局 (BLS) CPI 通胀数据公布日
US_CPI_DATES: Dict[int, tuple[tuple[int, int], ...]] = {
    2025: (
        (1, 15), (2, 12), (3, 12), (4, 10), (5, 13), (6, 11),
        (7, 15), (8, 12), (9, 11), (10, 15), (11, 13), (12, 10),
    ),
    2026: (
        (1, 13), (2, 11), (3, 11), (4, 10), (5, 12), (6, 10),
        (7, 14), (8, 12), (9, 11), (10, 14), (11, 12), (12, 10),
    ),
    2027: (
        (1, 13), (2, 10), (3, 10), (4, 13), (5, 12), (6, 10),
        (7, 14), (8, 11), (9, 14), (10, 13), (11, 10), (12, 10),
    ),
}


@dataclass(frozen=True)
class USMarketSession:
    """单个美东自然日的美股交易时段元数据。"""

    trade_date: date
    is_trading_day: bool
    is_early_close: bool
    holiday_name: str
    regular_close_et: Optional[time]
    after_hours_close_et: Optional[time]
    recommended_trigger_et: Optional[time]

    def to_dict(self) -> Dict[str, object]:
        return {
            "trade_date": self.trade_date.isoformat(),
            "is_trading_day": self.is_trading_day,
            "is_early_close": self.is_early_close,
            "holiday_name": self.holiday_name,
            "regular_close_et": self.regular_close_et.strftime("%H:%M") if self.regular_close_et else None,
            "after_hours_close_et": self.after_hours_close_et.strftime("%H:%M") if self.after_hours_close_et else None,
            "recommended_trigger_et": self.recommended_trigger_et.strftime("%H:%M") if self.recommended_trigger_et else None,
        }


def _easter_sunday(year: int) -> date:
    """Anonymous Gregorian 算法计算指定年份的复活节周日。"""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    rem = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * rem) // 451
    month = (h + rem - 7 * m + 114) // 31
    day = ((h + rem - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday_of_month(year: int, month: int, weekday: int, n: int) -> date:
    """返回指定年月第 n 个星期几（weekday: 0=周一 .. 6=周日）。"""
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday_of_month(year: int, month: int, weekday: int) -> date:
    """返回指定年月最后一个星期几。"""
    if month == 12:
        next_first = date(year + 1, 1, 1)
    else:
        next_first = date(year, month + 1, 1)
    last = next_first - timedelta(days=1)
    offset = (last.weekday() - weekday) % 7
    return last - timedelta(days=offset)


def _observed_fixed_holiday(d: date, *, allow_friday_if_saturday: bool = True) -> Optional[date]:
    """按 NYSE 规则计算固定日期假期的实际补休交易日。"""
    wd = d.weekday()
    if wd == 5:  # 周六
        return (d - timedelta(days=1)) if allow_friday_if_saturday else None
    if wd == 6:  # 周日
        return d + timedelta(days=1)
    return d


@lru_cache(maxsize=64)
def us_market_holidays_for_year(year: int) -> Dict[date, str]:
    """返回指定年份 NYSE/Nasdaq 所有官方休市日（不含普通周末）。"""
    holidays: Dict[date, str] = {}

    # 1. 元旦（1/1：周日顺延至周一 1/2；NYSE 规则下若 1/1 为周六则不提前在去年 12/31 休市）
    nyd = _observed_fixed_holiday(date(year, 1, 1), allow_friday_if_saturday=False)
    if nyd is not None:
        holidays[nyd] = "元旦 (New Year's Day)"

    # 2. 马丁·路德·金纪念日（1 月第 3 个周一）
    holidays[_nth_weekday_of_month(year, 1, 0, 3)] = "马丁·路德·金纪念日 (MLK Day)"

    # 3. 总统日（2 月第 3 个周一）
    holidays[_nth_weekday_of_month(year, 2, 0, 3)] = "总统日 (Presidents' Day)"

    # 4. 耶稣受难日（复活节前周五）
    holidays[_easter_sunday(year) - timedelta(days=2)] = "耶稣受难日 (Good Friday)"

    # 5. 阵亡将士纪念日（5 月最后一个周一）
    holidays[_last_weekday_of_month(year, 5, 0)] = "阵亡将士纪念日 (Memorial Day)"

    # 6. 六月节（2022 年起成为 NYSE 法定休市日）
    if year >= 2022:
        jt = _observed_fixed_holiday(date(year, 6, 19), allow_friday_if_saturday=True)
        if jt is not None:
            holidays[jt] = "六月节 (Juneteenth)"

    # 7. 独立日（7/4）
    ind = _observed_fixed_holiday(date(year, 7, 4), allow_friday_if_saturday=True)
    if ind is not None:
        holidays[ind] = "独立日 (Independence Day)"

    # 8. 劳动节（9 月第 1 个周一）
    holidays[_nth_weekday_of_month(year, 9, 0, 1)] = "劳动节 (Labor Day)"

    # 9. 感恩节（11 月第 4 个周四）
    holidays[_nth_weekday_of_month(year, 11, 3, 4)] = "感恩节 (Thanksgiving Day)"

    # 10. 圣诞节（12/25）
    xmas = _observed_fixed_holiday(date(year, 12, 25), allow_friday_if_saturday=True)
    if xmas is not None:
        holidays[xmas] = "圣诞节 (Christmas Day)"

    # 特殊非周期性休市
    for d, name in SPECIAL_MARKET_CLOSURES.items():
        if d.year == year:
            holidays[d] = name

    return holidays


@lru_cache(maxsize=64)
def us_market_early_closes_for_year(year: int) -> Dict[date, str]:
    """返回指定年份 NYSE/Nasdaq 所有官方半日市（13:00 ET 收盘、17:00 ET 盘后结束）。"""
    early: Dict[date, str] = {}
    holidays = us_market_holidays_for_year(year)

    # 1. 感恩节次日（黑色星期五）
    thanksgiving = _nth_weekday_of_month(year, 11, 3, 4)
    black_friday = thanksgiving + timedelta(days=1)
    if black_friday not in holidays and black_friday.weekday() < 5:
        early[black_friday] = "感恩节次日半日市 (Black Friday)"

    # 2. 平安夜（12/24，若为周一至周四且本身非圣诞节补休日）
    xmas_eve = date(year, 12, 24)
    if xmas_eve.weekday() <= 3 and xmas_eve not in holidays:
        early[xmas_eve] = "平安夜半日市 (Christmas Eve)"

    # 3. 独立日前一日（7/3，若为周一至周四且本身非独立日补休日）
    july_3 = date(year, 7, 3)
    if july_3.weekday() <= 3 and july_3 not in holidays:
        early[july_3] = "独立日前一日半日市"

    return early


def get_us_market_session(d: date) -> USMarketSession:
    """查询指定美东日期的美股交易状态（正常交易日 / 半日市 / 休市日）。"""
    if d.weekday() >= 5:
        return USMarketSession(
            trade_date=d,
            is_trading_day=False,
            is_early_close=False,
            holiday_name="周末休市",
            regular_close_et=None,
            after_hours_close_et=None,
            recommended_trigger_et=None,
        )

    holidays = us_market_holidays_for_year(d.year)
    if d in holidays:
        return USMarketSession(
            trade_date=d,
            is_trading_day=False,
            is_early_close=False,
            holiday_name=holidays[d],
            regular_close_et=None,
            after_hours_close_et=None,
            recommended_trigger_et=None,
        )

    early = us_market_early_closes_for_year(d.year)
    if d in early:
        return USMarketSession(
            trade_date=d,
            is_trading_day=True,
            is_early_close=True,
            holiday_name=early[d],
            regular_close_et=time(13, 0),
            after_hours_close_et=time(17, 0),
            recommended_trigger_et=time(17, 10),
        )

    return USMarketSession(
        trade_date=d,
        is_trading_day=True,
        is_early_close=False,
        holiday_name="",
        regular_close_et=time(16, 0),
        after_hours_close_et=time(20, 0),
        recommended_trigger_et=time(20, 10),
    )


def is_us_trading_day(d: date) -> bool:
    """判断指定美东日期是否为美股交易日。"""
    return get_us_market_session(d).is_trading_day


def previous_us_trading_day(d: date) -> date:
    """返回严格早于 d 的最近一个美股交易日。"""
    cur = d - timedelta(days=1)
    while not is_us_trading_day(cur):
        cur -= timedelta(days=1)
    return cur


def next_us_trading_day(d: date) -> date:
    """返回严格晚于 d 的下一个美股交易日（自动跳过周末与美股休市日）。"""
    cur = d + timedelta(days=1)
    while not is_us_trading_day(cur):
        cur += timedelta(days=1)
    return cur


def format_session_hint(session: USMarketSession) -> str:
    """生成适用于顶部状态栏的简洁中文提示文案。"""
    if not session.is_trading_day:
        return f"今日美股休市（{session.holiday_name}），自动任务将跳过"
    if session.is_early_close:
        trig = session.recommended_trigger_et.strftime("%H:%M") if session.recommended_trigger_et else "17:10"
        return f"今日美股半日市（13:00 ET 收盘），美东 {trig} 自动同步并生成「个人」日报"
    trig = session.recommended_trigger_et.strftime("%H:%M") if session.recommended_trigger_et else "20:10"
    return f"美东 {trig} 自动同步并生成「个人」日报"


@lru_cache(maxsize=32)
def us_macro_calendar_entries_for_year(year: int) -> tuple[Dict[str, Any], ...]:
    """返回指定年份高影响美股宏观日程的结构化元数据（供财报日历与盘后日报共用）。

    覆盖：美联储 FOMC 利率决议、美国非农就业报告 (NFP)、美国 CPI 通胀数据、美国 PPI 生产者物价指数、美国核心 PCE 物价指数。
    """
    entries: List[Dict[str, Any]] = []

    # 1. FOMC 美联储利率决议与鲍威尔发布会（美东 14:00 盘中）
    for month, day in FOMC_DECISION_DATES.get(year, ()):
        entries.append({
            "symbol": "FED.MACRO",
            "name": "美联储利率决议 (FOMC)",
            "title": "FOMC 利率决议与鲍威尔发布会",
            "day": date(year, month, day),
            "time": "14:00",
            "phase": "Intraday",
            "rating": "S",
            "highlights": "利率决议幅度、点阵图(SEP)降息路径与鲍威尔发布会措辞",
            "macro_ticker": "QQQ.US",
            "source": "美联储 FOMC 官方日程",
        })

    # 2. 美国 CPI 通胀数据（美东 08:30 盘前）与次交易日 PPI（美东 08:30 盘前）
    cpi_entries = US_CPI_DATES.get(year)
    if cpi_entries:
        cpi_dates = [date(year, m, d) for m, d in cpi_entries]
    else:
        cpi_dates = []
        for month in range(1, 13):
            d = _nth_weekday_of_month(year, month, 2, 2)
            while not is_us_trading_day(d):
                d += timedelta(days=1)
            cpi_dates.append(d)

    for cpi_d in cpi_dates:
        entries.append({
            "symbol": "CPI.MACRO",
            "name": "美国 CPI 通胀数据",
            "title": "美国 CPI 通胀数据",
            "day": cpi_d,
            "time": "08:30",
            "phase": "Pre",
            "rating": "S",
            "highlights": "整体与核心 CPI 环比/同比、房租(Shelter)与超级核心服务通胀分项",
            "macro_ticker": "QQQ.US",
            "source": "美国劳工统计局 (BLS) 日程",
        })
        ppi_d = next_us_trading_day(cpi_d)
        if ppi_d.year == year:
            entries.append({
                "symbol": "PPI.MACRO",
                "name": "美国 PPI 生产者物价指数",
                "title": "美国 PPI 生产者物价指数",
                "day": ppi_d,
                "time": "08:30",
                "phase": "Pre",
                "rating": "A+",
                "highlights": "整体与核心 PPI 环比/同比及向 PCE 传导的医疗/航空服务分项",
                "macro_ticker": "QQQ.US",
                "source": "美国劳工统计局 (BLS) 常规窗口",
            })

    # 3. 美国非农就业报告 (NFP：每月第 1 个周五美东 08:30 盘前)
    for month in range(1, 13):
        nfp = _nth_weekday_of_month(year, month, 4, 1)
        if not is_us_trading_day(nfp):
            if nfp.month == 1 and nfp.day <= 2:
                nfp = _nth_weekday_of_month(year, month, 4, 2)
            else:
                nfp = previous_us_trading_day(nfp)
        entries.append({
            "symbol": "NFP.MACRO",
            "name": "美国非农就业报告 (NFP)",
            "title": "美国非农就业报告 (NFP)",
            "day": nfp,
            "time": "08:30",
            "phase": "Pre",
            "rating": "S",
            "highlights": "非农新增就业人数、失业率、平均时薪同比/环比及前两月数据修正值",
            "macro_ticker": "QQQ.US",
            "source": "美国劳工统计局 (BLS) 非农常规日程",
        })

    # 4. 美国核心 PCE 物价指数（每月最后一个交易周五美东 08:30 盘前）
    for month in range(1, 13):
        pce = _last_weekday_of_month(year, month, 4)
        if not is_us_trading_day(pce):
            pce = previous_us_trading_day(pce)
        if month == 11 and get_us_market_session(pce).is_early_close:
            pce = previous_us_trading_day(pce)
        entries.append({
            "symbol": "PCE.MACRO",
            "name": "美国核心 PCE 物价指数",
            "title": "美国核心 PCE 物价指数",
            "day": pce,
            "time": "08:30",
            "phase": "Pre",
            "rating": "A+",
            "highlights": "核心 PCE 环比/同比增速（美联储首选通胀指标）及个人消费支出/收入增速",
            "macro_ticker": "QQQ.US",
            "source": "美国经济分析局 (BEA) 常规日程",
        })

    entries.sort(key=lambda item: (item["day"], item["time"], item["symbol"]))
    return tuple(entries)


@lru_cache(maxsize=32)
def us_macro_events_for_year(year: int) -> tuple[tuple[date, str], ...]:
    """返回指定年份高影响美股宏观日程（FOMC 利率决议、CPI、PPI、核心 PCE、非农 NFP）。"""
    return tuple((e["day"], e["title"]) for e in us_macro_calendar_entries_for_year(year))


def get_upcoming_us_macro_events(trade_date: date, days_ahead: int = 7) -> List[Dict[str, Any]]:
    """返回 trade_date 之后 1~days_ahead 个自然日内的美股高影响宏观大事件。"""
    if days_ahead <= 0:
        return []
    end_date = trade_date + timedelta(days=days_ahead)
    years = sorted({trade_date.year, end_date.year})
    upcoming: List[Dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for y in years:
        for ev_date, title in us_macro_events_for_year(y):
            delta = (ev_date - trade_date).days
            if 1 <= delta <= days_ahead:
                key = (ev_date.isoformat(), title)
                if key in seen:
                    continue
                seen.add(key)
                upcoming.append({
                    "date": ev_date.isoformat(),
                    "days_away": delta,
                    "title": title,
                })
    upcoming.sort(key=lambda x: (x["days_away"], x["title"]))
    return upcoming
