"""
utils/edit_queue.py
--------------------
Per-channel edit queue: guarantees that EVERY post gets its caption edited,
even when 100+ posts arrive at once.

Why this exists (root cause of "some captions are skipped")
-----------------------------------------------------------
Before, every incoming post ran its own edit call inside the update handler:

  * 100 posts => ~100 edit calls hit Telegram at the same moment. Telegram
    answers with FloodWait for edits in one chat.
  * Pyrogram only auto-sleeps floods shorter than `sleep_threshold` (10 s by
    default). Longer ones raised an exception; the old handler logged it and
    GAVE UP on that post -> caption silently skipped.
  * While a handler was sleeping/retrying it also occupied one of Pyrogram's
    update workers, so a burst could stall every other update (/start, etc.).

How it works now
----------------
  * The handler only builds the new caption and calls `edit_queue.submit()`;
    it returns immediately (workers stay free -> bot feels faster).
  * One lightweight worker task per channel processes its jobs strictly in
    arrival order, with a small pause between edits (EDIT_INTERVAL).
  * FloodWait is waited out (+ padding) and the SAME job is retried -- it is
    never dropped. The pause between edits adapts: it grows after a flood or
    a slow call and shrinks back when things are smooth.
  * Temporary errors (network, Telegram 5xx) are retried with back-off.
  * Permanent errors (message deleted, no rights, ...) are logged once with
    the exact error and counted as "failed".
  * Edited-message counters are written to MongoDB in batches, not per edit.
  * When a channel's queue drains, one summary line is logged:
        [queue] channel -100123 drained: edited=98 unchanged=1 failed=1 ...

Environment variables (all optional)
------------------------------------
  EDIT_INTERVAL       base pause between edits in one channel, seconds (0.35)
  EDIT_MAX_INTERVAL   upper bound of the adaptive pause (5)
  EDIT_MAX_ATTEMPTS   attempts for temporary (non-flood) errors (8)
  EDIT_MAX_FLOODS     FloodWait retries per post before giving up (30)

Limits (honest notes)
---------------------
  * The queue lives in memory. If the process restarts while a burst is
    still queued (Render redeploy / free-tier sleep), the unprocessed posts
    are lost -- there is no persistence.
  * The best EDIT_INTERVAL for your channels is not known; Telegram does not
    publish exact edit limits. The adaptive pause finds a working speed by
    itself, but lowering EDIT_INTERVAL may produce more FloodWaits.
"""

import asyncio
import os
import time
from dataclasses import dataclass, field

from pyrogram.errors import FloodWait, MessageNotModified

from database.channels import increment_edited_count
from utils.formatting import edit_message_html
from utils.logger import LOGGER


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


BASE_INTERVAL = _env_float("EDIT_INTERVAL", 0.35)
MAX_INTERVAL = _env_float("EDIT_MAX_INTERVAL", 5.0)
MAX_ATTEMPTS = _env_int("EDIT_MAX_ATTEMPTS", 8)
MAX_FLOODS = _env_int("EDIT_MAX_FLOODS", 30)

FLOOD_PAD = 1.0          # extra seconds added to every FloodWait
RETRY_BASE_DELAY = 2.0   # temporary errors: 2, 4, 8 ... (max 20) seconds
SLOW_CALL_SECONDS = 2.5  # an edit slower than this was probably auto-slept by Pyrogram
FLUSH_EVERY = 25         # write edited-counter to MongoDB every N edits (or when drained)
RESET_AFTER_IDLE = 60.0  # forget the adaptive slow-down after this much idle time

_TRANSIENT_NAMES = {
    "InternalServerError", "Timeout", "ServiceUnavailable", "RpcCallFail",
    "RpcConnectFailed", "TimeoutError", "ConnectionError", "ConnectionResetError",
}


def _is_transient(exc: BaseException) -> bool:
    if isinstance(exc, (OSError, asyncio.TimeoutError)):
        return True
    return any(c.__name__ in _TRANSIENT_NAMES for c in type(exc).__mro__)


@dataclass
class EditJob:
    chat_id: int
    message_id: int
    html: str
    is_caption: bool
    enqueued_at: float = field(default_factory=time.monotonic)


class EditQueue:
    def __init__(self):
        self._queues: dict[int, asyncio.Queue] = {}
        self._tasks: dict[int, asyncio.Task] = {}
        self._interval: dict[int, float] = {}
        self._last_active: dict[int, float] = {}
        self._inflight: set[tuple[int, int]] = set()
        self.stats = {
            "queued": 0, "edited": 0, "unchanged": 0, "failed": 0,
            "retries": 0, "floodwaits": 0, "duplicates": 0, "max_backlog": 0,
        }
        self.last_summary: str = "none yet"

    # ------------------------------------------------------------ public
    def submit(self, client, job: EditJob) -> bool:
        """Queue a job (call from async code). Returns False for a duplicate."""
        key = (job.chat_id, job.message_id)
        if key in self._inflight:
            self.stats["duplicates"] += 1
            LOGGER.debug(f"[queue] duplicate ignored {key}")
            return False
        self._inflight.add(key)

        q = self._queues.get(job.chat_id)
        if q is None:
            q = asyncio.Queue()
            self._queues[job.chat_id] = q
            self._tasks[job.chat_id] = asyncio.get_running_loop().create_task(
                self._worker(client, job.chat_id, q), name=f"edit-queue-{job.chat_id}"
            )
        q.put_nowait(job)

        self.stats["queued"] += 1
        backlog = q.qsize()
        if backlog > self.stats["max_backlog"]:
            self.stats["max_backlog"] = backlog
        LOGGER.debug(f"[queue] queued {key} (backlog in channel: {backlog})")
        return True

    def snapshot(self) -> dict:
        return {
            "stats": dict(self.stats),
            "backlog": {cid: q.qsize() for cid, q in self._queues.items()},
            "interval": {cid: round(v, 2) for cid, v in self._interval.items()},
            "base_interval": BASE_INTERVAL,
            "last_summary": self.last_summary,
        }

    # ---------------------------------------------------------- internals
    def _slow_down(self, chat_id: int):
        cur = self._interval.get(chat_id, BASE_INTERVAL)
        self._interval[chat_id] = min(MAX_INTERVAL, cur * 1.6 + 0.15)

    def _speed_up(self, chat_id: int):
        cur = self._interval.get(chat_id, BASE_INTERVAL)
        self._interval[chat_id] = max(BASE_INTERVAL, cur * 0.92)

    async def _flush(self, chat_id: int, n: int):
        if n <= 0:
            return
        try:
            await increment_edited_count(chat_id, n)
        except Exception as e:
            LOGGER.warning(f"[queue] could not save edited counter for {chat_id} (+{n}): {e}")

    async def _worker(self, client, chat_id: int, q: asyncio.Queue):
        now = time.monotonic()
        if now - self._last_active.get(chat_id, 0.0) > RESET_AFTER_IDLE:
            self._interval[chat_id] = BASE_INTERVAL

        batch = {"edited": 0, "unchanged": 0, "failed": 0, "retries": 0, "total": 0}
        started = time.monotonic()
        unflushed = 0
        try:
            while True:
                try:
                    job = q.get_nowait()
                except asyncio.QueueEmpty:
                    break

                outcome = await self._process(client, job, batch)
                self._inflight.discard((job.chat_id, job.message_id))
                batch["total"] += 1
                batch[outcome] += 1
                if outcome == "edited":
                    unflushed += 1

                if unflushed and (q.empty() or unflushed >= FLUSH_EVERY):
                    await self._flush(chat_id, unflushed)
                    unflushed = 0

                # No `await` between this check and the `finally` below, so a
                # job submitted meanwhile can never be left without a worker.
                if q.empty():
                    break
                await asyncio.sleep(self._interval.get(chat_id, BASE_INTERVAL))
        finally:
            self._queues.pop(chat_id, None)
            self._tasks.pop(chat_id, None)
            self._last_active[chat_id] = time.monotonic()

        took = time.monotonic() - started
        self.last_summary = (
            f"channel {chat_id}: total={batch['total']} edited={batch['edited']} "
            f"unchanged={batch['unchanged']} failed={batch['failed']} "
            f"retries={batch['retries']} in {took:.1f}s"
        )
        LOGGER.info(f"[queue] channel {chat_id} drained: {self.last_summary.split(': ', 1)[1]}")

    async def _process(self, client, job: EditJob, batch: dict) -> str:
        """Edit one post. Returns 'edited' | 'unchanged' | 'failed'. Never raises."""
        key = f"{job.chat_id}/{job.message_id}"
        errors = 0
        floods = 0
        while True:
            t0 = time.monotonic()
            try:
                await edit_message_html(
                    client, job.chat_id, job.message_id, job.html, is_caption=job.is_caption
                )
            except MessageNotModified:
                self.stats["unchanged"] += 1
                LOGGER.debug(f"[queue] {key}: already up to date")
                return "unchanged"
            except FloodWait as e:
                floods += 1
                self.stats["floodwaits"] += 1
                self.stats["retries"] += 1
                batch["retries"] += 1
                self._slow_down(job.chat_id)
                value = getattr(e, "value", None)
                wait = (5 if value is None else value) + FLOOD_PAD
                if floods > MAX_FLOODS:
                    self.stats["failed"] += 1
                    LOGGER.error(f"[queue] {key}: gave up after {floods} FloodWaits")
                    return "failed"
                LOGGER.warning(
                    f"[queue] {key}: FloodWait {value}s -> waiting {wait:.0f}s, then retrying "
                    f"(flood #{floods}); pause now {self._interval[job.chat_id]:.2f}s"
                )
                await asyncio.sleep(wait)
                continue
            except asyncio.CancelledError:
                raise
            except Exception as e:
                errors += 1
                if _is_transient(e) and errors < MAX_ATTEMPTS:
                    self.stats["retries"] += 1
                    batch["retries"] += 1
                    delay = min(RETRY_BASE_DELAY * (2 ** (errors - 1)), 20.0)
                    LOGGER.warning(
                        f"[queue] {key}: temporary error {type(e).__name__}: {e} "
                        f"-> retry {errors}/{MAX_ATTEMPTS - 1} in {delay:.0f}s"
                    )
                    await asyncio.sleep(delay)
                    continue
                self.stats["failed"] += 1
                LOGGER.error(
                    f"[queue] {key}: FAILED permanently ({'after retries, ' if errors > 1 else ''}"
                    f"{type(e).__name__}: {e})"
                )
                return "failed"
            else:
                took = time.monotonic() - t0
                if took > SLOW_CALL_SECONDS:
                    self._slow_down(job.chat_id)  # Pyrogram probably auto-slept a short flood
                else:
                    self._speed_up(job.chat_id)
                self.stats["edited"] += 1
                LOGGER.debug(f"[queue] {key}: edited in {took:.2f}s (waited {t0 - job.enqueued_at:.1f}s in queue)")
                return "edited"


edit_queue = EditQueue()
