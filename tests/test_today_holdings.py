from dataclasses import replace
from datetime import date, datetime
from decimal import Decimal as D
from decimal import localcontext
from types import SimpleNamespace

from portfolio.domain.analytics import Report, ReportRow
from portfolio.domain.live_quotes import LiveQuote, us_session
from portfolio.domain.models import QueryScope
from portfolio.engine.live_valuation import live_holdings
from portfolio.engine.today_holdings import today_holdings, today_summary
from portfolio.ui.report_page import ReportPage
from portfolio.ui.sidebar import GROUPS


def data():
    meta = {'account_id': 1, 'instrument_id': 1, 'valuation_source': 'DAILY_CLOSE', 'valuation_date': '2026-10-16'}
    holding = ReportRow(('LONGBRIDGE', '正股', 'AAA', D(5), D(100), D(500), D(90), D(900), D(400), D(500), D(0), D(0), None, D(1)), meta)
    daily = [D(0)] * 23
    daily[0], daily[5], daily[8], daily[15], daily[17] = '2026-10-19', D(10), D(5), D(1000), D(510)
    reports = {'当前持仓': Report('当前持仓', tuple(str(i) for i in range(14)), (holding,)),
               '每日持仓收益': Report('每日持仓收益', (), (ReportRow(tuple(daily), meta),))}
    a = SimpleNamespace(reports=reports, scope=QueryScope(date(2026, 10, 19)), latest_profit_day='2026-10-16')
    now = datetime.fromisoformat('2026-10-19T02:30:00+00:00')
    session = us_session(now, {date(2026, 10, 19)})
    quotes = {('AAA.US', 'Overnight'): LiveQuote('AAA.US', D(110), now, 'Overnight')}
    live, *_ = live_holdings(a, {1: {'symbol': 'AAA', 'market': 'US'}}, quotes, session, now)
    return a, live, session


def test_current_holdings_pnl_includes_partial_sale_and_keeps_history_unchanged():
    a, live, session = data()
    before = repr(a.reports)
    report = today_holdings(a, live, session)
    assert report.rows[0].values[:7] == ('长桥', 'AAA', D(5), D(100), D(110), D('.1'), D(60))
    assert report.rows[0].values[9] == live.rows[0].values[6]
    assert report.rows[0].values[11] == live.rows[0].values[5]
    assert '2026-10-19' in report.note and '夜盘' in report.note
    with localcontext() as ctx:
        ctx.prec = 50
        expected = D(60) / D(490)
    assert today_summary(report.rows)[:4] == (D(60), expected, 1, 0)
    assert repr(a.reports) == before


def test_missing_quote_does_not_turn_reference_price_into_zero_profit():
    a, live, session = data()
    row = replace(live.rows[0], metadata={**live.rows[0].metadata, 'live_session': '收盘参考'})
    report = today_holdings(a, replace(live, rows=(row,)), session)
    assert report.rows[0].values[4:7] == (None, None, None)
    assert report.rows[0].values[9] == live.rows[0].values[6]
    assert report.rows[0].values[11] == live.rows[0].values[5]
    assert today_summary(report.rows)[0] is None
    assert today_summary(report.rows)[-1] == 1


def test_today_page_preset_sort_summary_and_sidebar_order(qtbot):
    a, live, session = data()
    report = today_holdings(a, live, session)
    row = report.rows[0]
    negative = replace(row, values=('BBAE', 'BBB', D(5), D(100), D(90), D('-.1'), D(-50), '夜盘', 'now', D(100), D(-50), D(450), D('0.11111111')))
    # The engine excludes zero holdings even if an upstream report accidentally includes one.
    extra = replace(live.rows[0], values=(*live.rows[0].values[:3], D(0), *live.rows[0].values[4:]))
    assert len(today_holdings(a, replace(live, rows=(*live.rows, extra)), session).rows) == 1
    report = replace(report, rows=(negative, row))
    page = ReportPage(('今日盈亏', '当前持仓'))
    qtbot.addWidget(page)
    page.show()
    page.set_reports({'今日盈亏': report, '当前持仓': a.reports['当前持仓']})
    assert not page.today_overview.isHidden() and not page.today_sort.isHidden()
    assert page.sorted_rows[0].values[1] == 'AAA'
    assert page.table.finance_model.index(0, 5).data() == '10.00%'
    assert page.table.horizontalHeader().logicalIndex(3) == 9
    assert page.table.finance_model.columns[9] == '成本价($)'
    assert page.table.finance_model.index(0, 9).data() == '90.00'
    assert page.table.horizontalHeader().logicalIndex(6) == 12
    assert page.table.finance_model.columns[12] == '回本涨幅'
    assert page.table.horizontalHeader().logicalIndex(7) == 11
    assert page.table.finance_model.index(0, 11).data() == '550.00'
    page.today_sort.setCurrentIndex(2)  # Biggest loss first.
    assert page.sorted_rows[0].values[1] == 'BBB'
    page.set_reports({'今日盈亏': report, '当前持仓': a.reports['当前持仓']})
    assert page.sorted_rows[0].values[1] == 'BBB'
    assert '+10.00' in page.today_cards[0].text()
    page.selector.setCurrentText('当前持仓')
    assert page.today_overview.isHidden() and page.today_sort.isHidden()
    names = [entry[0] for _, entries in GROUPS for entry in entries]
    assert names.index('今日盈亏') + 1 == names.index('当前持仓')


def test_channel_assets_include_reference_values_without_faking_pnl():
    from portfolio.engine.today_holdings import channel_summary
    a, live, session = data()
    report = today_holdings(a, live, session)
    row = report.rows[0]
    missing = replace(row, values=('BBAE', 'BBB', D(2), None, None, None, None, '等待报价', '—', None, None, D('200.25')), metadata={'current_asset': D('200.25')})
    assert channel_summary((row, row, missing)) == (('BBAE', None, D('200.25')), ('长桥', D(120), D(1100)))
    assert channel_summary(()) == ()


def test_default_page_is_today_and_channel_panel_tracks_filters(qtbot):
    from portfolio.ui.main_window import MainWindow
    window = MainWindow(settings=False)
    qtbot.addWidget(window)
    assert window.navigation.currentRow() == 3
    assert window.asset_page.selector.currentText() == '今日盈亏'
    a, live, session = data()
    report = today_holdings(a, live, session)
    page = window.asset_page
    page.set_reports({'今日盈亏': report, '当前持仓': a.reports['当前持仓']})
    assert not page.channel_overview.isHidden()
    assert page.channel_overview.channels == (('长桥', D(60), D(550)),)
    page.local_search.setText('DOES_NOT_EXIST')
    assert page.channel_overview.channels == ()
    page.selector.setCurrentText('当前持仓')
    assert page.channel_overview.isHidden()


def test_asset_dates_are_fixed_and_other_pages_keep_custom_dates(qtbot):
    from PySide6.QtCore import QDate

    from portfolio.ui.main_window import MainWindow
    w = MainWindow(settings=False)
    qtbot.addWidget(w)
    w._filter_batch = True
    w.start_enabled.setChecked(True)
    w.start.setDate(QDate(2026, 3, 4))
    w.as_of.setDate(QDate(2026, 6, 8))
    for page, target in ((2, None), (3, '今日盈亏'), (3, '股票汇总'), (3, '人员资产'), (3, '渠道汇总')):
        w.navigation.select(page, target)
        assert w.date_button.isHidden()
        assert w.make_scope().start_date == date(2025, 1, 1)
        assert w.make_scope().as_of == QDate.currentDate().toPython()
    w.navigation.setCurrentRow(0)
    assert not w.date_button.isHidden()
    assert w.make_scope().start_date == date(2026, 3, 4)
    assert w.make_scope().as_of == date(2026, 6, 8)


def test_today_expands_all_rows_and_other_reports_keep_paging(qtbot):
    from PySide6.QtCore import Qt
    a, live, session = data()
    report = today_holdings(a, live, session)
    report = replace(report, rows=report.rows * 215)
    other = replace(report, name='其他报表')
    page = ReportPage(('今日盈亏', '其他报表'))
    qtbot.addWidget(page)
    page.resize(1250, 650)
    page.show()
    page.set_reports({'今日盈亏': report, '其他报表': other})
    qtbot.wait(30)
    assert page.table.finance_model.rowCount() == 215
    assert page.table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff
    assert page.table.height() > 215 * 30
    assert page.scroll.verticalScrollBar().maximum() > 0
    assert all(b.isHidden() for b in page.paging_buttons)
    page.scroll.verticalScrollBar().setValue(150)
    page.show_page()
    qtbot.wait(20)
    assert page.scroll.verticalScrollBar().value() == 150
    page.selector.setCurrentText('其他报表')
    assert page.table.finance_model.rowCount() == 200
    assert page.table.maximumHeight() == 16777215
    assert page.table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAsNeeded
    assert all(not b.isHidden() for b in page.paging_buttons)


def test_asset_bar_click_toggles_channel_and_survives_refresh(qtbot):
    from PySide6.QtCore import Qt
    from PySide6.QtGui import QColor

    from portfolio.ui.theme import tokens
    a, live, session = data()
    report = today_holdings(a, live, session)
    row = report.rows[0]
    other = replace(row, values=('BBAE', 'BBB', *row.values[2:]), metadata={**row.metadata, 'current_asset': D(200)})
    report = replace(report, rows=(row, other))
    page = ReportPage(('今日盈亏',))
    qtbot.addWidget(page)
    page.resize(1400, 800)
    page.show()
    page.set_reports({'今日盈亏': report})
    chart = page.channel_overview
    qtbot.waitUntil(lambda: len(chart.asset_hits) == 2)
    qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=chart.asset_hits['长桥'].center().toPoint())
    assert chart.selected_channel == '长桥'
    assert len(page.sorted_rows) == 1 and page.sorted_rows[0].values[0] == '长桥'
    assert len(chart.channels) == 2  # All bars stay available while filtering the table.
    qtbot.wait(20)
    image = chart.grab().toImage()
    assert image.pixelColor(int(chart.width()*.58+108), int(chart.asset_hits['长桥'].center().y())) == QColor(tokens(chart).subtle)
    page.set_reports({'今日盈亏': report})
    assert chart.selected_channel == '长桥' and len(page.sorted_rows) == 1
    qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=chart.asset_hits['BBAE'].center().toPoint())
    assert chart.selected_channel == 'BBAE' and page.sorted_rows[0].values[0] == 'BBAE'
    qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=chart.asset_hits['BBAE'].center().toPoint())
    assert chart.selected_channel is None and len(page.sorted_rows) == 2
    qtbot.wait(20)
    image = chart.grab().toImage()
    assert image.pixelColor(int(chart.width()*.58+108), int(chart.asset_hits['长桥'].center().y())) == QColor(tokens(chart).brand)
    qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=chart.asset_hits['长桥'].center().toPoint())
    page.local_search.setText('BBB')
    assert chart.selected_channel is None and len(page.sorted_rows) == 1


def test_pnl_bar_and_asset_bar_share_selection_and_restore_colors(qtbot):
    from PySide6.QtCore import QPoint, Qt
    from PySide6.QtGui import QColor

    from portfolio.ui.theme import tokens
    a, live, session = data()
    report = today_holdings(a, live, session)
    row = report.rows[0]
    loss = replace(row, values=('BBAE', 'BBB', *row.values[2:6], D(-30), *row.values[7:]))
    report = replace(report, rows=(row, loss))
    page = ReportPage(('今日盈亏',))
    qtbot.addWidget(page)
    page.resize(1400, 800)
    page.show()
    page.set_reports({'今日盈亏': report})
    chart = page.channel_overview
    qtbot.waitUntil(lambda: len(chart.pnl_hits) == 2)
    # Positive/negative columns share one selected channel with the asset chart.
    for channel, normal_color in (('长桥', tokens(chart).profit), ('BBAE', tokens(chart).loss)):
        hit = chart.pnl_hits[channel]
        sample = hit.center().toPoint()
        qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=sample)
        assert chart.selected_channel == channel
        assert len(page.sorted_rows) == 1 and page.sorted_rows[0].values[0] == channel
        qtbot.wait(20)
        assert chart.grab().toImage().pixelColor(sample) == QColor(normal_color)
        page.set_reports({'今日盈亏': report})
        assert chart.selected_channel == channel
        # Cancel via the other chart, then verify the P/L bar restores its sign color.
        qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=chart.asset_hits[channel].center().toPoint())
        assert chart.selected_channel is None and len(page.sorted_rows) == 2
        qtbot.wait(20)
        assert chart.grab().toImage().pixelColor(sample) == QColor(normal_color)
    qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=chart.pnl_hits['长桥'].center().toPoint())
    qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=chart.pnl_hits['长桥'].center().toPoint())
    assert chart.selected_channel is None and len(page.sorted_rows) == 2
    # Clicking white space below/outside the solid P/L bar should be ignored.
    blank_below = QPoint(int(chart.pnl_hits['长桥'].center().x()), chart.height() - 10)
    qtbot.mouseClick(chart, Qt.MouseButton.LeftButton, pos=blank_below)
    assert chart.selected_channel is None and len(page.sorted_rows) == 2


def test_ticker_search_fuzzy_and_hidden_quote_columns(qtbot):
    a, live, session = data()
    report = today_holdings(a, live, session)
    row = report.rows[0]
    extra = replace(row, values=('BBAE', 'TQQQ', *row.values[2:]))
    report = replace(report, rows=(row, extra))
    page = ReportPage(('今日盈亏',))
    qtbot.addWidget(page)
    page.show()
    page.set_reports({'今日盈亏': report})

    # Verify 报价时间 and 行情状态 are hidden
    cols = [page.table.finance_model.columns[i] for i in range(len(page.table.finance_model.columns))]
    if '报价时间' in cols:
        assert page.table.isColumnHidden(cols.index('报价时间'))
    if '行情状态' in cols:
        assert page.table.isColumnHidden(cols.index('行情状态'))

    # Verify Ticker fuzzy search
    page.local_search.setText('tq')
    assert len(page.sorted_rows) == 1
    assert page.sorted_rows[0].values[1] == 'TQQQ'

    page.local_search.clear()
    assert len(page.sorted_rows) == 2


def test_holdings_recovery_order_and_hidden_columns(qtbot):
    from portfolio.engine.holdings import HOLDINGS_COLUMNS
    assert '回本涨幅' in HOLDINGS_COLUMNS
    assert '回本所需涨幅' not in HOLDINGS_COLUMNS

    a, live, session = data()
    meta = {'account_id': 1, 'instrument_id': 1}
    row_loss = ReportRow(('长桥', '大盘', 'TQQQ', D(10), D(50), D(500), D(100), D(1000), D(0), D(1000), D(-500), D('-0.5'), D(1), D('0.5')), meta)
    row_profit = ReportRow(('长桥', '大盘', 'AAPL', D(10), D(150), D(1500), D(100), D(1000), D(0), D(1000), D(500), D('0.5'), None, D('0.5')), meta)
    holdings_rep = Report('当前持仓', HOLDINGS_COLUMNS, (row_loss, row_profit))

    live_cols = (*HOLDINGS_COLUMNS, '行情时段', '报价时间', '行情状态')
    live_row_loss = ReportRow((*row_loss.values, '美股盘中', '09:30:00', '实时'), meta)
    live_row_profit = ReportRow((*row_profit.values, '美股盘中', '09:30:00', '实时'), meta)
    live_rep = Report('实时持仓', live_cols, (live_row_loss, live_row_profit))

    page = ReportPage(('当前持仓', '实时持仓'))
    qtbot.addWidget(page)
    page.show()
    page.set_reports({'当前持仓': holdings_rep, '实时持仓': live_rep})

    header = page.table.horizontalHeader()
    # Test 当前持仓
    page.selector.setCurrentText('当前持仓')
    assert page.table.finance_model.columns[12] == '回本涨幅'
    v_price = header.visualIndex(4)
    v_rec = header.visualIndex(12)
    assert v_rec == v_price + 1
    assert not page.table.isColumnHidden(12)
    assert page.table.finance_model.index(0, 12).data() == '100.00%'
    assert page.table.finance_model.index(1, 12).data() == '—'

    # Test 实时持仓
    page.selector.setCurrentText('实时持仓')
    v_price = header.visualIndex(4)
    v_rec = header.visualIndex(12)
    assert v_rec == v_price + 1
    assert not page.table.isColumnHidden(12)
    # Check quote columns are hidden
    for col_name in ('行情时段', '报价时间', '行情状态'):
        idx = live_cols.index(col_name)
        assert page.table.isColumnHidden(idx)


def test_today_rank_includes_rate_ranking():
    """验证今日盈亏历史排名能同时准确计算盈亏金额排名与收益率排名"""
    from portfolio.services.today_rank import today_rank

    meta = {}
    # 模拟 3 天历史数据：
    # 2026-10-16: pnl=1000, init=10000 -> rate=+10.0%
    # 2026-10-17: pnl=2000, init=25000 -> rate=+8.0%
    # 2026-10-18: pnl=500,  init=2000  -> rate=+25.0%
    r1 = [D(0)] * 23
    r1[0], r1[1], r1[3], r1[15], r1[19] = '2026-10-16', 'LONGBRIDGE', 'AAA', D(10000), D(1000)
    r2 = [D(0)] * 23
    r2[0], r2[1], r2[3], r2[15], r2[19] = '2026-10-17', 'LONGBRIDGE', 'AAA', D(25000), D(2000)
    r3 = [D(0)] * 23
    r3[0], r3[1], r3[3], r3[15], r3[19] = '2026-10-18', 'LONGBRIDGE', 'AAA', D(2000), D(500)

    reports = {'每日持仓收益': Report('每日持仓收益', (), (
        ReportRow(tuple(r1), meta),
        ReportRow(tuple(r2), meta),
        ReportRow(tuple(r3), meta),
    ))}

    # 今天 (2026-10-19): pnl=1500 (在 2000 之后，排第2名), rate=9% (在 25% 和 10% 之后，排第3名)
    res = today_rank(reports, D(1500), '2026-10-19', rate=D('0.09'))
    assert res['rank'] == 2
    assert res['rate_rank'] == 3
    assert res['text'] == '盈利第 2 名 · 收益率第 3 名'

    for row in (r1, r2, r3):
        row[19] = -row[19]
    reports['每日持仓收益'] = Report('每日持仓收益', (), tuple(ReportRow(tuple(row), meta) for row in (r1, r2, r3)))
    res = today_rank(reports, D(-1500), '2026-10-19', rate=D('-0.09'))
    assert res['rank'] == 2
    assert res['rate_rank'] == 3
    assert res['text'] == '亏损第 2 名 · 亏损率第 3 名'
    assert '亏损率第 3 名' in res['note']


def test_closed_today_positions_are_included_in_today_holdings_and_summaries():
    """验证当日已全清仓标的（如 NVD）正确纳入今日盈亏列表、汇总和渠道统计。"""
    from portfolio.engine.today_holdings import channel_summary, today_summary_row

    a, live, session = data()
    closed_meta = {
        'account_id': 3,
        'instrument_id': 43,
        'opening_day': '2026-10-16',
        'opening_status': 'OFFICIAL_CLOSE',
    }
    closed_daily = [D(0)] * 23
    closed_daily[0] = '2026-10-19'
    closed_daily[1] = 'FIRSTRADE'
    closed_daily[3] = 'NVD'
    closed_daily[4] = '当日已清仓'
    closed_daily[5] = D(300)        # 期初数量
    closed_daily[7] = D(300)        # 当日卖出数量
    closed_daily[8] = D(0)          # 日末持仓数量
    closed_daily[15] = D('1158.00') # 期初市值 (昨收 3.86)
    closed_daily[16] = D(0)         # 当日买入金额
    closed_daily[17] = D('1298.97') # 当日卖出金额 (均价 4.3299)
    closed_daily[18] = 2            # 当日操作笔数
    closed_daily[19] = D('140.97')  # 当日收益

    # 当日买进又卖光做 T 清仓
    daytrade_meta = {'account_id': 2, 'instrument_id': 99}
    daytrade_daily = [D(0)] * 23
    daytrade_daily[0] = '2026-10-19'
    daytrade_daily[1] = 'BBAE'
    daytrade_daily[3] = 'SOXL'
    daytrade_daily[4] = '当日已清仓'
    daytrade_daily[5] = D(0)
    daytrade_daily[6] = D(100)
    daytrade_daily[7] = D(100)
    daytrade_daily[8] = D(0)
    daytrade_daily[15] = D(0)
    daytrade_daily[16] = D('1000')
    daytrade_daily[17] = D('1050')
    daytrade_daily[18] = 2
    daytrade_daily[19] = D('50')

    stock_nvd = [None] * 18
    stock_nvd[5] = D('4.33')
    stock_nvd[15] = D('129.00')
    stock_soxl = [None] * 18
    stock_soxl[5] = D('10.50')
    stock_soxl[15] = D('50.00')

    a.reports['每日持仓收益'] = Report(
        '每日持仓收益',
        (),
        (
            *a.reports['每日持仓收益'].rows,
            ReportRow(tuple(closed_daily), closed_meta),
            ReportRow(tuple(daytrade_daily), daytrade_meta),
        ),
    )
    a.reports['股票汇总'] = Report(
        '股票汇总',
        (),
        (
            ReportRow(tuple(stock_nvd), {'account_id': 3, 'instrument_id': 43}),
            ReportRow(tuple(stock_soxl), {'account_id': 2, 'instrument_id': 99}),
        ),
    )

    report = today_holdings(a, live, session)
    by_ticker = {r.values[1]: r for r in report.rows}
    assert set(by_ticker.keys()) == {'AAA', 'NVD', 'SOXL'}

    nvd = by_ticker['NVD']
    assert nvd.values[0] == '第一证券'
    assert nvd.values[2] == D(0)
    assert nvd.values[3] == D('3.86')
    assert nvd.values[4] == D('4.3299')
    assert nvd.values[6] == D('140.97')
    assert nvd.values[7] == '当日已清仓'
    assert nvd.values[10] == D('129.00')
    assert nvd.values[11] == D(0)
    assert nvd.metadata['closed_today'] is True

    soxl = by_ticker['SOXL']
    assert soxl.values[6] == D('50')
    assert soxl.values[5] == D('0.05')

    # 汇总必须精确累加 AAA(+60) + NVD(+140.97) + SOXL(+50) = +250.97，且不因清仓行变 None
    pnl, rate, up, down, flat, unknown = today_summary(report.rows)
    assert pnl == D('250.97')
    assert rate is not None and rate > 0
    assert up == 3 and down == 0 and unknown == 0

    ch_map = {ch: (p, mv) for ch, p, mv in channel_summary(report.rows)}
    assert ch_map['第一证券'] == (D('140.97'), D(0))
    assert ch_map['BBAE'] == (D('50'), D(0))
    assert ch_map['长桥'] == (D('60'), D('550'))

    sum_row = today_summary_row(report.rows, report.columns)
    assert sum_row.values[6] == D('250.97')
    assert sum_row.values[11] == D('550')


def test_reverse_split_day_adjusts_today_previous_close_and_live_metrics():
    """验证反向并股当日（如 AAOX 1 合 16）：实时昨收价、涨跌幅、今日盈亏及总览 KPI 均准确折算。"""
    from portfolio.domain.analytics import Metric
    from portfolio.engine.live_valuation import live_metrics, live_summaries

    # 昨日(2026-12-01)收盘：200 股 @ $2.00（昨收总市值 $400）；今日(2026-12-02) 1 合 16 并股后为 12.5 股
    # 当前持仓报表在盘前尚未有 12-02 收盘价，因此参考价仍为 12-01 的 $2.00，参考市值暂为 12.5 * 2 = $25
    meta = {
        'account_id': 1,
        'instrument_id': 12,
        'valuation_source': 'DAILY_CLOSE',
        'valuation_date': '2026-12-01',
    }
    holding = ReportRow(
        ('LONGBRIDGE', '杠杆', 'AAOX', D('12.5'), D('2.00'), D('25.00'), D('83.496'), D('1043.70'), D('0'), D('1043.70'), D('-1018.70'), D('-0.976'), None, D('1')),
        meta,
    )
    # 场景 1：盘前/盘中尚无 2026-12-02 当日收盘行
    prev_daily = [D(0)] * 23
    prev_daily[0], prev_daily[1], prev_daily[2], prev_daily[3] = '2026-12-01', 'LONGBRIDGE', '杠杆', 'AAOX'
    prev_daily[5], prev_daily[8], prev_daily[15], prev_daily[19] = D('200'), D('200'), D('400'), D('0')
    reports = {
        '当前持仓': Report('当前持仓', tuple(str(i) for i in range(14)), (holding,)),
        '每日持仓收益': Report('每日持仓收益', (), (ReportRow(tuple(prev_daily), {'account_id': 1, 'instrument_id': 12}),)),
        '清仓收益': Report('清仓收益', (), ()),
        '行情状态': Report(
            '行情状态',
            (),
            (ReportRow(('AAOX', '2026-12-01', 'DAILY_CLOSE', D('2.00'), 'CONFIRMED', 'RAW', '', 1), {'instrument_id': 12}),),
        ),
        '渠道汇总': Report('渠道汇总', ('渠道', '当前市值', '净投入', '持仓数', '占比', '清仓收益', '浮动盈亏', '本年盈亏', '累计收益', '盈利数', '亏损数', '回本缺口'), (
            ReportRow(('LONGBRIDGE', D('400'), D('1043.70'), 1, D('1'), D('0'), D('-643.70'), D('-643.70'), D('-643.70'), 0, 1, D('643.70')), {}),
        )),
        '分类汇总': Report('分类汇总', ('分类', '当前市值', '净投入', '持仓数', '占比', '清仓收益', '浮动盈亏', '本年盈亏', '累计收益', '盈利数', '亏损数', '回本缺口'), (
            ReportRow(('杠杆', D('400'), D('1043.70'), 1, D('1'), D('0'), D('-643.70'), D('-643.70'), D('-643.70'), 0, 1, D('643.70')), {}),
        )),
    }
    metrics = tuple(
        Metric(name, val, '', '2026-12-01')
        for name, val in (
            ('当前总资产', D('400')),
            ('浮动盈亏', D('-643.70')),
            ('已清仓收益', D('0')),
            ('全时期总盈亏', D('-643.70')),
            ('回本缺口', D('643.70')),
            ('昨日盈亏', D('0')),
            ('今日盈亏', D('0')),
            ('当日收益率', D('0')),
            ('本月盈亏', D('0')),
            ('本年盈亏', D('-643.70')),
            ('本月收益率', D('0')),
            ('本年收益率', D('0')),
            ('全时期收益率', D('0')),
            ('当前持仓胜率', D('0')),
        )
    )
    actions = (
        {
            'id': 101,
            'instrument_id': 12,
            'effective_date': '2026-12-02',
            'action_type': 'REVERSE_SPLIT',
            'broker_scope': 'ALL',
            'ratio_numerator': 1,
            'ratio_denominator': 16,
            'record_state': 'ACTIVE',
        },
        # 非当日或不同券商作用域的行动不应干扰折算
        {
            'id': 102,
            'instrument_id': 12,
            'effective_date': '2026-12-08',
            'action_type': 'REVERSE_SPLIT',
            'broker_scope': 'ALL',
            'ratio_numerator': 1,
            'ratio_denominator': 2,
            'record_state': 'ACTIVE',
        },
        {
            'id': 103,
            'instrument_id': 12,
            'effective_date': '2026-12-02',
            'action_type': 'REVERSE_SPLIT',
            'broker_scope': 'SCHWAB',
            'ratio_numerator': 1,
            'ratio_denominator': 4,
            'record_state': 'ACTIVE',
        },
    )
    a = SimpleNamespace(
        reports=reports,
        metrics=metrics,
        scope=QueryScope(date(2026, 12, 2)),
        latest_profit_day='2026-12-01',
        trading_days=('2026-12-01', '2026-12-02'),
        extras={'corporate_actions': actions, 'account_brokers': {1: 'LONGBRIDGE'}},
    )
    now = datetime.fromisoformat('2026-12-02T14:35:00+00:00')  # 美东 09:35 盘中
    session = us_session(now, {date(2026, 12, 1), date(2026, 12, 2)})
    # 并股后理论昨收 $32.00，当前实时价 $33.60（实际涨 +5%，真实盈亏 +$20.00）
    quotes = {('AAOX.US', session.name): LiveQuote('AAOX.US', D('33.60'), now, session.name)}
    live, *_ = live_holdings(a, {12: {'symbol': 'AAOX', 'market': 'US'}}, quotes, session, now)

    today_rep = today_holdings(a, live, session)
    row = today_rep.rows[0]
    assert row.values[2] == D('12.5')
    assert row.values[3] == D('32.00')
    assert row.values[4] == D('33.60')
    assert row.values[5] == D('0.05')
    assert row.values[6] == D('20.00')

    # 总览 KPI 卡片同样必须准确算出今日 +$20.00（而非未折算前的 +$395.00）
    updated_metrics = {m.name: m.value for m in live_metrics(a, live, session, now)}
    assert updated_metrics['今日盈亏'] == D('20.00')
    assert updated_metrics['本月盈亏'] == D('20.00')
    assert updated_metrics['本年盈亏'] == D('-623.70')

    # 渠道汇总与分类汇总的实时本年盈亏同步准确
    summaries = live_summaries(a, live, D('420.00'), session=session, now=now)
    assert summaries['渠道汇总'].rows[0].values[7] == D('-623.70')
    assert summaries['分类汇总'].rows[0].values[7] == D('-623.70')

    # 场景 2：当日有每日持仓收益行（例如并股后当日全部清仓卖出 12.5 股 @ $33.60 = $420）
    today_closed_daily = [D(0)] * 23
    today_closed_daily[0], today_closed_daily[1], today_closed_daily[2], today_closed_daily[3] = '2026-12-02', 'LONGBRIDGE', '杠杆', 'AAOX'
    today_closed_daily[4] = '当日已清仓'
    today_closed_daily[5], today_closed_daily[7], today_closed_daily[8] = D('200'), D('12.5'), D('0')
    today_closed_daily[15], today_closed_daily[17], today_closed_daily[18], today_closed_daily[19] = D('400'), D('420'), 1, D('20')
    a_closed = SimpleNamespace(
        **{
            **a.__dict__,
            'reports': {
                **reports,
                '当前持仓': Report('当前持仓', tuple(str(i) for i in range(14)), ()),
                '每日持仓收益': Report('每日持仓收益', (), (ReportRow(tuple(today_closed_daily), {'account_id': 1, 'instrument_id': 12, 'opening_day': '2026-12-01'}),)),
            },
        }
    )
    empty_live = replace(live, rows=())
    closed_rep = today_holdings(a_closed, empty_live, session)
    assert len(closed_rep.rows) == 1
    c_row = closed_rep.rows[0]
    assert c_row.values[3] == D('32.00')
    assert c_row.values[4] == D('33.60')
    assert c_row.values[5] == D('0.05')
    assert c_row.values[6] == D('20')


def test_forward_split_day_adjusts_today_previous_close_and_live_metrics():
    """验证正向拆股当日（1 拆 8）：实时昨收价、涨跌幅、今日盈亏与总览 KPI 均准确折算。"""
    from portfolio.domain.analytics import Metric
    from portfolio.engine.live_valuation import live_metrics

    # 昨日(2026-06-02) 10 股 @ $80.00（昨收市值 $800）；今日(2026-06-03) 1 拆 8 变为 80 股
    meta = {'account_id': 1, 'instrument_id': 55, 'valuation_source': 'DAILY_CLOSE', 'valuation_date': '2026-06-02'}
    holding = ReportRow(
        ('LONGBRIDGE', '杠杆', 'SNXX', D('80'), D('80.00'), D('6400.00'), D('10.00'), D('800.00'), D('0'), D('800.00'), D('5600.00'), D('7'), None, D('1')),
        meta,
    )
    reports = {
        '当前持仓': Report('当前持仓', tuple(str(i) for i in range(14)), (holding,)),
        '每日持仓收益': Report('每日持仓收益', (), ()),
        '清仓收益': Report('清仓收益', (), ()),
        '行情状态': Report(
            '行情状态',
            (),
            (ReportRow(('SNXX', '2026-06-02', 'DAILY_CLOSE', D('80.00'), 'CONFIRMED', 'RAW', '', 1), {'instrument_id': 55}),),
        ),
    }
    metrics = tuple(
        Metric(name, val, '', '2026-06-02')
        for name, val in (
            ('当前总资产', D('800')),
            ('浮动盈亏', D('0')),
            ('已清仓收益', D('0')),
            ('全时期总盈亏', D('0')),
            ('回本缺口', D('0')),
            ('昨日盈亏', D('0')),
            ('今日盈亏', D('0')),
            ('当日收益率', D('0')),
            ('本月盈亏', D('0')),
            ('本年盈亏', D('0')),
            ('本月收益率', D('0')),
            ('本年收益率', D('0')),
            ('全时期收益率', D('0')),
            ('当前持仓胜率', D('0')),
        )
    )
    a = SimpleNamespace(
        reports=reports,
        metrics=metrics,
        scope=QueryScope(date(2026, 6, 3)),
        latest_profit_day='2026-06-02',
        trading_days=('2026-06-02', '2026-06-03'),
        extras={
            'corporate_actions': (
                {
                    'id': 6,
                    'instrument_id': 55,
                    'effective_date': '2026-06-03',
                    'action_type': 'SPLIT',
                    'broker_scope': 'ALL',
                    'ratio_numerator': 8,
                    'ratio_denominator': 1,
                    'record_state': 'ACTIVE',
                },
            ),
            'account_brokers': {1: 'LONGBRIDGE'},
        },
    )
    now = datetime.fromisoformat('2026-06-03T14:35:00+00:00')
    session = us_session(now, {date(2026, 6, 2), date(2026, 6, 3)})
    # 拆股后理论昨收 $10.00，现价 $10.50（+5%，真实盈亏 80 * 0.5 = +$40.00）
    quotes = {('SNXX.US', session.name): LiveQuote('SNXX.US', D('10.50'), now, session.name)}
    live, *_ = live_holdings(a, {55: {'symbol': 'SNXX', 'market': 'US'}}, quotes, session, now)

    today_rep = today_holdings(a, live, session)
    row = today_rep.rows[0]
    assert row.values[2] == D('80')
    assert row.values[3] == D('10.00')
    assert row.values[4] == D('10.50')
    assert row.values[5] == D('0.05')
    assert row.values[6] == D('40.00')

    updated_metrics = {m.name: m.value for m in live_metrics(a, live, session, now)}
    assert updated_metrics['今日盈亏'] == D('40.00')


def test_analytics_service_populates_corporate_actions_in_extras(demo_path):
    """确认 AnalyticsService.calculate() 将 corporate_actions 与 account_brokers 注入 extras 供今日盈亏与实时指标复用。"""
    from portfolio.domain.models import Ledger
    from portfolio.services.analytics_service import AnalyticsService

    svc = AnalyticsService(demo_path)
    res = svc.calculate(QueryScope(as_of=date(2026, 4, 15), ledger=Ledger.PERSON))
    assert 'corporate_actions' in res.extras
    assert isinstance(res.extras['corporate_actions'], tuple)
    assert 'account_brokers' in res.extras
    assert isinstance(res.extras['account_brokers'], dict)
    assert len(res.extras['account_brokers']) > 0


def test_today_new_buy_uses_buy_cost_basis_instead_of_prev_close():
    """今日新建仓（昨日无持仓）时，今日涨跌幅按当日买入均价/成本基准计算，而非昨收涨跌幅。"""
    meta = {'account_id': 1, 'instrument_id': 1, 'valuation_source': 'DAILY_CLOSE', 'valuation_date': '2026-12-03'}
    # NVDL: 昨收 13.76，今日跌 18% 在 11.30 买入 50 股 (bought=565.00)，现价 11.295 (mv=564.75, profit=-0.25)
    holding = ReportRow(('FIRSTRADE', '杠杆', 'NVDL', D('50'), D('11.295'), D('564.75'), D('11.30'), D('565'), D('0'), D('565'), D('-0.25'), D('-0.00044248'), None, D('1')), meta)
    daily = [D(0)] * 23
    daily[0], daily[5], daily[6], daily[8], daily[15], daily[16] = '2026-12-04', D(0), D(50), D(50), D(0), D(565)
    reports = {
        '当前持仓': Report('当前持仓', tuple(str(i) for i in range(14)), (holding,)),
        '每日持仓收益': Report('每日持仓收益', (), (ReportRow(tuple(daily), meta),)),
        '行情状态': Report('行情状态', ('证券', '日期', '类型', '价格', '状态', '股本口径', '报价UTC', '原始记录ID'), (
            ReportRow(('NVDL.US', '2026-12-03', 'DAILY_CLOSE', D('13.76'), 'OFFICIAL', 'RAW', '', 1), {'instrument_id': 1}),
        )),
    }
    a = SimpleNamespace(reports=reports, scope=QueryScope(date(2026, 12, 4)), latest_profit_day='2026-12-03')
    now = datetime.fromisoformat('2026-12-04T15:00:00+00:00')
    session = us_session(now, {date(2026, 12, 3), date(2026, 12, 4)})
    quotes = {('NVDL.US', session.name): LiveQuote('NVDL.US', D('11.295'), now, session.name)}
    live, *_ = live_holdings(a, {1: {'symbol': 'NVDL', 'market': 'US'}}, quotes, session, now)

    rep = today_holdings(a, live, session)
    row = rep.rows[0]
    assert row.values[6] == D('-0.25')
    with localcontext() as ctx:
        ctx.prec = 50
        expected_rate = D('-0.25') / D('565')
    assert row.values[5] == expected_rate
    assert abs(row.values[5]) < D('0.001')  # 约 -0.04%，而非 -17.91%





