"""国内资产 · 资产走势图页面：视觉风格与取值规则全面对齐美股「资产走势图」。"""
from __future__ import annotations

from decimal import Decimal
from typing import Any

from PySide6.QtCore import QTimer, Signal
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from portfolio.domestic.trend import (
    DomesticTrendDataset,
    DomesticTrendResult,
    build_domestic_daily_drill_chart,
    build_domestic_trend,
    load_domestic_trend_dataset,
)
from portfolio.ui.charts_page import ZERO, AssetKpiCard, ChartCanvas


class DomesticTrendPage(QWidget):
    """国内资产走势图页面：顶部 3 张 KPI 卡片 + 独立筛选卡片 + 月度/日度下钻组合图。"""

    error = Signal(str)

    def __init__(self, host: Any = None, parent: QWidget | None = None):
        super().__init__(parent)
        self.host = host
        self._dataset: DomesticTrendDataset | None = None
        self._result: DomesticTrendResult | None = None
        self._monthly_chart = None
        self._loading = False
        self._loaded_once = False
        self._syncing_controls = False

        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(180)
        self._search_timer.timeout.connect(self._recompute_chart)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(16, 12, 16, 12)
        outer.setSpacing(10)

        # 1. 页内 Header（对齐美股资产走势图）
        header = QWidget()
        h_layout = QHBoxLayout(header)
        h_layout.setContentsMargins(0, 0, 0, 0)
        h_layout.setSpacing(12)

        title_col = QVBoxLayout()
        title_col.setContentsMargins(0, 0, 0, 0)
        title_col.setSpacing(2)

        self.page_title = QLabel("国内资产走势图")
        self.page_title.setStyleSheet(
            "font-size: 18px; font-weight: 700; color: #17253D;"
        )
        title_col.addWidget(self.page_title)

        self.page_subtitle = QLabel("查看国内基金与A股累计净买入、资产市值及投资表现")
        self.page_subtitle.setStyleSheet("font-size: 12px; color: #64748B;")
        title_col.addWidget(self.page_subtitle)
        h_layout.addLayout(title_col)
        h_layout.addStretch()

        self.status_badge = QLabel("等待加载…")
        self.status_badge.setStyleSheet(
            "font-size: 11px; color: #475569; background: #F1F5F9; "
            "border-radius: 6px; padding: 4px 10px;"
        )
        h_layout.addWidget(self.status_badge)

        self.btn_refresh = QPushButton("↻ 刷新")
        self.btn_refresh.setFixedHeight(28)
        self.btn_refresh.setStyleSheet(
            "QPushButton { background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 6px; padding: 0 12px; font-size: 12px; color: #475569; }"
            "QPushButton:hover { background: #F8FAFC; color: #1E293B; }"
        )
        self.btn_refresh.clicked.connect(lambda: self.reload(force=True))
        h_layout.addWidget(self.btn_refresh)

        self.btn_export_png = QPushButton("📥 导出 PNG")
        self.btn_export_png.setFixedHeight(28)
        self.btn_export_png.setStyleSheet(
            "QPushButton { background: #2563EB; border: none; border-radius: 6px; padding: 0 14px; font-size: 12px; font-weight: 600; color: #FFFFFF; }"
            "QPushButton:hover { background: #1D4ED8; }"
        )
        self.btn_export_png.clicked.connect(self.export_png)
        h_layout.addWidget(self.btn_export_png)

        outer.addWidget(header)

        # 2. 顶部 3 张 KPI 卡片（资产市值、累计净买入、市值差额）
        kpi_container = QWidget()
        kpi_layout = QHBoxLayout(kpi_container)
        kpi_layout.setContentsMargins(0, 0, 0, 0)
        kpi_layout.setSpacing(12)

        self.card_market_val = AssetKpiCard("资产市值", "stock", self)
        self.card_net_buy = AssetKpiCard("累计净买入", "invest", self)
        self.card_diff = AssetKpiCard("市值差额", "pnl", self)

        kpi_layout.addWidget(self.card_market_val)
        kpi_layout.addWidget(self.card_net_buy)
        kpi_layout.addWidget(self.card_diff)
        outer.addWidget(kpi_container)

        # 3. 独立白色圆角筛选卡片
        self.filter_card = QFrame()
        self.filter_card.setObjectName("DomesticTrendFilterCard")
        self.filter_card.setStyleSheet(
            """
            QFrame#DomesticTrendFilterCard {
                background: #FFFFFF;
                border: 1px solid #E5EAF1;
                border-radius: 10px;
            }
            QLabel {
                font-size: 12px;
                color: #64748B;
                font-weight: 500;
            }
            QComboBox, QLineEdit {
                background: #FFFFFF;
                border: 1px solid #E2E8F0;
                border-radius: 6px;
                padding: 4px 8px;
                font-size: 12px;
                color: #1E293B;
                min-height: 20px;
            }
            QComboBox:hover, QLineEdit:focus {
                border-color: #2563EB;
            }
            QPushButton {
                background: #F8FAFC;
                border: 1px solid #E2E8F0;
                border-radius: 6px;
                padding: 4px 10px;
                font-size: 12px;
                color: #475569;
                font-weight: 500;
                min-height: 20px;
            }
            QPushButton:hover {
                background: #F1F5F9;
                color: #1E293B;
            }
            QPushButton:checked {
                background: #2563EB;
                border-color: #2563EB;
                color: #FFFFFF;
                font-weight: 600;
            }
            QCheckBox {
                font-size: 12px;
                color: #475569;
                spacing: 6px;
            }
        """
        )

        f_layout = QHBoxLayout(self.filter_card)
        f_layout.setContentsMargins(14, 10, 14, 10)
        f_layout.setSpacing(10)

        f_layout.addWidget(QLabel("渠道"))
        self.platform_combo = QComboBox()
        self.platform_combo.addItem("全部渠道")
        self.platform_combo.setMinimumWidth(104)
        self.platform_combo.currentTextChanged.connect(lambda *_: self._on_filter_changed())
        f_layout.addWidget(self.platform_combo)

        f_layout.addWidget(QLabel("分类"))
        self.type_combo = QComboBox()
        self.type_combo.addItems(["全部类型", "基金", "股票"])
        self.type_combo.setMinimumWidth(116)
        self.type_combo.currentTextChanged.connect(lambda *_: self._on_filter_changed())
        f_layout.addWidget(self.type_combo)

        self.keyword_input = QLineEdit()
        self.keyword_input.setPlaceholderText("🔍 代码或名称")
        self.keyword_input.setMaximumWidth(145)
        self.keyword_input.textChanged.connect(lambda *_: self._search_timer.start())
        f_layout.addWidget(self.keyword_input)

        # 快捷时间区间按钮（默认选中「全部」）
        self._range_group = QButtonGroup(self)
        self._range_group.setExclusive(False)
        self._range_buttons: dict[str, QPushButton] = {}
        for key, text in (("all", "全部"), ("2y", "近2年"), ("1y", "近1年"), ("ytd", "今年")):
            btn = QPushButton(text)
            btn.setCheckable(True)
            btn.setChecked(key == "all")
            btn.clicked.connect(lambda _checked, k=key: self._apply_quick_range(k))
            self._range_group.addButton(btn)
            self._range_buttons[key] = btn
            f_layout.addWidget(btn)

        f_layout.addWidget(QLabel("区间"))
        self.start_month_combo = QComboBox()
        self.start_month_combo.setMinimumWidth(92)
        self.start_month_combo.currentTextChanged.connect(lambda *_: self._on_manual_month_changed())
        f_layout.addWidget(self.start_month_combo)

        f_layout.addWidget(QLabel("—"))
        self.end_month_combo = QComboBox()
        self.end_month_combo.setMinimumWidth(92)
        self.end_month_combo.currentTextChanged.connect(lambda *_: self._on_manual_month_changed())
        f_layout.addWidget(self.end_month_combo)

        self.include_money_cb = QCheckBox("包含货币基金")
        self.include_money_cb.setChecked(False)
        self.include_money_cb.toggled.connect(lambda *_: self._on_filter_changed())
        f_layout.addWidget(self.include_money_cb)

        f_layout.addStretch()

        self.btn_reset = QPushButton("↻ 重置")
        self.btn_reset.setStyleSheet(
            "QPushButton { background: #FFFFFF; border: 1px solid #E2E8F0; color: #64748B; }"
            "QPushButton:hover { background: #F8FAFC; color: #1E293B; }"
        )
        self.btn_reset.clicked.connect(self.reset_filters)
        f_layout.addWidget(self.btn_reset)

        outer.addWidget(self.filter_card)

        # 4. 主图表画布（支持 Tooltip 悬停、点击月柱下钻日度走势与返回月度总览）
        self.canvas = ChartCanvas(card_mode=True)
        self.canvas.drill_month.connect(self.drill_down_month)
        self.canvas.back_to_monthly.connect(self.restore_monthly_chart)
        outer.addWidget(self.canvas, 1)

    def showEvent(self, event):
        super().showEvent(event)
        if not self._loaded_once and not self._loading:
            self.reload()

    def reload(self, *, force: bool = False):
        """从本地只读国内资产数据库异步加载最新行情与交易快照。"""
        if self._loading and not force:
            return
        self._loading = True
        self.status_badge.setText("正在加载国内资产走势…")

        def task(_cancel):
            return load_domestic_trend_dataset()

        def ready(dataset: DomesticTrendDataset):
            self._loading = False
            self._loaded_once = True
            self.set_dataset(dataset)

        if self.host is not None and hasattr(self.host, "_submit"):
            self.host._submit("domestic_trend", task, ready)
        else:
            ready(task(lambda: False))

    def set_dataset(self, dataset: DomesticTrendDataset):
        """注入已加载的 DomesticTrendDataset 并刷新筛选控件与图表（便于测试直注）。"""
        self._dataset = dataset
        self._loaded_once = True
        self._sync_filter_options(dataset)
        self._recompute_chart()

    def _sync_filter_options(self, dataset: DomesticTrendDataset):
        self._syncing_controls = True
        try:
            cur_p = self.platform_combo.currentText()
            self.platform_combo.clear()
            self.platform_combo.addItem("全部渠道")
            for p in dataset.platforms:
                self.platform_combo.addItem(p)
            self.platform_combo.setCurrentIndex(max(0, self.platform_combo.findText(cur_p)))

            cur_t = self.type_combo.currentText()
            self.type_combo.clear()
            self.type_combo.addItems(["全部类型", "基金", "股票"])
            for ft in dataset.fund_types:
                if ft not in ("基金", "股票"):
                    self.type_combo.addItem(ft)
            self.type_combo.setCurrentIndex(max(0, self.type_combo.findText(cur_t)))

            months = sorted({d.isoformat()[:7] for d in dataset.days})
            cur_s = self.start_month_combo.currentText()
            cur_e = self.end_month_combo.currentText()
            self.start_month_combo.clear()
            self.end_month_combo.clear()
            for m in months:
                self.start_month_combo.addItem(m)
                self.end_month_combo.addItem(m)

            if months:
                if cur_s in months:
                    self.start_month_combo.setCurrentText(cur_s)
                else:
                    self.start_month_combo.setCurrentIndex(0)
                if cur_e in months:
                    self.end_month_combo.setCurrentText(cur_e)
                else:
                    self.end_month_combo.setCurrentIndex(len(months) - 1)
        finally:
            self._syncing_controls = False

    def _set_active_range_button(self, active_key: str | None):
        for k, btn in self._range_buttons.items():
            btn.setChecked(k == active_key)

    def _apply_quick_range(self, range_key: str):
        if not self._dataset or not self._dataset.days:
            self._set_active_range_button(range_key)
            return
        months = sorted({d.isoformat()[:7] for d in self._dataset.days})
        if not months:
            return
        last_m = months[-1]
        if range_key == "all":
            target_start = months[0]
        elif range_key == "2y":
            target_start = months[max(0, len(months) - 24)]
        elif range_key == "1y":
            target_start = months[max(0, len(months) - 12)]
        else:
            # 今年
            year_prefix = last_m[:4]
            year_months = [m for m in months if m.startswith(year_prefix)]
            target_start = year_months[0] if year_months else months[0]

        self._syncing_controls = True
        try:
            self.start_month_combo.setCurrentText(target_start)
            self.end_month_combo.setCurrentText(last_m)
            self._set_active_range_button(range_key)
        finally:
            self._syncing_controls = False
        self._recompute_chart()

    def _on_manual_month_changed(self):
        if self._syncing_controls:
            return
        s = self.start_month_combo.currentText()
        e = self.end_month_combo.currentText()
        if s and e and s > e:
            self._syncing_controls = True
            self.end_month_combo.setCurrentText(s)
            self._syncing_controls = False
        self._set_active_range_button(None)
        self._recompute_chart()

    def _on_filter_changed(self):
        if self._syncing_controls:
            return
        self._recompute_chart()

    def reset_filters(self):
        """恢复默认全范围与全渠道筛选。"""
        self._syncing_controls = True
        try:
            self.platform_combo.setCurrentIndex(0)
            self.type_combo.setCurrentIndex(0)
            self.keyword_input.clear()
            self.include_money_cb.setChecked(False)
            if self.start_month_combo.count() > 0:
                self.start_month_combo.setCurrentIndex(0)
                self.end_month_combo.setCurrentIndex(self.end_month_combo.count() - 1)
            self._set_active_range_button("all")
        finally:
            self._syncing_controls = False
        self._recompute_chart()

    def _current_filter_kwargs(self) -> dict[str, Any]:
        return {
            "platform": self.platform_combo.currentText(),
            "asset_type": self.type_combo.currentText(),
            "keyword": self.keyword_input.text(),
            "include_money_funds": self.include_money_cb.isChecked(),
        }

    def _recompute_chart(self):
        if self._dataset is None:
            return
        start_m = self.start_month_combo.currentText() or None
        end_m = self.end_month_combo.currentText() or None
        res = build_domestic_trend(
            self._dataset,
            start_month=start_m,
            end_month=end_m,
            **self._current_filter_kwargs(),
        )
        self._result = res
        self._monthly_chart = res.chart
        self.canvas.chart = res.chart
        self.update_kpi_cards(res.chart)
        self.canvas.update()
        as_of = res.as_of or "—"
        self.status_badge.setText(f"截至 {as_of} · {res.matched_count} 只标的")

    def drill_down_month(self, month_key: str):
        """点击月柱时下钻展示当月每日走势明细。"""
        if self._dataset is None:
            return
        daily_chart = build_domestic_daily_drill_chart(
            self._dataset,
            month_key,
            **self._current_filter_kwargs(),
        )
        if daily_chart is None:
            return
        self.canvas.chart = daily_chart
        self.update_kpi_cards(daily_chart)
        self.canvas.update()

    def restore_monthly_chart(self):
        """从每日下钻视图平滑切回月度总览。"""
        if self._monthly_chart is not None:
            self.canvas.chart = self._monthly_chart
            self.update_kpi_cards(self._monthly_chart)
            self.canvas.update()

    def update_kpi_cards(self, chart):
        """根据当前月度或日度 Chart 刷新顶部三张 KPI 卡片与迷你折线图。"""
        if not chart or len(chart.series) < 4:
            self.card_market_val.set_value("—")
            self.card_net_buy.set_value("—")
            self.card_diff.set_value("—")
            return

        points = [dict(s.points) for s in chart.series]
        categories = [k for k, _ in chart.series[3].points if k]
        if not categories:
            self.card_market_val.set_value("—")
            self.card_net_buy.set_value("—")
            self.card_diff.set_value("—")
            return

        principal_map = getattr(chart, "extra", {}).get("principal", {})
        c_history = []
        diff_history = []
        for k in categories:
            v0 = points[0].get(k) or ZERO
            v2 = points[2].get(k) or ZERO
            m = points[3].get(k) or ZERO
            c = principal_map.get(k)
            if c is None:
                c = v0 + v2 if v2 > 0 else v0
            c_history.append(c)
            diff_history.append(m - c)

        valid_indices = [
            i for i, k in enumerate(categories) if points[3].get(k) is not None
        ]
        if valid_indices:
            last_idx = valid_indices[-1]
            latest_m = points[3].get(categories[last_idx]) or ZERO
            latest_c = c_history[last_idx]
            m_spark = [points[3].get(categories[i]) for i in valid_indices]
            c_spark = [c_history[i] for i in valid_indices]
            diff_spark = [diff_history[i] for i in valid_indices]
        else:
            latest_m = ZERO
            latest_c = ZERO
            m_spark = []
            c_spark = []
            diff_spark = []

        latest_diff = latest_m - latest_c
        self.card_market_val.set_value(f"¥{latest_m:,.0f}", history=m_spark)

        c_sign = "-" if latest_c < ZERO else ""
        self.card_net_buy.set_value(f"{c_sign}¥{abs(latest_c):,.0f}", history=c_spark)

        is_gain = latest_diff >= ZERO
        diff_sign = "+" if is_gain else "-"
        diff_text = f"{diff_sign}¥{abs(latest_diff):,.0f}"

        if latest_c and latest_c != ZERO:
            ratio = (latest_diff / latest_c) * Decimal(100)
            badge_text = f"{'↗ +' if is_gain else '↘ '}{ratio:.1f}%"
        else:
            badge_text = "--"

        self.card_diff.set_value(
            diff_text,
            is_gain=is_gain,
            badge_text=badge_text,
            history=diff_spark,
        )

    def export_png(self):
        """将当前国内资产走势图导出为 PNG 图片。"""
        if not self.canvas.chart:
            return
        path, _ = QFileDialog.getSaveFileName(
            self,
            "图表导出（含口径和日期）",
            f"{self.canvas.chart.title}.png",
            "PNG (*.png)",
        )
        if path:
            try:
                self.canvas.export_png(path)
            except (OSError, ValueError):
                self.error.emit("导出未完成：目标已存在或不可写。请选择新文件名。")
