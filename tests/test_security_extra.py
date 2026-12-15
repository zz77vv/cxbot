"""入口权限加固回归测试；涉及 POSIX umask/chmod 的用例在 Windows 跳过。"""
from __future__ import annotations

import os
import stat
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

import main as entry

PROJECT_ROOT = Path(__file__).resolve().parents[1]
POSIX_ONLY = pytest.mark.skipif(os.name != "posix", reason="POSIX umask/chmod 语义")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _cfg(data: Path, cache: Path, log_file: Path) -> SimpleNamespace:
    return SimpleNamespace(
        database=data / "bot.db",
        cache_dir=cache,
        log_file=log_file,
    )


def _quickstart_env(harness: Path, data: Path, cache: Path, logs: Path, sessions: Path) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONPATH", "PYTHONHOME", "PYTHONSTARTUP"}}
    env.update(
        {
            "PYTHONPATH": str(harness),
            "PYTHONDONTWRITEBYTECODE": "1",
            # 真实 Config.load + 真实 main.py；仅用替身替换需联网的 BotApp。
            "BOT_TOKEN": "123456:ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
            "API_HASH": "0123456789abcdef0123456789abcdef",
            "ADMIN_ID": "1",
            "API_ID": "1",
            "DATABASE_PATH": str(data / "bot.db"),
            "CACHE_DIR": str(cache),
            "LOG_PATH": str(logs / "bot.log"),
            "SESSIONS_DIR": str(sessions),
            "MAX_CONCURRENCY": "5",
            "REPLY_TIMEOUT": "30",
            "EXPORT_TIMEOUT": "60",
            "BALANCE_CACHE_TTL": "60",
            "RESULT_CACHE_TTL": "300",
            "HW_CACHE_TTL": "120",
            "OCR_TIMEOUT": "20",
            "LOGIN_TTL": "300",
            "RECONNECT_INTERVAL": "60",
            "SHUTDOWN_TIMEOUT": "20",
        }
    )
    return env


def _run_quickstart(tmp_path: Path, cfg: SimpleNamespace, sessions: Path) -> subprocess.CompletedProcess[str]:
    """以 `python main.py` 方式启动；BotApp 替身只创建本地锁、日志、数据库和缓存。"""
    harness = tmp_path / "harness"
    harness.mkdir()
    (harness / "sitecustomize.py").write_text(
        "\n".join(
            [
                "import logging",
                "import os",
                "import sqlite3",
                "import sys",
                "import types",
                "from pathlib import Path",
                f"sys.path.insert(0, {str(PROJECT_ROOT)!r})",
                "import bot",
                "class BotApp:",
                "    def __init__(self, cfg):",
                "        self.cfg = cfg",
                "    async def run(self):",
                "        # os.umask(0o077) 同时返回旧值，不改变已验证的私有 umask。",
                "        if os.umask(0o077) != 0o077:",
                "            raise RuntimeError('main.py 未在 BotApp 之前设置 077 umask')",
                "        db, cache, log_file = self.cfg.database, self.cfg.cache_dir, self.cfg.log_file",
                "        db.parent.mkdir(parents=True, exist_ok=True)",
                "        cache.mkdir(parents=True, exist_ok=True)",
                "        log_file.parent.mkdir(parents=True, exist_ok=True)",
                "        (db.parent / 'instance.lock').write_text('lock', encoding='utf-8')",
                "        handler = logging.FileHandler(log_file, mode='a', encoding='utf-8')",
                "        handler.emit(logging.LogRecord('security-test', logging.INFO, __file__, 1, 'started', (), None))",
                "        handler.close()",
                "        (cache / 'probe.cache').write_text('cache', encoding='utf-8')",
                "        conn = sqlite3.connect(db)",
                "        conn.execute('CREATE TABLE IF NOT EXISTS probe (x INTEGER)')",
                "        conn.commit()",
                "        conn.close()",
                "stub = types.ModuleType('bot.app')",
                "stub.BotApp = BotApp",
                "sys.modules['bot.app'] = stub",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    env = _quickstart_env(
        harness, cfg.database.parent, cfg.cache_dir, cfg.log_file.parent, sessions
    )
    return subprocess.run(
        [sys.executable, "-B", str(PROJECT_ROOT / "main.py")],
        cwd=PROJECT_ROOT,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=20,
    )


@POSIX_ONLY
def test_private_umask_is_applied_by_entry_helper():
    old = os.umask(0o022)
    try:
        entry._set_private_umask()
        assert os.umask(0o077) == 0o077
    finally:
        os.umask(old)


@POSIX_ONLY
def test_tightens_existing_runtime_dirs_and_skips_unsafe_targets(tmp_path):
    project = tmp_path / "project"
    data, cache, logs = project / "data", project / "cache", project / "logs"
    outside = tmp_path / "outside"
    for directory in (project, data, cache, logs, outside):
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
    existing_file = data / "old.txt"
    existing_file.write_text("kept", encoding="utf-8")
    existing_file.chmod(0o644)

    # logs 缺失：不创建；outside 通过 cache 的符号链接指向，不应被跟随。
    (project / "cache").rmdir()
    (project / "cache").symlink_to(outside, target_is_directory=True)
    cfg = _cfg(data, project / "cache", project / "missing" / "bot.log")
    hardened = entry._tighten_existing_runtime_dirs(cfg, project_root=project)

    assert hardened == (data.resolve(),)
    assert _mode(data) == 0o700
    assert _mode(outside) == 0o755
    assert _mode(project) == 0o755
    assert _mode(existing_file) == 0o644  # 只收紧目录，不递归触碰已有文件
    assert not (project / "missing").exists()

    # 项目根/祖先、/root 与系统目录即使被配置也不能改权限。
    cfg_root = _cfg(project, project, project / "bot.log")
    assert entry._tighten_existing_runtime_dirs(cfg_root, project_root=project) == ()
    assert _mode(project) == 0o755
    assert entry._is_protected_directory(Path("/root"), project)
    assert entry._is_protected_directory(Path("/etc"), project)
    assert entry._is_protected_directory(Path("/var/log"), project)
    assert not entry._is_protected_directory(Path("/var/lib/cxbot/data"), project)


@POSIX_ONLY
def test_quickstart_fresh_runtime_artifacts_are_owner_only(tmp_path):
    data, cache, logs, sessions = (
        tmp_path / "data", tmp_path / "cache", tmp_path / "logs", tmp_path / "sessions"
    )
    cfg = _cfg(data, cache, logs / "bot.log")
    proc = _run_quickstart(tmp_path, cfg, sessions)
    assert proc.returncode == 0, proc.stderr

    artifacts = [data, cache, logs]
    for directory in (data, cache, logs):
        artifacts.extend(directory.rglob("*"))
    assert (data / "bot.db").is_file()
    assert (data / "instance.lock").is_file()
    assert (logs / "bot.log").is_file()
    assert (cache / "probe.cache").is_file()
    for artifact in artifacts:
        assert artifact.exists() and not artifact.is_symlink()
        assert _mode(artifact) & 0o077 == 0, f"{artifact} 对 group/other 开放：{_mode(artifact):o}"


@POSIX_ONLY
def test_quickstart_tightens_preexisting_dirs_before_creating_files(tmp_path):
    data, cache, logs, sessions = (
        tmp_path / "data", tmp_path / "cache", tmp_path / "logs", tmp_path / "sessions"
    )
    outside = tmp_path / "outside"
    for directory in (data, cache, logs, outside):
        directory.mkdir(mode=0o755)
        directory.chmod(0o755)
    old_file = data / "existing.log"
    old_file.write_text("old", encoding="utf-8")
    old_file.chmod(0o644)
    cfg = _cfg(data, cache, logs / "bot.log")

    proc = _run_quickstart(tmp_path, cfg, sessions)
    assert proc.returncode == 0, proc.stderr

    for directory in (data, cache, logs):
        assert _mode(directory) == 0o700
        for path in directory.rglob("*"):
            if path != old_file:
                assert path.is_file() and _mode(path) & 0o077 == 0
    assert _mode(old_file) == 0o644  # 旧文件不递归改；0700 目录已阻断其他用户遍历
    assert _mode(outside) == 0o755
