"""复盘报告邮件推送配置弹窗（桌面端 PySide6）。"""

from __future__ import annotations

from typing import Any, Dict, Optional

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from portfolio.services.report_email import (
    SMTP_PRESETS,
    get_public_email_config,
    normalize_recipients,
    save_report_email_config,
    send_test_email,
)


class _TestEmailWorker(QThread):
    succeeded = Signal(dict)
    failed = Signal(str)

    def __init__(self, payload: Dict[str, Any]):
        super().__init__()
        self._payload = payload

    def run(self):
        try:
            res = send_test_email(override_config=self._payload)
            self.succeeded.emit(res)
        except Exception as exc:
            self.failed.emit(str(exc))


class ReportEmailSettingsDialog(QDialog):
    """复盘报告自动邮件推送配置弹窗（凭据仅存本地 api_config.json）。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("复盘报告邮件推送设置")
        self.setMinimumWidth(520)
        self._test_worker: Optional[_TestEmailWorker] = None
        self._password_set = False
        self._build_ui()
        self._load_config()

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(10)

        title = QLabel("复盘报告自动邮件推送")
        title.setStyleSheet("font-size: 15px; font-weight: 700; color: #0F172A;")
        root.addWidget(title)

        sub = QLabel("凭据仅保存在本地 api_config.json，绝不会上传或提交代码仓库。")
        sub.setStyleSheet("font-size: 11.5px; color: #64748B;")
        root.addWidget(sub)

        self.enabled_check = QCheckBox("启用复盘报告自动发送邮件")
        self.enabled_check.setStyleSheet("font-size: 12.5px; font-weight: 600; color: #0F172A;")
        root.addWidget(self.enabled_check)

        # 表单卡片
        form_card = QFrame()
        form_card.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 8px; background: #F8FAFC; }")
        form = QFormLayout(form_card)
        form.setContentsMargins(12, 10, 12, 10)
        form.setSpacing(8)

        self.preset_combo = QComboBox()
        for key, item in SMTP_PRESETS.items():
            self.preset_combo.addItem(item["label"], key)
        self.preset_combo.currentIndexChanged.connect(self._on_preset_changed)
        form.addRow("快捷预设：", self.preset_combo)

        host_row = QHBoxLayout()
        host_row.setSpacing(6)
        self.host_edit = QLineEdit()
        self.host_edit.setPlaceholderText("例如 smtp.gmail.com")
        host_row.addWidget(self.host_edit, 1)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1, 65535)
        self.port_spin.setValue(465)
        self.port_spin.setFixedWidth(84)
        host_row.addWidget(QLabel("端口："))
        host_row.addWidget(self.port_spin)
        self.ssl_check = QCheckBox("SSL")
        self.ssl_check.setChecked(True)
        host_row.addWidget(self.ssl_check)
        form.addRow("SMTP 服务器：", host_row)

        self.user_edit = QLineEdit()
        self.user_edit.setPlaceholderText("发件人邮箱，例如 yourname@gmail.com")
        form.addRow("发件邮箱：", self.user_edit)

        pwd_row = QHBoxLayout()
        pwd_row.setSpacing(6)
        self.pwd_edit = QLineEdit()
        self.pwd_edit.setEchoMode(QLineEdit.EchoMode.Password)
        self.pwd_edit.setPlaceholderText("填写 16 位 Gmail 应用专用密码（或 163/QQ 授权码）")
        pwd_row.addWidget(self.pwd_edit, 1)
        self.toggle_pwd_btn = QPushButton("显示")
        self.toggle_pwd_btn.setCheckable(True)
        self.toggle_pwd_btn.setFixedWidth(56)
        self.toggle_pwd_btn.toggled.connect(self._toggle_pwd_visibility)
        pwd_row.addWidget(self.toggle_pwd_btn)
        form.addRow("应用专用密码：", pwd_row)

        self.pwd_hint_lbl = QLabel("")
        self.pwd_hint_lbl.setStyleSheet("font-size: 11px; color: #64748B;")
        form.addRow("", self.pwd_hint_lbl)

        self.from_name_edit = QLineEdit()
        self.from_name_edit.setPlaceholderText("我要发财 · 投资复盘")
        form.addRow("发件人名称：", self.from_name_edit)

        self.to_edit = QLineEdit()
        self.to_edit.setPlaceholderText("收件邮箱，多个请用逗号分隔")
        form.addRow("收件人邮箱：", self.to_edit)

        root.addWidget(form_card)

        # 触发条件卡片
        trig_card = QFrame()
        trig_card.setStyleSheet("QFrame { border: 1px solid #E2E8F0; border-radius: 8px; background: #FFFFFF; }")
        trig_l = QVBoxLayout(trig_card)
        trig_l.setContentsMargins(12, 9, 12, 9)
        trig_l.setSpacing(5)
        trig_title = QLabel("触发范围与时机")
        trig_title.setStyleSheet("font-size: 12px; font-weight: 700; color: #334155;")
        trig_l.addWidget(trig_title)

        row_a = QHBoxLayout()
        self.only_personal_check = QCheckBox("仅发送「个人」复盘报告")
        self.send_daily_check = QCheckBox("发送盘后日报")
        self.send_monthly_check = QCheckBox("发送月度复盘")
        row_a.addWidget(self.only_personal_check)
        row_a.addWidget(self.send_daily_check)
        row_a.addWidget(self.send_monthly_check)
        row_a.addStretch()
        trig_l.addLayout(row_a)

        row_b = QHBoxLayout()
        self.send_auto_check = QCheckBox("盘后/月末自动生成后立即发送")
        self.send_manual_check = QCheckBox("手动点击「生成 / 重算」后也立即发送")
        row_b.addWidget(self.send_auto_check)
        row_b.addWidget(self.send_manual_check)
        row_b.addStretch()
        trig_l.addLayout(row_b)
        root.addWidget(trig_card)

        # Gmail 应用专用密码提示
        guide = QLabel(
            "Gmail 发信提示：Google 要求使用 16 位「应用专用密码」（不可用邮箱登录密码）。\n"
            "获取方式：打开 myaccount.google.com/apppasswords → 确认已开启「两步验证」→ 输入名称「Money3」生成 16 位密码粘贴到上方（支持带空格，系统会自动去除）。"
        )
        guide.setWordWrap(True)
        guide.setStyleSheet(
            "font-size: 11px; color: #1E3A8A; background: #EFF6FF; border: 1px solid #BFDBFE; border-radius: 6px; padding: 8px 10px;"
        )
        root.addWidget(guide)

        self.status_lbl = QLabel("")
        self.status_lbl.setWordWrap(True)
        self.status_lbl.setStyleSheet("font-size: 11.5px; color: #475569;")
        root.addWidget(self.status_lbl)

        btn_row = QHBoxLayout()
        self.test_btn = QPushButton("发送测试邮件")
        self.test_btn.clicked.connect(self._send_test)
        btn_row.addWidget(self.test_btn)
        btn_row.addStretch()
        cancel_btn = QPushButton("取消")
        cancel_btn.clicked.connect(self.reject)
        btn_row.addWidget(cancel_btn)
        self.save_btn = QPushButton("保存配置")
        self.save_btn.setObjectName("primary")
        self.save_btn.clicked.connect(self._save)
        btn_row.addWidget(self.save_btn)
        root.addLayout(btn_row)

    def _toggle_pwd_visibility(self, checked: bool):
        self.pwd_edit.setEchoMode(QLineEdit.EchoMode.Normal if checked else QLineEdit.EchoMode.Password)
        self.toggle_pwd_btn.setText("隐藏" if checked else "显示")

    def _on_preset_changed(self):
        key = self.preset_combo.currentData()
        preset = SMTP_PRESETS.get(str(key))
        if not preset or key == "custom":
            return
        self.host_edit.setText(preset["smtp_host"])
        self.port_spin.setValue(int(preset["smtp_port"]))
        self.ssl_check.setChecked(bool(preset["use_ssl"]))

    def _load_config(self):
        cfg = get_public_email_config()
        self.enabled_check.setChecked(bool(cfg.get("enabled")))
        host = str(cfg.get("smtp_host") or "smtp.gmail.com")
        matched_preset = "custom"
        for k, v in SMTP_PRESETS.items():
            if v.get("smtp_host") and v["smtp_host"].lower() == host.lower():
                matched_preset = k
                break
        idx = self.preset_combo.findData(matched_preset)
        if idx >= 0:
            self.preset_combo.blockSignals(True)
            self.preset_combo.setCurrentIndex(idx)
            self.preset_combo.blockSignals(False)

        self.host_edit.setText(host)
        self.port_spin.setValue(int(cfg.get("smtp_port") or 465))
        self.ssl_check.setChecked(bool(cfg.get("use_ssl", True)))
        self.user_edit.setText(str(cfg.get("username") or ""))
        self.from_name_edit.setText(str(cfg.get("from_name") or "我要发财 · 投资复盘"))
        self.to_edit.setText(", ".join(cfg.get("to_addresses") or []))
        self.only_personal_check.setChecked(bool(cfg.get("only_personal", True)))
        self.send_daily_check.setChecked(bool(cfg.get("send_daily", True)))
        self.send_monthly_check.setChecked(bool(cfg.get("send_monthly", True)))
        self.send_auto_check.setChecked(bool(cfg.get("send_on_auto", True)))
        self.send_manual_check.setChecked(bool(cfg.get("send_on_manual", True)))

        self._password_set = bool(cfg.get("password_set"))
        if self._password_set:
            self.pwd_hint_lbl.setText(f"当前已保存密码（{cfg.get('password_masked')}），留空则保持原密码不变。")
            self.pwd_hint_lbl.setStyleSheet("font-size: 11px; color: #059669;")
        else:
            self.pwd_hint_lbl.setText("尚未配置发件密码，请粘贴 16 位应用专用密码后点击「发送测试邮件」。")
            self.pwd_hint_lbl.setStyleSheet("font-size: 11px; color: #B45309;")

    def _collect_payload(self) -> Dict[str, Any]:
        port = int(self.port_spin.value())
        use_ssl = self.ssl_check.isChecked()
        payload: Dict[str, Any] = {
            "enabled": self.enabled_check.isChecked(),
            "smtp_host": self.host_edit.text().strip(),
            "smtp_port": port,
            "use_ssl": use_ssl,
            "use_starttls": (not use_ssl) and port == 587,
            "username": self.user_edit.text().strip(),
            "from_name": self.from_name_edit.text().strip() or "我要发财 · 投资复盘",
            "to_addresses": normalize_recipients(self.to_edit.text()),
            "only_personal": self.only_personal_check.isChecked(),
            "send_daily": self.send_daily_check.isChecked(),
            "send_monthly": self.send_monthly_check.isChecked(),
            "send_on_auto": self.send_auto_check.isChecked(),
            "send_on_manual": self.send_manual_check.isChecked(),
        }
        pwd = self.pwd_edit.text().strip()
        if pwd:
            payload["password"] = pwd
        return payload

    def _send_test(self):
        if self._test_worker is not None and self._test_worker.isRunning():
            return
        payload = self._collect_payload()
        self.test_btn.setEnabled(False)
        self.test_btn.setText("正在发送测试邮件…")
        self.status_lbl.setText("正在连接 SMTP 服务器发送测试邮件，请稍候…")
        self.status_lbl.setStyleSheet("font-size: 11.5px; color: #2563EB;")

        self._test_worker = _TestEmailWorker(payload)
        self._test_worker.succeeded.connect(self._on_test_ok)
        self._test_worker.failed.connect(self._on_test_fail)
        self._test_worker.start()

    def _on_test_ok(self, res: dict):
        self.test_btn.setEnabled(True)
        self.test_btn.setText("发送测试邮件")
        msg = res.get("message") or "测试邮件发送成功"
        self.status_lbl.setText(f"✅ {msg}（请记得点击右下角「保存配置」）")
        self.status_lbl.setStyleSheet("font-size: 11.5px; color: #047857; font-weight: 600;")

    def _on_test_fail(self, err: str):
        self.test_btn.setEnabled(True)
        self.test_btn.setText("发送测试邮件")
        self.status_lbl.setText(f"❌ {err}")
        self.status_lbl.setStyleSheet("font-size: 11.5px; color: #DC2626;")

    def _save(self):
        payload = self._collect_payload()
        try:
            save_report_email_config(payload)
        except Exception as exc:
            QMessageBox.warning(self, "保存失败", str(exc))
            return
        self.accept()
