"""Codex CLI AI Service.

Bridges the local Codex CLI subscription to provide AI investment assistant capabilities
without requiring manual API key configuration or extra token billing.
Supports multi-dimensional contextual filtering across Person, Channel, and Ticker.
"""
import json
import os
import re
import shutil
import sqlite3
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

from portfolio.paths import API_CONFIG_PATH, DATABASE_PATH, PROJECT_DIR, monitor_cache_path, quote_cache_path

SUPPORTED_AI_PROVIDERS = ("codex", "gemini", "google_api")
DEFAULT_GOOGLE_API_MODEL = "gemini-3.8-flash"
DEFAULT_GOOGLE_API_BUDGET_USD = Decimal("8.50")  # 为 $10/月额度预留 $1.50 安全缓冲
DEFAULT_GOOGLE_API_MAX_OUTPUT_TOKENS = 16384  # 思考模型需同时容纳 thinking + 最终正文 tokens
GOOGLE_API_MODELS = (
    "gemini-3.8-flash",
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-argon",
    "gemini-3.7-flash",
    "gemini-3.1-pro-preview",
    "gemini-2.5-flash",
)
# 保守估算单价（美元 / 百万 tokens）：(输入单价, 输出单价)，按 2026 官方标准价保守取值以防超额
GOOGLE_API_PRICING_USD_PER_M: dict[str, tuple[Decimal, Decimal]] = {
    "gemini-4-argon": (Decimal("4.00"), Decimal("20.00")),
    "gemini-4-carbon": (Decimal("4.00"), Decimal("20.00")),
    "gemini-4-neon": (Decimal("3.00"), Decimal("15.00")),
    "gemini-4-hydrogen": (Decimal("1.50"), Decimal("7.50")),
    "gemini-3.8-flash": (Decimal("1.50"), Decimal("7.50")),
    "gemini-3.7-flash": (Decimal("1.50"), Decimal("7.50")),
    "gemini-3.1-pro-preview": (Decimal("4.00"), Decimal("18.00")),
    "gemini-2.5-flash": (Decimal("0.30"), Decimal("2.50")),
    "gemini-2.5-flash-lite": (Decimal("0.10"), Decimal("0.40")),
    "gemini-2.5-pro": (Decimal("2.50"), Decimal("15.00")),
}
_DEFAULT_CONSERVATIVE_PRICING = (Decimal("4.00"), Decimal("20.00"))
_GOOGLE_API_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"
_USAGE_LOCK = threading.Lock()

DEFAULT_AI_PROVIDER = "gemini"
DEFAULT_AGY_MODEL = "gemini-4-hydrogen-high"
AGY_DEFAULT_MODELS: tuple[tuple[str, str], ...] = (
    ("gemini-4-hydrogen-high", "Gemini 4 Hydrogen (High)"),
    ("gemini-4-hydrogen-medium", "Gemini 4 Hydrogen (Medium)"),
    ("gemini-4-hydrogen-xhigh", "Gemini 4 Hydrogen (XHigh)"),
    ("gemini-4-argon-medium", "Gemini 4 Argon (Medium)"),
    ("gemini-4-argon-high", "Gemini 4 Argon (High)"),
    ("gemini-4-neon-medium", "Gemini 4 Neon (Medium)"),
    ("gemini-4-neon-high", "Gemini 4 Neon (High)"),
    ("gemini-4-neon-xhigh", "Gemini 4 Neon (XHigh)"),
    ("gemini-4-carbon-medium", "Gemini 4 Carbon (Medium)"),
    ("gemini-4-carbon-high", "Gemini 4 Carbon (High)"),
    ("gemini-3.8-flash-medium", "Gemini 3.8 Flash (Medium)"),
    ("claude-opus-5-5-medium", "Claude Opus 5.5 (Medium)"),
    ("claude-opus-5-5-high", "Claude Opus 5.5 (High)"),
    ("claude-sonnet-5-5-medium", "Claude Sonnet 5.5 (Medium)"),
    ("claude-sonnet-5-5-high", "Claude Sonnet 5.5 (High)"),
)


def agy_model_config_path() -> Path:
    """返回本地 Antigravity CLI (agy) 模型偏好配置文件路径（支持环境变量覆盖）。"""
    override = os.environ.get("MONEY3_AGY_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return google_api_config_path().with_name("ai_agy_config.json")


def normalize_ai_provider(provider: str | None) -> str:
    """规范化 AI 引擎名称，未知值默认回退为 gemini。"""
    val = (provider or DEFAULT_AI_PROVIDER).strip().lower()
    return val if val in SUPPORTED_AI_PROVIDERS else DEFAULT_AI_PROVIDER


def google_api_config_path() -> Path:
    """返回本地 Google API 配置文件路径（支持环境变量覆盖）。"""
    override = os.environ.get("MONEY3_GOOGLE_API_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return quote_cache_path().parent / "google_api_config.json"


def google_api_usage_path() -> Path:
    """返回本地 Google API 月度用量统计文件路径（支持环境变量覆盖）。"""
    override = os.environ.get("MONEY3_GOOGLE_API_USAGE", "").strip()
    if override:
        return Path(override).expanduser()
    return google_api_config_path().with_name("google_api_usage.json")


def current_usage_month() -> str:
    """返回当前统计月份键（YYYY-MM）。"""
    return datetime.now().strftime("%Y-%m")


def _mask_api_key(api_key: str) -> str:
    key = (api_key or "").strip()
    if len(key) <= 8:
        return "*" * len(key)
    return f"{key[:4]}...{key[-4:]}"


def _fmt(val, prefix="", suffix="", signed=False, as_percent=False, default="—") -> str:
    """安全格式化数字，遇 None 或异常返回默认占位符，绝不抛出 TypeError"""
    if val is None or val == "":
        return default
    try:
        if isinstance(val, (Decimal, int, float)):
            num = Decimal(str(val))
            if as_percent:
                num = num * 100
                suffix = "%"
            sign_str = "+" if signed else ""
            return f"{prefix}{num:{sign_str},.2f}{suffix}"
        return str(val)
    except Exception:
        return str(val) if val is not None else default


class CodexAIService:
    """本地 Codex CLI 驱动的 AI 投顾服务"""

    @staticmethod
    def get_cli_path() -> str | None:
        """获取本地 codex 可执行文件的完整绝对路径"""
        found = shutil.which("codex")
        if found:
            return found
        for candidate in (
            Path.home() / ".local/bin/codex",
            Path("/opt/homebrew/bin/codex"),
            Path("/usr/local/bin/codex"),
        ):
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    @staticmethod
    def get_gemini_cli_path() -> str | None:
        """获取本地 gemini-cli 可执行文件的完整绝对路径"""
        found = shutil.which("gemini")
        if found:
            return found
        candidates = [
            Path("/opt/homebrew/bin/gemini"),
            Path("/usr/local/bin/gemini"),
            Path.home() / ".local/bin/gemini",
            Path.home() / ".npm-global/bin/gemini",
        ]
        nvm_dir = Path.home() / ".nvm/versions/node"
        if nvm_dir.is_dir():
            for node_ver in sorted(nvm_dir.iterdir(), reverse=True):
                candidates.append(node_ver / "bin/gemini")
        for candidate in candidates:
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    @staticmethod
    def get_agy_cli_path() -> str | None:
        """获取本地 Antigravity CLI (agy) 可执行文件的完整绝对路径"""
        found = shutil.which("agy")
        if found:
            return found
        for candidate in (
            Path.home() / ".local/bin/agy",
            Path("/opt/homebrew/bin/agy"),
            Path("/usr/local/bin/agy"),
            Path.home() / ".gemini/antigravity-cli/agy",
        ):
            if candidate.exists() and os.access(candidate, os.X_OK):
                return str(candidate)
        return None

    _login_status_cache: dict[str, dict] = {}
    _login_status_timestamp: dict[str, float] = {}
    _agy_models_cache: list[tuple[str, str]] | None = None

    @staticmethod
    def get_agy_model() -> str:
        """读取用户保存的 Antigravity CLI (agy) 默认模型，缺省回退 DEFAULT_AGY_MODEL。"""
        cfg_path = agy_model_config_path()
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    saved = str(data.get("model") or "").strip()
                    if saved:
                        return saved
            except Exception:
                pass
        return DEFAULT_AGY_MODEL

    @staticmethod
    def save_agy_model(model: str) -> Path:
        """持久化用户选择的 Antigravity CLI (agy) 模型。"""
        cfg_path = agy_model_config_path()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        clean_model = (model or "").strip() or DEFAULT_AGY_MODEL
        cfg_path.write_text(json.dumps({"model": clean_model}, ensure_ascii=False, indent=2), encoding="utf-8")
        return cfg_path

    @classmethod
    def list_agy_models(cls, force: bool = False, timeout: float = 20.0) -> list[tuple[str, str]]:
        """通过 `agy models` 动态获取本机 Antigravity CLI 当前可用模型列表 (model_id, label)。"""
        if not force and cls._agy_models_cache:
            return list(cls._agy_models_cache)
        agy_cli = cls.get_agy_cli_path()
        if not agy_cli:
            return list(AGY_DEFAULT_MODELS)
        try:
            res = subprocess.run(
                [agy_cli, "models"],
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            if res.returncode != 0:
                return list(AGY_DEFAULT_MODELS)
            parsed: list[tuple[str, str]] = []
            seen: set[str] = set()
            for raw_line in res.stdout.splitlines():
                line = raw_line.strip()
                if not line or line.lower().startswith("fetching"):
                    continue
                if "\t" in line:
                    m_id, m_label = line.split("\t", 1)
                else:
                    parts = line.split(None, 1)
                    m_id = parts[0]
                    m_label = parts[1] if len(parts) > 1 else parts[0]
                m_id = m_id.strip()
                m_label = m_label.strip() or m_id
                if m_id and m_id not in seen and " " not in m_id:
                    seen.add(m_id)
                    parsed.append((m_id, m_label))
            if parsed:
                cls._agy_models_cache = parsed
                return list(parsed)
        except Exception:
            pass
        return list(AGY_DEFAULT_MODELS)

    @staticmethod
    def _read_active_google_account(gemini_dir: Path) -> str:
        accounts_file = gemini_dir / "google_accounts.json"
        if accounts_file.exists():
            try:
                acct_data = json.loads(accounts_file.read_text(encoding="utf-8"))
                active = (acct_data.get("active") or "").strip()
                if active:
                    return active
            except Exception:
                pass
        return ""

    @classmethod
    def _check_gemini_login_status(cls) -> dict:
        agy_cli = cls.get_agy_cli_path()
        gemini_cli = cls.get_gemini_cli_path()
        gemini_dir = Path.home() / ".gemini"
        oauth_file = gemini_dir / "oauth_creds.json"
        has_env_key = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
        has_oauth = oauth_file.exists() and oauth_file.stat().st_size > 2
        has_agy_state = (gemini_dir / "antigravity").is_dir() or has_oauth
        active_account = cls._read_active_google_account(gemini_dir)

        # Google 已将个人账户从旧版 gemini-cli 迁移至 Antigravity CLI (agy)；仅在显式使用 API Key 时优先走 gemini-cli
        if gemini_cli and has_env_key:
            return {
                "installed": True,
                "logged_in": True,
                "account_type": "Gemini API Key",
                "message": "Gemini CLI 已就绪 (API Key)",
            }

        if agy_cli and (has_agy_state or active_account):
            acct_label = f"{active_account} · Antigravity" if active_account else "Antigravity"
            return {
                "installed": True,
                "logged_in": True,
                "account_type": acct_label,
                "message": f"Gemini (Antigravity CLI) 已就绪 ({active_account or '已认证'})",
            }

        if agy_cli:
            return {
                "installed": True,
                "logged_in": False,
                "account_type": "",
                "message": "未检测到 Google 登录凭证，请在终端或 Antigravity 中完成账号登录",
            }

        if gemini_cli:
            return {
                "installed": True,
                "logged_in": False,
                "account_type": "",
                "message": "Google 个人账号已不再支持旧版 gemini-cli，请安装 agy 或配置 GEMINI_API_KEY",
            }

        return {
            "installed": False,
            "logged_in": False,
            "account_type": "",
            "message": "未检测到 Gemini / Antigravity CLI，请安装 agy 或配置 GEMINI_API_KEY",
        }

    @staticmethod
    def _parse_positive_decimal(raw, default: Decimal) -> Decimal:
        try:
            val = Decimal(str(raw))
            return val if val >= Decimal("0") else default
        except Exception:
            return default

    @staticmethod
    def _parse_max_output_tokens(raw) -> int:
        try:
            val = int(raw)
            return max(256, min(val, 65536))
        except Exception:
            return DEFAULT_GOOGLE_API_MAX_OUTPUT_TOKENS

    @classmethod
    def get_google_api_config(cls) -> dict:
        """读取本地 Google API 配置（本地配置文件 > api_config.json > 环境变量）。"""
        model = DEFAULT_GOOGLE_API_MODEL
        budget = DEFAULT_GOOGLE_API_BUDGET_USD
        max_output_tokens = DEFAULT_GOOGLE_API_MAX_OUTPUT_TOKENS

        cfg_path = google_api_config_path()
        if cfg_path.is_file():
            try:
                data = json.loads(cfg_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    saved_model = str(data.get("model") or "").strip()
                    if saved_model:
                        model = saved_model
                    if data.get("monthly_budget_usd") is not None:
                        budget = cls._parse_positive_decimal(data.get("monthly_budget_usd"), budget)
                    if data.get("max_output_tokens") is not None:
                        max_output_tokens = cls._parse_max_output_tokens(data.get("max_output_tokens"))
                    saved_key = str(data.get("api_key") or "").strip()
                    if saved_key:
                        return {
                            "api_key": saved_key,
                            "model": model,
                            "monthly_budget_usd": str(budget),
                            "max_output_tokens": max_output_tokens,
                            "source": "本地配置",
                        }
            except Exception:
                pass

        if API_CONFIG_PATH.is_file():
            try:
                root_cfg = json.loads(API_CONFIG_PATH.read_text(encoding="utf-8"))
                if isinstance(root_cfg, dict):
                    root_key = str(
                        root_cfg.get("google_api_key")
                        or root_cfg.get("gemini_api_key")
                        or ""
                    ).strip()
                    root_model = str(root_cfg.get("google_api_model") or "").strip()
                    if root_model:
                        model = root_model
                    if root_cfg.get("google_api_monthly_budget_usd") is not None:
                        budget = cls._parse_positive_decimal(
                            root_cfg.get("google_api_monthly_budget_usd"), budget
                        )
                    if root_key:
                        return {
                            "api_key": root_key,
                            "model": model,
                            "monthly_budget_usd": str(budget),
                            "max_output_tokens": max_output_tokens,
                            "source": "api_config.json",
                        }
            except Exception:
                pass

        for env_name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
            env_key = os.environ.get(env_name, "").strip()
            if env_key:
                return {
                    "api_key": env_key,
                    "model": model,
                    "monthly_budget_usd": str(budget),
                    "max_output_tokens": max_output_tokens,
                    "source": f"环境变量 {env_name}",
                }

        return {
            "api_key": "",
            "model": model,
            "monthly_budget_usd": str(budget),
            "max_output_tokens": max_output_tokens,
            "source": "",
        }

    @classmethod
    def save_google_api_config(
        cls,
        api_key: str,
        model: str | None = None,
        monthly_budget_usd: Decimal | str | float | None = None,
        max_output_tokens: int | None = None,
    ) -> Path:
        """持久化 Google API Key、默认模型与月度安全预算上限到本地目录（权限 0600）。"""
        cfg_path = google_api_config_path()
        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        existing = cls.get_google_api_config()
        clean_key = (api_key or "").strip()
        clean_model = (model or "").strip() or DEFAULT_GOOGLE_API_MODEL
        budget = (
            cls._parse_positive_decimal(monthly_budget_usd, DEFAULT_GOOGLE_API_BUDGET_USD)
            if monthly_budget_usd is not None
            else cls._parse_positive_decimal(existing.get("monthly_budget_usd"), DEFAULT_GOOGLE_API_BUDGET_USD)
        )
        tokens_limit = (
            cls._parse_max_output_tokens(max_output_tokens)
            if max_output_tokens is not None
            else cls._parse_max_output_tokens(existing.get("max_output_tokens"))
        )
        payload = {
            "api_key": clean_key,
            "model": clean_model,
            "monthly_budget_usd": f"{budget:.2f}",
            "max_output_tokens": tokens_limit,
        }
        cfg_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        try:
            os.chmod(cfg_path, 0o600)
        except Exception:
            pass
        cls._login_status_cache.pop("google_api", None)
        cls._login_status_timestamp.pop("google_api", None)
        return cfg_path

    @staticmethod
    def _estimate_google_api_cost(model: str, prompt_tokens: int, output_tokens: int) -> Decimal:
        """按模型保守公开单价估算单次请求费用（USD），支持带日期/preview 后缀的模型前缀匹配。"""
        clean_model = (model or "").strip().lower()
        pricing = GOOGLE_API_PRICING_USD_PER_M.get(clean_model)
        if pricing is None:
            for prefix, prices in GOOGLE_API_PRICING_USD_PER_M.items():
                if clean_model.startswith(prefix):
                    pricing = prices
                    break
        in_price, out_price = pricing or _DEFAULT_CONSERVATIVE_PRICING
        million = Decimal("1000000")
        in_cost = (Decimal(max(0, prompt_tokens)) * in_price) / million
        out_cost = (Decimal(max(0, output_tokens)) * out_price) / million
        return (in_cost + out_cost).quantize(Decimal("0.000001"))

    @classmethod
    def list_google_api_models(cls, api_key: str | None = None, timeout: float = 15.0) -> list[str]:
        """调用 Google Gemini API /v1beta/models 实时拉取当前账号支持 generateContent 的最新模型列表。"""
        key = (api_key or "").strip() or cls.get_google_api_config().get("api_key", "").strip()
        if not key:
            raise RuntimeError("请先输入或配置 Google API Key，再拉取可用模型列表。")
        req = urllib.request.Request(
            f"{_GOOGLE_API_BASE_URL}?pageSize=100",
            method="GET",
            headers={"x-goog-api-key": key},
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="replace"))
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8", errors="replace")
            except Exception:
                pass
            raise RuntimeError(f"拉取模型列表失败 (HTTP {exc.code}): {detail[:300]}") from exc
        except Exception as exc:
            raise RuntimeError(f"拉取模型列表网络异常: {exc}") from exc

        models: list[str] = []
        for item in data.get("models") or []:
            if not isinstance(item, dict):
                continue
            methods = item.get("supportedGenerationMethods") or []
            if "generateContent" not in methods:
                continue
            name = str(item.get("name") or "").strip()
            if name.startswith("models/"):
                name = name[len("models/"):]
            if name.startswith("gemini-"):
                models.append(name)

        # 按最新代次（gemini-4 > gemini-3 > gemini-2.5）倒序展示
        def _sort_key(m: str):
            for idx, prefix in enumerate(("gemini-4", "gemini-3.8", "gemini-3.7", "gemini-3", "gemini-2.5")):
                if m.startswith(prefix):
                    return (idx, m)
            return (99, m)

        return sorted(dict.fromkeys(models), key=_sort_key)

    @classmethod
    def get_google_api_monthly_usage(cls, month: str | None = None) -> dict:
        """读取指定月份（默认当月）的 Google API 估算用量。"""
        target_month = month or current_usage_month()
        usage_path = google_api_usage_path()
        default_entry = {
            "month": target_month,
            "requests": 0,
            "prompt_tokens": 0,
            "output_tokens": 0,
            "estimated_cost_usd": "0.000000",
        }
        with _USAGE_LOCK:
            if not usage_path.is_file():
                return default_entry
            try:
                all_data = json.loads(usage_path.read_text(encoding="utf-8"))
                if isinstance(all_data, dict) and isinstance(all_data.get(target_month), dict):
                    entry = all_data[target_month]
                    return {
                        "month": target_month,
                        "requests": int(entry.get("requests") or 0),
                        "prompt_tokens": int(entry.get("prompt_tokens") or 0),
                        "output_tokens": int(entry.get("output_tokens") or 0),
                        "estimated_cost_usd": str(
                            cls._parse_positive_decimal(entry.get("estimated_cost_usd"), Decimal("0"))
                        ),
                    }
            except Exception:
                pass
        return default_entry

    @classmethod
    def record_google_api_usage(cls, model: str, prompt_tokens: int, output_tokens: int) -> dict:
        """累加当月 Google API 请求次数、Token 与估算费用。"""
        target_month = current_usage_month()
        cost = cls._estimate_google_api_cost(model, prompt_tokens, output_tokens)
        usage_path = google_api_usage_path()
        with _USAGE_LOCK:
            usage_path.parent.mkdir(parents=True, exist_ok=True)
            all_data = {}
            if usage_path.is_file():
                try:
                    loaded = json.loads(usage_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        all_data = loaded
                except Exception:
                    all_data = {}
            cur = all_data.get(target_month) if isinstance(all_data.get(target_month), dict) else {}
            prev_cost = cls._parse_positive_decimal(cur.get("estimated_cost_usd"), Decimal("0"))
            updated = {
                "requests": int(cur.get("requests") or 0) + 1,
                "prompt_tokens": int(cur.get("prompt_tokens") or 0) + max(0, int(prompt_tokens)),
                "output_tokens": int(cur.get("output_tokens") or 0) + max(0, int(output_tokens)),
                "estimated_cost_usd": f"{(prev_cost + cost).quantize(Decimal('0.000001'))}",
                "last_model": model,
                "updated_at": datetime.now().isoformat(timespec="seconds"),
            }
            all_data[target_month] = updated
            usage_path.write_text(json.dumps(all_data, ensure_ascii=False, indent=2), encoding="utf-8")
        cls._login_status_cache.pop("google_api", None)
        cls._login_status_timestamp.pop("google_api", None)
        return {"month": target_month, **updated, "last_call_cost_usd": str(cost)}

    @classmethod
    def set_google_api_monthly_spent(cls, spent_usd: Decimal | str | float, month: str | None = None) -> dict:
        """手动校准当月已用金额（例如对照 GCP/AI Studio 账单归零或对齐）。"""
        target_month = month or current_usage_month()
        spent = cls._parse_positive_decimal(spent_usd, Decimal("0")).quantize(Decimal("0.000001"))
        usage_path = google_api_usage_path()
        with _USAGE_LOCK:
            usage_path.parent.mkdir(parents=True, exist_ok=True)
            all_data = {}
            if usage_path.is_file():
                try:
                    loaded = json.loads(usage_path.read_text(encoding="utf-8"))
                    if isinstance(loaded, dict):
                        all_data = loaded
                except Exception:
                    all_data = {}
            cur = all_data.get(target_month) if isinstance(all_data.get(target_month), dict) else {}
            cur["estimated_cost_usd"] = str(spent)
            cur["calibrated_at"] = datetime.now().isoformat(timespec="seconds")
            all_data[target_month] = cur
            usage_path.write_text(json.dumps(all_data, ensure_ascii=False, indent=2), encoding="utf-8")
        cls._login_status_cache.pop("google_api", None)
        cls._login_status_timestamp.pop("google_api", None)
        return cls.get_google_api_monthly_usage(target_month)

    @classmethod
    def _check_google_api_status(cls) -> dict:
        cfg = cls.get_google_api_config()
        api_key = cfg.get("api_key", "")
        model = cfg.get("model") or DEFAULT_GOOGLE_API_MODEL
        source = cfg.get("source") or "本地配置"
        budget = cls._parse_positive_decimal(cfg.get("monthly_budget_usd"), DEFAULT_GOOGLE_API_BUDGET_USD)
        usage = cls.get_google_api_monthly_usage()
        spent = cls._parse_positive_decimal(usage.get("estimated_cost_usd"), Decimal("0"))
        budget_exceeded = budget > Decimal("0") and spent >= budget
        budget_warning = budget > Decimal("0") and not budget_exceeded and spent >= (budget * Decimal("0.8"))

        if api_key:
            return {
                "installed": True,
                "logged_in": not budget_exceeded,
                "budget_exceeded": budget_exceeded,
                "budget_warning": budget_warning,
                "spent_usd": f"{spent:.2f}",
                "budget_usd": f"{budget:.2f}",
                "account_type": f"{model} · ${spent:.2f}/${budget:.2f}",
                "model": model,
                "source": source,
                "message": (
                    f"已触发月度预算熔断（本月预估 ${spent:.2f} / 上限 ${budget:.2f}），已禁止继续调用"
                    if budget_exceeded
                    else f"Google API 已就绪 ({source} · 模型 {model} · 本月 ${spent:.2f}/${budget:.2f})"
                ),
            }
        return {
            "installed": True,
            "logged_in": False,
            "budget_exceeded": False,
            "budget_warning": False,
            "spent_usd": f"{spent:.2f}",
            "budget_usd": f"{budget:.2f}",
            "account_type": "",
            "model": model,
            "source": "",
            "message": "未配置 Google API Key，请点击「配置 Google API」或设置 GEMINI_API_KEY",
        }

    @classmethod
    def check_login_status(cls, force: bool = False, cache_ttl: float = 120.0, provider: str = "gemini") -> dict:
        """
        检查 AI 引擎（codex / gemini / google_api）可用状态（带按引擎缓存与超时防卡死机制）
        :param force: 是否强制重新检测外部进程（默认 False，复用有效缓存）
        :param cache_ttl: 缓存有效期（秒），默认 120 秒
        :param provider: AI 引擎标识（"codex"、"gemini" 或 "google_api"）
        :return: 包含 installed, logged_in, account_type, message, provider 等状态字典
        """
        prov = normalize_ai_provider(provider)
        now = time.time()
        cached = cls._login_status_cache.get(prov)
        cached_at = cls._login_status_timestamp.get(prov, 0.0)
        if not force and cached is not None and (now - cached_at < cache_ttl):
            return cached

        if prov == "gemini":
            res_dict = {**cls._check_gemini_login_status(), "provider": "gemini"}
            cls._login_status_cache[prov] = res_dict
            cls._login_status_timestamp[prov] = now
            return res_dict

        if prov == "google_api":
            res_dict = {**cls._check_google_api_status(), "provider": "google_api"}
            cls._login_status_cache[prov] = res_dict
            cls._login_status_timestamp[prov] = now
            return res_dict

        cli = cls.get_cli_path()
        if not cli:
            res_dict = {
                "provider": "codex",
                "installed": False,
                "logged_in": False,
                "account_type": "",
                "message": "未检测到 codex CLI，请确认已安装到 PATH 或 ~/.local/bin/codex",
            }
            cls._login_status_cache[prov] = res_dict
            cls._login_status_timestamp[prov] = now
            return res_dict

        try:
            res = subprocess.run([cli, "login", "status"], capture_output=True, text=True, timeout=8)
            output = (res.stdout + res.stderr).strip()
            is_logged_in = res.returncode == 0 and "Logged in" in output
            account_type = ""
            if "Logged in using" in output:
                account_type = output.split("Logged in using", 1)[1].strip()
            elif is_logged_in:
                account_type = "已认证"

            res_dict = {
                "provider": "codex",
                "installed": True,
                "logged_in": is_logged_in,
                "account_type": account_type,
                "message": output if is_logged_in else "未登录或登录已失效，请在终端执行 codex login",
            }
            cls._login_status_cache[prov] = res_dict
            cls._login_status_timestamp[prov] = now
            return res_dict
        except subprocess.TimeoutExpired:
            return {"provider": "codex", "installed": True, "logged_in": False, "account_type": "", "message": "检查登录超时"}
        except Exception as e:
            return {"provider": "codex", "installed": True, "logged_in": False, "account_type": "", "message": f"状态检查异常: {e}"}

    @classmethod
    def _resolve_focus_symbols(
        cls,
        analytics,
        symbol: str | None = None,
        person_name: str | None = None,
        channel_names: tuple[str, ...] | None = None,
    ) -> tuple[list[str], list[str]]:
        """解析焦点标的与大盘参照标的（单股模式自动穿透杠杆 ETF 正股；全局模式取持仓市值 Top 5）。"""
        from portfolio.services.earnings_links import DEFAULT_LINKS

        focus: list[str] = []
        seen_focus: set[str] = set()

        def _add_focus(raw_sym: str | None) -> None:
            s = str(raw_sym or "").split(" · ")[0].strip().upper().removesuffix(".US")
            if s and s not in seen_focus:
                seen_focus.add(s)
                focus.append(s)

        target_sym = str(symbol or "").split(" · ")[0].strip().upper().removesuffix(".US") if symbol and symbol not in ("全部股票", "全部标的") else ""
        if target_sym:
            _add_focus(target_sym)
            mapped = DEFAULT_LINKS.get(f"{target_sym}.US", "")
            if mapped:
                _add_focus(mapped)
        elif analytics and getattr(analytics, "reports", None):
            target_person = person_name.strip() if person_name and person_name not in ("全部启用人员", "全部人员") else None
            target_channels = tuple(ch.strip() for ch in channel_names) if channel_names and "全部渠道" not in channel_names else None
            mv_by_sym: dict[str, Decimal] = {}
            person_assets = analytics.reports.get("人员资产")
            if person_assets and person_assets.rows:
                for row in person_assets.rows:
                    r_person = str(row.values[0]) if len(row.values) > 0 else ""
                    r_channel = str(row.values[1]) if len(row.values) > 1 else ""
                    r_ticker = str(row.values[2]).strip().upper().removesuffix(".US") if len(row.values) > 2 else ""
                    r_status = str(row.values[4]) if len(row.values) > 4 else ""
                    if r_status != "持有中" or not r_ticker:
                        continue
                    if target_person and target_person not in r_person:
                        continue
                    if target_channels and not any(ch in r_channel for ch in target_channels):
                        continue
                    raw_mv = row.values[7] if len(row.values) > 7 else None
                    mv_d = raw_mv if isinstance(raw_mv, Decimal) else Decimal("0")
                    mv_by_sym[r_ticker] = mv_by_sym.get(r_ticker, Decimal("0")) + abs(mv_d)
            for sym_code, _ in sorted(mv_by_sym.items(), key=lambda kv: -kv[1])[:5]:
                _add_focus(sym_code)

        all_syms = list(focus)
        for bm in ("SPY", "QQQ"):
            if bm not in seen_focus:
                all_syms.append(bm)
        return focus, all_syms

    @classmethod
    def _load_local_daily_closes(
        cls,
        db_path: str | Path | None,
        analytics,
        symbols: list[str],
        limit: int = 30,
    ) -> dict[str, list[tuple[str, Decimal]]]:
        """严格只读查询本地 SQLite market_prices(DAILY_CLOSE) 与每日持仓收益，返回最近 limit 个交易日收盘价序列。"""
        clean_syms = sorted({str(s).strip().upper().removesuffix(".US") for s in symbols if s and str(s).strip()})
        if not clean_syms:
            return {}

        by_sym_date: dict[str, dict[str, Decimal]] = {}

        # 1. 从本地 SQLite market_prices 只读提取 DAILY_CLOSE
        resolved_db = Path(db_path) if db_path else DATABASE_PATH
        if resolved_db and resolved_db.is_file():
            try:
                conn = sqlite3.connect(f"file:{resolved_db}?mode=ro", uri=True)
                try:
                    has_mp = conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='market_prices'"
                    ).fetchone()
                    if has_mp:
                        ph = ",".join("?" for _ in clean_syms)
                        rows = conn.execute(
                            f"SELECT REPLACE(UPPER(symbol), '.US', ''), trade_date, price_e8 "
                            f"FROM market_prices "
                            f"WHERE price_type = 'DAILY_CLOSE' "
                            f"AND REPLACE(UPPER(symbol), '.US', '') IN ({ph}) "
                            f"ORDER BY trade_date ASC",
                            clean_syms,
                        ).fetchall()
                        for sym_u, td_str, p_e8 in rows:
                            td_clean = str(td_str or "").strip()[:10]
                            if not sym_u or not td_clean or p_e8 is None:
                                continue
                            p_dec = Decimal(int(p_e8)) / Decimal("100000000")
                            if p_dec > 0:
                                by_sym_date.setdefault(sym_u, {})[td_clean] = p_dec
                finally:
                    conn.close()
            except Exception:
                pass

        # 2. 用 analytics 的「每日持仓收益」补充缺失日期收盘价
        daily_rep = analytics.reports.get("每日持仓收益") if analytics and getattr(analytics, "reports", None) else None
        if daily_rep and getattr(daily_rep, "rows", None):
            cols = list(daily_rep.columns)
            idx = {name: i for i, name in enumerate(cols)}
            d_idx = idx.get("日期", idx.get("交易日期", 0))
            s_idx = idx.get("Ticker", idx.get("股票", idx.get("代码", 3)))
            c_idx = idx.get("日末收盘价($)", idx.get("收盘价($)", idx.get("收盘价", 10)))
            sym_set = set(clean_syms)
            for row in daily_rep.rows:
                vals = row.values
                if max(d_idx, s_idx, c_idx) >= len(vals):
                    continue
                td_clean = str(vals[d_idx] or "").strip()[:10]
                sym_u = str(vals[s_idx] or "").strip().upper().removesuffix(".US")
                raw_cp = vals[c_idx]
                if not td_clean or sym_u not in sym_set or raw_cp is None or raw_cp == "":
                    continue
                try:
                    cp_dec = raw_cp if isinstance(raw_cp, Decimal) else Decimal(str(raw_cp))
                except Exception:
                    continue
                if cp_dec > 0:
                    by_sym_date.setdefault(sym_u, {}).setdefault(td_clean, cp_dec)

        out: dict[str, list[tuple[str, Decimal]]] = {}
        for sym in clean_syms:
            dmap = by_sym_date.get(sym)
            if not dmap:
                continue
            items = sorted(dmap.items(), key=lambda kv: kv[0])
            out[sym] = items[-limit:]
        return out

    @classmethod
    def _open_monitor_store(cls):
        """查找已存在的本地 monitoring.sqlite3（只读/复用已缓存日 K 线），不存在时返回 None。"""
        from portfolio.services.monitor_store import MonitorStore

        candidates = [
            monitor_cache_path(),
            Path.home() / "Library/Application Support/MoneyPortfolio/Money Portfolio/monitoring.sqlite3",
            PROJECT_DIR / "monitoring.sqlite3",
            PROJECT_DIR / "数据库" / "monitoring.sqlite3",
        ]
        for p in candidates:
            if p and p.is_file():
                try:
                    return MonitorStore(p)
                except Exception:
                    continue
        return None

    @classmethod
    def _fetch_yahoo_daily_bars(cls, sym: str, limit: int = 60):
        """联网拉取 Yahoo Finance Chart API (range=3mo&interval=1d) 完整 OHLCV DailyBar。"""
        from portfolio.domain.technical_indicators import DailyBar

        clean = str(sym or "").strip().upper().removesuffix(".US")
        if not clean:
            return []
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/"
            f"{urllib.parse.quote(clean)}?range=3mo&interval=1d"
        )
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 Money3/1.0"})
        with urllib.request.urlopen(req, timeout=6) as resp:
            payload = json.loads(resp.read().decode("utf-8", errors="replace"))

        results = (payload.get("chart") or {}).get("result") or []
        if not results or not isinstance(results[0], dict):
            return []
        res0 = results[0]
        timestamps = res0.get("timestamp") or []
        quotes = ((res0.get("indicators") or {}).get("quote") or [{}])[0] or {}
        opens = quotes.get("open") or []
        highs = quotes.get("high") or []
        lows = quotes.get("low") or []
        closes = quotes.get("close") or []
        volumes = quotes.get("volume") or []

        ny_tz = ZoneInfo("America/New_York")
        by_day: dict[date, DailyBar] = {}
        for i, ts in enumerate(timestamps):
            if ts is None or i >= len(closes) or i >= len(opens) or i >= len(highs) or i >= len(lows):
                continue
            raw_o, raw_h, raw_l, raw_c = opens[i], highs[i], lows[i], closes[i]
            raw_v = volumes[i] if i < len(volumes) else 0
            if any(v is None for v in (raw_o, raw_h, raw_l, raw_c)):
                continue
            try:
                o_d = Decimal(str(raw_o))
                h_d = Decimal(str(raw_h))
                l_d = Decimal(str(raw_l))
                c_d = Decimal(str(raw_c))
                v_d = Decimal(str(raw_v if raw_v is not None else 0))
            except Exception:
                continue
            if min(o_d, h_d, l_d, c_d) <= 0 or v_d < 0:
                continue
            # 规范高低价包容开收盘，防极端数据源微小舍入毛刺触发 DailyBar 校验异常
            norm_low = min(l_d, o_d, c_d)
            norm_high = max(h_d, o_d, c_d)
            bar_day = datetime.fromtimestamp(int(ts), tz=ZoneInfo("UTC")).astimezone(ny_tz).date()
            try:
                by_day[bar_day] = DailyBar(
                    day=bar_day,
                    open=o_d,
                    high=norm_high,
                    low=norm_low,
                    close=c_d,
                    volume=v_d,
                )
            except Exception:
                continue

        ordered = [by_day[d] for d in sorted(by_day)]
        return ordered[-limit:] if limit > 0 else ordered

    @classmethod
    def _load_daily_ohlcv_bars(
        cls,
        symbols: list[str],
        *,
        db_path: str | Path | None = None,
        analytics=None,
        allow_network: bool = True,
        limit: int = 60,
    ) -> dict[str, list]:
        """3级优先级获取完整日 K 线 OHLCV：1) MonitorStore 本地零延迟；2) Yahoo Chart API；3) 空则返回供仅收盘价兜底。"""
        clean_syms = []
        seen: set[str] = set()
        for raw_s in symbols:
            s = str(raw_s or "").strip().upper().removesuffix(".US")
            if s and s not in seen:
                seen.add(s)
                clean_syms.append(s)
        if not clean_syms:
            return {}

        result: dict[str, list] = {}
        stale_fallback: dict[str, list] = {}
        need_network: list[str] = []
        fresh_cutoff = date.today() - timedelta(days=2)

        # 第一优先级：本地 MonitorStore
        store = None
        try:
            store = cls._open_monitor_store()
        except Exception:
            store = None

        for sym in clean_syms:
            local_bars = []
            if store is not None:
                try:
                    local_bars = store.bars(f"{sym}.US") or store.bars(sym) or []
                except Exception:
                    local_bars = []
            if local_bars:
                trimmed = local_bars[-limit:]
                if trimmed[-1].day >= fresh_cutoff:
                    result[sym] = trimmed
                    continue
                stale_fallback[sym] = trimmed
            need_network.append(sym)

        # 第二优先级：并发联网拉取 Yahoo Finance Chart API
        if allow_network and need_network:
            try:
                pool = ThreadPoolExecutor(max_workers=min(4, len(need_network)))
                futs = {pool.submit(cls._fetch_yahoo_daily_bars, s, limit): s for s in need_network}
                try:
                    for fut in as_completed(futs, timeout=8.0):
                        sym = futs[fut]
                        try:
                            bars = fut.result()
                            if bars:
                                result[sym] = bars[-limit:]
                        except Exception:
                            pass
                finally:
                    pool.shutdown(wait=False)
            except Exception:
                pass

        for sym in need_network:
            if sym not in result and sym in stale_fallback:
                result[sym] = stale_fallback[sym]

        return result

    @classmethod
    def _describe_candle_pattern(
        cls,
        bar,
        prev_close: Decimal | None,
        vol_ratio_20: Decimal | None,
    ) -> str:
        """纯 Decimal 规则识别单日 K 线形态与量价特征。"""
        tags: list[str] = []
        rng = bar.high - bar.low
        body = abs(bar.close - bar.open)
        upper_wick = bar.high - max(bar.open, bar.close)
        lower_wick = min(bar.open, bar.close) - bar.low
        is_up = (bar.close >= prev_close) if prev_close is not None else (bar.close >= bar.open)

        if rng > 0 and body <= rng * Decimal("0.12"):
            tags.append("十字星")
        elif body > 0:
            if lower_wick > body * Decimal("1.5"):
                tags.append("长下影")
            if upper_wick > body * Decimal("1.5"):
                tags.append("长上影")
        else:
            if lower_wick > 0 and upper_wick == 0:
                tags.append("T字长下影")
            elif upper_wick > 0 and lower_wick == 0:
                tags.append("倒T长上影")

        if vol_ratio_20 is not None:
            if vol_ratio_20 >= Decimal("1.3"):
                tags.append("放量阳线" if is_up else "放量阴线")
            elif vol_ratio_20 <= Decimal("0.8"):
                tags.append("缩量反弹" if is_up else "缩量回调")
        if not tags:
            tags.append("阳线" if bar.close > bar.open else ("阴线" if bar.close < bar.open else "平盘"))
        return "·".join(tags)

    @classmethod
    def _format_symbol_technicals(
        cls,
        sym: str,
        series_closes: list[tuple[str, Decimal]],
        quote: dict | None = None,
        *,
        bars: list | None = None,
        is_benchmark: bool = False,
    ) -> str:
        """使用纯 Decimal 与 technical_indicators 格式化标的走势、完整 OHLCV 量价结构、均线/MACD/BOLL/RSI14 与实时报价。"""
        from portfolio.domain.technical_indicators import rsi, sma, technicals

        parts: list[str] = []
        if bars:
            closes = [b.close for b in bars]
            latest_date = bars[-1].day.isoformat()
            latest_close = closes[-1]
        else:
            closes = [p for _, p in series_closes]
            latest_date = series_closes[-1][0] if series_closes else ""
            latest_close = closes[-1] if closes else None

        # 实时/盘后报价
        q_reg = q_reg_pct = q_ah = q_ah_pct = q_tot_pct = None
        if isinstance(quote, dict):
            for k, attr in (("regular_close", "q_reg"), ("regular_change_pct", "q_reg_pct"), ("after_hours_price", "q_ah"), ("after_hours_change_pct", "q_ah_pct"), ("total_change_pct", "q_tot_pct")):
                val = quote.get(k)
                if val is not None and val != "":
                    try:
                        d_val = val if isinstance(val, Decimal) else Decimal(str(val))
                        if attr == "q_reg":
                            q_reg = d_val
                        elif attr == "q_reg_pct":
                            q_reg_pct = d_val
                        elif attr == "q_ah":
                            q_ah = d_val
                        elif attr == "q_ah_pct":
                            q_ah_pct = d_val
                        elif attr == "q_tot_pct":
                            q_tot_pct = d_val
                    except Exception:
                        pass

        ref_price = q_reg if q_reg is not None else latest_close
        header = f"• {sym}" + (" [大盘基准]" if is_benchmark else "")
        if q_reg is not None:
            reg_txt = f"最新常规收盘: ${_fmt(q_reg)}"
            if q_reg_pct is not None:
                reg_txt += f" ({_fmt(q_reg_pct, signed=True, as_percent=True)})"
            if q_ah is not None:
                ah_txt = f" | 盘后: ${_fmt(q_ah)}"
                if q_ah_pct is not None:
                    ah_txt += f" ({_fmt(q_ah_pct, signed=True, as_percent=True)})"
                if q_tot_pct is not None:
                    ah_txt += f" | 综合: {_fmt(q_tot_pct, signed=True, as_percent=True)}"
                reg_txt += ah_txt
            parts.append(reg_txt)
        elif latest_close is not None:
            parts.append(f"本地最新收盘 ({latest_date}): ${_fmt(latest_close)}")

        if bars:
            tech, ind_series = technicals(bars, price=ref_price)

            chg_items = []
            if len(closes) >= 6 and closes[-6] > 0:
                chg_items.append(f"近5日 {_fmt(closes[-1] / closes[-6] - Decimal('1'), signed=True, as_percent=True)}")
            if len(closes) >= 21 and closes[-21] > 0:
                chg_items.append(f"近20日 {_fmt(closes[-1] / closes[-21] - Decimal('1'), signed=True, as_percent=True)}")
            if chg_items:
                parts.append("区间涨跌: " + " / ".join(chg_items))

            # 扩展均线 + RSI14
            ma_bits = []
            for p in (5, 10, 20, 50, 200):
                mv = tech.get(f"MA{p}")
                if mv is not None:
                    txt = f"MA{p}=${_fmt(mv)}"
                    if p == 20 and tech.get("DEV20") is not None:
                        txt += f" (偏离 {_fmt(tech['DEV20'] / Decimal('100'), signed=True, as_percent=True)})"
                    ma_bits.append(txt)
            rsi14 = tech.get("RSI14")
            ma_bits.append(f"RSI(14)={_fmt(rsi14)}" if rsi14 is not None else "RSI(14)=数据不足")
            parts.append("趋势与动量: " + " | ".join(ma_bits))

            # MACD + BOLL
            extra_bits = []
            dif, dea, macd_val = tech.get("DIF"), tech.get("DEA"), tech.get("MACD")
            if dif is not None and dea is not None and macd_val is not None:
                macd_arr = ind_series.get("MACD") or []
                prev_macd = macd_arr[-2] if len(macd_arr) >= 2 else None
                cross = "金叉多头" if dif >= dea else "死叉空头"
                if prev_macd is not None:
                    if abs(macd_val) > abs(prev_macd):
                        cross += "·柱体放大"
                    elif abs(macd_val) < abs(prev_macd):
                        cross += "·柱体收敛"
                extra_bits.append(f"MACD(DIF={_fmt(dif)}, DEA={_fmt(dea)}, 柱={_fmt(macd_val, signed=True)}, {cross})")
            b_up, b_mid, b_low = tech.get("BOLL_UP"), tech.get("BOLL_MID"), tech.get("BOLL_LOW")
            if b_up is not None and b_mid is not None and b_low is not None:
                b_pos = ""
                if ref_price is not None and b_up > b_low:
                    if ref_price >= b_up:
                        b_pos = " (突破上轨)"
                    elif ref_price <= b_low:
                        b_pos = " (跌破下轨)"
                    elif ref_price >= b_mid:
                        b_pos = " (中上轨之间)"
                    else:
                        b_pos = " (中下轨之间)"
                extra_bits.append(f"BOLL(20,2): 下轨${_fmt(b_low)} / 中轨${_fmt(b_mid)} / 上轨${_fmt(b_up)}{b_pos}")
            if extra_bits:
                parts.append(" | ".join(extra_bits))

            # 量能指标
            latest_vol = bars[-1].volume
            vma5 = tech.get("VMA5")
            vma20 = tech.get("VMA20")
            vol_bits = [f"最新成交量={int(latest_vol):,}"]
            if vma5 is not None and vma5 > 0:
                vr5 = latest_vol / vma5
                vol_bits.append(f"VMA5={int(vma5):,} (量比 {vr5:.2f}x)")
            if vma20 is not None and vma20 > 0:
                vr20 = latest_vol / vma20
                vol_bits.append(f"VMA20={int(vma20):,} (量比 {vr20:.2f}x)")
            if len(bars) >= 6 and vma5 is not None and vma20 is not None and vma20 > 0:
                trend_v = "近期明显放量" if vma5 >= vma20 * Decimal("1.15") else ("近期明显缩量" if vma5 <= vma20 * Decimal("0.85") else "量能平稳")
                vol_bits.append(trend_v)
            parts.append("量能结构: " + " | ".join(vol_bits))

            # 近 20 日高低区间
            win20_hi = max(b.high for b in bars[-20:])
            win20_lo = min(b.low for b in bars[-20:])
            pos_txt = ""
            if ref_price is not None and win20_hi > win20_lo:
                pos_pct = (ref_price - win20_lo) / (win20_hi - win20_lo)
                pos_txt = f" (当前位于区间 {_fmt(pos_pct, as_percent=True)} 分位)"
            parts.append(f"近20日高低区间: ${_fmt(win20_lo)} ~ ${_fmt(win20_hi)}{pos_txt}")

            # 仅焦点标的展示近 10 个交易日完整 OHLCV 明细表
            if not is_benchmark:
                vma20_arr = ind_series.get("VMA20") or []
                start_idx = max(0, len(bars) - 10)
                tbl_lines = ["  近10日OHLCV量价明细（日期 | 开 | 高 | 低 | 收 | 日涨跌 | 振幅 | 成交量 | 量比vs20 | 形态）:"]
                for idx_b in range(start_idx, len(bars)):
                    b = bars[idx_b]
                    prev_c = bars[idx_b - 1].close if idx_b > 0 else None
                    day_chg = ((b.close - prev_c) / prev_c) if (prev_c is not None and prev_c > 0) else None
                    amp = ((b.high - b.low) / prev_c) if (prev_c is not None and prev_c > 0) else ((b.high - b.low) / b.open if b.open > 0 else None)
                    vma20_i = vma20_arr[idx_b] if idx_b < len(vma20_arr) else None
                    vr20_i = (b.volume / vma20_i) if (vma20_i is not None and vma20_i > 0) else None
                    pat = cls._describe_candle_pattern(b, prev_c, vr20_i)
                    vr_txt = f"{vr20_i:.2f}x" if vr20_i is not None else "—"
                    tbl_lines.append(
                        f"    {b.day.strftime('%m-%d')} | O:${_fmt(b.open)} | H:${_fmt(b.high)} | L:${_fmt(b.low)} | C:${_fmt(b.close)} | "
                        f"{_fmt(day_chg, signed=True, as_percent=True)} | 振幅{_fmt(amp, as_percent=True)} | "
                        f"量{int(b.volume):,} | {vr_txt} | {pat}"
                    )
                parts.append("\n".join(tbl_lines))
        elif closes:
            chg_items = []
            if len(closes) >= 6 and closes[-6] > 0:
                chg_items.append(f"近5日 {_fmt(closes[-1] / closes[-6] - Decimal('1'), signed=True, as_percent=True)}")
            if len(closes) >= 21 and closes[-21] > 0:
                chg_items.append(f"近20日 {_fmt(closes[-1] / closes[-21] - Decimal('1'), signed=True, as_percent=True)}")
            if chg_items:
                parts.append("区间涨跌: " + " / ".join(chg_items))

            ma5 = sma(closes, 5)[-1]
            ma10 = sma(closes, 10)[-1]
            ma20 = sma(closes, 20)[-1]
            ma_bits = []
            if ma5 is not None:
                ma_bits.append(f"MA5=${_fmt(ma5)}")
            if ma10 is not None:
                ma_bits.append(f"MA10=${_fmt(ma10)}")
            if ma20 is not None:
                dev20 = ((ref_price - ma20) / ma20) if (ref_price is not None and ma20 > 0) else None
                ma20_txt = f"MA20=${_fmt(ma20)}"
                if dev20 is not None:
                    ma20_txt += f" (偏离 {_fmt(dev20, signed=True, as_percent=True)})"
                ma_bits.append(ma20_txt)

            rsi_vals = rsi(closes, 14)
            rsi14 = rsi_vals[-1] if rsi_vals else None
            ma_bits.append(f"RSI(14)={_fmt(rsi14)}" if rsi14 is not None else "RSI(14)=数据不足")
            parts.append("技术指标: " + " | ".join(ma_bits))

            win20 = closes[-20:]
            hi20, lo20 = max(win20), min(win20)
            pos_txt = ""
            if ref_price is not None and hi20 > lo20:
                pos_pct = (ref_price - lo20) / (hi20 - lo20)
                pos_txt = f" (当前位于区间 {_fmt(pos_pct, as_percent=True)} 分位)"
            parts.append(f"近20日区间: ${_fmt(lo20)} ~ ${_fmt(hi20)}{pos_txt}")

            if not is_benchmark:
                trail = " -> ".join(f"{d[5:]}:${_fmt(p)}" for d, p in series_closes[-10:])
                parts.append(f"近{min(10, len(series_closes))}日收盘轨迹: {trail}")

        if not parts:
            return f"{header}: 暂无本地历史收盘与实时报价数据"
        return f"{header}\n  " + "\n  ".join(parts)

    @classmethod
    def build_market_and_news_context(
        cls,
        symbols: list[str],
        *,
        db_path: str | Path | None = None,
        analytics=None,
        include_market_data: bool = True,
        include_news: bool = False,
        benchmark_symbols: tuple[str, ...] = ("SPY", "QQQ"),
    ) -> str:
        """构建本地历史收盘价走势、完整 OHLCV 日K与量价指标、最新盘后报价、未来财报与外围新闻上下文。"""
        if not include_market_data and not include_news:
            return ""

        from portfolio.services.after_hours_report import (
            fetch_after_hours_quotes,
            fetch_ticker_news,
            fetch_upcoming_earnings_events,
        )

        focus_syms: list[str] = []
        seen: set[str] = set()
        for raw_s in symbols:
            s = str(raw_s or "").split(" · ")[0].strip().upper().removesuffix(".US")
            if s and s not in seen:
                seen.add(s)
                focus_syms.append(s)

        all_syms = list(focus_syms)
        for bm in benchmark_symbols:
            if bm not in seen:
                all_syms.append(bm)

        blocks: list[str] = []

        if include_market_data and all_syms:
            bars_map = cls._load_daily_ohlcv_bars(
                focus_syms,
                db_path=db_path,
                analytics=analytics,
                allow_network=True,
                limit=60,
            ) if focus_syms else {}
            missing_close_syms = [s for s in all_syms if s not in bars_map]
            series_map = (
                cls._load_local_daily_closes(db_path, analytics, missing_close_syms, limit=30)
                if missing_close_syms
                else {}
            )
            quotes_map: dict[str, dict] = {}
            try:
                pool = ThreadPoolExecutor(max_workers=1)
                fut = pool.submit(fetch_after_hours_quotes, all_syms)
                try:
                    quotes_map = fut.result(timeout=8.0) or {}
                finally:
                    pool.shutdown(wait=False)
            except Exception:
                quotes_map = {}

            tech_lines: list[str] = []
            bm_set = set(benchmark_symbols)
            for sym in all_syms:
                b_list = bars_map.get(sym, [])
                s_list = series_map.get(sym, [])
                q_item = quotes_map.get(sym)
                if not b_list and not s_list and not q_item:
                    continue
                tech_lines.append(
                    cls._format_symbol_technicals(
                        sym,
                        s_list,
                        q_item,
                        bars=b_list or None,
                        is_benchmark=(sym in bm_set and sym not in focus_syms),
                    )
                )
            if tech_lines:
                blocks.append("=== 最新行情报价、完整日K线OHLCV与量价技术指标（Decimal 精确计算）===\n" + "\n".join(tech_lines))

            # 未来 14 天财报日历预警
            if focus_syms:
                try:
                    earnings = fetch_upcoming_earnings_events(
                        [{"symbol": s} for s in focus_syms],
                        date.today(),
                        days_ahead=14,
                    )
                    if earnings:
                        e_lines = [
                            f"• {ev.get('date')} (T+{ev.get('days_away')}天): {ev.get('title')}"
                            for ev in earnings[:8]
                        ]
                        blocks.append("【近期财报预警（未来14天）】\n" + "\n".join(e_lines))
                except Exception:
                    pass

        if include_news:
            news_targets = focus_syms if focus_syms else list(benchmark_symbols)
            news_map: dict[str, list[dict]] = {}
            try:
                news_map = fetch_ticker_news(news_targets, hours_window=168, max_per_symbol=5) or {}
            except Exception:
                news_map = {}

            news_lines: list[str] = []
            for sym, items in news_map.items():
                for it in (items or [])[:5]:
                    pub_t = it.get("published_bj") or "近期"
                    pub_src = it.get("publisher") or "媒体"
                    title = it.get("title") or ""
                    summary_txt = str(it.get("summary") or "").strip()
                    line = f"• [{sym}] ({pub_t} · {pub_src}) {title}"
                    if summary_txt:
                        line += f"\n  摘要: {summary_txt[:140]}"
                    news_lines.append(line)
            if news_lines:
                blocks.append("【最新外围新闻（近7天）】\n" + "\n".join(news_lines[:18]))
            else:
                blocks.append("【最新外围新闻（近7天）】\n• 近期未检索到相关公开新闻")

        return "\n\n".join(blocks)

    @classmethod
    def build_portfolio_context(
        cls,
        analytics,
        max_positions: int = 15,
        person_name: str | None = None,
        channel_names: tuple[str, ...] | None = None,
        channel: str | None = None,
        symbol: str | None = None,
        db_path: str | Path | None = None,
        include_market_data: bool = True,
        include_news: bool = False,
    ) -> str:
        """
        从当前 Analytics 对象提取结构化资产与交易记录上下文供 AI 分析，
        严格支持根据用户选择的【归属人员】、【交易渠道】、【目标标的 Ticker】进行高精度聚焦过滤与交易记录自动穿透。
        """
        if not analytics or not getattr(analytics, "reports", None):
            return "【暂无持仓或数据库未加载】"

        if channel and not channel_names:
            channel_names = (channel,)

        lines = ["=== 用户当前投资账本分析上下文 ==="]

        # 1. 规范化筛选标签
        target_person = person_name.strip() if person_name and person_name not in ("全部启用人员", "全部人员") else None
        target_channels = tuple(ch.strip() for ch in channel_names) if channel_names and "全部渠道" not in channel_names else None
        target_sym = symbol.split(" · ")[0].strip().upper() if symbol and symbol != "全部股票" else None

        scope_desc = [
            f"归属人员: {target_person or '全部人员'}",
            f"交易渠道: {','.join(target_channels) if target_channels else '全部渠道'}",
            f"目标标的: {target_sym or '全部股票'}",
        ]
        lines.append(f"【用户当前聚焦分析范围】: {' | '.join(scope_desc)}")

        # 2. 投资组合综合指标 (若为全部人员或特定人员)
        if getattr(analytics, "metrics", None):
            metric_strs = []
            for m in analytics.metrics:
                if m.value is not None:
                    metric_strs.append(f"{m.name}: {_fmt(m.value)}")
            if metric_strs:
                lines.append("\n【投资组合综合指标】: " + " | ".join(metric_strs[:6]))

        # 3. 针对特定人员或特定标的提取【持仓与资产状态】
        # 优先读取「人员资产」报表（包含具体人员归属、渠道、状态、成本与清仓表现）
        person_assets = analytics.reports.get("人员资产")
        matched_positions = []
        if person_assets and person_assets.rows:
            for row in person_assets.rows:
                # 0: 人员, 1: 渠道, 2: Ticker, 3: 数量, 4: 当前状态, 5: 持仓成本/清仓成本($), 6: 最新价($), 7: 当前市值($), 8: 持仓盈亏/清仓收益($), 9: 盈亏比例, 10: 回本涨幅/清仓后涨跌
                r_person = str(row.values[0]) if len(row.values) > 0 else ""
                r_channel = str(row.values[1]) if len(row.values) > 1 else ""
                r_ticker = str(row.values[2]).upper() if len(row.values) > 2 else ""

                if target_person and target_person not in r_person:
                    continue
                if target_channels and not any(ch in r_channel for ch in target_channels):
                    continue
                if target_sym and r_ticker != target_sym:
                    continue

                matched_positions.append(row)

        if target_sym:
            lines.append(f"\n【聚焦标的「{target_sym}」的持仓与盈亏状态】:")
            if matched_positions:
                for row in matched_positions:
                    p_name = row.values[0] if len(row.values) > 0 else ""
                    c_name = row.values[1] if len(row.values) > 1 else ""
                    qty = row.values[3] if len(row.values) > 3 else None
                    status = row.values[4] if len(row.values) > 4 else ""
                    cost = row.values[5] if len(row.values) > 5 else None
                    price = row.values[6] if len(row.values) > 6 else None
                    gain = row.values[8] if len(row.values) > 8 else None
                    gain_pct = row.values[9] if len(row.values) > 9 else None
                    rebound = row.values[10] if len(row.values) > 10 else None

                    if status == "持有中":
                        lines.append(
                            f"• 人员:【{p_name}】 渠道:【{c_name}】 [持有中]\n"
                            f"  持仓股数: {_fmt(qty)} 股 | 持仓成本均价: ${_fmt(cost)} | 最新市价: ${_fmt(price)}\n"
                            f"  持仓浮动盈亏: ${_fmt(gain, signed=True)} (收益率: {_fmt(gain_pct, signed=True, as_percent=True)})\n"
                            f"  回本所需涨幅: {_fmt(rebound, signed=True, as_percent=True)}"
                        )
                    else:
                        verdict = "清仓后大涨(卖飞)" if (isinstance(rebound, Decimal) and rebound > 0) else "清仓后下跌(逃顶避险)" if isinstance(rebound, Decimal) else ""
                        lines.append(
                            f"• 人员:【{p_name}】 渠道:【{c_name}】 [已清仓]\n"
                            f"  累计清仓买入均价: ${_fmt(cost)} | 清仓已实现收益: ${_fmt(gain, signed=True)}\n"
                            f"  清仓后涨跌表现: {_fmt(rebound, signed=True, as_percent=True)} {f'({verdict})' if verdict else ''}"
                        )
            else:
                lines.append(f"• 在当前筛选范围（人员: {target_person or '全部'}, 渠道: {target_channels or '全部'}）下，暂未查到 {target_sym} 的持仓记录。")

            # 4. 重点穿透提取该标的的【真实历史交易流水记录】
            trades_report = analytics.reports.get("交易回放")
            if trades_report and trades_report.rows:
                matched_trades = []
                for row in trades_report.rows:
                    t_sym = str(row.values[3] if len(row.values) > 3 else "").upper()
                    if t_sym != target_sym:
                        continue
                    t_person = str(row.metadata.get("person_name") or "")
                    if target_person and target_person not in t_person:
                        continue
                    t_channel = str(row.values[1] if len(row.values) > 1 else "")
                    if target_channels and not any(ch in t_channel for ch in target_channels):
                        continue
                    matched_trades.append(row)

                if matched_trades:
                    lines.append(f"\n【「{target_sym}」在当前范围下的全部历史真实交易流水 (按时间倒序，共 {len(matched_trades)} 笔)】:")
                    for i, r in enumerate(matched_trades[:12]):
                        dt = str(r.values[0])[:16]
                        ch = r.values[1]
                        person = r.metadata.get("person_name", "")
                        side = r.values[4]
                        qty = r.values[5]
                        price = r.values[6]
                        post_qty = r.values[9]
                        post_cost = r.values[11]
                        cost_diff = r.metadata.get("cost_diff")
                        diff_text = f" | 成本变化:{_fmt(cost_diff, signed=True)}" if cost_diff is not None else ""
                        lines.append(
                            f"  {i+1}. [{dt}] {ch} {person} {side} {_fmt(qty)}股 @ ${_fmt(price)} | 操作后持仓:{_fmt(post_qty)}股 | 操作后成本:${_fmt(post_cost)}{diff_text}"
                        )
                else:
                    lines.append(f"• 在当前筛选范围内未找到 {target_sym} 的历史成交记录。")

        else:
            # 未指定特定标的时，分类全量输出当前范围的持仓与已清仓标的
            holding_rows = [r for r in matched_positions if len(r.values) > 4 and r.values[4] == "持有中"]
            closed_rows = [r for r in matched_positions if len(r.values) > 4 and r.values[4] == "已清仓"]

            lines.append(
                f"\n【当前范围全量标的档案概况（共 {len(matched_positions)} 只标的：持有中 {len(holding_rows)} 只，已清仓 {len(closed_rows)} 只）】:"
            )

            if holding_rows:
                lines.append(f"\n--- 【当前持有中标的（共 {len(holding_rows)} 只）】 ---")
                for r in holding_rows:
                    p_name = r.values[0] if len(r.values) > 0 else ""
                    c_name = r.values[1] if len(r.values) > 1 else ""
                    t_name = r.values[2] if len(r.values) > 2 else ""
                    qty = r.values[3] if len(r.values) > 3 else None
                    cost = r.values[5] if len(r.values) > 5 else None
                    price = r.values[6] if len(r.values) > 6 else None
                    gain = r.values[8] if len(r.values) > 8 else None
                    gain_pct = r.values[9] if len(r.values) > 9 else None
                    lines.append(
                        f"• {t_name} ({c_name}): 股数={_fmt(qty)}, 成本=${_fmt(cost)}, 现价=${_fmt(price)}, 浮亏=${_fmt(gain, signed=True)} ({_fmt(gain_pct, signed=True, as_percent=True)})"
                    )

            if closed_rows:
                lines.append(f"\n--- 【历史已清仓标的（共 {len(closed_rows)} 只）】 ---")
                for r in closed_rows:
                    c_name = r.values[1] if len(r.values) > 1 else ""
                    t_name = r.values[2] if len(r.values) > 2 else ""
                    cost = r.values[5] if len(r.values) > 5 else None
                    gain = r.values[8] if len(r.values) > 8 else None
                    rebound = r.values[10] if len(r.values) > 10 else None
                    lines.append(
                        f"• {t_name} ({c_name}): 累计买入均价=${_fmt(cost)}, 清仓已实现收益=${_fmt(gain, signed=True)}, 清仓后表现={_fmt(rebound, signed=True, as_percent=True)}"
                    )

            # 在宏观模式下，同样穿透注入当前范围的最新真实逐笔成交流水（包含成交时间、数量、金额、费用与做T成本变动）
            trades_report = analytics.reports.get("交易回放")
            if trades_report and trades_report.rows:
                matched_trades = []
                for row in trades_report.rows:
                    t_person = str(row.metadata.get("person_name") or "")
                    if target_person and target_person not in t_person:
                        continue
                    t_channel = str(row.values[1] if len(row.values) > 1 else "")
                    if target_channels and not any(ch in t_channel for ch in target_channels):
                        continue
                    matched_trades.append(row)

                if matched_trades:
                    lines.append(f"\n【当前范围最新真实逐笔历史成交流水（SQLite 数据库真实记录，按时间倒序展示最近 20 笔，全量共有 {len(matched_trades)} 笔记录）】:")
                    for i, r in enumerate(matched_trades[:20]):
                        dt = str(r.values[0])[:16]
                        ch = r.values[1]
                        sym_code = r.values[3]
                        person = r.metadata.get("person_name", "")
                        side = r.values[4]
                        qty = r.values[5]
                        price = r.values[6]
                        amount = r.values[7] if len(r.values) > 7 else None
                        post_qty = r.values[9] if len(r.values) > 9 else None
                        post_cost = r.values[10] if len(r.values) > 10 else None
                        cost_diff = r.metadata.get("cost_diff")
                        fee = r.metadata.get("fee") or r.metadata.get("commission")
                        diff_text = f" | 成本变化:{_fmt(cost_diff, signed=True)}" if cost_diff is not None else ""
                        fee_text = f" | 费用:${_fmt(fee)}" if fee else ""
                        lines.append(
                            f"  {i+1}. [{dt}] {ch} {person} {sym_code} {side} {_fmt(qty)}股 @ ${_fmt(price)} (成交金额:${_fmt(amount)}) | 操作后持仓:{_fmt(post_qty)}股 | 操作后成本:${_fmt(post_cost)}{diff_text}{fee_text}"
                        )

        if include_market_data or include_news:
            focus_syms, _ = cls._resolve_focus_symbols(
                analytics,
                symbol=symbol,
                person_name=person_name,
                channel_names=channel_names,
            )
            mkt_block = cls.build_market_and_news_context(
                focus_syms,
                db_path=db_path,
                analytics=analytics,
                include_market_data=include_market_data,
                include_news=include_news,
            )
            if mkt_block:
                lines.append("\n" + mkt_block)

        return "\n".join(lines)

    @classmethod
    def _run_cli_process(
        cls,
        cmd: list[str],
        *,
        provider_label: str,
        stdout_path: str,
        stderr_path: str | None = None,
        cwd: str | None = None,
        env: dict[str, str] | None = None,
        cancel_event: threading.Event | None = None,
        max_timeout: float = 600.0,
    ) -> int:
        """统一执行外部 AI CLI 子进程并支持实时取消与超时保护，防止 PIPE 阻塞。"""
        proc = None
        start_time = time.time()
        try:
            with open(stdout_path, "w", encoding="utf-8") as out_f:
                err_ctx = open(stderr_path, "w", encoding="utf-8") if stderr_path else None
                try:
                    proc = subprocess.Popen(
                        cmd,
                        stdin=subprocess.DEVNULL,
                        stdout=out_f,
                        stderr=err_ctx if err_ctx else out_f,
                        cwd=cwd,
                        env=env,
                        text=True,
                    )
                    while proc.poll() is None:
                        if cancel_event and cancel_event.is_set():
                            proc.kill()
                            raise RuntimeError("用户已中止当前 AI 问答请求。")
                        if time.time() - start_time > max_timeout:
                            proc.kill()
                            raise RuntimeError(
                                f"{provider_label} 执行超时（超过 {int(max_timeout)} 秒未完成），已自动终止以防卡死。"
                            )
                        try:
                            proc.wait(timeout=0.2)
                        except subprocess.TimeoutExpired:
                            continue
                    return int(proc.returncode or 0)
                finally:
                    if err_ctx:
                        err_ctx.close()
        finally:
            if proc and proc.poll() is None:
                try:
                    proc.kill()
                except Exception:
                    pass

    @staticmethod
    def _extract_gemini_json_response(stdout_text: str) -> str | None:
        """解析 agy / gemini CLI 输出中的 JSON response 字段（容错前后日志或警告行）。"""
        candidates = [stdout_text.strip()]
        for line in reversed(stdout_text.splitlines()):
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                candidates.append(s)
        for cand in candidates:
            if not cand:
                continue
            try:
                parsed = json.loads(cand)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                if parsed.get("error"):
                    raise RuntimeError(str(parsed["error"]))
                resp = parsed.get("response")
                if isinstance(resp, str) and resp.strip():
                    return resp.strip()
                # 识别到合法 CLI JSON 但 response 为空（常见原因：高思考模型尝试调用被只读模式拒绝的工具）
                if "response" in parsed or "status" in parsed:
                    denied = parsed.get("denied_actions") or []
                    denied_names = [
                        str(item.get("display_name") or item.get("action") or "")
                        for item in denied
                        if isinstance(item, dict)
                    ]
                    denied_names = [n for n in denied_names if n]
                    if denied_names:
                        raise RuntimeError(
                            f"模型尝试调用被只读模式禁止的工具（{', '.join(denied_names)}），导致未生成文本回复；"
                            f"请重新发送，或切换其他模型 / Google API 引擎。"
                        )
                    raise RuntimeError("AI 引擎返回了空回复，请重试或切换其他模型。")
        return None

    @staticmethod
    def _inject_system_proxies(env: dict[str, str]) -> dict[str, str]:
        """若子进程环境变量缺失代理配置，则自动从系统代理读取并注入 HTTP_PROXY/HTTPS_PROXY。"""
        has_http = bool(env.get("HTTP_PROXY") or env.get("http_proxy"))
        has_https = bool(env.get("HTTPS_PROXY") or env.get("https_proxy"))
        if has_http and has_https:
            return env
        try:
            sys_proxies = urllib.request.getproxies() or {}
        except Exception:
            sys_proxies = {}
        http_p = str(sys_proxies.get("http") or "").strip()
        https_p = str(sys_proxies.get("https") or http_p).strip()
        if not has_http and http_p:
            env["HTTP_PROXY"] = http_p
            env["http_proxy"] = http_p
        if not has_https and https_p:
            env["HTTPS_PROXY"] = https_p
            env["https_proxy"] = https_p
        return env

    @classmethod
    def _ask_gemini(
        cls,
        full_prompt: str,
        *,
        model: str | None = None,
        cancel_event: threading.Event | None = None,
    ) -> str:
        """通过本地 Antigravity CLI (agy) 或 Gemini CLI 非交互模式发起只读问答。"""
        has_env_key = bool(os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY"))
        gemini_cli = cls.get_gemini_cli_path()
        agy_cli = cls.get_agy_cli_path()

        use_gemini_cli = bool(gemini_cli and (has_env_key or not agy_cli))
        cli = gemini_cli if use_gemini_cli else agy_cli
        if not cli:
            raise RuntimeError("未在系统中找到 agy 或 gemini 命令，请先安装 Antigravity CLI 或配置 GEMINI_API_KEY。")

        temp_out = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
        out_path = temp_out.name
        temp_out.close()
        log_out = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
        err_path = log_out.name
        log_out.close()

        env = os.environ.copy()
        cls._inject_system_proxies(env)
        extra_bins = [os.path.dirname(cli), "/opt/homebrew/bin", "/usr/local/bin"]
        existing_path = env.get("PATH", "")
        env["PATH"] = os.pathsep.join(dict.fromkeys([*extra_bins, *(existing_path.split(os.pathsep) if existing_path else [])]))

        if use_gemini_cli:
            cmd = [cli, "--skip-trust", "--approval-mode", "plan", "-p", full_prompt, "--output-format", "json"]
            if model:
                cmd.extend(["-m", model])
            provider_label = "Gemini CLI"
        else:
            chosen_model = (model or "").strip() or cls.get_agy_model()
            agy_prompt = (
                "【重要运行约束】：当前处于只读纯文本投资问答模式，严格禁止调用 Bash、终端命令、"
                "读写文件或任何需要授权的外部工具；请直接基于下方已注入的真实账本/标的上下文与专业金融知识，"
                "一步输出完整的 Markdown 文本分析结论。\n\n"
                f"{full_prompt}"
            )
            cmd = [
                cli,
                "-p",
                agy_prompt,
                "--mode",
                "plan",
                "--sandbox",
                "--disable-slash-commands",
                "--output-format",
                "json",
                "--model",
                chosen_model,
            ]
            provider_label = "Gemini (Antigravity CLI)"

        try:
            max_attempts = 2
            stdout_text = ""
            stderr_text = ""
            rc = 0
            for attempt in range(max_attempts):
                rc = cls._run_cli_process(
                    cmd,
                    provider_label=provider_label,
                    stdout_path=out_path,
                    stderr_path=err_path,
                    cwd=tempfile.gettempdir(),
                    env=env,
                    cancel_event=cancel_event,
                )
                stdout_text = Path(out_path).read_text(encoding="utf-8", errors="replace").strip() if Path(out_path).exists() else ""
                stderr_text = Path(err_path).read_text(encoding="utf-8", errors="replace").strip() if Path(err_path).exists() else ""
                if rc == 0:
                    break
                err_msg = stderr_text[-2000:] or stdout_text[-2000:] or f"退出码 {rc}"
                low_err = err_msg.lower()
                is_transient = any(tok in low_err for tok in ("eof", "connection reset", "broken pipe", "tls handshake timeout"))
                if attempt + 1 < max_attempts and is_transient and not (cancel_event and cancel_event.is_set()):
                    time.sleep(2.0)
                    continue
                if "UNSUPPORTED_CLIENT" in err_msg or "IneligibleTierError" in err_msg:
                    raise RuntimeError(
                        "Google 个人账号已不再支持旧版 gemini-cli；请改用本机 Antigravity CLI (agy) 或配置 GEMINI_API_KEY。"
                    )
                raise RuntimeError(f"{provider_label} 执行失败: {err_msg.strip()}")
            if stdout_text:
                extracted = cls._extract_gemini_json_response(stdout_text)
                if extracted:
                    return extracted
                return stdout_text
            return stderr_text[-2000:] if stderr_text else f"{provider_label} 未返回有效内容。"
        finally:
            Path(out_path).unlink(missing_ok=True)
            Path(err_path).unlink(missing_ok=True)

    @classmethod
    def _ask_google_api(
        cls,
        full_prompt: str,
        *,
        model: str | None = None,
        cancel_event: threading.Event | None = None,
        timeout: float = 180.0,
        enable_web_search: bool = False,
        fallback_news_symbols: list[str] | None = None,
    ) -> str:
        """通过 Google Gemini Developer API (REST) 发起只读问答，支持原生 Google Search Grounding 与月度预算硬熔断。"""
        cfg = cls.get_google_api_config()
        api_key = cfg.get("api_key", "").strip()
        if not api_key:
            raise RuntimeError("未配置 Google API Key，请先在界面点击「配置 Google API」或设置环境变量 GEMINI_API_KEY。")

        chosen_model = (model or "").strip() or cfg.get("model") or DEFAULT_GOOGLE_API_MODEL
        budget = cls._parse_positive_decimal(cfg.get("monthly_budget_usd"), DEFAULT_GOOGLE_API_BUDGET_USD)
        max_output_tokens = cls._parse_max_output_tokens(cfg.get("max_output_tokens"))
        usage = cls.get_google_api_monthly_usage()
        spent = cls._parse_positive_decimal(usage.get("estimated_cost_usd"), Decimal("0"))

        # 预估输入 token 数（约 3 字符/token，宁可略高估）并在请求前做硬性预算熔断
        est_prompt_tokens = max(1, len(full_prompt) // 3)
        est_input_cost = cls._estimate_google_api_cost(chosen_model, est_prompt_tokens, 0)
        if budget > Decimal("0") and (spent >= budget or spent + est_input_cost > budget):
            raise RuntimeError(
                f"已触发 Google API 月度预算熔断：本月已预估使用 ${spent:.2f} / 安全上限 ${budget:.2f}。"
                f"为防止超出每月 $10 免费额度产生扣费，已拦截本次请求。"
            )

        encoded_model = urllib.parse.quote(chosen_model, safe="")
        url = f"{_GOOGLE_API_BASE_URL}/{encoded_model}:generateContent"

        def _send_once(prompt_text: str, use_search: bool) -> dict:
            req_body: dict[str, object] = {
                "contents": [{"parts": [{"text": prompt_text}]}],
                "generationConfig": {"maxOutputTokens": max_output_tokens},
            }
            if use_search:
                req_body["tools"] = [{"google_search": {}}]
            payload = json.dumps(req_body, ensure_ascii=False).encode("utf-8")
            req = urllib.request.Request(
                url,
                data=payload,
                method="POST",
                headers={
                    "Content-Type": "application/json",
                    "x-goog-api-key": api_key,
                },
            )

            result_box: dict[str, object] = {}
            done_event = threading.Event()

            def _do_request():
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as resp:
                        result_box["body"] = resp.read().decode("utf-8", errors="replace")
                except urllib.error.HTTPError as exc:
                    err_body = ""
                    try:
                        err_body = exc.read().decode("utf-8", errors="replace")
                    except Exception:
                        pass
                    result_box["http_error"] = (exc.code, err_body)
                except Exception as exc:
                    result_box["error"] = exc
                finally:
                    done_event.set()

            worker = threading.Thread(target=_do_request, daemon=True)
            worker.start()

            start_time = time.time()
            while not done_event.wait(timeout=0.2):
                if cancel_event and cancel_event.is_set():
                    raise RuntimeError("用户已中止当前 AI 问答请求。")
                if time.time() - start_time > timeout:
                    raise RuntimeError(f"Google API 请求超时（超过 {int(timeout)} 秒未响应）。")

            if "http_error" in result_box:
                code, err_body = result_box["http_error"]  # type: ignore[misc]
                detail = err_body
                try:
                    parsed_err = json.loads(err_body)
                    if isinstance(parsed_err, dict) and isinstance(parsed_err.get("error"), dict):
                        detail = str(parsed_err["error"].get("message") or err_body)
                except Exception:
                    pass
                if code in (401, 403):
                    raise RuntimeError(f"Google API 鉴权失败 (HTTP {code})，请检查 API Key 是否有效: {detail}")
                if code == 429:
                    raise RuntimeError(f"Google API 配额或速率受限 (HTTP 429): {detail}")
                raise RuntimeError(f"Google API 请求失败 (HTTP {code}): {detail}")

            if "error" in result_box:
                raise RuntimeError(f"Google API 网络请求异常: {result_box['error']}")

            raw_body = str(result_box.get("body") or "")
            try:
                data_obj = json.loads(raw_body)
            except json.JSONDecodeError as exc:
                raise RuntimeError(f"Google API 返回非 JSON 响应: {exc}") from exc

            if isinstance(data_obj, dict) and isinstance(data_obj.get("error"), dict):
                raise RuntimeError(f"Google API 返回错误: {data_obj['error'].get('message') or data_obj['error']}")
            return data_obj if isinstance(data_obj, dict) else {}

        downgraded_from_search = False
        try:
            data = _send_once(full_prompt, enable_web_search)
        except RuntimeError as exc:
            err_lower = str(exc).lower()
            is_search_unsupported = enable_web_search and (
                "http 400" in err_lower
                or "invalid_argument" in err_lower
                or "not supported" in err_lower
                or "google_search" in err_lower
                or "search" in err_lower
            )
            if not is_search_unsupported:
                raise
            # 模型不支持原生 Google Search Grounding 时，静默降级并补充方式 A 财经新闻后重试
            downgraded_from_search = True
            retry_prompt = full_prompt
            if fallback_news_symbols:
                try:
                    news_extra = cls.build_market_and_news_context(
                        fallback_news_symbols,
                        include_market_data=False,
                        include_news=True,
                    )
                    if news_extra:
                        retry_prompt = f"{full_prompt}\n\n{news_extra}"
                except Exception:
                    pass
            data = _send_once(retry_prompt, False)

        candidates = data.get("candidates") if isinstance(data, dict) else None
        text_parts: list[str] = []
        grounding_links: list[tuple[str, str]] = []
        seen_uris: set[str] = set()
        if isinstance(candidates, list) and candidates:
            cand0 = candidates[0] if isinstance(candidates[0], dict) else {}
            content = cand0.get("content")
            parts = content.get("parts") if isinstance(content, dict) else None
            if isinstance(parts, list):
                for part in parts:
                    if isinstance(part, dict) and isinstance(part.get("text"), str):
                        text_parts.append(part["text"])
            g_meta = cand0.get("groundingMetadata")
            chunks = g_meta.get("groundingChunks") if isinstance(g_meta, dict) else None
            if isinstance(chunks, list):
                for ch in chunks:
                    if not isinstance(ch, dict):
                        continue
                    web_info = ch.get("web")
                    if not isinstance(web_info, dict):
                        continue
                    uri = str(web_info.get("uri") or "").strip()
                    if not uri or not re.match(r"^https?://", uri, re.IGNORECASE) or uri in seen_uris:
                        continue
                    seen_uris.add(uri)
                    title = str(web_info.get("title") or uri).strip()
                    grounding_links.append((title, uri))
                    if len(grounding_links) >= 8:
                        break
        answer = "\n".join(text_parts).strip()

        # 统计并记录本次真实 Token 消耗与估算费用
        usage_meta = data.get("usageMetadata") if isinstance(data, dict) else None
        if isinstance(usage_meta, dict):
            prompt_tokens = int(usage_meta.get("promptTokenCount") or est_prompt_tokens)
            cand_tokens = int(usage_meta.get("candidatesTokenCount") or 0)
            thought_tokens = int(usage_meta.get("thoughtsTokenCount") or 0)
            output_tokens = cand_tokens + thought_tokens
        else:
            prompt_tokens = est_prompt_tokens
            output_tokens = max(0, len(answer) // 3)
        cls.record_google_api_usage(chosen_model, prompt_tokens, output_tokens)

        if answer:
            if grounding_links:
                ref_lines = "\n".join(f"- [{t}]({u})" for t, u in grounding_links)
                answer = f"{answer}\n\n---\n**🌐 联网参考来源**\n{ref_lines}"
            if downgraded_from_search:
                answer = f"{answer}\n\n> 注：当前模型不支持原生 Google 搜索，已自动降级为内置财经新闻。"
            return answer
        finish_reason = (
            candidates[0].get("finishReason", "") if isinstance(candidates, list) and candidates and isinstance(candidates[0], dict) else ""
        )
        if finish_reason == "MAX_TOKENS":
            raise RuntimeError(
                f"模型思考过程耗尽了单次输出上限（当前 {max_output_tokens} tokens），尚未输出正文即被截断。"
                f"请点击「配置 Google API」将「单次输出上限」调大至 16384 或更高后重试。"
            )
        raise RuntimeError(f"Google API 未返回有效文本内容（finishReason={finish_reason or '未知'}）。")

    @classmethod
    def ask(
        cls,
        prompt: str,
        context: str = "",
        model: str | None = None,
        cancel_event: threading.Event | None = None,
        provider: str = "gemini",
        enable_web_search: bool = False,
        web_search_fallback_symbols: list[str] | None = None,
    ) -> str:
        """
        调用本地 AI CLI（codex / gemini）或 Google API 发起查询，安全且只读模式返回结果
        :param prompt: 用户提问
        :param context: 结构化上下文背景
        :param model: 可选模型，缺省时使用系统默认模型
        :param cancel_event: 允许外部取消任务
        :param provider: AI 引擎（"codex" 默认、"gemini" 或 "google_api"）
        :param enable_web_search: 仅 google_api 生效，开启原生 Google Search Grounding
        :param web_search_fallback_symbols: google_api 搜索不支持降级时用于拉取方式 A 新闻的标的列表
        :return: AI 最终文本回复
        """
        prov = normalize_ai_provider(provider)
        full_prompt = prompt.strip()
        if context:
            search_note = "系统已开启 Google 实时联网搜索（Google Search Grounding）" if (prov == "google_api" and enable_web_search) else "系统已按需注入本地行情走势与最新外围新闻"
            full_prompt = (
                f"你是一个嵌入在专业个人股票资产管理软件中的资深投资顾问与分析助理。\n"
                f"用户的软件直连真实的 SQLite 本地只读投资账本数据库，数据库中完整保留了用户的每一笔历史成交时间、数量、单价、发生金额、手续费及持仓成本变化记录。\n"
                f"除账本持仓与逐笔流水外，上下文还可能包含：近 10 个交易日完整日 K 线 OHLCV（开高低收、振幅、成交量、量比与上下影线形态）以及 MA5/MA10/MA20/MA50/MA200、MACD、BOLL(20,2)、RSI(14)、VMA 量价指标、最新收盘与盘后报价、未来财报日历，以及外围新闻（当前状态：{search_note}）。\n\n"
                f"{context}\n\n"
                f"【用户的问题/指令】:\n{full_prompt}\n\n"
                f"【回复要求】:\n"
                f"1. 务必直接针对用户当前指定的标的、人员、渠道数据及成交流水进行诊断，引用真实的成本、数量和逐笔成交流水事实，切勿谎称数据库缺少成交时间或费用；\n"
                f"2. 请直接基于已注入的量化 K 线 OHLCV、上下影线形态与量价指标展开分析，严禁在回答开头反复声明「我无法查看图片版 K 线图/分时图」之类的多余免责话术（仅当确实缺少分时盘口或某字段缺失时再顺带说明）；\n"
                f"3. 回答行情走势与后市判断类问题时，请将「用户真实持仓成本/浮亏/仓位 + 量价结构、上下影线承接与均线/MACD/BOLL 位置 + 最新外围新闻/催化事件」结合起来，给出客观的多空情景推演（偏多/震荡/破位条件）、关键价位观察点与风控/做T策略建议；\n"
                f"4. 严禁编造上下文和搜索结果中未出现的新闻、财报数字或价格；若某项数据缺失则如实说明，切勿笼统回复「我只连接本地账本、看不到走势和新闻」；\n"
                f"5. 请使用清晰规范的 Markdown 格式排版（支持加粗、列表、表格），风格客观犀利，聚焦投资风险与做T/风控策略，避免泛泛空话。"
            )

        if prov == "gemini":
            return cls._ask_gemini(full_prompt, model=model, cancel_event=cancel_event)
        if prov == "google_api":
            return cls._ask_google_api(
                full_prompt,
                model=model,
                cancel_event=cancel_event,
                enable_web_search=enable_web_search,
                fallback_news_symbols=web_search_fallback_symbols,
            )

        cli = cls.get_cli_path()
        if not cli:
            raise RuntimeError("未在系统中找到 codex 命令，请先确保已安装并加入 PATH。")

        temp_out = tempfile.NamedTemporaryFile(suffix=".txt", delete=False)
        temp_path = temp_out.name
        temp_out.close()

        log_out = tempfile.NamedTemporaryFile(suffix=".log", delete=False)
        log_path = log_out.name
        log_out.close()

        try:
            cmd = [
                cli, "exec",
                "--skip-git-repo-check",
                "--sandbox", "read-only",
                "--ephemeral",
                "-o", temp_path,
            ]
            if model:
                cmd.extend(["-m", model])
            cmd.append(full_prompt)

            rc = cls._run_cli_process(
                cmd,
                provider_label="Codex",
                stdout_path=log_path,
                cancel_event=cancel_event,
            )
            log_p = Path(log_path)
            log_content = log_p.read_text(encoding="utf-8", errors="replace").strip() if log_p.exists() else ""

            if rc != 0:
                err_msg = log_content[-2000:] if log_content else f"退出码 {rc}"
                raise RuntimeError(f"Codex 执行失败: {err_msg.strip()}")

            out_p = Path(temp_path)
            if out_p.exists():
                content = out_p.read_text(encoding="utf-8", errors="replace").strip()
                if content:
                    return content

            return log_content[-2000:] if log_content else "Codex 未返回有效内容。"
        finally:
            Path(temp_path).unlink(missing_ok=True)
            Path(log_path).unlink(missing_ok=True)

    @classmethod
    def ask_stock(
        cls,
        prompt: str,
        symbol: str | None = None,
        model: str | None = None,
        cancel_event: threading.Event | None = None,
        provider: str = "gemini",
    ) -> str:
        """
        纯粹针对标的股票本身进行基本面、财报、业务前景与竞争格局的分析问答，不依赖用户数据库账本。
        """
        sym_clean = symbol.split(" · ")[0].strip().upper() if symbol and symbol != "全部股票" else ""
        if sym_clean:
            full_prompt = (
                f"你是一位华尔街资深证券分析师与美股行业研究专家。\n"
                f"用户当前聚焦研究的标的股票为：【{sym_clean}】。\n"
                f"请纯粹围绕【{sym_clean}】这家公司本身展开深入、客观、有理有据的证券研究与商业分析。\n"
                f"你可以综合考虑其商业模式、最新财报核心财务数据（营收、利润率、自由现金流等）、行业竞争壁垒与护城河、未来催化剂与增长前景，以及潜在下行风险。\n\n"
                f"【用户的问题/指令】:\n{prompt.strip()}\n\n"
                f"【回复要求】:\n"
                f"1. 务必紧扣【{sym_clean}】标的本身，直接回答用户的提问，观点清晰犀利、逻辑严密；\n"
                f"2. 请使用规范清晰的 Markdown 格式排版（支持加粗、列表、表格），风格专业客观，避免空洞套话。"
            )
        else:
            full_prompt = (
                f"你是一位华尔街资深证券分析师与行业研究专家。\n"
                f"请围绕美股市场行情、行业板块趋势或宏观催化剂展开客观深入的证券商业分析。\n\n"
                f"【用户的问题/指令】:\n{prompt.strip()}\n\n"
                f"【回复要求】:\n"
                f"请使用规范清晰的 Markdown 格式排版，观点明确、逻辑严谨。"
            )
        return cls.ask(full_prompt, context="", model=model, cancel_event=cancel_event, provider=provider)

    @classmethod
    def ask_article_writer(
        cls,
        prompt: str,
        history: list[dict] | None = None,
        model: str | None = None,
        cancel_event: threading.Event | None = None,
        provider: str = "gemini",
    ) -> str:
        """
        拉科专属 Gemini 文章写作助手：纯通用写作与多轮改稿，不注入任何投资账本数据。
        仅允许使用 Gemini 系列通道（gemini / google_api），其他值自动回退为 gemini。
        """
        prov = normalize_ai_provider(provider)
        if prov not in ("gemini", "google_api"):
            prov = "gemini"

        # 拼接最近若干轮历史对话，支持多轮改稿、润色与续写，同时控制上下文总长度
        history_blocks: list[str] = []
        if history:
            recent = history[-12:]
            total_chars = 0
            selected: list[str] = []
            for msg in reversed(recent):
                role = "用户" if msg.get("role") == "user" else "助手"
                content = str(msg.get("content") or "").strip()
                if not content:
                    continue
                if len(content) > 4000:
                    content = content[:4000] + "\n...(已截断)"
                entry = f"【{role}】:\n{content}"
                if total_chars + len(entry) > 16000 and selected:
                    break
                selected.append(entry)
                total_chars += len(entry)
            history_blocks = list(reversed(selected))

        history_section = ""
        if history_blocks:
            history_section = (
                "【历史对话记录（按时间顺序，便于衔接改稿与润色）】:\n"
                + "\n\n".join(history_blocks)
                + "\n\n"
            )

        full_prompt = (
            "你是一位资深中文内容创作者与专业文章写作助手，擅长撰写公众号长文、专栏评论、小红书/知乎图文、故事叙事、商业洞察、标题拟定与文章润色改写。\n"
            "请完全聚焦于用户的写作需求，不要主动提及或关联任何股票持仓或投资账本信息。\n\n"
            f"{history_section}"
            f"【用户本次写作指令】:\n{prompt.strip()}\n\n"
            "【输出要求】:\n"
            "1. 紧扣用户的主题、语气与篇幅要求，直接给出可直接发布或继续打磨的高质量正文，避免冗长的开场寒暄；\n"
            "2. 使用结构清晰、排版优雅的 Markdown 格式（合理分段、小标题、重点加粗或要点列表）；\n"
            "3. 若用户要求修改、扩写、精简或调整风格，请精准结合上文历史稿件完成迭代。"
        )
        return cls.ask(full_prompt, context="", model=model, cancel_event=cancel_event, provider=prov)
