import React, { useEffect, useMemo, useRef, useState } from "react";
import {
  Calendar,
  Check,
  Copy,
  Mail,
  RefreshCw,
  Send,
  Sparkles,
  Trash2,
  User,
} from "lucide-react";
import { api } from "../api/client";
import { MarkdownBlock } from "./AiViews";

interface MonthlySummaryItem {
  id: string;
  month: string;
  as_of_date?: string;
  is_month_to_date?: boolean;
  person_key: string;
  person_name: string;
  generated_at: string;
  trigger: string;
  provider: string;
  model: string;
  month_pnl?: number | null;
  month_return_pct?: number | null;
  max_drawdown_pct?: number | null;
  win_rate?: number | null;
  trade_count: number;
  end_leverage_pct?: number | null;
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

const DEFAULT_MONTHLY_MODEL = "gemini-4-neon-high";
const DEFAULT_MODELS: AgyModelOption[] = [
  { id: "gemini-4-neon-high", label: "gemini-4-neon-high (推荐 · 深度复盘)" },
  { id: "gemini-4-neon", label: "gemini-4-neon (快速)" },
];

function fmtMoney(v: number | null | undefined, signed = false): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  const num = Number(v);
  const abs = Math.abs(num).toLocaleString("en-US", {
    minimumFractionDigits: 2,
    maximumFractionDigits: 2,
  });
  if (signed) return num > 0 ? `+$${abs}` : num < 0 ? `-$${abs}` : `$${abs}`;
  return num < 0 ? `-$${abs}` : `$${abs}`;
}

function fmtPct(v: number | null | undefined, signed = true): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "—";
  const pct = Number(v) * 100;
  const sign = signed && pct > 0 ? "+" : "";
  return `${sign}${pct.toFixed(2)}%`;
}

function toneColor(v: number | null | undefined): string {
  if (v === null || v === undefined || Number.isNaN(Number(v))) return "var(--text-muted)";
  if (Number(v) > 0) return "#16A34A";
  if (Number(v) < 0) return "#DC2626";
  return "var(--text-muted)";
}

function regimeStyle(tone?: string) {
  if (tone === "success") return { color: "#15803D", bg: "#DCFCE7", border: "#BBF7D0" };
  if (tone === "error") return { color: "#B91C1C", bg: "#FEE2E2", border: "#FECACA" };
  return { color: "#B45309", bg: "#FEF3C7", border: "#FDE68A" };
}

interface MonthlyReviewPanelProps {
  personId?: number | null;
  onPersonChange?: (pid: number | null) => void;
}

export const MonthlyReviewPanel: React.FC<MonthlyReviewPanelProps> = ({
  personId,
  onPersonChange,
}) => {
  const [reports, setReports] = useState<MonthlySummaryItem[]>([]);
  const [personOptions, setPersonOptions] = useState<PersonOption[]>([
    { key: "个人", label: "个人" },
    { key: "ALL", label: "全部人员" },
  ]);
  const [isIsolated, setIsIsolated] = useState(false);
  const [canSync, setCanSync] = useState(false);

  const [filterPerson, setFilterPerson] = useState<string>("");
  const [genPerson, setGenPerson] = useState<string>("个人");
  const [genMonth, setGenMonth] = useState<string>("");
  const [models, setModels] = useState<AgyModelOption[]>(DEFAULT_MODELS);
  const [selectedModel, setSelectedModel] = useState<string>(DEFAULT_MONTHLY_MODEL);

  const [selectedId, setSelectedId] = useState<string>("");
  const [detail, setDetail] = useState<any>(null);
  const [loadingList, setLoadingList] = useState(false);
  const [loadingDetail, setLoadingDetail] = useState(false);
  const [generating, setGenerating] = useState(false);
  const [elapsedSec, setElapsedSec] = useState(0);
  const [errorMsg, setErrorMsg] = useState("");
  const [copied, setCopied] = useState(false);
  const [sendingEmail, setSendingEmail] = useState(false);
  const [deleting, setDeleting] = useState(false);

  const [activeTab, setActiveTab] = useState<"overview" | "discipline" | "rhythm" | "markdown">("overview");
  const [contribFilter, setContribFilter] = useState<"all" | "up" | "down" | "cleared" | "lev">("all");
  const [contribSort, setContribSort] = useState<"month_pnl" | "weight" | "change">("month_pnl");
  const [expandedSyms, setExpandedSyms] = useState<string[]>([]);
  const [prevReviewExpanded, setPrevReviewExpanded] = useState<boolean>(false);
  const [manageMode, setManageMode] = useState<boolean>(false);
  const [selectedReportIds, setSelectedReportIds] = useState<string[]>([]);
  const [checkedIds, setCheckedIds] = useState<string[]>([]);
  const [followupInput, setFollowupInput] = useState("");
  const [followupLoading, setFollowupLoading] = useState(false);
  const followupSectionRef = useRef<HTMLDivElement | null>(null);
  const followupInputRef = useRef<HTMLInputElement | null>(null);

  const loadList = (personFilter = filterPerson, preferId?: string) => {
    setLoadingList(true);
    api
      .aiMonthlyReviewReports(personFilter || undefined)
      .then((d: any) => {
        const list: MonthlySummaryItem[] = d?.reports || [];
        setReports(list);
        if (Array.isArray(d?.person_options) && d.person_options.length > 0) {
          setPersonOptions(d.person_options);
          if (d.is_isolated) {
            setGenPerson(d.person_options[0].key);
          }
        }
        setIsIsolated(Boolean(d?.is_isolated));
        setCanSync(Boolean(d?.can_sync));
        if (!genMonth && d?.default_month) {
          setGenMonth(d.default_month);
        }
        const targetId =
          preferId && list.some((r) => r.id === preferId)
            ? preferId
            : selectedId && list.some((r) => r.id === selectedId)
              ? selectedId
              : list[0]?.id || "";
        setSelectedId(targetId);
        if (!targetId) setDetail(null);
      })
      .catch((err: any) => {
        setErrorMsg(err?.message || "加载月度复盘列表失败");
      })
      .finally(() => setLoadingList(false));
  };

  useEffect(() => {
    loadList("");
    api
      .aiAgyModels(false)
      .then((res: any) => {
        const list: AgyModelOption[] = res?.models || [];
        if (list.length > 0) {
          setModels(list);
          if (list.some((m) => m.id === DEFAULT_MONTHLY_MODEL)) {
            setSelectedModel(DEFAULT_MONTHLY_MODEL);
          } else {
            setSelectedModel(list[0].id);
          }
        }
      })
      .catch(() => {});
  }, []);

  useEffect(() => {
    if (isIsolated || !personOptions.length) return;
    if (personId == null) {
      setGenPerson("ALL");
    } else {
      const matched = personOptions.find((o) => o.id === personId);
      if (matched) setGenPerson(matched.key);
    }
  }, [personId, personOptions, isIsolated]);

  useEffect(() => {
    if (!selectedId) {
      setDetail(null);
      return;
    }
    setLoadingDetail(true);
    setErrorMsg("");
    api
      .aiMonthlyReviewDetail(selectedId)
      .then((res: any) => {
        const rep = res?.report || null;
        setDetail(rep);
        setCheckedIds(Array.isArray(rep?.checked_ids) ? rep.checked_ids : []);
        const contribs: any[] = rep?.snapshot?.symbol_contributions || [];
        setExpandedSyms(contribs.slice(0, 5).map((c) => String(c.symbol || "")));
        setPrevReviewExpanded(false);
      })
      .catch((err: any) => {
        setErrorMsg(err?.message || "读取月度复盘详情失败");
      })
      .finally(() => setLoadingDetail(false));
  }, [selectedId]);

  const handleGenerate = async () => {
    if (generating) return;
    setGenerating(true);
    setElapsedSec(0);
    setErrorMsg("");
    const timer = window.setInterval(() => setElapsedSec((s) => s + 1), 1000);
    try {
      const res: any = await api.aiMonthlyReviewGenerate({
        month: genMonth || undefined,
        person: genPerson,
        run_sync: canSync,
        provider: "gemini",
        model: selectedModel,
        async: true,
      });
      const taskId = res?.task_id;
      if (!taskId && res?.report) {
        const rep = res.report;
        setDetail(rep);
        setSelectedId(rep.id);
        loadList(filterPerson, rep.id);
        return;
      }
      if (taskId) {
        let done = false;
        while (!done) {
          await new Promise((r) => setTimeout(r, 1800));
          const poll: any = await api.aiMonthlyReviewTaskStatus(taskId);
          const task = poll?.task || {};
          if (task.status === "done") {
            done = true;
            const rep = task.report;
            if (rep) {
              setDetail(rep);
              setSelectedId(rep.id);
              loadList(filterPerson, rep.id);
            } else {
              loadList(filterPerson);
            }
          } else if (task.status === "error") {
            done = true;
            setErrorMsg(task.error || "生成月度复盘失败");
          }
        }
      }
    } catch (err: any) {
      setErrorMsg(err?.message || "生成月度复盘失败");
    } finally {
      window.clearInterval(timer);
      setGenerating(false);
    }
  };

  const handleDeleteOne = async (rid: string) => {
    if (!rid || deleting) return;
    if (!window.confirm(`确定删除月报存档 ${rid} 吗？`)) return;
    setDeleting(true);
    try {
      await api.aiMonthlyReviewDelete(rid);
      loadList(filterPerson);
    } catch (err: any) {
      setErrorMsg(err?.message || "删除失败");
    } finally {
      setDeleting(false);
    }
  };

  const handleBatchDelete = async () => {
    if (selectedReportIds.length === 0 || deleting) return;
    if (!window.confirm(`确定删除选中的 ${selectedReportIds.length} 份历史月报存档吗？`)) return;
    setDeleting(true);
    try {
      await api.aiMonthlyReviewBatchDelete(selectedReportIds);
      setSelectedReportIds([]);
      setManageMode(false);
      loadList(filterPerson);
    } catch (err: any) {
      setErrorMsg(err?.message || "批量删除失败");
    } finally {
      setDeleting(false);
    }
  };

  const handleToggleChecklist = async (cid: string) => {
    if (!detail?.id) return;
    const next = checkedIds.includes(cid) ? checkedIds.filter((x) => x !== cid) : [...checkedIds, cid];
    setCheckedIds(next);
    try {
      await api.aiMonthlyReviewSaveChecklist(detail.id, next);
    } catch {}
  };

  const handleSendFollowup = async (preset?: string) => {
    if (!detail?.id || followupLoading) return;
    const q = (preset ?? followupInput).trim();
    if (!q) return;
    setFollowupInput("");
    setFollowupLoading(true);
    setErrorMsg("");
    try {
      const res: any = await api.aiMonthlyReviewFollowup(detail.id, q, selectedModel, "gemini");
      setDetail((prev: any) =>
        prev ? { ...prev, followups_history: res?.followups_history || prev.followups_history || [] } : prev
      );
    } catch (err: any) {
      setErrorMsg(err?.message || "追问失败");
    } finally {
      setFollowupLoading(false);
    }
  };

  const handleCopy = () => {
    if (!detail?.markdown) return;
    navigator.clipboard?.writeText(String(detail.markdown));
    setCopied(true);
    window.setTimeout(() => setCopied(false), 1600);
  };

  const handleSendEmail = async () => {
    if (!detail?.id || sendingEmail) return;
    setSendingEmail(true);
    setErrorMsg("");
    try {
      const res: any = await api.aiMonthlyReviewSendEmail(detail.id);
      if (res?.email_status) {
        setDetail((prev: any) => (prev ? { ...prev, email_status: res.email_status } : prev));
      }
    } catch (err: any) {
      setErrorMsg(err?.message || "发送月报邮件失败");
    } finally {
      setSendingEmail(false);
    }
  };

  const snap = detail?.snapshot || {};
  const s = snap?.summary || {};
  const bm = snap?.market_benchmarks || {};
  const exp = snap?.exposure_breakdown || {};
  const structured = detail?.structured || {};
  const triggeredAlerts: any[] = Array.isArray(snap?.triggered_alerts) ? snap.triggered_alerts : [];
  const upcomingEvents = snap?.upcoming_events || {};
  const risks: any[] = structured?.risks || [];
  const checklist: any[] = structured?.checklist || [];
  const prevReview = structured?.prev_checklist_review || null;
  const moverReasons: Record<string, string> = structured?.mover_reasons || {};
  const disciplinePoints: any[] = structured?.discipline_points || [];
  const followups: string[] = structured?.followups || [];
  const followupsHistory: any[] = detail?.followups_history || [];

  const filteredContribs = useMemo(() => {
    let list: any[] = Array.isArray(snap?.symbol_contributions) ? [...snap.symbol_contributions] : [];
    if (contribFilter === "up") list = list.filter((c) => Number(c.month_pnl || 0) > 0);
    else if (contribFilter === "down") list = list.filter((c) => Number(c.month_pnl || 0) < 0);
    else if (contribFilter === "cleared") list = list.filter((c) => Boolean(c.is_cleared));
    else if (contribFilter === "lev") list = list.filter((c) => Boolean(c.is_leveraged));

    if (contribSort === "weight") {
      list.sort((a, b) => Number(b.end_weight_pct || 0) - Number(a.end_weight_pct || 0));
    } else if (contribSort === "change") {
      list.sort((a, b) => Math.abs(Number(b.month_return_pct || 0)) - Math.abs(Number(a.month_return_pct || 0)));
    } else {
      list.sort((a, b) => Math.abs(Number(b.month_pnl || 0)) - Math.abs(Number(a.month_pnl || 0)));
    }
    return list;
  }, [snap?.symbol_contributions, contribFilter, contribSort]);

  const levPctNum = s.end_leverage_pct != null ? Number(s.end_leverage_pct) * 100 : 0;
  const regStyle = regimeStyle(structured?.regime?.tone);
  const doneClCount = checklist.filter((c) => checkedIds.includes(c.id)).length;

  return (
    <div style={{ display: "flex", flexDirection: "column", height: "100%", gap: "12px", minHeight: 0 }}>
      {/* 顶部控制栏 */}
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
            <span>复盘月份</span>
            <input
              type="month"
              className="input-control"
              value={genMonth}
              onChange={(e) => setGenMonth(e.target.value)}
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
              style={{ fontSize: "12px", padding: "4px 8px", minWidth: "104px" }}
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
              style={{ fontSize: "12px", padding: "4px 8px", minWidth: "180px" }}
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
            {generating ? `正在生成月报 (${elapsedSec}s)...` : "生成 / 重算月报"}
          </button>
        </div>
      </div>

      {errorMsg && (
        <div
          style={{
            padding: "8px 12px",
            borderRadius: "8px",
            border: "1px solid #FECACA",
            background: "#FEF2F2",
            color: "#B91C1C",
            fontSize: "12px",
          }}
        >
          {errorMsg}
        </div>
      )}

      {/* 主体左右双栏 */}
      <div style={{ display: "flex", gap: "12px", flex: 1, minHeight: 0 }}>
        {/* 左侧存档列表 */}
        <div
          className="card-panel"
          style={{
            width: "242px",
            flexShrink: 0,
            display: "flex",
            flexDirection: "column",
            padding: "12px",
            gap: "8px",
            minHeight: 0,
          }}
        >
          <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "6px" }}>
            <strong style={{ fontSize: "13px", color: "var(--text-heading)" }}>历史月报存档</strong>
            <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
              <span style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>{reports.length} 份</span>
              <button
                className="btn"
                onClick={() => {
                  setManageMode((v) => !v);
                  setSelectedReportIds([]);
                }}
                style={{ fontSize: "11px", padding: "2px 7px" }}
              >
                {manageMode ? "退出" : "管理"}
              </button>
            </div>
          </div>

          {!isIsolated && (
            <div style={{ display: "flex", gap: "4px", flexWrap: "wrap" }}>
              {[
                { key: "", label: "全部" },
                { key: "个人", label: "个人" },
                { key: "ALL", label: "全部人员" },
              ].map((p) => (
                <button
                  key={p.key || "all"}
                  onClick={() => {
                    setFilterPerson(p.key);
                    loadList(p.key);
                  }}
                  style={{
                    fontSize: "11px",
                    padding: "2px 8px",
                    borderRadius: "999px",
                    border: filterPerson === p.key ? "1px solid #2563EB" : "1px solid var(--border-color)",
                    background: filterPerson === p.key ? "rgba(37,99,235,0.1)" : "transparent",
                    color: filterPerson === p.key ? "#2563EB" : "var(--text-muted)",
                    fontWeight: filterPerson === p.key ? 600 : 400,
                    cursor: "pointer",
                  }}
                >
                  {p.label}
                </button>
              ))}
            </div>
          )}

          <div style={{ flex: 1, overflowY: "auto", display: "flex", flexDirection: "column", gap: "6px", minHeight: 0 }}>
            {reports.length === 0 ? (
              <div style={{ fontSize: "12px", color: "var(--text-muted)", padding: "12px 4px" }}>
                暂无历史月报。选择月份后点击右上角「生成 / 重算月报」即可生成。
              </div>
            ) : (
              reports.map((r) => {
                const active = r.id === selectedId;
                const checked = selectedReportIds.includes(r.id);
                return (
                  <div
                    key={r.id}
                    onClick={() => {
                      if (manageMode) {
                        setSelectedReportIds((prev) =>
                          prev.includes(r.id) ? prev.filter((x) => x !== r.id) : [...prev, r.id]
                        );
                      } else {
                        setSelectedId(r.id);
                      }
                    }}
                    style={{
                      borderRadius: "8px",
                      border: active ? "1px solid #2563EB" : "1px solid var(--border-color)",
                      background: active ? "rgba(37,99,235,0.07)" : "var(--bg-app)",
                      padding: "8px 9px",
                      cursor: "pointer",
                      display: "flex",
                      alignItems: "flex-start",
                      gap: "6px",
                    }}
                  >
                    {manageMode && (
                      <input type="checkbox" checked={checked} readOnly style={{ marginTop: "2px" }} />
                    )}
                    <div style={{ flex: 1, minWidth: 0 }}>
                      <div style={{ fontSize: "12px", fontWeight: 700, color: "var(--text-heading)" }}>
                        {r.month} · {r.person_name} [{r.trigger === "auto" ? "自动" : "手动"}
                        {r.is_month_to_date ? "·进度" : ""}]
                      </div>
                      <div className="font-mono" style={{ fontSize: "11px", marginTop: "2px", color: toneColor(r.month_pnl), fontWeight: 600 }}>
                        月盈亏：{fmtMoney(r.month_pnl, true)} ({fmtPct(r.month_return_pct)})
                      </div>
                      <div style={{ fontSize: "10.5px", color: "var(--text-muted)", marginTop: "1px" }}>
                        {r.trade_count} 笔成交 · 杠杆{" "}
                        {r.end_leverage_pct != null ? `${(Number(r.end_leverage_pct) * 100).toFixed(0)}%` : "—"}
                      </div>
                    </div>
                    {!manageMode && (
                      <button
                        title="删除此月报"
                        onClick={(e) => {
                          e.stopPropagation();
                          handleDeleteOne(r.id);
                        }}
                        style={{
                          border: "none",
                          background: "transparent",
                          color: "var(--text-muted)",
                          cursor: "pointer",
                          padding: "2px",
                        }}
                      >
                        <Trash2 size={12} />
                      </button>
                    )}
                  </div>
                );
              })
            )}
          </div>

          {manageMode && (
            <div style={{ display: "flex", gap: "6px", borderTop: "1px solid var(--border-color)", paddingTop: "8px" }}>
              <button
                className="btn"
                style={{ fontSize: "11px", padding: "3px 8px" }}
                onClick={() =>
                  setSelectedReportIds(selectedReportIds.length === reports.length ? [] : reports.map((r) => r.id))
                }
              >
                {selectedReportIds.length === reports.length ? "全不选" : "全选"}
              </button>
              <button
                className="btn"
                disabled={selectedReportIds.length === 0 || deleting}
                onClick={handleBatchDelete}
                style={{
                  flex: 1,
                  fontSize: "11px",
                  padding: "3px 8px",
                  color: "#DC2626",
                  borderColor: "#FECACA",
                  background: "#FEF2F2",
                }}
              >
                删除已选 ({selectedReportIds.length})
              </button>
            </div>
          )}
        </div>

        {/* 右侧主内容滚动区 */}
        <div style={{ flex: 1, minWidth: 0, overflowY: "auto", display: "flex", flexDirection: "column", gap: "12px", paddingRight: "2px" }}>
          {!detail ? (
            <div className="card-panel" style={{ padding: "36px 20px", textAlign: "center", color: "var(--text-muted)", fontSize: "13px" }}>
              {loadingDetail ? "正在加载月度复盘报告…" : "选择左侧历史月份查看月度复盘，或点击右上角「生成 / 重算月报」立即生成。"}
            </div>
          ) : (
            <>
              {/* 1. Hero 总览卡片 */}
              <div className="card-panel" style={{ padding: "14px 16px", display: "flex", flexDirection: "column", gap: "10px" }}>
                <div style={{ display: "flex", justifyContent: "space-between", alignItems: "flex-start", flexWrap: "wrap", gap: "8px" }}>
                  <div>
                    <div style={{ fontSize: "17px", fontWeight: 700, color: "var(--text-heading)" }}>
                      {detail.month} 美股月度复盘 · {detail.person_name}
                    </div>
                    <div style={{ display: "flex", alignItems: "center", flexWrap: "wrap", gap: "6px", marginTop: "4px", fontSize: "11.5px", color: "var(--text-muted)" }}>
                      {structured?.regime?.label && (
                        <span
                          style={{
                            padding: "1px 8px",
                            borderRadius: "6px",
                            fontWeight: 700,
                            fontSize: "11px",
                            color: regStyle.color,
                            background: regStyle.bg,
                            border: `1px solid ${regStyle.border}`,
                          }}
                        >
                          {structured.regime.label}
                        </span>
                      )}
                      {detail.is_month_to_date && (
                        <span style={{ padding: "1px 7px", borderRadius: "6px", fontWeight: 600, fontSize: "11px", color: "#1D4ED8", background: "#DBEAFE" }}>
                          月中进度复盘
                        </span>
                      )}
                      {detail.email_status && (detail.email_status.sent || !detail.email_status.skipped || String(detail.email_status.message || "").includes("应用专用密码")) && (
                        <span
                          title={detail.email_status.message || ""}
                          style={{
                            padding: "1px 7px",
                            borderRadius: "6px",
                            fontWeight: 600,
                            fontSize: "11px",
                            color: detail.email_status.sent
                              ? "#166534"
                              : detail.email_status.skipped
                                ? "#92400E"
                                : "#991B1B",
                            background: detail.email_status.sent
                              ? "#DCFCE7"
                              : detail.email_status.skipped
                                ? "#FEF3C7"
                                : "#FEE2E2",
                          }}
                        >
                          {detail.email_status.sent
                            ? `✉ 已发邮件 ${String(detail.email_status.sent_at || "").slice(11, 16)}`
                            : detail.email_status.skipped
                              ? "✉ 待配置发件密码"
                              : "✉ 邮件发送失败"}
                        </span>
                      )}
                      <span>
                        截至 {detail.as_of_date} · 生成：{detail.generated_at} · 引擎：{detail.provider} ({detail.model})
                      </span>
                    </div>
                  </div>
                  <div style={{ display: "flex", gap: "6px" }}>
                    <button
                      className="btn"
                      style={{ fontSize: "11.5px", padding: "4px 10px", color: "#2563EB", borderColor: "#BFDBFE", background: "#EFF6FF", fontWeight: 600 }}
                      onClick={() => {
                        followupSectionRef.current?.scrollIntoView({ behavior: "smooth" });
                        window.setTimeout(() => followupInputRef.current?.focus(), 220);
                      }}
                    >
                      追问 Gemini
                    </button>
                    {canSync && (
                      <button
                        className="btn"
                        style={{ fontSize: "11.5px", padding: "4px 10px", display: "inline-flex", alignItems: "center", gap: "4px" }}
                        onClick={handleSendEmail}
                        disabled={sendingEmail || generating}
                        title="立即将本份月度复盘发送到已配置邮箱"
                      >
                        <Mail size={13} />
                        {sendingEmail ? "发送中…" : "发送邮件"}
                      </button>
                    )}
                    <button className="btn" style={{ fontSize: "11.5px", padding: "4px 10px", display: "inline-flex", alignItems: "center", gap: "4px" }} onClick={handleCopy}>
                      {copied ? <Check size={13} /> : <Copy size={13} />}
                      {copied ? "已复制" : "复制 Markdown"}
                    </button>
                    <button
                      className="btn"
                      style={{ fontSize: "11.5px", padding: "4px 10px", color: "#DC2626", borderColor: "#FECACA", background: "#FEF2F2" }}
                      onClick={() => handleDeleteOne(detail.id)}
                    >
                      删除存档
                    </button>
                  </div>
                </div>

                {/* 核心定性 TLDR */}
                {structured?.tldr && (
                  <div
                    style={{
                      borderRadius: "8px",
                      border: "1px solid #BFDBFE",
                      background: "rgba(239, 246, 255, 0.85)",
                      padding: "8px 11px",
                      display: "flex",
                      alignItems: "flex-start",
                      gap: "8px",
                      fontSize: "12.5px",
                      color: "#1E3A8A",
                      lineHeight: 1.55,
                    }}
                  >
                    <span style={{ fontSize: "10.5px", fontWeight: 700, padding: "2px 6px", borderRadius: "4px", background: "#2563EB", color: "#FFFFFF", whiteSpace: "nowrap" }}>
                      月度定性
                    </span>
                    <span>{structured.tldr}</span>
                  </div>
                )}

                {/* 4 宫格月度 KPI */}
                <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(210px, 1fr))", gap: "10px" }}>
                  {/* KPI 1 */}
                  <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "10px 12px" }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "11.5px", color: "var(--text-muted)" }}>
                      <span>本月真实盈亏</span>
                      {s.alpha_vs_qqq != null && (
                        <span className="font-mono" style={{ fontSize: "10.5px", fontWeight: 700, color: toneColor(s.alpha_vs_qqq) }}>
                          vs QQQ {fmtPct(s.alpha_vs_qqq)}
                        </span>
                      )}
                    </div>
                    <div className="font-mono" style={{ fontSize: "19px", fontWeight: 700, marginTop: "3px", color: toneColor(s.month_pnl) }}>
                      {fmtMoney(s.month_pnl, true)}
                    </div>
                    <div style={{ fontSize: "11px", color: "var(--text-muted)", marginTop: "3px", lineHeight: 1.45 }}>
                      TWR <strong style={{ color: toneColor(s.month_return_pct) }}>{fmtPct(s.month_return_pct)}</strong> · {s.trading_days || 0} 个交易日
                      <br />
                      胜率 <strong>{fmtPct(s.win_rate, false)}</strong> ({s.win_days || 0}盈/{s.loss_days || 0}亏) · 最大回撤{" "}
                      <strong style={{ color: "#DC2626" }}>{fmtPct(s.max_drawdown_pct, false)}</strong>
                    </div>
                  </div>

                  {/* KPI 2 */}
                  <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "10px 12px" }}>
                    <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>月末总资产（净值）/ 持仓</div>
                    <div className="font-mono" style={{ fontSize: "19px", fontWeight: 700, marginTop: "3px", color: "var(--text-heading)" }}>
                      {fmtMoney(s.total_assets)}
                    </div>
                    <div style={{ fontSize: "11px", color: "var(--text-muted)", marginTop: "3px", lineHeight: 1.45 }}>
                      持仓 {fmtMoney(s.end_market_value)} · 现金 {fmtMoney(s.cash_balance)}
                      {s.cash_pct != null ? ` (${(Number(s.cash_pct) * 100).toFixed(1)}%)` : ""}
                      <br />
                      浮盈 <strong style={{ color: toneColor(s.total_unrealized_pnl) }}>{fmtMoney(s.total_unrealized_pnl, true)}</strong>
                      {s.month_net_inflow != null ? ` · 净投入 ${fmtMoney(s.month_net_inflow, true)}` : ""}
                    </div>
                  </div>

                  {/* KPI 3 */}
                  <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "10px 12px" }}>
                    <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>月度大盘基准</div>
                    <div className="font-mono" style={{ fontSize: "12.5px", marginTop: "5px", display: "flex", flexDirection: "column", gap: "3px" }}>
                      {["SPY", "QQQ"].map((sym) =>
                        bm[sym] ? (
                          <div key={sym}>
                            <strong>{sym}</strong>{" "}
                            <span style={{ color: toneColor(bm[sym].month_change_pct), fontWeight: 700 }}>
                              {fmtPct(bm[sym].month_change_pct)}
                            </span>
                          </div>
                        ) : null
                      )}
                      {!bm.SPY && !bm.QQQ && <span style={{ color: "var(--text-muted)", fontSize: "11.5px" }}>暂无月度大盘基准</span>}
                    </div>
                    <div style={{ fontSize: "10.5px", color: "var(--text-muted)", marginTop: "4px" }}>
                      {[
                        bm.SMH?.month_change_pct != null ? `SMH ${fmtPct(bm.SMH.month_change_pct)}` : null,
                        bm["^VIX"]?.end_close != null ? `VIX ${Number(bm["^VIX"].end_close).toFixed(1)}` : null,
                        bm["^TNX"]?.end_close != null ? `US10Y ${Number(bm["^TNX"].end_close).toFixed(2)}%` : null,
                      ]
                        .filter(Boolean)
                        .join(" · ")}
                    </div>
                  </div>

                  {/* KPI 4 */}
                  <div style={{ borderRadius: "10px", border: "1px solid var(--border-color)", background: "var(--bg-app)", padding: "10px 12px" }}>
                    <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", fontSize: "11.5px", color: "var(--text-muted)" }}>
                      <span>月末杠杆暴露</span>
                      {s.effective_leverage != null && (
                        <span style={{ fontSize: "10.5px", fontWeight: 600, padding: "1px 7px", borderRadius: "999px", background: "#F1F5F9", color: "#334155" }}>
                          等效 {Number(s.effective_leverage).toFixed(2)}x
                        </span>
                      )}
                    </div>
                    <div className="font-mono" style={{ fontSize: "19px", fontWeight: 700, marginTop: "3px", color: "var(--text-heading)" }}>
                      {levPctNum.toFixed(1)}%
                    </div>
                    <div style={{ fontSize: "11px", color: levPctNum >= 50 ? "#DC2626" : levPctNum >= 35 ? "#D97706" : "#16A34A", marginTop: "2px", fontWeight: 600 }}>
                      {levPctNum >= 50 ? "高杠杆警戒" : levPctNum >= 35 ? "中高暴露" : "稳健可控"}
                    </div>
                    <div style={{ height: "6px", borderRadius: "999px", background: "#E2E8F0", marginTop: "6px", overflow: "hidden" }}>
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

                {/* 本月监控规则触发提醒条（0 条隐藏） */}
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
                    <span style={{ fontSize: "10.5px", fontWeight: 700, padding: "2px 7px", borderRadius: "4px", background: "#FEE2E2", color: "#991B1B", whiteSpace: "nowrap" }}>
                      🔔 本月监控触发 ({triggeredAlerts.length})
                    </span>
                    <div style={{ display: "flex", flexDirection: "column", gap: "3px", flex: 1, minWidth: "200px" }}>
                      {triggeredAlerts.slice(0, 6).map((al, idx) => (
                        <div key={al.event_id || idx}>
                          <strong style={{ color: "#991B1B", marginRight: "6px" }}>{al.symbol}</strong>
                          <span>{al.trigger_reason || al.rule_name}</span>
                          <span style={{ marginLeft: "6px", fontSize: "10.5px", color: "#B91C1C" }}>[{al.trade_date}]</span>
                        </div>
                      ))}
                    </div>
                  </div>
                )}

                {/* 下月前瞻预警条（无事件隐藏） */}
                {((upcomingEvents.earnings || []).length > 0 || (upcomingEvents.macro || []).length > 0) && (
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
                    <span style={{ fontSize: "10.5px", fontWeight: 700, padding: "1px 6px", borderRadius: "4px", background: "#FEF3C7", color: "#92400E" }}>
                      下月前瞻预警
                    </span>
                    {(upcomingEvents.earnings || []).slice(0, 4).map((ev: any, idx: number) => (
                      <span key={`e-${idx}`} style={{ padding: "1px 7px", borderRadius: "999px", background: "#FFFFFF", border: "1px solid #FDE68A", color: "#92400E", fontWeight: 600 }}>
                        财报 T+{ev.days_away}天 · {ev.title || ev.symbol} ({ev.date})
                      </span>
                    ))}
                    {(upcomingEvents.macro || []).slice(0, 4).map((ev: any, idx: number) => (
                      <span key={`m-${idx}`} style={{ padding: "1px 7px", borderRadius: "999px", background: "#EFF6FF", border: "1px solid #BFDBFE", color: "#1D4ED8", fontWeight: 600 }}>
                        宏观 T+{ev.days_away}天 · {ev.title} ({ev.date})
                      </span>
                    ))}
                  </div>
                )}
              </div>

              {/* 2. 4 视角 Tabs */}
              <div className="card-panel" style={{ display: "flex", flexDirection: "column" }}>
                <div style={{ display: "flex", gap: "4px", flexWrap: "wrap", borderBottom: "1px solid var(--border-color)", padding: "6px 14px 0" }}>
                  {[
                    { id: "overview", label: "结构化月度总览" },
                    { id: "discipline", label: `交易与微操纪律 (${s.trade_count || 0}笔)` },
                    { id: "rhythm", label: "周度节奏与极值" },
                    { id: "markdown", label: "完整长文 (Markdown)" },
                  ].map((t) => {
                    const active = activeTab === t.id;
                    return (
                      <button
                        key={t.id}
                        onClick={() => setActiveTab(t.id as any)}
                        style={{
                          padding: "7px 14px",
                          fontSize: "12.5px",
                          fontWeight: 600,
                          border: "none",
                          borderBottom: active ? "2px solid #2563EB" : "2px solid transparent",
                          background: "transparent",
                          color: active ? "#2563EB" : "var(--text-muted)",
                          cursor: "pointer",
                        }}
                      >
                        {t.label}
                      </button>
                    );
                  })}
                </div>

                <div style={{ padding: "14px 16px" }}>
                  {/* Tab 1: 结构化月度总览 */}
                  {activeTab === "overview" && (
                    <div style={{ display: "flex", flexDirection: "column", gap: "14px" }}>
                      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(320px, 1fr))", gap: "12px" }}>
                        {/* 风险雷达 */}
                        <div style={{ border: "1px solid var(--border-color)", borderRadius: "10px", padding: "12px", display: "flex", flexDirection: "column", gap: "8px" }}>
                          <strong style={{ fontSize: "13px", color: "var(--text-heading)" }}>月度结构与风险雷达</strong>
                          {((exp.by_underlying || []).length > 0 || (exp.by_sector || []).length > 0) && (
                            <div style={{ fontSize: "11.5px", color: "var(--text-main)", background: "var(--bg-app)", border: "1px solid var(--border-color)", borderRadius: "7px", padding: "7px 9px", lineHeight: 1.5 }}>
                              {(exp.by_underlying || []).length > 0 && (
                                <div>
                                  <strong>穿透敞口 Top 3：</strong>
                                  {(exp.by_underlying || []).slice(0, 3).map((x: any) => `${x.label} ${(Number(x.pct_of_mv) * 100).toFixed(0)}%`).join(" · ")}
                                </div>
                              )}
                              {(exp.by_sector || []).length > 0 && (
                                <div>
                                  <strong>板块：</strong>
                                  {(exp.by_sector || []).slice(0, 3).map((x: any) => `${x.label} ${(Number(x.pct_of_mv) * 100).toFixed(0)}%`).join(" · ")}
                                </div>
                              )}
                            </div>
                          )}
                          {risks.map((rk, i) => {
                            const isHigh = rk.level === "高危";
                            const isMed = rk.level === "中危";
                            return (
                              <div
                                key={i}
                                style={{
                                  borderRadius: "7px",
                                  border: `1px solid ${isHigh ? "#FECACA" : isMed ? "#FDE68A" : "var(--border-color)"}`,
                                  background: isHigh ? "#FEF2F2" : isMed ? "#FFFBEB" : "var(--bg-app)",
                                  padding: "8px 10px",
                                  fontSize: "12px",
                                }}
                              >
                                <div style={{ fontWeight: 700, color: isHigh ? "#B91C1C" : isMed ? "#B45309" : "var(--text-heading)" }}>
                                  [{rk.level}] {rk.title}
                                </div>
                                <div style={{ color: "var(--text-main)", marginTop: "3px", fontSize: "11.5px", lineHeight: 1.45 }}>{rk.detail}</div>
                              </div>
                            );
                          })}
                        </div>

                        {/* 下月核心策略清单 */}
                        <div style={{ border: "1px solid var(--border-color)", borderRadius: "10px", padding: "12px", display: "flex", flexDirection: "column", gap: "8px" }}>
                          <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center" }}>
                            <strong style={{ fontSize: "13px", color: "var(--text-heading)" }}>下月核心策略清单</strong>
                            <span style={{ fontSize: "11.5px", color: "#2563EB", fontWeight: 600 }}>
                              {doneClCount}/{checklist.length} 已核查
                            </span>
                          </div>
                          {prevReview && (prevReview.summary || (prevReview.items || []).length > 0) && (
                            <div style={{ borderRadius: "7px", border: "1px solid #C7D2FE", background: "#EEF2FF", padding: "7px 10px", fontSize: "11.5px", color: "#312E81" }}>
                              <button
                                onClick={() => setPrevReviewExpanded((v) => !v)}
                                style={{ border: "none", background: "transparent", color: "#3730A3", fontWeight: 700, cursor: "pointer", padding: 0, fontSize: "11.5px" }}
                              >
                                {prevReviewExpanded ? "▾" : "▸"} 上月策略复盘 ({prevReview.prev_month || ""}) · {(prevReview.items || []).length} 项
                              </button>
                              {prevReviewExpanded && (
                                <div style={{ marginTop: "6px", lineHeight: 1.5 }}>
                                  {prevReview.summary && <div style={{ marginBottom: "4px" }}>{prevReview.summary}</div>}
                                  {(prevReview.items || []).map((it: any, idx: number) => (
                                    <div key={idx}>
                                      • <strong>{it.ticker}</strong> [{it.status}] {it.note}
                                    </div>
                                  ))}
                                </div>
                              )}
                            </div>
                          )}
                          {checklist.map((item) => {
                            const ck = checkedIds.includes(item.id);
                            return (
                              <label
                                key={item.id}
                                style={{
                                  display: "flex",
                                  alignItems: "flex-start",
                                  gap: "8px",
                                  border: "1px solid var(--border-color)",
                                  borderRadius: "7px",
                                  padding: "7px 10px",
                                  background: "var(--bg-app)",
                                  cursor: "pointer",
                                  fontSize: "12px",
                                  opacity: ck ? 0.65 : 1,
                                }}
                              >
                                <input type="checkbox" checked={ck} onChange={() => handleToggleChecklist(item.id)} style={{ marginTop: "2px" }} />
                                <span style={{ textDecoration: ck ? "line-through" : "none", lineHeight: 1.45 }}>
                                  <strong style={{ color: "#1D4ED8" }}>
                                    [{item.ticker} · {item.level}]
                                  </strong>{" "}
                                  {item.text}
                                </span>
                              </label>
                            );
                          })}
                        </div>
                      </div>

                      {/* 标的月度盈亏贡献榜 */}
                      <div style={{ display: "flex", flexDirection: "column", gap: "8px" }}>
                        <div style={{ display: "flex", justifyContent: "space-between", alignItems: "center", flexWrap: "wrap", gap: "8px" }}>
                          <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" }}>
                            <strong style={{ fontSize: "13px", color: "var(--text-heading)" }}>标的月度盈亏贡献与归因</strong>
                            {[
                              { k: "all", l: "全部" },
                              { k: "up", l: "盈利" },
                              { k: "down", l: "亏损" },
                              { k: "cleared", l: "已清仓" },
                              { k: "lev", l: "杠杆" },
                            ].map((f) => (
                              <button
                                key={f.k}
                                onClick={() => setContribFilter(f.k as any)}
                                style={{
                                  fontSize: "11px",
                                  padding: "2px 9px",
                                  borderRadius: "999px",
                                  border: contribFilter === f.k ? "1px solid #2563EB" : "1px solid var(--border-color)",
                                  background: contribFilter === f.k ? "rgba(37,99,235,0.1)" : "transparent",
                                  color: contribFilter === f.k ? "#2563EB" : "var(--text-muted)",
                                  cursor: "pointer",
                                }}
                              >
                                {f.l}
                              </button>
                            ))}
                          </div>
                          <div style={{ display: "flex", alignItems: "center", gap: "6px" }}>
                            <select
                              className="input-control"
                              value={contribSort}
                              onChange={(e) => setContribSort(e.target.value as any)}
                              style={{ fontSize: "11.5px", padding: "3px 7px" }}
                            >
                              <option value="month_pnl">按月盈亏贡献</option>
                              <option value="weight">按月末权重</option>
                              <option value="change">按月涨跌幅</option>
                            </select>
                            <button
                              className="btn"
                              style={{ fontSize: "11px", padding: "3px 8px" }}
                              onClick={() =>
                                setExpandedSyms(
                                  expandedSyms.length >= filteredContribs.length
                                    ? filteredContribs.slice(0, 5).map((c) => c.symbol)
                                    : filteredContribs.map((c) => c.symbol)
                                )
                              }
                            >
                              {expandedSyms.length >= filteredContribs.length ? "收起小仓位" : "全部展开"}
                            </button>
                          </div>
                        </div>

                        {filteredContribs.map((c) => {
                          const expRow = expandedSyms.includes(c.symbol);
                          return (
                            <div
                              key={c.symbol}
                              style={{ border: "1px solid var(--border-color)", borderRadius: "8px", padding: "9px 12px", background: "var(--bg-card)" }}
                            >
                              <div
                                onClick={() =>
                                  setExpandedSyms((prev) =>
                                    prev.includes(c.symbol) ? prev.filter((x) => x !== c.symbol) : [...prev, c.symbol]
                                  )
                                }
                                style={{ display: "flex", justifyContent: "space-between", alignItems: "center", cursor: "pointer", gap: "8px" }}
                              >
                                <div style={{ display: "flex", alignItems: "center", gap: "6px", flexWrap: "wrap" }}>
                                  <strong style={{ fontSize: "13.5px", color: "var(--text-heading)" }}>{c.symbol}</strong>
                                  {c.is_cleared && (
                                    <span style={{ fontSize: "10.5px", padding: "1px 6px", borderRadius: "4px", background: "#F1F5F9", color: "#475569" }}>
                                      已清仓
                                    </span>
                                  )}
                                  {c.is_leveraged && (
                                    <span style={{ fontSize: "10.5px", padding: "1px 6px", borderRadius: "4px", background: "#FEF3C7", color: "#92400E" }}>
                                      杠杆
                                    </span>
                                  )}
                                  <span style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                                    {c.is_cleared
                                      ? `本月成交 ${c.trade_count} 笔`
                                      : `月末权重 ${(Number(c.end_weight_pct || 0) * 100).toFixed(1)}% · 市值 ${fmtMoney(c.end_market_value)}`}
                                  </span>
                                </div>
                                <div className="font-mono" style={{ fontWeight: 700, fontSize: "13.5px", color: toneColor(c.month_pnl) }}>
                                  {fmtMoney(c.month_pnl, true)}
                                  {c.month_return_pct != null ? ` (${fmtPct(c.month_return_pct)})` : ""} {expRow ? "▾" : "▸"}
                                </div>
                              </div>
                              {expRow && (
                                <div style={{ marginTop: "6px", paddingTop: "6px", borderTop: "1px dashed var(--border-color)", fontSize: "12px", color: "var(--text-main)", lineHeight: 1.5 }}>
                                  <strong>AI 归因：</strong>
                                  {moverReasons[c.symbol] || "本月跟随板块波动，暂无独立 AI 归因点评。"}
                                </div>
                              )}
                            </div>
                          );
                        })}
                      </div>
                    </div>
                  )}

                  {/* Tab 2: 交易与微操纪律 */}
                  {activeTab === "discipline" && (
                    <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
                      <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(170px, 1fr))", gap: "8px" }}>
                        {[
                          { label: "月度总成交", val: `${s.trade_count || 0} 笔 (买${s.buy_count || 0}/卖${s.sell_count || 0})`, col: "var(--text-heading)" },
                          { label: "短线微操", val: `${fmtMoney(s.scalping_total_pnl, true)} (${s.scalping_pair_count || 0}对)`, col: toneColor(s.scalping_total_pnl) },
                          { label: "日内做T", val: `${fmtMoney(s.day_trade_total_pnl, true)} (${s.day_trade_wins || 0}/${s.day_trade_count || 0}胜)`, col: toneColor(s.day_trade_total_pnl) },
                          { label: "本月清仓落袋", val: `${fmtMoney(s.cleared_total_pnl, true)} (${s.cleared_count || 0}只)`, col: toneColor(s.cleared_total_pnl) },
                        ].map((p) => (
                          <div key={p.label} style={{ border: "1px solid var(--border-color)", borderRadius: "8px", padding: "8px 10px", background: "var(--bg-app)" }}>
                            <div style={{ fontSize: "11px", color: "var(--text-muted)" }}>{p.label}</div>
                            <div className="font-mono" style={{ fontSize: "13.5px", fontWeight: 700, color: p.col, marginTop: "2px" }}>
                              {p.val}
                            </div>
                          </div>
                        ))}
                      </div>

                      {structured?.discipline_summary && (
                        <div style={{ borderRadius: "8px", border: "1px solid #BFDBFE", background: "#EFF6FF", padding: "9px 12px", fontSize: "12.5px", color: "#1E3A8A" }}>
                          <strong>AI 纪律总评：</strong>
                          {structured.discipline_summary}
                        </div>
                      )}

                      {disciplinePoints.map((dp, idx) => {
                        const st = regimeStyle(dp.tone);
                        return (
                          <div key={idx} style={{ border: "1px solid var(--border-color)", borderRadius: "8px", padding: "9px 12px" }}>
                            <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
                              <strong style={{ fontSize: "12.5px" }}>{dp.category}</strong>
                              <span style={{ fontSize: "11px", fontWeight: 700, padding: "1px 7px", borderRadius: "4px", color: st.color, background: st.bg }}>
                                {dp.verdict}
                              </span>
                            </div>
                            <div style={{ fontSize: "12px", color: "var(--text-main)", marginTop: "4px", lineHeight: 1.5 }}>{dp.detail}</div>
                          </div>
                        );
                      })}

                      {(snap.scalping_items || []).length > 0 && (
                        <div>
                          <strong style={{ fontSize: "12.5px", display: "block", marginBottom: "6px" }}>本月微操按标的战绩</strong>
                          <div style={{ display: "grid", gridTemplateColumns: "repeat(auto-fit, minmax(220px, 1fr))", gap: "6px" }}>
                            {(snap.scalping_items || []).slice(0, 12).map((x: any) => (
                              <div key={x.symbol} style={{ border: "1px solid var(--border-color)", borderRadius: "7px", padding: "7px 10px", fontSize: "12px", display: "flex", justifyContent: "space-between" }}>
                                <span>
                                  <strong>{x.symbol}</strong> · {x.pair_count}对 (胜率 {fmtPct(x.win_rate, false)})
                                </span>
                                <strong className="font-mono" style={{ color: toneColor(x.pnl) }}>
                                  {fmtMoney(x.pnl, true)}
                                </strong>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}

                      {(snap.cleared_positions || []).length > 0 && (
                        <div>
                          <strong style={{ fontSize: "12.5px", display: "block", marginBottom: "6px" }}>本月清仓落袋清单</strong>
                          <div style={{ display: "flex", flexDirection: "column", gap: "5px" }}>
                            {(snap.cleared_positions || []).slice(0, 14).map((x: any, idx: number) => (
                              <div key={idx} style={{ border: "1px solid var(--border-color)", borderRadius: "7px", padding: "7px 10px", fontSize: "12px", display: "flex", justifyContent: "space-between", flexWrap: "wrap", gap: "6px" }}>
                                <span>
                                  <strong>{x.symbol}</strong> ({x.channel}, {String(x.cleared_at || "").slice(0, 10)}) · 均买 {fmtMoney(x.buy_avg)} → 均卖 {fmtMoney(x.sell_avg)}
                                </span>
                                <strong className="font-mono" style={{ color: toneColor(x.cleared_pnl) }}>
                                  {fmtMoney(x.cleared_pnl, true)}
                                </strong>
                              </div>
                            ))}
                          </div>
                        </div>
                      )}
                    </div>
                  )}

                  {/* Tab 3: 周度节奏与极值 */}
                  {activeTab === "rhythm" && (
                    <div style={{ display: "flex", flexDirection: "column", gap: "12px" }}>
                      <div>
                        <strong style={{ fontSize: "13px", display: "block", marginBottom: "8px" }}>周度净值节奏</strong>
                        <div style={{ display: "flex", flexDirection: "column", gap: "6px" }}>
                          {(snap.weekly_breakdown || []).map((wk: any) => (
                            <div
                              key={wk.week}
                              style={{
                                border: "1px solid var(--border-color)",
                                borderRadius: "8px",
                                padding: "8px 12px",
                                background: "var(--bg-app)",
                                display: "flex",
                                justifyContent: "space-between",
                                fontSize: "12.5px",
                              }}
                            >
                              <span>
                                <strong>{wk.week}</strong> ({wk.start_date} ~ {wk.end_date}, {wk.days}日)
                              </span>
                              <strong className="font-mono" style={{ color: toneColor(wk.pnl) }}>
                                {fmtMoney(wk.pnl, true)} ({fmtPct(wk.ret_pct)})
                              </strong>
                            </div>
                          ))}
                        </div>
                      </div>

                      {((snap.best_days || []).length > 0 || (snap.worst_days || []).length > 0) && (
                        <div style={{ border: "1px solid var(--border-color)", borderRadius: "8px", padding: "10px 12px", background: "var(--bg-app)", fontSize: "12px", lineHeight: 1.7 }}>
                          {(snap.best_days || []).length > 0 && (
                            <div>
                              <strong style={{ color: "#16A34A" }}>最佳盈利日 Top 3：</strong>
                              {(snap.best_days || []).map((d: any) => `${d.date} (${fmtMoney(d.day_pnl, true)} / ${fmtPct(d.day_ret_pct)})`).join(" · ")}
                            </div>
                          )}
                          {(snap.worst_days || []).length > 0 && (
                            <div>
                              <strong style={{ color: "#DC2626" }}>最差亏损日 Top 3：</strong>
                              {(snap.worst_days || []).map((d: any) => `${d.date} (${fmtMoney(d.day_pnl, true)} / ${fmtPct(d.day_ret_pct)})`).join(" · ")}
                            </div>
                          )}
                        </div>
                      )}

                      {triggeredAlerts.length > 0 && (
                        <div style={{ border: "1px solid #FECACA", borderRadius: "8px", padding: "10px 12px", background: "#FEF2F2", fontSize: "12px", color: "#7F1D1D" }}>
                          <strong style={{ color: "#991B1B", display: "block", marginBottom: "6px" }}>
                            🔔 本月监控规则触发明细（共 {triggeredAlerts.length} 条）
                          </strong>
                          {triggeredAlerts.map((a: any, idx: number) => (
                            <div key={a.event_id || idx} style={{ marginBottom: "3px" }}>
                              • [{a.trade_date} · {a.quote_session || "行情"}] <strong>{a.symbol}</strong> · {a.trigger_reason || a.rule_name}
                            </div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}

                  {/* Tab 4: 完整长文 */}
                  {activeTab === "markdown" && <MarkdownBlock text={String(detail.markdown || "")} />}
                </div>
              </div>

              {/* 3. 底部追问区 */}
              <div ref={followupSectionRef} className="card-panel" style={{ padding: "14px 16px", display: "flex", flexDirection: "column", gap: "10px" }}>
                <strong style={{ fontSize: "13px", color: "var(--text-heading)" }}>追问 Gemini（基于本月完整复盘快照）</strong>
                <div style={{ display: "flex", flexWrap: "wrap", gap: "6px" }}>
                  {followups.slice(0, 3).map((q, idx) => (
                    <button
                      key={idx}
                      disabled={followupLoading}
                      onClick={() => handleSendFollowup(q)}
                      style={{
                        fontSize: "11.5px",
                        padding: "5px 10px",
                        borderRadius: "999px",
                        border: "1px solid #BFDBFE",
                        background: "#EFF6FF",
                        color: "#1D4ED8",
                        cursor: "pointer",
                      }}
                    >
                      💬 {q}
                    </button>
                  ))}
                </div>

                {followupsHistory.map((h, idx) => (
                  <div key={idx} style={{ border: "1px solid var(--border-color)", borderRadius: "8px", padding: "10px 12px", background: "var(--bg-app)" }}>
                    <div style={{ fontSize: "12px", fontWeight: 700, marginBottom: "6px" }}>问：{h.question}</div>
                    <MarkdownBlock text={String(h.answer || "")} />
                  </div>
                ))}

                <div style={{ display: "flex", gap: "8px" }}>
                  <input
                    ref={followupInputRef}
                    className="input-control"
                    style={{ flex: 1, fontSize: "12.5px" }}
                    placeholder="围绕本月业绩、杠杆回撤、标的去留或下月调仓计划继续提问…"
                    value={followupInput}
                    disabled={followupLoading}
                    onChange={(e) => setFollowupInput(e.target.value)}
                    onKeyDown={(e) => {
                      if (e.key === "Enter" && !e.shiftKey) {
                        e.preventDefault();
                        handleSendFollowup();
                      }
                    }}
                  />
                  <button
                    className="btn btn-primary"
                    disabled={followupLoading || !followupInput.trim()}
                    onClick={() => handleSendFollowup()}
                    style={{ display: "inline-flex", alignItems: "center", gap: "5px", padding: "6px 14px", fontSize: "12.5px" }}
                  >
                    <Send size={13} />
                    {followupLoading ? "思考中..." : "发送追问"}
                  </button>
                </div>
              </div>
            </>
          )}
        </div>
      </div>
    </div>
  );
};
