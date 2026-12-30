"""healthcheck 的额外回归：只读边界、完整轮转扫描、状态机失败路径与输出脱敏。"""
from __future__ import annotations

import importlib.util
import io
import json
import re
import time
import urllib.parse
from datetime import datetime
from pathlib import Path

import pytest


SECRET = "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuv"
SECRET_VARIANTS = (
    SECRET,
    urllib.parse.quote(SECRET, safe=""),
    urllib.parse.quote_plus(SECRET),
)


@pytest.fixture
def hc():
    path = Path(__file__).resolve().parents[1] / "scripts" / "healthcheck.py"
    spec = importlib.util.spec_from_file_location("cxbot_healthcheck_extra", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture
def clean_env(monkeypatch):
    for key in (
        "BOT_TOKEN", "ADMIN_ID", "DATABASE_PATH", "LOG_PATH", "HEALTH_STATE_PATH",
        "HEALTH_ERROR_WINDOW_SEC", "HEALTH_ERROR_THRESHOLD", "HEALTH_ALERT_REPEAT_SEC",
    ):
        monkeypatch.delenv(key, raising=False)
    return monkeypatch


def _fmt(hc, ts):
    return datetime.fromtimestamp(ts, hc.BEIJING).strftime("%Y-%m-%d %H:%M:%S")


def _error_line(hc, ts, text="boom"):
    return f"{_fmt(hc, ts)},123 [ERROR] {text}\n"


def _run_main(hc, tmp_path, monkeypatch, capsys, *, service=True, database=True, logs=True, extra_args=()):
    monkeypatch.setattr("sys.argv", ["healthcheck.py", "--project-root", str(tmp_path), *extra_args])
    monkeypatch.setattr(hc, "check_heartbeat", lambda path: (True, "ok"))
    monkeypatch.setattr(hc, "check_service", lambda s: (service, "active" if service else "inactive"))
    monkeypatch.setattr(hc, "check_database", lambda p: (database, "ok" if database else "db bad"))
    monkeypatch.setattr(hc, "check_logs", lambda *a, **k: (logs, "ok" if logs else "log bad", 0 if logs else 3))
    return hc.main(), capsys.readouterr()


def _assert_no_secret(text, secret=SECRET):
    variants = (secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret))
    assert all(variant not in text for variant in variants if variant)
    assert "api.telegram.org/bot" not in text
    assert "A" * 24 not in text


def test_env_file_bom_export_quotes_and_project_relative_paths(hc, tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text(
        "\ufeffexport BOT_TOKEN = '\"1:abc\"'\r\n"
        "export ADMIN_ID=100\n"
        "DATABASE_PATH=\"'data/bot.db'\"\n"
        "INVALID-KEY=skip\n"
        "NOT A PAIR\n",
        encoding="utf-8",
    )
    parsed = hc.parse_env_file(env)
    assert parsed == {
        "BOT_TOKEN": "1:abc",
        "ADMIN_ID": "100",
        "DATABASE_PATH": "data/bot.db",
    }
    root = tmp_path / "project"
    root.mkdir()
    assert hc.resolve_path(root, "'data/bot.db'", "unused") == (root / "data/bot.db").resolve()
    assert hc.resolve_path(root, None, "logs/bot.log") == (root / "logs/bot.log").resolve()
    absolute = tmp_path / "elsewhere" / "bot.log"
    assert hc.resolve_path(root, f'"{absolute}"', "unused") == absolute.resolve()
    assert hc.resolve_path(root, "~/cxbot-test-marker.db", "unused") == (Path.home() / "cxbot-test-marker.db").resolve()
    for raw in ("", "   ", "''", '""'):
        with pytest.raises(ValueError):
            hc.resolve_path(root, raw, "data/bot.db")


def test_config_main_prefers_process_env_over_dotenv(hc, tmp_path, monkeypatch, capsys):
    root = tmp_path / "project"
    root.mkdir()
    (root / ".env").write_text("BOT_TOKEN=file-token\nADMIN_ID=1\n", encoding="utf-8")
    monkeypatch.setenv("BOT_TOKEN", "123")
    monkeypatch.setenv("ADMIN_ID", "")
    captured = {}

    def fake_run(inner_args, inner_root, env, token):
        captured.update(env=env, token=token, root=inner_root)
        return 0

    monkeypatch.setattr(hc, "_run", fake_run)
    monkeypatch.setattr("sys.argv", ["healthcheck.py", "--project-root", str(root)])
    assert hc.main() == 0
    assert captured["token"] == "123"
    assert captured["env"]["ADMIN_ID"] == ""
    assert captured["root"] == root.resolve()
    assert capsys.readouterr().out == ""


def test_send_rejects_tokens_with_newline_or_space_before_network(hc, monkeypatch):
    called = []
    monkeypatch.setattr(hc.urllib.request, "urlopen", lambda *a, **k: called.append(1))
    for bad in (
        SECRET[:6] + "\n" + SECRET[6:],
        SECRET[:6] + " " + SECRET[6:],
        SECRET + "\r\n",
        "1:short",
        "abc:" + "A" * 24,
        "١٢٣:" + "A" * 24,
        "",
        None,
    ):
        with pytest.raises(RuntimeError) as exc_info:
            hc.send_admin_message(bad, 100, "hello")
        if bad:
            _assert_no_secret(str(exc_info.value), bad)
        assert str(exc_info.value) == "NOTIFY_CONFIG_ERROR:BOT_TOKEN_INVALID"
        assert exc_info.value.__context__ is None and exc_info.value.__cause__ is None
    for bad_admin in (0, -1, True, "100", None):
        with pytest.raises(RuntimeError) as exc_info:
            hc.send_admin_message(SECRET, bad_admin, "hello")
        assert str(exc_info.value) == "NOTIFY_CONFIG_ERROR:ADMIN_ID_INVALID"
        assert exc_info.value.__context__ is None
    assert called == []


def test_send_network_exception_only_exposes_type_not_url_or_encoded_token(hc, monkeypatch):
    def fail(req, timeout):
        # 模拟 ursllib/底层异常：把完整 URL、原始 token 与编码 token 全部写进异常文本。
        raise OSError(
            f"tunnel failed {req.full_url} raw={SECRET} encoded={urllib.parse.quote_plus(SECRET)}"
        )

    monkeypatch.setattr(hc.urllib.request, "urlopen", fail)
    with pytest.raises(RuntimeError) as exc_info:
        hc.send_admin_message(SECRET, 100, "通知正文 " + SECRET)
    error = exc_info.value
    assert str(error) == "NOTIFY_SEND_FAILED:OSError"
    _assert_no_secret(str(error) + repr(error.args) + repr(error))
    assert error.__context__ is None and error.__cause__ is None


def test_send_api_error_ignores_echoed_description_and_keeps_whitelisted_code(hc, monkeypatch):
    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    def fake_urlopen(req, timeout):
        body = {
            "ok": False,
            "error_code": 401,
            "description": "Unauthorized /bot" + SECRET + " " + urllib.parse.quote_plus(SECRET),
        }
        return Response(json.dumps(body).encode("utf-8"))

    monkeypatch.setattr(hc.urllib.request, "urlopen", fake_urlopen)
    with pytest.raises(RuntimeError) as exc_info:
        hc.send_admin_message(SECRET, 100, "hello")
    assert str(exc_info.value) == "NOTIFY_API_ERROR:401"
    _assert_no_secret(str(exc_info.value))
    assert "Unauthorized" not in str(exc_info.value)

    monkeypatch.setattr(
        hc.urllib.request,
        "urlopen",
        lambda req, timeout: Response(b'{"ok":false,"error_code":"echo ' + SECRET.encode() + b'"}'),
    )
    with pytest.raises(RuntimeError) as exc_info:
        hc.send_admin_message(SECRET, 100, "hello")
    assert str(exc_info.value) == "NOTIFY_API_ERROR"
    _assert_no_secret(str(exc_info.value))

    monkeypatch.setattr(hc.urllib.request, "urlopen", lambda req, timeout: Response(b"[]"))
    with pytest.raises(RuntimeError) as exc_info:
        hc.send_admin_message(SECRET, 100, "hello")
    assert str(exc_info.value) == "NOTIFY_RESPONSE_INVALID"


def test_send_malformed_json_exception_hides_raw_response(hc, monkeypatch):
    class Response(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    raw = ('{"description":"' + SECRET + ' ').encode("utf-8")
    monkeypatch.setattr(hc.urllib.request, "urlopen", lambda req, timeout: Response(raw))
    with pytest.raises(RuntimeError) as exc_info:
        hc.send_admin_message(SECRET, 100, "hello")
    assert str(exc_info.value) == "NOTIFY_SEND_FAILED:JSONDecodeError"
    _assert_no_secret(str(exc_info.value) + repr(exc_info.value.args))
    assert exc_info.value.__context__ is None


def test_main_invalid_token_records_only_static_code_and_no_token(hc, tmp_path, clean_env, capsys, monkeypatch):
    secret = SECRET[:6] + "\n" + SECRET[6:]
    clean_env.setenv("BOT_TOKEN", secret)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    sent = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: sent.append(a))
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys, logs=False)
    assert rc == 1 and sent == []
    report = json.loads(captured.out)
    assert report["notify"] == {
        "due": True,
        "kind": "故障",
        "sent": False,
        "error": "NOTIFY_CONFIG_ERROR:BOT_TOKEN_INVALID",
    }
    assert report["alert_state"]["ok"] is True
    persisted = state_path.read_text(encoding="utf-8")
    for text in (captured.out, captured.err, persisted):
        for variant in (secret, urllib.parse.quote(secret, safe=""), urllib.parse.quote_plus(secret), "A" * 24):
            assert variant not in text
    state = json.loads(persisted)
    assert state["pending_kind"] == "故障" and state["status"] == "healthy"


@pytest.mark.parametrize(
    "name,bad_value,error_type",
    [
        ("HEALTH_ERROR_WINDOW_SEC", "600-LEAK\nSECRET=value", "ValueError"),
        ("HEALTH_ERROR_THRESHOLD", "3.5", "ValueError"),
        ("HEALTH_ALERT_REPEAT_SEC", "not-a-number-" + SECRET, "ValueError"),
    ],
)
def test_main_invalid_env_number_reports_only_field_and_type(
    hc, tmp_path, clean_env, capsys, monkeypatch, name, bad_value, error_type
):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    clean_env.setenv(name, bad_value)
    checks = []
    monkeypatch.setattr(hc, "check_heartbeat", lambda path: (True, "ok"))
    monkeypatch.setattr(hc, "check_service", lambda s: checks.append(s))
    sent = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: sent.append(a))
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys)
    assert rc == 1 and checks == [] and sent == []
    report = json.loads(captured.out)
    assert report == {"healthy": False, "fatal": f"CONFIG_ERROR:{name}:{error_type}"}
    assert captured.err == ""
    assert bad_value not in captured.out
    assert not state_path.exists()
    _assert_no_secret(captured.out)


@pytest.mark.parametrize("name", ["DATABASE_PATH", "LOG_PATH", "HEALTH_STATE_PATH"])
def test_main_invalid_path_env_reports_field_and_type_without_saving_state(
    hc, tmp_path, clean_env, capsys, monkeypatch, name
):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    clean_env.setenv(name, "\"'   \"'")
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys)
    assert rc == 1
    assert json.loads(captured.out) == {
        "healthy": False,
        "fatal": f"CONFIG_ERROR:{name}:ValueError",
    }
    assert not state_path.exists() and captured.err == ""


def test_default_paths_and_lower_bound_numeric_clamps(hc, tmp_path, monkeypatch, capsys):
    now = 1_700_000_000.0
    monkeypatch.setattr(hc.time, "time", lambda: now)
    seen = {"service": [], "database": [], "logs": []}
    monkeypatch.setattr(hc, "check_heartbeat", lambda path: (True, "ok"))
    monkeypatch.setattr(hc, "check_service", lambda s: (seen["service"].append(s) or True, "active"))
    monkeypatch.setattr(hc, "check_database", lambda p: (seen["database"].append(p) or True, "ok"))
    monkeypatch.setattr(hc, "check_logs", lambda p, w, t: (seen["logs"].append((p, w, t)) or False, "bad", t))
    sent = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: sent.append(a))

    # 预置一条 100 秒前的故障告警；HEALTH_ALERT_REPEAT_SEC 下限 300 应阻止重复提醒。
    default_state = tmp_path / "data" / "health" / "alert_state.json"
    old_state = dict(hc._default_state(), status="unhealthy", last_alert_at=now - 100.0, last_ok_at=now - 200.0)
    hc.save_alert_state(default_state, old_state)
    env = {
        "BOT_TOKEN": SECRET,
        "ADMIN_ID": "100",
        "HEALTH_ERROR_WINDOW_SEC": "1",
        "HEALTH_ERROR_THRESHOLD": "0",
        "HEALTH_ALERT_REPEAT_SEC": "1",
    }
    rc = hc._run(hc.argparse.Namespace(service="cxbot.service", dry_run=False), tmp_path, env, SECRET)
    assert rc == 1 and sent == []
    report = json.loads(capsys.readouterr().out)
    assert report["notify"] == {"due": False, "kind": "", "sent": False, "error": ""}
    assert seen["service"] == ["cxbot.service"]
    assert seen["database"] == [(tmp_path / "data" / "bot.db").resolve()]
    assert seen["logs"] == [((tmp_path / "logs" / "bot.log").resolve(), 60, 1)]
    # 重复间隔确实钳到 300：仅越过真实下限后才计划“仍未恢复”。
    state = json.loads(default_state.read_text(encoding="utf-8"))
    state["last_alert_at"] = now - 300.0
    hc.save_alert_state(default_state, state)
    assert hc._run(hc.argparse.Namespace(service="cxbot.service", dry_run=False), tmp_path, env, SECRET) == 1
    report = json.loads(capsys.readouterr().out)
    assert report["notify"]["kind"] == "仍未恢复" and report["notify"]["sent"] is True
    assert len(sent) == 1


def test_logs_scan_current_plus_all_five_rotations_without_false_positives(hc, tmp_path, monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr(hc.time, "time", lambda: now)
    log_path = tmp_path / "bot.log"
    # 当前 + .1~.5 各一条；.6 不属于轮转集合，必须忽略。
    for i in range(7):
        target = log_path if i == 0 else log_path.with_name(f"bot.log.{i}")
        target.write_text(_error_line(hc, now - 10, f"file-{i}"), encoding="utf-8")
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=7)
    assert (ok, count) == (True, 6)
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=6)
    assert (ok, count) == (False, 6)
    assert "阈值 6" in detail

    # 旧实现仅读尾部 512 KiB 会丢掉开头这条；现在必须完整扫描并计数。
    huge = _error_line(hc, now - 20, "near-head-must-be-counted") + ("filler-line\n" * 50_000)
    assert len(huge.encode("utf-8")) > 512 * 1024
    log_path.write_text(huge, encoding="utf-8")
    for i in range(1, 6):
        log_path.with_name(f"bot.log.{i}").unlink()
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=2)
    assert (ok, count) == (True, 1)

    # U+2028 不是日志轮转行边界，不能把消息内容伪造成一条 ERROR。
    fake = "\u2028" + f"{_fmt(hc, now - 5)},123 [ERROR] embedded"
    log_path.write_text(_error_line(hc, now - 10, fake), encoding="utf-8")
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=2)
    assert (ok, count) == (True, 1)

    # 时间窗口两端包含，半开外、非法时间和非 ERROR 级别不计。
    boundary = (
        f"{_fmt(hc, now - 600)},123 [ERROR] lower-boundary\n"
        f"{_fmt(hc, now + 300)},123 [CRITICAL] upper-boundary\n"
        f"{_fmt(hc, now - 601)},123 [ERROR] too-old\n"
        f"{_fmt(hc, now + 301)},123 [ERROR] too-future\n"
        "2023-02-30 00:00:00,123 [ERROR] invalid-date\n"
        f"{_fmt(hc, now)},123 [WARNING] not-error\n"
        f"{_fmt(hc, now)},123 [INFO] embedded [ERROR]\n"
    )
    log_path.write_text(boundary, encoding="utf-8")
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=3)
    assert (ok, count) == (True, 2)
    ok, detail, count = hc.check_logs(log_path, window_sec=600, threshold=2)
    assert (ok, count) == (False, 2)


def test_logs_budget_exact_boundary_and_truncated_line_fail_closed(hc, tmp_path, monkeypatch):
    now = 1_700_000_000.0
    monkeypatch.setattr(hc.time, "time", lambda: now)
    log_path = tmp_path / "bot.log"
    first = _error_line(hc, now - 10, "first-complete").encode("utf-8")
    second = _error_line(hc, now - 5, "second-complete").encode("utf-8")
    log_path.write_bytes(first + second)

    # 恰好等于预算且读到 EOF 是完整扫描。
    ok, detail, count = hc.check_logs(log_path, 600, 10, max_bytes=len(first + second))
    assert (ok, count) == (True, 2)
    # 截断在第二行中间：只统计完整第一行，且必须不健康（不完整不能证明健康）。
    ok, detail, count = hc.check_logs(log_path, 600, 999, max_bytes=len(first) + len(second) - 3)
    assert (ok, count) == (False, 1)
    assert "不完整" in detail and "bot.log" in detail
    # 预算落在第一行中间：零条完整错误，也必须 fail-closed。
    ok, detail, count = hc.check_logs(log_path, 600, 999, max_bytes=10)
    assert (ok, count) == (False, 0)
    # 空文件在 0 预算下仍是完整扫描。
    log_path.write_bytes(b"")
    ok, detail, count = hc.check_logs(log_path, 600, 1, max_bytes=0)
    assert (ok, count) == (True, 0)
    # 轮转文件触发预算同样 fail-closed，并准确指出文件名。
    log_path.write_bytes(b"clean\n")
    log_path.with_name("bot.log.2").write_bytes(first + second)
    ok, detail, count = hc.check_logs(log_path, 600, 999, max_bytes=len(first) + 4)
    assert (ok, count) == (False, 1)
    assert "bot.log.2" in detail and "不完整" in detail
    for bad_budget in (-1, True, "100"):
        ok, detail, count = hc.check_logs(log_path, 600, 3, max_bytes=bad_budget)
        assert ok is False and count == 0


def test_logs_read_error_fails_closed_and_hides_raw_exception(hc, tmp_path, monkeypatch):
    log_path = tmp_path / "bot.log"
    log_path.write_text("clean\n", encoding="utf-8")

    def fail_open(self, *args, **kwargs):
        raise PermissionError("cannot read " + SECRET)

    monkeypatch.setattr(hc.Path, "open", fail_open)
    ok, detail, count = hc.check_logs(log_path, 600, 3)
    assert (ok, count) == (False, 0)
    assert detail == "LOG_CHECK_ERROR:PermissionError"
    _assert_no_secret(detail)


def test_database_missing_or_corrupt_is_non_mutating_and_error_is_static(hc, tmp_path):
    missing = tmp_path / "missing.db"
    ok, detail = hc.check_database(missing)
    assert ok is False and "不存在" in detail and not missing.exists()
    corrupt = tmp_path / "corrupt.db"
    raw = ("this is not sqlite " + SECRET + "\n").encode("utf-8")
    corrupt.write_bytes(raw)
    ok, detail = hc.check_database(corrupt)
    assert ok is False and detail == "DATABASE_CHECK_ERROR:DatabaseError"
    assert corrupt.read_bytes() == raw
    _assert_no_secret(detail)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["corrupt.db"]


def test_service_exception_is_static_type_only(hc, monkeypatch):
    def fail(*args, **kwargs):
        raise OSError("systemctl failed " + SECRET)

    monkeypatch.setattr(hc.subprocess, "run", fail)
    ok, detail = hc.check_service("cxbot.service")
    assert ok is False and detail == "SERVICE_CHECK_ERROR:OSError"
    _assert_no_secret(detail)


def test_state_normalization_rejects_bad_types_and_drops_unknown_secrets(hc, tmp_path):
    path = tmp_path / "state.json"
    # 非有限数 / 布尔值 / 错误字符串 / 未知字段均不能原样回写。
    raw = (
        '{"status":"healthy","pending_kind":"故障","last_notice":"故障",'
        '"last_alert_at":true,"last_ok_at":-1,"pending_since":NaN,'
        '"BOT_TOKEN":"' + SECRET + '","unknown":{"x":1}}'
    )
    path.write_text(raw, encoding="utf-8")
    state, error = hc._read_alert_state(path)
    assert state["status"] == "healthy"
    assert state["pending_kind"] == "故障" and state["last_notice"] == "故障"
    assert state["last_alert_at"] == 0.0 and state["last_ok_at"] == 0.0 and state["pending_since"] == 0.0
    assert "BOT_TOKEN" not in state and "unknown" not in state
    assert error == "STATE_FIELDS_INVALID:last_alert_at,last_ok_at,pending_since"
    _assert_no_secret(error)

    normalized, problems = hc._normalize_alert_state(
        {"status": "weird", "pending_kind": 3, "last_notice": ["x"], "last_ok_at": "1"}
    )
    assert normalized == hc._default_state()
    assert problems == ["status", "pending_kind", "last_notice", "last_ok_at"]
    assert hc._normalize_alert_state(None)[1] == ["顶层必须为 JSON 对象"]

    # 合法状态保存后只落盘白名单字段。
    saved = {"status": "unhealthy", "pending_kind": "恢复", "last_alert_at": 123.5, "BOT_TOKEN": SECRET}
    hc.save_alert_state(path, saved)
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted == {
        "status": "unhealthy", "last_alert_at": 123.5, "last_ok_at": 0.0,
        "last_notice": "", "pending_kind": "恢复", "pending_since": 0.0,
    }
    assert hc.load_alert_state(path) == persisted


def test_main_corrupt_state_returns_1_without_notify_or_overwrite(hc, tmp_path, clean_env, capsys, monkeypatch):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    raw = '{"BOT_TOKEN":"' + SECRET + '", broken'
    state_path.write_text(raw, encoding="utf-8")
    sent = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: sent.append(a))
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys)
    assert rc == 1 and sent == []
    report = json.loads(captured.out)
    assert report["healthy"] is True
    assert report["notify"] == {
        "due": False, "kind": "", "sent": False, "error": "STATE_JSON_INVALID:JSONDecodeError",
    }
    assert report["alert_state"] == {"ok": False, "error": "STATE_JSON_INVALID:JSONDecodeError"}
    _assert_no_secret(captured.out + captured.err)
    assert state_path.read_text(encoding="utf-8") == raw


def test_state_save_failure_cancels_notification_write_ahead(hc, tmp_path, clean_env, capsys, monkeypatch):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    sent = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: sent.append(a))

    def fail_save(path, state):
        raise PermissionError("read-only " + SECRET + " " + urllib.parse.quote_plus(SECRET))

    monkeypatch.setattr(hc, "save_alert_state", fail_save)
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys, logs=False)
    assert rc == 1 and sent == []
    report = json.loads(captured.out)
    assert report["healthy"] is False
    assert report["notify"] == {
        "due": True, "kind": "故障", "sent": False, "error": "STATE_SAVE_FAILED:PermissionError",
    }
    assert report["alert_state"] == {"ok": False, "error": "STATE_SAVE_FAILED:PermissionError"}
    _assert_no_secret(captured.out + captured.err)
    assert not state_path.exists()


def test_state_parent_not_directory_cancels_notification(hc, tmp_path, clean_env, capsys, monkeypatch):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    blocked = tmp_path / "blocked"
    blocked.write_text("regular file, cannot be a state directory", encoding="utf-8")
    state_path = blocked / "alert_state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    sent = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: sent.append(a))
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys, logs=False)
    assert rc == 1 and sent == []
    report = json.loads(captured.out)
    assert report["notify"]["due"] is True and report["notify"]["sent"] is False
    assert report["notify"]["error"].startswith("STATE_SAVE_FAILED:")
    assert report["alert_state"]["ok"] is False
    assert report["alert_state"]["error"] == report["notify"]["error"]
    _assert_no_secret(captured.out + captured.err)
    assert blocked.read_text(encoding="utf-8") == "regular file, cannot be a state directory"


def test_send_failure_and_rollback_failure_keep_stable_json(hc, tmp_path, clean_env, capsys, monkeypatch):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    initial = {
        "status": "healthy", "last_alert_at": 11.0, "last_ok_at": 10.0,
        "last_notice": "", "pending_kind": "", "pending_since": 0.0,
    }
    hc.save_alert_state(state_path, initial)
    real_save = hc.save_alert_state
    saves = []

    def flaky_save(path, state):
        saves.append(dict(state))
        if len(saves) == 2:
            raise PermissionError("rollback denied " + SECRET)
        real_save(path, state)

    def fail_send(token, admin, text):
        raise RuntimeError("network error " + token + " " + urllib.parse.quote_plus(token))

    monkeypatch.setattr(hc, "save_alert_state", flaky_save)
    monkeypatch.setattr(hc, "send_admin_message", fail_send)
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys, logs=False)
    assert rc == 2 and len(saves) == 2
    assert saves[0]["status"] == "unhealthy" and saves[0]["pending_kind"] == ""
    assert saves[1]["status"] == "healthy" and saves[1]["pending_kind"] == "故障"
    report = json.loads(captured.out)
    assert report["healthy"] is False
    assert report["notify"] == {
        "due": True,
        "kind": "故障",
        "sent": False,
        "error": "NOTIFY_SEND_FAILED:RuntimeError;STATE_ROLLBACK_FAILED:PermissionError",
    }
    assert report["alert_state"] == {"ok": False, "error": "STATE_ROLLBACK_FAILED:PermissionError"}
    assert len(captured.out.splitlines()) == 1
    _assert_no_secret(captured.out + captured.err)
    # 写入先发的成功态留在磁盘；回滚失败明确可由 alert_state.ok=false 识别。
    persisted = json.loads(state_path.read_text(encoding="utf-8"))
    assert persisted["status"] == "unhealthy" and persisted["pending_kind"] == ""


def test_notify_failure_rolls_back_state_and_never_leaks_raw_exception(hc, tmp_path, clean_env, capsys, monkeypatch):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    hc.save_alert_state(state_path, hc._default_state())

    def fail_send(token, admin, text):
        raise RuntimeError(f"POST https://api.telegram.org/bot{token}/sendMessage {urllib.parse.quote_plus(token)}")

    monkeypatch.setattr(hc, "send_admin_message", fail_send)
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys, logs=False)
    assert rc == 2
    report = json.loads(captured.out)
    assert report["notify"] == {
        "due": True, "kind": "故障", "sent": False, "error": "NOTIFY_SEND_FAILED:RuntimeError",
    }
    assert report["alert_state"] == {"ok": True, "error": ""}
    _assert_no_secret(captured.out + captured.err)
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert state["status"] == "healthy" and state["pending_kind"] == "故障" and state["pending_since"] > 0
    _assert_no_secret(state_path.read_text(encoding="utf-8"))


def test_no_notice_state_save_failure_returns_nonzero(hc, tmp_path, clean_env, capsys, monkeypatch):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    monkeypatch.setattr(hc, "save_alert_state", lambda p, s: (_ for _ in ()).throw(OSError("disk full " + SECRET)))
    rc, captured = _run_main(hc, tmp_path, monkeypatch, capsys)
    assert rc == 1
    report = json.loads(captured.out)
    assert report["healthy"] is True
    assert report["notify"] == {
        "due": False, "kind": "", "sent": False, "error": "STATE_SAVE_FAILED:OSError",
    }
    assert report["alert_state"] == {"ok": False, "error": "STATE_SAVE_FAILED:OSError"}
    _assert_no_secret(captured.out + captured.err)


def test_dry_run_is_read_only_even_when_unhealthy_and_redacts_check_details(hc, tmp_path, clean_env, capsys, monkeypatch):
    clean_env.setenv("BOT_TOKEN", SECRET)
    clean_env.setenv("ADMIN_ID", "100")
    state_path = tmp_path / "nested" / "state.json"
    clean_env.setenv("HEALTH_STATE_PATH", str(state_path))
    sent = []
    monkeypatch.setattr(hc, "send_admin_message", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(hc, "check_heartbeat", lambda path: (True, "ok"))
    monkeypatch.setattr(hc, "check_service", lambda s: (False, "bad " + SECRET + " " + urllib.parse.quote(SECRET, safe="")))
    monkeypatch.setattr(hc, "check_database", lambda p: (True, "ok"))
    monkeypatch.setattr(hc, "check_logs", lambda *a, **k: (False, "bad " + SECRET, 3))
    monkeypatch.setattr("sys.argv", ["healthcheck.py", "--project-root", str(tmp_path), "--dry-run"])
    rc = hc.main()
    captured = capsys.readouterr()
    assert rc == 1 and sent == [] and not state_path.exists() and not state_path.parent.exists()
    report = json.loads(captured.out)
    # dry-run 可以报告“将触发故障通知”，但实际不发送、不落盘。
    assert report["notify"] == {"due": True, "kind": "故障", "sent": False, "error": ""}
    assert report["alert_state"] == {"ok": True, "error": ""}
    assert "[REDACTED]" in report["service"]["detail"] and "[REDACTED]" in report["logs"]["detail"]
    _assert_no_secret(captured.out + captured.err)


def test_plan_notice_pending_retries_and_new_failure_after_healthy(hc):
    now = 10_000.0
    state = hc._default_state()
    assert hc.plan_notice(False, state, now, 3600) == "故障"
    assert hc.plan_notice(True, state, now, 3600) == ""
    state.update(status="unhealthy", last_alert_at=now)
    assert hc.plan_notice(False, state, now + 3599, 3600) == ""
    assert hc.plan_notice(False, state, now + 3600, 3600) == "仍未恢复"
    pending = dict(state, pending_kind="仍未恢复", pending_since=now)
    assert hc.plan_notice(False, pending, now + 1, 3600) == "仍未恢复"
    assert hc.plan_notice(True, pending, now + 1, 3600) == "恢复"
    recovery_pending = dict(state, pending_kind="恢复", pending_since=now)
    assert hc.plan_notice(True, recovery_pending, now + 1, 3600) == "恢复"
    # 恢复待补发期间再次故障，不应补发恢复；跨过重复间隔后按仍未恢复提醒。
    assert hc.plan_notice(False, recovery_pending, now + 1, 3600) == ""
    assert hc.plan_notice(False, recovery_pending, now + 3600, 3600) == "仍未恢复"
    # 跳过通知后的健康状态只更新心跳，仍保留可规划的状态。
    healthy = hc._success_state(state, True, "恢复", now + 5)
    assert healthy["status"] == "healthy" and healthy["pending_kind"] == "" and healthy["last_ok_at"] == now + 5
    assert hc.plan_notice(True, healthy, now + 6, 3600) == ""
    assert hc.plan_notice(False, healthy, now + 7, 3600) == "故障"


def _lowercase_percent_escapes(value: str) -> str:
    """仅小写百分号转义的十六进制字母，同时覆盖双重编码的 %25XX。"""
    value = re.sub(r"%25[0-9A-Fa-f]{2}", lambda match: match.group(0).lower(), value)
    return re.sub(r"%[0-9A-Fa-f]{2}", lambda match: match.group(0).lower(), value)


def test_redact_text_masks_lowercase_and_double_percent_encoded_secret(hc):
    encoded = urllib.parse.quote(SECRET, safe="")
    double_encoded = urllib.parse.quote(encoded, safe="")
    variants = (
        encoded,
        _lowercase_percent_escapes(encoded),
        urllib.parse.quote_plus(SECRET),
        double_encoded,
        _lowercase_percent_escapes(double_encoded),
    )
    assert "%3A" in encoded and "%3a" in variants[1]
    assert "%253A" in double_encoded and "%253a" in variants[4]
    for variant in variants:
        assert hc._redact_text(f"before {variant} after", SECRET) == "before [REDACTED] after"


def test_redact_text_masks_unknown_token_in_raw_and_encoded_telegram_urls(hc):
    unknown_token = "987654:UNKNOWN_SENTINEL_TOKEN_12345678901234567890"
    url = f"https://api.telegram.org/bot{unknown_token}/sendMessage?chat_id=100"
    encoded_url = urllib.parse.quote(url, safe="")
    double_encoded_url = urllib.parse.quote(encoded_url, safe="")
    variants = (
        url,
        "HTTPS://API.TELEGRAM.ORG" + url[len("https://api.telegram.org"):],
        urllib.parse.quote(url),
        encoded_url,
        _lowercase_percent_escapes(encoded_url),
        double_encoded_url,
        _lowercase_percent_escapes(double_encoded_url),
    )
    assert "%3a" in variants[4] and "%253a" in variants[6]
    for variant in variants:
        redacted = hc._redact_text(f"before {variant} after", SECRET)
        assert redacted.startswith("before ") and redacted.endswith(" after")
        assert unknown_token not in redacted and "UNKNOWN_SENTINEL_TOKEN" not in redacted
        assert "987654" not in redacted
        assert "[REDACTED]" in redacted
        assert hc._redact_text(redacted, SECRET) == redacted
