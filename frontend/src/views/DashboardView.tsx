import React, { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { api } from "../api/client";

interface MetricCardItem {
  index: number;
  name: string;
  value: number | null;
  value_exact?: string | null;
  formatted: string;
  ratio: boolean;
  day: string;
  formula: string;
  status: string;
  tone: "profit" | "loss" | "neutral" | "muted";
  gap?: string;
}

interface CashChannelItem {
  code: string;
  name: string;
  amount: number | null;
  source: string;
  anchor_date?: string | null;
  anchor_amount?: number | null;
  trades_applied?: number;
  updated_at?: string;
}

interface CashSummary {
  visible: boolean;
  has_any_cash?: boolean;
  total_cash?: number | null;
  stock_market_value?: number | null;
  total_equity?: number | null;
  position_ratio_pct?: number | null;
  has_margin?: boolean;
  channels: CashChannelItem[];
}

interface CalendarDayCell {
  date: string;
  label: string;
  in_month: boolean;
  has_data: boolean;
  gain: number | null;
  rate: number | null;
  is_live: boolean;
  is_estimate: boolean;
}

interface CalendarWeekRow {
  days: CalendarDayCell[];
  week_total: { gain: number | null; rate: number | null };
}

interface AnnualMonthCell {
  month: number;
  label: string;
  gain: number | null;
  rate: number | null;
}

interface AnnualQuarterCell {
  quarter: number;
  label: string;
  gain: number | null;
  rate: number | null;
}

interface AnnualMatrixData {
  year: number;
  months: AnnualMonthCell[];
  quarters: AnnualQuarterCell[];
  annual_total: { gain: number | null; rate: number | null };
}

interface SummaryCell {
  raw: any;
  text: string;
  tone: "profit" | "loss" | "neutral" | "muted";
  align?: string;
}

interface SummaryReportData {
  name: string;
  columns: string[];
  rows: SummaryCell[][];
  note: string;
}

interface OverviewResponse {
  status: string;
  message?: string;
  currency: string;
  live_status?: {
    enabled: boolean;
    active: boolean;
    status_text: string;
    refreshed_at: string;
    covered: number;
    total_holdings: number;
    session_name: string;
  };
  metric_cards?: MetricCardItem[];
  cash_summary?: CashSummary;
  calendar_data?: {
    currency: string;
    live_day: string | null;
    months: string[];
    years: string[];
    by_month: Record<string, { month: string; weeks: CalendarWeekRow[] }>;
    by_year: Record<string, AnnualMatrixData>;
  };
  summary_reports?: SummaryReportData[];
}

interface DashboardViewProps {
  personId: number | null;
  broker: string;
  ticker: string;
  accounts?: string[];
  onBrokerChange?: (broker: string) => void;
  onTickerChange?: (ticker: string) => void;
  onResetFilters?: () => void;
  onDrillDay?: (day: string, isLive: boolean) => void;
  refreshKey: number;
}

type CalDisplayMode = "amount" | "rate" | "both";

const CHANNEL_LABEL_MAP: Record<string, string> = {
  LONGBRIDGE: "长桥",
  SCHWAB: "嘉信",
  FIRSTRADE: "第一证券",
  BBAE: "BBAE",
};

function fmtSignedAmount(val: number | null): string {
  if (val == null || Number.isNaN(val)) return "—";
  const sign = val >= 0 ? "+" : "-";
  return `${sign}${Math.abs(val).toLocaleString(undefined, {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function fmtSignedRate(val: number | null): string {
  if (val == null || Number.isNaN(val)) return "—";
  const pct = val * 100;
  const sign = pct >= 0 ? "+" : "-";
  return `${sign}${Math.abs(pct).toFixed(2)}%`;
}

function fmtMoneyUsd(val: number | null, signedWhenNeg = true): string {
  if (val == null || Number.isNaN(val)) return "—";
  if (val < 0 && signedWhenNeg) {
    return `-$${Math.abs(val).toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
  }
  return `$${val.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;
}

function toneColor(tone: "profit" | "loss" | "neutral" | "muted"): string {
  if (tone === "profit") return "var(--profit-color, #16A34A)";
  if (tone === "loss") return "var(--loss-color, #DC2626)";
  if (tone === "muted") return "var(--text-muted, #64748B)";
  return "var(--text-heading, #0F172A)";
}

function valColor(gain: number | null, rate: number | null, mode: CalDisplayMode): string {
  const ref = mode === "rate" && rate != null ? rate : gain;
  if (ref == null) return "var(--text-muted, #64748B)";
  if (ref > 0) return "var(--profit-color, #16A34A)";
  if (ref < 0) return "var(--loss-color, #DC2626)";
  return "var(--text-muted, #64748B)";
}

export const DashboardView: React.FC<DashboardViewProps> = ({
  personId,
  broker,
  ticker,
  accounts = [],
  onBrokerChange,
  onTickerChange,
  onResetFilters,
  onDrillDay,
  refreshKey,
}) => {
  const [data, setData] = useState<OverviewResponse | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const [currency, setCurrency] = useState<"USD" | "CNY">("USD");
  const [liveEnabled, setLiveEnabled] = useState<boolean>(true);
  const [tickerInput, setTickerInput] = useState<string>(ticker);

  const [selectedMonth, setSelectedMonth] = useState<string>("");
  const [selectedYear, setSelectedYear] = useState<string>("");
  const [calMode, setCalMode] = useState<CalDisplayMode>("both");
  const [activeSummaryTab, setActiveSummaryTab] = useState<string>("渠道汇总");

  const mountedRef = useRef(true);
  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    setTickerInput(ticker);
  }, [ticker]);

  const fetchOverview = useCallback(
    async (silent = false) => {
      if (!silent) {
        setLoading(true);
        setError(null);
      }
      try {
        const res: OverviewResponse = await api.overview(personId, currency, broker, ticker, liveEnabled);
        if (!mountedRef.current) return;
        if (res.status === "ok") {
          setData(res);
          setError(null);
          const months = res.calendar_data?.months || [];
          const years = res.calendar_data?.years || [];
          setSelectedMonth((prev) => (prev && months.includes(prev) ? prev : months[0] || ""));
          setSelectedYear((prev) => (prev && years.includes(prev) ? prev : years[0] || ""));
          const repNames = (res.summary_reports || []).map((r) => r.name);
          setActiveSummaryTab((prev) => (prev && repNames.includes(prev) ? prev : repNames[0] || "渠道汇总"));
        } else if (!silent) {
          setError(res.message || "获取资产总览失败");
        }
      } catch (err: any) {
        if (mountedRef.current && !silent) {
          setError(err?.message || "请求资产总览出错");
        }
      } finally {
        if (mountedRef.current && !silent) {
          setLoading(false);
        }
      }
    },
    [personId, currency, broker, ticker, liveEnabled],
  );

  useEffect(() => {
    fetchOverview(false);
  }, [fetchOverview, refreshKey]);

  // 与桌面端一致：开启实时行情且为 USD 时，每 10 秒静默刷新一次
  useEffect(() => {
    if (!liveEnabled || currency !== "USD") return;
    const timer = window.setInterval(() => {
      fetchOverview(true);
    }, 10_000);
    return () => window.clearInterval(timer);
  }, [liveEnabled, currency, fetchOverview]);

  const channelOptions = useMemo(() => {
    return Array.from(new Set([...accounts, ...(broker ? [broker] : [])]));
  }, [accounts, broker]);

  const metricCards = data?.metric_cards || [];
  const cashSummary = data?.cash_summary;
  const calData = data?.calendar_data;
  const liveStatus = data?.live_status;
  const summaryReports = data?.summary_reports || [];

  const activeMonthData = selectedMonth ? calData?.by_month?.[selectedMonth] : undefined;
  const activeYearData = selectedYear ? calData?.by_year?.[selectedYear] : undefined;
  const activeSummaryReport =
    summaryReports.find((r) => r.name === activeSummaryTab) || summaryReports[0] || null;

  const renderCalCellLines = (
    gain: number | null,
    rate: number | null,
    missingText = "— 无数据",
  ): React.ReactNode => {
    if (calMode === "amount") {
      return <div>{gain != null ? fmtSignedAmount(gain) : missingText}</div>;
    }
    if (calMode === "rate") {
      return <div>{rate != null ? fmtSignedRate(rate) : gain == null ? missingText : "—"}</div>;
    }
    if (gain == null) {
      return <div>{missingText}</div>;
    }
    return (
      <>
        <div>{fmtSignedAmount(gain)}</div>
        {rate != null && <div style={{ fontSize: "11px", opacity: 0.92 }}>{fmtSignedRate(rate)}</div>}
      </>
    );
  };

  const renderAnnualTotalText = (): string => {
    const t = activeYearData?.annual_total;
    if (!t) return "年度合计：—";
    if (calMode === "rate") {
      return `年度合计：${t.rate != null ? fmtSignedRate(t.rate) : t.gain == null ? "— 数据未完整" : "—"}`;
    }
    if (calMode === "amount") {
      return `年度合计：${t.gain != null ? fmtSignedAmount(t.gain) : "— 数据未完整"}`;
    }
    if (t.gain == null) return "年度合计：— 数据未完整";
    return `年度合计：${fmtSignedAmount(t.gain)}${t.rate != null ? ` (${fmtSignedRate(t.rate)})` : ""}`;
  };

  const handleSubmitTicker = (e: React.FormEvent) => {
    e.preventDefault();
    onTickerChange?.(tickerInput.trim().toUpperCase());
  };

  return (
    <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: "12px", paddingBottom: "20px" }}>
      {/* 1. 顶部筛选与实时行情栏（1:1 对齐客户端顶栏） */}
      <form
        className="card-panel"
        onSubmit={handleSubmitTicker}
        style={{
          display: "flex",
          alignItems: "center",
          gap: "10px",
          padding: "10px 14px",
          flexWrap: "wrap",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
          <span style={{ fontSize: "12px", color: "var(--text-muted)", whiteSpace: "nowrap" }}>券商渠道</span>
          <select
            className="input-control"
            aria-label="券商渠道"
            value={broker}
            onChange={(e) => onBrokerChange?.(e.target.value)}
            style={{ minWidth: "116px", height: "32px", fontSize: "12.5px" }}
          >
            <option value="">全部渠道</option>
            {channelOptions.map((ch) => (
              <option key={ch} value={ch}>
                {CHANNEL_LABEL_MAP[ch.toUpperCase()] || ch}
              </option>
            ))}
          </select>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
          <span style={{ fontSize: "12px", color: "var(--text-muted)", whiteSpace: "nowrap" }}>股票代码</span>
          <input
            name="ticker"
            className="input-control"
            aria-label="股票代码"
            placeholder="全部股票 / 输入 Ticker"
            value={tickerInput}
            onChange={(e) => setTickerInput(e.target.value)}
            style={{ width: "155px", height: "32px", fontSize: "12.5px" }}
          />
          <button
            className="btn"
            type="submit"
            style={{ height: "32px", padding: "0 10px", fontSize: "12px" }}
          >
            筛选
          </button>
        </div>

        <select
          className="input-control"
          aria-label="计价币种"
          value={currency}
          onChange={(e) => setCurrency(e.target.value as "USD" | "CNY")}
          style={{ minWidth: "82px", height: "32px", fontSize: "12.5px" }}
        >
          <option value="USD">美元</option>
          <option value="CNY">人民币</option>
        </select>

        <label
          style={{
            display: "inline-flex",
            alignItems: "center",
            gap: "6px",
            fontSize: "12.5px",
            color: "var(--text-heading)",
            cursor: "pointer",
            userSelect: "none",
            marginLeft: "4px",
          }}
        >
          <input
            type="checkbox"
            checked={liveEnabled}
            onChange={(e) => setLiveEnabled(e.target.checked)}
            style={{ accentColor: "#2563EB", width: "14px", height: "14px" }}
          />
          <span>长桥实时行情 · 10秒</span>
        </label>

        {liveStatus && (
          <span style={{ fontSize: "11.5px", color: "var(--text-muted)", display: "inline-flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
            <span>
              {liveStatus.status_text}
              {liveStatus.active && liveStatus.total_holdings > 0
                ? ` · ${liveStatus.covered}/${liveStatus.total_holdings}报价`
                : ""}
            </span>
            {liveStatus.refreshed_at && (
              <span style={{ color: "var(--text-subtle)" }}>最近刷新时间: {liveStatus.refreshed_at}</span>
            )}
          </span>
        )}

        <div style={{ marginLeft: "auto", display: "flex", alignItems: "center", gap: "8px" }}>
          <button
            type="button"
            className="btn"
            onClick={() => {
              setCurrency("USD");
              setLiveEnabled(true);
              setTickerInput("");
              onResetFilters?.();
            }}
            style={{ height: "32px", padding: "0 12px", fontSize: "12px" }}
          >
            重置筛选
          </button>
        </div>
      </form>

      {loading && !data ? (
        <div className="card-panel" style={{ display: "flex", alignItems: "center", justifyContent: "center", height: "280px" }}>
          <span style={{ color: "var(--brand, #2563EB)", fontSize: "13.5px" }}>正在加载全时期财务计算与实时行情...</span>
        </div>
      ) : error && !data ? (
        <div style={{ padding: "18px", color: "var(--loss-color)", background: "var(--error-bg)", borderRadius: "10px" }}>
          {error}
        </div>
      ) : (
        <>
          {/* 2. 顶部账户现金与仓位概览横幅（仅个人 / 全部人员视角可见，对齐 CashSummaryBanner） */}
          {cashSummary?.visible && (
            <div
              className="card-panel"
              style={{
                display: "flex",
                alignItems: "center",
                gap: "16px",
                padding: "12px 16px",
                flexWrap: "wrap",
              }}
            >
              <div style={{ display: "flex", alignItems: "center", gap: "20px", flexWrap: "wrap" }}>
                <div>
                  <div style={{ fontSize: "11px", color: "var(--text-muted)" }}>账户总现金 (USD)</div>
                  <div
                    className="font-mono"
                    style={{
                      fontSize: "16px",
                      fontWeight: 700,
                      marginTop: "2px",
                      color:
                        !cashSummary.has_any_cash
                          ? "var(--text-subtle)"
                          : (cashSummary.total_cash || 0) < 0
                            ? "var(--loss-color, #DC2626)"
                            : "var(--text-heading)",
                    }}
                  >
                    {cashSummary.has_any_cash ? fmtMoneyUsd(cashSummary.total_cash ?? null) : "暂无快照"}
                  </div>
                </div>
                <div>
                  <div style={{ fontSize: "11px", color: "var(--text-muted)" }}>总权益 (市值+现金)</div>
                  <div className="font-mono" style={{ fontSize: "16px", fontWeight: 700, marginTop: "2px", color: "var(--text-heading)" }}>
                    {fmtMoneyUsd(cashSummary.total_equity ?? null, false)}
                  </div>
                </div>
                <div>
                  <div style={{ fontSize: "11px", color: "var(--text-muted)" }}>当前股票仓位</div>
                  <div
                    className="font-mono"
                    style={{
                      fontSize: "16px",
                      fontWeight: 700,
                      marginTop: "2px",
                      color:
                        cashSummary.position_ratio_pct == null
                          ? "var(--text-muted)"
                          : cashSummary.has_margin
                            ? "var(--loss-color, #DC2626)"
                            : "var(--brand, #2563EB)",
                    }}
                  >
                    {cashSummary.position_ratio_pct != null
                      ? `${cashSummary.position_ratio_pct.toFixed(1)}%${cashSummary.has_margin ? " (含融资)" : ""}`
                      : "—"}
                  </div>
                </div>
              </div>

              <div style={{ width: "1px", alignSelf: "stretch", background: "var(--border-color, #E2E8F0)" }} />

              <div style={{ display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap", flex: 1 }}>
                {cashSummary.channels.map((ch) => {
                  const hasVal = ch.amount != null;
                  const amtColor = !hasVal
                    ? "var(--text-subtle)"
                    : (ch.amount as number) < 0
                      ? "var(--loss-color, #DC2626)"
                      : (ch.amount as number) > 0
                        ? "var(--profit-color, #16A34A)"
                        : "var(--text-heading)";
                  const tip = !hasVal
                    ? `${ch.name} 暂无现金数据`
                    : ch.source === "锚点推算"
                      ? `${ch.name} 锚点推算现金：${fmtMoneyUsd(ch.amount)}\n基准日期：${ch.anchor_date || "—"}\n基准金额：${fmtMoneyUsd(ch.anchor_amount ?? null)}\n后续叠加成交：${ch.trades_applied || 0} 笔`
                      : `${ch.name} 券商 API 实时现金：${fmtMoneyUsd(ch.amount)}\n更新时间：${ch.updated_at || "—"}`;
                  return (
                    <div
                      key={ch.code}
                      title={tip}
                      style={{
                        background: "var(--bg-subtle, #F8FAFC)",
                        border: "1px solid var(--border-color, #E2E8F0)",
                        borderRadius: "8px",
                        padding: "6px 10px",
                        minWidth: "110px",
                      }}
                    >
                      <div style={{ fontSize: "12px", display: "flex", alignItems: "center", gap: "5px" }}>
                        <strong style={{ color: "var(--text-heading)" }}>{ch.name}</strong>
                        <span style={{ fontSize: "10px", color: "var(--text-muted)" }}>{ch.source}</span>
                      </div>
                      <div className="font-mono" style={{ fontSize: "13px", fontWeight: 700, color: amtColor, marginTop: "2px" }}>
                        {hasVal ? fmtMoneyUsd(ch.amount) : "—"}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* 3. 18 张 KPI 指标卡片（6 列 × 3 行，1:1 对齐客户端 MetricCard 网格） */}
          <div
            style={{
              display: "grid",
              gridTemplateColumns: "repeat(auto-fill, minmax(185px, 1fr))",
              gap: "10px",
            }}
            className="overview-kpi-grid"
          >
            <style>{`
              @media (min-width: 1200px) {
                .overview-kpi-grid {
                  grid-template-columns: repeat(6, minmax(0, 1fr)) !important;
                }
              }
              @media (max-width: 1024px) {
                .overview-cal-split {
                  grid-template-columns: 1fr !important;
                }
              }
            `}</style>
            {metricCards.map((card) => {
              const color = toneColor(card.tone);
              return (
                <div
                  key={card.name}
                  className="card-panel"
                  title={card.formula || card.name}
                  style={{
                    padding: "11px 13px",
                    minHeight: "88px",
                    display: "flex",
                    flexDirection: "column",
                    justifyContent: "space-between",
                    gap: "3px",
                    borderRadius: "12px",
                  }}
                >
                  <div style={{ fontSize: "12.5px", fontWeight: 500, color, lineHeight: 1.3 }}>
                    {card.name}
                  </div>
                  <div
                    className="font-mono"
                    style={{
                      fontSize: "17px",
                      fontWeight: 700,
                      color,
                      lineHeight: 1.25,
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                    }}
                  >
                    {card.formatted}
                  </div>
                  <div
                    style={{
                      fontSize: "11px",
                      color,
                      opacity: card.tone === "neutral" ? 0.72 : 0.88,
                      lineHeight: 1.25,
                      whiteSpace: "nowrap",
                      overflow: "hidden",
                      textOverflow: "ellipsis",
                    }}
                  >
                    {card.day || "—"}
                  </div>
                </div>
              );
            })}
          </div>

          {/* 4. 中间 3:2 双栏：收益交易日历 + 年度每月盈亏季度矩阵 */}
          <div
            className="overview-cal-split"
            style={{
              display: "grid",
              gridTemplateColumns: "minmax(0, 3fr) minmax(0, 2fr)",
              gap: "16px",
              alignItems: "stretch",
            }}
          >
            {/* 4A. 收益交易日历 */}
            <div className="card-panel" style={{ padding: "14px", display: "flex", flexDirection: "column", gap: "10px" }}>
              <div style={{ display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" }}>
                <span style={{ fontSize: "13.5px", fontWeight: 600, color: "var(--text-heading)" }}>收益交易日历</span>
                <select
                  className="input-control"
                  aria-label="选择日历月份"
                  value={selectedMonth}
                  onChange={(e) => setSelectedMonth(e.target.value)}
                  style={{ minWidth: "125px", height: "30px", fontSize: "12.5px" }}
                >
                  {(calData?.months || []).map((m) => (
                    <option key={m} value={m}>
                      {m}
                    </option>
                  ))}
                </select>
                <div style={{ marginLeft: "auto", display: "inline-flex", gap: "6px" }}>
                  {(
                    [
                      ["amount", "金额"],
                      ["rate", "收益率"],
                      ["both", "都展示"],
                    ] as const
                  ).map(([key, label]) => {
                    const active = calMode === key;
                    return (
                      <button
                        key={key}
                        type="button"
                        onClick={() => setCalMode(key)}
                        style={{
                          padding: "4px 10px",
                          fontSize: "12px",
                          fontWeight: active ? 700 : 600,
                          borderRadius: "6px",
                          cursor: "pointer",
                          border: active ? "1px solid #2563EB" : "1px solid var(--border-color, #CBD5E1)",
                          background: active ? "#2563EB" : "var(--bg-subtle, #F8FAFC)",
                          color: active ? "#FFFFFF" : "var(--text-muted, #475569)",
                        }}
                      >
                        {label}
                      </button>
                    );
                  })}
                </div>
              </div>

              <div style={{ overflowX: "auto", flex: 1 }}>
                <table
                  style={{
                    width: "100%",
                    borderCollapse: "collapse",
                    tableLayout: "fixed",
                    border: "1px solid var(--border-color, #E2E8F0)",
                  }}
                >
                  <thead>
                    <tr style={{ background: "var(--bg-subtle, #F8FAFC)" }}>
                      {["周一", "周二", "周三", "周四", "周五", "本周合计"].map((hdr) => (
                        <th
                          key={hdr}
                          style={{
                            padding: "7px 4px",
                            fontSize: "12px",
                            fontWeight: 600,
                            color: "var(--text-muted)",
                            border: "1px solid var(--border-color, #E2E8F0)",
                            textAlign: "center",
                          }}
                        >
                          {hdr}
                        </th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {(activeMonthData?.weeks || []).length === 0 ? (
                      <tr>
                        <td
                          colSpan={6}
                          style={{
                            padding: "48px 12px",
                            textAlign: "center",
                            color: "var(--text-muted)",
                            fontSize: "13px",
                          }}
                        >
                          暂无当月收益日历数据
                        </td>
                      </tr>
                    ) : (
                      (activeMonthData?.weeks || []).map((wk, wIdx) => {
                        const wkColor = valColor(wk.week_total.gain, wk.week_total.rate, calMode);
                        return (
                          <tr key={wIdx}>
                            {wk.days.map((d, dIdx) => {
                              const cColor = d.in_month ? valColor(d.gain, d.rate, calMode) : "var(--text-muted)";
                              const dayTitle = !d.in_month
                                ? ""
                                : d.is_live
                                  ? `${d.label} · 实时估值`
                                  : d.is_estimate
                                    ? `${d.label} · 历史估值`
                                    : d.label;
                              const missingTxt = d.is_live
                                ? "— 等待报价/基准"
                                : d.is_estimate
                                  ? "— 数据未完整"
                                  : "— 无数据";
                              return (
                                <td
                                  key={dIdx}
                                  onClick={() => {
                                    if (d.in_month && d.date && onDrillDay) {
                                      onDrillDay(d.date, d.is_live);
                                    }
                                  }}
                                  style={{
                                    border: "1px solid var(--border-color, #E2E8F0)",
                                    padding: "7px 6px",
                                    height: "66px",
                                    verticalAlign: "middle",
                                    cursor: d.in_month && d.date ? "pointer" : "default",
                                    color: cColor,
                                    fontSize: "12px",
                                    lineHeight: 1.35,
                                    background: d.is_live ? "rgba(37, 99, 235, 0.04)" : "transparent",
                                  }}
                                  className="font-mono"
                                >
                                  {d.in_month && (
                                    <>
                                      <div style={{ fontSize: "11.5px", fontWeight: d.is_live ? 700 : 500, marginBottom: "2px" }}>
                                        {dayTitle}
                                      </div>
                                      {renderCalCellLines(d.gain, d.rate, missingTxt)}
                                    </>
                                  )}
                                </td>
                              );
                            })}
                            <td
                              style={{
                                border: "1px solid var(--border-color, #E2E8F0)",
                                padding: "7px 6px",
                                height: "66px",
                                verticalAlign: "middle",
                                color: wkColor,
                                fontSize: "12px",
                                fontWeight: 600,
                                lineHeight: 1.35,
                              }}
                              className="font-mono"
                            >
                              {renderCalCellLines(wk.week_total.gain, wk.week_total.rate, "—")}
                            </td>
                          </tr>
                        );
                      })
                    )}
                  </tbody>
                </table>
              </div>

              <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                点击日期查看收益；实时估值计入日、周、月汇总，收盘记录更新后自动替换。
              </div>
            </div>

            {/* 4B. 年度每月盈亏季度矩阵 */}
            <div className="card-panel" style={{ padding: "14px", display: "flex", flexDirection: "column", gap: "10px" }}>
              <div style={{ display: "flex", alignItems: "center", gap: "10px", flexWrap: "wrap" }}>
                <span style={{ fontSize: "13.5px", fontWeight: 600, color: "var(--text-heading)" }}>
                  {selectedYear ? `${selectedYear} 年每月盈亏（${calData?.currency || currency}）` : "本年每月盈亏"}
                </span>
                <select
                  className="input-control"
                  aria-label="选择年度"
                  value={selectedYear}
                  onChange={(e) => setSelectedYear(e.target.value)}
                  disabled={(calData?.years || []).length === 0}
                  style={{ minWidth: "96px", height: "30px", fontSize: "12.5px" }}
                >
                  {(calData?.years || []).map((y) => (
                    <option key={y} value={y}>
                      {y}
                    </option>
                  ))}
                </select>
              </div>

              <div style={{ overflowX: "auto", flex: 1 }}>
                <table
                  style={{
                    width: "100%",
                    height: "100%",
                    borderCollapse: "collapse",
                    tableLayout: "fixed",
                    border: "1px solid var(--border-color, #E2E8F0)",
                  }}
                >
                  <tbody>
                    {[0, 1, 2, 3].map((qIdx) => {
                      const qInfo = activeYearData?.quarters?.[qIdx];
                      const qColor = qInfo ? valColor(qInfo.gain, qInfo.rate, calMode) : "var(--text-muted)";
                      return (
                        <tr key={qIdx}>
                          <th
                            style={{
                              width: "62px",
                              border: "1px solid var(--border-color, #E2E8F0)",
                              background: "var(--bg-subtle, #F8FAFC)",
                              color: "var(--text-muted)",
                              fontSize: "12px",
                              fontWeight: 600,
                              textAlign: "center",
                              padding: "6px 4px",
                            }}
                          >
                            {qInfo?.label || `第${qIdx + 1}季`}
                          </th>
                          {[0, 1, 2].map((mOffset) => {
                            const mIdx = qIdx * 3 + mOffset;
                            const mInfo = activeYearData?.months?.[mIdx];
                            const mColor = mInfo ? valColor(mInfo.gain, mInfo.rate, calMode) : "var(--text-muted)";
                            return (
                              <td
                                key={mOffset}
                                className="font-mono"
                                style={{
                                  border: "1px solid var(--border-color, #E2E8F0)",
                                  textAlign: "center",
                                  verticalAlign: "middle",
                                  padding: "10px 4px",
                                  height: "82px",
                                  color: mColor,
                                  fontSize: "12px",
                                  lineHeight: 1.4,
                                }}
                              >
                                <div style={{ fontSize: "12px", fontWeight: 600, marginBottom: "2px" }}>
                                  {mInfo?.label || `${mIdx + 1}月`}
                                </div>
                                {renderCalCellLines(mInfo?.gain ?? null, mInfo?.rate ?? null, "— 无数据/未完整")}
                              </td>
                            );
                          })}
                          <td
                            className="font-mono"
                            style={{
                              border: "1px solid var(--border-color, #E2E8F0)",
                              textAlign: "center",
                              verticalAlign: "middle",
                              padding: "10px 4px",
                              height: "82px",
                              color: qColor,
                              fontSize: "12px",
                              fontWeight: 600,
                              lineHeight: 1.4,
                              background: "var(--bg-subtle, rgba(248, 250, 252, 0.5))",
                            }}
                          >
                            <div style={{ fontSize: "12px", marginBottom: "2px" }}>季度合计</div>
                            {renderCalCellLines(qInfo?.gain ?? null, qInfo?.rate ?? null, "— 无数据/未完整")}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              </div>

              <div style={{ display: "flex", flexDirection: "column", gap: "3px" }}>
                <div className="font-mono" style={{ fontSize: "13px", fontWeight: 600, color: "var(--text-heading)" }}>
                  {renderAnnualTotalText()}
                </div>
                <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                  按已有每日盈亏及当日实时估值汇总；无数据不当作零。
                </div>
              </div>
            </div>
          </div>

          {/* 5. 底部 4 张汇总报表（渠道汇总 / 分类汇总 / 季度矩阵 / 月度趋势，对齐客户端 ReportPage） */}
          {summaryReports.length > 0 && (
            <div className="card-panel" style={{ padding: "14px", display: "flex", flexDirection: "column", gap: "10px" }}>
              <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                {summaryReports.map((rep) => {
                  const active = rep.name === activeSummaryReport?.name;
                  return (
                    <button
                      key={rep.name}
                      type="button"
                      onClick={() => setActiveSummaryTab(rep.name)}
                      style={{
                        padding: "6px 14px",
                        fontSize: "12.5px",
                        fontWeight: active ? 700 : 600,
                        borderRadius: "8px",
                        cursor: "pointer",
                        border: active ? "1px solid #2563EB" : "1px solid var(--border-color, #E2E8F0)",
                        background: active ? "#2563EB" : "var(--bg-subtle, #F8FAFC)",
                        color: active ? "#FFFFFF" : "var(--text-muted, #475569)",
                      }}
                    >
                      {rep.name}
                    </button>
                  );
                })}
                {activeSummaryReport && (
                  <span style={{ marginLeft: "auto", fontSize: "12px", color: "var(--text-muted)" }}>
                    共 {activeSummaryReport.rows.length} 行
                  </span>
                )}
              </div>

              {activeSummaryReport && (
                <>
                  <div style={{ overflowX: "auto" }}>
                    <table
                      style={{
                        width: "100%",
                        borderCollapse: "collapse",
                        fontSize: "12.5px",
                      }}
                    >
                      <thead>
                        <tr style={{ background: "var(--bg-subtle, #F8FAFC)" }}>
                          {activeSummaryReport.columns.map((col, idx) => (
                            <th
                              key={`${col}-${idx}`}
                              style={{
                                padding: "8px 10px",
                                borderBottom: "1px solid var(--border-color, #E2E8F0)",
                                color: "var(--text-muted)",
                                fontWeight: 600,
                                textAlign: "center",
                                whiteSpace: "nowrap",
                              }}
                            >
                              {col}
                            </th>
                          ))}
                        </tr>
                      </thead>
                      <tbody>
                        {activeSummaryReport.rows.length === 0 ? (
                          <tr>
                            <td
                              colSpan={Math.max(1, activeSummaryReport.columns.length)}
                              style={{ padding: "24px", textAlign: "center", color: "var(--text-muted)" }}
                            >
                              暂无数据
                            </td>
                          </tr>
                        ) : (
                          activeSummaryReport.rows.map((row, rIdx) => (
                            <tr
                              key={rIdx}
                              style={{
                                borderBottom: "1px solid var(--border-subtle, #F1F5F9)",
                                background: rIdx % 2 === 1 ? "var(--bg-subtle, rgba(248, 250, 252, 0.55))" : "transparent",
                              }}
                            >
                              {row.map((cell, cIdx) => (
                                <td
                                  key={cIdx}
                                  className={cIdx > 0 ? "font-mono" : undefined}
                                  style={{
                                    padding: "8px 10px",
                                    textAlign: "center",
                                    whiteSpace: "nowrap",
                                    fontWeight: cIdx === 0 ? 600 : cell.tone === "profit" || cell.tone === "loss" ? 600 : 400,
                                    color: toneColor(cell.tone),
                                  }}
                                >
                                  {cell.text}
                                </td>
                              ))}
                            </tr>
                          ))
                        )}
                      </tbody>
                    </table>
                  </div>
                  {activeSummaryReport.note && (
                    <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>{activeSummaryReport.note}</div>
                  )}
                </>
              )}
            </div>
          )}
        </>
      )}
    </div>
  );
};
