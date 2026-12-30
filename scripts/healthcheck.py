#!/usr/bin/env python3
"""cxbot 外部健康检查（只依赖标准库，不导入 bot 运行模块）。

检查项：systemd 服务、SQLite 只读完整性、最近窗口 ERROR/CRITICAL 数量。
告警状态机持久化在 HEALTH_STATE_PATH；通知失败返回退出码 2 并在下一轮重试。
退出码：0=健康且无需补发通知；1=不健康或配置/状态错误；2=有通知但发送失败（需重试）。
"""
from __future__ import annotations

import argparse
import functools
import json
import math
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

BEIJING = timezone(timedelta(hours=8))
LOG_ERROR_RE = re.compile(r"^(?P<ts>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})[,.]\d+ \[(?:ERROR|CRITICAL)\]")
FUTURE_SKEW_SEC = 300
LOG_ROTATED_BACKUPS = 5
# 与 bot.logging_setup 的 10 MiB 轮转上限对齐并留出余量；超过预算时 fail-closed。
LOG_SCAN_MAX_BYTES = 16 * 1024 * 1024
_ENV_KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]*$")
_BOT_TOKEN_RE = re.compile(r"[0-9]+:[A-Za-z0-9_-]{20,}")
_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{5,}:[A-Za-z0-9_-]{20,}\b")
# 同时识别原始 URL、仅 token 编码及整条 URL 被 quote/quote_plus 编码一层或两层的形态。
_ENCODED_URL_DELIMITER = (
    r"(?:%2[Ff]|%252[Ff]|%3[Ff]|%253[Ff]|%23|%2523|%20|%2520|%22|%2522|%27|%2527)"
)
_TELEGRAM_URL_RE = re.compile(
    r"(?i)(https?(?::|%3[Aa]|%253[Aa])"
    r"(?:/|%2[Ff]|%252[Ff]){2}"
    r"api\.telegram\.org"
    r"(?:/|%2[Ff]|%252[Ff])bot)"
    r"((?:(?!" + _ENCODED_URL_DELIMITER + r")[^\s/?#\"'<>])+)"
)
_REDACTED = "[REDACTED]"
_ALLOWED_STATUS = {"healthy", "unhealthy"}
_ALLOWED_PENDING = {"", "故障", "仍未恢复", "恢复"}
_ALLOWED_NOTICE = {"", "故障", "仍未恢复", "恢复"}
_NUMERIC_STATE_FIELDS = ("last_alert_at", "last_ok_at", "pending_since", "observed_at")


def _percent_escape_pattern(value: str) -> str:
    """仅让百分号转义中的十六进制字母大小写不敏感，其余字符精确保留。"""
    pieces: list[str] = []
    index = 0
    while index < len(value):
        if value[index] == "%" and index + 2 < len(value) and all(
            char in "0123456789ABCDEFabcdef" for char in value[index + 1 : index + 3]
        ):
            digits = value[index + 1 : index + 3]
            pieces.append("%")
            for char in digits:
                pieces.append(f"[{char.lower()}{char.upper()}]" if char.isalpha() else char)
            index += 3
            # 双重编码中的第一层转义会变成 %25XX；XX 的十六进制大小写也应兼容。
            if digits == "25" and index + 2 <= len(value) and all(
                char in "0123456789ABCDEFabcdef" for char in value[index : index + 2]
            ):
                for char in value[index : index + 2]:
                    pieces.append(
                        f"[{char.lower()}{char.upper()}]" if char.isalpha() else char
                    )
                index += 2
            continue
        pieces.append(re.escape(value[index]))
        index += 1
    return "".join(pieces)


@functools.lru_cache(maxsize=32)
def _encoded_secret_patterns(secret: str) -> tuple[re.Pattern[str], ...]:
    """生成一层/两层 quote 与 quote_plus 变体，覆盖大小写百分号转义与双重编码。"""
    encoded: set[str] = set()
    frontier = {secret}
    for _ in range(2):
        following: set[str] = set()
        for value in frontier:
            for candidate in (
                urllib.parse.quote(value, safe=""),
                urllib.parse.quote_plus(value),
            ):
                if candidate != value:
                    following.add(candidate)
        encoded.update(following)
        frontier = following
    encoded.discard(secret)
    return tuple(
        re.compile(_percent_escape_pattern(value))
        for value in sorted(encoded, key=len, reverse=True)
    )


def _redact_text(text: object, secret: str = "") -> str:
    """移除已知凭据及其常见 URL 编码形态，并兜底屏蔽 Telegram token 形态。"""
    value = str(text)
    if secret:
        value = value.replace(secret, _REDACTED)
        for pattern in _encoded_secret_patterns(secret):
            value = pattern.sub(_REDACTED, value)
    value = _TELEGRAM_URL_RE.sub(r"\1" + _REDACTED, value)
    value = _TELEGRAM_TOKEN_RE.sub(_REDACTED, value)
    return value


def _redact_value(value: object, secret: str = "") -> object:
    if isinstance(value, str):
        return _redact_text(value, secret)
    if isinstance(value, list):
        return [_redact_value(item, secret) for item in value]
    if isinstance(value, dict):
        return {
            _redact_text(key, secret): _redact_value(item, secret)
            for key, item in value.items()
        }
    return value


def parse_env_file(path: Path) -> dict[str, str]:
    """读取与 bot.config.parse_env_file 兼容的 .env（支持 BOM 与 export 前缀）。"""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    for raw in path.read_text(encoding="utf-8-sig", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        if not _ENV_KEY_RE.fullmatch(key):
            continue
        # 与 bot.config.parse_env_file 对齐：兼容引号叠加，去除两端全部引号。
        result[key] = value.strip().strip("\"'")
    return result


def resolve_path(root: Path, raw: str | None, default: str) -> Path:
    """与 bot.config.resolve_path 对齐：去引号/空白、展开 ~、解析为绝对路径。"""
    value = (default if raw is None else raw).strip().strip("\"'").strip()
    if not value:
        raise ValueError("路径配置不能为空")
    base = Path(root).expanduser().resolve()
    path = Path(value).expanduser()
    return (path if path.is_absolute() else base / path).resolve()


def check_service(service: str) -> tuple[bool, str]:
    try:
        cp = subprocess.run(
            ["systemctl", "is-active", service],
            capture_output=True,
            text=True,
            timeout=10,
        )
        lines = [line.strip() for line in (cp.stdout or cp.stderr or "").splitlines() if line.strip()]
        detail = lines[0] if lines else f"rc={cp.returncode}"
        return cp.returncode == 0 and detail == "active", detail
    except Exception as exc:
        return False, f"SERVICE_CHECK_ERROR:{type(exc).__name__}"


def check_database(db_path: Path) -> tuple[bool, str]:
    """只读方式检查 SQLite：不建表、不写心跳、不改 WAL。"""
    if not db_path.is_file():
        return False, f"数据库文件不存在: {db_path}"
    conn: sqlite3.Connection | None = None
    try:
        uri = db_path.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=10)
        conn.execute("PRAGMA query_only=ON")
        conn.execute("PRAGMA busy_timeout=10000")
        row = conn.execute("PRAGMA quick_check").fetchone()
        if not row or str(row[0]).lower() != "ok":
            return False, f"quick_check: {row[0] if row else 'empty'}"
        has_accounts = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='accounts'"
        ).fetchone()
        if not has_accounts:
            return False, "缺少 accounts 表"
        return True, f"ok (size={db_path.stat().st_size}, read-only)"
    except Exception as exc:
        return False, f"DATABASE_CHECK_ERROR:{type(exc).__name__}"
    finally:
        if conn is not None:
            conn.close()


def _log_candidates(log_path: Path, rotated_backups: int) -> list[Path]:
    candidates = [log_path]
    for i in range(1, max(0, rotated_backups) + 1):
        candidates.append(log_path.with_name(f"{log_path.name}.{i}"))
    return candidates


def check_heartbeat(path: Path) -> tuple[bool, str]:
    try:
        with path.open("rb") as stream:
            age = time.time() - os.fstat(stream.fileno()).st_mtime
            failed = int(stream.read(32))
        if not -30 <= age <= 120:
            return False, "主循环心跳过期或时间异常"
        if failed:
            return False, f"后台任务或轮询停止 {failed} 项"
        return True, "主循环心跳正常"
    except (OSError, ValueError):
        return False, "心跳缺失或不可读"


def _count_log_errors(data: bytes, lower: float, upper: float, bursts=None) -> int:
    count = 0
    # 日志轮转以字节/换行切分；只按 LF 分行，避免消息内的 U+2028 等被当成新日志行。
    for raw_line in data.split(b"\n"):
        line = raw_line.rstrip(b"\r").decode("utf-8", errors="replace")
        match = LOG_ERROR_RE.match(line)
        if not match:
            continue
        try:
            dt = datetime.strptime(match.group("ts"), "%Y-%m-%d %H:%M:%S").replace(tzinfo=BEIJING)
            ts = dt.timestamp()
        except ValueError:
            continue
        if lower <= ts <= upper:
            if (bursts is not None and "[ERROR] telegram.ext.Updater:" in line
                    and "polling for updates" in line and "error_type=NetworkError" in line):
                bursts.add(int(ts))
            else:
                count += 1
    return count


def check_logs(
    log_path: Path,
    window_sec: int,
    threshold: int,
    max_bytes: int = LOG_SCAN_MAX_BYTES,
    rotated_backups: int = LOG_ROTATED_BACKUPS,
) -> tuple[bool, str, int]:
    """完整扫描当前日志及轮转备份中的 (now-window_sec, now+5min] ERROR/CRITICAL 行。

    max_bytes 是单个文件的扫描预算。完整读取后才给出 ok=True；任一文件超过预算
    或读取失败时返回 ok=False（不完整结果不能证明健康）。超预算时只统计完整行。
    """
    if not log_path.is_file():
        return False, f"日志文件不存在: {log_path}", 0
    count = 0
    try:
        if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
            return False, f"日志扫描上限非法: {max_bytes!r}", 0
        now = time.time()
        lower = now - window_sec
        upper = now + FUTURE_SKEW_SEC
        incomplete: list[str] = []
        bursts = set()
        for path in _log_candidates(log_path, rotated_backups):
            if not path.is_file():
                continue
            with path.open("rb") as fh:
                # 多读 1 字节判断 EOF：文件恰为 max_bytes 时仍是完整扫描。
                data = fh.read(max_bytes + 1)
            if len(data) > max_bytes:
                incomplete.append(path.name)
                prefix = data[:max_bytes]
                last_newline = prefix.rfind(b"\n")
                if last_newline >= 0:
                    count += _count_log_errors(prefix[: last_newline + 1], lower, upper, bursts)
                continue
            count += _count_log_errors(data, lower, upper, bursts)
        # 以第一条错误为窗口起点，跨轮转文件合并一分钟内的轮询网络重试。
        until = 0
        for ts in sorted(bursts):
            if ts >= until:
                count += 1
                until = ts + 60
        if incomplete:
            detail = (
                f"日志扫描超过上限 {max_bytes} 字节，结果不完整: {', '.join(incomplete)}；"
                f"已扫描完整行内 ERROR/CRITICAL {count} 条"
            )
            return False, detail, count
        ok = count < threshold
        detail = f"最近 {window_sec // 60} 分钟 ERROR/CRITICAL {count} 条（阈值 {threshold}）"
        if bursts:
            detail += "（轮询网络错误按一分钟合并）"
        return ok, detail, count
    except Exception as exc:
        return False, f"LOG_CHECK_ERROR:{type(exc).__name__}", count


def _default_state() -> dict:
    return {
        "status": "healthy",
        "last_alert_at": 0.0,
        "last_ok_at": 0.0,
        "last_notice": "",
        "pending_kind": "",
        "pending_since": 0.0,
    }


def _normalize_alert_state(data: object) -> tuple[dict, list[str]]:
    state = _default_state()
    if not isinstance(data, dict):
        return state, ["顶层必须为 JSON 对象"]
    problems: list[str] = []
    for key, allowed in (
        ("status", _ALLOWED_STATUS),
        ("pending_kind", _ALLOWED_PENDING),
        ("last_notice", _ALLOWED_NOTICE),
    ):
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, str) and value in allowed:
            state[key] = value
        else:
            problems.append(key)
    for key in _NUMERIC_STATE_FIELDS:
        if key not in data:
            continue
        value = data[key]
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            problems.append(key)
            continue
        try:
            number = float(value)
        except (OverflowError, ValueError):
            problems.append(key)
            continue
        if not math.isfinite(number) or number < 0:
            problems.append(key)
            continue
        state[key] = number
    # 仅保留白名单字段；旧状态文件中的多余字段（包括误写入的凭据）不会回写到磁盘。
    return state, problems


def _read_alert_state(path: Path) -> tuple[dict, str]:
    state = _default_state()
    try:
        if not path.exists():
            return state, ""
        if not path.is_file():
            return state, "STATE_PATH_NOT_FILE"
        raw = path.read_text(encoding="utf-8")
    except Exception as exc:
        return state, f"STATE_READ_FAILED:{type(exc).__name__}"
    try:
        data = json.loads(raw)
    except Exception as exc:
        return state, f"STATE_JSON_INVALID:{type(exc).__name__}"
    normalized, problems = _normalize_alert_state(data)
    if problems:
        return normalized, "STATE_FIELDS_INVALID:" + ",".join(problems)
    return normalized, ""


def load_alert_state(path: Path) -> dict:
    """容错读取状态；字段异常时回退到默认值，并丢弃未知字段。"""
    return _read_alert_state(path)[0]


def save_alert_state(path: Path, state: dict) -> None:
    normalized, problems = _normalize_alert_state(state)
    if problems:
        raise ValueError("告警状态字段无效: " + ", ".join(problems))
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="health_", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(normalized, fh, ensure_ascii=False, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass


def send_admin_message(token: str, admin_id: int, text: str, timeout: float = 15.0) -> None:
    # 仅接受与 bot.config 一致的 token 形态，避免换行/空格/路径分隔符进入 URL 或异常文本。
    if not isinstance(token, str) or not _BOT_TOKEN_RE.fullmatch(token):
        raise RuntimeError("NOTIFY_CONFIG_ERROR:BOT_TOKEN_INVALID") from None
    if isinstance(admin_id, bool) or not isinstance(admin_id, int) or admin_id <= 0:
        raise RuntimeError("NOTIFY_CONFIG_ERROR:ADMIN_ID_INVALID") from None
    failure_type = ""
    try:
        url = f"https://api.telegram.org/bot{token}/sendMessage"
        payload = urllib.parse.urlencode({"chat_id": str(admin_id), "text": text[:4000]}).encode("utf-8")
        req = urllib.request.Request(url, data=payload, method="POST")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            body = json.loads(resp.read().decode("utf-8", errors="replace"))
    except Exception as exc:
        # 只保留异常类型；在 except 块外抛出，__context__ 也不保留携带 URL/BOT_TOKEN 的对象。
        failure_type = type(exc).__name__
    if failure_type:
        raise RuntimeError(f"NOTIFY_SEND_FAILED:{failure_type}")
    if not isinstance(body, dict):
        raise RuntimeError("NOTIFY_RESPONSE_INVALID") from None
    if body.get("ok") is not True:
        # Telegram description 可能回显请求内容，不写入异常文本；只保留白名单错误码。
        error_code = body.get("error_code")
        if isinstance(error_code, int) and not isinstance(error_code, bool):
            raise RuntimeError(f"NOTIFY_API_ERROR:{error_code}") from None
        raise RuntimeError("NOTIFY_API_ERROR") from None


def build_message(kind: str, report: dict, checks: dict, secret: str = "") -> str:
    icon = {"故障": "🟠", "仍未恢复": "🟠", "恢复": "🟢"}.get(kind, "ℹ️")
    lines = [
        f"{icon}【cxbot 健康检查】{kind}",
        f"时间：{report['time']}",
        f"服务：{checks['service'][1]}",
        f"数据库：{checks['database'][1]}",
        f"日志：{checks['logs'][1]}",
    ]
    if kind != "恢复":
        failed = [f"{name}={checks[name][1]}" for name in ("service", "database", "logs") if not checks[name][0]]
        lines.append("异常项：" + "；".join(failed))
    return _redact_text("\n".join(lines), secret)


def plan_notice(healthy: bool, state: dict, now: float, repeat_sec: int) -> str:
    """根据已提交状态与 pending_kind 决定本轮应发送的通知类型。"""
    normalized, _ = _normalize_alert_state(state if isinstance(state, dict) else {})
    pending = normalized["pending_kind"]
    status = normalized["status"]
    if pending == "恢复":
        if healthy:
            return "恢复"
        pending = ""
    if pending in {"故障", "仍未恢复"}:
        if not healthy:
            return pending
        pending = ""
    if not healthy:
        if status != "unhealthy":
            return "故障"
        if now - normalized["last_alert_at"] >= repeat_sec:
            return "仍未恢复"
        return ""
    if status == "unhealthy":
        return "恢复"
    return ""


def quiet_notice(checks, heartbeat, state, now):
    """日志仅供诊断。服务及心跳异常需跨两轮确认，已通知的故障不重复发。"""
    healthy = checks["service"][0] and checks["database"][0] and heartbeat[0]
    previous = state.pop("observed_at", None)
    if healthy:
        return True, "恢复" if state["status"] == "unhealthy" else ""
    if state["status"] == "unhealthy":
        return False, ""
    immediate = (not checks["database"][0] or state["pending_kind"] == "故障"
                 or (not heartbeat[0] and heartbeat[1].startswith("后台任务或轮询停止")))
    if immediate or (previous is not None and 180 <= now - previous <= 720):
        return False, "故障"
    state["observed_at"] = previous if previous is not None and 0 <= now - previous < 180 else now
    return False, ""


def _success_state(state: dict, healthy: bool, kind: str, now: float) -> dict:
    updated = dict(state)
    updated["status"] = "healthy" if healthy else "unhealthy"
    updated["last_alert_at"] = now
    updated["last_notice"] = kind
    updated["pending_kind"] = ""
    updated["pending_since"] = 0.0
    if healthy:
        updated["last_ok_at"] = now
    return updated


def _failed_notice_state(state: dict, kind: str, now: float) -> dict:
    updated = dict(state)
    if updated.get("pending_kind") != kind or not updated.get("pending_since"):
        updated["pending_since"] = now
    updated["pending_kind"] = kind
    return updated


def _run(args: argparse.Namespace, root: Path, env: dict[str, str], token: str) -> int:
    path_values: dict[str, Path] = {}
    for name, default in (
        ("DATABASE_PATH", "data/bot.db"),
        ("LOG_PATH", "logs/bot.log"),
        ("HEALTH_STATE_PATH", "data/health/alert_state.json"),
    ):
        try:
            path_values[name] = resolve_path(root, env.get(name), default)
        except (TypeError, ValueError, OSError) as exc:
            fatal = f"CONFIG_ERROR:{name}:{type(exc).__name__}"
            print(json.dumps({"healthy": False, "fatal": fatal}, ensure_ascii=False))
            return 1
    db_path = path_values["DATABASE_PATH"]
    log_path = path_values["LOG_PATH"]
    state_path = path_values["HEALTH_STATE_PATH"]

    env_numbers: dict[str, int] = {}
    for name, default, minimum in (
        ("HEALTH_ERROR_WINDOW_SEC", "600", 60),
        ("HEALTH_ERROR_THRESHOLD", "3", 1),
        ("HEALTH_ALERT_REPEAT_SEC", "3600", 300),
    ):
        try:
            env_numbers[name] = max(minimum, int(env.get(name, default)))
        except (TypeError, ValueError) as exc:
            # 不输出原始值或异常 str：非法值本身可能含凭据/换行。
            fatal = f"CONFIG_ERROR:{name}:{type(exc).__name__}"
            print(json.dumps({"healthy": False, "fatal": fatal}, ensure_ascii=False))
            return 1
    window_sec = env_numbers["HEALTH_ERROR_WINDOW_SEC"]
    threshold = env_numbers["HEALTH_ERROR_THRESHOLD"]
    repeat_sec = env_numbers["HEALTH_ALERT_REPEAT_SEC"]

    checks = {
        "service": check_service(args.service),
        "database": check_database(db_path),
        "logs": check_logs(log_path, window_sec, threshold)[:2],
    }
    heartbeat = check_heartbeat(db_path.parent / "cxbot.heartbeat")
    if not heartbeat[0]:
        checks["service"] = False, checks["service"][1] + "；" + heartbeat[1]
    healthy = all(item[0] for item in checks.values())
    now = time.time()
    state, state_error = _read_alert_state(state_path)
    quiet = env.get("HEALTH_QUIET", "0").strip() == "1"
    if quiet and not state_error:
        healthy, kind = quiet_notice(checks, heartbeat, state, now)
    else:
        kind = "" if state_error else plan_notice(healthy, state, now, repeat_sec)
    should_notify = bool(kind)
    report = {
        "healthy": healthy,
        "quiet": quiet,
        "heartbeat": {"ok": heartbeat[0], "detail": heartbeat[1]},
        "time": datetime.fromtimestamp(now, BEIJING).strftime("%Y-%m-%d %H:%M:%S"),
        "service": {"ok": checks["service"][0], "detail": checks["service"][1]},
        "database": {"ok": checks["database"][0], "detail": checks["database"][1]},
        "logs": {"ok": checks["logs"][0], "detail": checks["logs"][1]},
        "notify": {"due": should_notify, "kind": kind, "sent": False, "error": ""},
        "alert_state": {"ok": not state_error, "error": ""},
    }
    if state_error:
        message = state_error
        report["alert_state"] = {"ok": False, "error": message}
        report["notify"]["error"] = message
        report = _redact_value(report, token)
        print(json.dumps(report, ensure_ascii=False))
        return 1
    if args.dry_run:
        report = _redact_value(report, token)
        print(json.dumps(report, ensure_ascii=False))
        return 0 if healthy else 1

    if should_notify:
        admin_id = 0
        config_error = ""
        if not isinstance(token, str) or not token:
            config_error = "BOT_TOKEN_MISSING"
        elif not _BOT_TOKEN_RE.fullmatch(token):
            config_error = "BOT_TOKEN_INVALID"
        else:
            try:
                admin_id = int(env.get("ADMIN_ID", "0"))
            except (TypeError, ValueError):
                config_error = "ADMIN_ID_INVALID"
            else:
                if admin_id <= 0:
                    config_error = "ADMIN_ID_INVALID"
        if config_error:
            report["notify"]["error"] = f"NOTIFY_CONFIG_ERROR:{config_error}"
            try:
                save_alert_state(state_path, _failed_notice_state(state, kind, now))
            except Exception as exc:
                message = f"STATE_SAVE_FAILED:{type(exc).__name__}"
                report["alert_state"] = {"ok": False, "error": message}
                report["notify"]["error"] = report["notify"]["error"] + ";" + message
            report = _redact_value(report, token)
            print(json.dumps(report, ensure_ascii=False))
            return 1

        # 先写后发（write-ahead）：状态落盘失败就不发通知；发送成功后无需再写，
        # 因而不会出现“已送达但状态落后”导致的重复告警。
        try:
            save_alert_state(state_path, _success_state(state, healthy, kind, now))
        except Exception as exc:
            message = f"STATE_SAVE_FAILED:{type(exc).__name__}"
            report["alert_state"] = {"ok": False, "error": message}
            report["notify"]["error"] = message
            report = _redact_value(report, token)
            print(json.dumps(report, ensure_ascii=False))
            return 1
        try:
            send_admin_message(
                token,
                admin_id,
                build_message(kind, report, checks, secret=token),
            )
        except Exception as exc:
            send_error = f"NOTIFY_SEND_FAILED:{type(exc).__name__}"
            report["notify"]["error"] = send_error
            try:
                save_alert_state(state_path, _failed_notice_state(state, kind, now))
            except Exception as save_exc:
                save_error = f"STATE_ROLLBACK_FAILED:{type(save_exc).__name__}"
                report["alert_state"] = {"ok": False, "error": save_error}
                report["notify"]["error"] = send_error + ";" + save_error
            report = _redact_value(report, token)
            print(json.dumps(report, ensure_ascii=False))
            return 2
        report["notify"]["sent"] = True
        report = _redact_value(report, token)
        print(json.dumps(report, ensure_ascii=False))
        return 0 if healthy else 1

    next_state = dict(state)
    next_state["pending_kind"] = ""
    next_state["pending_since"] = 0.0
    if healthy:
        next_state["status"] = "healthy"
        next_state["last_ok_at"] = now
    try:
        save_alert_state(state_path, next_state)
    except Exception as exc:
        message = f"STATE_SAVE_FAILED:{type(exc).__name__}"
        report["alert_state"] = {"ok": False, "error": message}
        report["notify"]["error"] = message
        report = _redact_value(report, token)
        print(json.dumps(report, ensure_ascii=False))
        return 1
    report = _redact_value(report, token)
    print(json.dumps(report, ensure_ascii=False))
    return 0 if healthy else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="cxbot health check")
    parser.add_argument("--project-root", default="/root/cxbot")
    parser.add_argument("--service", default="cxbot.service")
    parser.add_argument("--dry-run", action="store_true", help="只输出 JSON 报告，不通知、不写告警状态")
    args = parser.parse_args()
    token = os.environ.get("BOT_TOKEN", "")
    try:
        root = Path(args.project_root).expanduser().resolve()
        # 与 bot.config.Config.load 一致：进程环境（systemd）优先于 .env。
        env = parse_env_file(root / ".env")
        env.update(os.environ)
        token = env.get("BOT_TOKEN", "")
        return _run(args, root, env, token)
    except Exception as exc:
        fatal = f"INTERNAL_ERROR:{type(exc).__name__}"
        print(json.dumps({"healthy": False, "fatal": fatal}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    sys.exit(main())
