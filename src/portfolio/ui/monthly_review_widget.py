"""美股月度复盘报告桌面端工作台（与盘后复盘日报 2.0 视觉风格 1:1 统一，零横向滚动条）。"""
from __future__ import annotations

import html
from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QEasingCurve, QPropertyAnimation, Qt, QThread, Signal
from PySide6.QtGui import QAction, QGuiApplication
from PySide6.QtWidgets import (
    QButtonGroup,
    QCheckBox,
    QComboBox,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QScrollArea,
    QSizePolicy,
    QSplitter,
    QTabWidget,
    QTextBrowser,
    QVBoxLayout,
    QWidget,
)

from portfolio.paths import DATABASE_PATH
from portfolio.services.after_hours_report import current_ny_now
from portfolio.services.monthly_review_report import (
    MonthlyReviewReportStore,
    ask_monthly_review_followup,
    ensure_monthly_structured,
    generate_monthly_review_report,
    previous_month_str,
    resolve_default_review_month,
)
from portfolio.ui.markdown_render import markdown_to_qt_html


def _clear_layout(layout) -> None:
    while layout.count():
        item = layout.takeAt(0)
        w = item.widget()
        if w is not None:
            w.setParent(None)
            w.deleteLater()
        else:
            sub = item.layout()
            if sub is not None:
                _clear_layout(sub)


def _fmt_money(v, signed: bool = False) -> str:
    if v is None:
        return "—"
    try:
        f = float(v)
    except Exception:
        return "—"
    sign = "+" if (signed and f > 0) else ("-" if f < 0 else "")
    return f"{sign}${abs(f):,.2f}"


def _fmt_pct(v, signed: bool = True) -> str:
    if v is None:
        return "—"
    try:
        f = float(v) * 100.0
    except Exception:
        return "—"
    sign = "+" if (signed and f > 0) else ""
    return f"{sign}{f:.2f}%"


def _tone_color(v) -> str:
    try:
        f = float(v)
    except Exception:
        return "#475569"
    if f > 0:
        return "#16A34A"
    if f < 0:
        return "#DC2626"
    return "#475569"


def _make_wrap_label(text: str = "", style: str = "") -> QLabel:
    lbl = QLabel(text)
    lbl.setWordWrap(True)
    lbl.setMinimumWidth(0)
    lbl.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
    if style:
        lbl.setStyleSheet(style)
    return lbl


class _FitWidthScrollArea(QScrollArea):
    """内容宽度始终锁死在视口内，高度随内容自由伸展，确保零横向滚动条且绝不压扁子卡片。"""

    def _sync_widget_width(self):
        w = self.widget()
        vw = self.viewport().width()
        if w is not None and vw > 0:
            w.setMaximumWidth(vw)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._sync_widget_width()

    def showEvent(self, event):
        super().showEvent(event)
        self._sync_widget_width()


class _MonthlyGenerateWorker(QThread):
    finished_report = Signal(dict)
    failed = Signal(str)

    def __init__(self, month_str: str, person_key: str, run_sync: bool, db_path: Path, store: MonthlyReviewReportStore):
        super().__init__()
        self.month_str = month_str
        self.person_key = person_key
        self.run_sync = run_sync
        self.db_path = db_path
        self.store = store

    def run(self):
        try:
            rep = generate_monthly_review_report(
                month_str=self.month_str,
                person_key=self.person_key,
                run_sync=self.run_sync,
                provider="gemini",
                trigger="manual",
                db_path=self.db_path,
                store=self.store,
            )
            self.finished_report.emit(rep)
        except Exception as exc:
            self.failed.emit(str(exc))


class _MonthlySendEmailWorker(QThread):
    succeeded = Signal(dict)
    failed = Signal(str)

    def __init__(self, report: dict):
        super().__init__()
        self._report = report

    def run(self):
        try:
            from portfolio.services.report_email import send_report_email

            res = send_report_email(self._report, report_kind="monthly")
            self.succeeded.emit(res)
        except Exception as exc:
            self.failed.emit(str(exc))


class _MonthlyFollowupWorker(QThread):
    finished_reply = Signal(dict)
    failed = Signal(str)

    def __init__(self, report: dict, question: str, store: MonthlyReviewReportStore):
        super().__init__()
        self.report = report
        self.question = question
        self.store = store

    def run(self):
        try:
            res = ask_monthly_review_followup(
                self.report,
                self.question,
                provider="gemini",
                store=self.store,
            )
            self.finished_reply.emit(res)
        except Exception as exc:
            self.failed.emit(str(exc))


def _recent_month_options(count: int = 24) -> list[str]:
    now = current_ny_now().date()
    cur = f"{now.year:04d}-{now.month:02d}"
    out = [cur]
    for _ in range(count - 1):
        cur = previous_month_str(cur)
        out.append(cur)
    return out


class MonthlyReviewWidget(QWidget):
    """美股月度复盘工作台（嵌入盘后复盘页顶部「月度复盘」视图）。"""

    personSelectionChanged = Signal(object)

    def __init__(self, parent=None, store: Optional[MonthlyReviewReportStore] = None, db_path: Path = DATABASE_PATH):
        super().__init__(parent)
        self.store = store or MonthlyReviewReportStore()
        self.db_path = db_path
        self._reports: list[dict] = []
        self._current_report: Optional[dict] = None
        self._person_filter: Optional[str] = None
        self._person_id_by_key: dict[str, Optional[int]] = {"个人": 1, "ALL": None}
        self._syncing_person: bool = False
        self._contrib_filter: str = "all"
        self._contrib_sort: str = "month_pnl"
        self._expand_all_contribs: bool = False
        self._expanded_syms: set[str] = set()
        self._sidebar_collapsed: bool = False
        self._prev_review_expanded: bool = False
        self._manage_mode: bool = False
        self._selected_report_ids: set[str] = set()
        self._scroll_anim: Optional[QPropertyAnimation] = None
        self._worker: Optional[_MonthlyGenerateWorker] = None
        self._followup_worker: Optional[_MonthlyFollowupWorker] = None
        self._email_worker: Optional[_MonthlySendEmailWorker] = None
        self._build_ui()
        self.reload()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(10)

        # 顶部控制栏
        top_card = QFrame()
        top_card.setObjectName("card")
        top = QHBoxLayout(top_card)
        top.setContentsMargins(12, 9, 12, 9)
        top.setSpacing(8)

        self.expand_sidebar_btn = QPushButton("» 存档")
        self.expand_sidebar_btn.setStyleSheet(
            "font-size: 11.5px; padding: 4px 8px; color: #2563EB; border: 1px solid #BFDBFE; background: #EFF6FF;"
        )
        self.expand_sidebar_btn.clicked.connect(lambda: self._set_sidebar_collapsed(False))
        self.expand_sidebar_btn.hide()
        top.addWidget(self.expand_sidebar_btn)

        top.addWidget(QLabel("复盘月份："))
        self.month_combo = QComboBox()
        self.month_combo.setEditable(True)
        self.month_combo.setMinimumWidth(118)
        default_m = resolve_default_review_month()
        options = _recent_month_options(24)
        if default_m not in options:
            options.insert(0, default_m)
        for m in options:
            self.month_combo.addItem(m, m)
        idx_def = self.month_combo.findText(default_m)
        if idx_def >= 0:
            self.month_combo.setCurrentIndex(idx_def)
        top.addWidget(self.month_combo)

        top.addWidget(QLabel("范围："))
        self.person_combo = QComboBox()
        self.person_combo.setMinimumWidth(100)
        self.person_combo.addItem("个人", "个人")
        self.person_combo.addItem("全部人员", "ALL")
        self.person_combo.currentIndexChanged.connect(self._on_person_combo_changed)
        top.addWidget(self.person_combo)

        top.addStretch()

        self.status_lbl = QLabel("月末收盘后自动生成「个人」月报 · 支持任意历史月份重算")
        self.status_lbl.setStyleSheet("font-size: 11.5px; color: #64748B;")
        top.addWidget(self.status_lbl)

        self.generate_btn = QPushButton("生成 / 重算月报")
        self.generate_btn.setObjectName("primary")
        self.generate_btn.clicked.connect(self._start_generate)
        top.addWidget(self.generate_btn)

        root.addWidget(top_card)

        # 主体左右分栏
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setChildrenCollapsible(False)

        # 左侧：历史月报存档
        self.left_card = QFrame()
        self.left_card.setObjectName("card")
        self.left_card.setMinimumWidth(205)
        self.left_card.setMaximumWidth(248)
        left_layout = QVBoxLayout(self.left_card)
        left_layout.setContentsMargins(10, 10, 10, 10)
        left_layout.setSpacing(8)

        hdr_l = QHBoxLayout()
        hdr_l.setSpacing(4)
        title_l = QLabel("历史月报存档")
        title_l.setStyleSheet("font-size: 12.5px; font-weight: 700; color: #0F172A;")
        hdr_l.addWidget(title_l)
        hdr_l.addStretch()
        self.count_lbl = QLabel("0 份")
        self.count_lbl.setStyleSheet("font-size: 11.5px; color: #64748B;")
        hdr_l.addWidget(self.count_lbl)

        self.refresh_btn = QPushButton("↻")
        self.refresh_btn.setFixedSize(24, 24)
        self.refresh_btn.setToolTip("刷新历史月报存档列表")
        self.refresh_btn.setStyleSheet(
            "QPushButton { font-size: 13px; padding: 0; border-radius: 6px; border: 1px solid #E2E8F0; background: #F8FAFC; color: #475569; }"
            "QPushButton:hover { border-color: #2563EB; color: #2563EB; background: #EFF6FF; }"
        )
        self.refresh_btn.clicked.connect(lambda: self.reload())
        hdr_l.addWidget(self.refresh_btn)

        self.manage_reports_btn = QPushButton("管理")
        self.manage_reports_btn.setCheckable(True)
        self.manage_reports_btn.setFixedHeight(24)
        self.manage_reports_btn.setStyleSheet(
            "QPushButton { font-size: 11px; padding: 0 7px; border-radius: 6px; border: 1px solid #E2E8F0; background: #F8FAFC; color: #475569; }"
            "QPushButton:hover { border-color: #2563EB; color: #2563EB; background: #EFF6FF; }"
            "QPushButton:checked { border-color: #2563EB; background: #EFF6FF; color: #2563EB; font-weight: 600; }"
        )
        self.manage_reports_btn.clicked.connect(self._toggle_manage_mode)
        hdr_l.addWidget(self.manage_reports_btn)

        self.collapse_sidebar_btn = QPushButton("«")
        self.collapse_sidebar_btn.setFixedSize(24, 24)
        self.collapse_sidebar_btn.setToolTip("收起历史月报存档栏")
        self.collapse_sidebar_btn.setStyleSheet(
            "QPushButton { font-size: 13px; padding: 0; border-radius: 6px; border: 1px solid #E2E8F0; background: #F8FAFC; color: #475569; }"
            "QPushButton:hover { border-color: #2563EB; color: #2563EB; background: #EFF6FF; }"
        )
        self.collapse_sidebar_btn.clicked.connect(lambda: self._set_sidebar_collapsed(True))
        hdr_l.addWidget(self.collapse_sidebar_btn)
        left_layout.addLayout(hdr_l)

        pill_row = QHBoxLayout()
        pill_row.setSpacing(4)
        self._pill_group = QButtonGroup(self)
        for idx, (lbl, pkey) in enumerate((("全部", None), ("个人", "个人"), ("全部人员", "ALL"))):
            btn = QPushButton(lbl)
            btn.setCheckable(True)
            btn.setChecked(idx == 0)
            btn.setMinimumWidth(0)
            btn.setStyleSheet(
                "QPushButton { font-size: 11px; padding: 3px 8px; border-radius: 10px; border: 1px solid #CBD5E1; background: #F8FAFC; color: #475569; }"
                "QPushButton:checked { border-color: #2563EB; background: #EFF6FF; color: #2563EB; font-weight: 600; }"
            )
            btn.clicked.connect(lambda _=False, k=pkey: self._set_person_filter(k))
            self._pill_group.addButton(btn)
            pill_row.addWidget(btn)
        pill_row.addStretch()
        left_layout.addLayout(pill_row)

        self.report_list = QListWidget()
        self.report_list.setSpacing(5)
        self.report_list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.report_list.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.report_list.customContextMenuRequested.connect(self._show_report_context_menu)
        self.report_list.setStyleSheet(
            "QListWidget { border: none; background: transparent; outline: none; }"
            "QListWidget::item { border: 1px solid #E2E8F0; border-radius: 8px; padding: 0px; background: #F8FAFC; }"
            "QListWidget::item:hover { border-color: #CBD5E1; background: #F1F5F9; }"
            "QListWidget::item:selected { border: 1px solid #2563EB; background: #EFF6FF; color: #0F172A; }"
        )
        self.report_list.currentRowChanged.connect(self._on_report_selected)
        left_layout.addWidget(self.report_list, 1)

        # 批量管理底部操作条
        self.batch_bar = QFrame()
        self.batch_bar.setStyleSheet("QFrame { border: 1px solid #CBD5E1; border-radius: 8px; background: #F8FAFC; }")
        bb_l = QHBoxLayout(self.batch_bar)
        bb_l.setContentsMargins(6, 5, 6, 5)
        bb_l.setSpacing(4)
        self.batch_select_all_btn = QPushButton("全选")
        self.batch_select_all_btn.setStyleSheet(
            "QPushButton { font-size: 11px; padding: 3px 7px; border-radius: 6px; border: 1px solid #CBD5E1; background: #FFFFFF; color: #334155; }"
        )
        self.batch_select_all_btn.clicked.connect(self._toggle_select_all_reports)
        bb_l.addWidget(self.batch_select_all_btn)

        self.batch_delete_btn = QPushButton("删除已选 (0)")
        self.batch_delete_btn.setEnabled(False)
        self.batch_delete_btn.setStyleSheet(
            "QPushButton { font-size: 11px; padding: 3px 8px; border-radius: 6px; border: 1px solid #FECACA; background: #FEF2F2; color: #DC2626; font-weight: 600; }"
            "QPushButton:disabled { opacity: 0.45; border-color: #E2E8F0; background: #F1F5F9; color: #94A3B8; }"
        )
        self.batch_delete_btn.clicked.connect(lambda: self._batch_delete_selected(confirm=True))
        bb_l.addWidget(self.batch_delete_btn, 1)

        self.batch_exit_btn = QPushButton("退出")
        self.batch_exit_btn.setStyleSheet(
            "QPushButton { font-size: 11px; padding: 3px 7px; border-radius: 6px; border: 1px solid #CBD5E1; background: #FFFFFF; color: #64748B; }"
        )
        self.batch_exit_btn.clicked.connect(lambda: self._toggle_manage_mode(False))
        bb_l.addWidget(self.batch_exit_btn)
        self.batch_bar.hide()
        left_layout.addWidget(self.batch_bar)

        self.splitter.addWidget(self.left_card)

        # 右侧零横向溢出滚动区（必须 setWidgetResizable(True) 让容器高度随内容自由伸展）
        self.right_scroll = _FitWidthScrollArea()
        self.right_scroll.setWidgetResizable(True)
        self.right_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.right_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.right_scroll.setStyleSheet("QScrollArea { background: transparent; border: none; }")

        self.right_container = QWidget()
        self.right_container.setMinimumWidth(0)
        self.right_container.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        right_layout = QVBoxLayout(self.right_container)
        right_layout.setContentsMargins(0, 0, 8, 12)
        right_layout.setSpacing(10)

        # 1. Hero 卡片
        self.hero_card = QFrame()
        self.hero_card.setObjectName("card")
        self.hero_card.setMinimumWidth(0)
        hero_l = QVBoxLayout(self.hero_card)
        hero_l.setContentsMargins(14, 12, 14, 12)
        hero_l.setSpacing(10)

        # 顶部标题与操作行
        h_top = QHBoxLayout()
        h_top.setSpacing(8)
        title_col = QVBoxLayout()
        title_col.setSpacing(3)
        self.detail_title = _make_wrap_label("暂无月度复盘报告", "font-size: 16px; font-weight: 700; color: #0F172A;")
        title_col.addWidget(self.detail_title)

        badge_row = QHBoxLayout()
        badge_row.setSpacing(6)
        self.regime_badge = QLabel("")
        self.regime_badge.hide()
        badge_row.addWidget(self.regime_badge)
        self.mtd_badge = QLabel("")
        self.mtd_badge.hide()
        badge_row.addWidget(self.mtd_badge)
        self.email_badge = QLabel("")
        self.email_badge.hide()
        badge_row.addWidget(self.email_badge)
        self.detail_meta = _make_wrap_label("点击右上角「生成 / 重算月报」立即生成", "font-size: 11px; color: #64748B;")
        badge_row.addWidget(self.detail_meta, 1)
        title_col.addLayout(badge_row)
        h_top.addLayout(title_col, 1)

        btn_col = QHBoxLayout()
        btn_col.setSpacing(6)
        self.jump_followup_btn = QPushButton("追问 Gemini")
        self.jump_followup_btn.setStyleSheet(
            "font-size: 11.5px; padding: 4px 10px; border-radius: 6px; border: 1px solid #BFDBFE; background: #EFF6FF; color: #2563EB; font-weight: 600;"
        )
        self.jump_followup_btn.setEnabled(False)
        self.jump_followup_btn.clicked.connect(self._scroll_to_followup)
        btn_col.addWidget(self.jump_followup_btn)

        self.send_email_btn = QPushButton("发送邮件")
        self.send_email_btn.setStyleSheet("font-size: 11.5px; padding: 4px 10px;")
        self.send_email_btn.setToolTip("立即将当前月度复盘报告发送到已配置邮箱")
        self.send_email_btn.setEnabled(False)
        self.send_email_btn.clicked.connect(self._send_current_report_email)
        btn_col.addWidget(self.send_email_btn)

        self.copy_btn = QPushButton("复制 Markdown")
        self.copy_btn.setStyleSheet("font-size: 11.5px; padding: 4px 10px;")
        self.copy_btn.setEnabled(False)
        self.copy_btn.clicked.connect(self._copy_markdown)
        btn_col.addWidget(self.copy_btn)

        self.delete_btn = QPushButton("删除存档")
        self.delete_btn.setStyleSheet(
            "font-size: 11.5px; padding: 4px 10px; color: #DC2626; border: 1px solid #FECACA; background: #FEF2F2;"
        )
        self.delete_btn.setEnabled(False)
        self.delete_btn.clicked.connect(self._delete_current_report)
        btn_col.addWidget(self.delete_btn)
        h_top.addLayout(btn_col, 0)
        hero_l.addLayout(h_top)

        # 核心定性 TLDR
        self.tldr_frame = QFrame()
        self.tldr_frame.setMinimumWidth(0)
        self.tldr_frame.setStyleSheet("QFrame { border: 1px solid #BFDBFE; border-radius: 8px; background: #EFF6FF; }")
        tldr_l = QHBoxLayout(self.tldr_frame)
        tldr_l.setContentsMargins(10, 7, 10, 7)
        tldr_l.setSpacing(8)
        tldr_tag = QLabel("月度定性")
        tldr_tag.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        tldr_tag.setStyleSheet("font-size: 10.5px; font-weight: 700; color: #FFFFFF; background: #2563EB; border-radius: 4px; padding: 2px 6px;")
        tldr_l.addWidget(tldr_tag, 0, Qt.AlignmentFlag.AlignTop)
        self.tldr_lbl = _make_wrap_label("", "font-size: 12px; color: #1E3A8A; border: none; background: transparent;")
        tldr_l.addWidget(self.tldr_lbl, 1)
        self.tldr_frame.hide()
        hero_l.addWidget(self.tldr_frame)

        # 4 宫格月度 KPI
        kpi_grid = QGridLayout()
        kpi_grid.setSpacing(8)
        self.kpi_card_1, self.kpi_pnl_val, self.kpi_pnl_sub, self.kpi_pnl_alpha = self._make_kpi_box("本月真实盈亏", has_badge=True)
        self.kpi_pnl_extra = _make_wrap_label("", "font-size: 10.5px; color: #64748B; border: none;")
        self.kpi_pnl_extra.setTextFormat(Qt.TextFormat.RichText)
        self.kpi_card_1.layout().addWidget(self.kpi_pnl_extra)

        self.kpi_card_2, self.kpi_asset_val, self.kpi_asset_sub, _ = self._make_kpi_box("月末总资产（净值）/ 持仓")
        self.kpi_asset_extra = _make_wrap_label("", "font-size: 10.5px; color: #64748B; border: none;")
        self.kpi_card_2.layout().addWidget(self.kpi_asset_extra)

        self.kpi_card_3, self.kpi_bench_val, self.kpi_bench_sub, _ = self._make_kpi_box("月度大盘基准")
        self.kpi_bench_val.hide()
        self.kpi_bench_sub.setTextFormat(Qt.TextFormat.RichText)
        self.kpi_macro_sub = _make_wrap_label("", "font-size: 10.5px; color: #64748B; border: none;")
        self.kpi_macro_sub.setTextFormat(Qt.TextFormat.RichText)
        self.kpi_card_3.layout().addWidget(self.kpi_macro_sub)

        self.kpi_card_4, self.kpi_lev_val, self.kpi_lev_sub, self.kpi_eff_lev_badge = self._make_kpi_box("月末杠杆暴露", has_badge=True)
        self.lev_bar = QProgressBar()
        self.lev_bar.setRange(0, 100)
        self.lev_bar.setTextVisible(False)
        self.lev_bar.setFixedHeight(6)
        self.kpi_card_4.layout().addWidget(self.lev_bar)

        for col, card in enumerate((self.kpi_card_1, self.kpi_card_2, self.kpi_card_3, self.kpi_card_4)):
            kpi_grid.addWidget(card, 0, col)
            kpi_grid.setColumnStretch(col, 1)
        hero_l.addLayout(kpi_grid)

        # 本月监控规则触发提醒条（0 条触发时完全隐藏）
        self.alerts_frame = QFrame()
        self.alerts_frame.setMinimumWidth(0)
        self.alerts_frame.setStyleSheet("QFrame { border: 1px solid #FECACA; border-radius: 8px; background: #FEF2F2; }")
        al_row = QHBoxLayout(self.alerts_frame)
        al_row.setContentsMargins(10, 7, 10, 7)
        al_row.setSpacing(8)
        self.alerts_tag = QLabel("🔔 本月监控触发")
        self.alerts_tag.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.alerts_tag.setStyleSheet(
            "font-size: 10.5px; font-weight: 700; color: #991B1B; background: #FEE2E2; border-radius: 4px; padding: 2px 7px; border: none;"
        )
        al_row.addWidget(self.alerts_tag, 0, Qt.AlignmentFlag.AlignTop)
        self.alerts_lbl = _make_wrap_label("", "font-size: 11.5px; color: #7F1D1D; border: none; background: transparent;")
        self.alerts_lbl.setTextFormat(Qt.TextFormat.RichText)
        al_row.addWidget(self.alerts_lbl, 1)
        self.alerts_frame.hide()
        hero_l.addWidget(self.alerts_frame)

        # 下月前瞻关键事件条（无事件时完全隐藏）
        self.events_frame = QFrame()
        self.events_frame.setMinimumWidth(0)
        self.events_frame.setStyleSheet("QFrame { border: 1px solid #FDE68A; border-radius: 8px; background: #FFFBEB; }")
        ev_row = QHBoxLayout(self.events_frame)
        ev_row.setContentsMargins(10, 6, 10, 6)
        ev_row.setSpacing(8)
        ev_tag = QLabel("下月前瞻预警")
        ev_tag.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        ev_tag.setStyleSheet("font-size: 10.5px; font-weight: 700; color: #92400E; background: #FEF3C7; border-radius: 4px; padding: 2px 6px; border: none;")
        ev_row.addWidget(ev_tag, 0, Qt.AlignmentFlag.AlignTop)
        self.events_lbl = _make_wrap_label("", "font-size: 11.5px; color: #78350F; border: none; background: transparent;")
        self.events_lbl.setTextFormat(Qt.TextFormat.RichText)
        ev_row.addWidget(self.events_lbl, 1)
        self.events_frame.hide()
        hero_l.addWidget(self.events_frame)

        right_layout.addWidget(self.hero_card)

        # 2. 4 视角 Tabs（与日报完全一致的纯净蓝色下划线选中态）
        self.tabs = QTabWidget()
        self.tabs.setDocumentMode(True)
        self.tabs.setMinimumWidth(0)
        self.tabs.currentChanged.connect(lambda _idx: self.right_scroll._sync_widget_width())
        self.tabs.setStyleSheet(
            "QTabWidget::pane { border: none; background: transparent; }"
            "QTabBar { background: transparent; border-bottom: 1px solid #E2E8F0; }"
            "QTabBar::tab { background: transparent; color: #64748B; font-size: 12.5px; font-weight: 600; "
            "padding: 7px 14px; margin-right: 4px; border: none; border-bottom: 2px solid transparent; }"
            "QTabBar::tab:hover { color: #1E293B; }"
            "QTabBar::tab:selected { color: #2563EB; border-bottom: 2px solid #2563EB; background: transparent; }"
        )

        # Tab 1: 结构化月度总览
        tab_overview = QWidget()
        tab_overview.setMinimumWidth(0)
        ov_l = QVBoxLayout(tab_overview)
        ov_l.setContentsMargins(0, 10, 0, 0)
        ov_l.setSpacing(10)

        # 上排左右双栏：月度风险雷达 + 下月核心策略清单
        rc_container = QWidget()
        rc_grid = QGridLayout(rc_container)
        rc_grid.setContentsMargins(0, 0, 0, 0)
        rc_grid.setSpacing(10)
        rc_grid.setColumnStretch(0, 1)
        rc_grid.setColumnStretch(1, 1)

        risk_card = QFrame()
        risk_card.setObjectName("card")
        risk_l = QVBoxLayout(risk_card)
        risk_l.setContentsMargins(12, 10, 12, 10)
        risk_l.setSpacing(8)
        r_hdr = QHBoxLayout()
        r_hdr.addWidget(QLabel("<b>月度结构与风险雷达</b>"))
        r_hdr.addStretch()
        self.risk_summary_badge = QLabel("")
        self.risk_summary_badge.hide()
        r_hdr.addWidget(self.risk_summary_badge)
        risk_l.addLayout(r_hdr)

        self.exposure_frame = QFrame()
        self.exposure_frame.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 7px; background: #F8FAFC; }")
        exp_l = QVBoxLayout(self.exposure_frame)
        exp_l.setContentsMargins(8, 6, 8, 6)
        self.exposure_lbl = _make_wrap_label("", "font-size: 11px; color: #334155; border: none;")
        self.exposure_lbl.setTextFormat(Qt.TextFormat.RichText)
        exp_l.addWidget(self.exposure_lbl)
        self.exposure_frame.hide()
        risk_l.addWidget(self.exposure_frame)

        self.risks_box = QVBoxLayout()
        self.risks_box.setSpacing(6)
        risk_l.addLayout(self.risks_box)
        risk_l.addStretch()
        rc_grid.addWidget(risk_card, 0, 0)

        cl_card = QFrame()
        cl_card.setObjectName("card")
        cl_l = QVBoxLayout(cl_card)
        cl_l.setContentsMargins(12, 10, 12, 10)
        cl_l.setSpacing(8)
        c_hdr = QHBoxLayout()
        c_hdr.addWidget(QLabel("<b>下月核心策略清单</b>"))
        c_hdr.addStretch()
        self.cl_progress_lbl = QLabel("0/0 已核查")
        self.cl_progress_lbl.setStyleSheet("font-size: 11px; color: #2563EB; font-weight: 600;")
        c_hdr.addWidget(self.cl_progress_lbl)
        cl_l.addLayout(c_hdr)

        # 上月计划执行复盘（默认收起）
        self.prev_review_frame = QFrame()
        self.prev_review_frame.setStyleSheet("QFrame { border: 1px solid #C7D2FE; border-radius: 7px; background: #EEF2FF; }")
        pr_l = QVBoxLayout(self.prev_review_frame)
        pr_l.setContentsMargins(8, 6, 8, 6)
        pr_l.setSpacing(4)
        self.prev_review_toggle_btn = QPushButton("▸ 上月策略闭环复盘")
        self.prev_review_toggle_btn.setStyleSheet(
            "QPushButton { text-align: left; font-size: 11px; font-weight: 700; color: #3730A3; border: none; background: transparent; padding: 0; }"
        )
        self.prev_review_toggle_btn.clicked.connect(self._toggle_prev_review)
        pr_l.addWidget(self.prev_review_toggle_btn)
        self.prev_review_lbl = _make_wrap_label("", "font-size: 11px; color: #312E81; border: none;")
        self.prev_review_lbl.setTextFormat(Qt.TextFormat.RichText)
        self.prev_review_lbl.hide()
        pr_l.addWidget(self.prev_review_lbl)
        self.prev_review_frame.hide()
        cl_l.addWidget(self.prev_review_frame)

        self.checklist_box = QVBoxLayout()
        self.checklist_box.setSpacing(6)
        cl_l.addLayout(self.checklist_box)
        cl_l.addStretch()
        rc_grid.addWidget(cl_card, 0, 1)
        ov_l.addWidget(rc_container)

        # 下排：标的月度盈亏贡献榜
        contrib_card = QFrame()
        contrib_card.setObjectName("card")
        mc_l = QVBoxLayout(contrib_card)
        mc_l.setContentsMargins(12, 10, 12, 10)
        mc_l.setSpacing(8)
        m_hdr = QHBoxLayout()
        m_hdr.setSpacing(6)
        m_hdr.addWidget(QLabel("<b>标的月度盈亏贡献与归因</b>"))
        self._contrib_filter_btns: dict[str, QPushButton] = {}
        for fkey, flbl in (("all", "全部"), ("up", "盈利"), ("down", "亏损"), ("cleared", "已清仓"), ("lev", "杠杆")):
            b = QPushButton(flbl)
            b.setCheckable(True)
            b.setChecked(fkey == "all")
            b.setStyleSheet(
                "QPushButton { font-size: 11px; padding: 2px 8px; border-radius: 10px; border: 1px solid #CBD5E1; background: #F8FAFC; color: #475569; }"
                "QPushButton:checked { border-color: #2563EB; background: #EFF6FF; color: #2563EB; font-weight: 600; }"
            )
            b.clicked.connect(lambda _=False, k=fkey: self._set_contrib_filter(k))
            self._contrib_filter_btns[fkey] = b
            m_hdr.addWidget(b)
        m_hdr.addStretch()
        self.contrib_sort_combo = QComboBox()
        self.contrib_sort_combo.setStyleSheet("font-size: 11px; padding: 2px 6px;")
        self.contrib_sort_combo.addItem("按月盈亏贡献", "month_pnl")
        self.contrib_sort_combo.addItem("按月末权重", "weight")
        self.contrib_sort_combo.addItem("按月涨跌幅", "change")
        self.contrib_sort_combo.currentIndexChanged.connect(self._on_contrib_sort_changed)
        m_hdr.addWidget(self.contrib_sort_combo)

        self.toggle_expand_btn = QPushButton("全部展开")
        self.toggle_expand_btn.setStyleSheet("font-size: 11px; padding: 2px 8px;")
        self.toggle_expand_btn.clicked.connect(self._toggle_expand_all)
        m_hdr.addWidget(self.toggle_expand_btn)
        mc_l.addLayout(m_hdr)

        self.contribs_box = QVBoxLayout()
        self.contribs_box.setSpacing(6)
        mc_l.addLayout(self.contribs_box)
        ov_l.addWidget(contrib_card)
        self.tabs.addTab(tab_overview, "结构化月度总览")

        # Tab 2: 交易与微操纪律
        tab_disc = QWidget()
        tab_disc.setMinimumWidth(0)
        td_l = QVBoxLayout(tab_disc)
        td_l.setContentsMargins(0, 10, 0, 0)
        td_l.setSpacing(10)

        disc_card = QFrame()
        disc_card.setObjectName("card")
        dc_l = QVBoxLayout(disc_card)
        dc_l.setContentsMargins(12, 10, 12, 10)
        dc_l.setSpacing(8)
        self.disc_metrics_row = QHBoxLayout()
        self.disc_metrics_row.setSpacing(8)
        dc_l.addLayout(self.disc_metrics_row)

        self.disc_summary_lbl = _make_wrap_label("", "font-size: 12px; color: #1E3A8A; background: #EFF6FF; border: 1px solid #BFDBFE; border-radius: 7px; padding: 8px 10px;")
        self.disc_summary_lbl.hide()
        dc_l.addWidget(self.disc_summary_lbl)

        self.disc_points_box = QVBoxLayout()
        self.disc_points_box.setSpacing(6)
        dc_l.addLayout(self.disc_points_box)

        self.scalp_cleared_box = QVBoxLayout()
        self.scalp_cleared_box.setSpacing(8)
        dc_l.addLayout(self.scalp_cleared_box)
        td_l.addWidget(disc_card)
        self.tabs.addTab(tab_disc, "交易与微操纪律")

        # Tab 3: 周度节奏与极值
        tab_rhythm = QWidget()
        tab_rhythm.setMinimumWidth(0)
        tr_l = QVBoxLayout(tab_rhythm)
        tr_l.setContentsMargins(0, 10, 0, 0)
        tr_l.setSpacing(10)

        rhythm_card = QFrame()
        rhythm_card.setObjectName("card")
        rc2_l = QVBoxLayout(rhythm_card)
        rc2_l.setContentsMargins(12, 10, 12, 10)
        rc2_l.setSpacing(10)
        self.rhythm_box = QVBoxLayout()
        self.rhythm_box.setSpacing(8)
        rc2_l.addLayout(self.rhythm_box)
        tr_l.addWidget(rhythm_card)
        self.tabs.addTab(tab_rhythm, "周度节奏与极值")

        # Tab 4: 完整长文 (Markdown)
        tab_md = QWidget()
        tab_md.setMinimumWidth(0)
        tm_l = QVBoxLayout(tab_md)
        tm_l.setContentsMargins(0, 10, 0, 0)
        self.viewer = QTextBrowser()
        self.viewer.setOpenExternalLinks(True)
        self.viewer.setMinimumHeight(460)
        self.viewer.setStyleSheet("QTextBrowser { border: 1px solid #E2E8F0; border-radius: 10px; background: #FFFFFF; padding: 12px; }")
        tm_l.addWidget(self.viewer)
        self.tabs.addTab(tab_md, "完整长文 (Markdown)")

        right_layout.addWidget(self.tabs)

        # 3. 底部追问 Gemini 卡片
        self.followup_card = QFrame()
        self.followup_card.setObjectName("card")
        fu_l = QVBoxLayout(self.followup_card)
        fu_l.setContentsMargins(14, 10, 14, 12)
        fu_l.setSpacing(8)
        fu_l.addWidget(QLabel("<b>追问 Gemini（基于本月完整复盘快照）</b>"))

        self.followup_chips_box = QVBoxLayout()
        self.followup_chips_box.setSpacing(5)
        fu_l.addLayout(self.followup_chips_box)

        self.followup_hist_box = QVBoxLayout()
        self.followup_hist_box.setSpacing(8)
        fu_l.addLayout(self.followup_hist_box)

        fu_in_row = QHBoxLayout()
        fu_in_row.setSpacing(8)
        self.followup_input = QLineEdit()
        self.followup_input.setPlaceholderText("围绕本月业绩、杠杆回撤、标的去留或下月调仓计划继续提问…")
        self.followup_input.returnPressed.connect(self._send_followup)
        fu_in_row.addWidget(self.followup_input, 1)
        self.followup_send_btn = QPushButton("发送追问")
        self.followup_send_btn.setObjectName("primary")
        self.followup_send_btn.clicked.connect(self._send_followup)
        fu_in_row.addWidget(self.followup_send_btn)
        fu_l.addLayout(fu_in_row)

        right_layout.addWidget(self.followup_card)
        right_layout.addStretch()

        self.right_scroll.setWidget(self.right_container)
        self.splitter.addWidget(self.right_scroll)
        self.splitter.setStretchFactor(0, 0)
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([228, 980])
        root.addWidget(self.splitter, 1)

    def _make_kpi_box(self, title: str, has_badge: bool = False):
        card = QFrame()
        card.setMinimumWidth(0)
        card.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        card.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 9px; background: #F8FAFC; }")
        lay = QVBoxLayout(card)
        lay.setContentsMargins(10, 9, 10, 9)
        lay.setSpacing(4)
        hdr = QHBoxLayout()
        hdr.setSpacing(4)
        t = _make_wrap_label(title, "font-size: 11px; color: #64748B; border: none;")
        hdr.addWidget(t, 1)
        badge = None
        if has_badge:
            badge = QLabel("")
            badge.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
            badge.hide()
            hdr.addWidget(badge)
        lay.addLayout(hdr)
        val = _make_wrap_label("—", "font-size: 17px; font-weight: 700; color: #0F172A; border: none;")
        lay.addWidget(val)
        sub = _make_wrap_label("", "font-size: 11px; color: #475569; border: none;")
        lay.addWidget(sub)
        return card, val, sub, badge

    def set_person_options(self, options: list[tuple[str, Optional[int]]]):
        self._syncing_person = True
        try:
            cur_key = self.person_combo.currentData() or "个人"
            self.person_combo.clear()
            self._person_id_by_key = {}
            for label, pid in options:
                key = "ALL" if pid is None else label
                self.person_combo.addItem(label, key)
                self._person_id_by_key[key] = pid
            if self.person_combo.count() == 0:
                self.person_combo.addItem("个人", "个人")
                self.person_combo.addItem("全部人员", "ALL")
                self._person_id_by_key = {"个人": 1, "ALL": None}
            idx = self.person_combo.findData(cur_key)
            self.person_combo.setCurrentIndex(idx if idx >= 0 else 0)
        finally:
            self._syncing_person = False

    def sync_global_person(self, person_id: Optional[int], label: Optional[str] = None):
        self._syncing_person = True
        try:
            target_key = "ALL" if person_id is None else (label or "个人")
            idx = self.person_combo.findData(target_key)
            if idx < 0:
                for k, pid in self._person_id_by_key.items():
                    if pid == person_id:
                        idx = self.person_combo.findData(k)
                        break
            if idx >= 0:
                self.person_combo.setCurrentIndex(idx)
        finally:
            self._syncing_person = False

    def _on_person_combo_changed(self):
        if self._syncing_person:
            return
        key = self.person_combo.currentData()
        pid = self._person_id_by_key.get(key)
        self.personSelectionChanged.emit(pid)

    def _set_sidebar_collapsed(self, collapsed: bool):
        self._sidebar_collapsed = bool(collapsed)
        self.left_card.setVisible(not self._sidebar_collapsed)
        self.expand_sidebar_btn.setVisible(self._sidebar_collapsed)

    def _set_person_filter(self, person_key: Optional[str]):
        self._person_filter = person_key
        self.reload()

    def reload(self, select_id: Optional[str] = None):
        current_id = select_id or (self._current_report.get("id") if self._current_report else None)
        self._reports = self.store.list_reports(person_key=self._person_filter)
        self.count_lbl.setText(f"{len(self._reports)} 份")
        self.report_list.blockSignals(True)
        self.report_list.clear()

        valid_ids = {str(r.get("id") or "") for r in self._reports}
        self._selected_report_ids &= valid_ids
        self._update_batch_bar()

        select_row = 0
        for idx, item in enumerate(self._reports):
            rid = str(item.get("id") or "")
            if current_id and rid == current_id:
                select_row = idx
            li = QListWidgetItem()
            li.setData(Qt.ItemDataRole.UserRole, rid)
            row_w = self._build_sidebar_item(item)
            li.setSizeHint(row_w.sizeHint())
            self.report_list.addItem(li)
            self.report_list.setItemWidget(li, row_w)
        self.report_list.blockSignals(False)

        if self._reports:
            self.report_list.setCurrentRow(select_row)
            self._on_report_selected(select_row)
        else:
            self._render_empty()

    def _build_sidebar_item(self, item: dict) -> QWidget:
        rid = str(item.get("id") or "")
        w = QWidget()
        w.setStyleSheet("background: transparent;")
        lay = QHBoxLayout(w)
        lay.setContentsMargins(8, 6, 6, 6)
        lay.setSpacing(6)

        if self._manage_mode:
            cb = QCheckBox()
            cb.setChecked(rid in self._selected_report_ids)
            cb.stateChanged.connect(lambda st, r=rid: self._on_item_checked(r, st == Qt.CheckState.Checked.value))
            lay.addWidget(cb)

        col = QVBoxLayout()
        col.setSpacing(2)
        trig = "自动" if item.get("trigger") == "auto" else "手动"
        mtd_str = " · 进度" if item.get("is_month_to_date") else ""
        t_lbl = QLabel(f"<b>{html.escape(str(item.get('month') or ''))}</b> · {html.escape(str(item.get('person_name') or ''))} [{trig}{mtd_str}]")
        t_lbl.setStyleSheet("font-size: 11.5px; color: #0F172A; border: none;")
        col.addWidget(t_lbl)

        pnl = item.get("month_pnl")
        ret = item.get("month_return_pct")
        p_col = _tone_color(pnl)
        sub1 = QLabel(f"月盈亏：<span style='color:{p_col}; font-weight:700;'>{_fmt_money(pnl, True)} ({_fmt_pct(ret)})</span>")
        sub1.setStyleSheet("font-size: 10.5px; color: #475569; border: none;")
        col.addWidget(sub1)

        lev = item.get("end_leverage_pct")
        lev_txt = f"{float(lev) * 100:.0f}%" if lev is not None else "—"
        sub2 = QLabel(f"{item.get('trade_count', 0)} 笔成交 · 月末杠杆 {lev_txt}")
        sub2.setStyleSheet("font-size: 10px; color: #64748B; border: none;")
        col.addWidget(sub2)
        lay.addLayout(col, 1)

        if not self._manage_mode:
            del_btn = QPushButton("×")
            del_btn.setFixedSize(20, 20)
            del_btn.setToolTip("删除此月报存档")
            del_btn.setStyleSheet(
                "QPushButton { font-size: 13px; border: none; border-radius: 4px; color: #94A3B8; background: transparent; padding: 0; }"
                "QPushButton:hover { color: #DC2626; background: #FEE2E2; }"
            )
            del_btn.clicked.connect(lambda _=False, r=rid: self._delete_report_by_id(r, confirm=True))
            lay.addWidget(del_btn, 0, Qt.AlignmentFlag.AlignTop)

        return w

    def _toggle_manage_mode(self, checked: Optional[bool] = None):
        self._manage_mode = (not self._manage_mode) if checked is None else bool(checked)
        self.manage_reports_btn.setChecked(self._manage_mode)
        self.batch_bar.setVisible(self._manage_mode)
        if not self._manage_mode:
            self._selected_report_ids.clear()
        self.reload()

    def _on_item_checked(self, report_id: str, checked: bool):
        if checked:
            self._selected_report_ids.add(report_id)
        else:
            self._selected_report_ids.discard(report_id)
        self._update_batch_bar()

    def _toggle_select_all_reports(self):
        all_ids = {str(r.get("id") or "") for r in self._reports}
        if self._selected_report_ids == all_ids:
            self._selected_report_ids.clear()
        else:
            self._selected_report_ids = set(all_ids)
        self.reload()

    def _update_batch_bar(self):
        n = len(self._selected_report_ids)
        self.batch_delete_btn.setText(f"删除已选 ({n})")
        self.batch_delete_btn.setEnabled(n > 0)

    def _batch_delete_selected(self, confirm: bool = True):
        ids = sorted(self._selected_report_ids)
        if not ids:
            return
        if confirm:
            ans = QMessageBox.question(self, "确认批量删除", f"确定删除选中的 {len(ids)} 份历史月报存档吗？")
            if ans != QMessageBox.StandardButton.Yes:
                return
        self.store.delete_reports(ids)
        self._selected_report_ids.clear()
        self._toggle_manage_mode(False)

    def _show_report_context_menu(self, pos):
        item = self.report_list.itemAt(pos)
        if not item:
            return
        rid = str(item.data(Qt.ItemDataRole.UserRole) or "")
        menu = QMenu(self)
        act_del = QAction("删除此月报存档", self)
        act_del.triggered.connect(lambda: self._delete_report_by_id(rid, confirm=True))
        menu.addAction(act_del)
        menu.exec(self.report_list.mapToGlobal(pos))

    def _delete_report_by_id(self, report_id: str, confirm: bool = True):
        if not report_id:
            return
        if confirm:
            ans = QMessageBox.question(self, "确认删除", f"确定删除月报存档 {report_id} 吗？")
            if ans != QMessageBox.StandardButton.Yes:
                return
        self.store.delete_report(report_id)
        self.reload()

    def _delete_current_report(self):
        if self._current_report:
            self._delete_report_by_id(str(self._current_report.get("id") or ""), confirm=True)

    def _on_report_selected(self, row: int):
        if row < 0 or row >= len(self._reports):
            self._render_empty()
            return
        rid = str(self._reports[row].get("id") or "")
        full = self.store.get_report(rid)
        if not full:
            self._render_empty()
            return
        self._current_report = ensure_monthly_structured(full)
        self._render_report(self._current_report)

    def _render_empty(self):
        self._current_report = None
        self.jump_followup_btn.setEnabled(False)
        self.send_email_btn.setEnabled(False)
        self.copy_btn.setEnabled(False)
        self.delete_btn.setEnabled(False)
        self.regime_badge.hide()
        self.mtd_badge.hide()
        self.email_badge.hide()
        self.tldr_frame.hide()
        self.alerts_frame.hide()
        self.events_frame.hide()
        self.exposure_frame.hide()
        self.prev_review_frame.hide()
        self.disc_summary_lbl.hide()
        self.detail_title.setText("暂无月度复盘报告")
        self.detail_meta.setText("选择目标月份后，点击右上角「生成 / 重算月报」即可生成完整月度复盘")
        for lbl in (self.kpi_pnl_val, self.kpi_asset_val, self.kpi_lev_val):
            lbl.setText("—")
        for lbl in (self.kpi_pnl_sub, self.kpi_pnl_extra, self.kpi_asset_sub, self.kpi_asset_extra, self.kpi_bench_sub, self.kpi_macro_sub, self.kpi_lev_sub):
            lbl.setText("")
        self.kpi_pnl_alpha.hide()
        self.kpi_eff_lev_badge.hide()
        self.lev_bar.setValue(0)
        for box in (self.risks_box, self.checklist_box, self.contribs_box, self.disc_metrics_row, self.disc_points_box, self.scalp_cleared_box, self.rhythm_box, self.followup_chips_box, self.followup_hist_box):
            _clear_layout(box)
        self.viewer.setHtml("<p style='color:#64748B;'>暂无历史月度复盘报告。</p>")

    def _render_report(self, rep: dict):
        self.jump_followup_btn.setEnabled(True)
        self.send_email_btn.setEnabled(True)
        self.copy_btn.setEnabled(True)
        self.delete_btn.setEnabled(True)
        self._refresh_email_badge(rep.get("email_status"))

        snap = rep.get("snapshot") or {}
        s = snap.get("summary") or {}
        structured = rep.get("structured") or {}
        month_str = str(rep.get("month") or "")
        person_name = str(rep.get("person_name") or "个人")

        self.detail_title.setText(f"{month_str} 美股月度复盘 · {person_name}")
        gen_at = str(rep.get("generated_at") or "")
        prov = str(rep.get("provider") or "gemini")
        mdl = str(rep.get("model") or "")
        self.detail_meta.setText(f"截至 {rep.get('as_of_date') or '—'} · 生成：{gen_at} · 引擎：{prov}{f' ({mdl})' if mdl else ''}")

        # 情绪标签
        reg = structured.get("regime") or {}
        r_lbl = str(reg.get("label") or "").strip()
        r_tone = str(reg.get("tone") or "warning")
        tone_css = {
            "success": "color:#15803D; background:#DCFCE7; border:1px solid #BBF7D0;",
            "error": "color:#B91C1C; background:#FEE2E2; border:1px solid #FECACA;",
            "warning": "color:#B45309; background:#FEF3C7; border:1px solid #FDE68A;",
        }.get(r_tone, "color:#334155; background:#F1F5F9; border:1px solid #CBD5E1;")
        if r_lbl:
            self.regime_badge.setText(r_lbl)
            self.regime_badge.setStyleSheet(f"font-size: 11px; font-weight: 700; border-radius: 6px; padding: 2px 8px; {tone_css}")
            self.regime_badge.show()
        else:
            self.regime_badge.hide()

        if rep.get("is_month_to_date"):
            self.mtd_badge.setText("月中进度复盘")
            self.mtd_badge.setStyleSheet("font-size: 10.5px; font-weight: 600; color: #1D4ED8; background: #DBEAFE; border-radius: 5px; padding: 2px 7px;")
            self.mtd_badge.show()
        else:
            self.mtd_badge.hide()

        # TLDR
        tldr = str(structured.get("tldr") or "").strip()
        if tldr:
            self.tldr_lbl.setText(tldr)
            self.tldr_frame.show()
        else:
            self.tldr_frame.hide()

        # KPI 1: 本月真实盈亏
        mpnl = s.get("month_pnl")
        mret = s.get("month_return_pct")
        self.kpi_pnl_val.setText(_fmt_money(mpnl, signed=True))
        self.kpi_pnl_val.setStyleSheet(f"font-size: 18px; font-weight: 700; color: {_tone_color(mpnl)}; border: none;")
        alpha_qqq = s.get("alpha_vs_qqq")
        if alpha_qqq is not None:
            ac = _tone_color(alpha_qqq)
            self.kpi_pnl_alpha.setText(f"vs QQQ {_fmt_pct(alpha_qqq)}")
            self.kpi_pnl_alpha.setStyleSheet(
                f"font-size: 10.5px; font-weight: 700; color: {ac}; background: #FFFFFF; border: 1px solid #CBD5E1; border-radius: 8px; padding: 1px 6px;"
            )
            self.kpi_pnl_alpha.show()
        else:
            self.kpi_pnl_alpha.hide()
        self.kpi_pnl_sub.setText(f"TWR 收益率 {_fmt_pct(mret)} · {s.get('trading_days', 0)} 个交易日")
        dd_txt = f"最大回撤 <b style='color:#DC2626;'>{_fmt_pct(s.get('max_drawdown_pct'), False)}</b>" if s.get("max_drawdown_pct") is not None else ""
        wr_txt = f"胜率 <b>{_fmt_pct(s.get('win_rate'), False)}</b> ({s.get('win_days', 0)}盈/{s.get('loss_days', 0)}亏)" if s.get("win_rate") is not None else ""
        self.kpi_pnl_extra.setText(" · ".join(x for x in (wr_txt, dd_txt) if x))

        # KPI 2: 月末总资产 / 持仓 / 现金 / 净投入
        self.kpi_asset_val.setText(_fmt_money(s.get("total_assets")))
        un_pnl = s.get("total_unrealized_pnl")
        self.kpi_asset_sub.setText(
            f"持仓 {_fmt_money(s.get('end_market_value'))} · 现金 {_fmt_money(s.get('cash_balance'))}"
            + (f" ({float(s['cash_pct']) * 100:.1f}%)" if s.get("cash_pct") is not None else "")
        )
        net_in = s.get("month_net_inflow")
        self.kpi_asset_extra.setText(
            f"浮盈 {_fmt_money(un_pnl, True)}"
            + (f" · 本月净投入 {_fmt_money(net_in, True)}" if net_in is not None else "")
        )

        # KPI 3: 月度大盘基准
        bm = snap.get("market_benchmarks") or {}
        b_lines = []
        for sym in ("SPY", "QQQ"):
            it = bm.get(sym)
            if it and it.get("month_change_pct") is not None:
                c = _tone_color(it["month_change_pct"])
                b_lines.append(f"<b>{sym}</b> <span style='color:{c}; font-weight:700;'>{_fmt_pct(it['month_change_pct'])}</span>")
        self.kpi_bench_sub.setText("<br/>".join(b_lines) if b_lines else "暂无月度大盘基准")
        m_parts = []
        smh = bm.get("SMH")
        if smh and smh.get("month_change_pct") is not None:
            m_parts.append(f"<b>SMH</b> <span style='color:{_tone_color(smh['month_change_pct'])};'>{_fmt_pct(smh['month_change_pct'])}</span>")
        vix = bm.get("^VIX")
        if vix and vix.get("end_close") is not None:
            m_parts.append(f"<b>VIX</b> {float(vix['end_close']):.1f}")
        tnx = bm.get("^TNX")
        if tnx and tnx.get("end_close") is not None:
            m_parts.append(f"<b>US10Y</b> {float(tnx['end_close']):.2f}%")
        self.kpi_macro_sub.setText(" · ".join(m_parts))

        # KPI 4: 月末杠杆暴露
        lev_pct = float(s.get("end_leverage_pct") or 0) * 100.0
        eff_lev = s.get("effective_leverage")
        self.kpi_lev_val.setText(f"{lev_pct:.1f}%")
        self.kpi_lev_sub.setText("高杠杆警戒" if lev_pct >= 50 else ("中高暴露" if lev_pct >= 35 else "稳健可控"))
        if eff_lev is not None:
            self.kpi_eff_lev_badge.setText(f"等效 {float(eff_lev):.2f}x")
            self.kpi_eff_lev_badge.setStyleSheet(
                "font-size: 10.5px; font-weight: 600; padding: 1px 7px; border-radius: 9px; background: #F1F5F9; color: #334155; border: 1px solid #CBD5E1;"
            )
            self.kpi_eff_lev_badge.show()
        else:
            self.kpi_eff_lev_badge.hide()
        bar_c = "#DC2626" if lev_pct >= 50 else ("#D97706" if lev_pct >= 35 else "#16A34A")
        self.lev_bar.setValue(min(100, max(0, int(round(lev_pct)))))
        self.lev_bar.setStyleSheet(
            f"QProgressBar {{ border: none; border-radius: 3px; background: #E2E8F0; }}"
            f"QProgressBar::chunk {{ border-radius: 3px; background: {bar_c}; }}"
        )

        # 本月监控规则触发提醒条（0 条隐藏）
        alerts = snap.get("triggered_alerts") or []
        if alerts:
            al_html = []
            for al in alerts[:6]:
                sym = html.escape(str(al.get("symbol") or ""))
                reason = html.escape(str(al.get("trigger_reason") or al.get("rule_name") or ""))
                td = html.escape(str(al.get("trade_date") or ""))
                al_html.append(f"<b>{sym}</b> {reason} <span style='color:#B91C1C; font-size:10.5px;'>[{td}]</span>")
            if len(alerts) > 6:
                al_html.append(f"<span style='color:#991B1B;'>…另有 {len(alerts) - 6} 条详见「周度节奏与极值」Tab</span>")
            self.alerts_tag.setText(f"🔔 本月监控触发 ({len(alerts)})")
            self.alerts_lbl.setText("<br/>".join(al_html))
            self.alerts_frame.show()
        else:
            self.alerts_lbl.setText("")
            self.alerts_frame.hide()

        # 下月前瞻事件条（无事件隐藏）
        up_ev = snap.get("upcoming_events") or {}
        ev_items = []
        for ev in (up_ev.get("earnings") or [])[:4]:
            ev_items.append(f"<span style='background:#FEF3C7; color:#92400E; font-weight:600;'>[财报 T+{ev.get('days_away')}天]</span> <b>{html.escape(str(ev.get('title') or ev.get('symbol') or ''))}</b> ({ev.get('date')})")
        for ev in (up_ev.get("macro") or [])[:4]:
            ev_items.append(f"<span style='background:#DBEAFE; color:#1D4ED8; font-weight:600;'>[宏观 T+{ev.get('days_away')}天]</span> {html.escape(str(ev.get('title') or ''))} ({ev.get('date')})")
        if ev_items:
            self.events_lbl.setText(" &nbsp;·&nbsp; ".join(ev_items))
            self.events_frame.show()
        else:
            self.events_lbl.setText("")
            self.events_frame.hide()

        # Tab 1: 穿透敞口 & 风险雷达
        exp = snap.get("exposure_breakdown") or {}
        u_items = exp.get("by_underlying") or []
        s_items = exp.get("by_sector") or []
        exp_lines = []
        if u_items:
            exp_lines.append("<b>穿透敞口 Top 3：</b>" + " · ".join(f"{html.escape(str(x['label']))} {float(x['pct_of_mv'])*100:.0f}%" for x in u_items[:3]))
        if s_items:
            exp_lines.append("<b>板块：</b>" + " · ".join(f"{html.escape(str(x['label']))} {float(x['pct_of_mv'])*100:.0f}%" for x in s_items[:3]))
        if exp_lines:
            self.exposure_lbl.setText("<br/>".join(exp_lines))
            self.exposure_frame.show()
        else:
            self.exposure_frame.hide()

        _clear_layout(self.risks_box)
        risks = structured.get("risks") or []
        high_n = sum(1 for r in risks if r.get("level") == "高危")
        if high_n:
            self.risk_summary_badge.setText(f"{high_n} 项高危")
            self.risk_summary_badge.setStyleSheet("font-size: 10.5px; font-weight: 700; color: #B91C1C; background: #FEE2E2; border-radius: 6px; padding: 1px 7px;")
            self.risk_summary_badge.show()
        else:
            self.risk_summary_badge.hide()

        for rk in risks:
            lvl = str(rk.get("level") or "提示")
            bg, bd, col = (
                ("#FEF2F2", "#FECACA", "#B91C1C") if lvl == "高危"
                else ("#FFFBEB", "#FDE68A", "#B45309") if lvl == "中危"
                else ("#F8FAFC", "#E2E8F0", "#475569")
            )
            box = QFrame()
            box.setStyleSheet(f"QFrame {{ border: 1px solid {bd}; border-radius: 7px; background: {bg}; }}")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(9, 7, 9, 7)
            bl.setSpacing(2)
            bl.addWidget(_make_wrap_label(f"<b style='color:{col};'>[{html.escape(lvl)}] {html.escape(str(rk.get('title') or ''))}</b>", "font-size: 11.5px; border: none;"))
            bl.addWidget(_make_wrap_label(html.escape(str(rk.get("detail") or "")), "font-size: 11px; color: #334155; border: none;"))
            self.risks_box.addWidget(box)

        # 上月策略闭环复盘
        prev_rev = structured.get("prev_checklist_review")
        if isinstance(prev_rev, dict) and (prev_rev.get("summary") or prev_rev.get("items")):
            pm = prev_rev.get("prev_month") or ""
            items_p = prev_rev.get("items") or []
            self._prev_review_expanded = False
            self.prev_review_toggle_btn.setText(f"▸ 上月策略复盘 ({pm}) · {len(items_p)} 项")
            parts = [html.escape(str(prev_rev.get("summary") or ""))]
            for it in items_p:
                parts.append(f"• <b>{html.escape(str(it.get('ticker') or ''))}</b> [{html.escape(str(it.get('status') or ''))}] {html.escape(str(it.get('note') or ''))}")
            self.prev_review_lbl.setText("<br/>".join(p for p in parts if p))
            self.prev_review_lbl.hide()
            self.prev_review_frame.show()
        else:
            self.prev_review_frame.hide()

        # 下月核心策略清单
        _clear_layout(self.checklist_box)
        cl = structured.get("checklist") or []
        checked_set = set(rep.get("checked_ids") or [])
        self.cl_progress_lbl.setText(f"{len(checked_set)}/{len(cl)} 已核查")
        for item in cl:
            cid = str(item.get("id") or "")
            row_f = QFrame()
            row_f.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 7px; background: #F8FAFC; }")
            rl = QHBoxLayout(row_f)
            rl.setContentsMargins(8, 6, 8, 6)
            rl.setSpacing(8)
            cb = QCheckBox()
            cb.setChecked(cid in checked_set)
            cb.stateChanged.connect(lambda st, i=cid: self._on_check_toggled(i, st == Qt.CheckState.Checked.value))
            rl.addWidget(cb, 0, Qt.AlignmentFlag.AlignTop)
            txt = _make_wrap_label(
                f"<b style='color:#1D4ED8;'>[{html.escape(str(item.get('ticker') or ''))} · {html.escape(str(item.get('level') or ''))}]</b> "
                f"{html.escape(str(item.get('text') or ''))}",
                "font-size: 11.5px; color: #1E293B; border: none;",
            )
            txt.setTextFormat(Qt.TextFormat.RichText)
            rl.addWidget(txt, 1)
            self.checklist_box.addWidget(row_f)

        # 初始化默认展开的标的（前 5 只高贡献标的）
        contribs = snap.get("symbol_contributions") or []
        self._expanded_syms = {str(c.get("symbol") or "") for c in contribs[:5]}
        self._expand_all_contribs = False
        self.toggle_expand_btn.setText("全部展开")
        self._render_contribs()

        # Tab 2: 交易与微操纪律
        self._render_discipline_tab(rep)

        # Tab 3: 周度节奏与极值
        self._render_rhythm_tab(rep)

        # Tab 4: 完整长文
        self.viewer.setHtml(markdown_to_qt_html(str(rep.get("markdown") or "")))

        # 底部追问区
        self._render_followup_section(rep)
        self.right_scroll._sync_widget_width()

    def _toggle_prev_review(self):
        self._prev_review_expanded = not self._prev_review_expanded
        self.prev_review_lbl.setVisible(self._prev_review_expanded)
        txt = self.prev_review_toggle_btn.text()
        if self._prev_review_expanded:
            self.prev_review_toggle_btn.setText(txt.replace("▸", "▾", 1))
        else:
            self.prev_review_toggle_btn.setText(txt.replace("▾", "▸", 1))

    def _on_check_toggled(self, cid: str, checked: bool):
        if not self._current_report:
            return
        cur = set(self._current_report.get("checked_ids") or [])
        if checked:
            cur.add(cid)
        else:
            cur.discard(cid)
        self._current_report["checked_ids"] = sorted(cur)
        self.store.set_checked_ids(str(self._current_report["id"]), sorted(cur))
        total = len((self._current_report.get("structured") or {}).get("checklist") or [])
        self.cl_progress_lbl.setText(f"{len(cur)}/{total} 已核查")

    def _set_contrib_filter(self, key: str):
        self._contrib_filter = key
        for k, b in self._contrib_filter_btns.items():
            b.setChecked(k == key)
        self._render_contribs()

    def _on_contrib_sort_changed(self):
        self._contrib_sort = str(self.contrib_sort_combo.currentData() or "month_pnl")
        self._render_contribs()

    def _toggle_expand_all(self):
        if not self._current_report:
            return
        contribs = (self._current_report.get("snapshot") or {}).get("symbol_contributions") or []
        self._expand_all_contribs = not self._expand_all_contribs
        if self._expand_all_contribs:
            self._expanded_syms = {str(c.get("symbol") or "") for c in contribs}
            self.toggle_expand_btn.setText("收起小仓位")
        else:
            self._expanded_syms = {str(c.get("symbol") or "") for c in contribs[:5]}
            self.toggle_expand_btn.setText("全部展开")
        self._render_contribs()

    def _render_contribs(self):
        _clear_layout(self.contribs_box)
        if not self._current_report:
            return
        snap = self._current_report.get("snapshot") or {}
        reasons = ((self._current_report.get("structured") or {}).get("mover_reasons") or {})
        items = list(snap.get("symbol_contributions") or [])
        if self._contrib_filter == "up":
            items = [c for c in items if (c.get("month_pnl") or 0) > 0]
        elif self._contrib_filter == "down":
            items = [c for c in items if (c.get("month_pnl") or 0) < 0]
        elif self._contrib_filter == "cleared":
            items = [c for c in items if c.get("is_cleared")]
        elif self._contrib_filter == "lev":
            items = [c for c in items if c.get("is_leveraged")]

        if self._contrib_sort == "weight":
            items.sort(key=lambda x: float(x.get("end_weight_pct") or 0), reverse=True)
        elif self._contrib_sort == "change":
            items.sort(key=lambda x: abs(float(x.get("month_return_pct") or 0)), reverse=True)
        else:
            items.sort(key=lambda x: abs(float(x.get("month_pnl") or 0)), reverse=True)

        if not items:
            self.contribs_box.addWidget(_make_wrap_label("当前筛选条件下无标的记录。", "font-size: 11.5px; color: #64748B;"))
            return

        for c in items:
            sym = str(c.get("symbol") or "")
            expanded = sym in self._expanded_syms
            card = QFrame()
            card.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 8px; background: #FFFFFF; }")
            cl = QVBoxLayout(card)
            cl.setContentsMargins(10, 8, 10, 8)
            cl.setSpacing(4)

            top_r = QHBoxLayout()
            top_r.setSpacing(6)
            tags = []
            if c.get("is_cleared"):
                tags.append("<span style='background:#F1F5F9; color:#475569; font-size:10px;'>已清仓</span>")
            if c.get("is_leveraged"):
                tags.append("<span style='background:#FEF3C7; color:#92400E; font-size:10px;'>杠杆</span>")
            left_lbl = QLabel(f"<b style='font-size:13px; color:#0F172A;'>{html.escape(sym)}</b> {' '.join(tags)}")
            left_lbl.setStyleSheet("border: none;")
            top_r.addWidget(left_lbl)

            meta_txt = (
                f"月末权重 {float(c.get('end_weight_pct') or 0)*100:.1f}% · 市值 {_fmt_money(c.get('end_market_value'))}"
                if not c.get("is_cleared")
                else f"本月成交 {c.get('trade_count', 0)} 笔"
            )
            m_lbl = QLabel(meta_txt)
            m_lbl.setStyleSheet("font-size: 11px; color: #64748B; border: none;")
            top_r.addWidget(m_lbl)
            top_r.addStretch()

            pnl_c = _tone_color(c.get("month_pnl"))
            ret_txt = f" ({_fmt_pct(c.get('month_return_pct'))})" if c.get("month_return_pct") is not None else ""
            r_lbl = QLabel(f"<b style='color:{pnl_c}; font-size:13px;'>{_fmt_money(c.get('month_pnl'), True)}{ret_txt}</b>")
            r_lbl.setStyleSheet("border: none;")
            top_r.addWidget(r_lbl)

            exp_btn = QPushButton("▾" if expanded else "▸")
            exp_btn.setFixedSize(22, 22)
            exp_btn.setStyleSheet("border: none; color: #64748B; background: transparent;")
            exp_btn.clicked.connect(lambda _=False, s=sym: self._toggle_sym(s))
            top_r.addWidget(exp_btn)
            cl.addLayout(top_r)

            if expanded:
                reason = reasons.get(sym) or "本月跟随板块波动，暂无独立AI归因点评。"
                cl.addWidget(_make_wrap_label(f"<b style='color:#334155;'>AI 归因：</b>{html.escape(reason)}", "font-size: 11.5px; color: #334155; border: none;"))
            self.contribs_box.addWidget(card)
        self.right_scroll._sync_widget_width()

    def _toggle_sym(self, sym: str):
        if sym in self._expanded_syms:
            self._expanded_syms.discard(sym)
        else:
            self._expanded_syms.add(sym)
        self._render_contribs()

    def _render_discipline_tab(self, rep: dict):
        _clear_layout(self.disc_metrics_row)
        _clear_layout(self.disc_points_box)
        _clear_layout(self.scalp_cleared_box)
        snap = rep.get("snapshot") or {}
        s = snap.get("summary") or {}
        structured = rep.get("structured") or {}

        self.tabs.setTabText(1, f"交易与微操纪律 ({s.get('trade_count', 0)}笔)")

        pills = [
            ("总成交", f"{s.get('trade_count', 0)} 笔 (买{s.get('buy_count', 0)}/卖{s.get('sell_count', 0)})", "#0F172A"),
            ("短线微操", f"{_fmt_money(s.get('scalping_total_pnl'), True)} ({s.get('scalping_pair_count', 0)}对)", _tone_color(s.get("scalping_total_pnl"))),
            ("日内做T", f"{_fmt_money(s.get('day_trade_total_pnl'), True)} ({s.get('day_trade_wins', 0)}/{s.get('day_trade_count', 0)}胜)", _tone_color(s.get("day_trade_total_pnl"))),
            ("本月清仓落袋", f"{_fmt_money(s.get('cleared_total_pnl'), True)} ({s.get('cleared_count', 0)}只)", _tone_color(s.get("cleared_total_pnl"))),
        ]
        for label, val, color in pills:
            p = QFrame()
            p.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 8px; background: #F8FAFC; }")
            pl = QVBoxLayout(p)
            pl.setContentsMargins(10, 6, 10, 6)
            pl.setSpacing(2)
            pl.addWidget(QLabel(f"<span style='font-size:10.5px; color:#64748B;'>{label}</span>"))
            pl.addWidget(QLabel(f"<b style='font-size:13px; color:{color};'>{val}</b>"))
            self.disc_metrics_row.addWidget(p, 1)

        dsum = str(structured.get("discipline_summary") or "").strip()
        if dsum:
            self.disc_summary_lbl.setText(f"AI 纪律总评：{dsum}")
            self.disc_summary_lbl.show()
        else:
            self.disc_summary_lbl.hide()

        for dp in (structured.get("discipline_points") or []):
            tone = str(dp.get("tone") or "neutral")
            col = {"success": "#15803D", "warning": "#B45309", "error": "#B91C1C"}.get(tone, "#334155")
            bg = {"success": "#DCFCE7", "warning": "#FEF3C7", "error": "#FEE2E2"}.get(tone, "#F1F5F9")
            f = QFrame()
            f.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 8px; background: #FFFFFF; }")
            fl = QVBoxLayout(f)
            fl.setContentsMargins(10, 7, 10, 7)
            fl.setSpacing(3)
            fl.addWidget(_make_wrap_label(
                f"<b>{html.escape(str(dp.get('category') or ''))}</b> &nbsp; "
                f"<span style='background:{bg}; color:{col}; font-weight:700; padding:1px 6px;'>{html.escape(str(dp.get('verdict') or ''))}</span>",
                "font-size: 12px; border: none;",
            ))
            fl.addWidget(_make_wrap_label(html.escape(str(dp.get("detail") or "")), "font-size: 11.5px; color: #334155; border: none;"))
            self.disc_points_box.addWidget(f)

        # 微操按标的汇总 & 清仓落袋清单
        scalp_items = snap.get("scalping_items") or []
        if scalp_items:
            self.scalp_cleared_box.addWidget(QLabel("<b style='font-size:12px; color:#0F172A;'>本月微操按标的战绩</b>"))
            lines = [
                f"• <b>{html.escape(str(x['symbol']))}</b>：{x['pair_count']} 对（胜率 {_fmt_pct(x.get('win_rate'), False)}）→ "
                f"<b style='color:{_tone_color(x.get('pnl'))};'>{_fmt_money(x.get('pnl'), True)}</b>"
                for x in scalp_items[:10]
            ]
            lbl = _make_wrap_label("<br/>".join(lines), "font-size: 11.5px; color: #334155; background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 7px; padding: 8px 10px;")
            lbl.setTextFormat(Qt.TextFormat.RichText)
            self.scalp_cleared_box.addWidget(lbl)

        cleared = snap.get("cleared_positions") or []
        if cleared:
            self.scalp_cleared_box.addWidget(QLabel("<b style='font-size:12px; color:#0F172A;'>本月清仓落袋清单</b>"))
            lines = [
                f"• <b>{html.escape(str(x['symbol']))}</b> ({html.escape(str(x.get('channel') or ''))}, {str(x.get('cleared_at') or '')[:10]})："
                f"均买 {_fmt_money(x.get('buy_avg'))} → 均卖 {_fmt_money(x.get('sell_avg'))} · "
                f"<b style='color:{_tone_color(x.get('cleared_pnl'))};'>{_fmt_money(x.get('cleared_pnl'), True)}</b>"
                for x in cleared[:12]
            ]
            lbl = _make_wrap_label("<br/>".join(lines), "font-size: 11.5px; color: #334155; background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 7px; padding: 8px 10px;")
            lbl.setTextFormat(Qt.TextFormat.RichText)
            self.scalp_cleared_box.addWidget(lbl)

    def _render_rhythm_tab(self, rep: dict):
        _clear_layout(self.rhythm_box)
        snap = rep.get("snapshot") or {}

        # 周度节奏
        weeks = snap.get("weekly_breakdown") or []
        self.rhythm_box.addWidget(QLabel("<b style='font-size:12.5px; color:#0F172A;'>周度净值节奏</b>"))
        if weeks:
            for wk in weeks:
                c = _tone_color(wk.get("pnl"))
                row = QFrame()
                row.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 7px; background: #F8FAFC; }")
                rl = QHBoxLayout(row)
                rl.setContentsMargins(10, 6, 10, 6)
                rl.addWidget(QLabel(f"<b>{wk['week']}</b> ({wk['start_date']} ~ {wk['end_date']}, {wk['days']}日)"))
                rl.addStretch()
                rl.addWidget(QLabel(f"<b style='color:{c};'>{_fmt_money(wk.get('pnl'), True)} ({_fmt_pct(wk.get('ret_pct'))})</b>"))
                self.rhythm_box.addWidget(row)
        else:
            self.rhythm_box.addWidget(_make_wrap_label("暂无周度净值数据。", "font-size: 11.5px; color: #64748B;"))

        # 最佳 / 最差单日 Top 3
        best = snap.get("best_days") or []
        worst = snap.get("worst_days") or []
        if best or worst:
            self.rhythm_box.addWidget(QLabel("<b style='font-size:12.5px; color:#0F172A;'>单日极值（Top 3 盈利日 / Top 3 亏损日）</b>"))
            parts = []
            if best:
                parts.append("<b style='color:#16A34A;'>最佳盈利日：</b>" + " · ".join(f"{d['date']} ({_fmt_money(d['day_pnl'], True)} / {_fmt_pct(d.get('day_ret_pct'))})" for d in best))
            if worst:
                parts.append("<b style='color:#DC2626;'>最差亏损日：</b>" + " · ".join(f"{d['date']} ({_fmt_money(d['day_pnl'], True)} / {_fmt_pct(d.get('day_ret_pct'))})" for d in worst))
            lbl = _make_wrap_label("<br/>".join(parts), "font-size: 11.5px; color: #334155; background: #F8FAFC; border: 1px solid #E2E8F0; border-radius: 7px; padding: 8px 10px;")
            lbl.setTextFormat(Qt.TextFormat.RichText)
            self.rhythm_box.addWidget(lbl)

        # 本月监控触发明细（0 条时完全不展示）
        alerts = snap.get("triggered_alerts") or []
        if alerts:
            self.rhythm_box.addWidget(QLabel(f"<b style='font-size:12.5px; color:#991B1B;'>🔔 本月监控规则触发明细（共 {len(alerts)} 条）</b>"))
            lines = [
                f"• [{html.escape(str(a.get('trade_date') or ''))} · {html.escape(str(a.get('quote_session') or '行情'))}] "
                f"<b>{html.escape(str(a.get('symbol') or ''))}</b> · {html.escape(str(a.get('trigger_reason') or a.get('rule_name') or ''))}"
                for a in alerts
            ]
            lbl = _make_wrap_label("<br/>".join(lines), "font-size: 11.5px; color: #7F1D1D; background: #FEF2F2; border: 1px solid #FECACA; border-radius: 7px; padding: 8px 10px;")
            lbl.setTextFormat(Qt.TextFormat.RichText)
            self.rhythm_box.addWidget(lbl)

    def _render_followup_section(self, rep: dict):
        _clear_layout(self.followup_chips_box)
        _clear_layout(self.followup_hist_box)
        structured = rep.get("structured") or {}
        for q in (structured.get("followups") or [])[:3]:
            btn = QPushButton(f"💬 {q}")
            btn.setStyleSheet(
                "QPushButton { text-align: left; font-size: 11.5px; color: #1D4ED8; background: #EFF6FF; "
                "border: 1px solid #BFDBFE; border-radius: 7px; padding: 5px 10px; }"
                "QPushButton:hover { background: #DBEAFE; }"
            )
            btn.clicked.connect(lambda _=False, question=q: self._send_followup(question))
            self.followup_chips_box.addWidget(btn)

        for item in (rep.get("followups_history") or []):
            box = QFrame()
            box.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 8px; background: #F8FAFC; }")
            bl = QVBoxLayout(box)
            bl.setContentsMargins(10, 8, 10, 8)
            bl.setSpacing(5)
            bl.addWidget(_make_wrap_label(f"<b style='color:#0F172A;'>问：{html.escape(str(item.get('question') or ''))}</b>", "font-size: 11.5px; border: none;"))
            ans_browser = QTextBrowser()
            ans_browser.setOpenExternalLinks(True)
            ans_browser.setFrameShape(QFrame.Shape.NoFrame)
            ans_browser.setHtml(markdown_to_qt_html(str(item.get("answer") or "")))
            ans_browser.setMinimumHeight(90)
            ans_browser.setMaximumHeight(320)
            ans_browser.setStyleSheet("QTextBrowser { background: transparent; border: none; }")
            bl.addWidget(ans_browser)
            self.followup_hist_box.addWidget(box)

    def _scroll_to_followup(self):
        bar = self.right_scroll.verticalScrollBar()
        if self._scroll_anim is not None:
            self._scroll_anim.stop()
        anim = QPropertyAnimation(bar, b"value", self)
        anim.setDuration(220)
        anim.setStartValue(bar.value())
        anim.setEndValue(bar.maximum())
        anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self._scroll_anim = anim
        anim.start()
        self.followup_input.setFocus()

    def _copy_markdown(self):
        if not self._current_report:
            return
        md = str(self._current_report.get("markdown") or "")
        QGuiApplication.clipboard().setText(md)
        self.status_lbl.setText("已复制月报 Markdown 到剪贴板")

    def _start_generate(self):
        if self._worker is not None and self._worker.isRunning():
            return
        month_str = self.month_combo.currentText().strip()
        person_key = str(self.person_combo.currentData() or "个人")
        run_sync = True
        self.generate_btn.setEnabled(False)
        self.generate_btn.setText("正在同步并生成…")
        self.status_lbl.setText(f"正在同步流水并汇总 {month_str} 全月数据，调用 AI 生成月度复盘…")
        self._worker = _MonthlyGenerateWorker(month_str, person_key, run_sync, self.db_path, self.store)
        self._worker.finished_report.connect(self._on_generate_done)
        self._worker.failed.connect(self._on_generate_failed)
        self._worker.start()

    def _on_generate_done(self, report: dict):
        self.generate_btn.setEnabled(True)
        self.generate_btn.setText("生成 / 重算月报")
        self.status_lbl.setText(f"已完成 {report.get('month')} 月度复盘生成（{datetime.now().strftime('%H:%M:%S')}）")
        self.reload(select_id=str(report.get("id") or ""))

    def _on_generate_failed(self, msg: str):
        self.generate_btn.setEnabled(True)
        self.generate_btn.setText("生成 / 重算月报")
        self.status_lbl.setText("生成失败，请检查配置或网络")
        QMessageBox.warning(self, "月度复盘生成失败", msg)

    def _send_followup(self, preset_question: Optional[str] = None):
        if not self._current_report or (self._followup_worker and self._followup_worker.isRunning()):
            return
        q = (preset_question if isinstance(preset_question, str) else self.followup_input.text()).strip()
        if not q:
            return
        self.followup_input.clear()
        self.followup_send_btn.setEnabled(False)
        self.followup_send_btn.setText("思考中…")
        self._followup_worker = _MonthlyFollowupWorker(self._current_report, q, self.store)
        self._followup_worker.finished_reply.connect(self._on_followup_done)
        self._followup_worker.failed.connect(self._on_followup_failed)
        self._followup_worker.start()

    def _on_followup_done(self, res: dict):
        self.followup_send_btn.setEnabled(True)
        self.followup_send_btn.setText("发送追问")
        if self._current_report:
            self._current_report["followups_history"] = res.get("followups_history") or []
            self._render_followup_section(self._current_report)

    def _on_followup_failed(self, msg: str):
        self.followup_send_btn.setEnabled(True)
        self.followup_send_btn.setText("发送追问")
        QMessageBox.warning(self, "追问失败", msg)

    def _refresh_email_badge(self, status: Optional[dict]):
        if not isinstance(status, dict):
            self.email_badge.hide()
            return
        msg = str(status.get("message") or "")
        if status.get("sent"):
            sent_t = str(status.get("sent_at") or "")[11:16]
            self.email_badge.setText(f"✉ 已发邮件{f' {sent_t}' if sent_t else ''}")
            self.email_badge.setStyleSheet(
                "font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 8px; background: #DCFCE7; color: #166534;"
            )
            self.email_badge.setToolTip(msg)
            self.email_badge.show()
        elif not status.get("skipped"):
            self.email_badge.setText("✉ 邮件发送失败")
            self.email_badge.setStyleSheet(
                "font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 8px; background: #FEE2E2; color: #991B1B;"
            )
            self.email_badge.setToolTip(msg)
            self.email_badge.show()
        elif "应用专用密码" in msg:
            self.email_badge.setText("✉ 待配置发件密码")
            self.email_badge.setStyleSheet(
                "font-size: 10.5px; font-weight: 600; padding: 2px 7px; border-radius: 8px; background: #FEF3C7; color: #92400E;"
            )
            self.email_badge.setToolTip(msg)
            self.email_badge.show()
        else:
            self.email_badge.hide()

    def _send_current_report_email(self):
        if not self._current_report:
            return
        if self._email_worker is not None and self._email_worker.isRunning():
            return
        self.send_email_btn.setEnabled(False)
        self.send_email_btn.setText("发送中…")
        self.status_lbl.setText("正在发送月度复盘邮件…")
        self._email_worker = _MonthlySendEmailWorker(dict(self._current_report))
        self._email_worker.succeeded.connect(self._on_send_email_ok)
        self._email_worker.failed.connect(self._on_send_email_fail)
        self._email_worker.start()

    def _on_send_email_ok(self, res: dict):
        self.send_email_btn.setEnabled(True)
        self.send_email_btn.setText("发送邮件")
        if self._current_report is not None:
            self._current_report["email_status"] = res
            self.store.save_report(self._current_report)
            self._refresh_email_badge(res)
        self.status_lbl.setText(f"✅ {res.get('message') or '月报邮件已发送'}")

    def _on_send_email_fail(self, err: str):
        self.send_email_btn.setEnabled(True)
        self.send_email_btn.setText("发送邮件")
        self.status_lbl.setText("⚠️ 月报邮件发送失败")
        ans = QMessageBox.warning(
            self,
            "发送邮件失败",
            f"{err}\n\n是否打开「邮件推送设置」检查邮箱或应用专用密码？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if ans == QMessageBox.StandardButton.Yes:
            from portfolio.ui.report_email_dialog import ReportEmailSettingsDialog

            ReportEmailSettingsDialog(self).exec()
