r"""
Local PC Residential Relay Worker for DecisionLens Google Meet Bot.

Keeps your live website on Azure while running Chrome/Playwright on your own
residential network (immune to cloud datacenter CAPTCHAs/IP-jump challenges).

Quick Setup:
  1. Generate a shared secret once:
       ./.venv/Scripts/python.exe scripts/meet_relay_worker.py --generate-token
  2. Put the token in BOTH places:
       - Azure App Service env var: MEET_BOT_RELAY_TOKEN=<token>
       - Local backend/.env:        MEET_BOT_RELAY_TOKEN=<token>
                                    MEET_BOT_RELAY_URL=https://<your-site>
  3. Sign into your bot Gmail once on your residential Chrome profile:
       ./.venv/Scripts/python.exe scripts/meet_relay_worker.py --login
  4. Start listening for jobs from Azure:
       ./.venv/Scripts/python.exe scripts/meet_relay_worker.py
"""

import argparse
import logging
import os
import secrets
import signal
import socket
import sys
import threading
import time
from pathlib import Path
from typing import Optional

import httpx

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.config import settings  # noqa: E402
from app.services.meet_runner import MeetBotRunner, _cleanup_stale_profile_locks  # noqa: E402

logger = logging.getLogger("decisionlens.meet_relay")


class HttpRelayEventSink:
    """Streams MeetBotRunner status, telemetry, and live transcripts over HTTPS to Azure."""

    def __init__(
        self,
        client: httpx.Client,
        base_url: str,
        relay_token: str,
        job_id: int,
        worker_id: str,
    ):
        self.client = client
        self.base_url = base_url.rstrip("/")
        self.relay_token = relay_token
        self.job_id = job_id
        self.worker_id = worker_id
        self._lock = threading.Lock()
        self._last_stop_poll = 0.0
        self._cached_stop = False

    def _post_event(self, payload: dict) -> bool:
        url = f"{self.base_url}/api/bot/relay/jobs/{self.job_id}/event"
        with self._lock:
            resp = self.client.post(
                url,
                json={"worker_id": self.worker_id, **payload},
                headers={"X-Meet-Relay-Token": self.relay_token},
                timeout=15.0,
            )
            resp.raise_for_status()
            data = resp.json()
            self._last_stop_poll = time.monotonic()
            self._cached_stop = bool(data.get("should_stop"))
            return self._cached_stop

    def update_status(self, new_status: str, note: Optional[str] = None) -> bool:
        return self._post_event(
            {
                "event_type": "status",
                "status": new_status,
                "note": note,
            }
        )

    def record_progress(
        self,
        note: str,
        increment_chunk: bool = False,
        pending_chunks: int = 0,
        buffered_seconds: int = 0,
    ) -> bool:
        return self._post_event(
            {
                "event_type": "progress",
                "note": note,
                "increment_chunk": bool(increment_chunk),
                "pending_chunks": int(pending_chunks),
                "buffered_seconds": int(buffered_seconds),
            }
        )

    def ingest_transcript(
        self,
        text: str,
        speaker: str,
        allow_completed: bool = False,
        increment_chunk: bool = False,
    ) -> bool:
        return self._post_event(
            {
                "event_type": "transcript",
                "text": text,
                "speaker": speaker,
                "allow_completed": bool(allow_completed),
                "increment_chunk": bool(increment_chunk),
            }
        )

    def should_stop(self, pending_chunks: int = 0, buffered_seconds: int = 0) -> bool:
        if self._cached_stop:
            return True
        now = time.monotonic()
        if (now - self._last_stop_poll) < 2.0:
            return False
        return self._post_event(
            {
                "event_type": "heartbeat",
                "pending_chunks": int(pending_chunks),
                "buffered_seconds": int(buffered_seconds),
            }
        )

    def mark_job_done(self, ok: bool, error_message: Optional[str] = None) -> None:
        self._post_event(
            {
                "event_type": "complete" if ok else "failed",
                "error_message": error_message,
                "note": error_message,
            }
        )


def _open_login_profile(profile_dir: Path) -> int:
    """Open Chrome on the persistent relay profile so the user signs into Google Meet once."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed. Run: pip install playwright && playwright install chromium")
        return 1

    profile_dir.mkdir(parents=True, exist_ok=True)
    _cleanup_stale_profile_locks(profile_dir)
    with sync_playwright() as p:
        opts = {
            "user_data_dir": str(profile_dir),
            "headless": False,
            "ignore_default_args": ["--enable-automation"],
            "args": [
                "--disable-blink-features=AutomationControlled",
                "--no-sandbox",
                "--disable-dev-shm-usage",
            ],
        }
        try:
            ctx = p.chromium.launch_persistent_context(**opts, channel="chrome")
        except Exception:
            ctx = p.chromium.launch_persistent_context(**opts)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto("https://meet.google.com/", wait_until="domcontentloaded", timeout=30000)
            print("\n============================================================")
            print("1. Sign into your Bot Google account in the opened browser window.")
            print("2. Verify you see 'New meeting' / signed-in avatar on meet.google.com.")
            print("3. Return here and press ENTER to save this profile for future Meet calls...")
            print("============================================================\n")
            input("Press ENTER when sign-in is complete: ")
        finally:
            ctx.close()
    return 0


def run_relay_loop(
    server_url: str,
    relay_token: str,
    worker_id: str,
    headless: bool = False,
    poll_interval: float = 3.0,
) -> int:
    """Poll the deployed DecisionLens server and execute claimed Meet jobs locally."""
    base_url = server_url.strip().rstrip("/")
    profile_dir = settings.storage_path / "meet_relay_profile"
    profile_dir.mkdir(parents=True, exist_ok=True)

    stop_requested = threading.Event()
    active_runner: Optional[MeetBotRunner] = None

    def _handle_sig(_signum, _frame):
        print("\n[Relay] Shutting down gracefully...")
        stop_requested.set()
        if active_runner is not None:
            active_runner.stop()

    signal.signal(signal.SIGINT, _handle_sig)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, _handle_sig)

    print(f"[Relay] Worker '{worker_id}' connecting to {base_url}")
    print(f"[Relay] Persistent Chrome profile: {profile_dir}")
    print("[Relay] Keep this terminal open — clicking 'Send Bot' on the web app will launch Meet here.\n")

    last_warn = ""
    with httpx.Client(timeout=20.0) as client:
        while not stop_requested.is_set():
            try:
                resp = client.post(
                    f"{base_url}/api/bot/relay/claim",
                    json={"worker_id": worker_id},
                    headers={"X-Meet-Relay-Token": relay_token},
                    timeout=15.0,
                )
                if resp.status_code in (403, 503):
                    msg = f"Server returned {resp.status_code}: {resp.text[:160]}"
                    if msg != last_warn:
                        print(f"[Relay WARNING] {msg}")
                        last_warn = msg
                    stop_requested.wait(5.0)
                    continue
                resp.raise_for_status()
                if last_warn:
                    print("[Relay] Connected cleanly to server.")
                last_warn = ""
                job = (resp.json() or {}).get("job")
            except Exception as exc:
                msg = f"Connection poll error: {exc}"
                if msg != last_warn:
                    print(f"[Relay WARNING] {msg}")
                    last_warn = msg
                stop_requested.wait(5.0)
                continue

            if not job:
                stop_requested.wait(poll_interval)
                continue

            print(
                f"[Relay] Claimed job #{job['job_id']} (session #{job['session_id']}) -> {job['meet_url']}"
            )
            sink = HttpRelayEventSink(
                client=client,
                base_url=base_url,
                relay_token=relay_token,
                job_id=job["job_id"],
                worker_id=worker_id,
            )
            runner = MeetBotRunner(
                session_id=job["session_id"],
                meet_url=job["meet_url"],
                bot_name=job.get("bot_name") or "DecisionLens Bot",
                language=job.get("language") or "en",
                headless=headless,
                event_sink=sink,
                profile_dir=profile_dir,
                prefer_chrome_channel=True,
                skip_env_cookies=True,
            )
            active_runner = runner
            try:
                runner._run_loop()
                sink.mark_job_done(ok=True)
                print(f"[Relay] Finished job #{job['job_id']} cleanly.\n")
            except Exception as exc:
                logger.exception("Relay job #%s failed: %s", job["job_id"], exc)
                try:
                    sink.mark_job_done(ok=False, error_message=str(exc))
                except Exception:
                    pass
            finally:
                active_runner = None
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(
        description="DecisionLens Residential Meet Bot Relay Worker"
    )
    parser.add_argument(
        "--server",
        default=os.environ.get("MEET_BOT_RELAY_URL", "http://127.0.0.1:8000"),
        help="DecisionLens backend/frontend base URL (e.g. https://your-app.azurewebsites.net)",
    )
    parser.add_argument(
        "--token",
        default=os.environ.get("MEET_BOT_RELAY_TOKEN", "")
        or (getattr(settings, "meet_bot_relay_token", "") or ""),
        help="Shared MEET_BOT_RELAY_TOKEN configured on both Azure and this PC",
    )
    parser.add_argument(
        "--worker-id",
        default=f"{socket.gethostname()}-{os.getpid()}",
        help="Human-friendly identifier for this relay worker",
    )
    parser.add_argument(
        "--headless",
        action="store_true",
        help="Run Chrome headless locally (default shows Chrome window for trusted Google sessions)",
    )
    parser.add_argument(
        "--login",
        action="store_true",
        help="Open Chrome on storage/meet_relay_profile so you can sign into Google Meet once",
    )
    parser.add_argument(
        "--generate-token",
        action="store_true",
        help="Print a new random MEET_BOT_RELAY_TOKEN secret and exit",
    )
    args = parser.parse_args()

    if args.generate_token:
        tok = secrets.token_urlsafe(24)
        print(f"\nMEET_BOT_RELAY_TOKEN={tok}\n")
        print("Add this exact value to Azure App Service environment variables AND backend/.env.")
        return 0

    if args.login:
        return _open_login_profile(settings.storage_path / "meet_relay_profile")

    if not args.token.strip():
        print(
            "ERROR: MEET_BOT_RELAY_TOKEN is missing.\n"
            "1) Run: ./.venv/Scripts/python.exe scripts/meet_relay_worker.py --generate-token\n"
            "2) Set MEET_BOT_RELAY_TOKEN in Azure AND backend/.env (plus MEET_BOT_RELAY_URL=https://your-site)."
        )
        return 2

    return run_relay_loop(
        server_url=args.server,
        relay_token=args.token.strip(),
        worker_id=args.worker_id,
        headless=args.headless,
    )


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    raise SystemExit(main())
