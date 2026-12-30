from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from telegram.ext import ApplicationHandlerStop

from bot.handlers import register_handlers


@pytest.mark.asyncio
@pytest.mark.parametrize("chat_type", ["group", "supergroup", "channel", None, "private"])
async def test_admin_private_only(chat_type):
    router = MagicMock()
    admin = SimpleNamespace(id=42)
    register_handlers(router, SimpleNamespace(cfg=SimpleNamespace(admin_id=42), accepting=True))
    first = router.add_handler.call_args_list[0]
    assert first.kwargs["group"] == -1
    guard = first.args[0].callback
    update = SimpleNamespace(
        effective_user=admin, edited_message=None,
        effective_chat=SimpleNamespace(type=chat_type) if chat_type else None,
        effective_message=SimpleNamespace(reply_text=AsyncMock()),
    )
    if chat_type == "private":
        await guard(update, None)
    else:
        with pytest.raises(ApplicationHandlerStop):
            await guard(update, None)
    update.effective_message.reply_text.assert_not_awaited()
