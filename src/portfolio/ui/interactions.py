"""Navigation and UI filter state, independent of financial calculations."""
from functools import wraps

from PySide6.QtCore import QDate, Qt, QTimer

from portfolio.domain.models import TradeFilters

TITLES = ("交易明细", "数据源检查", "资产总览", "持仓与资产", "收益报表", "图表分析", "数据中心", "异常中心", "Excel 对账", "指标说明", "证券详情", "数据同步", "开发进度", "设置", "持仓财报日历", "持仓分布", "走势图", "Top日/月汇总", "月度走势详情", "AI 投资问答", "AI 股票分析")
DESCRIPTIONS = ("查看每笔交易，追溯原始记录与人员归属。", "查看完整数据源路径、结构检查及数据日期。", "查看资产、收益与资金变化。", "按人员、账户和证券查看资产与历史成本。", "查看每日、每月和微操收益。", "查看当前范围的趋势、分布与贡献。", "检查行情、资金和导入数据。", "核对缺失信息与待审核记录。", "按人员与日期对照原工作簿。", "查看计算口径、取值逻辑与限制。", "查看选中证券的交易、持仓与收益。", "使用Money3本地同步脚本更新数据库后刷新。", "查看可用功能与尚待验收内容。", "调整外观和数据源设置。", "按月份查看当前持仓公司的财报日期和发布时间。", "查看当前与月末的股票市值、渠道资产及分类持仓占比分布。", "从资产规模、持仓结构、渠道配置和集中度等维度，观察投资组合的长期变化趋势。", "查看历史最高与最低单日/单月持仓收益与收益率汇总（最爽与最惨日/月极值）。", "按高频采样精细展示月度（半小时采样）与年度（2小时采样）累计盈亏走势与极值。", "基于本地 Codex 订阅驱动，结合持仓成本与盈亏进行智能诊断与复盘问答。", "纯粹聚焦标的公司的基本面、财报数据、商业前景与竞争护城河，脱敏且不受个人账本数据干扰。")
COMBOS = ("person", "stock", "ledger", "category", "currency", "side", "link_status")
TITLES += ("行情监控中心", "持仓管理", "每日持仓收益", "每月持仓收益", "每月微操收益", "", "国内资产 · 持仓管理", "国内资产 · 每日持仓收益", "国内资产 · 每月持仓收益", "国内资产 · 交易明细", "国内资产 · 资产总览", "拉科写作记录", "盘后复盘日报", "国内资产 · 资产走势图")
DESCRIPTIONS += ("自动同步当前持仓与历史买入，支持手动添加自选标的和查看技术指标。", "统一查看人员、券商、股票的持仓与收益，支持多维度切换和筛选。", "查看历史每日的持仓市值变化与收益表现，支持按人员、券商渠道、股票等维度下钻分析。", "查看历史每月的持仓市值变化与收益表现，支持按人员、券商渠道、股票等维度下钻分析。", "分析主动交易的操作效果，比较不同月份、券商和股票的微操收益表现。", "", "查看支付宝、天天基金与同花顺的持仓明细与收益。", "逐日追踪国内资产市值、日盈亏、累计收益与净投入变化。", "按月追踪国内资产市值、月盈亏、累计收益与净投入变化。", "查看支付宝、天天基金与同花顺的交易确认流水。", "合并支付宝、天天基金与同花顺 A 股的资产总览、收益日历与汇总。", "只读查看拉科专属写作空间的活跃对话、已关闭标签及已清空归档记录。", "每个美股交易日盘后自动同步券商流水、采集盘后行情与新闻并生成复盘总结。", "追踪国内基金与同花顺 A 股的累计净买入、资产市值与市值差额变化，支持按月下钻每日明细。")
CHECKS = ("disabled", "audit", "start_enabled", "include_reversed", "include_reference")


def batch_drill(callback):
    @wraps(callback)
    def run(self, *args):
        self._drill_origin = self.capture_state()
        self._filter_batch = True
        try:
            return callback(self, *args)
        finally:
            self._filter_batch = False
            self._drill_origin = None
            self.search_timer.stop()
            self.page_number = 0
            self.refresh()
    return run


class InteractionMixin:
    def monthly_filter(self):
        return self.pages.currentIndex() == 4 and self.performance_page.selector.currentText() in ('每月持仓收益', '每月微操收益', '月度净投入明细')

    def fixed_asset_period(self):
        return self.pages.currentIndex() in (2, 3, 14, 15, 16, 17, 18, 22, 23, 24)

    def shared_asset_page(self):
        return self.pages.currentIndex() in (2, 14, 22) or self.today_snapshot()

    def today_snapshot(self):
        return self.pages.currentIndex() == 3 and self.asset_page.selector.currentText() == '今日盈亏'

    def is_global_asset_page(self):
        return self.pages.currentIndex() in (0, 2, 22, 23, 24) or self.today_snapshot()

    def ownership_view(self):
        return self.pages.currentIndex()==3 and self.asset_page.selector.currentText()=='股票归属'

    def broker_people_view(self):
        return self.pages.currentIndex() == 3 and self.asset_page.selector.currentText() == '渠道汇总'

    def sync_date_granularity(self, *_):
        is_today = self.today_snapshot()
        if hasattr(self, "live_panel") and hasattr(self.live_panel, "row_layout") and hasattr(self, "filters_common_layout"):
            if is_today:
                if self.live_panel.row_layout.indexOf(self.holding_date) < 0:
                    idx = self.live_panel.row_layout.indexOf(self.live_panel.trend_tabs)
                    self.live_panel.row_layout.insertWidget(max(0, idx), self.holding_date)
            else:
                if self.filters_common_layout.indexOf(self.holding_date) < 0:
                    idx = self.filters_common_layout.indexOf(self.stock)
                    self.filters_common_layout.insertWidget(max(0, idx), self.holding_date)
        if hasattr(self, "global_asset_filter"):
            self.global_asset_filter.setVisible(self.is_global_asset_page())
            if hasattr(self, "live_panel") and hasattr(self, "live_panel_host_layout"):
                in_overview = self.pages.currentIndex() == 2
                if in_overview:
                    if self.global_asset_filter.inline_layout.indexOf(self.live_panel) < 0:
                        self.global_asset_filter.inline_layout.addWidget(self.live_panel)
                    self.global_asset_filter.inline_host.setVisible(True)
                    self.live_panel_host.setVisible(False)
                else:
                    if self.live_panel_host_layout.indexOf(self.live_panel) < 0:
                        self.live_panel_host_layout.addWidget(self.live_panel)
                    self.global_asset_filter.inline_host.setVisible(False)
                    self.live_panel_host.setVisible(self.pages.currentIndex() == 3)
        self.holding_date.setVisible(is_today or self.broker_people_view())
        overview = self.pages.currentIndex() == 2
        self.overview_currency.setVisible(overview)
        only_overview = self.shared_asset_page() and not overview
        self.person.setVisible(not (only_overview or self.broker_people_view()))
        for control in (self.accounts, self.stock, self.search, self.advanced_button, self.filter_reset):
            control.setVisible(not only_overview)
        self.advanced_panel.setVisible(not only_overview and self.advanced_button.isChecked())
        self.ledger.setEnabled(not self.broker_people_view())
        self.live_panel.summary.setVisible(not (overview or is_today or self.broker_people_view()))
        self.date_button.setVisible(not self.fixed_asset_period())
        if self.fixed_asset_period():
            self.date_button.menu().hide()
        monthly = self.monthly_filter()
        self.start.set_month_mode(monthly)
        self.as_of.set_month_mode(monthly, month_end=True)
        self.start_enabled.setText('限制起始月份' if monthly else '限制起始日期')
        self.update_filter_chips()

    def make_trade_filters(self):
        return TradeFilters(self.side.currentData(), self.link_status.currentData(), self.source_file.text().strip(), self.include_reversed.isChecked(), self.include_reference.isChecked())

    def update_filter_chips(self):
        monthly = self.monthly_filter()
        fmt = 'yyyy-MM' if monthly else 'yyyy-MM-dd'
        start = self.start.date().toString(fmt) if self.start_enabled.isChecked() else ('2025-01' if monthly else '2025-01-01')
        end = self.as_of.date().toString(fmt)
        self.date_button.setText(f"{start} – {end}")
        chips = []
        for name in COMBOS:
            if self.shared_asset_page() and name in ("person", "stock"):
                continue
            if self.broker_people_view() and name in ('person', 'ledger'):
                continue
            control = getattr(self, name)
            if control.currentIndex():
                chips.append((name, control.currentText()))
        if self.accounts.selected_ids() and not self.shared_asset_page():
            chips.append(("accounts", self.accounts.text()))
        for name in CHECKS:
            if name == 'start_enabled' and self.fixed_asset_period():
                continue
            control = getattr(self, name)
            if control.isChecked() and control.text():
                chips.append((name, control.text()))
        for name in ("search", "source_file"):
            value = getattr(self, name).text().strip()
            if value:
                chips.append((name, value[:18] + ("…" if len(value) > 18 else "")))
        self.chips.set_filters(() if self.today_snapshot() else chips)

    def clear_filter(self, name):
        control = getattr(self, name)
        self._filter_batch = True
        if name == "accounts":
            control.reset()
        elif name in COMBOS:
            control.setCurrentIndex(0)
        elif name in CHECKS:
            control.setChecked(False)
            if name == "start_enabled":
                if hasattr(self, "sync_maximum_dates"):
                    self.sync_maximum_dates()
                self.start.setDate(QDate(2025, 1, 1))
                self.as_of.setDate(QDate.currentDate())
        else:
            control.clear()
        self._filter_batch = False
        self.search_timer.stop()
        self.filters_changed()

    def reset_filters(self):
        self._filter_batch = True
        for name in COMBOS:
            getattr(self, name).setCurrentIndex(0)
        personal = -1
        for i in range(self.person.count()):
            text = self.person.itemText(i)
            if text == "个人" or text.startswith("个人"):
                personal = i
                break
        if personal >= 0:
            self.person.setCurrentIndex(personal)
        for name in CHECKS:
            getattr(self, name).setChecked(False)
        self.search.clear()
        if hasattr(self, "stock"):
            self.stock.setCurrentIndex(0)
            if hasattr(self.stock, "lineEdit") and self.stock.lineEdit():
                self.stock.lineEdit().clear()
        self.source_file.clear()
        self.accounts.reset()
        if hasattr(self, "sync_maximum_dates"):
            self.sync_maximum_dates()
        self.start.setDate(QDate(2025, 1, 1))
        self.as_of.setDate(QDate.currentDate())
        self.holding_date.setDate(QDate.currentDate())
        self.start_enabled.setChecked(True)
        self._filter_batch = False
        self.search_timer.stop()
        self.filters_changed()

    def reset_asset_filters(self):
        if self.ownership_view():
            self.asset_page.ownership_page.reset();return
        if hasattr(self, "dashboard"):
            month = self.dashboard.month.findText(QDate.currentDate().toString("yyyy-MM"))
            year = self.dashboard.year.findText(QDate.currentDate().toString("yyyy"))
            if month >= 0:
                self.dashboard.month.setCurrentIndex(month)
            if year >= 0:
                self.dashboard.year.setCurrentIndex(year)
        if hasattr(self, "asset_page"):
            if hasattr(self.asset_page, "local_search"):
                self.asset_page.local_search.clear()
            if hasattr(self.asset_page, "channel_overview"):
                self.asset_page.channel_overview.selected_channel = None
                self.asset_page.channel_overview.update()
            if hasattr(self.asset_page, "stock_status_filter"):
                self.asset_page.stock_status_filter.setCurrentIndex(0)
            if getattr(self.asset_page, "broker_page", None):
                broker = self.asset_page.broker_page
                if broker.stock.count():
                    broker.stock.setCurrentIndex(0)
                broker.chart.person = None
                if hasattr(broker, "summary"):
                    broker.summary.clearSelection()
                if hasattr(broker, "detail"):
                    broker.detail.clearSelection()
            self.asset_page.apply_local_filter()
        if hasattr(self, "earnings_page"):
            self.earnings_page.month.setDate(QDate.currentDate())
        self.reset_filters()
        self.ensure_analytics()

    def capture_state(self):
        state = {name: getattr(self, name).currentData() for name in COMBOS}
        state.update({name: getattr(self, name).isChecked() for name in CHECKS})
        state.update({name: getattr(self, name).text() for name in ("search", "source_file")})
        state.update({name: getattr(self, name).date().toString("yyyy-MM-dd") for name in ("as_of", "start", "holding_date")})
        state.update(accounts=self.accounts.selected_ids(), page_number=self.page_number, sort_column=self.sort_column, descending=self.descending,
                     scroll=self.table.verticalScrollBar().value(), horizontal_scroll=self.table.horizontalScrollBar().value(),
                     reports=(self.asset_page.selector.currentText(), self.performance_page.selector.currentText()))
        return state

    def apply_extra_state(self, state):
        for name in ("side", "link_status"):
            control = getattr(self, name)
            control.setCurrentIndex(max(0, control.findData(state.get(name))))
        self.source_file.setText(state.get("source_file", ""))
        for name in ("include_reversed", "include_reference"):
            getattr(self, name).setChecked(state.get(name, False))
        self.update_filter_chips()

    def apply_state(self, state):
        self._filter_batch = True
        self.disabled.setChecked(state.get("disabled", False))
        self._populate_persons()
        for name in COMBOS:
            control = getattr(self, name)
            control.setCurrentIndex(max(0, control.findData(state.get(name))))
        for name in CHECKS:
            getattr(self, name).setChecked(state.get(name, False))
        for name in ("search", "source_file"):
            getattr(self, name).setText(state.get(name, ""))
        for name in ("as_of", "start", "holding_date"):
            if state.get(name):
                getattr(self, name).setDate(QDate.fromString(state[name], "yyyy-MM-dd"))
        for identifier, action in self.accounts.actions_by_id.items():
            action.setChecked(identifier in (state.get("accounts") or ()))
        self.page_number = state.get("page_number", 0)
        self.sort_column = state.get("sort_column", 0)
        self.descending = state.get("descending", True)
        order = Qt.SortOrder.DescendingOrder if self.descending else Qt.SortOrder.AscendingOrder
        for header in (self.table.horizontalHeader(), self.table.frozen.horizontalHeader()):
            header.setSortIndicatorShown(True)
            header.setSortIndicator(self.sort_column, order)
        for page, report in zip((self.asset_page, self.performance_page), state.get("reports", ())):
            page.selector.setCurrentText(report)
        self._filter_batch = False
        self.search_timer.stop()
        if hasattr(self, "global_asset_filter"):
            from portfolio.ui.global_asset_filter import GlobalAssetFilterState
            self._syncing_global_filter = True
            try:
                self.global_asset_filter.set_state(
                    GlobalAssetFilterState.normalized(
                        self.person.currentData(),
                        self.accounts.selected_ids(),
                        self.stock.currentData(),
                    ),
                    emit=False,
                )
            finally:
                self._syncing_global_filter = False
        self.update_filter_chips()

    def route_changed(self, page, target):
        if page == 26:
            page, target = 27, None
        legacy_cash_tab = page == 4 and target == "月度净投入明细"
        if legacy_cash_tab:
            page, target = 24, "每月持仓收益"
        if page == 10 or (page == 3 and target in ('replay', '交易回放')):
            # 证券详情/历史资产回放已合并下线，平滑映射跳转至功能更完备的「交易明细」
            page = 0
            target = None
        if page == 3 and target in ('当前持仓', '股票汇总', '人员资产', '券商资产', '渠道汇总'):
            # 兼容旧导航入口，自动映射跳转至统一「持仓管理」对应的视图与筛选
            page = 22
            if hasattr(self, 'holdings_page'):
                if target == '当前持仓':
                    self.holdings_page.set_view("detail", dimension="person", status="持有中")
                elif target == '股票汇总':
                    self.holdings_page.set_view("detail", dimension="stock")
                elif target == '人员资产':
                    self.holdings_page.set_view("detail", dimension="person")
                elif target in ('券商资产', '渠道汇总'):
                    self.holdings_page.set_view("detail", dimension="broker")
        if page == 4 and target == "清仓收益":
            page, target = 22, None
            self.holdings_page.open_closed_positions()
        route = (page, target)
        if not self._restoring_history and route != self._route:
            if self._history:
                self._history[self._history_index] = (self._route, getattr(self, "_drill_origin", None) or self.capture_state())
            self._history = self._history[:self._history_index + 1]
            self._history.append((route, self.capture_state()))
            self._history_index = len(self._history) - 1
        self._route = route
        self.pages.setCurrentIndex(page)
        trade_page = page == 0 and hasattr(self, "trade_center")
        self.description.setVisible(not trade_page)
        self.trade_refresh_button.setVisible(trade_page)
        if hasattr(self, "holdings_page") and hasattr(self.holdings_page, "mode_box"):
            self.holdings_page.mode_box.hide()
        if hasattr(self, "global_asset_filter") and hasattr(self.global_asset_filter, "set_trailing_widget"):
            self.global_asset_filter.set_trailing_widget(
                self.trade_center.top_advanced_button if trade_page and hasattr(self.trade_center, "top_advanced_button") else None
            )
        self.refresh_button.setText("重连数据源" if trade_page else "刷新")
        self.refresh_button.setToolTip("重新打开当前数据库并检查结构 · ⌘R" if trade_page else "刷新当前数据源 · ⌘R")
        self.heading.setToolTip(str(self.info.path) if trade_page and self.info else "")
        if self.fixed_asset_period() and self.start_enabled.isChecked():
            self._filter_batch = True
            if hasattr(self, "sync_maximum_dates"):
                self.sync_maximum_dates()
            self.start_enabled.setChecked(False)
            self.start.setDate(QDate(2025, 1, 1))
            self.as_of.setDate(QDate.currentDate())
            self._filter_batch = False
        self.live_panel.setVisible(page in (2, 3))
        title = TITLES[page]
        if page in (3, 4) and isinstance(target, str):
            report = self.asset_page if page == 3 else self.performance_page
            report.selector.setCurrentText("交易回放" if target == "replay" else target)
            if page == 3 and target == '当前持仓' and self.live_panel.enabled.isChecked() and '实时持仓' in report.reports:
                report.selector.setCurrentText('实时持仓')
            if page == 3 and target == '股票归属' and report.broker_page and report.broker_page.mode.currentText() != '股票归属':
                report.broker_page.mode.setCurrentText('股票归属')
            elif page == 3 and target == '渠道汇总' and report.broker_page and report.broker_page.mode.currentText() == '股票归属':
                report.broker_page.mode.setCurrentIndex(0)
            title = report.selector.currentText()
        elif page in (3, 4):
            title = (self.asset_page if page == 3 else self.performance_page).selector.currentText()
        if page == 5 and isinstance(target, int):
            self.charts_page.selector.setCurrentIndex(target)
            if hasattr(self.charts_page, "sync_person_from_main"):
                self.charts_page.sync_person_from_main(self.person.currentData())
            if hasattr(self.charts_page, "sync_broker_from_main"):
                self.charts_page.sync_broker_from_main(self.accounts.current_broker_name())
        if page == 17:
            if isinstance(target, str):
                self.top_days_page.set_view_mode(target)
                title = "Top月汇总" if target == "month" else "Top日汇总"
            else:
                title = "Top日/月汇总"
        self.heading.setText(title)
        if self.broker_people_view():
            self.heading.setText('股票归属' if self.asset_page.selector.currentText() == '股票归属' else '券商资产 · 人员盈亏')
        if self.ownership_view():
            self.heading.setText('股票归属与成本分析')
            self.description.setText('查看单只股票在不同人员名下的持仓分布、成本与收益表现。')
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.hide()
            self.filters_widget.hide();self.live_panel.hide();self.banner.hide()
            self.asset_reset_button.show();self.asset_page.ownership_page.activate()
            self.update_history_buttons();return
        if page == 0 and hasattr(self, "trade_center"):
            self.heading.setText("交易明细")
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.show()
                if hasattr(self.trade_center, "sync_from_global_filter"):
                    self.trade_center.sync_from_global_filter(self.global_asset_filter.state())
            self.filters_widget.hide();self.stat_widget.hide();self.live_panel.hide();self.banner.hide()
            self.side.hide();self.export_button.show();self.asset_reset_button.hide()
            self.export_button.setToolTip("导出当前筛选的全部匹配交易")
            self.trade_center.activate();self.update_history_buttons();return
        if page == 23 and hasattr(self, "daily_performance_page"):
            self.heading.setText("每日持仓收益")
            self.description.setText("查看历史每日的持仓市值变化与收益表现，支持按人员、券商渠道、股票等维度下钻分析。")
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.show()
            self.filters_widget.hide();self.stat_widget.hide();self.live_panel.hide();self.banner.hide()
            self.side.hide();self.export_button.hide();self.asset_reset_button.hide()
            if hasattr(self.daily_performance_page, "sync_from_global_filter") and hasattr(self, "global_asset_filter"):
                self.daily_performance_page.sync_from_global_filter(self.global_asset_filter.state())
            else:
                self.daily_performance_page.sync_person_from_main(self.person.currentData())
                self.daily_performance_page.sync_broker_from_main(self.accounts.current_broker_name())
            self.daily_performance_page.activate()
            self.ensure_analytics()
            if self.analytics and getattr(self.analytics, "scope", None) == self.make_scope():
                self.daily_performance_page.update_data(self.analytics)
            self.update_history_buttons();return
        if page == 24 and hasattr(self, "monthly_performance_page"):
            self.heading.setText("每月持仓收益")
            self.description.setText("查看历史每月的持仓市值变化与收益表现，支持按人员、券商渠道、股票等维度下钻分析。")
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.show()
            self.filters_widget.hide();self.stat_widget.hide();self.live_panel.hide();self.banner.hide()
            self.side.hide();self.export_button.hide();self.asset_reset_button.hide()
            if hasattr(self.monthly_performance_page, "sync_from_global_filter") and hasattr(self, "global_asset_filter"):
                self.monthly_performance_page.sync_from_global_filter(self.global_asset_filter.state())
            else:
                self.monthly_performance_page.sync_person_from_main(self.person.currentData())
                self.monthly_performance_page.sync_broker_from_main(self.accounts.current_broker_name())
            self.monthly_performance_page.activate()
            if legacy_cash_tab:
                self.monthly_performance_page.tab_bar.setCurrentIndex(3)
            self.ensure_analytics()
            if self.analytics and getattr(self.analytics, "scope", None) == self.make_scope():
                self.monthly_performance_page.update_data(self.analytics)
            self.update_history_buttons();return
        if page == 25 and hasattr(self, "monthly_scalping_page"):
            self.heading.setText("每月微操收益")
            self.description.setText("跟踪每月通过短线微操（同月买卖配对）获得的收益，评估你的短线交易表现。")
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.hide()
            self.filters_widget.hide();self.stat_widget.hide();self.live_panel.hide();self.banner.hide()
            self.side.hide();self.export_button.hide();self.asset_reset_button.hide()
            if hasattr(self.monthly_scalping_page, "sync_person_from_main"):
                self.monthly_scalping_page.sync_person_from_main(self.person.currentData())
            if hasattr(self.monthly_scalping_page, "sync_broker_from_main"):
                self.monthly_scalping_page.sync_broker_from_main(self.accounts.current_broker_name())
            self.monthly_scalping_page.activate()
            if self.analytics:
                self.monthly_scalping_page.update_data(self.analytics)
            self.update_history_buttons();return
        if page in (27, 28, 29, 30):
            descs = {
                27: "查看支付宝与天天基金的持仓、市值及收益情况。",
                28: "按日追踪支付宝与天天基金的持仓市值、日度盈亏、累计收益与净投入变化（自 2022-01-01 起）。",
                29: "按月追踪支付宝与天天基金的月末市值、月度盈亏、累计收益与净投入变化（自 2022-01 起）。",
                30: "查看支付宝与天天基金的历史申购、定投、赎回、分红与转换交易流水。",
            }
            self.description.setText(descs[page])
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.hide()
            for widget in (self.filters_widget, self.stat_widget, self.live_panel, self.banner,
                           self.side, self.export_button, self.asset_reset_button):
                widget.hide()
            if page == 27:
                self.domestic_holdings_page.reload()
            elif page == 28:
                self.domestic_daily_performance_page.reload()
            elif page == 29:
                self.domestic_monthly_performance_page.reload()
            else:
                self.domestic_trades_page.reload()
            self.update_history_buttons()
            return
        if page == 32 and hasattr(self, "lake_writer_archive_page"):
            self.description.setText(DESCRIPTIONS[32])
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.hide()
            for widget in (self.filters_widget, self.stat_widget, self.live_panel, self.banner,
                           self.side, self.export_button, self.asset_reset_button):
                widget.hide()
            self.lake_writer_archive_page.reload()
            self.update_history_buttons()
            return
        if page == 33 and hasattr(self, "after_hours_report_page"):
            self.description.setText(DESCRIPTIONS[33])
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.hide()
            for widget in (self.filters_widget, self.stat_widget, self.live_panel, self.banner,
                           self.side, self.export_button, self.asset_reset_button):
                widget.hide()
            if getattr(self, "info", None) and getattr(self.info, "persons", None):
                self.after_hours_report_page.populate_persons(self.info.persons)
                self.after_hours_report_page.sync_person_from_main(self.person.currentData(), self.info.persons)
            self.after_hours_report_page.reload()
            self.update_history_buttons()
            return
        if page == 34 and hasattr(self, "domestic_trend_page"):
            self.description.setText(DESCRIPTIONS[34])
            if hasattr(self, "global_asset_filter"):
                self.global_asset_filter.hide()
            for widget in (self.filters_widget, self.stat_widget, self.live_panel, self.banner,
                           self.side, self.export_button, self.asset_reset_button):
                widget.hide()
            self.domestic_trend_page.reload()
            self.update_history_buttons()
            return
        self.sync_date_granularity()
        self.description.setText("按日期查看持仓、当日盈亏与累计盈亏；今天每10秒刷新行情，历史日期使用收盘数据。" if self.today_snapshot() else DESCRIPTIONS[page])
        if page == 17:
            if target == "month":
                self.description.setText("查看历史最高与最低单月持仓收益与收益率汇总（最爽与最惨月份极值）。")
            elif target == "day":
                self.description.setText("查看历史最高与最低单日持仓收益与收益率汇总（最爽与最惨交易日极值）。")
        if self.broker_people_view():
            self.description.setText('查看某只股票在各券商渠道各人员的持有股数与占比。' if self.asset_page.selector.currentText() == '股票归属' else '选择渠道与日期，查看人员当日/累计盈亏；切换“股票归属”查看某只股票各人持有股数与占比。')
        self.stat_widget.setVisible(page == 0)
        self.side.setVisible(page == 0)
        self.export_button.setVisible(page == 0)
        is_asset = page == 2 or page == 14 or (
            page == 3 and (
                target in ('今日盈亏', '当前持仓', '实时持仓', '股票汇总', '人员资产', '券商资产', '渠道汇总', '股票归属') or
                self.asset_page.selector.currentText() in ('今日盈亏', '当前持仓', '实时持仓', '股票汇总', '人员资产', '券商资产', '渠道汇总', '股票归属')
            )
        )
        show_global = self.is_global_asset_page()
        if hasattr(self, "global_asset_filter"):
            self.global_asset_filter.setVisible(show_global)
        self.asset_reset_button.setVisible(is_asset and not (page == 14 or self.today_snapshot() or show_global))
        if hasattr(self.live_panel, 'trend_tabs'):
            self.live_panel.trend_tabs.setVisible(self.today_snapshot())
        self.filters_widget.setVisible((page in range(2, 11) or page in (0, 17)) and not show_global and page != 14)
        if page == 0 and self.current_page:
            self.banner.setText(getattr(self, "_trade_notice", ""))
            self.banner.setVisible(not self.current_page.rows or self.include_reversed.isChecked() or self.include_reference.isChecked())
        elif page not in range(2, 11):
            self.banner.hide()
        if page == 2 and target == "calendar":
            QTimer.singleShot(0, lambda: self.dashboard.scroll.ensureWidgetVisible(self.dashboard.calendar_table))
        if page == 14 and hasattr(self, 'earnings_page'):
            self.earnings_page.activate()
        if page == 17 and self.analytics:
            self.top_days_page.set_analytics(self.analytics)
        if page == 18 and hasattr(self, 'monthly_realtime_page'):
            self.monthly_realtime_page.sync_person_from_main(self.person.currentData())
            self.monthly_realtime_page.set_analytics(self.analytics)
        if page == 22 and hasattr(self, 'holdings_page'):
            if hasattr(self.holdings_page, 'sync_from_global_filter') and hasattr(self, 'global_asset_filter'):
                self.holdings_page.sync_from_global_filter(self.global_asset_filter.state())
            else:
                self.holdings_page.sync_person_from_main(self.person.currentData())
        self.ensure_analytics()
        if page == 0 and self.info is not None and (self.current_page is None or self.current_page.scope != self.make_scope()):
            self.refresh()
        self.update_history_buttons()

    def update_history_buttons(self):
        values = (self._history_index > 0, self._history_index + 1 < len(self._history))
        for button, enabled in zip(self.history_buttons, values):
            button.setEnabled(enabled)
        if hasattr(self, "back_action"):
            self.back_action.setEnabled(values[0])
            self.forward_action.setEnabled(values[1])

    def move_history(self, step):
        index = self._history_index + step
        if not 0 <= index < len(self._history):
            return
        self._history[self._history_index] = (self._route, self.capture_state())
        self._history_index = index
        route, state = self._history[index]
        self._restoring_history = True
        if route[0] in (2, 14, 22, 23, 24) or route in ((3, "今日盈亏"), (3, "股票归属")):
            current = self.capture_state()
            state = {**state, **{key: current[key] for key in ("person", "stock", "accounts")}}
        self.apply_state(state)
        self.navigation.select(*route)
        for page, report in zip((self.asset_page, self.performance_page), state.get("reports", ())):
            page.selector.setCurrentText(report)
        self._pending_scroll = (state.get("scroll", 0), state.get("horizontal_scroll", 0))
        self.refresh()
        self._restoring_history = False
        self.update_history_buttons()

    def focus_page_search(self):
        target = getattr(self.pages.currentWidget(), "local_search", None) or self.search
        if not target.isVisible():
            self.navigation.setCurrentRow(0)
            target = self.search
        target.setFocus()
        target.selectAll()

    def ensure_analytics(self):
        if self.ownership_view():
            self.asset_page.ownership_page.activate();return
        if not self._filter_batch and self.pages.currentIndex() == 21:
            self.monitor_page.activate()
            return
        if not self._filter_batch and self.pages.currentIndex() == 14:
            self.earnings_page.activate()
            return
        if self._filter_batch or self.info is None or not self.filters_widget.isEnabled() or self.pages.currentIndex() not in (*range(2, 11), 15, 16, 17, 18, 22, 23, 24):
            return
        scope = self.make_scope()
        if self.broker_people_view():
            bundle = self.asset_page.broker_page.bundle
            if bundle is not None and bundle.aggregate.scope == scope:
                if self.analytics is not bundle.aggregate or self.asset_page.broker_page.result is None:
                    self._analytics_ready(bundle.aggregate)
                else:
                    self.asset_page.broker_page.show_result()
                return
            if getattr(self, '_people_scope', None) == scope:
                return
            self.asset_page.broker_page.clear()
            self._people_scope = scope
            self.banner.show_status('正在按人员回放持仓与收益…', 'loading')
            self._submit('people', lambda cancel: self.analytics_service.calculate_people(scope, cancel=cancel), self._people_ready)
            return
        if self.analytics and self.analytics.scope == scope:
            if self.pages.currentIndex() == 2 and hasattr(self, "dashboard") and self.dashboard.analytics is not self.analytics:
                self.dashboard.set_analytics(self.analytics)
            if self.pages.currentIndex() == 22 and hasattr(self, "holdings_page"):
                self.holdings_page.set_analytics(self.analytics)
            if self.pages.currentIndex() == 17 and self.top_days_page.analytics is not self.analytics:
                self.top_days_page.set_analytics(self.analytics)
            if self.pages.currentIndex() == 18 and hasattr(self, 'monthly_realtime_page'):
                self.monthly_realtime_page.set_analytics(self.analytics)
            if self.banner.property("state") == "loading":
                self.banner.hide()
            return
        if self._analytics_scope == scope:
            active_job = self.jobs.get("analytics")
            if active_job is not None and not active_job.cancel.is_set():
                return
            self._analytics_scope = None
        self._analytics_scope = scope
        if self.pages.currentIndex() == 22 and hasattr(self, "holdings_page"):
            self.banner.hide()
            self.holdings_page.set_inline_status("正在计算当前范围的持仓与收益…")
        else:
            self.banner.show_status("正在计算当前范围的持仓与收益…", "loading")
        service = self.analytics_service
        self._submit("analytics", lambda cancel: service.calculate(scope, cancel=cancel), self._analytics_ready)

    def restore_scroll(self):
        value = self._pending_scroll
        if value is not None:
            self._pending_scroll = None
            QTimer.singleShot(0, lambda: (self.table.verticalScrollBar().setValue(value[0]), self.table.horizontalScrollBar().setValue(value[1])))
