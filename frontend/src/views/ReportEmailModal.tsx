import React, { useEffect, useState } from "react";
import { Mail, Send, X, CheckCircle2, AlertTriangle, Eye, EyeOff } from "lucide-react";
import { api } from "../api/client";

interface PresetItem {
  label: string;
  smtp_host: string;
  smtp_port: number;
  use_ssl: boolean;
  use_starttls: boolean;
}

interface ReportEmailModalProps {
  open: boolean;
  onClose: () => void;
}

const DEFAULT_PRESETS: Record<string, PresetItem> = {
  gmail: { label: "Gmail（应用专用密码）", smtp_host: "smtp.gmail.com", smtp_port: 465, use_ssl: true, use_starttls: false },
  "163": { label: "网易 163 邮箱（授权码）", smtp_host: "smtp.163.com", smtp_port: 465, use_ssl: true, use_starttls: false },
  qq: { label: "QQ 邮箱（授权码）", smtp_host: "smtp.qq.com", smtp_port: 465, use_ssl: true, use_starttls: false },
  custom: { label: "自定义 SMTP", smtp_host: "", smtp_port: 465, use_ssl: true, use_starttls: false },
};

export const ReportEmailModal: React.FC<ReportEmailModalProps> = ({ open, onClose }) => {
  const [loading, setLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [testing, setTesting] = useState(false);
  const [showPwd, setShowPwd] = useState(false);
  const [statusMsg, setStatusMsg] = useState<{ kind: "ok" | "err" | "info"; text: string } | null>(null);

  const [presets, setPresets] = useState<Record<string, PresetItem>>(DEFAULT_PRESETS);
  const [presetKey, setPresetKey] = useState("gmail");
  const [enabled, setEnabled] = useState(true);
  const [smtpHost, setSmtpHost] = useState("smtp.gmail.com");
  const [smtpPort, setSmtpPort] = useState(465);
  const [useSsl, setUseSsl] = useState(true);
  const [username, setUsername] = useState("");
  const [password, setPassword] = useState("");
  const [passwordSet, setPasswordSet] = useState(false);
  const [passwordMasked, setPasswordMasked] = useState("");
  const [fromName, setFromName] = useState("我要发财 · 投资复盘");
  const [toAddresses, setToAddresses] = useState("");
  const [onlyPersonal, setOnlyPersonal] = useState(true);
  const [sendDaily, setSendDaily] = useState(true);
  const [sendMonthly, setSendMonthly] = useState(true);
  const [sendOnAuto, setSendOnAuto] = useState(true);
  const [sendOnManual, setSendOnManual] = useState(true);

  useEffect(() => {
    if (!open) return;
    setStatusMsg(null);
    setPassword("");
    setLoading(true);
    api
      .aiReportEmailGetConfig()
      .then((res: any) => {
        const cfg = res?.config || {};
        const pMap = cfg.presets || DEFAULT_PRESETS;
        setPresets(pMap);
        const host = String(cfg.smtp_host || "smtp.gmail.com");
        let matched = "custom";
        for (const [k, v] of Object.entries<PresetItem>(pMap)) {
          if (v?.smtp_host && v.smtp_host.toLowerCase() === host.toLowerCase()) {
            matched = k;
            break;
          }
        }
        setPresetKey(matched);
        setEnabled(Boolean(cfg.enabled));
        setSmtpHost(host);
        setSmtpPort(Number(cfg.smtp_port || 465));
        setUseSsl(cfg.use_ssl !== false);
        setUsername(String(cfg.username || ""));
        setPasswordSet(Boolean(cfg.password_set));
        setPasswordMasked(String(cfg.password_masked || ""));
        setFromName(String(cfg.from_name || "我要发财 · 投资复盘"));
        setToAddresses(Array.isArray(cfg.to_addresses) ? cfg.to_addresses.join(", ") : "");
        setOnlyPersonal(cfg.only_personal !== false);
        setSendDaily(cfg.send_daily !== false);
        setSendMonthly(cfg.send_monthly !== false);
        setSendOnAuto(cfg.send_on_auto !== false);
        setSendOnManual(cfg.send_on_manual !== false);
      })
      .catch((err: any) => {
        setStatusMsg({ kind: "err", text: err?.message || "读取邮件配置失败" });
      })
      .finally(() => setLoading(false));
  }, [open]);

  if (!open) return null;

  const buildPayload = () => {
    const payload: Record<string, any> = {
      enabled,
      smtp_host: smtpHost.trim(),
      smtp_port: Number(smtpPort) || 465,
      use_ssl: useSsl,
      use_starttls: !useSsl && Number(smtpPort) === 587,
      username: username.trim(),
      from_name: fromName.trim() || "我要发财 · 投资复盘",
      to_addresses: toAddresses,
      only_personal: onlyPersonal,
      send_daily: sendDaily,
      send_monthly: sendMonthly,
      send_on_auto: sendOnAuto,
      send_on_manual: sendOnManual,
    };
    if (password.trim()) {
      payload.password = password.trim();
    }
    return payload;
  };

  const handlePresetChange = (key: string) => {
    setPresetKey(key);
    const p = presets[key];
    if (!p || key === "custom") return;
    setSmtpHost(p.smtp_host);
    setSmtpPort(p.smtp_port);
    setUseSsl(p.use_ssl);
  };

  const handleTest = async () => {
    setTesting(true);
    setStatusMsg({ kind: "info", text: "正在连接 SMTP 服务器发送测试邮件…" });
    try {
      const res: any = await api.aiReportEmailTest(buildPayload());
      setStatusMsg({
        kind: "ok",
        text: `${res?.result?.message || "测试邮件发送成功"}（请点击「保存配置」持久化）`,
      });
    } catch (err: any) {
      setStatusMsg({ kind: "err", text: err?.message || "测试邮件发送失败" });
    } finally {
      setTesting(false);
    }
  };

  const handleSave = async () => {
    setSaving(true);
    setStatusMsg(null);
    try {
      const res: any = await api.aiReportEmailSaveConfig(buildPayload());
      const cfg = res?.config || {};
      setPasswordSet(Boolean(cfg.password_set));
      setPasswordMasked(String(cfg.password_masked || ""));
      setPassword("");
      setStatusMsg({ kind: "ok", text: "邮件推送配置已保存至本地 api_config.json" });
      window.setTimeout(() => onClose(), 650);
    } catch (err: any) {
      setStatusMsg({ kind: "err", text: err?.message || "保存失败" });
    } finally {
      setSaving(false);
    }
  };

  return (
    <div
      style={{
        position: "fixed",
        inset: 0,
        background: "rgba(15, 23, 42, 0.45)",
        display: "flex",
        alignItems: "center",
        justifyContent: "center",
        zIndex: 1000,
        padding: "16px",
      }}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div
        className="card-panel"
        style={{
          width: "100%",
          maxWidth: "560px",
          maxHeight: "90vh",
          overflowY: "auto",
          padding: "18px 20px",
          display: "flex",
          flexDirection: "column",
          gap: "12px",
        }}
      >
        <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between" }}>
          <div style={{ display: "flex", alignItems: "center", gap: "8px" }}>
            <Mail size={18} color="#2563EB" />
            <div>
              <div style={{ fontSize: "15px", fontWeight: 700, color: "var(--text-heading)" }}>
                复盘报告自动邮件推送设置
              </div>
              <div style={{ fontSize: "11.5px", color: "var(--text-muted)" }}>
                凭据仅存储在本地 api_config.json，绝不提交代码仓库
              </div>
            </div>
          </div>
          <button
            className="btn"
            onClick={onClose}
            style={{ padding: "4px 6px", display: "inline-flex", alignItems: "center" }}
            aria-label="关闭"
          >
            <X size={15} />
          </button>
        </div>

        {loading ? (
          <div style={{ padding: "24px 0", textAlign: "center", fontSize: "13px", color: "var(--text-muted)" }}>
            正在读取配置…
          </div>
        ) : (
          <>
            <label style={{ display: "inline-flex", alignItems: "center", gap: "8px", fontSize: "13px", fontWeight: 600, cursor: "pointer" }}>
              <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)} />
              <span>启用复盘报告自动发送邮件</span>
            </label>

            <div
              style={{
                display: "grid",
                gridTemplateColumns: "110px 1fr",
                gap: "8px 10px",
                alignItems: "center",
                padding: "12px",
                borderRadius: "8px",
                border: "1px solid var(--border-color)",
                background: "var(--bg-subtle)",
                fontSize: "12.5px",
              }}
            >
              <span style={{ color: "var(--text-muted)" }}>快捷预设</span>
              <select
                className="input-control"
                value={presetKey}
                onChange={(e) => handlePresetChange(e.target.value)}
                style={{ fontSize: "12.5px", padding: "5px 8px" }}
              >
                {Object.entries(presets).map(([k, v]) => (
                  <option key={k} value={k}>
                    {v.label}
                  </option>
                ))}
              </select>

              <span style={{ color: "var(--text-muted)" }}>SMTP 服务器</span>
              <div style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                <input
                  className="input-control"
                  value={smtpHost}
                  onChange={(e) => setSmtpHost(e.target.value)}
                  placeholder="smtp.gmail.com"
                  style={{ flex: 1, fontSize: "12.5px", padding: "5px 8px" }}
                />
                <input
                  className="input-control"
                  type="number"
                  value={smtpPort}
                  onChange={(e) => setSmtpPort(Number(e.target.value))}
                  style={{ width: "74px", fontSize: "12.5px", padding: "5px 8px" }}
                />
                <label style={{ display: "inline-flex", alignItems: "center", gap: "4px", fontSize: "12px", whiteSpace: "nowrap" }}>
                  <input type="checkbox" checked={useSsl} onChange={(e) => setUseSsl(e.target.checked)} />
                  SSL
                </label>
              </div>

              <span style={{ color: "var(--text-muted)" }}>发件邮箱</span>
              <input
                className="input-control"
                value={username}
                onChange={(e) => setUsername(e.target.value)}
                placeholder="yourname@gmail.com"
                style={{ fontSize: "12.5px", padding: "5px 8px" }}
              />

              <span style={{ color: "var(--text-muted)" }}>应用专用密码</span>
              <div style={{ display: "flex", flexDirection: "column", gap: "3px" }}>
                <div style={{ display: "flex", gap: "6px", alignItems: "center" }}>
                  <input
                    className="input-control"
                    type={showPwd ? "text" : "password"}
                    value={password}
                    onChange={(e) => setPassword(e.target.value)}
                    placeholder={passwordSet ? `已保存（${passwordMasked}），留空保持不变` : "填写 16 位 Gmail 应用专用密码"}
                    style={{ flex: 1, fontSize: "12.5px", padding: "5px 8px" }}
                  />
                  <button
                    type="button"
                    className="btn"
                    onClick={() => setShowPwd((v) => !v)}
                    style={{ padding: "5px 8px", display: "inline-flex", alignItems: "center" }}
                    title={showPwd ? "隐藏" : "显示"}
                  >
                    {showPwd ? <EyeOff size={14} /> : <Eye size={14} />}
                  </button>
                </div>
                <span style={{ fontSize: "11px", color: passwordSet ? "#059669" : "#B45309" }}>
                  {passwordSet ? `已保存凭据（${passwordMasked}），不修改请留空` : "尚未配置应用专用密码"}
                </span>
              </div>

              <span style={{ color: "var(--text-muted)" }}>发件人名称</span>
              <input
                className="input-control"
                value={fromName}
                onChange={(e) => setFromName(e.target.value)}
                placeholder="我要发财 · 投资复盘"
                style={{ fontSize: "12.5px", padding: "5px 8px" }}
              />

              <span style={{ color: "var(--text-muted)" }}>收件人邮箱</span>
              <input
                className="input-control"
                value={toAddresses}
                onChange={(e) => setToAddresses(e.target.value)}
                placeholder="recipient@example.com（多个用逗号分隔）"
                style={{ fontSize: "12.5px", padding: "5px 8px" }}
              />
            </div>

            <div
              style={{
                padding: "10px 12px",
                borderRadius: "8px",
                border: "1px solid var(--border-color)",
                display: "flex",
                flexDirection: "column",
                gap: "6px",
                fontSize: "12.5px",
              }}
            >
              <div style={{ fontWeight: 700, fontSize: "12px", color: "var(--text-heading)" }}>触发范围与时机</div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "12px" }}>
                <label style={{ display: "inline-flex", alignItems: "center", gap: "5px", cursor: "pointer" }}>
                  <input type="checkbox" checked={onlyPersonal} onChange={(e) => setOnlyPersonal(e.target.checked)} />
                  <span>仅发送「个人」复盘报告</span>
                </label>
                <label style={{ display: "inline-flex", alignItems: "center", gap: "5px", cursor: "pointer" }}>
                  <input type="checkbox" checked={sendDaily} onChange={(e) => setSendDaily(e.target.checked)} />
                  <span>发送盘后日报</span>
                </label>
                <label style={{ display: "inline-flex", alignItems: "center", gap: "5px", cursor: "pointer" }}>
                  <input type="checkbox" checked={sendMonthly} onChange={(e) => setSendMonthly(e.target.checked)} />
                  <span>发送月度复盘</span>
                </label>
              </div>
              <div style={{ display: "flex", flexWrap: "wrap", gap: "12px" }}>
                <label style={{ display: "inline-flex", alignItems: "center", gap: "5px", cursor: "pointer" }}>
                  <input type="checkbox" checked={sendOnAuto} onChange={(e) => setSendOnAuto(e.target.checked)} />
                  <span>自动生成后立即发送</span>
                </label>
                <label style={{ display: "inline-flex", alignItems: "center", gap: "5px", cursor: "pointer" }}>
                  <input type="checkbox" checked={sendOnManual} onChange={(e) => setSendOnManual(e.target.checked)} />
                  <span>手动生成/重算后也立即发送</span>
                </label>
              </div>
            </div>

            <div
              style={{
                fontSize: "11.5px",
                lineHeight: 1.55,
                color: "#1E3A8A",
                background: "#EFF6FF",
                border: "1px solid #BFDBFE",
                borderRadius: "7px",
                padding: "8px 10px",
              }}
            >
              <strong>Gmail 应用专用密码获取方式：</strong>前往{" "}
              <a href="https://myaccount.google.com/apppasswords" target="_blank" rel="noreferrer" style={{ color: "#2563EB", textDecoration: "underline" }}>
                myaccount.google.com/apppasswords
              </a>{" "}
              （需先开启 Google 两步验证），新建应用名「Money3」并复制生成的 16 位密码粘贴到上方即可（含空格会自动过滤）。
            </div>

            {statusMsg && (
              <div
                style={{
                  display: "flex",
                  alignItems: "center",
                  gap: "6px",
                  fontSize: "12px",
                  padding: "7px 10px",
                  borderRadius: "6px",
                  color: statusMsg.kind === "ok" ? "#047857" : statusMsg.kind === "err" ? "#DC2626" : "#1D4ED8",
                  background: statusMsg.kind === "ok" ? "#ECFDF5" : statusMsg.kind === "err" ? "#FEF2F2" : "#EFF6FF",
                  border: `1px solid ${statusMsg.kind === "ok" ? "#A7F3D0" : statusMsg.kind === "err" ? "#FECACA" : "#BFDBFE"}`,
                }}
              >
                {statusMsg.kind === "ok" ? <CheckCircle2 size={14} /> : <AlertTriangle size={14} />}
                <span>{statusMsg.text}</span>
              </div>
            )}

            <div style={{ display: "flex", alignItems: "center", justifyContent: "space-between", gap: "8px", paddingTop: "4px" }}>
              <button
                type="button"
                className="btn"
                onClick={handleTest}
                disabled={testing || saving}
                style={{ display: "inline-flex", alignItems: "center", gap: "5px", fontSize: "12px", padding: "6px 12px" }}
              >
                <Send size={13} />
                {testing ? "发送中…" : "发送测试邮件"}
              </button>

              <div style={{ display: "flex", gap: "8px" }}>
                <button type="button" className="btn" onClick={onClose} style={{ fontSize: "12px", padding: "6px 12px" }}>
                  取消
                </button>
                <button
                  type="button"
                  className="btn btn-primary"
                  onClick={handleSave}
                  disabled={saving || testing}
                  style={{ fontSize: "12px", padding: "6px 14px", fontWeight: 600 }}
                >
                  {saving ? "保存中…" : "保存配置"}
                </button>
              </div>
            </div>
          </>
        )}
      </div>
    </div>
  );
};
