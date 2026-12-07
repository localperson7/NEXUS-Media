import asyncio
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest

from app.config import settings
from app.jobs import JobManager, JobRecord, job_manager
from app.main import _TrackedFileResponse, app
from app.models import ExportCategory, ExportFormat, JobStatus
from app.process_utils import (
    _ISOLATED_PGIDS,
    release_isolated_pgid,
    spawn_isolated_subprocess,
    terminate_process_tree,
)
from app.rate_limit import (
    auth_global_limiter,
    auth_per_ip_limiter,
    reset_all_rate_limiters,
    unauth_global_limiter,
    unauth_per_ip_limiter,
)

STRONG_TOKEN = "9c4e7a2b8f1d6053e9a2c4b7d8f013572468ace0b1d3f5a7c9e0246813579bdf"


def _seed_downloadable_job(tmp_path: Path, job_id: str = "m785leak001") -> tuple[JobRecord, Path]:
    job_dir = tmp_path / "tmp_jobs" / job_id
    job_dir.mkdir(parents=True, exist_ok=True)
    fp = job_dir / "sample.mp4"
    fp.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"A" * 2048)
    rec = JobRecord(
        job_id=job_id,
        url="https://example.com/sample.mp4",
        title="Sample",
        source_id="direct",
        source_name="Direct",
        media_type="video",
        export_format=ExportFormat.MP4,
        export_category=ExportCategory.VIDEO,
        resolution_id="720p",
        resolution_label="720p",
        audio_bitrate_kbps=192,
        requires_transcoding=False,
        transcoding_note=None,
        thumbnail_url=None,
        job_dir=job_dir,
        status=JobStatus.COMPLETED,
        output_path=fp,
        filename="sample.mp4",
        output_ext="mp4",
        file_size_bytes=fp.stat().st_size,
        file_available=True,
        file_expired=False,
    )
    job_manager._jobs[job_id] = rec
    return rec, fp


# ==============================================================================
# Phase 1: M785-1 Active-Download Reference-Count Leak Regression Tests
# ==============================================================================


@pytest.mark.asyncio
async def test_m785_1_http_416_400_206_200_head_release_download_counter_and_allow_cleanup(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
):
    monkeypatch.setattr(settings, "access_token", "")
    monkeypatch.setattr(settings, "max_total_storage_bytes", 1024)
    rec, fp = _seed_downloadable_job(tmp_path, "m785range01")

    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
            # 1. HTTP 416 Range Not Satisfiable (exact original M785-1 leak vector)
            r416 = await client.get(
                f"/api/jobs/{rec.job_id}/download",
                headers={"Range": "bytes=999999-"},
            )
            assert r416.status_code == 416
            assert job_manager.active_download_count(rec.job_id) == 0

            # 2. HTTP 400 Malformed Range Header (second Starlette early-return path)
            r400 = await client.get(
                f"/api/jobs/{rec.job_id}/download",
                headers={"Range": "bytes=abc-def"},
            )
            assert r400.status_code == 400
            assert job_manager.active_download_count(rec.job_id) == 0

            # 3. HTTP 206 Partial Content (preserves streaming & Range support)
            r206 = await client.get(
                f"/api/jobs/{rec.job_id}/download",
                headers={"Range": "bytes=0-31"},
            )
            assert r206.status_code == 206
            assert len(r206.content) == 32
            assert job_manager.active_download_count(rec.job_id) == 0

            # 4. HTTP 200 GET and HEAD
            r200 = await client.get(f"/api/jobs/{rec.job_id}/download")
            assert r200.status_code == 200
            assert len(r200.content) == fp.stat().st_size
            assert job_manager.active_download_count(rec.job_id) == 0

            rhead = await client.head(f"/api/jobs/{rec.job_id}/download")
            assert rhead.status_code == 200
            assert job_manager.active_download_count(rec.job_id) == 0

        # 5. Cleanup & TTL expiration MUST work normally after failed (416/400) downloads
        rec.expires_at = datetime.now(timezone.utc) - timedelta(seconds=5)
        cleanup = job_manager.cleanup_expired_jobs(force_all_finished=False)
        assert cleanup.removed_jobs >= 1
        assert not fp.exists()
        assert rec.file_available is False
        assert rec.file_expired is True
    finally:
        job_manager._jobs.pop(rec.job_id, None)


@pytest.mark.asyncio
async def test_m785_1_disconnect_cancellation_exception_and_no_double_decrement(
    tmp_path: Path,
):
    rec, fp = _seed_downloadable_job(tmp_path, "m785cancel1")
    try:
        # Simulate a second concurrent download so we can verify no double-decrement corrupts it
        job_manager.begin_download(rec.job_id)
        assert job_manager.active_download_count(rec.job_id) == 1

        # Case A: Exception raised by ASGI send() mid-stream
        job_manager.begin_download(rec.job_id)
        assert job_manager.active_download_count(rec.job_id) == 2

        resp_err = _TrackedFileResponse(
            path=fp,
            media_type="video/mp4",
            on_complete=lambda: job_manager.end_download(rec.job_id),
        )
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "GET",
            "path": f"/api/jobs/{rec.job_id}/download",
            "headers": [],
        }

        async def _recv():
            await asyncio.sleep(5)
            return {"type": "http.disconnect"}

        async def _failing_send(message):
            if message["type"] == "http.response.body":
                raise ConnectionResetError("Simulated client disconnect mid-stream")

        with pytest.raises(ConnectionResetError):
            await resp_err(scope, _recv, _failing_send)

        # Must have decremented by EXACTLY 1 (leaving the concurrent download at 1)
        assert job_manager.active_download_count(rec.job_id) == 1
        # Calling release_once() again MUST be a no-op (no double decrement!)
        resp_err.release_once()
        assert job_manager.active_download_count(rec.job_id) == 1

        # Case B: Client sends http.disconnect mid-stream
        job_manager.begin_download(rec.job_id)
        assert job_manager.active_download_count(rec.job_id) == 2
        resp_disc = _TrackedFileResponse(
            path=fp,
            media_type="video/mp4",
            on_complete=lambda: job_manager.end_download(rec.job_id),
        )
        send_started = asyncio.Event()

        async def _recv_disconnect():
            await send_started.wait()
            return {"type": "http.disconnect"}

        async def _slow_send(message):
            if message["type"] == "http.response.start":
                send_started.set()
            await asyncio.sleep(0.1)

        await resp_disc(scope, _recv_disconnect, _slow_send)
        assert job_manager.active_download_count(rec.job_id) == 1

        # Case C: Outer ASGI task cancelled mid-stream (asyncio.CancelledError)
        job_manager.begin_download(rec.job_id)
        assert job_manager.active_download_count(rec.job_id) == 2
        resp_cancel = _TrackedFileResponse(
            path=fp,
            media_type="video/mp4",
            on_complete=lambda: job_manager.end_download(rec.job_id),
        )
        cancel_gate = asyncio.Event()

        async def _blocking_send(message):
            cancel_gate.set()
            await asyncio.sleep(5)

        task = asyncio.create_task(resp_cancel(scope, _recv, _blocking_send))
        await cancel_gate.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert job_manager.active_download_count(rec.job_id) == 1

        # Release the simulated concurrent download
        job_manager.end_download(rec.job_id)
        assert job_manager.active_download_count(rec.job_id) == 0
    finally:
        job_manager._jobs.pop(rec.job_id, None)


# ==============================================================================
# Phase 2: Isolated Subprocess Group Lifecycle & Shutdown Cleanup
# ==============================================================================


@pytest.mark.asyncio
async def test_phase2_subprocess_tree_termination_kills_leader_and_grandchild(tmp_path: Path):
    child_pid_file = tmp_path / "child.pid"
    # Leader spawns a child process that ignores SIGTERM (tests escalation to SIGKILL on process group!)
    script = (
        "import os, signal, subprocess, sys, time; "
        "child = subprocess.Popen([sys.executable, '-c', "
        "'import signal, time; signal.signal(signal.SIGTERM, signal.SIG_IGN); time.sleep(60)']); "
        f"open({str(child_pid_file)!r}, 'w').write(str(child.pid)); "
        "time.sleep(60)"
    )
    proc = await spawn_isolated_subprocess(sys.executable, "-c", script)
    assert proc.pid in _ISOLATED_PGIDS
    assert os.getpgid(proc.pid) == proc.pid
    assert os.getpgid(proc.pid) != os.getpgrp()

    # Wait for grandchild PID to be written
    for _ in range(50):
        if child_pid_file.exists() and child_pid_file.read_text().strip().isdigit():
            break
        await asyncio.sleep(0.05)
    child_pid = int(child_pid_file.read_text().strip())

    # Confirm grandchild is alive before termination
    os.kill(child_pid, 0)

    # Terminate process tree (graceful SIGTERM -> SIGKILL escalation kills stubborn child too)
    await terminate_process_tree(proc, grace_seconds=0.2, force=False)
    assert proc.returncode is not None
    assert proc.pid not in _ISOLATED_PGIDS

    # Wait briefly for kernel to clean up child exit and verify grandchild is DEAD
    dead = False
    for _ in range(20):
        try:
            os.kill(child_pid, 0)
            await asyncio.sleep(0.05)
        except ProcessLookupError:
            dead = True
            break
    assert dead is True, f"Grandchild PID {child_pid} survived process-group termination!"


@pytest.mark.asyncio
async def test_phase2_normal_completion_and_shutdown_cleanup_and_never_signals_unrelated_pgid(
    tmp_path: Path,
):
    # 1. Normal completion cleans up _ISOLATED_PGIDS cleanly
    proc = await spawn_isolated_subprocess(sys.executable, "-c", "print('ok')")
    assert proc.pid in _ISOLATED_PGIDS
    out, _ = await proc.communicate()
    release_isolated_pgid(proc)
    assert out.strip() == b"ok"
    assert proc.returncode == 0
    assert proc.pid not in _ISOLATED_PGIDS

    # 2. Fake process pointing at current server PID/PGID MUST NEVER signal our own process group
    class _FakeParentProc:
        pid = os.getpgrp()
        returncode = 0

        def kill(self):
            raise AssertionError("Should not kill already-exited proc")

        def terminate(self):
            raise AssertionError("Should not terminate already-exited proc")

        async def wait(self):
            return 0

    await terminate_process_tree(_FakeParentProc(), force=True)

    # 3. JobManager.shutdown_active_jobs() terminates active subprocess trees cleanly
    mgr = JobManager(db_path=tmp_path / "shutdown.db")
    sleeper = await spawn_isolated_subprocess(sys.executable, "-c", "import time; time.sleep(60)")
    rec = JobRecord(
        job_id="shutjob001",
        url="https://example.com/v.mp4",
        title="Shut",
        source_id="direct",
        source_name="Direct",
        media_type="video",
        export_format=ExportFormat.MP4,
        export_category=ExportCategory.VIDEO,
        resolution_id=None,
        resolution_label=None,
        audio_bitrate_kbps=192,
        requires_transcoding=False,
        transcoding_note=None,
        thumbnail_url=None,
        job_dir=tmp_path / "shutjob001",
        status=JobStatus.DOWNLOADING,
        active_process=sleeper,
    )
    mgr._jobs[rec.job_id] = rec
    await mgr.shutdown_active_jobs()
    assert sleeper.returncode is not None
    assert sleeper.pid not in _ISOLATED_PGIDS


# ==============================================================================
# Phase 3: Availability Hardening (Platform Health Checks vs Auth/Unauth Floods)
# ==============================================================================


@pytest.mark.asyncio
async def test_phase3_public_health_check_stays_200_under_auth_and_unauth_floods(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(settings, "access_token", STRONG_TOKEN)
    monkeypatch.setattr(auth_per_ip_limiter, "max_requests", 4)
    monkeypatch.setattr(auth_global_limiter, "max_requests", 5)
    monkeypatch.setattr(unauth_per_ip_limiter, "max_requests", 4)
    monkeypatch.setattr(unauth_global_limiter, "max_requests", 5)
    reset_all_rate_limiters()

    # Simulate Render reverse-proxy non-loopback client peer IP (10.20.30.40)
    transport = httpx.ASGITransport(app=app, client=("10.20.30.40", 44321))
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8000") as client:
        # 1. Saturate auth_global_limiter & auth_per_ip_limiter via failed logins and bad X-Nexus-Token
        for idx in range(8):
            await client.post("/api/auth/session", json={"token": f"wrong-{idx:040d}"})
            await client.get("/api/jobs", headers={"X-Nexus-Token": f"wrong-{idx:040d}"})

        # 2. Saturate unauth_global_limiter & unauth_per_ip_limiter via 401 floods
        for _ in range(8):
            await client.get("/api/jobs")
            await client.get("/api/auth/status")

        # Confirm protected & status endpoints ARE rate-limited
        assert (await client.get("/api/auth/status")).status_code == 429
        assert (await client.get("/api/jobs")).status_code == 429

        # 3. Ordinary credential-less platform health check (GET & HEAD) MUST STILL RETURN 200 OK!
        for _ in range(10):
            h_get = await client.get("/api/health")
            assert h_get.status_code == 200
            assert h_get.json() == {
                "status": "ok",
                "version": settings.app_version,
                "auth_required": True,
                "authenticated": False,
            }
            h_head = await client.head("/api/health")
            assert h_head.status_code == 200

        # 4. Credential-bearing /api/health (wrong OR valid X-Nexus-Token) MUST STILL BE 429 (oracle-free!)
        h_bad_tok = await client.get("/api/health", headers={"X-Nexus-Token": "wrong-token-1234567890abcdef123456"})
        assert h_bad_tok.status_code == 429
        h_good_tok = await client.get("/api/health", headers={"X-Nexus-Token": STRONG_TOKEN})
        assert h_good_tok.status_code == 429
