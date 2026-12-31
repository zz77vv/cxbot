"""配置加载与校验（完全由 .env 和环境变量驱动，无硬编码管理员 ID）。"""
from __future__ import annotations

import math
import os
import re
from dataclasses import dataclass, field
from pathlib import Path


CACHE_NAMES = {"cache", ".jr_cache_files"}


class ConfigError(ValueError):
    """配置缺失或格式无效。"""


def parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for lineno, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            raise ConfigError(f".env 第 {lineno} 行缺少等号")
        key, val = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise ConfigError(f".env 第 {lineno} 行键名无效: {key}")
        values[key] = val.strip().strip("\"'")
    return values


@dataclass(frozen=True)
class Config:
    bot_token: str = field(repr=False)
    admin_id: int
    api_id: int
    api_hash: str = field(repr=False)
    database: Path
    sessions_dir: Path
    log_file: Path
    cache_dir: Path
    max_concurrency: int = 5
    reply_timeout: float = 30.0
    export_timeout: float = 60.0
    balance_cache_ttl: int = 60
    result_cache_ttl: int = 300
    hw_cache_ttl: int = 120
    ocr_timeout: float = 20.0
    login_ttl: float = 300.0
    reconnect_interval: float = 60.0
    shutdown_timeout: float = 20.0
    jr_query_timeout: float | None = None
    jr_auto_preverify: bool = False
    jr_captcha_delay_min: float = 2.0
    jr_captcha_delay_max: float = 4.5

    @classmethod
    def load(cls, root: Path | None = None, environ: dict[str, str] | None = None) -> Config:
        base = (root or Path(__file__).resolve().parents[1]).resolve()
        env = parse_env_file(base / ".env")
        env.update(os.environ if environ is None else environ)

        def req(name: str) -> str:
            val = env.get(name, "").strip()
            if not val:
                raise ConfigError(f"缺少必填配置: {name}")
            return val

        def pos(name: str, default: int | float | None = None, cast=int):
            raw = env.get(name, default)
            try:
                val = cast(raw)
                if val <= 0 or (isinstance(val, float) and not math.isfinite(val)):
                    raise ValueError
                return val
            except (TypeError, ValueError):
                raise ConfigError(f"{name} 必须为正数") from None

        def nonneg(name: str, default: int = 0) -> int:
            raw = env.get(name, default)
            try:
                val = int(raw)
                if val < 0:
                    raise ValueError
                return val
            except (TypeError, ValueError):
                raise ConfigError(f"{name} 必须为非负整数") from None

        def nonneg_float(name: str, default: float = 0.0) -> float:
            raw = env.get(name, default)
            try:
                val = float(raw)
                if val < 0 or not math.isfinite(val):
                    raise ValueError
                return val
            except (TypeError, ValueError):
                raise ConfigError(f"{name} 必须为非负数") from None

        def flag(name: str, default: bool = False) -> bool:
            raw = env.get(name)
            if raw is None or not str(raw).strip():
                return default
            return str(raw).strip().lower() in {"1", "true", "yes", "on"}

        def resolve_path(name: str, default: str) -> Path:
            raw = env.get(name, default).strip()
            if not raw:
                raise ConfigError(f"{name} 路径不能为空")
            p = Path(raw).expanduser()
            return (base / p).resolve() if not p.is_absolute() else p.resolve()

        token = req("BOT_TOKEN")
        api_hash = req("API_HASH")
        if not re.fullmatch(r"\d+:[A-Za-z0-9_-]{20,}", token):
            raise ConfigError("BOT_TOKEN 格式无效")
        if not re.fullmatch(r"[0-9a-fA-F]{32}", api_hash):
            raise ConfigError("API_HASH 格式无效（应为 32 位十六进制）")

        cfg = cls(
            bot_token=token,
            admin_id=pos("ADMIN_ID"),
            api_id=pos("API_ID"),
            api_hash=api_hash,
            database=resolve_path("DATABASE_PATH", "data/bot.db"),
            sessions_dir=resolve_path("SESSIONS_DIR", "sessions"),
            log_file=resolve_path("LOG_PATH", "logs/bot.log"),
            cache_dir=resolve_path("CACHE_DIR", "cache"),
            max_concurrency=pos("MAX_CONCURRENCY", 5),
            reply_timeout=pos("REPLY_TIMEOUT", 30.0, float),
            export_timeout=pos("EXPORT_TIMEOUT", 60.0, float),
            balance_cache_ttl=pos("BALANCE_CACHE_TTL", 60),
            result_cache_ttl=pos("RESULT_CACHE_TTL", 300),
            hw_cache_ttl=nonneg("HW_CACHE_TTL", 120),
            ocr_timeout=pos("OCR_TIMEOUT", 20.0, float),
            login_ttl=pos("LOGIN_TTL", 300.0, float),
            reconnect_interval=pos("RECONNECT_INTERVAL", 60.0, float),
            shutdown_timeout=pos("SHUTDOWN_TIMEOUT", 20.0, float),
            jr_query_timeout=pos("JR_QUERY_TIMEOUT", 45.0, float),
            jr_auto_preverify=flag("JR_AUTO_PREVERIFY", False),
            jr_captcha_delay_min=nonneg_float("JR_CAPTCHA_DELAY_MIN", 2.0),
            jr_captcha_delay_max=nonneg_float("JR_CAPTCHA_DELAY_MAX", 4.5),
        )
        if cfg.jr_captcha_delay_max < cfg.jr_captcha_delay_min:
            raise ConfigError("JR_CAPTCHA_DELAY_MAX 不得小于 JR_CAPTCHA_DELAY_MIN")

        raw_cache = Path(env.get("CACHE_DIR", "cache").strip()).expanduser()
        cache = cfg.cache_dir
        if ((base / raw_cache).is_symlink() or cache.name not in CACHE_NAMES
                or cache.parent not in {base, cfg.database.parent.parent}
                or (cache.exists() and not cache.is_dir())):
            raise ConfigError("CACHE_DIR 必须是项目根目录或数据目录同级下的独立 cache 或 .jr_cache_files 目录，不能是链接")
        for protected in (base, cfg.database, cfg.sessions_dir, cfg.log_file):
            if protected == cache or cache in protected.parents:
                raise ConfigError("CACHE_DIR 不得包含项目、数据库、Session 或日志")
        for directory in (cfg.database.parent, cfg.sessions_dir, cfg.log_file.parent):
            if directory != base and cache.is_relative_to(directory):
                raise ConfigError("CACHE_DIR 不得位于数据、Session 或日志目录内")
        return cfg
