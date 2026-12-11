"""
Telegram storage-channel manager bot.

Send (or forward) any file, photo, video, audio, voice note or text to the bot
in a private chat. It copies the message into your private storage channel and
records it in a local SQLite index so you can list, search, tag, fetch and
delete items later.

Commands:
  /list [page]          Browse stored items (newest first)
  /search <words>       Search names, notes and tags
  /get <id>             Send an item back to you
  /tag <id> <tags...>   Replace the tags on an item
  /setid <id> <name>    Give an item a custom id ("-" clears it)
  /delete <id>          Delete from the channel and the index
  /stats                Totals by type
  /help                 Show this help

Tip: hashtags in a caption (e.g. "invoice march #tax #2026") become tags.

Setup: see README section in the chat reply / .env.example.
"""

import html
import logging
import os
import re
import sqlite3
from contextlib import closing
from functools import wraps

from telegram import Update
from telegram.constants import ParseMode
from telegram.error import TelegramError
from telegram.ext import (
    Application,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO
)
log = logging.getLogger("storage-bot")

# --------------------------------------------------------------------------
# Config (environment variables)
# --------------------------------------------------------------------------
BOT_TOKEN = os.environ["BOT_TOKEN"]
CHANNEL_ID = int(os.environ["CHANNEL_ID"])  # e.g. -1001234567890
OWNER_IDS = {int(x) for x in os.environ["OWNER_IDS"].split(",") if x.strip()}
DB_PATH = os.environ.get("DB_PATH", "storage.db")
PAGE_SIZE = 10

# --------------------------------------------------------------------------
# Database
# --------------------------------------------------------------------------
def db():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with closing(db()) as conn, conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS items (
                id             INTEGER PRIMARY KEY,
                channel_msg_id INTEGER NOT NULL,
                kind           TEXT NOT NULL,
                name           TEXT NOT NULL,
                note           TEXT NOT NULL DEFAULT '',
                tags           TEXT NOT NULL DEFAULT '',
                size           INTEGER NOT NULL DEFAULT 0,
                created        TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Custom ids (aliases). Added via migration so existing databases keep working.
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(items)")]
        if "alias" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN alias TEXT")
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_items_alias "
            "ON items(alias COLLATE NOCASE) WHERE alias IS NOT NULL"
        )


def next_free_id(conn: sqlite3.Connection) -> int:
    """Return the lowest positive integer id not currently in use."""
    if not conn.execute("SELECT 1 FROM items WHERE id = 1").fetchone():
        return 1
    row = conn.execute(
        """
        SELECT MIN(t1.id + 1)
        FROM items t1
        LEFT JOIN items t2 ON t1.id + 1 = t2.id
        WHERE t2.id IS NULL
        """
    ).fetchone()
    return row[0]


# --------------------------------------------------------------------------
# Helpers
# --------------------------------------------------------------------------
def owner_only(func):
    @wraps(func)
    async def wrapper(update: Update, context: ContextTypes.DEFAULT_TYPE):
        user = update.effective_user
        if not user or user.id not in OWNER_IDS:
            return  # silently ignore strangers
        return await func(update, context)

    return wrapper


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024


def describe(msg):
    """Return (kind, name, size) for an incoming message."""
    if msg.document:
        d = msg.document
        return "document", d.file_name or "document", d.file_size or 0
    if msg.photo:
        return "photo", "photo", msg.photo[-1].file_size or 0
    if msg.video:
        v = msg.video
        return "video", v.file_name or "video", v.file_size or 0
    if msg.audio:
        a = msg.audio
        return "audio", a.file_name or a.title or "audio", a.file_size or 0
    if msg.voice:
        return "voice", "voice note", msg.voice.file_size or 0
    if msg.animation:
        return "animation", msg.animation.file_name or "animation", msg.animation.file_size or 0
    if msg.video_note:
        return "video_note", "video note", msg.video_note.file_size or 0
    text = (msg.text or "").strip()
    return "text", (text[:40] + ("…" if len(text) > 40 else "")) or "text", len(text)


def extract_tags(text: str) -> str:
    return " ".join(sorted({t.lower() for t in re.findall(r"#(\w+)", text or "")}))


def fmt_row(r) -> str:
    tags = f"  🏷 {html.escape(r['tags'])}" if r["tags"] else ""
    alias = f" (<code>{html.escape(r['alias'])}</code>)" if r["alias"] else ""
    return (
        f"<b>#{r['id']}</b>{alias} · {r['kind']} · {html.escape(r['name'])} "
        f"({human_size(r['size'])}){tags}"
    )


async def reply(update: Update, text: str):
    await update.effective_message.reply_text(
        text, parse_mode=ParseMode.HTML, disable_web_page_preview=True
    )


# Custom ids can start with a letter or digit, but cannot be purely numeric
# so they never clash with numeric row ids.
ALIAS_RE = re.compile(r"^(?!\d+$)[A-Za-z0-9][A-Za-z0-9_-]{0,31}$")


def find_item(ref: str):
    """Look an item up by numeric id or by custom id (case-insensitive)."""
    ref = ref.lstrip("#")
    with closing(db()) as conn:
        if ref.isdigit():
            return conn.execute("SELECT * FROM items WHERE id = ?", (int(ref),)).fetchone()
        return conn.execute(
            "SELECT * FROM items WHERE alias = ? COLLATE NOCASE", (ref,)
        ).fetchone()


def find_related(query: str, exclude_id: int | None = None, limit: int = 10):
    """Find items whose custom id, name, note, or tags contain the keyword."""
    q = f"%{query.lower()}%"
    sql = (
        "SELECT * FROM items "
        "WHERE (LOWER(COALESCE(alias, '')) LIKE ? "
        "   OR LOWER(name) LIKE ? "
        "   OR LOWER(note) LIKE ? "
        "   OR LOWER(tags) LIKE ?) "
    )
    params: list[object] = [q, q, q, q]
    if exclude_id is not None:
        sql += "AND id != ? "
        params.append(exclude_id)
    sql += "ORDER BY created DESC, id DESC LIMIT ?"
    params.append(limit)
    with closing(db()) as conn:
        return conn.execute(sql, params).fetchall()


# --------------------------------------------------------------------------
# Command handlers
# --------------------------------------------------------------------------
HELP = (
    "<b>Storage bot</b>\n"
    "Send me any file, photo, video, audio or text and I'll store it in your "
    "private channel.\n\n"
    "/list [page] – browse items\n"
    "/search &lt;words&gt; – search names, notes, tags\n"
    "/get &lt;id or custom id&gt; – send an item back\n"
    "/tag &lt;id&gt; &lt;tags…&gt; – replace tags\n"
    "/setid &lt;id&gt; &lt;name&gt; – give an item a custom id (<code>-</code> clears it)\n"
    "/delete &lt;id&gt; – remove from channel and index\n"
    "/stats – totals by type\n\n"
    "Hashtags in a caption become tags. Add <code>id:myname</code> to a caption "
    "to set a custom id when saving.\n"
    "Anywhere an id is accepted, a custom id works too."
)


@owner_only
async def cmd_start(update: Update, context: ContextTypes.DEFAULT_TYPE):
    await reply(update, HELP)


@owner_only
async def cmd_list(update: Update, context: ContextTypes.DEFAULT_TYPE):
    page = 1
    if context.args and context.args[0].isdigit():
        page = max(1, int(context.args[0]))
    with closing(db()) as conn:
        total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        rows = conn.execute(
            "SELECT * FROM items ORDER BY created DESC, id DESC LIMIT ? OFFSET ?",
            (PAGE_SIZE, (page - 1) * PAGE_SIZE),
        ).fetchall()
    if not rows:
        await reply(update, "Nothing here yet." if total == 0 else "No such page.")
        return
    pages = (total + PAGE_SIZE - 1) // PAGE_SIZE
    body = "\n".join(fmt_row(r) for r in rows)
    await reply(update, f"{body}\n\nPage {page}/{pages} · {total} items")


@owner_only
async def cmd_search(update: Update, context: ContextTypes.DEFAULT_TYPE):
    words = [w.lower() for w in context.args]
    if not words:
        await reply(update, "Usage: /search &lt;words&gt;")
        return
    clause = " AND ".join(
        ["(LOWER(name) LIKE ? OR LOWER(note) LIKE ? OR LOWER(tags) LIKE ? "
         "OR LOWER(COALESCE(alias, '')) LIKE ?)"] * len(words)
    )
    params = [f"%{w}%" for w in words for _ in range(4)]
    with closing(db()) as conn:
        rows = conn.execute(
            f"SELECT * FROM items WHERE {clause} ORDER BY created DESC, id DESC LIMIT 30", params
        ).fetchall()
    if not rows:
        await reply(update, "No matches.")
        return
    await reply(update, "\n".join(fmt_row(r) for r in rows))


@owner_only
async def cmd_get(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await reply(update, "Usage: /get &lt;id or custom id&gt;")
        return
    query = " ".join(context.args).strip()
    row = find_item(context.args[0]) if len(context.args) == 1 else None
    is_numeric = query.lstrip("#").isdigit()

    if row:
        try:
            await context.bot.copy_message(
                chat_id=update.effective_chat.id,
                from_chat_id=CHANNEL_ID,
                message_id=row["channel_msg_id"],
            )
        except TelegramError as e:
            await reply(update, f"Couldn't fetch it: {html.escape(str(e))}\n"
                                "It may have been deleted from the channel manually.")
        if not is_numeric:
            related = find_related(query, exclude_id=row["id"])
            if related:
                body = "\n".join(fmt_row(r) for r in related)
                await reply(update, f"<b>Related items:</b>\n{body}")
        return

    if not is_numeric:
        related = find_related(query)
        if related:
            body = "\n".join(fmt_row(r) for r in related)
            await reply(
                update,
                f"No exact match for <code>{html.escape(query)}</code>. "
                f"<b>Related items:</b>\n{body}",
            )
            return

    await reply(update, "No item with that id.")


@owner_only
async def cmd_tag(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await reply(update, "Usage: /tag &lt;id or custom id&gt; &lt;tag1 tag2 …&gt;")
        return
    row = find_item(context.args[0])
    if not row:
        await reply(update, "No item with that id.")
        return
    tags = " ".join(sorted({t.lstrip("#").lower() for t in context.args[1:] if t.strip("#")}))
    with closing(db()) as conn, conn:
        conn.execute("UPDATE items SET tags = ? WHERE id = ?", (tags, row["id"]))
    await reply(update, f"#{row['id']} tags: {html.escape(tags) or '(none)'}")


@owner_only
async def cmd_setid(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if len(context.args) < 2:
        await reply(
            update,
            "Usage: /setid &lt;id or custom id&gt; &lt;new custom id&gt;\n"
            "Use <code>-</code> as the new id to clear it.",
        )
        return
    row = find_item(context.args[0])
    if not row:
        await reply(update, "No item with that id.")
        return
    new = context.args[1]
    if new == "-":
        value = None
    elif ALIAS_RE.match(new):
        value = new
    else:
        await reply(
            update,
            "Custom ids must start with a letter or digit (cannot be only digits) and use "
            "only letters, digits, <code>-</code> or <code>_</code> (max 32 characters).",
        )
        return
    try:
        with closing(db()) as conn, conn:
            conn.execute("UPDATE items SET alias = ? WHERE id = ?", (value, row["id"]))
    except sqlite3.IntegrityError:
        await reply(update, "That custom id is already taken.")
        return
    if value:
        await reply(update, f"#{row['id']} is now <code>{html.escape(value)}</code>")
    else:
        await reply(update, f"Cleared the custom id on #{row['id']}.")


@owner_only
async def cmd_delete(update: Update, context: ContextTypes.DEFAULT_TYPE):
    if not context.args:
        await reply(update, "Usage: /delete &lt;id or custom id&gt;")
        return
    row = find_item(context.args[0])
    if not row:
        await reply(update, "No item with that id.")
        return
    item_id = row["id"]
    note = ""
    try:
        await context.bot.delete_message(CHANNEL_ID, row["channel_msg_id"])
    except TelegramError as e:
        note = f"\n(Channel message couldn't be deleted: {html.escape(str(e))})"
    with closing(db()) as conn, conn:
        conn.execute("DELETE FROM items WHERE id = ?", (item_id,))
    await reply(update, f"Deleted #{item_id}.{note}")


@owner_only
async def cmd_stats(update: Update, context: ContextTypes.DEFAULT_TYPE):
    with closing(db()) as conn:
        rows = conn.execute(
            "SELECT kind, COUNT(*) c, SUM(size) s FROM items GROUP BY kind ORDER BY c DESC"
        ).fetchall()
    if not rows:
        await reply(update, "Nothing stored yet.")
        return
    lines = [f"{r['kind']}: {r['c']} ({human_size(r['s'] or 0)})" for r in rows]
    total = sum(r["c"] for r in rows)
    total_size = sum(r["s"] or 0 for r in rows)
    await reply(update, "\n".join(lines) + f"\n\n<b>Total:</b> {total} items, {human_size(total_size)}")


# --------------------------------------------------------------------------
# Incoming content -> store in channel
# --------------------------------------------------------------------------
@owner_only
async def store(update: Update, context: ContextTypes.DEFAULT_TYPE):
    msg = update.effective_message
    kind, name, size = describe(msg)
    note = msg.caption or (msg.text if kind == "text" else "") or ""
    tags = extract_tags(note)
    # Optional custom id: put "id:myname" anywhere in the caption (or text).
    m = re.search(r"(?:^|\s)id:((?!\d+(?:\s|$))[A-Za-z0-9][A-Za-z0-9_-]{0,31})(?=\s|$)", note)
    alias = m.group(1) if m else None
    try:
        # copy_message keeps the original content without a "forwarded from"
        # header and has no file-size download limit.
        copied = await context.bot.copy_message(
            chat_id=CHANNEL_ID,
            from_chat_id=msg.chat_id,
            message_id=msg.message_id,
        )
    except TelegramError as e:
        await reply(update, f"Couldn't store it: {html.escape(str(e))}\n"
                            "Check the bot is an admin of the channel with permission to post.")
        return
    with closing(db()) as conn, conn:
        item_id = next_free_id(conn)
        sql = (
            "INSERT INTO items (id, channel_msg_id, kind, name, note, tags, size, alias) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)"
        )
        taken = False
        try:
            conn.execute(sql, (item_id, copied.message_id, kind, name, note, tags, size, alias))
        except sqlite3.IntegrityError:  # custom id already in use
            taken = True
            conn.execute(sql, (item_id, copied.message_id, kind, name, note, tags, size, None))
    label = f"<b>#{item_id}</b>"
    if alias and not taken:
        label += f" (<code>{html.escape(alias)}</code>)"
    extra = f" · 🏷 {html.escape(tags)}" if tags else ""
    warn = (
        f"\n⚠️ Custom id <code>{html.escape(alias)}</code> is already taken, so it wasn't set."
        if taken
        else ""
    )
    await reply(update, f"Saved as {label}{extra}{warn}")


async def on_error(update: object, context: ContextTypes.DEFAULT_TYPE):
    log.error("Unhandled error", exc_info=context.error)


def main():
    init_db()
    app = Application.builder().token(BOT_TOKEN).build()

    app.add_handler(CommandHandler(["start", "help"], cmd_start))
    app.add_handler(CommandHandler("list", cmd_list))
    app.add_handler(CommandHandler("search", cmd_search))
    app.add_handler(CommandHandler("get", cmd_get))
    app.add_handler(CommandHandler("tag", cmd_tag))
    app.add_handler(CommandHandler("setid", cmd_setid))
    app.add_handler(CommandHandler("delete", cmd_delete))
    app.add_handler(CommandHandler("stats", cmd_stats))

    content = (
        filters.Document.ALL
        | filters.PHOTO
        | filters.VIDEO
        | filters.AUDIO
        | filters.VOICE
        | filters.ANIMATION
        | filters.VIDEO_NOTE
        | filters.TEXT
    )
    app.add_handler(
        MessageHandler(content & ~filters.COMMAND & filters.ChatType.PRIVATE, store)
    )
    app.add_error_handler(on_error)

    log.info("Bot started")
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
