import asyncio
import logging
import os
import signal
import time
from typing import Any, Optional, Set

logger = logging.getLogger("nexus_media.process")

# Tracks PGIDs explicitly created by NEXUS Media via start_new_session=True so we
# NEVER accidentally signal an unrelated or parent process group.
_ISOLATED_PGIDS: Set[int] = set()


async def spawn_isolated_subprocess(
    *cmd: str,
    stdout: Any = asyncio.subprocess.PIPE,
    stderr: Any = asyncio.subprocess.PIPE,
    env: Optional[dict[str, str]] = None,
) -> asyncio.subprocess.Process:
    """
    Spawn a subprocess in its own isolated POSIX session/process group (pgid == pid)
    so yt-dlp and any child FFmpeg processes it spawns can be cleanly terminated together
    without ever signaling the Uvicorn server's process group.
    """
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=stdout,
        stderr=stderr,
        env=env,
        start_new_session=True,
    )
    pid = getattr(proc, "pid", None)
    if isinstance(pid, int) and pid > 1 and pid != os.getpid() and pid != os.getpgrp():
        _ISOLATED_PGIDS.add(pid)
    return proc


def _is_safe_isolated_pgid(pgid: int) -> bool:
    if pgid <= 1:
        return False
    if pgid == os.getpid() or pgid == os.getpgrp():
        return False
    return pgid in _ISOLATED_PGIDS


def _pgid_has_live_processes(pgid: int) -> bool:
    try:
        os.killpg(pgid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def release_isolated_pgid(proc: Optional[asyncio.subprocess.Process]) -> None:
    """Unregister a process group ID after normal completion and reaping."""
    pid = getattr(proc, "pid", None) if proc is not None else None
    if isinstance(pid, int):
        _ISOLATED_PGIDS.discard(pid)


async def terminate_process_tree(
    proc: Optional[asyncio.subprocess.Process],
    *,
    grace_seconds: float = 0.5,
    force: bool = False,
) -> None:
    """
    Safely terminate a subprocess and all children in its isolated process group,
    then reap the leader process. Never signals parent or unrelated process groups.
    """
    if proc is None:
        return

    pid = getattr(proc, "pid", None)
    use_pgid = isinstance(pid, int) and _is_safe_isolated_pgid(pid)

    try:
        if force:
            if use_pgid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
        else:
            if use_pgid:
                try:
                    os.killpg(pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
            elif proc.returncode is None:
                try:
                    proc.terminate()
                except ProcessLookupError:
                    pass

            if grace_seconds > 0:
                deadline = time.monotonic() + grace_seconds
                while time.monotonic() < deadline:
                    leader_done = proc.returncode is not None
                    group_alive = _pgid_has_live_processes(pid) if use_pgid else (not leader_done)
                    if leader_done and not group_alive:
                        break
                    await asyncio.sleep(0.05)

            # Escalate to SIGKILL if leader or any child in the isolated group survived SIGTERM
            if use_pgid and _pgid_has_live_processes(pid):
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            elif proc.returncode is None:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass

        # Always reap the leader subprocess cleanly
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            if use_pgid:
                try:
                    os.killpg(pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
            try:
                proc.kill()
                await asyncio.wait_for(proc.wait(), timeout=2.0)
            except Exception:
                pass
    finally:
        if isinstance(pid, int):
            _ISOLATED_PGIDS.discard(pid)
