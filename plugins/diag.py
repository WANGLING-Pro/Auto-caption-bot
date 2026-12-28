"""
plugins/diag.py
----------------
Admin-only /diag command: reports what is actually running on Render, so
library/version problems stop being guesses.

Shows: Python version, installed Pyrogram version, whether the library's own
HTML parser understands <blockquote> / <blockquote expandable>, what the
entity fallback can express, your own pending-state, and (new) the live
state of the caption edit queue -- how many posts are waiting, how many were
edited / retried / failed, and the current pause between edits per channel.
After sending a big batch, run /diag: "failed" should stay 0 and "backlog"
should fall back to nothing.
"""

import asyncio
import platform
import sys

import pyrogram
from pyrogram import Client, filters
from pyrogram.enums import ParseMode
from pyrogram.types import Message

from utils.edit_queue import edit_queue
from utils.filters import admin_only
from utils.formatting import detect_capabilities, capability_warning
from utils.html_entities import entity_capabilities
from utils.state import get_pending
from utils.logger import LOGGER


@Client.on_message(filters.command("diag") & filters.private & admin_only, group=-1)
async def diag_handler(client: Client, message: Message):
    LOGGER.info(f"[diag] requested by {message.from_user.id}")
    state = await detect_capabilities(client)
    caps = entity_capabilities()
    pending = get_pending(message.from_user.id)
    snap = edit_queue.snapshot()
    st = snap["stats"]

    loop_name = type(asyncio.get_running_loop()).__module__

    lines = [
        "🩺 <b>Diagnostics</b>",
        f"Python: <code>{sys.version.split()[0]}</code> ({platform.system()})",
        f"Pyrogram: <code>{getattr(pyrogram, '__version__', '?')}</code>",
        f"Event loop: <code>{loop_name}</code>",
        "",
        "<b>Native HTML parser</b>",
        f"blockquote: <code>{state['native_blockquote']}</code>",
        f"blockquote expandable: <code>{state['native_expandable']}</code>",
        f"probe error: <code>{state['error']}</code>",
        "",
        "<b>Entity fallback can express</b>",
        f"blockquote: <code>{caps['blockquote']}</code>",
        f"expandable: <code>{caps['expandable_via_entities']}</code> "
        f"(kwarg: <code>{caps['expandable_kwarg']}</code>)",
        "",
        "<b>Caption edit queue</b>",
        f"queued: <code>{st['queued']}</code>  edited: <code>{st['edited']}</code>  "
        f"unchanged: <code>{st['unchanged']}</code>  failed: <code>{st['failed']}</code>",
        f"retries: <code>{st['retries']}</code>  floodwaits: <code>{st['floodwaits']}</code>  "
        f"duplicates: <code>{st['duplicates']}</code>  max backlog: <code>{st['max_backlog']}</code>",
        f"waiting now: <code>{snap['backlog'] or 'nothing'}</code>",
        f"pause between edits (base {snap['base_interval']}s): <code>{snap['interval'] or 'default'}</code>",
        f"last batch: <code>{snap['last_summary']}</code>",
        "",
        f"Your pending state: <code>{pending}</code>",
    ]
    warning = capability_warning()
    if warning:
        lines += ["", warning]
    await message.reply_text("\n".join(lines), parse_mode=ParseMode.HTML)
