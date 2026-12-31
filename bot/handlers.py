"""Telegram Bot 命令与回调路由（单管理员守卫 + 节流进度编辑 + 在途请求追踪）。"""
from __future__ import annotations

import asyncio
import logging
import math
import re
import time
from contextlib import nullcontext
from datetime import datetime
from pathlib import Path

from telegram import BotCommand, BotCommandScopeChat, BotCommandScopeDefault, Update
from telegram.error import BadRequest, TelegramError
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from .db import BEIJING_TZ, beijing_date
from .targets import JR_FREE_DAILY_LIMIT, TARGETS
from .jr import PagesCancelled
from .utils import ProgressEditor, split_text

log = logging.getLogger(__name__)

JR_ROUTE_RE = re.compile(r"^/jr(?:@\w+)?(?:\+|\s|$)", re.I)
JR_PARSE_RE = re.compile(r"^/jr(?:@(?P<bot>\w+))?(?:(?:\+|\s+)(?P<body>.*))?$", re.I | re.S)
ALL_ROUTE_RE = re.compile(r"^/all(?:@\w+)?(?:\+|\s|$)", re.I)
ALL_PARSE_RE = re.compile(r"^/all(?:@(?P<bot>\w+))?(?:(?:\+|\s+)(?P<body>.*))?$", re.I | re.S)
HW_SHORTCUT_CMDS = ("bq", "bq1", "lm", "lm1")

COMMANDS = {
    "start": "显示管理员菜单",
    "help": "显示使用帮助",
    "all": "双查（同时并发查巨人 + 核武器，支持多行批量）",
    "jr": "巨人查询（支持 /jr+内容 与多行批量）",
    "hw": "核武器私聊查询（支持多行批量）",
    "bq1": "核武器补齐快捷方式（等同 /hw /bq1 ...）",
    "lm1": "核武器猎魔快捷方式（等同 /hw /lm1 ...）",
    "jrpre": "手动预过全账号巨人验证（可加 force 强制）",
    "jrmem": "查看/重置巨人会员标记（不重置冷却、额度、预验记录）",
    "jrban": "查看/筛查/重置巨人封禁协议号（支持 check 与 reset）",
    "qd": "手动触发全账号签到",
    "jf": "查询全账号各平台积分",
    "status": "查看协议号与运行状态",
    "release": "手动取消并释放进行中的请求",
    "login": "私聊登录添加协议号",
    "cancel": "取消当前登录流程",
}

STATE_LABELS = {
    "online": "🟢 在线",
    "offline": "⚪ 离线",
    "unauthorized": "🔴 未授权",
    "unavailable": "🟡 冷却中",
    "error": "🔴 异常",
    "success": "成功",
    "claimed": "已领取",
    "skipped": "已跳过",
    "failed": "失败",
    "timeout": "超时",
    "rate_limited": "限流",
}


def _short_label(text: str, limit: int = 24) -> str:
    clean = " ".join((text or "").split())
    return clean if len(clean) <= limit else clean[: limit - 1] + "…"


async def safe_edit(msg, text: str) -> None:
    try:
        await msg.edit_text(text)
    except BadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            log.warning("编辑消息失败", exc_info=exc)
    except TelegramError as exc:
        log.warning("编辑消息失败", exc_info=exc)


async def _mark_cancelled(target, text: str) -> None:
    try:
        if isinstance(target, ProgressEditor):
            await asyncio.wait_for(target.update(text, force=True), 2.0)
        else:
            await asyncio.wait_for(safe_edit(target, text), 2.0)
    except Exception:
        pass


async def send_long(message, text: str) -> None:
    for chunk in split_text(text):
        await message.reply_text(chunk)


def parse_jr_input(raw_text: str, bot_username: str | None = None) -> str | None:
    m = JR_PARSE_RE.match((raw_text or "").strip())
    if not m:
        return None
    if m["bot"] and bot_username and m["bot"].casefold() != bot_username.casefold():
        return None
    return (m["body"] or "").strip()


def parse_all_input(raw_text: str, bot_username: str | None = None) -> str | None:
    m = ALL_PARSE_RE.match((raw_text or "").strip())
    if not m:
        return None
    if m["bot"] and bot_username and m["bot"].casefold() != bot_username.casefold():
        return None
    return (m["body"] or "").strip()


def parse_hw_shortcut_lines(raw_text: str, bot_username: str | None = None) -> tuple[str, list[str]] | None:
    """把 /bq1 xx冬 3xxxx4（支持多行）解析为核武器实际发送命令列表。"""
    stripped = (raw_text or "").strip()
    m = re.match(r"^/(?P<cmd>bq1?|lm1?)(?:@(?P<bot>\w+))?(?:\s+(?P<body>.*))?$", stripped, re.I | re.S)
    if not m:
        return None
    if m["bot"] and bot_username and m["bot"].casefold() != bot_username.casefold():
        return None
    cmd = f"/{m['cmd'].lower()}"
    body = (m["body"] or "").strip()
    if not body:
        return cmd, []
    items: list[str] = []
    for raw_line in body.splitlines():
        ln = raw_line.strip()
        if not ln:
            continue
        items.append(ln if ln.startswith("/") else f"{cmd} {ln}")
    return cmd, list(dict.fromkeys(items))


async def sync_admin_menu(bot, admin_id: int) -> None:
    try:
        await bot.set_my_commands([], scope=BotCommandScopeDefault())
        await bot.set_my_commands(
            [BotCommand(cmd, desc) for cmd, desc in COMMANDS.items()],
            scope=BotCommandScopeChat(admin_id),
        )
    except BadRequest as exc:
        if "chat not found" not in str(exc).lower():
            log.warning("同步管理员菜单失败", exc_info=exc)
    except TelegramError as exc:
        log.warning("同步管理员菜单失败", exc_info=exc)


def _release_summary(targets, now_mono: float) -> str:
    if not targets:
        return "当前没有进行中的请求需要释放。"
    ended = sum(req.task.done() for req in targets)
    lines = [f"已请求取消 {len(targets)} 个任务，已结束 {ended} 个，尚未结束 {len(targets) - ended} 个。"]
    for req in targets:
        status = "已结束" if req.task.done() else "等待结束"
        if not req.task.done():
            status += f"，已运行 {max(0, int(now_mono - req.started_at))}s"
        lines.append(f"• {req.label}（{status}）")
    return "\n".join(lines)


def checkin_summary(results):
    if not results:
        return "暂无已登录协议号。"
    labels = {"success": "✅ 本次成功", "previous": "✅ 24小时内已签到",
              "claimed": "🟢 已领取", "banned": "🚫 已封禁",
              "timeout": "⏳ 超时", "failed": "❌ 失败",
              "rate_limited": "⚠️ 限流", "unavailable": "⚪ 不可用"}
    counts = {}
    details = []
    now = time.time()
    for i, (phone, items) in enumerate(results, 1):
        details.append(f"\n{i:02d} │ ****{phone[-4:]}")
        for name, result in items:
            key = getattr(result, "category", "") or result.status
            label = labels.get(key, STATE_LABELS.get(key, key))
            group = counts.setdefault(name, {})
            group[label] = group.get(label, 0) + 1
            line = f"{name}：{label}"
            if result.status in ("claimed", "failed", "timeout", "rate_limited", "unavailable"):
                line += f"（{result.reason}）"
            details.append(line)
            when = getattr(result, "next_check", None)
            if when and when > now and key in ("claimed", "previous", "success"):
                hours, mins = divmod(math.ceil((when - now) / 60), 60)
                details.append(f"  下次检查：{hours}小时{mins}分钟后")
    lines = [f"📋 手动签到汇总 · {len(results)} 个账号"]
    for name, group in counts.items():
        lines.append(f"\n{name}")
        lines.extend(f"{label}：{n}" for label, n in group.items())
    return "\n".join(lines + ["\n━━━━ 账号详情 ━━━━"] + details)


def register_handlers(application: Application, app) -> None:
    balance_lock = asyncio.Lock()
    hw_batch_lock = asyncio.Lock()

    async def admin_only(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_chat or update.effective_chat.type != "private":
            raise ApplicationHandlerStop
        if update.edited_message is not None:
            raise ApplicationHandlerStop
        user = update.effective_user
        if not user or user.id != app.cfg.admin_id:
            if update.effective_message:
                try:
                    await update.effective_message.reply_text("⛔ 仅限管理员使用本机器人。")
                except TelegramError:
                    pass
            raise ApplicationHandlerStop
        if not app.accepting:
            if update.effective_message:
                try:
                    await update.effective_message.reply_text("⏳ 机器人正在关闭或重启，请稍后再试。")
                except TelegramError:
                    pass
            raise ApplicationHandlerStop

    async def on_start_help(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if update.effective_chat and update.effective_chat.type == "private":
            await sync_admin_menu(context.bot, app.cfg.admin_id)
        lines = ["🛠 管理员控制台（v3）\n"]
        lines.extend(f"/{cmd} - {desc}" for cmd, desc in COMMANDS.items())
        lines.append("/jr+内容 - 巨人查询快捷方式")
        await update.effective_message.reply_text("\n".join(lines))

    async def on_status(update: Update, context: ContextTypes.DEFAULT_TYPE):
        async with app.track_request("status", "/status 状态检查"):
            accounts = tuple(app.pool.accounts.values())
            await asyncio.gather(*(app.pool.refresh(a) for a in accounts if not a.lock.locked()))
            meta_map = await app.db.all_account_meta()
            checkins = await app.db.all_checkins()
            bot_names = {t.key: t.name for t in TARGETS}
            ck_by_phone: dict[str, list[str]] = {}
            for row in checkins:
                if row["bot_key"] in bot_names:
                    st = STATE_LABELS.get(row["last_status"], row["last_status"])
                    ck_by_phone.setdefault(row["phone"], []).append(f"{bot_names[row['bot_key']]}:{st}")

            now = time.time()
            today = beijing_date(now)
            usage_map = await app.db.all_jr_daily_usage(today)
            lines = ["📡 协议号运行状态"]
            for acc in accounts:
                meta = meta_map.get(acc.phone, {})
                st = STATE_LABELS.get(acc.state.value, acc.state.value)
                extras: list[str] = []
                if acc.error_type:
                    extras.append(acc.error_type)
                if meta.get("jr_banned"):
                    extras.append("🚫JR已封禁")
                if acc.flood_until > now:
                    extras.append(f"限流剩{math.ceil(acc.flood_until - now)}s")
                cd = meta.get("jr_cooldown_until", 0.0)
                if cd > now:
                    extras.append(f"JR冷却剩{math.ceil(cd - now)}s")
                mem = meta.get("jr_membership", "unknown")
                if mem == "member":
                    extras.append("JR会员")
                else:
                    used = usage_map.get(acc.phone, 0)
                    extras.append(f"JR今日 {used}/{JR_FREE_DAILY_LIMIT}")
                if meta.get("jr_preverify_date") == today:
                    extras.append("JR已验")
                suffix = f"（{' · '.join(extras)}）" if extras else ""
                lines.append(f"• {acc.phone}：{st}{suffix}")
                if acc.phone in ck_by_phone:
                    lines.append("  最近签到：" + "，".join(ck_by_phone[acc.phone]))

            online_cnt = sum(1 for a in accounts if a.state.value == "online")
            banned_cnt = sum(1 for a in accounts if meta_map.get(a.phone, {}).get("jr_banned"))
            active = app.list_active_requests(exclude_current=True)
            lines.append(
                f"\n总账号：{len(accounts)} ｜ 在线：{online_cnt} ｜ JR已封禁：{banned_cnt} ｜ 进行中请求：{len(active)}"
            )
            if app.jr.preverify_lock.locked():
                lines.append("🔐 后台状态：巨人预验证进行中")
            if active:
                now_mono = time.monotonic()
                for req in active:
                    elapsed = max(0, int(now_mono - req.started_at))
                    lines.append(f"• {req.label}（已运行 {elapsed}s）")
                lines.append("发送 /release 可手动取消并释放。")
            await send_long(update.effective_message, "\n".join(lines))

    async def on_checkin(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        if app.checkins.manual_lock.locked():
            await msg.reply_text("已有手动签到正在进行，请稍候。")
            return
        async with app.track_request("qd", "/qd 手动签到"), app.checkins.manual_lock:
            progress = await msg.reply_text("⏳ 正在执行全账号签到，最多等待 4 分钟…")
            try:
                results = await app.checkins.run_manual_all()
            except asyncio.CancelledError:
                await _mark_cancelled(progress, "🛑 手动签到已取消并释放。")
                raise
            chunks = split_text(checkin_summary(results))
            await safe_edit(progress, chunks[0])
            for chunk in chunks[1:]:
                await msg.reply_text(chunk)

    async def on_balance(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        if balance_lock.locked():
            await msg.reply_text("已有积分查询正在进行，请稍候。")
            return
        async with app.track_request("jf", "/jf 积分查询"), balance_lock:
            progress = await msg.reply_text("⏳ 正在查询全账号各平台积分，最多等待 4 分钟…")
            try:
                results = await app.balances.query_all()
            except asyncio.CancelledError:
                await _mark_cancelled(progress, "🛑 积分查询已取消并释放。")
                raise
            lines = ["📊 账号积分汇总"]
            for phone, items in results:
                sub = "\n".join(
                    f"  {name}：{r.value}" if r.ok else f"  {name}：失败（{r.reason}）"
                    for name, r in items
                )
                lines.append(f"{phone}\n{sub}")
            text = "\n\n".join(lines) if results else "暂无已登录协议号。"
            chunks = split_text(text)
            await safe_edit(progress, chunks[0])
            for chunk in chunks[1:]:
                await msg.reply_text(chunk)

    async def _deliver_text(chat_id: int, bot, editor: ProgressEditor, text: str) -> None:
        chunks = split_text(text)
        await editor.update(chunks[0], force=True)
        for chunk in chunks[1:]:
            await bot.send_message(chat_id=chat_id, text=chunk)

    async def _deliver_jr_result(chat_id: int, bot, editor: ProgressEditor, res) -> None:
        start = time.monotonic()
        try:
            await _send_jr_result(chat_id, bot, editor, res)
        finally:
            log.info("jr_delivery duration_ms=%d", int((time.monotonic() - start) * 1000))

    async def _send_jr_result(chat_id, bot, editor, res):
        if not res.ok:
            await editor.update(f"❌ 巨人查询未完成：{res.reason}", force=True)
            return
        if res.kind == "empty":
            await editor.update(res.text or "查询空", force=True)
            return
        if res.kind == "file" and res.file_path:
            path = Path(res.file_path)
            with path.open("rb") as f:
                caption = (
                    "⚠️ 部分结果（翻页未完整）"
                    if res.partial
                    else ("✅ 巨人查询完成（缓存）" if res.from_cache else "✅ 巨人查询完成")
                )
                await bot.send_document(chat_id=chat_id, document=f, filename=res.file_name, caption=caption)
            try:
                await editor.message.delete()
            except TelegramError:
                await editor.update("✅ 结果文件已发送。", force=True)
            return

        prefix = "✅ 巨人查询完成（命中缓存）\n\n" if res.from_cache else "✅ 巨人查询完成\n\n"
        await _deliver_text(chat_id, bot, editor, prefix + res.text)

    async def _send_partial(exc, bot, chat_id):
        if not isinstance(exc, PagesCancelled) or not exc.partial or not app.accepting or app.pool.stopping:
            return
        try:
            await asyncio.wait_for(bot.send_document(
                chat_id=chat_id, document=("已取消，以下为部分结果\n\n" + exc.partial).encode(),
                filename="巨人查询部分结果.txt", caption="⚠️ 已取消，仅包含已收集的页面。",
            ), timeout=3)
        except Exception as err:
            log.warning("jr_partial_delivery_failed type=%s", type(err).__name__)

    async def on_jr(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        body = parse_jr_input(msg.text, context.bot.username)
        if body is None:
            return
        if not body:
            await msg.reply_text("用法：/jr 查询内容 或 /jr+查询内容\n支持多行批量（每行一条）。")
            return

        lines = list(dict.fromkeys(ln.strip() for ln in body.splitlines() if ln.strip()))
        chat_id = update.effective_chat.id
        req_label = f"/jr {_short_label(lines[0])}" if len(lines) == 1 else f"/jr 批量({len(lines)}条)"

        async with app.track_request("jr", req_label):
            if len(lines) == 1:
                progress = await msg.reply_text("⏳ 收到巨人查询任务，准备处理…")
                editor = ProgressEditor(progress)
                try:
                    res = await app.jr.query(lines[0], on_progress=editor.update)
                except asyncio.CancelledError as exc:
                    await _send_partial(exc, context.bot, chat_id)
                    await _mark_cancelled(editor, "🛑 巨人查询已手动取消并释放。")
                    raise
                await _deliver_jr_result(chat_id, context.bot, editor, res)
                return

            summary = await msg.reply_text(f"📦 巨人批量查询：共 {len(lines)} 条（已去重），逐条执行…")
            summary_ed = ProgressEditor(summary, min_interval=1.0)
            hit_cnt = empty_cnt = fail_cnt = 0
            stopped_reason = ""
            p_ed: ProgressEditor | None = None
            try:
                for idx, item in enumerate(lines, 1):
                    if not app.accepting or app.pool.stopping:
                        stopped_reason = "程序正在关闭"
                        break
                    p_msg = await msg.reply_text(f"⏳ [{idx}/{len(lines)}] 正在查询…")
                    p_ed = ProgressEditor(p_msg)
                    res = await app.jr.query(
                        item,
                        on_progress=lambda t, ed=p_ed, i=idx: ed.update(f"[{i}/{len(lines)}] {t}"),
                    )
                    await _deliver_jr_result(chat_id, context.bot, p_ed, res)
                    p_ed = None
                    if res.ok:
                        if res.kind == "empty":
                            empty_cnt += 1
                        else:
                            hit_cnt += 1
                    else:
                        fail_cnt += 1
                        if res.fatal_batch:
                            stopped_reason = res.reason
                            break
                    await summary_ed.update(
                        f"📦 巨人批量进度：{idx}/{len(lines)}（命中 {hit_cnt}，空 {empty_cnt}，失败 {fail_cnt}）"
                    )
            except asyncio.CancelledError as exc:
                await _send_partial(exc, context.bot, chat_id)
                if p_ed is not None:
                    await _mark_cancelled(p_ed, "🛑 已手动取消。")
                remain = len(lines) - hit_cnt - empty_cnt - fail_cnt
                await _mark_cancelled(
                    summary_ed,
                    f"🛑 巨人批量已手动取消并释放：命中 {hit_cnt}，空 {empty_cnt}，失败 {fail_cnt}，未执行 {remain}",
                )
                raise

            remain = len(lines) - hit_cnt - empty_cnt - fail_cnt
            if stopped_reason:
                await summary_ed.update(
                    f"⚠️ 巨人批量已提前暂停：命中 {hit_cnt}，空 {empty_cnt}，失败 {fail_cnt}，未执行 {remain}\n原因：{stopped_reason}",
                    force=True,
                )
            else:
                await summary_ed.update(
                    f"✅ 巨人批量完成：共 {len(lines)} 条（命中 {hit_cnt}，空 {empty_cnt}，失败 {fail_cnt}）",
                    force=True,
                )

    async def _deliver_hw_result(chat_id: int, bot, editor: ProgressEditor, res, *, prefix_tag: str = "") -> None:
        tag = f"{prefix_tag} " if prefix_tag else ""
        if not res.ok:
            await editor.update(f"❌ {tag}核武器查询失败：{res.reason}", force=True)
            return
        if res.kind == "empty":
            label = f"{tag}核武器{res.text or '查询空'}" if tag else f"核武器{res.text or '查询空'}"
            if res.from_cache:
                label += "（缓存）"
            await editor.update(label, force=True)
            return
        if res.kind == "file" and res.file_path:
            with Path(res.file_path).open("rb") as f:
                caption = (
                    f"✅ {tag}核武器查询完成（缓存）"
                    if res.from_cache
                    else (f"✅ {tag}核武器查询完成" if tag else None)
                )
                await bot.send_document(
                    chat_id=chat_id,
                    document=f,
                    filename=res.file_name,
                    caption=caption,
                )
            try:
                await editor.message.delete()
            except TelegramError:
                await editor.update(
                    f"✅ {tag}核武器 TXT 已发送（缓存）。" if res.from_cache else f"✅ {tag}核武器 TXT 已发送。",
                    force=True,
                )
            return
        prefix = f"✅ {tag}核武器查询完成（缓存）\n\n" if res.from_cache else (f"✅ {tag}核武器查询完成\n\n" if tag else "")
        await _deliver_text(chat_id, bot, editor, prefix + res.text)

    async def _run_hw_lines(update: Update, context: ContextTypes.DEFAULT_TYPE, lines: list[str], req_kind: str = "hw"):
        msg = update.effective_message
        is_batch = len(lines) > 1
        # 批量任务仍防重入；单条请求不在这里 fail-fast，交给 HWService 做同键合并/异键忙碌判断。
        if is_batch and (hw_batch_lock.locked() or app.hw.is_busy):
            await msg.reply_text("已有核武器查询任务进行中，请稍候。")
            return

        chat_id = update.effective_chat.id
        req_label = f"/{req_kind} {_short_label(lines[0])}" if len(lines) == 1 else f"/{req_kind} 批量({len(lines)}条)"
        batch_guard = hw_batch_lock if is_batch else nullcontext()

        async with app.track_request("hw", req_label), batch_guard:
            if len(lines) == 1:
                progress = await msg.reply_text("⏳ 正在查询核武器…")
                editor = ProgressEditor(progress)
                try:
                    res = await app.hw.query(lines[0], on_progress=editor.update)
                except asyncio.CancelledError:
                    await _mark_cancelled(editor, "🛑 核武器查询已手动取消并释放。")
                    raise
                await _deliver_hw_result(chat_id, context.bot, editor, res)
                return

            summary = await msg.reply_text(f"📦 核武器批量查询：共 {len(lines)} 条，逐条执行…")
            summary_ed = ProgressEditor(summary, min_interval=1.0)
            ok_cnt = empty_cnt = fail_cnt = 0
            stopped_reason = ""
            try:
                for idx, item in enumerate(lines, 1):
                    if not app.accepting or app.pool.stopping:
                        stopped_reason = "程序正在关闭"
                        break
                    await summary_ed.update(
                        f"⏳ 核武器批量第 {idx}/{len(lines)} 条（命中 {ok_cnt}，空 {empty_cnt}，失败 {fail_cnt}）…"
                    )
                    res = await app.hw.query(item)
                    if res.ok:
                        if res.kind == "empty":
                            empty_cnt += 1
                            await context.bot.send_message(
                                chat_id=chat_id,
                                text=f"[{idx}/{len(lines)}] 核武器{res.text or '查询空'}",
                            )
                        else:
                            ok_cnt += 1
                            if res.kind == "file" and res.file_path:
                                with Path(res.file_path).open("rb") as f:
                                    await context.bot.send_document(
                                        chat_id=chat_id,
                                        document=f,
                                        filename=res.file_name,
                                        caption="✅ 核武器查询完成（缓存）" if res.from_cache else None,
                                    )
                            else:
                                prefix = "✅ 核武器查询完成（缓存）\n\n" if res.from_cache else ""
                                for chunk in split_text(prefix + res.text):
                                    await context.bot.send_message(chat_id=chat_id, text=chunk)
                    else:
                        fail_cnt += 1
                        await context.bot.send_message(chat_id=chat_id, text=f"❌ 第 {idx} 条查询失败：{res.reason}")
                        if res.fatal_batch:
                            stopped_reason = res.reason
                            break
            except asyncio.CancelledError:
                remain = len(lines) - ok_cnt - empty_cnt - fail_cnt
                await _mark_cancelled(
                    summary_ed,
                    f"🛑 核武器批量已手动取消并释放：命中 {ok_cnt}，空 {empty_cnt}，失败 {fail_cnt}，未执行 {remain}",
                )
                raise

            remain = len(lines) - ok_cnt - empty_cnt - fail_cnt
            if stopped_reason:
                await summary_ed.update(
                    f"⚠️ 核武器批量已提前暂停：命中 {ok_cnt}，空 {empty_cnt}，失败 {fail_cnt}，未执行 {remain}\n原因：{stopped_reason}",
                    force=True,
                )
            else:
                await summary_ed.update(
                    f"✅ 核武器批量完成：共 {len(lines)} 条，命中 {ok_cnt}，空 {empty_cnt}，失败 {fail_cnt}。",
                    force=True,
                )

    async def on_hw(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        if not update.effective_chat or update.effective_chat.type != "private":
            await msg.reply_text("请在机器人私聊中使用 /hw。")
            return
        parts = (msg.text or "").split(maxsplit=1)
        if len(parts) != 2 or not parts[1].strip():
            await msg.reply_text("用法：/hw 查询内容\n支持多行批量（每行一条），也可直接发 /bq1、/lm1。")
            return
        lines = list(dict.fromkeys(ln.strip() for ln in parts[1].splitlines() if ln.strip()))
        await _run_hw_lines(update, context, lines, req_kind="hw")

    async def on_hw_shortcut(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        if not update.effective_chat or update.effective_chat.type != "private":
            await msg.reply_text("请在机器人私聊中使用该查询指令。")
            return
        parsed = parse_hw_shortcut_lines(msg.text, context.bot.username)
        if parsed is None:
            return
        cmd, lines = parsed
        if not lines:
            await msg.reply_text(f"用法：{cmd} 查询内容（直接转发核武器，支持多行批量）")
            return
        await _run_hw_lines(update, context, lines, req_kind=cmd.lstrip("/"))

    async def on_all(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        body = parse_all_input(msg.text, context.bot.username)
        if body is None:
            return
        if not body:
            await msg.reply_text("用法：/all 查询内容 或 /all+查询内容\n同时并发查巨人 + 核武器，支持多行批量。")
            return
        lines = list(dict.fromkeys(ln.strip() for ln in body.splitlines() if ln.strip()))
        chat_id = update.effective_chat.id
        req_label = f"/all {_short_label(lines[0])}" if len(lines) == 1 else f"/all 批量({len(lines)}条)"

        async def _run_pair(item: str, idx_prefix: str = ""):
            jr_msg = await msg.reply_text(f"⏳ {idx_prefix}[巨人] 准备查询…")
            hw_msg = await msg.reply_text(f"⏳ {idx_prefix}[核武器] 准备查询…")
            jr_ed = ProgressEditor(jr_msg)
            hw_ed = ProgressEditor(hw_msg)

            async def _do_jr():
                try:
                    res = await app.jr.query(
                        item,
                        on_progress=lambda t: jr_ed.update(f"{idx_prefix}[巨人] {t}"),
                    )
                except asyncio.CancelledError as exc:
                    await _send_partial(exc, context.bot, chat_id)
                    await _mark_cancelled(jr_ed, f"🛑 {idx_prefix}[巨人] 已手动取消。")
                    raise
                await _deliver_jr_result(chat_id, context.bot, jr_ed, res)
                return res

            async def _do_hw():
                try:
                    res = await app.hw.query(
                        item,
                        on_progress=lambda t: hw_ed.update(f"{idx_prefix}[核武器] {t}"),
                    )
                except asyncio.CancelledError:
                    await _mark_cancelled(hw_ed, f"🛑 {idx_prefix}[核武器] 已手动取消。")
                    raise
                await _deliver_hw_result(chat_id, context.bot, hw_ed, res, prefix_tag=idx_prefix.strip())
                return res

            return await asyncio.gather(_do_jr(), _do_hw())

        async with app.track_request("all", req_label):
            if len(lines) == 1:
                await _run_pair(lines[0])
                return
            summary = await msg.reply_text(f"📦 双查批量（巨人 + 核武器）：共 {len(lines)} 条，逐条双端并发执行…")
            summary_ed = ProgressEditor(summary, min_interval=1.0)
            done_cnt = 0
            try:
                for idx, item in enumerate(lines, 1):
                    if not app.accepting or app.pool.stopping:
                        break
                    await _run_pair(item, idx_prefix=f"[{idx}/{len(lines)}] ")
                    done_cnt = idx
                    await summary_ed.update(f"📦 双查批量进度：{idx}/{len(lines)} 条已完成")
            except asyncio.CancelledError:
                await _mark_cancelled(summary_ed, f"🛑 双查批量已手动取消：已完成 {done_cnt}/{len(lines)} 条")
                raise
            await summary_ed.update(f"✅ 双查批量完成：共 {done_cnt}/{len(lines)} 条。", force=True)

    async def on_release(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        targets = await app.release_requests(exclude_current=True)
        await send_long(msg, _release_summary(targets, time.monotonic()))

    async def on_jrpre(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        if app.jr.preverify_lock.locked():
            await msg.reply_text("已有巨人预验证正在进行，请稍候。")
            return
        parts = (msg.text or "").split(maxsplit=1)
        arg = parts[1].strip().casefold() if len(parts) == 2 else ""
        force = arg in {"force", "all", "强制", "-f"}

        pre_labels = {
            "passed": "✅ 自动OCR通过",
            "already_ok": "🟢 当前免验",
            "skipped": "⏭ 已跳过",
            "cooldown": "🟡 冷却中",
            "unavailable": "⚪ 不可用",
            "failed": "❌ 失败",
            "banned": "🚫 已封禁",
            "rate_limited": "🔴 限流",
        }
        async with app.track_request("jrpre", "/jrpre 巨人预验证"):
            progress = await msg.reply_text(
                f"🔐 开始预过全账号巨人验证（{'强制全跑' if force else '跳过今日已预验、已确认会员与免费号满额'}）…"
            )
            editor = ProgressEditor(progress)
            try:
                results = await app.jr.preverify_all(force=force, on_progress=editor.update)
            except asyncio.CancelledError:
                await _mark_cancelled(editor, "🛑 巨人预验证已手动取消并释放。")
                raise
            if not results:
                await editor.update("暂无已登录协议号。", force=True)
                return
            lines = ["🔐 巨人预验证汇总"]
            for phone, r in results:
                label = pre_labels.get(r.status, r.status)
                lines.append(f"• {phone}：{label}（{r.reason}）")
            ok_cnt = sum(1 for _, r in results if r.status in ("passed", "already_ok"))
            ban_cnt = sum(1 for _, r in results if r.status == "banned")
            skip_cnt = sum(1 for _, r in results if r.status in ("skipped", "cooldown"))
            fail_cnt = sum(1 for _, r in results if r.status in ("failed", "unavailable", "rate_limited"))
            lines.append(
                f"\n统计：正常/免验 {ok_cnt} ｜ 已封禁 {ban_cnt} ｜ 跳过/冷却 {skip_cnt} ｜ 失败/异常 {fail_cnt}"
            )
            await _deliver_text(update.effective_chat.id, context.bot, editor, "\n".join(lines))

    async def on_jrmem(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        parts = (msg.text or "").split()
        meta_map = await app.db.all_account_meta()
        phones = sorted(set(meta_map) | set(app.pool.accounts))

        if len(parts) >= 2 and parts[1].casefold() in {"reset", "重置", "刷新"}:
            selector = parts[2] if len(parts) >= 3 else "all"
            if selector.casefold() in {"all", "全部", "*"}:
                count = await app.db.reset_jr_membership(None)
                await msg.reply_text(
                    f"♻️ 已将 {count} 个账号的巨人会员标记重置为「未检测」。"
                    "下次 /jr 查询时会重新尝试导出并自动判定会员身份。\n"
                    "仅重置会员标记：冷却、今日免费额度、预验记录保持不变；免费号今日额度已满时，要等次日才会重新验证。"
                )
                return
            if len(selector) < 4 or not selector.isdigit():
                await msg.reply_text("用法：/jrmem reset all 或 /jrmem reset 手机号后四位以上")
                return
            matches = [p for p in phones if p == selector or p.endswith(selector)]
            if not matches:
                await msg.reply_text("未找到匹配的协议号。")
                return
            if len(matches) > 1:
                await msg.reply_text(
                    "匹配到多个协议号，请使用完整手机号或更长尾号：" + "、".join(matches)
                )
                return
            count = await app.db.reset_jr_membership(matches)
            usage_map = await app.db.all_jr_daily_usage()
            used = usage_map.get(matches[0], 0)
            extra = (
                f"\n该账号今日免费额度已用 {used}/{JR_FREE_DAILY_LIMIT}，需等次日才会重新验证。"
                if used >= JR_FREE_DAILY_LIMIT
                else ""
            )
            await msg.reply_text(
                f"♻️ 已将 {matches[0]} 的巨人会员标记重置为「未检测」"
                f"（更新 {count} 条记录）。下次 /jr 查询时会重新尝试导出并自动判定会员身份。"
                "冷却、今日免费额度、预验记录保持不变。" + extra
            )
            return

        if not phones:
            await msg.reply_text("暂无协议号。")
            return
        labels = {"unknown": "未检测", "free": "免费号", "member": "已确认会员"}
        lines = ["🧾 巨人会员标记（按查询时导出结果自动更新）"]
        for phone in phones:
            meta = meta_map.get(phone) or {}
            raw = meta.get("jr_membership", "unknown")
            label = labels.get(raw, raw)
            checked = float(meta.get("jr_membership_checked_at") or 0.0)
            when = datetime.fromtimestamp(checked, BEIJING_TZ).strftime("%m-%d %H:%M") if checked > 0 else "从未"
            lines.append(f"• {phone}：{label}（最近检测：{when}）")
        lines.append("\n重置只清除会员标记，不清冷却、今日额度、预验记录。")
        lines.append("重置：/jrmem reset all  或  /jrmem reset 手机号后四位")
        await send_long(msg, "\n".join(lines))

    async def on_jrban(update: Update, context: ContextTypes.DEFAULT_TYPE):
        msg = update.effective_message
        parts = (msg.text or "").split()
        action = parts[1].casefold() if len(parts) >= 2 else ""

        if action in {"check", "scan", "筛查", "检测"}:
            if app.jr.preverify_lock.locked():
                await msg.reply_text("已有巨人预验证/筛查正在进行，请稍候。")
                return
            pre_labels = {
                "passed": "✅ 自动OCR通过",
                "already_ok": "🟢 当前免验",
                "skipped": "⏭ 已跳过",
                "cooldown": "🟡 冷却中",
                "unavailable": "⚪ 不可用",
                "failed": "❌ 失败",
                "banned": "🚫 已封禁",
                "rate_limited": "🔴 限流",
            }
            async with app.track_request("jrban", "/jrban 筛查封禁协议号"):
                progress = await msg.reply_text(
                    "🔎 开始向巨人逐号发送探测数据，筛查封禁协议号…"
                )
                editor = ProgressEditor(progress)
                try:
                    results = await app.jr.preverify_all(force=True, on_progress=editor.update)
                except asyncio.CancelledError:
                    await _mark_cancelled(editor, "🛑 封禁筛查已手动取消并释放。")
                    raise
                if not results:
                    await editor.update("暂无已登录协议号。", force=True)
                    return

                ok_items = [(p, r) for p, r in results if r.status in ("passed", "already_ok")]
                ban_items = [(p, r) for p, r in results if r.status == "banned"]
                other_items = [
                    (p, r) for p, r in results if r.status not in ("passed", "already_ok", "banned")
                ]
                lines = ["🔎 巨人协议号封禁筛查结果"]
                lines.append(f"\n🟢 正常可用（{len(ok_items)}）")
                if ok_items:
                    for phone, r in ok_items:
                        lines.append(f"• {phone}：{pre_labels.get(r.status, r.status)}（{r.reason}）")
                else:
                    lines.append("• 无")

                lines.append(f"\n🚫 已封禁（已自动隔离，{len(ban_items)}）")
                if ban_items:
                    for phone, r in ban_items:
                        lines.append(f"• {phone}：{r.reason}")
                else:
                    lines.append("• 无")

                if other_items:
                    lines.append(f"\n⚠️ 其他状态（{len(other_items)}）")
                    for phone, r in other_items:
                        lines.append(f"• {phone}：{pre_labels.get(r.status, r.status)}（{r.reason}）")

                lines.append(
                    f"\n统计：总计 {len(results)} ｜ 正常 {len(ok_items)} ｜ 已封禁 {len(ban_items)} ｜ 其他 {len(other_items)}"
                )
                await _deliver_text(update.effective_chat.id, context.bot, editor, "\n".join(lines))
            return

        meta_map = await app.db.all_account_meta()
        phones = sorted(set(meta_map) | set(app.pool.accounts))

        if action in {"reset", "重置", "解封"}:
            selector = parts[2] if len(parts) >= 3 else "all"
            if selector.casefold() in {"all", "全部", "*"}:
                count = await app.db.reset_jr_banned(None)
                await msg.reply_text(
                    f"♻️ 已清除 {count} 个账号的巨人封禁标记。可发送 /jrban check 重新筛查。"
                )
                return
            if len(selector) < 4 or not selector.isdigit():
                await msg.reply_text("用法：/jrban reset all 或 /jrban reset 手机号后四位以上")
                return
            matches = [p for p in phones if p == selector or p.endswith(selector)]
            if not matches:
                await msg.reply_text("未找到匹配的协议号。")
                return
            if len(matches) > 1:
                await msg.reply_text(
                    "匹配到多个协议号，请使用完整手机号或更长尾号：" + "、".join(matches)
                )
                return
            count = await app.db.reset_jr_banned(matches)
            await msg.reply_text(
                f"♻️ 已清除 {matches[0]} 的巨人封禁标记（更新 {count} 条记录）。"
            )
            return

        if not phones:
            await msg.reply_text("暂无协议号。")
            return

        banned_phones = [p for p in phones if meta_map.get(p, {}).get("jr_banned")]
        normal_phones = [p for p in phones if not meta_map.get(p, {}).get("jr_banned")]
        lines = ["🚫 巨人封禁协议号清单"]
        lines.append(f"\n🚫 已封禁（{len(banned_phones)}）")
        if banned_phones:
            for phone in banned_phones:
                ts = float(meta_map.get(phone, {}).get("jr_banned_at") or 0.0)
                when = datetime.fromtimestamp(ts, BEIJING_TZ).strftime("%m-%d %H:%M") if ts > 0 else "未知"
                lines.append(f"• {phone}（检测时间：{when}）")
        else:
            lines.append("• 无")

        lines.append(f"\n🟢 正常（{len(normal_phones)}）")
        if normal_phones:
            for phone in normal_phones:
                lines.append(f"• {phone}")
        else:
            lines.append("• 无")

        lines.append("\n筛查：/jrban check（逐号发送探测数据并自动隔离封禁号）")
        lines.append("解封：/jrban reset all  或  /jrban reset 手机号后四位")
        await send_long(msg, "\n".join(lines))

    async def on_login(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_chat or update.effective_chat.type != "private":
            await update.effective_message.reply_text("登录只能在管理员私聊中进行。")
            return
        reply = await app.login.begin()
        await update.effective_message.reply_text(reply)

    async def on_cancel(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.effective_chat or update.effective_chat.type != "private":
            await update.effective_message.reply_text("请在管理员私聊中使用 /cancel。")
            return
        reply = await app.login.cancel()
        await update.effective_message.reply_text(reply)

    async def on_login_input(update: Update, context: ContextTypes.DEFAULT_TYPE):
        if not update.message or not update.effective_chat or update.effective_chat.type != "private":
            return
        if not app.login.is_active:
            return
        raw = update.message.text or ""
        try:
            deleted = await update.message.delete()
        except TelegramError:
            deleted = False
        if not deleted:
            log.warning("登录消息未能删除，已取消登录")
            await app.login.cancel()
            await context.bot.send_message(
                chat_id=update.effective_chat.id,
                text="⚠️ 无法删除登录消息，已取消登录。请立即手动删除上一条消息，再用 /login 重试。",
            )
            return
        reply = await app.login.submit(raw)
        if reply:
            await context.bot.send_message(chat_id=update.effective_chat.id, text=reply)

    async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
        log.error("处理 Telegram 更新异常", exc_info=context.error)

    application.add_handler(MessageHandler(filters.ALL, admin_only), group=-1)
    application.add_handler(CommandHandler(["start", "help"], on_start_help))
    application.add_handler(CommandHandler("status", on_status, block=False))
    application.add_handler(CommandHandler(["release", "stop"], on_release, block=False))
    application.add_handler(CommandHandler("qd", on_checkin, block=False))
    application.add_handler(CommandHandler("jf", on_balance, block=False))
    application.add_handler(CommandHandler("hw", on_hw, block=False))
    application.add_handler(CommandHandler(list(HW_SHORTCUT_CMDS), on_hw_shortcut, block=False))
    application.add_handler(CommandHandler("jrpre", on_jrpre, block=False))
    application.add_handler(CommandHandler("jrmem", on_jrmem, block=False))
    application.add_handler(CommandHandler("jrban", on_jrban, block=False))
    application.add_handler(CommandHandler("login", on_login))
    application.add_handler(CommandHandler("cancel", on_cancel))
    # block=False 确保 /jr 与 /all 查询不会阻塞其它命令
    application.add_handler(MessageHandler(filters.TEXT & filters.Regex(ALL_ROUTE_RE), on_all, block=False))
    application.add_handler(MessageHandler(filters.TEXT & filters.Regex(JR_ROUTE_RE), on_jr, block=False))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_login_input))
    application.add_error_handler(on_error)
