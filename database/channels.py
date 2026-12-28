"""
database/channels.py
---------------------
CRUD helpers for the `channels` collection.

Schema (one document per channel):
{
    "_id": <int>,                 # Telegram channel ID (negative, -100...)
    "owner_id": <int>,            # Telegram user ID of the admin who added it
    "title": <str>,
    "username": <str|None>,       # without @, None if private channel
    "verified_admin": <bool>,     # confirmed the bot is an admin in this channel
    "settings": {
        "auto_caption": <bool>,
        "caption_template": <str|None>,
        "header": <str|None>,
        "footer": <str|None>,
        "watermark": <str|None>,
        "replace_words": [ {"from": <str>, "to": <str>} ],
        "remove_words": [ <str> ],
    },
    "stats": {
        "edited_messages": <int>,
    },
    "created_at": <datetime>,
}

Changes in this version
-----------------------
* get_channel_cached(): in-memory cache (default 30 s, env CHANNEL_CACHE_TTL)
  used by the auto-caption handler, so a burst of 100 posts costs ONE
  MongoDB read instead of 100. Concurrent lookups share a single read. Every
  function below that writes a channel invalidates its cache entry at once,
  so panel changes apply immediately (single-process deployment).
  Multi-instance deployments: set CHANNEL_CACHE_TTL=0 to disable the cache.
* increment_edited_count(channel_id, n=1): lets the edit queue save a whole
  batch with one write.
* DEFAULT_SETTINGS is deep-copied wherever it is stored.
"""

import asyncio
import copy
import os
import time
from datetime import datetime, timezone

from database.mongo import channels_col

DEFAULT_SETTINGS = {
    "auto_caption": False,          # off until admin explicitly enables it
    "caption_template": None,       # None => fall back to {default_caption}
    "header": None,
    "footer": None,
    "watermark": None,
    "replace_words": [],            # [{"from": "...", "to": "..."}]
    "remove_words": [],             # ["...", "..."]
}


def default_settings() -> dict:
    return copy.deepcopy(DEFAULT_SETTINGS)


# --------------------------------------------------------------- cache
try:
    _CACHE_TTL = float(os.environ.get("CHANNEL_CACHE_TTL", "30"))
except ValueError:
    _CACHE_TTL = 30.0

_cache: dict[int, tuple[float, dict | None]] = {}
_locks: dict[int, asyncio.Lock] = {}


def invalidate_channel_cache(channel_id: int | None = None):
    if channel_id is None:
        _cache.clear()
    else:
        _cache.pop(channel_id, None)


async def get_channel_cached(channel_id: int):
    """Like get_channel() but served from memory for up to CHANNEL_CACHE_TTL seconds."""
    if _CACHE_TTL <= 0:
        return await channels_col.find_one({"_id": channel_id})

    hit = _cache.get(channel_id)
    if hit and time.monotonic() - hit[0] < _CACHE_TTL:
        return hit[1]

    lock = _locks.setdefault(channel_id, asyncio.Lock())
    async with lock:
        hit = _cache.get(channel_id)  # another task may have filled it meanwhile
        if hit and time.monotonic() - hit[0] < _CACHE_TTL:
            return hit[1]
        doc = await channels_col.find_one({"_id": channel_id})
        _cache[channel_id] = (time.monotonic(), doc)
        return doc


# ---------------------------------------------------------------- CRUD
async def add_channel(channel_id: int, owner_id: int, title: str, username: str | None):
    """Insert a new channel, or return the existing doc if already added."""
    existing = await channels_col.find_one({"_id": channel_id})
    if existing:
        return existing

    doc = {
        "_id": channel_id,
        "owner_id": owner_id,
        "title": title,
        "username": username,
        "verified_admin": True,   # set True only after the add-flow confirms bot admin status
        "settings": default_settings(),
        "stats": {"edited_messages": 0},
        "created_at": datetime.now(timezone.utc),
    }
    await channels_col.insert_one(doc)
    invalidate_channel_cache(channel_id)
    return doc


async def get_channel(channel_id: int):
    return await channels_col.find_one({"_id": channel_id})


async def get_user_channels(owner_id: int):
    cursor = channels_col.find({"owner_id": owner_id})
    return [c async for c in cursor]


async def delete_channel(channel_id: int):
    await channels_col.delete_one({"_id": channel_id})
    invalidate_channel_cache(channel_id)


async def update_settings(channel_id: int, **fields):
    """Update one or more keys inside `settings`."""
    update = {f"settings.{k}": v for k, v in fields.items()}
    await channels_col.update_one({"_id": channel_id}, {"$set": update})
    invalidate_channel_cache(channel_id)


async def reset_settings(channel_id: int):
    await channels_col.update_one(
        {"_id": channel_id}, {"$set": {"settings": default_settings()}}
    )
    invalidate_channel_cache(channel_id)


async def add_replace_word(channel_id: int, word_from: str, word_to: str):
    await channels_col.update_one(
        {"_id": channel_id},
        {"$push": {"settings.replace_words": {"from": word_from, "to": word_to}}},
    )
    invalidate_channel_cache(channel_id)


async def remove_replace_word(channel_id: int, word_from: str):
    await channels_col.update_one(
        {"_id": channel_id},
        {"$pull": {"settings.replace_words": {"from": word_from}}},
    )
    invalidate_channel_cache(channel_id)


async def add_remove_word(channel_id: int, phrase: str):
    await channels_col.update_one(
        {"_id": channel_id},
        {"$addToSet": {"settings.remove_words": phrase}},
    )
    invalidate_channel_cache(channel_id)


async def remove_remove_word(channel_id: int, phrase: str):
    await channels_col.update_one(
        {"_id": channel_id},
        {"$pull": {"settings.remove_words": phrase}},
    )
    invalidate_channel_cache(channel_id)


async def increment_edited_count(channel_id: int, n: int = 1):
    # Stats only: the cached settings are not affected, no invalidation needed.
    await channels_col.update_one(
        {"_id": channel_id}, {"$inc": {"stats.edited_messages": n}}
    )


async def total_channels() -> int:
    return await channels_col.count_documents({})


async def total_edited_messages() -> int:
    pipeline = [{"$group": {"_id": None, "total": {"$sum": "$stats.edited_messages"}}}]
    result = await channels_col.aggregate(pipeline).to_list(length=1)
    return result[0]["total"] if result else 0
