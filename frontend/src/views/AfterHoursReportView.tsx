import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Calendar,
  Check,
  Copy,
  FileText,
  Mail,
  RefreshCw,
  Send,
  Sparkles,
  Trash2,
  User,
} from "lucide-react";
import { api } from "../api/client";
import { MarkdownBlock } from "./AiViews";
import { MonthlyReviewPanel } from "./MonthlyReviewPanel";
import { ReportEmailModal } from "./ReportEmailModal";

interface ReportSummary {
  id: string;
  trade_date: string;
  person_key: string;
  person_id?: number | null;
  person_name: string;
  generated_at: string;
  trigger: string;
  provider: string;
  model: string;
  sync_status?: { ran?: boolean; ok?: boolean; message?: string; finished_at?: string };
  day_pnl?: number | null;
  day_pnl_pct?: number | null;
  leverage_pct?: number | null;
  total_market_value?: number | null;
  trade_count: number;
  holding_count: number;
  regime?: { label?: string; tone?: string };
  tldr?: string;
}

interface PersonOption {
  key: string;
  label: string;
  id?: number | null;
}

interface AgyModelOption {
  id: string;
  label: string;
}

const DEFAULT_AFTER_HOURS_MODEL = "gemini-4-neon-high";

const DEFAULT_MODELS: AgyModelOption[] = [
  { id: "gemini-4-neon-high", label: "Gemini 4 Neon (High)" },
  { id: "gemini-4-neon-medium", label: "Gemini 4 Neon (Medium)" },
  { id: "gemini-4-hydrogen-high", label: "Gemini 4 Hydrogen (High)" },
  { id: "gemini-4-hydrogen-medium", label: "Gemini 4 Hydrogen (Medium)" },
  { id: "gemini-3.8-flash-medium", label: "Gemini 3.8 Flash (Medium)" },
];

const WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

function getWeekday(dateStr?: string): string {
  if (!dateStr) return "";
  const d = new Date(`${dateStr}T12:00:00`);
  return Number.isNaN(d.getTime()) ? "" : WEEKDAYS[d.getDay()];
}

function fmtMoney(v: number | null | undefined, signed = false): string {
  if (v == null || Number.isNaN(v)) return "—";
  const prefix = signed ? (v > 0 ? "+$" : v < 0 ? "-$" : "$") : v < 0 ? "-$" : "$";
  return `${prefix}${Math.abs(v).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  })}`;
}

function fmtPct(v: number | null | undefined, alreadyPercent = false): string {
  if (v == null || Number.isNaN(v)) return "—";
  const pct = alreadyPercent ? v : v * 100;
  return `${pct > 0 ? "+" : ""}${pct.toFixed(2)}%`;
}

function toneColor(v: number | null | undefined): string {
  if (v == null || Number.isNaN(v) || v === 0) return "var(--text-muted)";
  return v > 0 ? "var(--profit-color)" : "var(--loss-color)";
}

function regimeStyle(tone?: string): { bg: string; fg: string } {
  if (tone === "success") return { bg: "rgba(22, 163, 74, 0.14)", fg: "#16A34A" };
  if (tone === "error") return { bg: "rgba(220, 38, 38, 0.14)", fg: "#DC2626" };
  return { bg: "rgba(217, 119, 6, 0.15)", fg: "#D97706" };
}

function sentimentStyle(s?: string): { bg: string; fg: string } {
  if (s === "利好") return { bg: "rgba(22, 163, 74, 0.14)", fg: "#16A34A" };
  if (s === "利空") return { bg: "rgba(220, 38, 38, 0.14)", fg: "#DC2626" };
  return { bg: "var(--hover-bg)", fg: "var(--text-muted)" };
}

function normTradeSide(side?: string): string {
  const s = String(side || "").trim().toUpperCase();
  if (s === "BUY" || s === "买入") return "BUY";
  if (s === "SELL" || s === "卖出") return "SELL";
  return s;
}

function matchTradeReview(reviews: any[], symbol: string, normSide: string) {
  const symUp = String(symbol || "").trim().toUpperCase();
  const exact = reviews.find(
    (r) => String(r?.symbol || "").trim().toUpperCase() === symUp && normTradeSide(r?.side) === normSide
  );
  if (exact) return exact;
  return reviews.find(
    (r) => String(r?.symbol || "").trim().toUpperCase() === symUp && !normTradeSide(r?.side)
  );
}

function formatPrevReviewHeader(prevRev: any, expanded: boolean): string {
  const pDate = String(prevRev?.prev_date || "").trim();
  const shortDate = pDate.length >= 10 ? pDate.slice(5, 10) : pDate;
  const items: any[] = Array.isArray(prevRev?.items) ? prevRev.items : [];
  const cntTrig = items.filter((it) => it?.status === "已触发").length;
  const cntExec = items.filter((it) => it?.status === "已执行").length;
  const cntUnexec = items.filter((it) => it?.status === "未执行").length;
  const cntUntrig = items.filter((it) => it?.status === "未触发").length;
  const parts: string[] = [];
  if (cntTrig) parts.push(`${cntTrig} 触发`);
  if (cntExec) parts.push(`${cntExec} 已执行`);
  if (cntUnexec) parts.push(`${cntUnexec} 未执行`);
  if (cntUntrig) parts.push(`${cntUntrig} 未触发`);
  const arrow = expanded ? "▾" : "▸";
  const datePart = shortDate ? ` (${shortDate})` : "";
  const statPart = parts.length > 0 ? ` · ${parts.join(" / ")}` : "";
  return `${arrow} 昨日计划复盘${datePart}${statPart}`;
}

interface AfterHoursReportViewProps {
  personId?: number | null;
  onPersonChange?: (pid: number | null) => void;
}

/** 美股盘后复盘日报 2.0 页面 */
export const AfterHoursReportView: React.FC<AfterHoursReportViewProps> = ({
  personId,
  onPersonChange,
}) => {
  const [reviewMode, setReviewMode] = useState<"daily" | "monthly">("daily");
  const [reports, setReports] = useState<ReportSummary[]>([]);
  const [personOptions, setPersonOptions] = useState<PersonOption[]>([
    { key: "个人", label: "个人" },
    { key: "ALL", label: "全部人员" },
  ]);
  const [isIsolated, setIsIsolated] = useState(false);
  const [canSync, setCanSync] = useState(false);
  const [marketSession, setMarketSession] = useState<any>(null);

  const [filterPerson, setFilterPerson] = useState<string>("");
  const [genPerson, setGenPerson] = useState<string>("个人");
  const [genDate, setGenDate] = useState<string>("");
  const [models, setModels] = useState<AgyModelOption[]>(DEFAULT_MODELS);
  const [selectedModel, setSelectedModel] = useState<string>(DEFAULT_AFTER_HOURS_MODEL);

  const [selectedId, setSelectedId] = useState<string>("");
  const [detail, setDetail] = useState<any>(null);
  const [loadingList, setLoadingList] = useState(false);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [errorMsg, setErrorMsg] = useState("");
  const [copied, setCopied] = useState(false);
  const [emailModalOpen, setEmailModalOpen] = useState(false);
  const [sendingEmail, setSendingEmail] = useState(false);
  const [emailNotice, setEmailNotice] = useState("");
  const [deleting, setDeleting] = useState(false);

  // 2.0 交互状态
  const [activeTab, setActiveTab] = useState<"overview" | "trades" | "news" | "markdown">("overview");
  const [moverFilter, setMoverFilter] = useState<"all" | "up" | "down" | "after" | "news">("all");
  const [moverSort, setMoverSort] = useState<"day_pnl" | "weight" | "change">("day_pnl");
  const [expandedSyms, setExpandedSyms] = useState<string[]>([]);
  const [prevReviewExpanded, setPrevReviewExpanded] = useState<boolean>(false);
  const [manageMode, setManageMode] = useState<boolean>(false);
  const [selectedReportIds, setSelectedReportIds] = useState<string[]>([]);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const [followupInput, setFollowupInput] = useState("");
  const [followupLoading, setFollowupLoading] = useState(false);

  const loadList = (personFilter = filterPerson, preferId?: string) => {
    setLoadingList(true);
    api
      .aiAfterHoursReports(personFilter || undefined)
      .then((res) => {
        if (res.status === "ok") {
          const opts: PersonOption[] = res.person_options || [];
          if (opts.length > 0) {
            setPersonOptions(opts);
            if (!opts.some((o) => o.key === genPerson)) {
              setGenPerson(opts[0].key);
            }
          }
          setIsIsolated(Boolean(res.is_isolated));
          setCanSync(Boolean(res.can_sync));
          if (res.market_session) {
            setMarketSession(res.market_session);
          }
          if (!genDate && res.default_trade_date) {
            setGenDate(res.default_trade_date);
          }
          const list: ReportSummary[] = res.reports || [];
          setReports(list);
          const targetId =
            preferId && list.some((r) => r.id === preferId)
              ? preferId
              : selectedId && list.some((r) => r.id === selectedId)
                ? selectedId
                : list[0]?.id || "";
          setSelectedId(targetId);
          if (!targetId) {
            setDetail(null);
          }
        }
      })
      .catch((err) => setErrorMsg(err.message || "加载日报列表失败"))
      .finally(() => setLoadingList(false));
  };

  useEffect(() => {
    if (isIsolated || personId === undefined || personOptions.length === 0) return;
    const matched =
      personId == null
        ? personOptions.find((o) => o.key === "ALL")
        : personOptions.find((o) => o.id === personId);
    if (matched && matched.key !== genPerson) {
      setGenPerson(matched.key);
      const hit = reports.find((r) => r.person_key === matched.key);
      if (hit?.id && hit.id !== selectedId) {
        setSelectedId(hit.id);
      }
    }
  }, [personId, personOptions, isIsolated]);

  useEffect(() => {
    loadList("");
    api
      .aiAgyModels(false)
      .then((res) => {
        if (res.status === "ok" && Array.isArray(res.models) && res.models.length > 0) {
          setModels(res.models);
          const hasDefault = res.models.some((m: AgyModelOption) => m.id === DEFAULT_AFTER_HOURS_MODEL);
          if (hasDefault) {
            setSelectedModel(DEFAULT_AFTER_HOURS_MODEL);
          } else if (res.current_model) {
            setSelectedModel(res.current_model);
          }
        }
      })
      .catch(() => {});
  }, []);

  const defaultExpandedForHoldings = (list: any[]): string[] => {
    const ranked = [...(list || [])]
      .filter((h) => h?.symbol)
      .sort((a, b) => Number(b.weight_pct || 0) - Number(a.weight_pct || 0));
    let core = ranked.filter((h) => Number(h.weight_pct || 0) >= 0.05);
    if (core.length < 3) core = ranked.slice(0, 3);
    else if (core.length > 5) core = core.slice(0, 5);
    return core.map((h) => String(h.symbol));
  };

  useEffect(() => {
    setPrevReviewExpanded(false);
    if (!selectedId) {
      setDetail(null);
      setExpandedSyms([]);
      return;
    }
    setLoadingDetail(true);
    api
      .aiAfterHoursDetail(selectedId)
      .then((res) => {
        if (res.status === "ok" && res.report) {
          setDetail(res.report);
          setCheckedIds(Array.isArray(res.report.checked_ids) ? res.report.checked_ids : []);
          const hs = res.report?.snapshot?.holdings || [];
          setExpandedSyms(defaultExpandedForHoldings(hs));
        }
      })
      .catch((err) => setErrorMsg(err.message || "加载日报详情失败"))
      .finally(() => setLoadingDetail(false));
  }, [selectedId]);

  const pollTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      if (pollTimerRef.current !== null) {
        window.clearTimeout(pollTimerRef.current);
        pollTimerRef.current = null;
      }
    };
  }, []);

  useEffect(() => {
    if (!generating) {
      setElapsedSec(0);
      return;
    }
    const timer = window.setInterval(() => setElapsedSec((s) => s + 1), 1000);
    return () => window.clearInterval(timer);
  }, [generating]);

  const applyGeneratedReport = (report: any) => {
    setPrevReviewExpanded(false);
    setDetail(report);
    setCheckedIds(Array.isArray(report.checked_ids) ? report.checked_ids : []);
    setExpandedSyms(defaultExpandedForHoldings(report?.snapshot?.holdings || []));
    setSelectedId(report.id);
    loadList(filterPerson, report.id);
  };

  const pollTaskUntilDone = (taskId: string, consecutiveFailures = 0) => {
    pollTimerRef.current = window.setTimeout(async () => {
      try {
        const st = await api.aiAfterHoursTaskStatus(taskId);
        const task = st?.task;
        if (!task) {
          setErrorMsg("任务状态响应为空");
          setGenerating(false);
          return;
        }
        if (task.status === "done" && task.report) {
          applyGeneratedReport(task.report);
          setGenerating(false);
          return;
        }
        if (task.status === "error") {
          setErrorMsg(task.error || "生成日报失败");
          setGenerating(false);
          return;
        }
        pollTaskUntilDone(taskId, 0);
      } catch (err: any) {
        if (consecutiveFailures + 1 >= 5) {
          setErrorMsg(err?.message || "轮询生成结果超时，请点击右上角刷新查看");
          setGenerating(false);
          return;
        }
        pollTaskUntilDone(taskId, consecutiveFailures + 1);
      }
    }, 3000);
  };

  const handleGenerate = async () => {
    if (generating) return;
    if (pollTimerRef.current !== null) {
      window.clearTimeout(pollTimerRef.current);
      pollTimerRef.current = null;
    }
    setErrorMsg("");
    setGenerating(true);
    try {
      const res = await api.aiAfterHoursGenerate({
        trade_date: genDate || undefined,
        person: genPerson || "个人",
        run_sync: canSync,
        provider: "gemini",
        model: selectedModel,
        async: true,
      });
      if (res.status === "accepted" && res.task_id) {
        pollTaskUntilDone(res.task_id, 0);
        return;
      }
      if (res.status === "ok" && res.report) {
        applyGeneratedReport(res.report);
        setGenerating(false);
      } else {
        setErrorMsg(res.message || "生成日报失败");
        setGenerating(false);
      }
    } catch (err: any) {
      setErrorMsg(err.message || "生成日报请求异常");
      setGenerating(false);
    }
  };

  const handleCopy = () => {
    if (!detail?.markdown) return;
    navigator.clipboard?.writeText(detail.markdown).then(() => {
      setCopied(true);
      window.setTimeout(() => setCopied(false), 1500);
    });
  };

  const handleSendEmail = async () => {
    if (!detail?.id || sendingEmail) return;
    setSendingEmail(true);
    setErrorMsg("");
    setEmailNotice("");
    try {
      const res: any = await api.aiAfterHoursSendEmail(detail.id);
      if (res?.email_status) {
        setDetail((prev: any) => (prev ? { ...prev, email_status: res.email_status } : prev));
        setEmailNotice(res.email_status.message || "邮件已发送");
      }
    } catch (err: any) {
      setErrorMsg(err?.message || "发送邮件失败");
    } finally {
      setSendingEmail(false);
    }
  };

  const handleDeleteById = async (rid: string, label?: string) => {
    if (!rid || deleting) return;
    const ok = window.confirm(
      `确认删除「${label || rid}」的盘后复盘日报存档吗？此操作不可撤销。`
    );
    if (!ok) return;
    setDeleting(true);
    setErrorMsg("");
    try {
      await api.aiAfterHoursDelete(rid);
      setSelectedReportIds((prev) => prev.filter((x) => x !== rid));
      if (detail?.id === rid || selectedId === rid) {
        setDetail(null);
        setSelectedId("");
      }
      await loadList(filterPerson, detail?.id && detail.id !== rid ? detail.id : undefined);
    } catch (err: any) {
      setErrorMsg(err.message || "删除日报失败");
    } finally {
      setDeleting(false);
    }
  };

  const handleBatchDeleteSelected = async () => {
    if (selectedReportIds.length === 0 || deleting) return;
    const ok = window.confirm(
      `确认批量删除选中的 ${selectedReportIds.length} 份盘后复盘日报存档吗？此操作不可撤销。`
    );
    if (!ok) return;
    setDeleting(true);
    setErrorMsg("");
    try {
      for (const rid of selectedReportIds) {
        await api.aiAfterHoursDelete(rid);
      }
      if (detail?.id && selectedReportIds.includes(detail.id)) {
        setDetail(null);
        setSelectedId("");
      }
      setSelectedReportIds([]);
      setManageMode(false);
      await loadList(filterPerson);
    } catch (err: any) {
      setErrorMsg(err.message || "批量删除日报失败");
    } finally {
      setDeleting(false);
    }
  };

  const handleDeleteReport = async () => {
    if (!detail?.id || deleting) return;
    await handleDeleteById(detail.id, `${detail.trade_date} · ${detail.person_name}`);
  };

  const handleToggleChecklist = (cid: string) => {
    if (!detail?.id) return;
    const next = checkedIds.includes(cid)
      ? checkedIds.filter((x) => x !== cid)
      : [...checkedIds, cid];
    setCheckedIds(next);
    api.aiAfterHoursSaveChecklist(detail.id, next).catch(() => {});
  };

  const handleSendFollowup = async (customQ?: string) => {
    const q = (customQ ?? followupInput).trim();
    if (!q || !detail?.id || followupLoading) return;
    if (customQ === undefined) setFollowupInput("");
    setFollowupLoading(true);
    setErrorMsg("");
    try {
      const res = await api.aiAfterHoursFollowup(detail.id, q, selectedModel, "gemini");
      if (res.status === "ok") {
        setDetail((prev: any) =>
          prev ? { ...prev, followups_history: res.followups_history || [] } : prev
        );
      } else {
        setErrorMsg(res.message || "追问请求未成功");
      }
    } catch (err: any) {
      setErrorMsg(err.message || "追问请求异常");
    } finally {
      setFollowupLoading(false);
    }
  };

  const snap = detail?.snapshot || {};
  const summary = snap?.summary || {};
  const trendStats = summary?.trend || null;
  const benchmarks = snap?.market_benchmarks || {};
  const exposureBreakdown = snap?.exposure_breakdown || {};
  const upcomingEvents = snap?.upcoming_events || {};
  const triggeredAlerts: any[] = Array.isArray(snap?.triggered_alerts) ? snap.triggered_alerts : [];
  const structured = detail?.structured || {};
  const prevChecklistReview = structured?.prev_checklist_review || null;
  const holdings: any[] = snap?.holdings || [];
  const trades: any[] = snap?.trades || [];
  const newsMap: Record<string, any[]> = snap?.news || {};
  const moverReasons: Record<string, string> = structured?.mover_reasons || {};
  const newsSentiments: Record<string, string> = structured?.news_sentiments || {};
  const newsDigest: any[] = structured?.news_digest || [];
  const newsZhMap: Record<string, any> = structured?.news_zh_map || {};
  const risks: any[] = structured?.risks || [];
  const checklist: any[] = structured?.checklist || [];
  const followups: string[] = structured?.followups || [];
  const followupsHistory: any[] = detail?.followups_history || [];

  const getNewsForHolding = (h: any) => {
    const syms = new Set<string>([String(h.symbol || "").toUpperCase()]);
    if (h.underlying) syms.add(String(h.underlying).toUpperCase());

    if (newsDigest.length > 0) {
      const matched = newsDigest.filter((d) => syms.has(String(d.symbol || "").toUpperCase()));
      if (matched.length > 0) {
        return matched.map((d) => ({
          title: d.original_title || d.zh_title,
          zh_title: d.zh_title || d.original_title,
          summary: d.summary || "",
          sentiment: d.sentiment || newsSentiments[d.original_title] || "中性",
          publisher: d.publisher || "",
          published_bj: d.published_bj || "",
          url: d.url || d.link || "",
        }));
      }
    }

    const own = newsMap[h.symbol] || [];
    const under = h.underlying ? newsMap[h.underlying] || [] : [];
    const merged = [...own, ...under];
    const seen = new Set<string>();
    return merged
      .filter((n) => {
        const k = String(n.title || "");
        if (!k || seen.has(k)) return false;
        seen.add(k);
        return true;
      })
      .map((n) => {
        const zh = newsZhMap[n.title];
        return {
          ...n,
          zh_title: zh?.zh_title || n.title,
          summary: zh?.summary || "",
          sentiment: zh?.sentiment || newsSentiments[n.title] || "中性",
          url: n.link || n.url || "",
        };
      });
  };

  const filteredHoldings = useMemo(() => {
    const base = holdings.filter((h) => {
      if (moverFilter === "up") return (h.regular_change_pct || 0) > 0;
      if (moverFilter === "down") return (h.regular_change_pct || 0) < 0;
      if (moverFilter === "after") {
        return h.after_hours_change_pct != null && Math.abs(h.after_hours_change_pct) >= 0.005;
      }
      if (moverFilter === "news") return getNewsForHolding(h).length > 0;
      return true;
    });
    return [...base].sort((a, b) => {
      if (moverSort === "weight") return Number(b.weight_pct || 0) - Number(a.weight_pct || 0);
      if (moverSort === "change") {
        return Math.abs(Number(b.regular_change_pct || 0)) - Math.abs(Number(a.regular_change_pct || 0));
      }
      return Math.abs(Number(b.day_pnl || 0)) - Math.abs(Number(a.day_pnl || 0));
    });
  }, [holdings, moverFilter, moverSort, newsMap, newsDigest]);

  const allNewsFeed = useMemo(() => {
    if (newsDigest.length > 0) {
      return newsDigest.map((d) => ({
        symbol: d.symbol || "组合",
        title: d.original_title || d.zh_title,
        zh_title: d.zh_title || d.original_title,
        summary: d.summary || "",
        sentiment: d.sentiment || newsSentiments[d.original_title] || "中性",
        publisher: d.publisher || "",
        published_bj: d.published_bj || "",
        url: d.url || d.link || "",
      }));
    }
    const out: any[] = [];
    Object.entries(newsMap).forEach(([sym, items]) => {
      (items || []).forEach((it: any) => {
        const zh = newsZhMap[it.title];
        out.push({
          ...it,
          symbol: sym,
          zh_title: zh?.zh_title || it.title,
          summary: zh?.summary || "",
          sentiment: zh?.sentiment || newsSentiments[it.title] || "中性",
          url: it.link || it.url || "",
        });
      });
    });
    return out;
  }, [newsMap, newsSentiments, newsDigest, newsZhMap]);

  const levPctNum = summary.leverage_pct != null ? Number(summary.leverage_pct) * 100 : 0;
  const regStyle = regimeStyle(structured?.regime?.tone);
  const doneChecklistCount = checklist.filter((c) => checkedIds.includes(c.id)).length;

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", gap: "10px", minHeight: 0 }}>
      {/* 顶部「日度复盘 | 月度复盘」分段切换栏 */}
      <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "8px" }}>
        <div
          style={{
            display: "inline-flex",
            padding: "3px",
            borderRadius: "8px",
            border: "1px solid var(--border-color)",
            background: "var(--bg-app)",
            gap: "3px",
          }}
        >
          {[
            { id: "daily", label: "日度复盘（盘后日报）" },
            { id: "monthly", label: "月度复盘（月报）" },
          ].map((m) => {
            const active = reviewMode === m.id;
            return (
              <button
                key={m.id}
                onClick={() => setReviewMode(m.id as "daily" | "monthly")}
                style={{
                  fontSize: "12px",
                  fontWeight: 600,
                  padding: "4px 14px",
                  borderRadius: "6px",
                  border: "none",
                  background: active ? "var(--bg-card)" : "transparent",
                  color: active ? "#2563EB" : "var(--text-muted)",
                  boxShadow: active ? "0 1px 2px rgba(15,23,42,0.08)" : "none",
                  cursor: "pointer",
                }}
              >
                {m.label}
              </button>
            );
          })}
        </div>
        {canSync && (
          <button
            className="btn"
            onClick={() => setEmailModalOpen(true)}
            style={{
              marginLeft: "auto",
              fontSize: "12px",
              padding: "4px 11px",
              display: "inline-flex",
              alignItems: "center",
              gap: "5px",
            }}
            title="配置每日盘后/月末复盘报告自动发送邮箱"
          >
            <Mail size={13} />
            邮件推送设置
          </button>
        )}
      </div>

      {reviewMode === "monthly" ? (
        <div style={{ flex: 1, minHeight: 0, display: "flex", flexDirection: "column" }}>
          <MonthlyReviewPanel personId={personId} onPersonChange={onPersonChange} />
        </div>
      ) : (
        <div style={{ display: "flex", flexDirection: "column", flex: 1, gap: "12px", minHeight: 0 }}>
      {/* 顶部全局操作栏 */}
      <div
        className="card-panel"
        style={{
          padding: "10px 16px",
          display: "flex",
          flexWrap: "wrap",
          alignItems: "center",
          justifyContent: "space-between",
          gap: "10px",
        }}
      >
        <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "10px" }}>
          <label style={{ display: "inline-flex", alignItems: "center", gap: "6px", fontSize: "12px", color: "var(--text-muted)" }}>
            <Calendar size={14} />
            <span>交易日</span>
            <input
              type="date"
              className="input-control"
              value={genDate}
              onChange={(e) => setGenDate(e.target.value)}
              disabled={generating}
              style={{ fontSize: "12px", padding: "4px 8px" }}
            />
          </label>

          <label style={{ display: "inline-flex", alignItems: "center", gap: "6px", fontSize: "12px", color: "var(--text-muted)" }}>
            <User size={14} />
            <span>范围</span>
            <select
              className="input-control"
              value={genPerson}
              onChange={(e) => {
                const nextKey = e.target.value;
                setGenPerson(nextKey);
                if (!isIsolated && onPersonChange) {
                  const opt = personOptions.find((o) => o.key === nextKey);
                  onPersonChange(nextKey === "ALL" ? null : opt?.id ?? null);
                }
              }}
              disabled={generating || isIsolated}
              style={{ fontSize: "12px", padding: "4px 8px", minWidth: "108px" }}
            >
              {personOptions.map((opt) => (
                <option key={opt.key} value={opt.key}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>

          <label style={{ display: "inline-flex", alignItems: "center", gap: "6px", fontSize: "12px", color: "var(--text-muted)" }}>
            <span>模型</span>
            <select
              className="input-control"
              value={selectedModel}
              onChange={(e) => setSelectedModel(e.target.value)}
              disabled={generating}
              style={{ fontSize: "12px", padding: "4px 8px", minWidth: "185px" }}
            >
              {models.map((m) => (
                <option key={m.id} value={m.id}>
                  {m.label}
                </option>
              ))}
            </select>
          </label>
        </div>

        <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
          <button
            className="btn"
            onClick={() => loadList(filterPerson)}
            disabled={loadingList || generating}
            style={{ fontSize: "12px", padding: "5px 10px", display: "inline-flex", alignItems: "center", gap: "4px" }}
          >
            <RefreshCw size={13} />
            刷新
          </button>
          <button
            className="btn btn-primary"
            onClick={handleGenerate}
            disabled={generating}
            style={{ fontSize: "12.5px", padding: "6px 14px", display: "inline-flex", alignItems: "center", gap: "6px", fontWeight: 600 }}
          >
            <Sparkles size={14} />
            {generating ? `正在同步并生成 (${elapsedSec}s)...` : "生成 / 重算日报"}
          </button>
        </div>
      </div>

      {marketSession && (!marketSession.is_trading_day || marketSession.is_early_close) && (
        <div
          style={{
            padding: "7px 12px",
            borderRadius: "8px",
            background: !marketSession.is_trading_day ? "rgba(217,119,6,0.12)" : "rgba(37,99,235,0.1)",
            color: !marketSession.is_trading_day ? "#B45309" : "#1D4ED8",
            fontSize: "12px",
            fontWeight: 500,
          }}
        >
          {!marketSession.is_trading_day ? "🗓️ " : "⏱️ "}
          {marketSession.hint || (marketSession.is_early_close ? "今日美股半日市（13:00 ET 收盘 / 17:00 ET 盘后结束）" : "今日美股休市")}
        </div>
      )}

      {errorMsg && (
        <div style={{ padding: "8px 12px", borderRadius: "8px", background: "#FEE2E2", color: "#991B1B", fontSize: "12.5px" }}>
          ⚠️ {errorMsg}
        </div>
      )}

      {/* 主体左右布局 */}
      <div style={{ flex: 1, display: "flex", gap: "12px", minHeight: 0 }}>
        {/* 左侧历史复盘时间轴 */}
        <div
          className="card-panel"
          style={{
            width: "268px",
            minWidth: "235px",
            padding: "12px",
            display: "flex",
            flexDirection: "column",
            gap: "10px",
            minHeight: 0,
          }}
        >
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "6px" }}>
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <span style={{ fontSize: "12.5px", fontWeight: 700, color: "var(--text-heading)" }}>
                历史复盘存档
              </span>
              <span className="font-mono" style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                {reports.length} 份
              </span>
            </div>
            <div style={{ display: "flex", alignItems: "center", gap: "4px" }}>
              <button
                type="button"
                title="刷新历史复盘存档列表"
                onClick={() => loadList(filterPerson)}
                style={{
                  padding: "3px 6px",
                  borderRadius: "6px",
                  border: "1px solid var(--border-color)",
                  background: "var(--bg-app)",
                  color: "var(--text-muted)",
                  cursor: "pointer",
                  display: "inline-flex",
                  alignItems: "center",
                }}
              >
                <RefreshCw size={12} />
              </button>
              <button
                type="button"
                disabled={reports.length === 0}
                onClick={() => {
                  setManageMode((v) => {
                    const next = !v;
                    if (!next) setSelectedReportIds([]);
                    return next;
                  });
                }}
                style={{
                  fontSize: "11px",
                  padding: "2px 7px",
                  borderRadius: "6px",
                  border: manageMode ? "1px solid var(--brand)" : "1px solid var(--border-color)",
                  background: manageMode ? "var(--brand-selected)" : "var(--bg-app)",
                  color: manageMode ? "var(--brand)" : "var(--text-muted)",
                  fontWeight: manageMode ? 600 : 500,
                  cursor: reports.length === 0 ? "not-allowed" : "pointer",
                }}
              >
                {manageMode ? "完成" : "管理"}
              </button>
            </div>
          </div>

          {!isIsolated && (
            <div style={{ display: "flex", flexWrap: "wrap", gap: "5px" }}>
              {[{ key: "", label: "全部" }, ...personOptions.slice(0, 4)].map((opt) => {
                const active = filterPerson === opt.key;
                return (
                  <button
                    key={opt.key || "ALL_FILTER"}
                    type="button"
                    onClick={() => {
                      setFilterPerson(opt.key);
                      loadList(opt.key);
                    }}
                    style={{
                      fontSize: "11.5px",
                      padding: "3px 9px",
                      borderRadius: "999px",
                      border: active ? "1px solid var(--brand)" : "1px solid var(--border-color)",
                      background: active ? "var(--brand-selected)" : "var(--bg-app)",
                      color: active ? "var(--brand)" : "var(--text-muted)",
                      fontWeight: active ? 600 : 500,
                      cursor: "pointer",
                    }}
                  >
                    {opt.label}
                  </button>
                );
              })}
            </div>
          )}

          <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: "8px" }}>
            {loadingList ? (
              <div style={{ fontSize: "12px", color: "var(--text-muted)", textAlign: "center", padding: "18px" }}>
                加载中...
              </div>
            ) : reports.length === 0 ? (
              <div style={{ fontSize: "12px", color: "var(--text-muted)", textAlign: "center", padding: "20px 8px", lineHeight: 1.6 }}>
                暂无历史盘后日报。点击右上角「生成 / 重算日报」即可生成。
              </div>
            ) : (
              reports.map((rep) => {
                const active = rep.id === selectedId;
                const pnl = rep.day_pnl;
                const pct = rep.day_pnl_pct;
                const barWidth = pct != null ? Math.min(100, Math.max(12, Math.abs(pct * 100) * 14)) : 0;
                const barCol = pnl == null ? "var(--border-color)" : pnl >= 0 ? "#16A34A" : "#DC2626";
                const isChecked = selectedReportIds.includes(rep.id);
                return (
                  <div
                    key={rep.id}
                    role="button"
                    tabIndex={0}
                    onClick={() => {
                      if (manageMode) {
                        setSelectedReportIds((prev) =>
                          prev.includes(rep.id) ? prev.filter((x) => x !== rep.id) : [...prev, rep.id]
                        );
                      } else {
                        setSelectedId(rep.id);
                      }
                    }}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" || e.key === " ") {
                        e.preventDefault();
                        setSelectedId(rep.id);
                      }
                    }}
                    style={{
                      textAlign: "left",
                      padding: "10px",
                      borderRadius: "10px",
                      border: active ? "1px solid var(--brand)" : "1px solid var(--border-color)",
                      background: active ? "var(--brand-selected)" : "var(--bg-app)",
                      cursor: "pointer",
                      display: "flex",
                      alignItems: "flex-start",
                      gap: "8px",
                    }}
                  >
                    {manageMode && (
                      <input
                        type="checkbox"
                        checked={isChecked}
                        onClick={(e) => e.stopPropagation()}
                        onChange={(e) => {
                          const checked = e.target.checked;
                          setSelectedReportIds((prev) =>
                            checked ? [...new Set([...prev, rep.id])] : prev.filter((x) => x !== rep.id)
                          );
                        }}
                        style={{ marginTop: "3px", cursor: "pointer" }}
                      />
                    )}
                    <div style={{ flex: 1, minWidth: 0, display: "flex", flexDirection: "column", gap: "5px" }}>
                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px" }}>
                        <div style={{ display: "flex", alignItems: "center", gap: "5px" }}>
                          <span className="font-mono" style={{ fontWeight: 700, fontSize: "12.5px", color: "var(--text-heading)" }}>
                            {rep.trade_date}
                          </span>
                          <span style={{ fontSize: "11px", color: "var(--text-muted)" }}>{getWeekday(rep.trade_date)}</span>
                        </div>
                        <div style={{ display: "flex", alignItems: "center", gap: "4px" }}>
                          <span
                            style={{
                              fontSize: "10.5px",
                              padding: "1px 6px",
                              borderRadius: "6px",
                              background: "var(--bg-panel)",
                              border: "1px solid var(--border-color)",
                              color: "var(--text-main)",
                              fontWeight: 600,
                            }}
                          >
                            {rep.person_name}
                          </span>
                          {!manageMode && (
                            <button
                              type="button"
                              title={`删除存档 ${rep.id}`}
                              disabled={deleting}
                              onClick={(e) => {
                                e.stopPropagation();
                                handleDeleteById(rep.id, `${rep.trade_date} · ${rep.person_name}`);
                              }}
                              style={{
                                border: "none",
                                background: "transparent",
                                color: "var(--text-muted)",
                                padding: "2px 4px",
                                borderRadius: "4px",
                                cursor: deleting ? "not-allowed" : "pointer",
                                display: "inline-flex",
                                alignItems: "center",
                              }}
                            >
                              <Trash2 size={12} />
                            </button>
                          )}
                        </div>
                      </div>

                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "baseline" }}>
                        <span className="font-mono" style={{ fontSize: "14px", fontWeight: 700, color: toneColor(pnl) }}>
                          {fmtMoney(pnl, true)}
                        </span>
                        <span className="font-mono" style={{ fontSize: "11.5px", fontWeight: 600, color: toneColor(pct) }}>
                          {fmtPct(pct)}
                        </span>
                      </div>

                      {pct != null && (
                        <div style={{ height: "4px", width: "100%", borderRadius: "999px", background: "var(--border-color)", overflow: "hidden" }}>
                          <div style={{ height: "100%", width: `${barWidth}%`, background: barCol, borderRadius: "999px" }} />
                        </div>
                      )}

                      <div style={{ display: "flex", justifyContent: "space-between", fontSize: "11px", color: "var(--text-muted)" }}>
                        <span>
                          {rep.trade_count} 笔成交
                          {rep.leverage_pct != null ? ` · 杠杆 ${(rep.leverage_pct * 100).toFixed(0)}%` : ""}
                        </span>
                        <span>{rep.trigger === "auto" ? "自动" : "手动"}</span>
                      </div>
                    </div>
                  </div>
                );
              })
            )}
          </div>
          {manageMode && reports.length > 0 && (
            <div
              style={{
                display: "flex",
                alignItems: "center",
                gap: "5px",
                paddingTop: "6px",
                borderTop: "1px solid var(--border-color)",
              }}
            >
              <button
                type="button"
                onClick={() => {
                  if (selectedReportIds.length === reports.length) {
                    setSelectedReportIds([]);
                  } else {
                    setSelectedReportIds(reports.map((r) => r.id));
                  }
                }}
                style={{
                  fontSize: "11px",
                  padding: "4px 8px",
                  borderRadius: "6px",
                  border: "1px solid var(--border-color)",
                  background: "var(--bg-app)",
                  color: "var(--text-main)",
                  cursor: "pointer",
                }}
              >
                {selectedReportIds.length === reports.length ? "取消全选" : "全选"}
              </button>
              <button
                type="button"
                disabled={selectedReportIds.length === 0 || deleting}
                onClick={handleBatchDeleteSelected}
                style={{
                  flex: 1,
                  fontSize: "11px",
                  fontWeight: 600,
                  padding: "4px 8px",
                  borderRadius: "6px",
                  border: "1px solid rgba(220,38,38,0.35)",
                  background: selectedReportIds.length > 0 ? "rgba(220,38,38,0.12)" : "var(--bg-app)",
                  color: selectedReportIds.length > 0 ? "#DC2626" : "var(--text-muted)",
                  cursor: selectedReportIds.length === 0 || deleting ? "not-allowed" : "pointer",
                }}
              >
                删除已选 ({selectedReportIds.length})
              </button>
              <button
                type="button"
                onClick={() => {
                  setManageMode(false);
                  setSelectedReportIds([]);
                }}
                style={{
                  fontSize: "11px",
                  padding: "4px 7px",
                  borderRadius: "6px",
                  border: "1px solid var(--border-color)",
                  background: "var(--bg-app)",
                  color: "var(--text-muted)",
                  cursor: "pointer",
                }}
              >
                退出
              </button>
            </div>
          )}
        </div>

        {/* 右侧多维复盘工作台 */}
        <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: "12px", minHeight: 0, paddingRight: "2px" }}>
          {loadingDetail ? (
            <div className="card-panel" style={{ flex: 1, display: "flex", alignItems: "center", justifyContent: "center", color: "var(--text-muted)", fontSize: "13px" }}>
              正在加载复盘驾驶舱...
            </div>
          ) : !detail ? (
            <div className="card-panel" style={{ flex: 1, display: "flex", flexDirection: "column", alignItems: "center", justifyContent: "center", color: "var(--text-muted)", fontSize: "13px", lineHeight: 1.8, padding: "24px" }}>
              <FileText size={32} style={{ opacity: 0.4, marginBottom: "8px" }} />
              <div>选择左侧历史交易日查看结构化盘后复盘，或点击右上角「生成 / 重算日报」立即生成。</div>
            </div>
          ) : (
            <>
              {/* 1. 顶部驾驶舱 Hero 卡片 */}
              <div className="card-panel" style={{ padding: "16px", display: "flex", flexDirection: "column", gap: "14px" }}>
                <div style={{ display: "flex", flexWrap: "wrap", justifyContent: "space-between", alignItems: "flex-start", gap: "10px" }}>
                  <div>
                    <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                      <span style={{ fontSize: "17px", fontWeight: 700, color: "var(--text-heading)" }}>
                        {detail.trade_date} ({getWeekday(detail.trade_date)}) 美股盘后复盘 · {detail.person_name}
                      </span>
                      {structured?.regime?.label && (
                        <span style={{ fontSize: "11.5px", fontWeight: 600, padding: "2px 9px", borderRadius: "999px", background: regStyle.bg, color: regStyle.fg }}>
                          {structured.regime.label}
                        </span>
                      )}
                      {snap?.market_session?.is_early_close && (
                        <span
                          style={{
                            fontSize: "11.5px",
                            fontWeight: 600,
                            padding: "2px 9px",
                            borderRadius: "999px",
                            background: "rgba(37,99,235,0.12)",
                            color: "#1D4ED8",
                          }}
                        >
                          半日市 · 13:00 ET 收盘
                        </span>
                      )}
                      <span
                        style={{
                          fontSize: "11.5px",
                          fontWeight: 600,
                          padding: "2px 9px",
                          borderRadius: "999px",
                          background: detail.sync_status?.ok === false ? "rgba(220,38,38,0.12)" : "rgba(22,163,74,0.12)",
                          color: detail.sync_status?.ok === false ? "#DC2626" : "#16A34A",
                        }}
                      >
                        {detail.sync_status?.ran ? (detail.sync_status?.ok ? "✓ 已自动同步" : "⚠ 同步异常") : "未执行同步"}
                      </span>
                      {detail.email_status && (detail.email_status.sent || !detail.email_status.skipped || String(detail.email_status.message || "").includes("应用专用密码")) && (
                        <span
                          title={detail.email_status.message || ""}
                          style={{
                            fontSize: "11.5px",
                            fontWeight: 600,
                            padding: "2px 9px",
                            borderRadius: "999px",
                            background: detail.email_status.sent
                              ? "rgba(22,163,74,0.12)"
                              : detail.email_status.skipped
                                ? "rgba(217,119,6,0.12)"
                                : "rgba(220,38,38,0.12)",
                            color: detail.email_status.sent
                              ? "#16A34A"
                              : detail.email_status.skipped
                                ? "#B45309"
                                : "#DC2626",
                          }}
                        >
                          {detail.email_status.sent
                            ? `✉ 已发邮件 ${String(detail.email_status.sent_at || "").slice(11, 16)}`
                            : detail.email_status.skipped
                              ? "✉ 待配置发件密码"
                              : "✉ 邮件发送失败"}
                        </span>
                      )}
                      {emailNotice && (
                        <span style={{ fontSize: "11.5px", color: "#059669", fontWeight: 600 }}>
                          {emailNotice}
                        </span>
                      )}
                    </div>
                    <div style={{ fontSize: "11.5px", color: "var(--text-muted)", marginTop: "4px" }}>
                      生成时间：{(detail.generated_at || "").replace("T", " ")} · 引擎：{detail.provider}
                      {detail.model ? ` (${detail.model})` : ""} · 盈亏口径：
                      {summary.day_pnl_basis === "ledger_plus_after_hours"
                        ? "账本精确 + 盘后"
                        : summary.day_pnl_basis === "quote_after_hours"
                          ? "收盘 + 盘后估算"
                          : summary.day_pnl_basis === "quote_regular" || summary.day_pnl_basis === "quote_estimated"
                            ? "收盘行情估算"
                            : "账本流水"}
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
                    {canSync && (
                      <button
                        className="btn"
                        onClick={handleSendEmail}
                        disabled={sendingEmail || generating}
                        style={{ fontSize: "12px", padding: "5px 10px", display: "inline-flex", alignItems: "center", gap: "5px" }}
                        title="立即将本份盘后复盘日报发送到已配置邮箱"
                      >
                        <Mail size={13} />
                        {sendingEmail ? "发送中..." : "发送邮件"}
                      </button>
                    )}
                    <button
                      className="btn"
                      onClick={handleCopy}
                      style={{ fontSize: "12px", padding: "5px 10px", display: "inline-flex", alignItems: "center", gap: "5px" }}
                    >
                      {copied ? <Check size={13} color="#16A34A" /> : <Copy size={13} />}
                      {copied ? "已复制" : "复制 Markdown"}
                    </button>
                    <button
                      className="btn"
                      onClick={handleDeleteReport}
                      disabled={deleting || generating}
                      style={{
                        fontSize: "12px",
                        padding: "5px 10px",
                        display: "inline-flex",
                        alignItems: "center",
                        gap: "5px",
                        color: "#DC2626",
                        borderColor: "rgba(220,38,38,0.35)",
                      }}
                    >
                      <Trash2 size={13} />
                      {deleting ? "删除中..." : "删除存档"}
                    </button>
                  </div>
                </div>

                {/* AI 一句话核心定性横幅 (TL;DR) */}
                {structured?.tldr && (
                  <div
                    style={{
                      borderRadius: "10px",
                      border: "1px solid rgba(37, 99, 235, 0.28)",
                      background: "var(--brand-selected)",
                      padding: "11px 14px",
                      display: "flex",
                      alignItems: "flex-start",
                      gap: "10px",
                    }}
                  >
                    <span
                      style={{
                        fontSize: "11px",
                        fontWeight: 700,
                        padding: "2px 7px",
                        borderRadius: "6px",
                        background: "var(--brand)",
                        color: "#FFFFFF",
                        flexShrink: 0,
                        marginTop: "2px",
                      }}
                    >
                      核心定性
                    </span>
                    <div style={{ fontSize: "13px", lineHeight: 1.65, color: "var(--text-heading)" }}>
                      {structured.tldr}
                    </div>
                  </div>
                )}

                {/* 4 张 KPI 指标卡 */}
                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(185px, 1fr))", gap: "10px" }}>
                  <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "11px 12px" }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", gap: "6px", fontSize: "11.5px", color: "var(--text-muted)" }}>
                      <span>
                        当日真实盈亏
                        <span
                          style={{
                            marginLeft: "5px",
                            fontSize: "10px",
                            padding: "0px 5px",
                            borderRadius: "4px",
                            background: "var(--hover-bg)",
                            color: "var(--text-muted)",
                          }}
                        >
                          {summary.day_pnl_basis === "ledger_plus_after_hours"
                            ? "账本+盘后"
                            : summary.day_pnl_basis === "quote_after_hours"
                              ? "收盘+盘后"
                              : summary.day_pnl_basis === "quote_regular" || summary.day_pnl_basis === "quote_estimated"
                                ? "收盘行情"
                                : "账本流水"}
                        </span>
                      </span>
                      {summary.alpha_vs_qqq != null && (
                        <span className="font-mono" style={{ fontWeight: 600, color: toneColor(summary.alpha_vs_qqq) }}>
                          vs QQQ {fmtPct(summary.alpha_vs_qqq)}
                        </span>
                      )}
                    </div>
                    <div className="font-mono" style={{ fontSize: "19px", fontWeight: 700, marginTop: "3px", color: toneColor(summary.day_pnl) }}>
                      {fmtMoney(summary.day_pnl, true)}
                    </div>
                    <div
                      className="font-mono"
                      style={{ fontSize: "11.5px", color: "var(--text-muted)", marginTop: "2px", lineHeight: 1.45 }}
                      title={
                        summary.day_pnl_denominator != null
                          ? `持仓日收益率分母：${summary.day_pnl_denominator_label || "前日持仓市值"} ${fmtMoney(summary.day_pnl_denominator)}${
                              summary.day_pnl_pct_total_assets != null && summary.cash_balance != null
                                ? ` | 总资产日收益率分母：前日总资产 ${fmtMoney(Number(summary.day_pnl_denominator) + Number(summary.cash_balance))}`
                                : ""
                            }`
                          : "日收益率分母：前日持仓市值"
                      }
                    >
                      <span>
                        持仓日收益 {fmtPct(summary.day_pnl_pct)}
                        {summary.day_pnl_pct_total_assets != null && (
                          <span style={{ marginLeft: "6px", color: "var(--text-muted)" }}>
                            (总资产 {fmtPct(summary.day_pnl_pct_total_assets)})
                          </span>
                        )}
                      </span>
                      {summary.after_hours_day_pnl != null && (
                        <span style={{ display: "block", fontSize: "11px" }}>
                          常规 {fmtMoney(summary.regular_day_pnl, true)} · 盘后 {fmtMoney(summary.after_hours_day_pnl, true)}
                        </span>
                      )}
                      {trendStats &&
                        (trendStats.pnl_5d != null ||
                          trendStats.pct_mtd != null ||
                          trendStats.drawdown_30d_pct != null ||
                          Boolean(trendStats.streak_days)) && (
                          <span
                            style={{
                              display: "block",
                              fontSize: "10.5px",
                              marginTop: "3px",
                              color: "var(--text-muted)",
                              lineHeight: 1.4,
                            }}
                            title={
                              trendStats.pnl_wtd != null
                                ? `本周 WTD：${fmtMoney(trendStats.pnl_wtd, true)} (${fmtPct(trendStats.pct_wtd)})`
                                : undefined
                            }
                          >
                            {[
                              trendStats.pnl_5d != null && (
                                <span key="5d">
                                  近5日{" "}
                                  <strong style={{ color: toneColor(trendStats.pnl_5d) }}>
                                    {fmtMoney(trendStats.pnl_5d, true)}
                                  </strong>
                                </span>
                              ),
                              trendStats.pct_mtd != null && (
                                <span key="mtd">
                                  本月{" "}
                                  <strong style={{ color: toneColor(trendStats.pct_mtd) }}>
                                    {fmtPct(trendStats.pct_mtd)}
                                  </strong>
                                </span>
                              ),
                              trendStats.drawdown_30d_pct != null && (
                                <span key="dd">
                                  距30日高点{" "}
                                  <strong style={{ color: Number(trendStats.drawdown_30d_pct) < 0 ? "#DC2626" : "#16A34A" }}>
                                    {(Number(trendStats.drawdown_30d_pct) * 100).toFixed(1)}%
                                  </strong>
                                </span>
                              ),
                              Boolean(trendStats.streak_days) && (
                                <strong
                                  key="st"
                                  style={{ color: Number(trendStats.streak_days) > 0 ? "#16A34A" : "#DC2626" }}
                                >
                                  {Number(trendStats.streak_days) > 0
                                    ? `连盈${trendStats.streak_days}日`
                                    : `连跌${Math.abs(Number(trendStats.streak_days))}日`}
                                </strong>
                              ),
                            ]
                              .filter(Boolean)
                              .map((node, i) => (
                                <React.Fragment key={i}>
                                  {i > 0 ? " · " : ""}
                                  {node}
                                </React.Fragment>
                              ))}
                          </span>
                        )}
                    </div>
                  </div>

                  {(() => {
                    const totalAssetsVal =
                      summary.total_assets != null
                        ? Number(summary.total_assets)
                        : summary.cash_balance != null && summary.total_market_value != null
                          ? Number(summary.total_market_value) + Number(summary.cash_balance)
                          : null;
                    const anomalySyms: string[] = Array.isArray(summary.cost_anomaly_symbols)
                      ? summary.cost_anomaly_symbols
                      : [];
                    return (
                      <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "11px 12px" }}>
                        <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                          {totalAssetsVal != null ? "总资产（净值）/ 持仓与现金" : "总持仓市值 / 可用现金"}
                        </div>
                        <div className="font-mono" style={{ fontSize: "19px", fontWeight: 700, marginTop: "3px", color: "var(--text-heading)" }}>
                          {fmtMoney(totalAssetsVal != null ? totalAssetsVal : summary.total_market_value)}
                        </div>
                        <div
                          className="font-mono"
                          style={{ fontSize: "11px", color: "var(--text-muted)", marginTop: "2px" }}
                          title={
                            Array.isArray(summary.cash_breakdown) && summary.cash_breakdown.length > 0
                              ? summary.cash_breakdown.map((c: any) => `${c.channel}: ${fmtMoney(c.amount)}`).join(" | ")
                              : undefined
                          }
                        >
                          {totalAssetsVal != null
                            ? `持仓 ${fmtMoney(summary.total_market_value)} · 现金 ${fmtMoney(summary.cash_balance)}${
                                summary.cash_pct != null ? ` (${(Number(summary.cash_pct) * 100).toFixed(1)}%)` : ""
                              }`
                            : "可用现金 —（无独立现金账本）"}
                        </div>
                        <div
                          className="font-mono"
                          style={{ fontSize: "11.5px", color: toneColor(summary.total_unrealized_pnl), marginTop: "2px" }}
                          title={
                            anomalySyms.length > 0 && summary.unrealized_pnl_ex_anomaly != null
                              ? `含成本异常标的 (${anomalySyms.join(", ")})；剔除异常标的后参考累计浮盈：${fmtMoney(summary.unrealized_pnl_ex_anomaly, true)}`
                              : undefined
                          }
                        >
                          {Number(summary.total_unrealized_pnl) < 0 ? "累计浮亏" : "累计浮盈"}{" "}
                          {fmtMoney(summary.total_unrealized_pnl, true)} ({fmtPct(summary.unrealized_pct)})
                          {anomalySyms.length > 0 && (
                            <span style={{ marginLeft: "5px", fontSize: "10.5px", color: "#D97706", fontWeight: 600 }}>
                              ⚠ 含异常成本({anomalySyms.join(",")})
                            </span>
                          )}
                        </div>
                      </div>
                    );
                  })()}

                  <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "11px 12px" }}>
                    <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>大盘基准（常规 / 盘后）</div>
                    <div className="font-mono" style={{ fontSize: "12px", marginTop: "6px", display: "flex", flexDirection: "column", gap: "4px" }}>
                      {["SPY", "QQQ"].map((k) => {
                        const b = benchmarks[k];
                        if (!b) return <div key={k} style={{ color: "var(--text-muted)" }}>{k} 暂无行情</div>;
                        return (
                          <div key={k} style={{ display: "flex", justifyContent: "space-between", gap: "6px" }}>
                            <strong>{k}</strong>
                            <span style={{ color: toneColor(b.regular_change_pct) }}>收 {fmtPct(b.regular_change_pct)}</span>
                            <span style={{ color: toneColor(b.after_hours_change_pct) }}>盘后 {fmtPct(b.after_hours_change_pct)}</span>
                          </div>
                        );
                      })}
                      {(() => {
                        const smh = benchmarks["SMH"];
                        const vix = benchmarks["^VIX"];
                        const tnx = benchmarks["^TNX"];
                        const items: React.ReactNode[] = [];
                        if (smh && smh.regular_change_pct != null) {
                          items.push(
                            <span key="smh">
                              <strong>SMH</strong>{" "}
                              <span style={{ color: toneColor(smh.regular_change_pct) }}>
                                {fmtPct(smh.regular_change_pct)}
                              </span>
                            </span>
                          );
                        }
                        if (vix && vix.regular_close != null) {
                          const vixChg = vix.regular_change_pct;
                          const vixCol =
                            vixChg != null && Number(vixChg) > 0
                              ? "#DC2626"
                              : vixChg != null && Number(vixChg) < 0
                                ? "#16A34A"
                                : "var(--text-muted)";
                          items.push(
                            <span key="vix">
                              <strong>VIX</strong> {Number(vix.regular_close).toFixed(1)}
                              {vixChg != null && (
                                <span style={{ color: vixCol }}> ({fmtPct(vixChg)})</span>
                              )}
                            </span>
                          );
                        }
                        if (tnx && tnx.regular_close != null) {
                          let tnxVal = Number(tnx.regular_close);
                          if (tnxVal > 20) tnxVal = tnxVal / 10;
                          items.push(
                            <span key="tnx">
                              <strong>US10Y</strong> {tnxVal.toFixed(2)}%
                            </span>
                          );
                        }
                        if (items.length === 0) return null;
                        return (
                          <div
                            style={{
                              fontSize: "10.5px",
                              color: "var(--text-muted)",
                              borderTop: "1px dashed var(--border-color)",
                              paddingTop: "4px",
                              marginTop: "2px",
                              display: "flex",
                              flexWrap: "wrap",
                              gap: "4px",
                            }}
                          >
                            {items.map((node, i) => (
                              <React.Fragment key={i}>
                                {i > 0 && <span>·</span>}
                                {node}
                              </React.Fragment>
                            ))}
                          </div>
                        );
                      })()}
                    </div>
                  </div>

                  <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "11px 12px" }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "11.5px", color: "var(--text-muted)" }}>
                      <span>杠杆仓位暴露</span>
                      {summary.effective_leverage != null && (
                        <span
                          className="font-mono"
                          style={{
                            fontSize: "10.5px",
                            fontWeight: 600,
                            padding: "1px 7px",
                            borderRadius: "999px",
                            background: "var(--bg-panel)",
                            border: "1px solid var(--border-color)",
                            color: "var(--text-heading)",
                          }}
                          title={
                            summary.effective_leverage_total_assets != null
                              ? `持仓净名义敞口 ${Number(summary.effective_leverage).toFixed(2)}x | 含现金总资产净敞口 ${Number(summary.effective_leverage_total_assets).toFixed(2)}x`
                              : "持仓加权净名义敞口倍数"
                          }
                        >
                          等效 {Number(summary.effective_leverage).toFixed(2)}x
                        </span>
                      )}
                    </div>
                    <div style={{ display: "flex", alignItems: "baseline", gap: "8px", marginTop: "3px", flexWrap: "wrap" }}>
                      <span className="font-mono" style={{ fontSize: "19px", fontWeight: 700, color: "var(--text-heading)" }}>
                        {levPctNum.toFixed(1)}%
                      </span>
                      <span
                        style={{
                          fontSize: "11.5px",
                          fontWeight: 600,
                          color: levPctNum >= 50 ? "#DC2626" : levPctNum >= 35 ? "#D97706" : "#16A34A",
                        }}
                      >
                        {levPctNum >= 50 ? "高杠杆警戒" : levPctNum >= 35 ? "中高暴露" : "稳健可控"}
                      </span>
                    </div>
                    <div style={{ height: "6px", borderRadius: "999px", background: "var(--border-color)", overflow: "hidden", marginTop: "6px" }}>
                      <div
                        style={{
                          height: "100%",
                          width: `${Math.min(100, levPctNum)}%`,
                          borderRadius: "999px",
                          background: levPctNum >= 50 ? "#DC2626" : levPctNum >= 35 ? "#D97706" : "#16A34A",
                        }}
                      />
                    </div>
                  </div>
                </div>

                {/* 当日监控规则触发提醒条（仅当该交易日实际触发 >=1 条规则时显示，0 条或旧存档完全隐藏） */}
                {triggeredAlerts.length > 0 && (
                  <div
                    style={{
                      borderRadius: "8px",
                      border: "1px solid #FECACA",
                      background: "#FEF2F2",
                      padding: "8px 11px",
                      display: "flex",
                      alignItems: "flex-start",
                      flexWrap: "wrap",
                      gap: "8px",
                      fontSize: "11.5px",
                      color: "#7F1D1D",
                    }}
                  >
                    <span
                      style={{
                        fontSize: "10.5px",
                        fontWeight: 700,
                        padding: "2px 7px",
                        borderRadius: "4px",
                        background: "#FEE2E2",
                        color: "#991B1B",
                        whiteSpace: "nowrap",
                      }}
                    >
                      🔔 当日监控触发 ({triggeredAlerts.length})
                    </span>
                    <div style={{ display: "flex", flexDirection: "column", gap: "4px", flex: 1, minWidth: "200px" }}>
                      {triggeredAlerts.map((al, idx) => {
                        const sym = String(al?.symbol || al?.raw_symbol || "").trim();
                        const rname = String(al?.rule_name || "").trim();
                        const reason = String(al?.trigger_reason || rname || "规则触发").trim();
                        const detailText =
                          rname && reason && !reason.includes(rname) && !rname.includes(reason)
                            ? `${rname} · ${reason}`
                            : reason;
                        const metaParts = [al?.quote_session, al?.triggered_time_bj || al?.triggered_at_bj].filter(Boolean);
                        return (
                          <div key={al?.event_id || `al-${idx}`} style={{ lineHeight: 1.45 }}>
                            <strong style={{ color: "#991B1B", marginRight: "6px" }}>{sym}</strong>
                            <span>{detailText}</span>
                            {metaParts.length > 0 && (
                              <span style={{ marginLeft: "6px", fontSize: "10.5px", color: "#B91C1C" }}>
                                [{metaParts.join(" · ")}]
                              </span>
                            )}
                          </div>
                        );
                      })}
                    </div>
                  </div>
                )}

                {/* 未来 7 天关键事件预警胶囊条（仅当存在持仓财报或宏观大事件时显示） */}
                {(() => {
                  const earnEvs: any[] = Array.isArray(upcomingEvents?.earnings) ? upcomingEvents.earnings : [];
                  const macroEvs: any[] = Array.isArray(upcomingEvents?.macro) ? upcomingEvents.macro : [];
                  if (earnEvs.length === 0 && macroEvs.length === 0) return null;
                  return (
                    <div
                      style={{
                        borderRadius: "8px",
                        border: "1px solid rgba(245, 158, 11, 0.38)",
                        background: "rgba(254, 243, 199, 0.45)",
                        padding: "7px 11px",
                        display: "flex",
                        alignItems: "center",
                        flexWrap: "wrap",
                        gap: "6px",
                        fontSize: "11.5px",
                      }}
                    >
                      <span
                        style={{
                          fontSize: "10.5px",
                          fontWeight: 700,
                          padding: "1px 6px",
                          borderRadius: "4px",
                          background: "#FEF3C7",
                          color: "#92400E",
                        }}
                      >
                        未来7天预警
                      </span>
                      {earnEvs.slice(0, 4).map((ev, idx) => (
                        <span
                          key={`e-${idx}`}
                          style={{
                            padding: "1px 7px",
                            borderRadius: "999px",
                            background: "#FFFFFF",
                            border: "1px solid #FDE68A",
                            color: "#92400E",
                            fontWeight: 600,
                          }}
                        >
                          财报 T+{ev.days_away}天 · {ev.title || ev.symbol} ({ev.date})
                        </span>
                      ))}
                      {macroEvs.slice(0, 4).map((ev, idx) => (
                        <span
                          key={`m-${idx}`}
                          style={{
                            padding: "1px 7px",
                            borderRadius: "999px",
                            background: "#EFF6FF",
                            border: "1px solid #BFDBFE",
                            color: "#1D4ED8",
                            fontWeight: 600,
                          }}
                        >
                          宏观 T+{ev.days_away}天 · {ev.title} ({ev.date})
                        </span>
                      ))}
                    </div>
                  );
                })()}
              </div>

              {/* 2. 多视角 Tab 容器 */}
              <div className="card-panel" style={{ display: "flex", flexDirection: "column" }}>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "8px", borderBottom: "1px solid var(--border-color)", padding: "6px 14px 0" }}>
                  <div style={{ display: "flex", alignItems: "center", gap: "4px", flexWrap: "wrap" }}>
                    {[
                      { id: "overview", label: "结构化复盘总览" },
                      { id: "trades", label: `今日操作复盘 (${trades.length})` },
                      { id: "news", label: `突发新闻情报 (${allNewsFeed.length})` },
                      { id: "markdown", label: "完整长文 (Markdown)" },
                    ].map((t) => {
                      const active = activeTab === t.id;
                      return (
                        <button
                          key={t.id}
                          type="button"
                          onClick={() => setActiveTab(t.id as any)}
                          style={{
                            border: "none",
                            borderBottom: active ? "2px solid var(--brand)" : "2px solid transparent",
                            background: "transparent",
                            color: active ? "var(--brand)" : "var(--text-muted)",
                            fontWeight: active ? 700 : 500,
                            fontSize: "12.5px",
                            padding: "8px 12px",
                            cursor: "pointer",
                          }}
                        >
                          {t.label}
                        </button>
                      );
                    })}
                  </div>
                  <span style={{ fontSize: "11.5px", color: "var(--text-muted)", paddingBottom: "6px" }}>
                    点击标的可展开明细 · 清单勾选自动保存
                  </span>
                </div>

                <div style={{ padding: "16px" }}>
                  {/* TAB 1: 结构化复盘总览 */}
                  {activeTab === "overview" && (
                    <div style={{ display: "flex", flexDirection: "column", gap: "18px" }}>
                      {/* 次交易日（今晚）重磅财报与财经数据关注指南（仅非空时显示，无则零占位隐藏） */}
                      {Array.isArray(structured?.next_session_watch) && structured.next_session_watch.length > 0 && (
                        <div
                          style={{
                            borderRadius: "10px",
                            border: "1px solid #C7D2FE",
                            background: "#EEF2FF",
                            padding: "12px 14px",
                            display: "flex",
                            flexDirection: "column",
                            gap: "10px",
                          }}
                        >
                          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "6px" }}>
                            <strong style={{ fontSize: "13.5px", color: "#312E81" }}>
                              🔥 次日（{upcomingEvents?.next_trading_day ? `${upcomingEvents.next_trading_day} / ` : ""}今晚）重磅财报与财经数据关注指南
                            </strong>
                            <span
                              style={{
                                fontSize: "11px",
                                fontWeight: 700,
                                padding: "2px 8px",
                                borderRadius: "999px",
                                background: "#E0E7FF",
                                color: "#3730A3",
                              }}
                            >
                              {structured.next_session_watch.length} 项重点
                            </span>
                          </div>
                          <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
                            {structured.next_session_watch.map((it: any, idx: number) => {
                              const isEarn = it?.type !== "macro";
                              const metrics: string[] = Array.isArray(it?.key_metrics) ? it.key_metrics.filter(Boolean) : [];
                              return (
                                <div
                                  key={`nsw-${idx}`}
                                  style={{
                                    borderRadius: "8px",
                                    border: "1px solid #E0E7FF",
                                    background: "#FFFFFF",
                                    padding: "10px 12px",
                                    display: "flex",
                                    flexDirection: "column",
                                    gap: "6px",
                                  }}
                                >
                                  <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "6px" }}>
                                    <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                                      <span
                                        style={{
                                          fontSize: "10.5px",
                                          fontWeight: 700,
                                          padding: "1px 6px",
                                          borderRadius: "4px",
                                          background: isEarn ? "#FEF3C7" : "#DBEAFE",
                                          color: isEarn ? "#92400E" : "#1D4ED8",
                                        }}
                                      >
                                        {isEarn ? "财报" : "宏观"}
                                      </span>
                                      <strong style={{ fontSize: "13px", color: "#0F172A" }}>{it?.title || it?.symbol}</strong>
                                    </div>
                                    {it?.timing && (
                                      <span
                                        style={{
                                          fontSize: "11px",
                                          color: "#4338CA",
                                          background: "#EEF2FF",
                                          padding: "1px 7px",
                                          borderRadius: "4px",
                                        }}
                                      >
                                        {it.timing}
                                      </span>
                                    )}
                                  </div>
                                  {metrics.length > 0 && (
                                    <div style={{ fontSize: "12px", color: "#1E293B", lineHeight: 1.55 }}>
                                      <div style={{ fontWeight: 700, color: "#3730A3", marginBottom: "2px" }}>必盯核心财经数据：</div>
                                      {metrics.map((m, mi) => (
                                        <div key={mi} style={{ paddingLeft: "4px" }}>
                                          • {m}
                                        </div>
                                      ))}
                                    </div>
                                  )}
                                  {it?.bull_bear_line && (
                                    <div
                                      style={{
                                        fontSize: "12px",
                                        color: "#78350F",
                                        background: "#FFFBEB",
                                        border: "1px solid #FDE68A",
                                        borderRadius: "6px",
                                        padding: "6px 9px",
                                        lineHeight: 1.5,
                                      }}
                                    >
                                      <strong style={{ color: "#92400E" }}>多空分水岭与应对：</strong>
                                      {it.bull_bear_line}
                                    </div>
                                  )}
                                </div>
                              );
                            })}
                          </div>
                        </div>
                      )}

                      {/* 模块 B + C: 风险雷达 & 可勾选次日关注清单（首屏置顶） */}
                      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(300px, 1fr))", gap: "12px" }}>
                        {/* 风险雷达 */}
                        <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "14px", display: "flex", flexDirection: "column", gap: "10px" }}>
                          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                            <span style={{ fontSize: "13.5px", fontWeight: 700, color: "var(--text-heading)" }}>仓位结构与风险雷达</span>
                            <span
                              style={{
                                fontSize: "11px",
                                fontWeight: 600,
                                padding: "2px 8px",
                                borderRadius: "999px",
                                background: risks.some((r) => r.level === "高危") ? "rgba(220,38,38,0.14)" : "rgba(22,163,74,0.14)",
                                color: risks.some((r) => r.level === "高危") ? "#DC2626" : "#16A34A",
                              }}
                            >
                              {risks.filter((r) => r.level === "高危").length > 0
                                ? `${risks.filter((r) => r.level === "高危").length} 项高危提醒`
                                : "风险整体可控"}
                            </span>
                          </div>
                          {(Array.isArray(exposureBreakdown?.by_underlying) && exposureBreakdown.by_underlying.length > 0) ||
                          (Array.isArray(exposureBreakdown?.by_sector) && exposureBreakdown.by_sector.length > 0) ? (
                            <div
                              style={{
                                display: "flex",
                                flexDirection: "column",
                                gap: "6px",
                                padding: "7px 10px",
                                borderRadius: "8px",
                                border: "1px solid var(--border-color)",
                                background: "var(--bg-panel)",
                                fontSize: "11.5px",
                              }}
                              title={
                                [
                                  Array.isArray(exposureBreakdown?.by_underlying) && exposureBreakdown.by_underlying.length > 0
                                    ? "底层资产 Top 5：" +
                                      exposureBreakdown.by_underlying
                                        .slice(0, 5)
                                        .map((x: any) => `${x.label} ${(Number(x.pct_of_mv || 0) * 100).toFixed(1)}%`)
                                        .join("，")
                                    : "",
                                  Array.isArray(exposureBreakdown?.by_sector) && exposureBreakdown.by_sector.length > 0
                                    ? "主题板块 Top 4：" +
                                      exposureBreakdown.by_sector
                                        .slice(0, 4)
                                        .map((x: any) => `${x.label} ${(Number(x.pct_of_mv || 0) * 100).toFixed(1)}%`)
                                        .join("，")
                                    : "",
                                ]
                                  .filter(Boolean)
                                  .join("\n")
                              }
                            >
                              {Array.isArray(exposureBreakdown?.by_underlying) && exposureBreakdown.by_underlying.length > 0 && (
                                <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "6px" }}>
                                  <span style={{ fontWeight: 600, color: "var(--text-muted)" }}>穿透敞口 Top 3：</span>
                                  {exposureBreakdown.by_underlying.slice(0, 3).map((it: any, idx: number) => (
                                    <span
                                      key={idx}
                                      className="font-mono"
                                      style={{
                                        padding: "1px 7px",
                                        borderRadius: "999px",
                                        background: "var(--brand-selected)",
                                        color: "var(--brand)",
                                        fontWeight: 600,
                                      }}
                                    >
                                      {it.label || it.key}{" "}
                                      {it.pct_of_mv != null ? `${(Number(it.pct_of_mv) * 100).toFixed(0)}%` : "—"}
                                    </span>
                                  ))}
                                </div>
                              )}
                              {Array.isArray(exposureBreakdown?.by_sector) && exposureBreakdown.by_sector.length > 0 && (
                                <div style={{ display: "flex", flexWrap: "wrap", alignItems: "center", gap: "6px" }}>
                                  <span style={{ fontWeight: 600, color: "var(--text-muted)" }}>板块：</span>
                                  {exposureBreakdown.by_sector.slice(0, 3).map((it: any, idx: number) => (
                                    <span
                                      key={idx}
                                      className="font-mono"
                                      style={{
                                        padding: "1px 7px",
                                        borderRadius: "999px",
                                        background: "rgba(109,40,217,0.12)",
                                        color: "#6D28D9",
                                        fontWeight: 600,
                                      }}
                                    >
                                      {it.label || it.key}{" "}
                                      {it.pct_of_mv != null ? `${(Number(it.pct_of_mv) * 100).toFixed(0)}%` : "—"}
                                    </span>
                                  ))}
                                </div>
                              )}
                            </div>
                          ) : null}
                          {risks.length === 0 ? (
                            <div style={{ fontSize: "12px", color: "var(--text-muted)" }}>暂无额外结构性风险提醒。</div>
                          ) : (
                            risks.map((r, rIdx) => {
                              const lvBg = r.level === "高危" ? "rgba(220,38,38,0.14)" : r.level === "中危" ? "rgba(217,119,6,0.14)" : "var(--brand-selected)";
                              const lvFg = r.level === "高危" ? "#DC2626" : r.level === "中危" ? "#D97706" : "var(--brand)";
                              return (
                                <div key={rIdx} style={{ borderRadius: "8px", border: "1px solid var(--border-color)", background: "var(--bg-panel)", padding: "10px" }}>
                                  <div style={{ display: "flex", alignItems: "center", gap: "7px", marginBottom: "4px" }}>
                                    <span style={{ fontSize: "11px", fontWeight: 700, padding: "1px 7px", borderRadius: "6px", background: lvBg, color: lvFg }}>
                                      {r.level}
                                    </span>
                                    <span style={{ fontSize: "12.5px", fontWeight: 700, color: "var(--text-heading)" }}>{r.title}</span>
                                  </div>
                                  <div style={{ fontSize: "12px", color: "var(--text-muted)", lineHeight: 1.55 }}>{r.detail}</div>
                                </div>
                              );
                            })
                          )}
                        </div>

                        {/* 次日盘前关注清单 */}
                        <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "14px", display: "flex", flexDirection: "column", gap: "10px" }}>
                          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                            <span style={{ fontSize: "13.5px", fontWeight: 700, color: "var(--text-heading)" }}>次日盘前关注清单</span>
                            <span className="font-mono" style={{ fontSize: "11.5px", fontWeight: 600, color: "var(--brand)" }}>
                              {doneChecklistCount} / {checklist.length} 已核查
                            </span>
                          </div>
                          {prevChecklistReview && (prevChecklistReview.summary || (prevChecklistReview.items || []).length > 0) && (
                            <div
                              style={{
                                borderRadius: "8px",
                                border: "1px solid rgba(37, 99, 235, 0.25)",
                                background: "var(--brand-selected)",
                                padding: "8px 10px",
                                display: "flex",
                                flexDirection: "column",
                                gap: "5px",
                                fontSize: "11.5px",
                              }}
                            >
                              <button
                                type="button"
                                onClick={() => setPrevReviewExpanded((v) => !v)}
                                style={{
                                  border: "none",
                                  background: "transparent",
                                  padding: 0,
                                  textAlign: "left",
                                  fontWeight: 700,
                                  color: "var(--brand)",
                                  cursor: "pointer",
                                  fontSize: "11.5px",
                                }}
                              >
                                {formatPrevReviewHeader(prevChecklistReview, prevReviewExpanded)}
                              </button>
                              {prevReviewExpanded && (
                                <div style={{ display: "flex", flexDirection: "column", gap: "4px", color: "var(--text-main)", lineHeight: 1.5 }}>
                                  {prevChecklistReview.summary && <div>{prevChecklistReview.summary}</div>}
                                  {Array.isArray(prevChecklistReview.items) &&
                                    prevChecklistReview.items.slice(0, 5).map((it: any, idx: number) => {
                                      const stCol =
                                        it.status === "已执行"
                                          ? "#15803D"
                                          : it.status === "已触发"
                                            ? "#B45309"
                                            : it.status === "未执行"
                                              ? "#DC2626"
                                              : "var(--text-muted)";
                                      return (
                                        <div key={idx} style={{ fontSize: "11px" }}>
                                          <strong>{it.ticker}</strong>{" "}
                                          <span style={{ color: stCol, fontWeight: 600 }}>[{it.status}]</span> {it.note}
                                        </div>
                                      );
                                    })}
                                </div>
                              )}
                            </div>
                          )}
                          {checklist.length === 0 ? (
                            <div style={{ fontSize: "12px", color: "var(--text-muted)" }}>暂无次日盘前待办事项。</div>
                          ) : (
                            checklist.map((c) => {
                              const checked = checkedIds.includes(c.id);
                              return (
                                <label
                                  key={c.id}
                                  style={{
                                    display: "flex",
                                    alignItems: "flex-start",
                                    gap: "10px",
                                    borderRadius: "8px",
                                    border: "1px solid var(--border-color)",
                                    background: "var(--bg-panel)",
                                    padding: "10px",
                                    cursor: "pointer",
                                    opacity: checked ? 0.65 : 1,
                                  }}
                                >
                                  <input
                                    type="checkbox"
                                    checked={checked}
                                    onChange={() => handleToggleChecklist(c.id)}
                                    style={{ marginTop: "3px", cursor: "pointer" }}
                                  />
                                  <div style={{ flex: 1 }}>
                                    <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap", marginBottom: "3px" }}>
                                      <span className="font-mono" style={{ fontSize: "11px", fontWeight: 700, padding: "1px 6px", borderRadius: "6px", background: "var(--brand-selected)", color: "var(--brand)" }}>
                                        {c.ticker}
                                      </span>
                                      <span className="font-mono" style={{ fontSize: "11.5px", fontWeight: 600, color: "#D97706" }}>
                                        {c.level}
                                      </span>
                                    </div>
                                    <div style={{ fontSize: "12px", lineHeight: 1.55, textDecoration: checked ? "line-through" : "none", color: checked ? "var(--text-muted)" : "var(--text-main)" }}>
                                      {c.text}
                                    </div>
                                  </div>
                                </label>
                              );
                            })
                          )}
                        </div>
                      </div>

                      {/* 模块 A: 重点持仓异动与归因 */}
                      <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
                        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "8px" }}>
                          <div>
                            <span style={{ fontSize: "14px", fontWeight: 700, color: "var(--text-heading)" }}>重点持仓异动与归因</span>
                            <span style={{ fontSize: "12px", color: "var(--text-muted)", marginLeft: "8px" }}>
                              杠杆 ETF 自动关联正股新闻
                            </span>
                          </div>
                          <div style={{ display: "flex", gap: "6px", flexWrap: "wrap", alignItems: "center" }}>
                            {[
                              { id: "all", label: "全部" },
                              { id: "up", label: "领涨" },
                              { id: "down", label: "领跌" },
                              { id: "after", label: "盘后波动" },
                              { id: "news", label: "有突发新闻" },
                            ].map((f) => {
                              const active = moverFilter === f.id;
                              return (
                                <button
                                  key={f.id}
                                  type="button"
                                  onClick={() => setMoverFilter(f.id as any)}
                                  style={{
                                    fontSize: "12px",
                                    padding: "4px 10px",
                                    borderRadius: "8px",
                                    border: active ? "1px solid var(--brand)" : "1px solid var(--border-color)",
                                    background: active ? "var(--brand-selected)" : "var(--bg-app)",
                                    color: active ? "var(--brand)" : "var(--text-muted)",
                                    fontWeight: active ? 600 : 500,
                                    cursor: "pointer",
                                  }}
                                >
                                  {f.label}
                                </button>
                              );
                            })}
                            <select
                              className="input-control"
                              value={moverSort}
                              onChange={(e) => setMoverSort(e.target.value as any)}
                              style={{ fontSize: "12px", padding: "4px 8px" }}
                            >
                              <option value="day_pnl">按当日盈亏贡献</option>
                              <option value="weight">按仓位权重</option>
                              <option value="change">按涨跌幅</option>
                            </select>
                            <button
                              type="button"
                              className="btn"
                              onClick={() => {
                                const filteredSyms = filteredHoldings
                                  .map((x) => String(x.symbol || ""))
                                  .filter(Boolean);
                                if (filteredSyms.length === 0) return;
                                const allFilteredExpanded = filteredSyms.every((s) =>
                                  expandedSyms.includes(s)
                                );
                                if (allFilteredExpanded) {
                                  const defaultCore = new Set(defaultExpandedForHoldings(holdings));
                                  const smallInFiltered = filteredSyms.filter((s) => !defaultCore.has(s));
                                  const toCollapse = new Set(
                                    smallInFiltered.length > 0 ? smallInFiltered : filteredSyms
                                  );
                                  setExpandedSyms((prev) => prev.filter((s) => !toCollapse.has(s)));
                                } else {
                                  setExpandedSyms((prev) =>
                                    Array.from(new Set([...prev, ...filteredSyms]))
                                  );
                                }
                              }}
                              style={{ fontSize: "12px", padding: "4px 10px" }}
                            >
                              {filteredHoldings.length > 0 && filteredHoldings.every((x) => expandedSyms.includes(String(x.symbol || "")))
                                ? "收起小仓位"
                                : "全部展开"}
                            </button>
                          </div>
                        </div>

                        {filteredHoldings.length === 0 ? (
                          <div style={{ padding: "20px", textAlign: "center", fontSize: "12.5px", color: "var(--text-muted)", border: "1px dashed var(--border-color)", borderRadius: "10px" }}>
                            当前筛选条件下无匹配持仓标的
                          </div>
                        ) : (
                          <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
                            {filteredHoldings.map((h) => {
                              const hNews = getNewsForHolding(h);
                              const reason = moverReasons[h.symbol];
                              const pnlNum = h.day_pnl ?? h.unrealized_pnl ?? 0;
                              const symKey = String(h.symbol || "");
                              const isExpanded = expandedSyms.includes(symKey);
                              return (
                                <div
                                  key={h.symbol}
                                  style={{
                                    borderRadius: "10px",
                                    border: "1px solid var(--border-color)",
                                    background: "var(--bg-app)",
                                    overflow: "hidden",
                                  }}
                                >
                                  <div
                                    onClick={() =>
                                      setExpandedSyms((prev) =>
                                        prev.includes(symKey) ? prev.filter((x) => x !== symKey) : [...prev, symKey]
                                      )
                                    }
                                    style={{
                                      padding: "11px 14px",
                                      display: "flex",
                                      flexWrap: "wrap",
                                      alignItems: "center",
                                      justifyContent: "space-between",
                                      gap: "10px",
                                      cursor: "pointer",
                                    }}
                                  >
                                    <div style={{ display: "flex", alignItems: "center", gap: "10px", minWidth: "200px" }}>
                                      <span style={{ fontSize: "12px", color: "var(--text-muted)" }}>{isExpanded ? "▾" : "▸"}</span>
                                      <div
                                        style={{
                                          width: "4px",
                                          height: "36px",
                                          borderRadius: "999px",
                                          background: pnlNum >= 0 ? "#16A34A" : "#DC2626",
                                          flexShrink: 0,
                                        }}
                                      />
                                      <div>
                                        <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" }}>
                                          <span className="font-mono" style={{ fontWeight: 700, fontSize: "14px", color: "var(--text-heading)" }}>
                                            {h.symbol}
                                          </span>
                                          {h.underlying && (
                                            <span className="font-mono" style={{ fontSize: "11px", padding: "1px 6px", borderRadius: "6px", background: "var(--brand-selected)", color: "var(--brand)", fontWeight: 600 }}>
                                              → {h.underlying}
                                            </span>
                                          )}
                                          {h.is_leveraged && (
                                            <span style={{ fontSize: "11px", padding: "1px 6px", borderRadius: "6px", background: "rgba(217,119,6,0.14)", color: "#D97706", fontWeight: 600 }}>
                                              {h.leverage_factor != null ? `${Number(h.leverage_factor)}x 杠杆` : "杠杆"}
                                            </span>
                                          )}
                                          {h.cost_anomaly && (
                                            <span
                                              style={{ fontSize: "11px", padding: "1px 6px", borderRadius: "6px", background: "#FEF3C7", color: "#B45309", border: "1px solid #F59E0B", fontWeight: 600 }}
                                              title={h.cost_anomaly_reason || "现价与摊薄均价偏离过大，请核对拆股或历史成交录入价"}
                                            >
                                              ⚠ 成本偏离核对
                                            </span>
                                          )}
                                          {hNews.length > 0 && (
                                            <span style={{ fontSize: "11px", padding: "1px 6px", borderRadius: "6px", background: "var(--bg-panel)", border: "1px solid var(--border-color)", color: "var(--text-muted)" }}>
                                              新闻 {hNews.length}
                                            </span>
                                          )}
                                        </div>
                                        <div style={{ fontSize: "11.5px", color: "var(--text-muted)", marginTop: "2px" }}>
                                          {(h.channels || []).join(" / ")} · 仓位 {h.weight_pct != null ? `${(h.weight_pct * 100).toFixed(1)}%` : "—"} · 摊薄均价 {fmtMoney(h.avg_cost)}
                                          {(h.is_zero_cost || (h.avg_cost != null && Number(h.avg_cost) <= 0)) && (
                                            <span style={{ color: "#16A34A", fontWeight: 600 }}>（已零成本/利润仓）</span>
                                          )}
                                          {h.need_breakeven_pct != null && !(h.is_zero_cost || (h.avg_cost != null && Number(h.avg_cost) <= 0)) && (
                                            <span style={{ color: "#D97706" }}>
                                              {" "}· 回本需 +{(h.need_breakeven_pct * 100).toFixed(1)}%{h.cost_anomaly ? " ⚠" : ""}
                                            </span>
                                          )}
                                        </div>
                                      </div>
                                    </div>

                                    <div className="font-mono" style={{ display: "flex", alignItems: "center", gap: "18px", fontSize: "12px", flexWrap: "wrap" }}>
                                      <div style={{ textAlign: "right" }}>
                                        <div style={{ fontSize: "11px", color: "var(--text-muted)" }}>常规收盘</div>
                                        <div>
                                          <strong>{fmtMoney(h.regular_close)}</strong>{" "}
                                          <span style={{ color: toneColor(h.regular_change_pct) }}>{fmtPct(h.regular_change_pct)}</span>
                                        </div>
                                      </div>
                                      <div style={{ textAlign: "right" }}>
                                        <div style={{ fontSize: "11px", color: "var(--text-muted)" }}>盘后最新</div>
                                        <div>
                                          <strong>{fmtMoney(h.after_hours_price)}</strong>{" "}
                                          <span style={{ color: toneColor(h.after_hours_change_pct) }}>{fmtPct(h.after_hours_change_pct)}</span>
                                        </div>
                                      </div>
                                      <div style={{ textAlign: "right", minWidth: "84px" }}>
                                        <div style={{ fontSize: "11px", color: "var(--text-muted)" }}>当日盈亏</div>
                                        <div style={{ fontSize: "13.5px", fontWeight: 700, color: toneColor(h.day_pnl) }}>
                                          {fmtMoney(h.day_pnl, true)}
                                        </div>
                                      </div>
                                    </div>
                                  </div>

                                  {isExpanded && (
                                  <div style={{ padding: "10px 14px 12px", borderTop: "1px solid var(--border-color)", display: "flex", flexDirection: "column", gap: "8px", background: "var(--bg-panel)" }}>
                                      <div style={{ fontSize: "12.5px", lineHeight: 1.6 }}>
                                        <strong style={{ color: "var(--brand)" }}>AI 异动归因：</strong>
                                        {reason || `当前持仓 ${h.quantity} 股，${Number(h.unrealized_pnl) < 0 ? "浮亏" : "浮盈"} ${fmtMoney(h.unrealized_pnl, true)}；可切换至「完整长文」查看全文点评。`}
                                      </div>
                                      {hNews.length > 0 ? (
                                        <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                                          {hNews.map((n, nIdx) => {
                                            const sent = n.sentiment || newsSentiments[n.title] || "中性";
                                            const st = sentimentStyle(sent);
                                            const displayTitle = n.zh_title || n.title;
                                            const hasLink = typeof n.url === "string" && /^https?:\/\//i.test(n.url);
                                            return (
                                              <div
                                                key={nIdx}
                                                style={{
                                                  display: "flex",
                                                  flexDirection: "column",
                                                  gap: "4px",
                                                  padding: "8px 10px",
                                                  borderRadius: "8px",
                                                  border: "1px solid var(--border-color)",
                                                  background: "var(--bg-app)",
                                                  fontSize: "12px",
                                                }}
                                                title={n.title && n.title !== displayTitle ? `原文：${n.title}` : undefined}
                                              >
                                                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "10px" }}>
                                                  <div style={{ display: "flex", alignItems: "flex-start", gap: "7px", minWidth: 0, flex: 1 }}>
                                                    <span style={{ fontSize: "11px", fontWeight: 600, padding: "1px 6px", borderRadius: "6px", background: st.bg, color: st.fg, flexShrink: 0, marginTop: "1px" }}>
                                                      {sent}
                                                    </span>
                                                    {hasLink ? (
                                                      <a
                                                        href={n.url}
                                                        target="_blank"
                                                        rel="noopener noreferrer"
                                                        style={{ fontWeight: 600, color: "var(--brand)", lineHeight: 1.45, textDecoration: "none" }}
                                                      >
                                                        {displayTitle} ↗
                                                      </a>
                                                    ) : (
                                                      <span style={{ fontWeight: 600, color: "var(--text-heading)", lineHeight: 1.45 }}>{displayTitle}</span>
                                                    )}
                                                  </div>
                                                  <span className="font-mono" style={{ fontSize: "11px", color: "var(--text-muted)", flexShrink: 0 }}>
                                                    {n.publisher} · {n.published_bj}
                                                  </span>
                                                </div>
                                                {n.summary && (
                                                  <div style={{ fontSize: "11.5px", color: "var(--text-muted)", lineHeight: 1.5, paddingLeft: "4px" }}>
                                                    摘要：{n.summary}
                                                  </div>
                                                )}
                                              </div>
                                            );
                                          })}
                                        </div>
                                      ) : (
                                        <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>近 36 小时无显著突发新闻。</div>
                                      )}
                                  </div>
                                  )}
                                </div>
                              );
                            })}
                          </div>
                        )}
                      </div>
                    </div>
                  )}

                  {/* TAB 2: 今日操作复盘 */}
                  {activeTab === "trades" && (() => {
                    const sidesBySym: Record<string, Set<string>> = {};
                    trades.forEach((t: any) => {
                      const sym = String(t.symbol || "").trim().toUpperCase();
                      const ns = normTradeSide(t.side);
                      if (sym && (ns === "BUY" || ns === "SELL")) {
                        if (!sidesBySym[sym]) sidesBySym[sym] = new Set();
                        sidesBySym[sym].add(ns);
                      }
                    });

                    let fbBuyCnt = 0;
                    let fbSellCnt = 0;
                    let fbBuyAmt = 0;
                    let fbSellAmt = 0;
                    let fbVsPnl = 0;
                    let fbVsCnt = 0;

                    const normTrades = trades.map((t: any) => {
                      const sym = String(t.symbol || "").trim().toUpperCase();
                      const ns = normTradeSide(t.side);
                      const isBuy = ns === "BUY";
                      const qty = t.quantity != null ? Number(t.quantity) : null;
                      let amt = t.amount != null ? Number(t.amount) : null;
                      let price = t.price != null ? Number(t.price) : null;
                      if ((price == null || price <= 0) && amt != null && qty != null && Math.abs(qty) > 0) {
                        price = Math.abs(amt) / Math.abs(qty);
                      }
                      if (amt == null && price != null && qty != null) {
                        amt = Math.abs(qty) * price;
                      }
                      const closeP = t.close_price != null ? Number(t.close_price) : null;
                      let vsPct = t.vs_close_pct != null ? Number(t.vs_close_pct) : null;
                      let vsPnl = t.vs_close_pnl != null ? Number(t.vs_close_pnl) : null;
                      if (closeP != null && price != null && price > 0) {
                        if (vsPct == null) {
                          vsPct = isBuy ? (closeP - price) / price : (price - closeP) / price;
                        }
                        if (vsPnl == null && qty != null) {
                          vsPnl = (isBuy ? closeP - price : price - closeP) * Math.abs(qty);
                        }
                      }
                      const isDayTrade = Boolean(t.is_day_trade) || (sidesBySym[sym]?.size || 0) >= 2;
                      const actionType = String(t.action_type || "").trim() || (isDayTrade ? "日内做T" : isBuy ? "买入" : "卖出");
                      if (isBuy) {
                        fbBuyCnt += 1;
                        if (amt != null) fbBuyAmt += Math.abs(amt);
                      } else if (ns === "SELL") {
                        fbSellCnt += 1;
                        if (amt != null) fbSellAmt += Math.abs(amt);
                      }
                      if (vsPnl != null) {
                        fbVsPnl += vsPnl;
                        fbVsCnt += 1;
                      }
                      return {
                        raw: t,
                        symbol: sym,
                        normSide: ns,
                        isBuy,
                        qty,
                        price,
                        amount: amt,
                        closePrice: closeP,
                        vsPct,
                        vsPnl,
                        isDayTrade,
                        actionType,
                        channel: String(t.channel || ""),
                      };
                    });

                    const tm = summary?.trades_metrics || {};
                    const bCnt = tm.buy_count ?? fbBuyCnt;
                    const bAmt = tm.buy_amount ?? fbBuyAmt;
                    const sCnt = tm.sell_count ?? fbSellCnt;
                    const sAmt = tm.sell_amount ?? fbSellAmt;
                    const netCf = tm.net_cash_flow ?? (fbSellAmt - fbBuyAmt);
                    const totVsPnl = "total_vs_close_pnl" in tm ? tm.total_vs_close_pnl : (fbVsCnt > 0 ? fbVsPnl : null);

                    const grouped: Record<string, typeof normTrades> = {};
                    normTrades.forEach((nt) => {
                      if (!grouped[nt.symbol]) grouped[nt.symbol] = [];
                      grouped[nt.symbol].push(nt);
                    });
                    const orderedGroups = Object.entries(grouped).sort(
                      (a, b) =>
                        b[1].reduce((s, x) => s + Number(x.amount || 0), 0) -
                        a[1].reduce((s, x) => s + Number(x.amount || 0), 0)
                    );

                    const dtPairMap: Record<string, any> = {};
                    (summary?.day_trade_pairs || []).forEach((p: any) => {
                      if (p?.symbol) dtPairMap[String(p.symbol).trim().toUpperCase()] = p;
                    });

                    const reviews: any[] = structured?.trade_reviews || [];
                    return (
                      <div style={{ display: "flex", flexDirection: "column", gap: "10px" }}>
                        <div
                          style={{
                            borderRadius: "8px",
                            border: "1px solid rgba(37,99,235,0.28)",
                            borderLeft: "3px solid #2563EB",
                            background: "var(--brand-selected)",
                            padding: "10px 12px",
                            display: "flex",
                            flexDirection: "column",
                            gap: "7px",
                          }}
                        >
                          {normTrades.length > 0 && (
                            <div className="font-mono" style={{ display: "flex", flexWrap: "wrap", gap: "6px", fontSize: "11px" }}>
                              <span style={{ padding: "2px 8px", borderRadius: "999px", background: "rgba(22,163,74,0.14)", color: "#15803D", fontWeight: 600 }}>
                                买入 {bCnt} 笔 {fmtMoney(bAmt)}
                              </span>
                              <span style={{ padding: "2px 8px", borderRadius: "999px", background: "rgba(220,38,38,0.14)", color: "#DC2626", fontWeight: 600 }}>
                                卖出 {sCnt} 笔 {fmtMoney(sAmt)}
                              </span>
                              <span style={{ padding: "2px 8px", borderRadius: "999px", background: "var(--bg-panel)", color: "var(--text-main)", border: "1px solid var(--border-color)", fontWeight: 600 }}>
                                {Number(netCf || 0) >= 0 ? `净回笼 ${fmtMoney(Math.abs(Number(netCf || 0)))}` : `净投入 ${fmtMoney(Math.abs(Number(netCf || 0)))}`}
                              </span>
                              {totVsPnl != null && (
                                <span
                                  style={{
                                    padding: "2px 8px",
                                    borderRadius: "999px",
                                    background: Number(totVsPnl) >= 0 ? "rgba(22,163,74,0.14)" : "rgba(220,38,38,0.14)",
                                    color: Number(totVsPnl) >= 0 ? "#15803D" : "#DC2626",
                                    fontWeight: 600,
                                  }}
                                >
                                  相对收盘择时 {fmtMoney(Number(totVsPnl), true)}
                                </span>
                              )}
                            </div>
                          )}
                          <div style={{ fontSize: "12.5px", lineHeight: 1.6, color: "var(--text-main)" }}>
                            <strong>今日操作总评：</strong>
                            {structured?.trades_summary || "暂无操作点评。"}
                          </div>
                        </div>

                        {normTrades.length === 0 ? (
                          <div style={{ padding: "24px", textAlign: "center", fontSize: "12.5px", color: "var(--text-muted)", border: "1px dashed var(--border-color)", borderRadius: "10px" }}>
                            该交易日无真实成交记录
                          </div>
                        ) : (
                          orderedGroups.map(([sym, items]) => {
                            const isDtGroup = items.some((x) => x.isDayTrade);
                            let mainStat = "";
                            let cfStat = "";
                            let qtyStr = "—";
                            let dtFg = "var(--text-muted)";
                            let dtBg = "var(--bg-panel)";
                            let dtBd = "var(--border-color)";
                            if (isDtGroup) {
                              const pairObj = dtPairMap[sym];
                              let pairedQty: number | null = null;
                              let pairPnl: number | null = null;
                              let pairPct: number | null = null;
                              let closeP: number | null = null;
                              let hasPrior = false;
                              let holdPnl: number | null = null;
                              let withTPnl: number | null = null;
                              let onlyBuyPnl: number | null = null;

                              if (pairObj) {
                                pairedQty = pairObj.paired_qty != null ? Number(pairObj.paired_qty) : null;
                                pairPnl = pairObj.pair_pnl != null ? Number(pairObj.pair_pnl) : null;
                                pairPct = pairObj.pair_pnl_pct != null ? Number(pairObj.pair_pnl_pct) : null;
                                closeP = pairObj.close_price != null ? Number(pairObj.close_price) : null;
                                hasPrior = Boolean(pairObj.has_prior_position);
                                holdPnl = pairObj.hold_unchanged_pnl != null ? Number(pairObj.hold_unchanged_pnl) : null;
                                withTPnl = pairObj.with_t_total_pnl != null ? Number(pairObj.with_t_total_pnl) : null;
                                onlyBuyPnl = pairObj.only_buy_to_close_pnl != null ? Number(pairObj.only_buy_to_close_pnl) : null;
                              } else {
                                const buys = items.filter((x) => x.isBuy && x.price != null && x.qty != null);
                                const sells = items.filter((x) => !x.isBuy && x.price != null && x.qty != null);
                                if (buys.length > 0 && sells.length > 0) {
                                  const bQty = buys.reduce((s, x) => s + Math.abs(Number(x.qty)), 0);
                                  const sQty = sells.reduce((s, x) => s + Math.abs(Number(x.qty)), 0);
                                  const bAvg = bQty > 0 ? buys.reduce((s, x) => s + Math.abs(Number(x.qty)) * Number(x.price), 0) / bQty : 0;
                                  const sAvg = sQty > 0 ? sells.reduce((s, x) => s + Math.abs(Number(x.qty)) * Number(x.price), 0) / sQty : 0;
                                  closeP = items.find((x) => x.closePrice != null)?.closePrice ?? null;
                                  if (bAvg > 0 && sAvg > 0) {
                                    pairedQty = Math.min(bQty, sQty);
                                    pairPct = (sAvg - bAvg) / bAvg;
                                    pairPnl = (sAvg - bAvg) * pairedQty;
                                    if (closeP != null) {
                                      onlyBuyPnl = (closeP - bAvg) * bQty;
                                    }
                                  }
                                }
                              }

                              if (pairedQty != null) {
                                qtyStr = Number.isInteger(pairedQty) ? String(pairedQty) : String(Number(pairedQty.toFixed(4)));
                              }
                              if (pairPnl != null) {
                                if (pairPnl < 0) {
                                  dtFg = "#DC2626";
                                  dtBg = "rgba(220,38,38,0.10)";
                                  dtBd = "rgba(220,38,38,0.28)";
                                  mainStat = ` · 做T实亏 ${fmtMoney(pairPnl, true)} (${fmtPct(pairPct)})`;
                                } else if (pairPnl > 0) {
                                  dtFg = "#15803D";
                                  dtBg = "rgba(22,163,74,0.10)";
                                  dtBd = "rgba(22,163,74,0.28)";
                                  mainStat = ` · 做T实盈 ${fmtMoney(pairPnl, true)} (${fmtPct(pairPct)})`;
                                } else {
                                  mainStat = ` · 做T持平 ${fmtMoney(pairPnl, true)} (${fmtPct(pairPct)})`;
                                }
                              }
                              if (hasPrior && holdPnl != null && withTPnl != null && closeP != null) {
                                cfStat = `  |  若不做T(按收盘 ${fmtMoney(closeP)})：${fmtMoney(holdPnl, true)} → 做T后 ${fmtMoney(withTPnl, true)}`;
                              } else if (pairPnl != null) {
                                cfStat = "  |  若完全不动 $0.00";
                                if (closeP != null && onlyBuyPnl != null) {
                                  cfStat += ` · 若只买不卖至收盘 ${fmtMoney(closeP)}：${fmtMoney(onlyBuyPnl, true)}`;
                                }
                              }
                            }
                            const sortedItems = [...items].sort((a, b) =>
                              a.isBuy !== b.isBuy ? (a.isBuy ? -1 : 1) : Number(b.amount || 0) - Number(a.amount || 0)
                            );
                            return (
                              <div key={sym} style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
                                {isDtGroup && (
                                  <div
                                    className="font-mono"
                                    style={{
                                      fontSize: "11.5px",
                                      fontWeight: 700,
                                      lineHeight: 1.5,
                                      color: dtFg,
                                      background: dtBg,
                                      border: `1px solid ${dtBd}`,
                                      borderRadius: "6px",
                                      padding: "5px 10px",
                                    }}
                                  >
                                    ⇄ {sym} · 日内做T ({qtyStr}股){mainStat}{cfStat}
                                  </div>
                                )}
                                {sortedItems.map((nt, idx) => {
                                  const review = matchTradeReview(reviews, sym, nt.normSide);
                                  const diffPct = nt.vsPct;
                                  return (
                                    <div
                                      key={idx}
                                      style={{
                                        borderRadius: "10px",
                                        border: "1px solid var(--border-color)",
                                        background: "var(--bg-app)",
                                        padding: "12px 14px",
                                        display: "flex",
                                        flexDirection: "column",
                                        gap: "8px",
                                      }}
                                    >
                                      <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", gap: "12px", flexWrap: "wrap" }}>
                                        <div style={{ display: "flex", flexDirection: "column", gap: "4px" }}>
                                          <div style={{ display: "flex", alignItems: "center", gap: "7px", flexWrap: "wrap" }}>
                                            <span
                                              style={{
                                                fontSize: "11px",
                                                fontWeight: 700,
                                                padding: "2px 8px",
                                                borderRadius: "999px",
                                                background: nt.isBuy ? "rgba(22,163,74,0.14)" : "rgba(220,38,38,0.14)",
                                                color: nt.isBuy ? "#15803D" : "#DC2626",
                                              }}
                                            >
                                              {nt.isBuy ? "买入" : "卖出"}
                                            </span>
                                            <span className="font-mono" style={{ fontSize: "14px", fontWeight: 700, color: "var(--text-heading)" }}>
                                              {sym}
                                            </span>
                                            <span
                                              style={{
                                                fontSize: "11px",
                                                fontWeight: 600,
                                                padding: "2px 8px",
                                                borderRadius: "999px",
                                                background: nt.actionType === "日内做T" ? "rgba(109,40,217,0.12)" : "var(--bg-panel)",
                                                color: nt.actionType === "日内做T" ? "#6D28D9" : "var(--text-muted)",
                                                border: "1px solid var(--border-color)",
                                              }}
                                            >
                                              {nt.actionType}
                                            </span>
                                          </div>
                                          <div style={{ fontSize: "12px", color: "var(--text-muted)" }}>
                                            {nt.channel || "未知渠道"} · {nt.qty != null ? nt.qty.toLocaleString("en-US") : "—"} 股
                                          </div>
                                        </div>

                                        <div style={{ display: "flex", flexDirection: "column", alignItems: "flex-end", gap: "3px" }}>
                                          <div className="font-mono" style={{ fontSize: "15px", fontWeight: 700, color: "var(--text-heading)" }}>
                                            {fmtMoney(nt.amount)}
                                          </div>
                                          <div className="font-mono" style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                                            均价 {fmtMoney(nt.price)} · 收盘 {fmtMoney(nt.closePrice)}
                                          </div>
                                          {(diffPct != null || review?.verdict) && (() => {
                                            const vTxt = String(review?.verdict || "").trim();
                                            const vTone = String(review?.tone || "neutral").trim().toLowerCase();
                                            const vBg =
                                              vTone === "success"
                                                ? "rgba(22,163,74,0.14)"
                                                : vTone === "warning" || vTone === "error"
                                                  ? "rgba(220,38,38,0.14)"
                                                  : "var(--bg-panel)";
                                            const vFg =
                                              vTone === "success"
                                                ? "#15803D"
                                                : vTone === "warning" || vTone === "error"
                                                  ? "#DC2626"
                                                  : "var(--text-muted)";
                                            return (
                                              <div className="font-mono" style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap", justifyContent: "flex-end" }}>
                                                {vTxt && (
                                                  <span
                                                    style={{
                                                      fontSize: "11px",
                                                      fontWeight: 600,
                                                      padding: "2px 8px",
                                                      borderRadius: "999px",
                                                      background: vBg,
                                                      color: vFg,
                                                    }}
                                                  >
                                                    {vTxt}
                                                  </span>
                                                )}
                                                {nt.isDayTrade ? (
                                                  diffPct != null && (
                                                    <span style={{ fontSize: "11px", color: "var(--text-muted)" }}>
                                                      较收盘 {fmtPct(diffPct)}
                                                    </span>
                                                  )
                                                ) : (
                                                  diffPct != null && (
                                                    <span
                                                      style={{
                                                        fontSize: "11px",
                                                        fontWeight: 600,
                                                        padding: "2px 8px",
                                                        borderRadius: "999px",
                                                        background: diffPct >= 0 ? "rgba(22,163,74,0.14)" : "rgba(220,38,38,0.14)",
                                                        color: diffPct >= 0 ? "#15803D" : "#DC2626",
                                                      }}
                                                    >
                                                      较收盘 {fmtPct(diffPct)}
                                                      {nt.vsPnl != null ? ` (${fmtMoney(nt.vsPnl, true)})` : ""}
                                                    </span>
                                                  )
                                                )}
                                              </div>
                                            );
                                          })()}
                                        </div>
                                      </div>

                                      {review?.comment && (
                                        <div
                                          style={{
                                            fontSize: "12.5px",
                                            color: "var(--text-muted)",
                                            lineHeight: 1.6,
                                            paddingTop: "6px",
                                            borderTop: "1px solid var(--border-color)",
                                          }}
                                        >
                                          <strong style={{ color: "var(--text-main)" }}>AI 点评：</strong>
                                          {review.comment}
                                        </div>
                                      )}
                                    </div>
                                  );
                                })}
                              </div>
                            );
                          })
                        )}
                      </div>
                    );
                  })()}

                  {/* TAB 3: 突发新闻情报 */}
                  {activeTab === "news" && (
                    <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
                      {allNewsFeed.length === 0 ? (
                        <div style={{ padding: "24px", textAlign: "center", fontSize: "12.5px", color: "var(--text-muted)", border: "1px dashed var(--border-color)", borderRadius: "10px" }}>
                          近 36 小时未抓取到持仓/交易标的的显著突发新闻
                        </div>
                      ) : (
                        allNewsFeed.map((n, idx) => {
                          const st = sentimentStyle(n.sentiment);
                          const displayTitle = n.zh_title || n.title;
                          return (
                            <div
                              key={idx}
                              style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "11px 14px", display: "flex", flexDirection: "column", gap: "5px" }}
                              title={n.title && n.title !== displayTitle ? `原文：${n.title}` : undefined}
                            >
                              <div style={{ display: "flex", alignItems: "center", gap: "8px", flexWrap: "wrap" }}>
                                <span className="font-mono" style={{ fontSize: "11.5px", fontWeight: 700, padding: "1px 7px", borderRadius: "6px", background: "var(--brand-selected)", color: "var(--brand)" }}>
                                  {n.symbol}
                                </span>
                                <span style={{ fontSize: "11px", fontWeight: 600, padding: "1px 7px", borderRadius: "6px", background: st.bg, color: st.fg }}>
                                  {n.sentiment}
                                </span>
                                <span className="font-mono" style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                                  {n.publisher} · {n.published_bj}
                                </span>
                              </div>
                              <div style={{ fontSize: "13px", fontWeight: 600, color: "var(--text-heading)", lineHeight: 1.5 }}>
                                {typeof n.url === "string" && /^https?:\/\//i.test(n.url) ? (
                                  <a
                                    href={n.url}
                                    target="_blank"
                                    rel="noopener noreferrer"
                                    style={{ color: "var(--brand)", textDecoration: "none" }}
                                  >
                                    {displayTitle} ↗
                                  </a>
                                ) : (
                                  displayTitle
                                )}
                              </div>
                              {n.summary && (
                                <div style={{ fontSize: "12px", color: "var(--text-muted)", lineHeight: 1.55 }}>
                                  核心影响：{n.summary}
                                </div>
                              )}
                            </div>
                          );
                        })
                      )}
                    </div>
                  )}

                  {/* TAB 4: 完整长文 Markdown */}
                  {activeTab === "markdown" && (
                    <div style={{ fontSize: "13.5px", lineHeight: 1.75, color: "var(--text-main)" }}>
                      <MarkdownBlock text={detail.markdown || ""} />
                    </div>
                  )}
                </div>
              </div>

              {/* 3. 底部带上下文追问条 + 历史追问回答 */}
              <div className="card-panel" style={{ padding: "14px 16px", display: "flex", flexDirection: "column", gap: "10px" }}>
                <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", flexWrap: "wrap", gap: "8px" }}>
                  <span style={{ fontSize: "12px", fontWeight: 700, color: "var(--text-muted)" }}>
                    基于这份盘后日报继续追问 Gemini
                  </span>
                  <div style={{ display: "flex", flexWrap: "wrap", gap: "6px" }}>
                    {followups.map((q, idx) => (
                      <button
                        key={idx}
                        type="button"
                        disabled={followupLoading}
                        onClick={() => handleSendFollowup(q)}
                        style={{
                          fontSize: "11.5px",
                          padding: "4px 10px",
                          borderRadius: "999px",
                          border: "1px solid var(--border-color)",
                          background: "var(--bg-app)",
                          color: "var(--text-main)",
                          cursor: followupLoading ? "not-allowed" : "pointer",
                        }}
                      >
                        {q}
                      </button>
                    ))}
                  </div>
                </div>

                <div style={{ display: "flex", gap: "8px", alignItems: "center" }}>
                  <input
                    type="text"
                    className="input-control"
                    value={followupInput}
                    onChange={(e) => setFollowupInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter") handleSendFollowup();
                    }}
                    disabled={followupLoading}
                    placeholder="输入想基于这份盘后日报继续追问的问题（自动携带今日快照上下文）..."
                    style={{ flex: 1, fontSize: "12.5px", padding: "7px 11px" }}
                  />
                  <button
                    type="button"
                    className="btn btn-primary"
                    disabled={followupLoading || !followupInput.trim()}
                    onClick={() => handleSendFollowup()}
                    style={{ padding: "7px 14px", fontSize: "12.5px", display: "inline-flex", alignItems: "center", gap: "5px", fontWeight: 600 }}
                  >
                    <Send size={13} />
                    {followupLoading ? "思考中..." : "追问 Gemini"}
                  </button>
                </div>

                {followupsHistory.length > 0 && (
                  <div style={{ display: "flex", flexDirection: "column", gap: "10px", marginTop: "4px", borderTop: "1px solid var(--border-color)", paddingTop: "10px" }}>
                    {followupsHistory.map((item, idx) => (
                      <div key={idx} style={{ borderRadius: "8px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "10px 12px", display: "flex", flexDirection: "column", gap: "6px" }}>
                        <div style={{ display: "flex", justifyContent: "space-between", fontSize: "12px", fontWeight: 700, color: "var(--brand)" }}>
                          <span>问：{item.question}</span>
                          <span className="font-mono" style={{ fontSize: "11px", color: "var(--text-muted)", fontWeight: 400 }}>{item.time_str || ""}</span>
                        </div>
                        <div style={{ fontSize: "13px", lineHeight: 1.65 }}>
                          <MarkdownBlock text={item.answer || ""} />
                        </div>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </>
          )}
        </div>
      </div>
        </div>
      )}
      <ReportEmailModal open={emailModalOpen} onClose={() => setEmailModalOpen(false)} />
    </div>
  );
};
