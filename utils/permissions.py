from pyrogram.enums import ChatMemberStatus, ChatType

import config
from database import auth as auth_db


def is_owner(user_id: int) -> bool:
    return user_id == config.OWNER_ID


# Telegram's stand-in accounts for messages sent "as the group" / as a channel
ANON_BOT_IDS = {1087968824, 136817688}


def is_anonymous_admin(message) -> bool:
    """An admin posting anonymously: the message is sent as the group itself (sender_chat == this chat), and
    Telegram often also fills from_user with the GroupAnonymousBot stand-in account."""
    chat = getattr(message, "sender_chat", None)
    if chat is not None and message.chat and chat.id == message.chat.id:
        return True
    user = getattr(message, "from_user", None)
    return bool(user and user.id == 1087968824)


def sender_id(message) -> int | None:
    return message.from_user.id if message.from_user else None


_admin_cache: dict[tuple[int, int], tuple[float, bool]] = {}
ADMIN_TTL, NOT_ADMIN_TTL = 90.0, 20.0  # a button press must not wait for a Telegram round trip every time


async def is_admin(client, chat_id: int, user_id: int) -> bool:
    if is_owner(user_id):
        return True
    import time as _t

    hit = _admin_cache.get((chat_id, user_id))
    if hit and _t.monotonic() < hit[0]:
        return hit[1]
    try:
        member = await client.get_chat_member(chat_id, user_id)
    except Exception:
        return False
    ok = member.status in (ChatMemberStatus.ADMINISTRATOR, ChatMemberStatus.OWNER)
    if len(_admin_cache) > 5000:
        _admin_cache.clear()
    _admin_cache[(chat_id, user_id)] = (_t.monotonic() + (ADMIN_TTL if ok else NOT_ADMIN_TTL), ok)
    return ok


async def is_privileged(client, chat_id: int, user_id: int) -> bool:
    """Admin, bot owner, or someone authorized with /auth."""
    return await is_admin(client, chat_id, user_id) or await auth_db.is_authorized(chat_id, user_id)


async def message_is_admin(client, message) -> bool:
    """Like is_admin for a message; anonymous group admins (sent as the group) count as admins."""
    if message.chat.type == ChatType.PRIVATE:
        return False
    if is_anonymous_admin(message):
        return True
    if message.from_user is None:
        return False
    return await is_admin(client, message.chat.id, message.from_user.id)


async def message_is_privileged(client, message) -> bool:
    if message.from_user is None or is_anonymous_admin(message):
        return await message_is_admin(client, message)
    return await is_privileged(client, message.chat.id, message.from_user.id)


async def can_play(client, message, settings: dict) -> bool:
    mode = settings["play_mode"]
    if mode in ("everyone", "approval"):  # approval: anyone may ask, an admin decides (see handlers.features)
        return True
    if mode == "admins":
        return await message_is_admin(client, message)
    return await message_is_privileged(client, message)


async def can_control(client, message, settings: dict) -> bool:
    """Playback controls: open to everyone unless administrator mode is on."""
    if message.chat.type == ChatType.PRIVATE:
        return False
    if not settings["admin_only"]:
        return True
    return await message_is_privileged(client, message)


async def can_play_uid(client, chat_id: int, user_id: int, settings: dict) -> bool:
    mode = settings["play_mode"]
    if mode == "everyone":
        return True
    if mode == "approval":  # search-result buttons would skip the approval, so they are for admins here
        return await is_privileged(client, chat_id, user_id)
    if mode == "admins":
        return await is_admin(client, chat_id, user_id)
    return await is_privileged(client, chat_id, user_id)


async def can_control_uid(client, chat_id: int, user_id: int, settings: dict) -> bool:
    return (not settings["admin_only"]) or await is_privileged(client, chat_id, user_id)
