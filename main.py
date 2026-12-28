"""
main.py
-------
Entry point.

The keep-alive HTTP server is started FIRST (before importing pyrogram or
validating config) so Render's port scan always succeeds. Every boot phase
prints an unbuffered marker so the Render log shows exactly how far startup
got.

Speed changes in this version
-----------------------------
* uvloop (a much faster asyncio event loop) is installed BEFORE pyrogram is
  imported, when the package is available. If it is missing or you set the
  env var USE_UVLOOP=0, the normal asyncio loop is used.
* Pyrogram's update workers are raised from the default to WORKERS (16).
  They are cheap asyncio tasks; this only matters for handlers that wait on
  the network/database.
"""

import os
import sys

sys.stdout.reconfigure(line_buffering=True)
sys.stderr.reconfigure(line_buffering=True)

print("[BOOT] main.py execution started", flush=True)

from utils.keep_alive import start_keep_alive_server  # noqa: E402

print("[BOOT] keep_alive module imported", flush=True)

_keep_alive_server = start_keep_alive_server()

print("[BOOT] keep-alive server call returned -- port is now bound and listening", flush=True)

# --- uvloop (optional speed-up) ------------------------------------------
# Must happen before any event loop exists and before pyrogram is imported.
_UVLOOP = False
if os.environ.get("USE_UVLOOP", "1") != "0":
    try:
        import uvloop  # noqa: E402

        uvloop.install()
        _UVLOOP = True
    except Exception as _e:  # not installed / unsupported platform
        print(f"[BOOT] uvloop not used ({type(_e).__name__}: {_e})", flush=True)

# --- asyncio shim (Python 3.14 compatibility guard; no-op on 3.11) ------
import asyncio  # noqa: E402

try:
    asyncio.get_event_loop()
except RuntimeError:
    asyncio.set_event_loop(asyncio.new_event_loop())

import pyrogram  # noqa: E402
from pyrogram import Client  # noqa: E402

from config import Config  # noqa: E402
from utils.logger import LOGGER  # noqa: E402

print(
    f"[BOOT] python={sys.version.split()[0]} pyrogram={getattr(pyrogram, '__version__', '?')} "
    f"uvloop={_UVLOOP}",
    flush=True,
)
if sys.version_info[:2] != (3, 11):
    LOGGER.warning(
        f"Running on Python {sys.version.split()[0]}, but this project targets 3.11. "
        "Render ignores runtime.txt: add a .python-version file (or PYTHON_VERSION env var)."
    )

print("[BOOT] validating config...", flush=True)
Config.validate()
print("[BOOT] config OK", flush=True)

try:
    _WORKERS = max(4, int(os.environ.get("WORKERS", "16")))
except ValueError:
    _WORKERS = 16

app = Client(
    name="auto_caption_bot",
    api_id=Config.API_ID,
    api_hash=Config.API_HASH,
    bot_token=Config.BOT_TOKEN,
    plugins=dict(root="plugins"),
    workers=_WORKERS,
)

if __name__ == "__main__":
    LOGGER.info(f"Starting {Config.BOT_NAME} (workers={_WORKERS}, uvloop={_UVLOOP})...")
    print("[BOOT] calling app.run() -- this call blocks for the bot's lifetime", flush=True)
    try:
        app.run()
    except Exception:
        import traceback
        print("[FATAL] Pyrogram raised an exception during run():", flush=True)
        traceback.print_exc()
        raise
    LOGGER.info("Bot stopped.")
    print("[BOOT] app.run() returned -- process exiting", flush=True)
