# plugins/auto_caption.py
"""
plugins/auto_caption.py
-------------------------
Listens for new posts in channels the bot manages and rewrites their
caption/text according to that channel's saved settings.

Scope guard: only acts on channels present in our `channels` collection.

Burst handling (this version)
-----------------------------
The handler no longer edits anything itself. It only
  1. loads the channel settings (cached, so 100 posts = 1 database read),
  2. builds the new caption,
  3. puts the job into utils/edit_queue.py and returns immediately.
The queue edits the posts one after another per channel, waits out
FloodWait and retries -- so no post is skipped when you send 90-100 posts
at once, and Pyrogram's update workers are never blocked by slow edits.

Earlier fixes kept
------------------
* No "plain text identical -> skip" shortcut (formatting-only templates such
  as <blockquote>{default_caption}</blockquote> must still be applied;
  Telegram's MESSAGE_NOT_MODIFIED is handled by the queue).
* Text vs caption decided by `message.text is not None`.
* Sending goes through utils/formatting.edit_message_html().
* Length limits (caption 1024, text 4096) are checked before queueing.
* New: a result with no visible text at all is skipped (an empty text edit
  would fail with MESSAGE_EMPTY).
"""

from pyrogram import Client, filters
from pyrogram.types import Message

from database.channels import get_channel_cached
from utils.caption_builder import build_caption
from utils.edit_queue import EditJob, edit_queue
from utils.html_entities import parse_html
from utils.logger import LOGGER

EDITABLE_MEDIA_FILTER = (
    filters.photo
    | filters.video
    | filters.animation
    | filters.document
    | filters.audio
    | filters.voice
    | filters.video_note
    | filters.text
)

CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096


@Client.on_message(filters.channel & EDITABLE_MEDIA_FILTER)
async def auto_caption_handler(client: Client, message: Message):
    try:
        await _enqueue(client, message)
    except Exception as e:
        LOGGER.exception(
            f"[auto_caption] unexpected failure for message {getattr(message, 'id', '?')} "
            f"in {getattr(message.chat, 'id', '?')}: {type(e).__name__}: {e}"
        )


async def _enqueue(client: Client, message: Message):
    chat_id = message.chat.id
    channel = await get_channel_cached(chat_id)
    if not channel:
        LOGGER.debug(f"[auto_caption] {chat_id}: channel not registered, ignoring")
        return
    if not channel["settings"].get("auto_caption", False):
        LOGGER.debug(f"[auto_caption] {chat_id}: auto_caption is OFF, ignoring")
        return

    new_html = build_caption(message, channel)
    if not new_html:
        LOGGER.debug(f"[auto_caption] {chat_id}/{message.id}: nothing to write")
        return

    is_text = message.text is not None
    plain, _ = parse_html(new_html)
    if not plain.strip():
        LOGGER.debug(f"[auto_caption] {chat_id}/{message.id}: result has no visible text, skipped")
        return

    limit = TEXT_LIMIT if is_text else CAPTION_LIMIT
    if len(plain) > limit:
        LOGGER.warning(
            f"[auto_caption] {chat_id}/{message.id}: result is {len(plain)} chars "
            f"(limit {limit}) -- skipped. Shorten header/footer/template."
        )
        return

    edit_queue.submit(
        client,
        EditJob(chat_id=chat_id, message_id=message.id, html=new_html, is_caption=not is_text),
    )
