"""One heavy job at a time on this computer: the bot shares its server with StatementSense Cloud's worker.

HEAVY_LOCK in .env is a file both can open; whoever has it locked is working. Without that setting nothing changes.
The system frees the lock when a program ends or crashes. The worker locks the same file the same way
(statementsense-app/worker/cloud_worker/turn.py): change both together.
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from contextlib import asynccontextmanager

log = logging.getLogger("analyser.turn")
LONGEST_WAIT = 120  # seconds. Then the bot goes ahead: its customers never wait long for Cloud
LOOK_EVERY = 0.25

if os.name == "posix":
    import fcntl

    def take(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True

    def release(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)
else:
    import msvcrt

    def take(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def release(fd: int) -> None:
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)


def open_lock(path: str) -> int:
    try:
        return os.open(path, os.O_RDWR | os.O_CREAT, 0o644)
    except PermissionError:  # made by the other program's user: reading is enough to lock it
        return os.open(path, os.O_RDONLY)


@asynccontextmanager
async def shared_turn(path: str):
    """Waits for Cloud's job, but never blocks the bot's other chats, and never stops the bot's own work."""
    fd = mine = None
    if path:
        try:
            fd = open_lock(path)
        except OSError as e:
            log.error("HEAVY_LOCK cannot be opened (%s): working without it", type(e).__name__)
    try:
        if fd is not None:
            started = time.monotonic()
            while not (mine := take(fd)):
                waited = time.monotonic() - started
                if waited >= LONGEST_WAIT:
                    log.warning("Cloud's job takes too long: going ahead beside it")
                    break
                if waited < LOOK_EVERY:
                    log.info("waiting for Cloud's job")
                await asyncio.sleep(LOOK_EVERY)
            else:
                if time.monotonic() - started >= LOOK_EVERY:
                    log.info("my turn after %.0f s", time.monotonic() - started)
        yield
    finally:
        if fd is not None:
            if mine:
                release(fd)
            os.close(fd)
