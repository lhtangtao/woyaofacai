"""复盘报告邮件推送服务（支持 Gmail / 163 / QQ / 自定义 SMTP）。

安全与独立运行约束：
- 邮箱账号、应用专用密码与收件人列表仅保存在本地 `api_config.json`（已被 `.gitignore` 忽略），绝不硬编码在源码中。
- 对外展示给桌面端/Web 端的配置始终对密码脱敏，日志中绝不打印明文密码。
- 自动发送采用容错隔离策略：发送失败仅记录状态到报告的 `email_status` 字段，不影响复盘报告落盘。
"""

from __future__ import annotations

import html
import json
import logging
import os
import re
import smtplib
import ssl
from datetime import datetime
from decimal import Decimal, InvalidOperation
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple
from zoneinfo import ZoneInfo

from portfolio.paths import API_CONFIG_PATH

logger = logging.getLogger(__name__)

BJ_TZ = ZoneInfo("Asia/Shanghai")

SMTP_PRESETS: Dict[str, Dict[str, Any]] = {
    "gmail": {
        "label": "Gmail（应用专用密码）",
        "smtp_host": "smtp.gmail.com",
        "smtp_port": 465,
        "use_ssl": True,
        "use_starttls": False,
    },
    "163": {
        "label": "网易 163 邮箱（授权码）",
        "smtp_host": "smtp.163.com",
        "smtp_port": 465,
        "use_ssl": True,
        "use_starttls": False,
    },
    "qq": {
        "label": "QQ 邮箱（授权码）",
        "smtp_host": "smtp.qq.com",
        "smtp_port": 465,
        "use_ssl": True,
        "use_starttls": False,
    },
    "custom": {
        "label": "自定义 SMTP",
        "smtp_host": "",
        "smtp_port": 465,
        "use_ssl": True,
        "use_starttls": False,
    },
}

DEFAULT_REPORT_EMAIL_CONFIG: Dict[str, Any] = {
    "enabled": False,
    "smtp_host": "smtp.gmail.com",
    "smtp_port": 465,
    "use_ssl": True,
    "use_starttls": False,
    "username": "",
    "password": "",
    "from_name": "我要发财 · 投资复盘",
    "to_addresses": [],
    "only_personal": True,
    "send_daily": True,
    "send_monthly": True,
    "send_on_manual": True,
    "send_on_auto": True,
}

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _now_bj_iso() -> str:
    return datetime.now(BJ_TZ).isoformat(timespec="seconds")


def normalize_recipients(raw: Any) -> List[str]:
    """解析并去重收件人邮箱列表（兼容列表或逗号/分号/换行分隔字符串）。"""
    items: List[str] = []
    if isinstance(raw, str):
        parts = re.split(r"[,;，；\s]+", raw.strip())
    elif isinstance(raw, (list, tuple, set)):
        parts = []
        for entry in raw:
            if isinstance(entry, str):
                parts.extend(re.split(r"[,;，；\s]+", entry.strip()))
    else:
        parts = []
    seen = set()
    for p in parts:
        addr = p.strip()
        if not addr:
            continue
        low = addr.lower()
        if low in seen:
            continue
        seen.add(low)
        items.append(addr)
    return items


def validate_email_address(addr: str) -> bool:
    return bool(_EMAIL_RE.match((addr or "").strip()))


def mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 4:
        return "••••"
    return f"{s[:2]}••••••{s[-2:]}"


def _clean_password(raw: Any) -> str:
    # Google 应用专用密码复制时常带空格（例如 "abcd efgh ijkl mnop"），统一去除空白
    return re.sub(r"\s+", "", str(raw or ""))


def normalize_email_config(raw: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """规范化邮件配置字典，确保所有字段类型与默认值安全可靠。"""
    src = raw if isinstance(raw, dict) else {}
    cfg = dict(DEFAULT_REPORT_EMAIL_CONFIG)
    cfg["enabled"] = bool(src.get("enabled", cfg["enabled"]))
    cfg["smtp_host"] = str(src.get("smtp_host") or cfg["smtp_host"]).strip()
    try:
        port = int(src.get("smtp_port", cfg["smtp_port"]))
        if port <= 0 or port > 65535:
            port = 465
    except (TypeError, ValueError):
        port = 465
    cfg["smtp_port"] = port

    if "use_ssl" in src or "use_starttls" in src:
        use_ssl = bool(src.get("use_ssl", port == 465))
        use_starttls = bool(src.get("use_starttls", (not use_ssl) and port == 587))
    else:
        use_ssl = port == 465
        use_starttls = port == 587
    if use_ssl and use_starttls:
        use_starttls = False
    cfg["use_ssl"] = use_ssl
    cfg["use_starttls"] = use_starttls

    cfg["username"] = str(src.get("username") or "").strip()
    cfg["password"] = _clean_password(src.get("password") or "")
    cfg["from_name"] = str(src.get("from_name") or cfg["from_name"]).strip() or DEFAULT_REPORT_EMAIL_CONFIG["from_name"]
    cfg["to_addresses"] = normalize_recipients(src.get("to_addresses"))
    cfg["only_personal"] = bool(src.get("only_personal", True))
    cfg["send_daily"] = bool(src.get("send_daily", True))
    cfg["send_monthly"] = bool(src.get("send_monthly", True))
    cfg["send_on_manual"] = bool(src.get("send_on_manual", True))
    cfg["send_on_auto"] = bool(src.get("send_on_auto", True))
    return cfg


def load_report_email_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """从本地 api_config.json 读取 report_email 配置。"""
    path = Path(config_path) if config_path is not None else API_CONFIG_PATH
    if not path.is_file():
        return normalize_email_config(None)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        section = data.get("report_email") if isinstance(data, dict) else None
        return normalize_email_config(section)
    except Exception as exc:
        logger.warning("[复盘邮件] 读取配置失败 (%s): %s", path.name, exc)
        return normalize_email_config(None)


def get_public_email_config(config_path: Optional[Path] = None) -> Dict[str, Any]:
    """返回脱敏后的邮件配置（供桌面端与 Web 端展示，绝不暴露明文密码）。"""
    cfg = load_report_email_config(config_path=config_path)
    pwd = cfg.pop("password", "")
    cfg["password_set"] = bool(pwd)
    cfg["password_masked"] = mask_secret(pwd)
    cfg["presets"] = SMTP_PRESETS
    return cfg


def save_report_email_config(
    patch: Dict[str, Any],
    config_path: Optional[Path] = None,
    *,
    clear_password: bool = False,
) -> Dict[str, Any]:
    """将 report_email 配置安全合并写入本地 api_config.json（保留其他配置项，空密码不覆盖旧值）。"""
    path = Path(config_path) if config_path is not None else API_CONFIG_PATH
    existing_doc: Dict[str, Any] = {}
    if path.is_file():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_doc = loaded
        except Exception as exc:
            raise ValueError(f"读取本地配置文件失败，请检查 JSON 格式: {exc}") from exc

    prev = normalize_email_config(existing_doc.get("report_email"))
    merged = dict(prev)
    if isinstance(patch, dict):
        for key in (
            "enabled",
            "smtp_host",
            "smtp_port",
            "use_ssl",
            "use_starttls",
            "username",
            "from_name",
            "to_addresses",
            "only_personal",
            "send_daily",
            "send_monthly",
            "send_on_manual",
            "send_on_auto",
        ):
            if key in patch:
                merged[key] = patch[key]
        if clear_password:
            merged["password"] = ""
        elif "password" in patch and _clean_password(patch.get("password")):
            merged["password"] = _clean_password(patch.get("password"))

    normalized = normalize_email_config(merged)
    # 校验邮箱地址格式（允许未启用时暂时为空）
    if normalized["username"] and not validate_email_address(normalized["username"]):
        raise ValueError(f"发件邮箱格式无效：{normalized['username']}")
    for rcpt in normalized["to_addresses"]:
        if not validate_email_address(rcpt):
            raise ValueError(f"收件邮箱格式无效：{rcpt}")

    existing_doc["report_email"] = normalized
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(json.dumps(existing_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp_path, path)
    return get_public_email_config(config_path=path)


def _is_personal_report(report: Dict[str, Any]) -> bool:
    pkey = str(report.get("person_key") or "").strip()
    pname = str(report.get("person_name") or "").strip()
    return pkey == "个人" or pname == "个人"


def should_auto_send_email(
    report: Dict[str, Any],
    report_kind: str,
    trigger: str,
    cfg: Dict[str, Any],
) -> Tuple[bool, str]:
    """判定某份刚生成的复盘报告是否满足自动发信条件，返回 (是否发送, 说明)。"""
    if os.environ.get("MONEY3_DISABLE_REPORT_EMAIL") == "1":
        return False, "已通过环境变量禁用复盘邮件发送"
    if not cfg.get("enabled"):
        return False, "未开启复盘报告邮件推送"
    if cfg.get("only_personal", True) and not _is_personal_report(report):
        return False, f"仅推送「个人」复盘报告，已跳过「{report.get('person_name') or report.get('person_key')}」"
    if report_kind == "daily" and not cfg.get("send_daily", True):
        return False, "已关闭盘后日报邮件推送"
    if report_kind == "monthly" and not cfg.get("send_monthly", True):
        return False, "已关闭月度复盘邮件推送"

    trig = (trigger or "manual").strip().lower()
    if trig == "auto" and not cfg.get("send_on_auto", True):
        return False, "已关闭自动生成后的邮件推送"
    if trig != "auto" and not cfg.get("send_on_manual", True):
        return False, "已关闭手动重算后的邮件推送"

    if not cfg.get("to_addresses"):
        return False, "未配置收件人邮箱"
    if not cfg.get("smtp_host") or not cfg.get("username"):
        return False, "未配置发件 SMTP 服务器或发件邮箱"
    if not cfg.get("password"):
        return False, "尚未填写发件邮箱应用专用密码（请在「邮件推送」设置中完成配置）"
    return True, "满足自动发送条件"


# ---------------------------------------------------------------------------
# HTML 邮件渲染（兼容 163 邮箱 / Gmail / Apple Mail / 移动端客户端）
# ---------------------------------------------------------------------------


def _to_dec(val: Any) -> Optional[Decimal]:
    if val is None or val == "":
        return None
    if isinstance(val, Decimal):
        return val
    try:
        return Decimal(str(val))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _fmt_money(val: Any, signed: bool = False) -> str:
    d = _to_dec(val)
    if d is None:
        return "--"
    sign = "+" if signed and d > 0 else ("-" if d < 0 else "")
    return f"{sign}${abs(d):,.2f}"


def _fmt_pct(val: Any, signed: bool = True, is_ratio: bool = True) -> str:
    d = _to_dec(val)
    if d is None:
        return "--"
    num = d * Decimal("100") if is_ratio else d
    sign = "+" if signed and num > 0 else ("-" if num < 0 else "")
    return f"{sign}{abs(num):.2f}%"


def _pnl_color(val: Any) -> str:
    d = _to_dec(val)
    if d is None or d == 0:
        return "#334155"
    return "#059669" if d > 0 else "#DC2626"


def _inline_md_to_html(text: str) -> str:
    """将单行 Markdown 行内格式（加粗、斜体、行内代码、链接）转为安全 HTML。"""
    escaped = html.escape(text or "")
    # 行内代码 `code`
    escaped = re.sub(
        r"`([^`]+)`",
        r'<code style="background:#F1F5F9;color:#0F172A;padding:1px 5px;border-radius:4px;font-family:Menlo,Consolas,monospace;font-size:12px;">\1</code>',
        escaped,
    )
    # 加粗 **text**
    escaped = re.sub(r"\*\*([^*]+)\*\*", r'<strong style="color:#0F172A;font-weight:700;">\1</strong>', escaped)
    # 链接 [title](https://...)
    escaped = re.sub(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)",
        r'<a href="\2" target="_blank" style="color:#2563EB;text-decoration:none;">\1</a>',
        escaped,
    )
    return escaped


def _render_md_table(lines: List[str]) -> str:
    rows = []
    for raw in lines:
        cells = [c.strip() for c in raw.strip().strip("|").split("|")]
        rows.append(cells)
    if len(rows) < 2:
        return "".join(f"<p style=\"margin:4px 0;\">{_inline_md_to_html(ln)}</p>" for ln in lines)
    header = rows[0]
    body = rows[2:] if re.match(r"^[\s:\-|]+$", lines[1].strip()) else rows[1:]
    th_html = "".join(
        f'<th style="text-align:left;padding:7px 9px;background:#F8FAFC;border-bottom:2px solid #E2E8F0;font-size:12px;color:#475569;font-weight:700;">{_inline_md_to_html(c)}</th>'
        for c in header
    )
    tr_html = []
    for idx, r in enumerate(body):
        bg = "#FFFFFF" if idx % 2 == 0 else "#FAFCFF"
        tds = "".join(
            f'<td style="padding:7px 9px;border-bottom:1px solid #EEF2F7;font-size:12.5px;color:#1E293B;vertical-align:top;">{_inline_md_to_html(c)}</td>'
            for c in r
        )
        tr_html.append(f'<tr style="background:{bg};">{tds}</tr>')
    return (
        '<div style="overflow-x:auto;margin:10px 0;">'
        '<table style="width:100%;border-collapse:collapse;border:1px solid #E2E8F0;border-radius:6px;">'
        f"<thead><tr>{th_html}</tr></thead><tbody>{''.join(tr_html)}</tbody>"
        "</table></div>"
    )


def markdown_to_email_html(md_text: str) -> str:
    """将复盘报告 Markdown 转为邮件客户端友好的内联样式 HTML。"""
    lines = (md_text or "").replace("\r\n", "\n").split("\n")
    out: List[str] = []
    i = 0
    n = len(lines)
    in_ul = False
    in_ol = False

    def _close_lists():
        nonlocal in_ul, in_ol
        if in_ul:
            out.append("</ul>")
            in_ul = False
        if in_ol:
            out.append("</ol>")
            in_ol = False

    while i < n:
        raw = lines[i]
        stripped = raw.strip()

        if not stripped:
            _close_lists()
            i += 1
            continue

        # 围栏代码块 ```
        if stripped.startswith("```"):
            _close_lists()
            code_lines = []
            i += 1
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            i += 1
            code_html = html.escape("\n".join(code_lines))
            out.append(
                f'<pre style="background:#0F172A;color:#E2E8F0;padding:10px 12px;border-radius:6px;'
                f'overflow-x:auto;font-size:12px;line-height:1.5;margin:8px 0;">{code_html}</pre>'
            )
            continue

        # Markdown 表格
        if stripped.startswith("|") and i + 1 < n and "|" in lines[i + 1]:
            _close_lists()
            tbl_lines = []
            while i < n and lines[i].strip().startswith("|"):
                tbl_lines.append(lines[i])
                i += 1
            out.append(_render_md_table(tbl_lines))
            continue

        # 分割线
        if re.match(r"^[-*_]{3,}$", stripped):
            _close_lists()
            out.append('<hr style="border:none;border-top:1px solid #E2E8F0;margin:14px 0;" />')
            i += 1
            continue

        # 标题 # / ## / ### / ####
        m_hdr = re.match(r"^(#{1,4})\s+(.+)$", stripped)
        if m_hdr:
            _close_lists()
            lvl = len(m_hdr.group(1))
            txt = _inline_md_to_html(m_hdr.group(2).strip())
            if lvl == 1:
                out.append(f'<h1 style="font-size:18px;color:#0F172A;margin:16px 0 8px;border-bottom:2px solid #E2E8F0;padding-bottom:6px;">{txt}</h1>')
            elif lvl == 2:
                out.append(f'<h2 style="font-size:15.5px;color:#0F172A;margin:16px 0 8px;border-left:3px solid #2563EB;padding-left:8px;">{txt}</h2>')
            elif lvl == 3:
                out.append(f'<h3 style="font-size:14px;color:#1E3A8A;margin:12px 0 6px;">{txt}</h3>')
            else:
                out.append(f'<h4 style="font-size:13px;color:#334155;margin:10px 0 4px;">{txt}</h4>')
            i += 1
            continue

        # 引用块 >
        if stripped.startswith(">"):
            _close_lists()
            q_lines = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(lines[i].strip().lstrip(">").strip())
                i += 1
            q_html = "<br/>".join(_inline_md_to_html(x) for x in q_lines if x)
            out.append(
                f'<blockquote style="margin:8px 0;padding:8px 12px;background:#F8FAFC;'
                f'border-left:3px solid #94A3B8;color:#334155;font-size:13px;line-height:1.6;">{q_html}</blockquote>'
            )
            continue

        # 无序列表 - / * / •
        m_ul = re.match(r"^[-*•]\s+(.+)$", stripped)
        if m_ul:
            if in_ol:
                out.append("</ol>")
                in_ol = False
            if not in_ul:
                out.append('<ul style="margin:6px 0 10px 20px;padding:0;color:#1E293B;font-size:13px;line-height:1.65;">')
                in_ul = True
            out.append(f'<li style="margin:3px 0;">{_inline_md_to_html(m_ul.group(1))}</li>')
            i += 1
            continue

        # 有序列表 1.
        m_ol = re.match(r"^\d+[.)]\s+(.+)$", stripped)
        if m_ol:
            if in_ul:
                out.append("</ul>")
                in_ul = False
            if not in_ol:
                out.append('<ol style="margin:6px 0 10px 20px;padding:0;color:#1E293B;font-size:13px;line-height:1.65;">')
                in_ol = True
            out.append(f'<li style="margin:3px 0;">{_inline_md_to_html(m_ol.group(1))}</li>')
            i += 1
            continue

        # 普通段落
        _close_lists()
        out.append(f'<p style="margin:6px 0;color:#1E293B;font-size:13.5px;line-height:1.7;">{_inline_md_to_html(stripped)}</p>')
        i += 1

    _close_lists()
    return "\n".join(out)


def _tone_badge_style(tone: str) -> Tuple[str, str, str]:
    t = (tone or "").lower()
    if t in ("danger", "bear", "red", "high"):
        return "#B91C1C", "#FEF2F2", "#FECACA"
    if t in ("warn", "warning", "amber", "medium"):
        return "#B45309", "#FFFBEB", "#FDE68A"
    if t in ("good", "bull", "green", "positive"):
        return "#047857", "#ECFDF5", "#A7F3D0"
    return "#1D4ED8", "#EFF6FF", "#BFDBFE"


def _wrap_email_shell(title: str, subtitle: str, body_blocks: List[str]) -> str:
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="utf-8" /><meta name="viewport" content="width=device-width,initial-scale=1.0" /></head>
<body style="margin:0;padding:16px 10px;background:#F1F5F9;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei','Segoe UI',Roboto,sans-serif;color:#0F172A;">
  <div style="max-width:760px;margin:0 auto;background:#FFFFFF;border:1px solid #E2E8F0;border-radius:12px;overflow:hidden;">
    <div style="background:linear-gradient(135deg,#0F172A 0%,#1E3A8A 100%);padding:18px 22px;color:#FFFFFF;">
      <div style="font-size:11px;letter-spacing:0.6px;color:#93C5FD;font-weight:600;margin-bottom:4px;">我要发财 · 个人投资复盘自动送达</div>
      <div style="font-size:19px;font-weight:700;line-height:1.35;">{html.escape(title)}</div>
      <div style="font-size:12px;color:#CBD5E1;margin-top:5px;">{html.escape(subtitle)}</div>
    </div>
    <div style="padding:18px 22px;">
      {"".join(body_blocks)}
    </div>
    <div style="padding:12px 22px;background:#F8FAFC;border-top:1px solid #E2E8F0;font-size:11.5px;color:#64748B;">
      本邮件由本地 Money3 投资复盘系统自动生成并发送，仅用于个人复盘留档与风险提示，不构成对外投资建议。
    </div>
  </div>
</body>
</html>"""


def _render_kpi_grid(cards: List[Tuple[str, str, str, str]]) -> str:
    """渲染 2x2 邮件兼容 KPI 卡片网格（table 布局，兼容 163/Gmail/手机端）。"""
    rows_html = []
    for idx in range(0, len(cards), 2):
        pair = cards[idx : idx + 2]
        tds = []
        for label, main_val, sub_html, val_color in pair:
            tds.append(
                '<td style="width:50%;padding:5px;vertical-align:top;">'
                '<div style="border:1px solid #E2E8F0;border-radius:8px;padding:11px 12px;background:#F8FAFC;">'
                f'<div style="font-size:11.5px;color:#64748B;margin-bottom:4px;">{html.escape(label)}</div>'
                f'<div style="font-size:18px;font-weight:700;color:{val_color};line-height:1.25;">{html.escape(main_val)}</div>'
                f'<div style="font-size:11.5px;color:#475569;margin-top:5px;line-height:1.45;">{sub_html}</div>'
                "</div></td>"
            )
        if len(pair) == 1:
            tds.append('<td style="width:50%;padding:5px;"></td>')
        rows_html.append(f"<tr>{''.join(tds)}</tr>")
    return (
        '<table style="width:100%;border-collapse:collapse;margin:8px -5px 12px;">'
        f"{''.join(rows_html)}</table>"
    )


def _render_section_card(title: str, inner_html: str, border_color: str = "#E2E8F0", bg_color: str = "#FFFFFF", title_color: str = "#0F172A") -> str:
    return (
        f'<div style="border:1px solid {border_color};border-radius:9px;background:{bg_color};padding:13px 15px;margin:12px 0;">'
        f'<div style="font-size:14px;font-weight:700;color:{title_color};margin-bottom:8px;">{html.escape(title)}</div>'
        f"{inner_html}"
        "</div>"
    )


def render_daily_report_email(report: Dict[str, Any]) -> Tuple[str, str, str]:
    """将盘后复盘日报渲染为 (subject, plain_text, html_body)。"""
    trade_date = str(report.get("trade_date") or "")
    person_name = str(report.get("person_name") or report.get("person_key") or "个人")
    generated_at = str(report.get("generated_at") or "")
    trigger_cn = "自动" if report.get("trigger") == "auto" else "手动"

    snap = report.get("snapshot") or {}
    summary = snap.get("summary") or {}
    structured = report.get("structured") or {}
    regime = structured.get("regime") or {}
    regime_label = str(regime.get("label") or "").strip()
    tldr = str(structured.get("tldr") or "").strip()

    day_pnl = _to_dec(summary.get("day_pnl"))
    day_pct = _to_dec(summary.get("day_pnl_pct"))
    total_assets = _to_dec(summary.get("total_assets")) or _to_dec(summary.get("total_market_value"))
    total_mv = _to_dec(summary.get("total_market_value"))
    cash_bal = _to_dec(summary.get("cash_balance"))
    cash_pct = _to_dec(summary.get("cash_pct"))
    lev_pct = _to_dec(summary.get("leverage_pct"))
    eff_lev = _to_dec(summary.get("effective_leverage"))

    pnl_brief = f"{_fmt_money(day_pnl, signed=True)} ({_fmt_pct(day_pct)})" if day_pnl is not None else "详见正文"
    subject = f"[盘后复盘] {trade_date} {person_name} | {pnl_brief}" + (f" | {regime_label}" if regime_label else "")

    blocks: List[str] = []

    # 1. 核心定性 TL;DR
    if tldr:
        fg, bg, bd = _tone_badge_style(str(regime.get("tone") or "info"))
        badge_html = (
            f'<span style="display:inline-block;padding:2px 8px;border-radius:5px;font-size:11px;font-weight:700;'
            f'color:{fg};background:{bg};border:1px solid {bd};margin-right:8px;">{html.escape(regime_label)}</span>'
            if regime_label
            else ""
        )
        blocks.append(
            '<div style="border:1px solid #BFDBFE;background:#EFF6FF;border-radius:9px;padding:12px 14px;margin-bottom:12px;">'
            f'<div style="margin-bottom:4px;">{badge_html}<span style="font-size:11.5px;font-weight:700;color:#1D4ED8;">核心定性</span></div>'
            f'<div style="font-size:13.5px;color:#0F172A;line-height:1.6;">{html.escape(tldr)}</div>'
            "</div>"
        )

    # 2. 核心 4 项 KPI
    reg_pnl = _to_dec(summary.get("regular_day_pnl"))
    post_pnl = _to_dec(summary.get("post_market_pnl"))
    pnl_sub_parts = [f"收益率 {_fmt_pct(day_pct)}"]
    if reg_pnl is not None and post_pnl is not None:
        pnl_sub_parts.append(f"常规 {_fmt_money(reg_pnl, signed=True)} · 盘后 {_fmt_money(post_pnl, signed=True)}")
    asset_sub_parts = []
    if total_mv is not None:
        asset_sub_parts.append(f"持仓 {_fmt_money(total_mv)}")
    if cash_bal is not None:
        c_pct = f" ({_fmt_pct(cash_pct, signed=False)})" if cash_pct is not None else ""
        asset_sub_parts.append(f"现金 {_fmt_money(cash_bal)}{c_pct}")

    benchmarks = snap.get("benchmarks") or {}
    bm_parts = []
    for sym in ("SPY", "QQQ", "SMH"):
        b = benchmarks.get(sym) or {}
        if b.get("change_pct") is not None:
            bm_parts.append(f"{sym} {_fmt_pct(b.get('change_pct'))}")
    vix = (benchmarks.get("VIX") or {}).get("price")
    if vix is not None:
        bm_parts.append(f"VIX {vix}")

    lev_main = _fmt_pct(lev_pct, signed=False) if lev_pct is not None else "--"
    lev_sub = f"等效杠杆 {eff_lev:.2f}x" if eff_lev is not None else "按当前持仓口径估算"

    blocks.append(
        _render_kpi_grid(
            [
                ("当日真实盈亏", _fmt_money(day_pnl, signed=True), html.escape(" | ".join(pnl_sub_parts)), _pnl_color(day_pnl)),
                ("总资产 / 持仓", _fmt_money(total_assets), html.escape(" · ".join(asset_sub_parts) or "--"), "#0F172A"),
                ("大盘基准", bm_parts[0] if bm_parts else "--", html.escape(" · ".join(bm_parts[1:]) or "详见正文"), "#1E293B"),
                ("杠杆仓位暴露", lev_main, html.escape(lev_sub), "#B91C1C" if (lev_pct or Decimal("0")) >= Decimal("0.35") else "#0F172A"),
            ]
        )
    )

    # 3. 当日监控触发预警（有触发才展示）
    alerts = snap.get("triggered_alerts") or []
    if alerts:
        al_items = "".join(
            f'<li style="margin:3px 0;"><strong>{html.escape(str(a.get("symbol") or ""))}</strong> '
            f'{html.escape(str(a.get("trigger_reason") or a.get("rule_name") or ""))}'
            f' <span style="color:#64748B;">({html.escape(str(a.get("triggered_time_bj") or ""))})</span></li>'
            for a in alerts[:8]
        )
        blocks.append(
            _render_section_card(
                f"🔔 当日监控预警触发（{len(alerts)} 条）",
                f'<ul style="margin:0 0 0 18px;padding:0;font-size:12.5px;color:#7F1D1D;line-height:1.6;">{al_items}</ul>',
                border_color="#FECACA",
                bg_color="#FEF2F2",
                title_color="#991B1B",
            )
        )

    # 4. 次交易日（今晚）重磅财报与财经数据关注指南（有内容才展示）
    watch_list = structured.get("next_session_watch") or []
    if watch_list:
        w_blocks = []
        for item in watch_list:
            ev_title = str(item.get("title") or item.get("symbol") or "")
            timing = str(item.get("timing") or "")
            kind_lbl = "宏观" if item.get("kind") == "macro" else "财报"
            metrics = item.get("key_metrics") or []
            action = str(item.get("action_guide") or "").strip()
            m_li = "".join(f'<li style="margin:2px 0;">{html.escape(str(m))}</li>' for m in metrics)
            w_blocks.append(
                '<div style="border:1px solid #C7D2FE;background:#FFFFFF;border-radius:7px;padding:10px 12px;margin-bottom:8px;">'
                f'<div style="font-size:13px;font-weight:700;color:#1E1B4B;">[{kind_lbl}] {html.escape(ev_title)}'
                + (f' <span style="font-weight:400;font-size:11.5px;color:#4338CA;">· {html.escape(timing)}</span>' if timing else "")
                + "</div>"
                + (f'<ul style="margin:5px 0 6px 18px;padding:0;font-size:12.5px;color:#1E293B;line-height:1.55;">{m_li}</ul>' if m_li else "")
                + (f'<div style="font-size:12px;color:#92400E;background:#FFFBEB;border:1px solid #FDE68A;border-radius:5px;padding:6px 8px;"><strong>多空应对：</strong>{html.escape(action)}</div>' if action else "")
                + "</div>"
            )
        blocks.append(
            _render_section_card(
                f"🔥 次日（今晚）重磅财报与财经数据关注指南（{len(watch_list)} 项）",
                "".join(w_blocks),
                border_color="#A5B4FC",
                bg_color="#EEF2FF",
                title_color="#312E81",
            )
        )

    # 5. 风险雷达
    risks = structured.get("risks") or []
    if risks:
        r_html = []
        for r in risks[:6]:
            sev = str(r.get("severity") or "info").lower()
            sev_cn = "高危" if sev == "high" else ("中危" if sev == "medium" else "提示")
            fg, bg, bd = _tone_badge_style(sev)
            r_html.append(
                f'<div style="border:1px solid {bd};background:{bg};border-radius:6px;padding:8px 10px;margin-bottom:6px;">'
                f'<div style="font-size:12.5px;font-weight:700;color:{fg};">[{sev_cn}] {html.escape(str(r.get("title") or ""))}</div>'
                f'<div style="font-size:12.5px;color:#334155;margin-top:3px;line-height:1.55;">{html.escape(str(r.get("detail") or ""))}</div>'
                "</div>"
            )
        blocks.append(_render_section_card("⚠️ 仓位结构与风险雷达", "".join(r_html)))

    # 6. 次日盘前关注清单
    checklist = structured.get("checklist") or []
    if checklist:
        c_li = []
        for item in checklist[:8]:
            sym = str(item.get("symbol") or "").strip()
            trigger_px = str(item.get("trigger") or "").strip()
            act = str(item.get("action") or "").strip()
            prefix = f"[{sym}{(' · ' + trigger_px) if trigger_px else ''}] " if sym else ""
            c_li.append(f'<li style="margin:4px 0;"><strong>{html.escape(prefix)}</strong>{html.escape(act)}</li>')
        blocks.append(
            _render_section_card(
                "✅ 次日盘前关注清单",
                f'<ol style="margin:0 0 0 18px;padding:0;font-size:12.5px;color:#1E293B;line-height:1.6;">{"".join(c_li)}</ol>',
            )
        )

    # 7. 完整复盘 Markdown 长文
    md_text = str(report.get("markdown") or "").strip()
    if md_text:
        blocks.append(
            _render_section_card(
                "📝 完整盘后复盘报告",
                markdown_to_email_html(md_text),
            )
        )

    subtitle = f"交易日 {trade_date} · 范围：{person_name} · 触发：{trigger_cn} · 生成时间：{generated_at}"
    html_body = _wrap_email_shell(f"{trade_date} 美股盘后复盘 · {person_name}", subtitle, blocks)
    plain_text = f"{subject}\n{subtitle}\n\n" + (f"核心定性：{tldr}\n\n" if tldr else "") + md_text
    return subject, plain_text, html_body


def render_monthly_report_email(report: Dict[str, Any]) -> Tuple[str, str, str]:
    """将月度复盘报告渲染为 (subject, plain_text, html_body)。"""
    month_str = str(report.get("month") or "")
    as_of = str(report.get("as_of_date") or "")
    person_name = str(report.get("person_name") or report.get("person_key") or "个人")
    generated_at = str(report.get("generated_at") or "")
    trigger_cn = "自动" if report.get("trigger") == "auto" else "手动"

    snap = report.get("snapshot") or {}
    summary = snap.get("summary") or {}
    structured = report.get("structured") or {}
    regime = structured.get("regime") or {}
    regime_label = str(regime.get("label") or "").strip()
    tldr = str(structured.get("tldr") or "").strip()

    month_pnl = _to_dec(summary.get("month_pnl"))
    twr_pct = _to_dec(summary.get("twr_pct"))
    end_assets = _to_dec(summary.get("end_total_assets")) or _to_dec(summary.get("end_market_value"))
    end_mv = _to_dec(summary.get("end_market_value"))
    end_cash = _to_dec(summary.get("end_cash"))
    lev_pct = _to_dec(summary.get("end_leverage_pct"))
    eff_lev = _to_dec(summary.get("end_effective_leverage"))
    max_dd = _to_dec(summary.get("max_drawdown_pct"))
    win_rate = _to_dec(summary.get("win_rate"))

    pnl_brief = f"{_fmt_money(month_pnl, signed=True)} (TWR {_fmt_pct(twr_pct)})" if month_pnl is not None else "详见正文"
    subject = f"[月度复盘] {month_str} {person_name} | {pnl_brief}" + (f" | {regime_label}" if regime_label else "")

    blocks: List[str] = []
    if tldr:
        fg, bg, bd = _tone_badge_style(str(regime.get("tone") or "info"))
        badge_html = (
            f'<span style="display:inline-block;padding:2px 8px;border-radius:5px;font-size:11px;font-weight:700;'
            f'color:{fg};background:{bg};border:1px solid {bd};margin-right:8px;">{html.escape(regime_label)}</span>'
            if regime_label
            else ""
        )
        blocks.append(
            '<div style="border:1px solid #BFDBFE;background:#EFF6FF;border-radius:9px;padding:12px 14px;margin-bottom:12px;">'
            f'<div style="margin-bottom:4px;">{badge_html}<span style="font-size:11.5px;font-weight:700;color:#1D4ED8;">月度定性</span></div>'
            f'<div style="font-size:13.5px;color:#0F172A;line-height:1.6;">{html.escape(tldr)}</div>'
            "</div>"
        )

    pnl_sub = [f"TWR {_fmt_pct(twr_pct)}"]
    if win_rate is not None:
        pnl_sub.append(f"胜率 {_fmt_pct(win_rate, signed=False)}")
    if max_dd is not None:
        pnl_sub.append(f"最大回撤 {_fmt_pct(max_dd)}")

    asset_sub = []
    if end_mv is not None:
        asset_sub.append(f"持仓 {_fmt_money(end_mv)}")
    if end_cash is not None:
        asset_sub.append(f"现金 {_fmt_money(end_cash)}")

    benchmarks = snap.get("benchmarks") or {}
    bm_parts = []
    for sym in ("SPY", "QQQ", "SMH"):
        b = benchmarks.get(sym) or {}
        if b.get("change_pct") is not None:
            bm_parts.append(f"{sym} {_fmt_pct(b.get('change_pct'))}")

    lev_main = _fmt_pct(lev_pct, signed=False) if lev_pct is not None else "--"
    lev_sub = f"等效杠杆 {eff_lev:.2f}x" if eff_lev is not None else "月末口径"

    blocks.append(
        _render_kpi_grid(
            [
                ("本月真实盈亏", _fmt_money(month_pnl, signed=True), html.escape(" · ".join(pnl_sub)), _pnl_color(month_pnl)),
                ("月末总资产 / 持仓", _fmt_money(end_assets), html.escape(" · ".join(asset_sub) or "--"), "#0F172A"),
                ("月度大盘基准", bm_parts[0] if bm_parts else "--", html.escape(" · ".join(bm_parts[1:]) or "详见正文"), "#1E293B"),
                ("月末杠杆暴露", lev_main, html.escape(lev_sub), "#B91C1C" if (lev_pct or Decimal("0")) >= Decimal("0.35") else "#0F172A"),
            ]
        )
    )

    risks = structured.get("risks") or []
    if risks:
        r_html = []
        for r in risks[:6]:
            sev = str(r.get("severity") or "info").lower()
            sev_cn = "高危" if sev == "high" else ("中危" if sev == "medium" else "提示")
            fg, bg, bd = _tone_badge_style(sev)
            r_html.append(
                f'<div style="border:1px solid {bd};background:{bg};border-radius:6px;padding:8px 10px;margin-bottom:6px;">'
                f'<div style="font-size:12.5px;font-weight:700;color:{fg};">[{sev_cn}] {html.escape(str(r.get("title") or ""))}</div>'
                f'<div style="font-size:12.5px;color:#334155;margin-top:3px;line-height:1.55;">{html.escape(str(r.get("detail") or ""))}</div>'
                "</div>"
            )
        blocks.append(_render_section_card("⚠️ 月度结构与风险雷达", "".join(r_html)))

    checklist = structured.get("checklist") or []
    if checklist:
        c_li = []
        for item in checklist[:8]:
            sym = str(item.get("symbol") or "").strip()
            trigger_px = str(item.get("trigger") or "").strip()
            act = str(item.get("action") or "").strip()
            prefix = f"[{sym}{(' · ' + trigger_px) if trigger_px else ''}] " if sym else ""
            c_li.append(f'<li style="margin:4px 0;"><strong>{html.escape(prefix)}</strong>{html.escape(act)}</li>')
        blocks.append(
            _render_section_card(
                "✅ 下月核心策略清单",
                f'<ol style="margin:0 0 0 18px;padding:0;font-size:12.5px;color:#1E293B;line-height:1.6;">{"".join(c_li)}</ol>',
            )
        )

    md_text = str(report.get("markdown") or "").strip()
    if md_text:
        blocks.append(_render_section_card("📝 完整月度复盘报告", markdown_to_email_html(md_text)))

    subtitle = f"月份 {month_str}（截至 {as_of}）· 范围：{person_name} · 触发：{trigger_cn} · 生成时间：{generated_at}"
    html_body = _wrap_email_shell(f"{month_str} 美股月度复盘 · {person_name}", subtitle, blocks)
    plain_text = f"{subject}\n{subtitle}\n\n" + (f"月度定性：{tldr}\n\n" if tldr else "") + md_text
    return subject, plain_text, html_body


# ---------------------------------------------------------------------------
# SMTP 发信与统一调度入口
# ---------------------------------------------------------------------------


def send_email_via_smtp(
    cfg: Dict[str, Any],
    subject: str,
    plain_text: str,
    html_body: str,
    *,
    recipients: Optional[List[str]] = None,
    timeout: int = 25,
    smtp_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """使用标准库 smtplib 发送 multipart/alternative 邮件（纯文本 + HTML）。"""
    host = str(cfg.get("smtp_host") or "").strip()
    port = int(cfg.get("smtp_port") or 465)
    username = str(cfg.get("username") or "").strip()
    password = _clean_password(cfg.get("password") or "")
    from_name = str(cfg.get("from_name") or DEFAULT_REPORT_EMAIL_CONFIG["from_name"]).strip()
    to_list = normalize_recipients(recipients if recipients is not None else cfg.get("to_addresses"))
    use_ssl = bool(cfg.get("use_ssl", port == 465))
    use_starttls = bool(cfg.get("use_starttls", (not use_ssl) and port == 587))

    if not host:
        raise ValueError("SMTP 服务器地址不能为空")
    if not username or not validate_email_address(username):
        raise ValueError("发件邮箱格式无效或为空")
    if not password:
        raise ValueError("发件邮箱密码/应用专用密码未填写")
    if not to_list:
        raise ValueError("收件人邮箱不能为空")

    msg = MIMEMultipart("alternative")
    msg["Subject"] = str(Header(subject, "utf-8"))
    msg["From"] = formataddr((str(Header(from_name, "utf-8")), username))
    msg["To"] = ", ".join(to_list)
    msg["Date"] = formatdate(localtime=True)
    msg.attach(MIMEText(plain_text or "", "plain", "utf-8"))
    msg.attach(MIMEText(html_body or "", "html", "utf-8"))

    ssl_ctx = ssl.create_default_context()
    try:
        if smtp_factory is not None:
            server = smtp_factory(host, port, timeout=timeout, use_ssl=use_ssl, use_starttls=use_starttls)
        elif use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl_ctx)
        else:
            server = smtplib.SMTP(host, port, timeout=timeout)

        with server as smtp:
            smtp.ehlo()
            if (not use_ssl) and use_starttls:
                smtp.starttls(context=ssl_ctx)
                smtp.ehlo()
            smtp.login(username, password)
            smtp.sendmail(username, to_list, msg.as_string())
    except smtplib.SMTPAuthenticationError as exc:
        hint = "请确认已开启 Google 两步验证并使用 16 位「应用专用密码」（非邮箱登录密码）" if "gmail" in host.lower() else "请检查发件邮箱账号与 SMTP 授权码是否正确"
        raise RuntimeError(f"SMTP 认证失败（{exc.smtp_code}）：{hint}") from exc
    except Exception as exc:
        raise RuntimeError(f"连接 {host}:{port} 发送邮件失败：{exc}") from exc

    return {
        "sent": True,
        "skipped": False,
        "recipients": to_list,
        "subject": subject,
        "sent_at": _now_bj_iso(),
        "message": f"已发送至 {', '.join(to_list)}",
    }


def send_report_email(
    report: Dict[str, Any],
    report_kind: str = "daily",
    *,
    config: Optional[Dict[str, Any]] = None,
    config_path: Optional[Path] = None,
    recipients: Optional[List[str]] = None,
    smtp_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """立即将指定盘后日报或月度复盘发送到配置邮箱（供手动补发按钮或自动发送调用）。"""
    cfg = normalize_email_config(config) if config is not None else load_report_email_config(config_path=config_path)
    if report_kind == "monthly":
        subject, plain, html_body = render_monthly_report_email(report)
    else:
        subject, plain, html_body = render_daily_report_email(report)
    return send_email_via_smtp(
        cfg,
        subject,
        plain,
        html_body,
        recipients=recipients,
        smtp_factory=smtp_factory,
    )


def send_test_email(
    override_config: Optional[Dict[str, Any]] = None,
    *,
    config_path: Optional[Path] = None,
    smtp_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """发送一封测试邮件以验证 SMTP 凭据与收件箱可达性。"""
    base = load_report_email_config(config_path=config_path)
    if isinstance(override_config, dict):
        merged = dict(base)
        for k, v in override_config.items():
            if k == "password" and not _clean_password(v):
                continue
            merged[k] = v
        cfg = normalize_email_config(merged)
    else:
        cfg = base

    now_str = _now_bj_iso()
    subject = f"[测试邮件] 我要发财 · 个人复盘邮件推送连通验证 ({now_str})"
    plain = (
        f"您好！这是一封来自本地 Money3（我要发财）的测试邮件。\n"
        f"发送时间：{now_str}\n"
        f"发件通道：{cfg['smtp_host']}:{cfg['smtp_port']} ({cfg['username']})\n"
        f"收到此邮件说明您的复盘报告自动邮件推送已配置成功！"
    )
    html_body = _wrap_email_shell(
        "复盘报告邮件推送连通成功",
        f"测试时间：{now_str}",
        [
            _render_section_card(
                "✅ 邮箱通道验证通过",
                f'<p style="margin:4px 0;font-size:13.5px;color:#1E293B;line-height:1.7;">'
                f'您的本地 Money3 投资复盘系统已成功通过 <strong>{html.escape(cfg["smtp_host"])}:{cfg["smtp_port"]}</strong> '
                f'（发件人 <code>{html.escape(cfg["username"])}</code>）将本测试邮件送达至 '
                f'<strong>{html.escape(", ".join(cfg["to_addresses"]))}</strong>。</p>'
                f'<p style="margin:6px 0 0;font-size:13px;color:#475569;">'
                f'后续每当生成「个人」美股盘后复盘日报或月度复盘报告后，系统将自动把完整 HTML 复盘报告推送到此邮箱。</p>',
                border_color="#A7F3D0",
                bg_color="#ECFDF5",
                title_color="#047857",
            )
        ],
    )
    return send_email_via_smtp(cfg, subject, plain, html_body, smtp_factory=smtp_factory)


def dispatch_report_email_if_configured(
    report: Dict[str, Any],
    report_kind: str = "daily",
    trigger: str = "manual",
    *,
    config: Optional[Dict[str, Any]] = None,
    config_path: Optional[Path] = None,
    smtp_factory: Optional[Callable[..., Any]] = None,
) -> Dict[str, Any]:
    """容错自动发信入口：不满足条件则跳过，发送失败不抛异常，统一返回 email_status 字典。"""
    cfg = normalize_email_config(config) if config is not None else load_report_email_config(config_path=config_path)
    ok, reason = should_auto_send_email(report, report_kind=report_kind, trigger=trigger, cfg=cfg)
    if not ok:
        return {
            "sent": False,
            "skipped": True,
            "recipients": list(cfg.get("to_addresses") or []),
            "sent_at": _now_bj_iso(),
            "message": reason,
        }

    try:
        res = send_report_email(
            report,
            report_kind=report_kind,
            config=cfg,
            smtp_factory=smtp_factory,
        )
        logger.info("[复盘邮件] %s 报告 %s 已发送至 %s", report_kind, report.get("id"), ", ".join(res.get("recipients") or []))
        return res
    except Exception as exc:
        err_msg = str(exc)
        logger.warning("[复盘邮件] %s 报告 %s 自动发送失败: %s", report_kind, report.get("id"), err_msg)
        return {
            "sent": False,
            "skipped": False,
            "recipients": list(cfg.get("to_addresses") or []),
            "sent_at": _now_bj_iso(),
            "message": err_msg,
        }
