import { SystemBootstrap, TradeItem, WatchlistItem, ReportDetailData } from "../types";

export interface TodayFilters {
  person_id?: number | null;
  as_of?: string;
  asset_broker?: string;
  asset_ticker?: string;
  ticker?: string;
  channel?: string;
  search?: string;
  live?: string;
  sort_col?: string;
  sort_dir?: string;
}

export const todayQuery = (filters: TodayFilters) => {
  const query = new URLSearchParams();
  Object.entries(filters).forEach(([key, value]) => {
    if (value != null && value !== "") query.set(key, String(value));
  });
  return query.toString();
};

type Amount = string | null;
export interface PnlPoint { time: string; pnl: Amount; session: string | null }
export interface TodaySnapshot {
  status: string; name: string; columns: string[]; rows: (string | number | null)[][];
  items: Record<string, any>[]; total_rows: number; note: string;
  summary: { pnl: Amount; rate: Amount; up: number; down: number; flat: number; unknown: number; cumulative: Amount;
    history_rank?: { title: string; text: string; rank: number | null; direction: string | null; valid_days: number; excluded_days: number; note: string } };
  summary_row: (string | number | null)[];
  channels: { channel: string; pnl: Amount; asset: Amount; rate: Amount }[];
  selected_channels: { channel: string; pnl: Amount; asset: Amount; rate: Amount }[];
  asset_total: Amount;
  available_channels: string[]; tickers: string[];
  quote: { status: string; session: string; fresh: number; count: number; refreshed_at: string; enabled: boolean;
    latest_at: string | null; reference_dates: string[] };
  source: { path: string; identity: string; selected_day: string; profit_day: string | null; person_ids: number[] | null };
  curve: { day: string; target_day: string; fallback: boolean; points: PnlPoint[];
    interval_minutes: number; historical: boolean; warning: string; pending: boolean; message: string;
    boundaries: { time: string; label: string }[]; complete_points: number;
    latest: PnlPoint | null; high: PnlPoint | null; low: PnlPoint | null;
    scope_parts?: { current_holdings: string | null; closed_today: string | null; other: string | null } | null };
}

function getCsrfToken(): string {
  const match = document.cookie.match(new RegExp("(^| )money_csrf_token=([^;]+)"));
  return match ? match[2] : "";
}

export async function requestApi<T = any>(
  endpoint: string,
  options: RequestInit = {}
): Promise<T> {
  const headers = new Headers(options.headers || {});
  headers.set("Accept", "application/json");

  // Inject CSRF token on mutating requests
  const method = (options.method || "GET").toUpperCase();
  if (["POST", "PUT", "DELETE", "PATCH"].includes(method)) {
    const token = getCsrfToken();
    if (token) {
      headers.set("X-CSRF-Token", token);
    }
  }

  const response = await fetch(endpoint, {
    ...options,
    headers,
  });

  if (response.status === 401) {
    // Remote unauthenticated
    const data = await response.json().catch(() => ({}));
    if (typeof window !== "undefined") {
      window.dispatchEvent(new CustomEvent("money_auth_required"));
    }
    const err: any = new Error(data.message || "需要登录");
    err.status = 401;
    err.loginRequired = true;
    throw err;
  }

  if (response.status === 403) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.message || "无权执行此操作");
  }

  if (!response.ok) {
    const data = await response.json().catch(() => ({}));
    throw new Error(data.message || `请求失败 (${response.status})`);
  }

  return response.json();
}

export const api = {
  // Bootstrap & Profile
  bootstrap: () => requestApi<SystemBootstrap>("/api/v1/bootstrap"),

  // Portfolio Overview & KPIs
  overview: (personId?: number | null, currency = "USD", broker = "", ticker = "", live = true) => {
    const query = new URLSearchParams();
    if (personId != null) query.set("person_id", String(personId));
    if (currency) query.set("currency", currency);
    if (broker) query.set("broker", broker);
    if (ticker) query.set("ticker", ticker);
    query.set("live", live ? "1" : "0");
    return requestApi(`/api/v1/portfolio/overview?${query.toString()}`);
  },

  // Holdings & Today Intraday PnL
  holdingsToday: (filters: TodayFilters = {}, signal?: AbortSignal) =>
    requestApi<TodaySnapshot>(`/api/v1/holdings/today?${todayQuery(filters)}`, { signal }),
  savedTodayCurve: (filters: TodayFilters = {}, signal?: AbortSignal) =>
    requestApi<{ status: string; curve: TodaySnapshot["curve"] }>(`/api/v1/charts/today?${todayQuery(filters)}`, { signal }),

  // Trades & Provenance
  trades: (params: {
    page?: number;
    size?: number;
    person_id?: number | null;
    symbol?: string;
    broker?: string;
    side?: string;
    search?: string;
    sort_col?: string;
    sort_dir?: string;
  }) => {
    const query = new URLSearchParams();
    if (params.page) query.set("page", String(params.page));
    if (params.size) query.set("size", String(params.size));
    if (params.person_id != null) query.set("person_id", String(params.person_id));
    if (params.symbol) query.set("symbol", params.symbol);
    if (params.broker) query.set("broker", params.broker);
    if (params.side) query.set("side", params.side);
    if (params.search) query.set("search", params.search);
    if (params.sort_col) query.set("sort_col", params.sort_col);
    if (params.sort_dir) query.set("sort_dir", params.sort_dir);
    return requestApi<{
      status: string;
      trades: TradeItem[];
      items?: TradeItem[];
      columns: string[];
      total?: number;
      sort_col?: string;
      sort_dir?: string;
      pagination: { page: number; size: number; total: number; total_pages: number };
    }>(`/api/v1/trades?${query.toString()}`);
  },

  tradeDetail: (tradeId: number) =>
    requestApi(`/api/v1/trades/detail?trade_id=${tradeId}`),

  // Reports
  reportsList: () => requestApi("/api/v1/reports"),
  reportDetail: (
    reportName: string,
    personId?: number | null,
    search?: string,
    page?: number,
    pageSize?: number,
    sortCol?: string,
    sortDir?: string,
    signal?: AbortSignal
  ) => {
    const query = new URLSearchParams();
    if (personId != null) query.set("person_id", String(personId));
    if (search) query.set("search", search);
    if (page != null) query.set("page", String(page));
    if (pageSize != null) query.set("page_size", String(pageSize));
    if (sortCol) query.set("sort_col", sortCol);
    if (sortDir) query.set("sort_dir", sortDir);
    return requestApi<ReportDetailData>(`/api/v1/reports/${encodeURIComponent(reportName)}?${query.toString()}`, { signal });
  },

  // Entities Breakdown
  people: () => requestApi("/api/v1/people"),
  brokers: () => requestApi("/api/v1/brokers"),
  ownership: () => requestApi("/api/v1/ownership"),
  ownershipAnalysis: (filters: Record<string,string>) => requestApi("/api/v1/ownership?" + new URLSearchParams(filters).toString()),
  earningsCalendar: (year?: number, month?: number, sortDir?: string, personId?: number | null, broker = "", ticker = "") => {
    const query = new URLSearchParams();
    if (year != null) query.set("year", String(year));
    if (month != null) query.set("month", String(month));
    if (sortDir) query.set("sort_dir", sortDir);
    if (personId != null) query.set("person_id", String(personId));
    if (broker) query.set("broker", broker);
    if (ticker) query.set("ticker", ticker);
    return requestApi(`/api/v1/earnings-calendar?${query.toString()}`);
  },

  // Charts
  derivedProgress: () => requestApi("/api/v1/system/derived-progress"),
  historicalTrend: (filters: { kind: string; period: string; mode: string; zeroBase?: boolean; channels: string[]; ticker: string; personId: number | null; search?: string; assetBroker?: string; assetTicker?: string }) => {
    const query = new URLSearchParams({
      kind: filters.kind,
      period: filters.period,
      mode: filters.mode,
      zero_base: filters.zeroBase === false ? "0" : "1",
    });
    if (filters.personId != null) query.set("person_id", String(filters.personId));
    if (filters.ticker) query.set("ticker", filters.ticker);
    if (filters.search) query.set("search", filters.search);
    if (filters.assetBroker) query.set("asset_broker", filters.assetBroker);
    if (filters.assetTicker) query.set("asset_ticker", filters.assetTicker);
    filters.channels.forEach(channel => query.append("channel", channel));
    return requestApi(`/api/v1/charts/history?${query.toString()}`);
  },
  portfolioTrend: (personId: number | null, broker: string, signal: AbortSignal) => {
    const query = new URLSearchParams();
    if (personId != null) query.set("person_id", String(personId));
    if (broker) query.set("broker", broker);
    return requestApi(`/api/v1/charts/portfolio_trend?${query.toString()}`, { signal });
  },
  charts: (personId?: number | null) => {
    const query = new URLSearchParams();
    if (personId != null) query.set("person_id", String(personId));
    return requestApi(`/api/v1/charts?${query.toString()}`);
  },
  topDays: (personId?: number | null, topN = 20) => {
    const query = new URLSearchParams();
    if (personId != null) query.set("person_id", String(personId));
    query.set("top_n", String(topN));
    return requestApi(`/api/v1/charts/top_days?${query.toString()}`);
  },
  topMonths: (personId?: number | null, topN = 20) => {
    const query = new URLSearchParams();
    if (personId != null) query.set("person_id", String(personId));
    query.set("top_n", String(topN));
    return requestApi(`/api/v1/charts/top_months?${query.toString()}`);
  },
  ranking: (personId?: number | null) => {
    const query = new URLSearchParams();
    if (personId != null) query.set("person_id", String(personId));
    return requestApi(`/api/v1/charts/ranking?${query.toString()}`);
  },

  // Market Monitoring & Alert Rules
  monitoringWatchlist: () =>
    requestApi<{ status: string; items: WatchlistItem[]; count: number }>("/api/v1/monitoring/watchlist"),
  addWatchlist: (symbol: string) =>
    requestApi("/api/v1/monitoring/watchlist/add", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol }),
    }),
  deleteWatchlist: (symbol: string) =>
    requestApi("/api/v1/monitoring/watchlist/delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol }),
    }),
  toggleWatchlistStar: (symbol: string, starred: boolean) =>
    requestApi<{ status: string; symbol: string; starred: boolean }>("/api/v1/monitoring/watchlist/star", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol, starred }),
    }),
  monitoringRules: () => requestApi("/api/v1/monitoring/rules"),
  toggleRule: (ruleId: string, enabled: boolean) =>
    requestApi(`/api/v1/monitoring/rules/${ruleId}/toggle`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ enabled }),
    }),
  monitoringAlerts: (params?: { sort_col?: string; sort_dir?: string }) => {
    const query = new URLSearchParams();
    if (params?.sort_col) query.set("sort_col", params.sort_col);
    if (params?.sort_dir) query.set("sort_dir", params.sort_dir);
    return requestApi<{ status: string; items: any[]; count: number; sort_col?: string; sort_dir?: string }>(
      `/api/v1/monitoring/alerts?${query.toString()}`
    );
  },
  monitoringAlertsRead: (eventIds?: string[]) =>
    requestApi("/api/v1/monitoring/alerts/read", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ event_ids: eventIds }),
    }),
  monitoringAlertsClear: () =>
    requestApi("/api/v1/monitoring/alerts/clear", {
      method: "POST",
    }),
  monitoringKline: (symbol: string) =>
    requestApi(`/api/v1/monitoring/kline?symbol=${encodeURIComponent(symbol)}`),

  // AI Assistant
  aiStatus: (provider?: "codex" | "gemini" | "google_api", force = false) => {
    const params = new URLSearchParams();
    if (provider) params.set("provider", provider);
    if (force) params.set("force", "1");
    const qs = params.toString();
    return requestApi(qs ? `/api/v1/ai/status?${qs}` : "/api/v1/ai/status");
  },
  aiAgyModels: (force = false) =>
    requestApi(force ? "/api/v1/ai/agy/models?force=1" : "/api/v1/ai/agy/models"),
  aiSaveAgyModel: (model: string) =>
    requestApi("/api/v1/ai/agy/model", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ model }),
    }),
  aiGoogleApiConfig: () => requestApi("/api/v1/ai/google-api/config"),
  aiSaveGoogleApiConfig: (payload: {
    api_key?: string;
    model?: string;
    monthly_budget_usd?: string | number;
    max_output_tokens?: number;
  }) =>
    requestApi("/api/v1/ai/google-api/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  aiGoogleApiFetchModels: (api_key?: string) =>
    requestApi("/api/v1/ai/google-api/models", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(api_key ? { api_key } : {}),
    }),
  aiGoogleApiCalibrate: (spent_usd: string | number) =>
    requestApi("/api/v1/ai/google-api/calibrate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ spent_usd }),
    }),
  aiScopeOptions: () => requestApi("/api/v1/ai/scope-options"),
  aiChatHistory: (channel?: string, symbol?: string) => {
    const params = new URLSearchParams();
    if (channel && channel !== "全部渠道") params.set("channel", channel);
    if (symbol && symbol !== "全部标的" && symbol !== "全部股票") params.set("symbol", symbol);
    const qs = params.toString();
    return requestApi(qs ? `/api/v1/ai/history?${qs}` : "/api/v1/ai/history");
  },
  aiChat: (
    message: string,
    personId?: number | null,
    provider: "codex" | "gemini" | "google_api" = "gemini",
    opts?: { model?: string; channel?: string; symbol?: string; include_context?: boolean; include_market_news?: boolean }
  ) =>
    requestApi("/api/v1/ai/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        prompt: message,
        message,
        person_id: personId,
        provider,
        ...(opts?.model ? { model: opts.model } : {}),
        ...(opts?.channel ? { channel: opts.channel } : {}),
        ...(opts?.symbol ? { symbol: opts.symbol } : {}),
        include_context: opts?.include_context ?? true,
        include_market_news: opts?.include_market_news ?? true,
      }),
    }),
  aiClear: (channel?: string, symbol?: string) =>
    requestApi("/api/v1/ai/clear", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ channel: channel || "全部渠道", symbol: symbol || "全部标的" }),
    }),
  aiStockHistory: (symbol?: string) =>
    requestApi(symbol ? `/api/v1/ai/stock/history?symbol=${encodeURIComponent(symbol)}` : "/api/v1/ai/stock/history"),
  aiStockClear: (symbol: string) =>
    requestApi("/api/v1/ai/stock/clear", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol }),
    }),
  aiStockChat: (
    symbol: string,
    message: string,
    provider: "codex" | "gemini" | "google_api" = "gemini",
    model?: string
  ) =>
    requestApi("/api/v1/ai/stock/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ symbol, prompt: message, message, provider, ...(model ? { model } : {}) }),
    }),
  aiLakeWriterHistory: (tabId?: string) =>
    requestApi(
      tabId
        ? `/api/v1/ai/lake-writer/history?tab_id=${encodeURIComponent(tabId)}`
        : "/api/v1/ai/lake-writer/history"
    ),
  aiLakeWriterCreateTab: (title?: string) =>
    requestApi("/api/v1/ai/lake-writer/tabs", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(title ? { title } : {}),
    }),
  aiLakeWriterRenameTab: (tabId: string, title: string) =>
    requestApi(`/api/v1/ai/lake-writer/tabs/${encodeURIComponent(tabId)}/rename`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ title }),
    }),
  aiLakeWriterDeleteTab: (tabId: string) =>
    requestApi(`/api/v1/ai/lake-writer/tabs/${encodeURIComponent(tabId)}/delete`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({}),
    }),
  aiLakeWriterClear: (tabId?: string) =>
    requestApi("/api/v1/ai/lake-writer/clear", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(tabId ? { tab_id: tabId } : {}),
    }),
  aiLakeWriterChat: (
    message: string,
    model?: string,
    provider: "gemini" | "google_api" = "gemini",
    tabId?: string
  ) =>
    requestApi("/api/v1/ai/lake-writer/chat", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        prompt: message,
        message,
        provider,
        ...(model ? { model } : {}),
        ...(tabId ? { tab_id: tabId } : {}),
      }),
    }),
  aiLakeWriterAdminArchives: (owner?: string, q?: string) => {
    const params = new URLSearchParams();
    if (owner) params.set("owner", owner);
    if (q) params.set("q", q);
    const qs = params.toString();
    return requestApi(qs ? `/api/v1/ai/lake-writer/admin/archives?${qs}` : "/api/v1/ai/lake-writer/admin/archives");
  },
  aiAfterHoursReports: (person?: string) =>
    requestApi(
      person
        ? `/api/v1/ai/after-hours/reports?person=${encodeURIComponent(person)}`
        : "/api/v1/ai/after-hours/reports"
    ),
  aiAfterHoursDetail: (reportId: string) =>
    requestApi(`/api/v1/ai/after-hours/report/${encodeURIComponent(reportId)}`),
  aiAfterHoursDelete: (reportId: string) =>
    requestApi(`/api/v1/ai/after-hours/report/${encodeURIComponent(reportId)}`, {
      method: "DELETE",
    }),
  aiAfterHoursGenerate: (payload: {
    trade_date?: string;
    person?: string;
    run_sync?: boolean;
    provider?: "codex" | "gemini" | "google_api";
    model?: string;
    async?: boolean;
  }) =>
    requestApi("/api/v1/ai/after-hours/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  aiAfterHoursTaskStatus: (taskId: string) =>
    requestApi(`/api/v1/ai/after-hours/task/${encodeURIComponent(taskId)}`),
  aiAfterHoursSaveChecklist: (reportId: string, checkedIds: string[]) =>
    requestApi(`/api/v1/ai/after-hours/report/${encodeURIComponent(reportId)}/checklist`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ checked_ids: checkedIds }),
    }),
  aiAfterHoursFollowup: (
    reportId: string,
    question: string,
    model?: string,
    provider: "codex" | "gemini" | "google_api" = "gemini"
  ) =>
    requestApi(`/api/v1/ai/after-hours/report/${encodeURIComponent(reportId)}/followup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, provider, ...(model ? { model } : {}) }),
    }),
  aiMonthlyReviewReports: (person?: string) =>
    requestApi(
      person
        ? `/api/v1/ai/monthly-review/reports?person=${encodeURIComponent(person)}`
        : "/api/v1/ai/monthly-review/reports"
    ),
  aiMonthlyReviewDetail: (reportId: string) =>
    requestApi(`/api/v1/ai/monthly-review/report/${encodeURIComponent(reportId)}`),
  aiMonthlyReviewDelete: (reportId: string) =>
    requestApi(`/api/v1/ai/monthly-review/report/${encodeURIComponent(reportId)}`, {
      method: "DELETE",
    }),
  aiMonthlyReviewBatchDelete: (ids: string[]) =>
    requestApi("/api/v1/ai/monthly-review/reports/batch-delete", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ ids }),
    }),
  aiMonthlyReviewGenerate: (payload: {
    month?: string;
    person?: string;
    run_sync?: boolean;
    provider?: "codex" | "gemini" | "google_api";
    model?: string;
    async?: boolean;
  }) =>
    requestApi("/api/v1/ai/monthly-review/generate", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  aiMonthlyReviewTaskStatus: (taskId: string) =>
    requestApi(`/api/v1/ai/monthly-review/task/${encodeURIComponent(taskId)}`),
  aiMonthlyReviewSaveChecklist: (reportId: string, checkedIds: string[]) =>
    requestApi(`/api/v1/ai/monthly-review/report/${encodeURIComponent(reportId)}/checklist`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ checked_ids: checkedIds }),
    }),
  aiMonthlyReviewFollowup: (
    reportId: string,
    question: string,
    model?: string,
    provider: "codex" | "gemini" | "google_api" = "gemini"
  ) =>
    requestApi(`/api/v1/ai/monthly-review/report/${encodeURIComponent(reportId)}/followup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ question, provider, ...(model ? { model } : {}) }),
    }),
  aiReportEmailGetConfig: () => requestApi("/api/v1/ai/report-email/config"),
  aiReportEmailSaveConfig: (payload: Record<string, any>) =>
    requestApi("/api/v1/ai/report-email/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload),
    }),
  aiReportEmailTest: (payload?: Record<string, any>) =>
    requestApi("/api/v1/ai/report-email/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(payload || {}),
    }),
  aiAfterHoursSendEmail: (reportId: string, recipients?: string[]) =>
    requestApi(`/api/v1/ai/after-hours/report/${encodeURIComponent(reportId)}/send-email`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(recipients ? { recipients } : {}),
    }),
  aiMonthlyReviewSendEmail: (reportId: string, recipients?: string[]) =>
    requestApi(`/api/v1/ai/monthly-review/report/${encodeURIComponent(reportId)}/send-email`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(recipients ? { recipients } : {}),
    }),

  // Unified Holdings Management
  holdingsDashboard: (person_id?: number | null, broker?: string, ticker?: string) => {
    const params = new URLSearchParams();
    if (person_id != null) params.set("person_id", String(person_id));
    if (broker) params.set("broker", broker);
    if (ticker) params.set("ticker", ticker);
    const q = params.size ? `?${params}` : "";
    return requestApi(`/api/v1/holdings/dashboard${q}`);
  },
  holdingsDetail: (params: {
    dimension?: string;
    closed_mode?: "person" | "account";
    person_id?: number | null;
    broker?: string;
    ticker?: string;
    asset_broker?: string;
    asset_ticker?: string;
    status?: string;
    search?: string;
    stock_type?: string;
    industry?: string;
    currency?: string;
    pnl_filter?: string;
    close_date?: string;
    pnl_status?: string;
    trend_window?: string;
    include_closed_dashboard?: number | string;
    page?: number;
    page_size?: number;
  }) => {
    const query = new URLSearchParams();
    Object.entries(params).forEach(([k, v]) => {
      if (v != null && v !== "") query.set(k, String(v));
    });
    return requestApi(`/api/v1/holdings/detail?${query.toString()}`);
  },
  stockDrawer: (ticker: string, person_id?: number | null, broker?: string, accountId?: number, instrumentId?: number, assetBroker?: string) => {
    const query = new URLSearchParams({ ticker });
    if (person_id != null) query.set("person_id", String(person_id));
    if (broker) query.set("broker", broker);
    if (accountId != null) query.set("account_id", String(accountId));
    if (instrumentId != null) query.set("instrument_id", String(instrumentId));
    if (assetBroker) query.set("asset_broker", assetBroker);
    return requestApi(`/api/v1/holdings/stock_drawer?${query.toString()}`);
  },

  // System Diagnostics
  systemDbCheck: () => requestApi("/api/v1/system/database"),
  systemProgress: () => requestApi("/api/v1/system/progress"),
  systemMetrics: () => requestApi("/api/v1/system/metrics"),
  systemReconcile: () => requestApi("/api/v1/system/reconcile", { method: "POST" }),

  // Auth
  login: (username: string, password: string) =>
    requestApi("/api/auth/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    }),
  logout: () => requestApi("/api/auth/logout", { method: "POST" }),
  getUsers: () => requestApi("/api/auth/users"),
  createUser: (data: any) =>
    requestApi("/api/auth/users/create", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    }),
  updatePassword: (data: any) =>
    requestApi("/api/auth/users/password", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(data),
    }),
  barkConfig: () => requestApi("/api/bark/config"),
  saveBarkConfig: (url: string) =>
    requestApi("/api/bark/config", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    }),
  testBark: (url?: string) =>
    requestApi("/api/bark/test", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ url }),
    }),
};
