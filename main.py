"""cxbot 进程入口：在导入运行模块、创建任何运行期文件之前收紧 POSIX 权限。"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from bot.config import Config

_PRIVATE_UMASK = 0o077
_PRIVATE_DIR_MODE = 0o700
_PROJECT_ROOT = Path(__file__).resolve().parent

# 只收紧配置指定的运行目录本身；公共父目录、家目录和系统目录一律不碰。
_PROTECTED_SYSTEM_DIRS = frozenset(
    {
        "/", "/root", "/home", "/Users", "/tmp",
        "/opt", "/srv", "/mnt", "/media", "/Volumes",
        "/var", "/var/cache", "/var/lib", "/var/log", "/var/tmp",
        "/private/tmp", "/private/var/tmp",
    }
)
_PROTECTED_SYSTEM_PREFIXES = (
    "/bin", "/boot", "/dev", "/etc", "/lib", "/lib32", "/lib64", "/libx32",
    "/proc", "/run", "/sbin", "/sys", "/usr", "/System", "/Library", "/Applications",
    "/private/etc", "/private/var/db", "/private/var/root",
)


def _set_private_umask() -> None:
    """POSIX 下让此后创建的锁、日志、数据库、缓存及字节码默认仅属主可访问。"""
    if os.name == "posix":
        os.umask(_PRIVATE_UMASK)


def _is_protected_directory(path: Path, project_root: Path) -> bool:
    # 保护项目根目录本身及其祖先（例如 /root、/home/user、/）。
    if project_root == path or project_root.is_relative_to(path):
        return True
    if str(path) in _PROTECTED_SYSTEM_DIRS:
        return True
    if path == Path.home().resolve():
        return True
    if path.parent in (Path("/home"), Path("/Users")):
        return True
    return any(path.is_relative_to(Path(prefix)) for prefix in _PROTECTED_SYSTEM_PREFIXES)


def _tighten_existing_runtime_dirs(
    cfg: Config, *, project_root: Path | None = None
) -> tuple[Path, ...]:
    """将已存在且确属本应用的数据库/缓存/日志目录设为 0700。

    不创建缺失目录，不递归修改内容，不跟随末级符号链接，不修改项目根、
    公共父目录、家目录或系统目录。权限收紧失败时保留原状，由启动阶段
    的私有 umask 继续保护后续新建文件。
    """
    if os.name != "posix":
        return ()

    root = (project_root or _PROJECT_ROOT).resolve()
    candidates = (cfg.database.parent, cfg.cache_dir, cfg.log_file.parent)
    hardened: list[Path] = []
    seen: set[Path] = set()
    open_flags = (
        os.O_RDONLY
        | getattr(os, "O_DIRECTORY", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )

    for directory in candidates:
        try:
            info = os.lstat(directory)
        except OSError:
            continue
        if not stat.S_ISDIR(info.st_mode):
            continue
        try:
            resolved = Path(directory).resolve(strict=True)
        except (OSError, RuntimeError):
            continue
        if resolved in seen or _is_protected_directory(resolved, root):
            continue
        seen.add(resolved)

        fd = -1
        try:
            # O_NOFOLLOW + fchmod 避免在检查与改权限之间跟随被替换的符号链接。
            fd = os.open(resolved, open_flags)
            if not stat.S_ISDIR(os.fstat(fd).st_mode):
                continue
            os.fchmod(fd, _PRIVATE_DIR_MODE)
        except OSError:
            continue
        finally:
            if fd >= 0:
                os.close(fd)
        hardened.append(resolved)
    return tuple(hardened)


def main() -> None:
    # 必须发生在导入 bot.* 与调用 BotApp 之前：它们会创建 __pycache__、锁和运行文件。
    _set_private_umask()

    import asyncio
    import sys

    from bot.app import BotApp
    from bot.config import Config, ConfigError

    try:
        cfg = Config.load()
        # BotApp 构造/启动前完成已有目录收紧；新建目录自动继承私有 umask。
        _tighten_existing_runtime_dirs(cfg)
        asyncio.run(BotApp(cfg).run())
    except ConfigError as exc:
        print(f"配置错误：{exc}", file=sys.stderr)
        raise SystemExit(2)
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        print(f"启动或运行失败：{type(exc).__name__}，请查看日志文件。", file=sys.stderr)
        raise SystemExit(1)


if __name__ == "__main__":
    main()
