"""Read-only display of shared persisted five-minute P&L contributions."""
from datetime import date, datetime, time, timedelta
from decimal import Decimal, localcontext
from zoneinfo import ZoneInfo

from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from portfolio.services.charts_service import Chart, Series
from portfolio.domain.live_quotes import NY, UTC
from portfolio.services.intraday_history import scope_key
from portfolio.ui.charts_page import ChartCanvas
from portfolio.ui.theme import tokens


def _resolve_effective_day(scope_as_of: date, session, report, trading_days: tuple[str, ...] = ()) -> tuple[str, str, bool]:
    """计算用于日内走势图的实际交易日，非交易日/休市自动回溯到最近有效交易日。

    返回: (effective_day, target_day, is_fallback)
    - effective_day: 实际绘制走势的交易日 ISO 字符串 (如 '2026-10-23')
    - target_day: 界面选定的目标日期 ISO 字符串 (如 '2026-10-24')
    - is_fallback: 是否触发了非交易日自动回溯
    """
    target_day = scope_as_of.isoformat()
    report_day = next((r.metadata.get('trading_day') for r in report.rows if r.metadata.get('trading_day')), '') if report and report.rows else ''

    # 1. 处于开市/盘中时段：严格跟随当前开盘时钟与活跃交易日
    if session is not None:
        active_day = report_day or target_day
        return active_day, target_day, False

    # 2. 处于休市时段：
    # 2.1 如果用户选中的目标日期本身就是美股交易日（如周五或历史交易日），直接按所选日期呈现，不回溯
    if trading_days and target_day in trading_days:
        return target_day, target_day, False

    # 2.2 目标日期不是美股交易日（如周六、周日、美股节假日休市），触发回溯
    # 优先使用 report_rows 中持仓引擎已计算出的最新有效收盘日（若 <= target_day）
    if report_day and (not trading_days or report_day in trading_days) and report_day <= target_day:
        return report_day, target_day, (report_day != target_day)

    # 从交易日历中寻找 <= target_day 的最近一个交易日
    if trading_days:
        past = [d for d in trading_days if d <= target_day]
        if past:
            effective = max(past)
            return effective, target_day, (effective != target_day)

    # 备选保底：若是周六/周日，回退至当周周五
    if scope_as_of.weekday() >= 5:
        prior = scope_as_of - timedelta(days=scope_as_of.weekday() - 4)
        return prior.isoformat(), target_day, True

    return target_day, target_day, False


class IntradayPnlChart(QWidget):
    def __init__(self):
        super().__init__()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.canvas = ChartCanvas(card_mode=True)
        self.canvas.setFixedHeight(420)
        self.status = QLabel('')
        self.status.setWordWrap(True)
        self.status.setObjectName('secondary')
        self.status.hide()
        self.alert = QLabel()
        self.alert.setWordWrap(True)
        self.alert.hide()
        layout.addWidget(self.canvas)
        layout.addWidget(self.alert)
        layout.addWidget(self.status)
        self.snapshots, self.day, self.error = (), '', ''
        self.target_day = ''
        self.is_fallback = False
        self.history, self.history_warning, self.key = (), '', None
        self.history_state = None
        self.session = None
        self.has_report = False
        self.hide()

    def show_loading(self, message: str = ''):
        text = message or '正在加载当日五分钟走势…\n正在计算持仓与获取五分钟行情，完成后将自动展示'
        self.alert.hide()
        self.status.hide()
        self.canvas.set_loading(text)

    def _loading_message(self, search: str = '', channel=None) -> str:
        if self.error:
            return ''
        # 已有当日五分钟数据时，若因搜索或渠道筛选导致无匹配点，则直接显示空状态而非加载中
        if self.history and (search.strip() or channel is not None):
            return ''
        state = self.history_state if isinstance(self.history_state, dict) else {}
        overall = state.get('state', '')
        pipe = state.get('pipeline') if isinstance(state.get('pipeline'), dict) else {}
        pipe_state = pipe.get('state', '')
        pipe_running = bool(pipe.get('running', False))
        if overall == 'EMPTY_AUTHORIZED_SCOPE' or pipe_state in (
            'NO_HOLDINGS', 'NO_SESSION', 'CREDENTIALS_MISSING',
            'CONNECTION_FAILED', 'CALCULATION_FAILED', 'FAILED',
        ):
            return ''
        win = self.window()
        analytics_job = getattr(win, 'jobs', {}).get('analytics') if win else None
        analytics_busy = analytics_job is not None and not analytics_job.cancel.is_set()
        live_status = ''
        if win and hasattr(win, 'live_panel') and getattr(win.live_panel, 'status', None):
            live_status = win.live_panel.status.text() or ''
        live_connecting = live_status.startswith(('正在', '等待'))
        active_pipe = pipe_state in (
            'INITIALIZING', 'STARTING', 'COLLECTING', 'CONNECTING',
            'FETCHING', 'CALCULATING', 'WAITING_RESPONSE',
        )
        is_loading = (
            overall == 'BUILDING'
            or active_pipe
            or analytics_busy
            or (not self.has_report)
            or live_connecting
            or (pipe_running and overall in ('', 'NOT_GENERATED', 'INVALID', 'PARTIAL'))
        )
        if not is_loading:
            return ''
        pipe_msg = (pipe.get('message') or '').strip()
        if active_pipe and pipe_msg:
            detail = pipe_msg
        elif overall == 'BUILDING' and state.get('message'):
            detail = str(state['message']).strip()
        elif live_connecting:
            detail = f'{live_status}，五分钟走势计算完成后将自动展示'
        else:
            detail = '正在获取五分钟K线并计算当日盈亏，完成后将自动展示'
        return f'正在加载当日五分钟走势…\n{detail}'

    def bind(self, store, source_path, scope, report, session, now, *, record=False, trading_days=()):
        self.error = ''
        self.scope = scope
        self.session = session
        self.has_report = report is not None
        self.history_state = None
        self.person_names = {}
        self.day, self.target_day, self.is_fallback = _resolve_effective_day(
            scope.as_of, session, report, trading_days
        )
        self.snapshots = ()
        if not store or not source_path or not self.day:
            return
        try:
            from portfolio.db.connection import readonly_connection
            with readonly_connection(source_path) as c:
                self.person_names = {r[0]: r[1] for r in c.execute('SELECT id, name FROM persons')}
        except Exception:
            pass
        key=scope_key(source_path,scope)
        prev_key=self.key
        prev_history=self.history
        self.key=key,self.day
        self.history=();self.snapshots=()
        try:
            from portfolio.services.derived_queries import day_history
            self.history, state = day_history(source_path, store, scope, self.day)
            self.history_state = state
            self.history_warning = state.get('message', '')
            report_day = next((r.metadata.get('trading_day') for r in report.rows if r.metadata.get('trading_day')), '') if report and report.rows else ''
            if not self.history and report_day and report_day != self.day and session is None:
                fallback_history, fallback_state = day_history(source_path, store, scope, report_day)
                if fallback_history:
                    self.history = fallback_history
                    self.history_state = fallback_state
                    self.day = report_day
                    self.is_fallback = True
                    self.history_warning = fallback_state.get('message', '')
            # 同一视图/交易日已有有效本地曲线时，若后台正处于补拉或写库间隙短暂返回空，
            # 保留上次有效曲线继续展示，避免整块图表突然变白转圈（明确无持仓或无权限除外）。
            if not self.history and prev_history and prev_key == (key, self.day):
                overall = (self.history_state or {}).get('state', '') if isinstance(self.history_state, dict) else ''
                pipe_state = ((self.history_state or {}).get('pipeline') or {}).get('state', '') if isinstance(self.history_state, dict) else ''
                if overall != 'EMPTY_AUTHORIZED_SCOPE' and pipe_state != 'NO_HOLDINGS':
                    self.history = prev_history
        except Exception:
            if prev_history and prev_key == (key, self.day):
                self.history = prev_history
            else:
                self.error='已保存的五分钟明细暂时读取失败，请查看后台任务状态；未使用分钟快照替代。'

    def draw(self, search='', channel=None):
        zone = ZoneInfo('Asia/Shanghai')
        samples = {};parts={}
        complete = 0
        history = True
        observations = self.history
        interval = timedelta(minutes=5)
        win = self.window()
        others_mode = getattr(getattr(win, 'person', None), '_others_mode', False) if win else False
        scope_pids = getattr(getattr(self, 'scope', None), 'person_ids', None)
        multi_pids = scope_pids if (scope_pids and len(scope_pids) > 1 and not others_mode) else None
        per_person_samples = {pid: {} for pid in (multi_pids or ())}
        for stamp, phase, rows in observations:
            selected = [r for r in rows if (channel is None or r['channel'] == channel)
                        and search.casefold().strip() in r['ticker'].casefold()]
            with localcontext() as context:
                context.prec = 50
                value = sum((Decimal(r['pnl']) for r in selected), Decimal(0)) if selected and all(r['pnl'] is not None for r in selected) else None
                if multi_pids:
                    for pid in multi_pids:
                        p_sel = [r for r in selected if r.get('person_id') == pid]
                        p_val = sum((Decimal(r['pnl']) for r in p_sel), Decimal(0)) if p_sel and all(r['pnl'] is not None for r in p_sel) else (Decimal(0) if rows else None)
                        per_person_samples[pid][stamp.astimezone(UTC)] = p_val
            complete += value is not None
            samples[stamp.astimezone(UTC)] = value
            from portfolio.engine.today_holdings import intraday_scope_parts
            parts[stamp.astimezone(UTC)]=intraday_scope_parts(selected)
        # Keep the entire session on screen, even before the market closes.
        # ISO keys remain unique across midnight; only tick labels omit dates.
        points, labels, ticks = [], {}, []
        person_points = {pid: [] for pid in (multi_pids or ())}
        vertical_lines = []
        if self.day:
            target = date.fromisoformat(self.day)
            start = datetime.combine(target-timedelta(days=1), time(20), NY).astimezone(UTC)
            end = datetime.combine(target, time(20), NY).astimezone(UTC)
            max_stamp = max((s for s, v in samples.items() if v is not None), default=None)
            last_val = None
            last_p_vals = {pid: None for pid in (multi_pids or ())}
            stamp = start
            while stamp <= end:
                key = stamp.isoformat()
                val = samples.get(stamp)
                if val is not None:
                    last_val = val
                elif max_stamp is not None and stamp <= max_stamp and last_val is not None:
                    val = last_val
                points.append((key, val))
                if multi_pids:
                    for pid in multi_pids:
                        pv = per_person_samples[pid].get(stamp)
                        if pv is not None:
                            last_p_vals[pid] = pv
                        elif max_stamp is not None and stamp <= max_stamp and last_p_vals[pid] is not None:
                            pv = last_p_vals[pid]
                        person_points[pid].append((key, pv))
                labels[key] = stamp.astimezone(zone).strftime('%H:%M')
                if (stamp-start).total_seconds() % 1800 == 0 or stamp == end:
                    ticks.append(key)
                stamp += interval

            # 美股时段分界线（美东时间转换为UTC时间，自动适配夏令时/冬令时）：
            # 1. 夜盘开始：前一日 20:00 NY -> 夏令时北京 08:00
            # 2. 盘前开始：当日 04:00 NY -> 夏令时北京 16:00
            # 3. 盘中开始：当日 09:30 NY -> 夏令时北京 21:30
            # 4. 盘后开始：当日 16:00 NY -> 夏令时北京 04:00 (次日)
            t_pre = datetime.combine(target, time(4, 0), NY).astimezone(UTC)
            t_intra = datetime.combine(target, time(9, 30), NY).astimezone(UTC)
            t_post = datetime.combine(target, time(16, 0), NY).astimezone(UTC)

            vertical_lines = [
                (start.isoformat(), f"夜盘 {start.astimezone(zone).strftime('%H:%M')}"),
                (t_pre.isoformat(), f"盘前 {t_pre.astimezone(zone).strftime('%H:%M')}"),
                (t_intra.isoformat(), f"盘中 {t_intra.astimezone(zone).strftime('%H:%M')}"),
                (t_post.isoformat(), f"盘后 {t_post.astimezone(zone).strftime('%H:%M')}"),
            ]
        title = '当日全部交易盈亏五分钟走势（含当日清仓）'
        day_sub = f'{self.day}（非交易日自动回溯）' if self.is_fallback else (self.day or "—")
        if multi_pids:
            series_tuple = tuple(
                Series(getattr(self, 'person_names', {}).get(pid, f'人员{pid}'), tuple(person_points[pid]))
                for pid in multi_pids
            )
        else:
            series_tuple = (Series('当日全部交易盈亏（含当日清仓）', tuple(points)),)
        self.canvas.chart = Chart(-100, f'{title}（USD） · 实盘交易日 {day_sub}', 'line',
                                  series_tuple,
                                  '北京时间；完整交易日从夜盘至盘后，跨日后时钟归零。未到时段留白；五分钟K线估值，含当日清仓。' if history else
                                  '北京时间；完整交易时段固定显示，未到时段留白。正在补取长桥历史五分钟行情。',
                                  x_labels=labels, x_ticks=tuple(ticks),
                                  show_points=False,
                                  vertical_lines=tuple(vertical_lines),
                                  highlight_extremes=True)
        # 底层行情采集诊断、五分钟K线断线补全与数据库落库等调试信息不打扰用户
        self.alert.hide()
        fallback_tag = f'［所选日期 {self.target_day} 非美股交易日，已自动回溯至最近交易日 {self.day}］ ' if self.is_fallback else ''
        if complete:
            self.canvas.empty_message = None
            self.canvas.set_loading('')
            self.status.hide()
            self.canvas.setToolTip('')
        else:
            loading_msg = self._loading_message(search, channel)
            if loading_msg:
                self.canvas.empty_message = None
                self.canvas.set_loading(loading_msg)
                self.status.hide()
            else:
                self.canvas.set_loading('')
                pipe_state = (self.history_state or {}).get('pipeline', {}).get('state', '') if isinstance(self.history_state, dict) else ''
                if self.error:
                    self.canvas.empty_message = self.error
                    self.status.setText(fallback_tag + self.error)
                    self.status.show()
                elif self.history and (search.strip() or channel is not None):
                    self.canvas.empty_message = '当前筛选条件下暂无当日走势数据'
                    self.status.hide()
                elif pipe_state == 'NO_HOLDINGS':
                    self.canvas.empty_message = '当日暂无需要五分钟行情的美股持仓'
                    self.status.hide()
                elif pipe_state == 'CREDENTIALS_MISSING':
                    self.canvas.empty_message = '未找到长桥行情凭证，无法获取当日五分钟走势'
                    self.status.hide()
                else:
                    self.canvas.empty_message = '暂无完整当日走势数据\n请稍候刷新或检查行情日期'
                    self.status.setText(fallback_tag + '暂无完整当日走势数据')
                    self.status.show()
            self.canvas.update()
