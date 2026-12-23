"""Owner panel keyboards. Callbacks: own:<area>:<action>[:arg]."""
from services import ui
from services.ui import b

BACK = b("⬅️ Back", "own:home", emoji="back")


def back(page: str = "home"):
    """Back button that returns to a given owner-panel page."""
    return b("⬅️ Back", f"own:{page}", emoji="back")


BACK_HELPERS = back("helpers")
BACK_COOKIES = back("cookies")


def home(logger_on: bool, vplay_on: bool = True, saavn_first: bool = False, maintenance: bool = False,
         vault_on: bool = False):
    return [
        [b("📊 Stats", "own:stats", style="primary"), b("🎧 Active VCs", "own:av", style="primary")],
        [b("🔑 API Keys", "own:keys", style="success"), b("🧦 Proxies", "own:proxies", style="success")],
        [b("🍪 Cookies", "own:cookies", style="success"), b("✨ Premium Emoji", "own:emoji", style="primary")],
        [b("💎 Premium Users", "own:premium", style="primary"), b("📣 Broadcast", "own:bc", style="primary")],
        [b(f"📝 Logger: {'ON' if logger_on else 'OFF'}", "own:logger", style="success" if logger_on else "danger"),
         b("🧹 Clear cache", "own:clear")],
        [b("🤖 Helpers", "own:helpers", style="success"), b("💾 Backup", "own:backup", style="success")],
        [b("🌐 YT API", "own:ya", style="primary"),
         b(f"🎵 Song vault: {'ON' if vault_on else 'OFF'}", "own:vault", style="success" if vault_on else "danger")],
        [b(f"🎬 Video play (/vplay): {'ON' if vplay_on else 'OFF'}", "own:vplay",
           style="success" if vplay_on else "danger")],
        [b(f"🎼 JioSaavn first: {'ON' if saavn_first else 'OFF'}", "own:saavn",
           style="success" if saavn_first else "danger")],
        [b("🎼 JioSaavn proxy", "own:sp", style="primary"), b("🔎 Run diagnostics", "own:diag", style="primary")],
        [b("🔗 Group links", "own:links", style="primary")],
        [b(f"🛠 Maintenance mode: {'ON' if maintenance else 'OFF'}", "own:maint", style="danger" if maintenance else "success")],
        [b("❌ Close", "close", style="danger", emoji="close")],
    ]


def keys_menu(keys, mode: str = "backup"):
    label = {"backup": "🔑 Keys used: only as BACKUP (saves quota) ✅", "first": "🔑 Keys used: FIRST (uses quota fast)",
             "off": "🔑 Keys used: OFF"}.get(mode, mode)
    rows = [[b("➕ Add key", "own:k:add", style="success")],
            [b(label, "own:k:mode", style="success" if mode == "backup" else "primary")]]
    for kid, key, *_ in keys:
        rows.append([b(f"🗑 Remove #{kid} …{key[-4:]}", f"own:k:rm:{kid}", style="danger")])
    if keys:
        rows.append([b("🗑 Remove all", "own:k:all", style="danger")])
    rows.append([BACK])
    return rows


def proxies_menu(proxies):
    """Check all on top; one remove button per WORKING proxy; Add proxy right above Back."""
    rows = [[b("🔎 Check all", "own:p:check", style="primary")]]
    for row in proxies:
        if row[2] == 0:  # only proxies whose last check passed
            rows.append([b(f"🗑 Remove #{row[0]}", f"own:p:rm:{row[0]}", style="danger")])
    if proxies:
        rows.append([b("🗑 Remove all", "own:p:all", style="danger")])
    rows.append([b("➕ Add proxy", "own:p:add", style="success")])
    rows.append([BACK])
    return rows


def cookies_menu(saved, backup_mode: bool = False):
    rows = [
        [b("▶️ YouTube", "own:c:set:youtube", style="success"), b("🎵 Spotify", "own:c:set:spotify", style="success")],
        [b("🍎 Apple Music", "own:c:set:apple", style="success"), b("🌐 Other site", "own:c:other", style="primary")],
    ]
    tests = []
    yts = [sv for sv, *_ in saved if sv == "youtube" or sv.startswith("youtube:")]
    if yts:
        rows.insert(1, [b(f"➕ Add another YouTube ({len(yts)} saved)", "own:c:set:ytnew", style="success")])
        tests.append(b("🔍 Test YouTube", "own:c:test", style="primary"))
    if any(sv == "spotify" for sv, *_ in saved):
        tests.append(b("🔍 Test Spotify", "own:c:test:spotify", style="primary"))
    if tests:
        rows.append(tests)
    for service, *_ in saved:
        label = "youtube #1" if service == "youtube" else ("youtube #" + service.split(":")[1] if service.startswith("youtube:") else service)
        rows.append([b(f"🗑 Remove {label}"[:40], f"own:c:rm:{service}"[:64], style="danger")])
    if saved:
        rows.append([b("🗑 Remove all", "own:c:all", style="danger")])
    if yts:
        rows.append([b(f"🍪 Cookies as backup: {'ON' if backup_mode else 'OFF'}", "own:c:mode", style="success" if backup_mode else "primary")])
    rows.append([BACK])
    return rows


def emoji_menu(ids: dict):
    rows, row = [], []
    for name in ui.EMOJI_NAMES:
        row.append(b(("✅ " if name in ids else "") + name, f"own:e:set:{name}", style="success" if name in ids else None))
        if len(row) == 3:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    if ids:
        rows.append([b("🗑 Clear all", "own:e:all", style="danger")])
    rows.append([BACK])
    return rows


def premium_menu():
    return [[b("➕ Grant premium", "own:pr:grant", style="success"), b("➖ Revoke", "own:pr:revoke", style="danger")], [BACK]]


def cancel_menu(page: str = ""):
    """Cancel returns to the page the prompt came from (home when not given)."""
    return [[b("✖️ Cancel", f"own:cancel:{page}" if page else "own:cancel", style="danger")]]


def broadcast_menu(users: int, groups: int):
    """Sub-menu: pick who the broadcast is for, then send the message."""
    return [[b(f"👤 DM broadcast ({users})", "own:bc:pick:dm", style="primary")],
            [b(f"👥 Group broadcast ({groups})", "own:bc:pick:groups", style="primary")],
            [b(f"📣 Both ({users + groups})", "own:bc:pick:both", style="success")],
            [BACK]]


def confirm_broadcast(target: str, users: int, groups: int):
    label = {"dm": f"👤 Send to {users} DMs", "groups": f"👥 Send to {groups} groups",
             "both": f"📣 Send to {users} DMs + {groups} groups"}[target]
    return [[b(label, f"own:bc:go:{target}", style="success")],
            [b("✖️ Cancel", "own:cancel:bc", style="danger")]]



def helpers_menu(helpers, can_add: bool, use_proxy: bool = False):
    rows = []
    if can_add:
        rows.append([b("📱 Add by phone number", "own:h:phone", style="success"),
                     b("🔑 Add session string", "own:h:add", style="primary")])
    rows.append([b("🔎 Check helpers", "own:h:check", style="success"),
                 b("🔌 Fix connections", "own:h:fix", style="primary")])
    rows.append([b("🧦 Helper proxies: ON ✅ (tap to turn off)" if use_proxy else "🧦 Helper proxies: OFF (tap to turn on)",
                   "own:h:px", style="primary")])
    rows.append([b("🎨 Set names/bio/photo (slow & careful)", "own:h:brand", style="primary")])
    prof = [b(f"👤 #{h.index} profile", url=f"tg://user?id={h.id}") for h in helpers if getattr(h, "id", 0)]
    for i in range(0, len(prof), 2):
        rows.append(prof[i:i + 2])
    for h in helpers:
        if h.source == "db":
            rows.append([b(f"🗑 Remove #{h.index}", f"own:h:rm:{h.index}", style="danger"),
                         b(f"⛔ Force remove #{h.index}", f"own:h:rmf:{h.index}", style="danger")])
    rows.append([BACK])
    return rows


def backup_menu(enabled: bool):
    rows = [[b("💾 Back up now", "own:bk:now", style="success")]] if enabled else []
    rows.append([BACK])
    return rows


def ytapi_menu(configured: bool):
    rows = [[b("🔗 Set URL", "own:ya:url", style="success"), b("🔑 Set key", "own:ya:key", style="success")]]
    if configured:
        rows.append([b("🔍 Test", "own:ya:test", style="primary"), b("🗑 Remove", "own:ya:rm", style="danger")])
        rows.append([b("🍪 API cookies", "own:ya:ck", style="primary"), b("🔐 Admin token", "own:ya:adm", style="primary")])
        rows.append([b("🗑 Remove API cookies", "own:ya:ckrm", style="danger")])
    rows.append([BACK])
    return rows


def saavn_proxy_menu(has: bool):
    row = [b("🔁 Change proxy" if has else "➕ Set proxy", "own:sp:set", style="success")]
    if has:
        row.append(b("🗑 Remove", "own:sp:rm", style="danger"))
    return [row, [BACK]]
