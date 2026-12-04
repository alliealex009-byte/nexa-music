"""Group links for the owner: a link per group (public @username, the group's own link, or a new extra invite link).

Never uses exportChatInviteLink: that REPLACES the group's main link and would break links people already have.
Links are remembered in the kv table, so each group is asked once.
"""
import asyncio
import logging

from database import credentials as cred
from database import connect

log = logging.getLogger("grouplinks")

GONE = ("ChannelPrivate", "ChannelInvalid", "ChatInvalid", "PeerIdInvalid", "ChatForbidden", "UserBannedInChannel")


async def _stored(chat_id: int) -> str | None:
    return await cred.get_kv(f"link:{chat_id}")


async def link_for(client, chat_id: int, create: bool = True) -> tuple[str | None, str]:
    """(link, note). note says why there is no link ('' when there is one)."""
    hit = await _stored(chat_id)
    if hit:
        return hit, ""
    try:
        chat = await client.get_chat(chat_id)
    except Exception as e:
        name = type(e).__name__
        if name == "FloodWait":
            raise
        if any(g in name for g in GONE):
            return None, "bot is no longer in this group"
        return None, f"cannot read the group ({name})"
    link = f"https://t.me/{chat.username}" if getattr(chat, "username", None) else getattr(chat, "invite_link", None)
    if not link and create:
        try:
            made = await client.create_chat_invite_link(chat_id, name="RIA Music (owner)")
            link = made.invite_link
        except Exception as e:
            if type(e).__name__ == "FloodWait":
                raise
            return None, "bot is not an admin with the 'invite users' right"
    if not link:
        return None, "no link available"
    await cred.set_kv(f"link:{chat_id}", link)
    return link, ""


async def log_text(client, chat_id: int) -> str:
    """' · 🔗 link' for the 'added to a group' log line, only the first time a link is known."""
    if await cred.get_kv(f"linklogged:{chat_id}"):
        return ""
    try:
        link, _ = await link_for(client, chat_id, create=True)
    except Exception:
        return ""
    if not link:
        return ""
    await cred.set_kv(f"linklogged:{chat_id}", "1")
    return f"\n🔗 {link}"


async def all_groups() -> list[tuple[int, str]]:
    async with connect() as db:
        cur = await db.execute("SELECT chat_id, COALESCE(title, '') FROM groups WHERE chat_id < 0 ORDER BY title COLLATE NOCASE")
        return [(r[0], r[1]) for r in await cur.fetchall()]


async def collect(client, pause: float = 0.35) -> str:
    """The text of the owner's links file."""
    groups = await all_groups()
    lines, ok, missing = [], 0, 0
    for n, (chat_id, title) in enumerate(groups, 1):
        try:
            link, note = await link_for(client, chat_id)
        except Exception as e:  # FloodWait: wait, try once more
            await asyncio.sleep(min(getattr(e, "value", 5) or 5, 30))
            try:
                link, note = await link_for(client, chat_id)
            except Exception:
                link, note = None, "Telegram is limiting requests, run it again later"
        ok += bool(link)
        missing += not link
        lines.append(f"{n}. {title or '(no name)'}\n   ID: {chat_id}\n   " + (f"Link: {link}" if link else f"Link: - ({note})"))
        await asyncio.sleep(pause)
    head = f"RIA Music - group links\n{len(groups)} groups  |  {ok} with a link  |  {missing} without\n" + "=" * 40
    return head + "\n\n" + "\n\n".join(lines) + "\n"
