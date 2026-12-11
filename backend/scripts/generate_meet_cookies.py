r"""
Generate and verify MEET_BOT_COOKIES_B64 for deployed headless Google Meet bot sessions.

Usage (run from DecisionLens/backend):
  .venv\Scripts\python.exe scripts\generate_meet_cookies.py
  .venv\Scripts\python.exe scripts\generate_meet_cookies.py --fresh
  .venv\Scripts\python.exe scripts\generate_meet_cookies.py --export-only --verify-headless
"""

import argparse
import base64
import contextlib
import json
import subprocess
import sys
import tempfile
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from app.config import settings  # noqa: E402

GOOGLE_COOKIE_DOMAINS = (
    "google.com",
    "accounts.google.com",
    "meet.google.com",
    "googleusercontent.com",
)


def _is_google_cookie(cookie: dict) -> bool:
    domain = (cookie.get("domain") or "").lstrip(".").lower()
    return any(domain == d or domain.endswith("." + d) for d in GOOGLE_COOKIE_DOMAINS)


def _normalize_cookies(cookies: list[dict]) -> list[dict]:
    cleaned: list[dict] = []
    for c in cookies:
        if not _is_google_cookie(c):
            continue
        item = {
            "name": c["name"],
            "value": c["value"],
            "domain": c["domain"],
            "path": c.get("path") or "/",
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", False)),
        }
        expires = c.get("expires")
        if isinstance(expires, (int, float)) and expires > 0:
            item["expires"] = expires
        same_site = c.get("sameSite")
        if same_site in ("Strict", "Lax", "None"):
            item["sameSite"] = same_site
        cleaned.append(item)
    return cleaned


def _copy_clipboard(value: str) -> bool:
    if sys.platform.startswith("win"):
        try:
            subprocess.run(["clip"], input=value, text=True, check=True)
            return True
        except Exception:
            return False
    return False


def _verify_headless(cookies: list[dict]) -> tuple[bool, str]:
    from playwright.sync_api import sync_playwright

    with tempfile.TemporaryDirectory(prefix="meet_verify_") as tmp_dir:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=tmp_dir,
                headless=True,
                ignore_default_args=["--enable-automation"],
                args=[
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                ],
                user_agent=(
                    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/131.0.0.0 Safari/537.36"
                ),
            )
            try:
                ctx.add_cookies(cookies)
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                page.goto("https://meet.google.com/", wait_until="domcontentloaded", timeout=25000)
                page.wait_for_timeout(3000)
                body_text = (page.inner_text("body") or "")[:1500]
                lower = body_text.lower()
                has_new_meeting = "new meeting" in lower or "enter a code" in lower
                sign_in_btn = page.locator("a:has-text('Sign in'), button:has-text('Sign in')").count()
                if has_new_meeting and sign_in_btn == 0:
                    return True, "Headless Meet loaded signed-in view ('New meeting' visible, no Sign-in wall)."
                if sign_in_btn > 0:
                    return False, "Headless Meet still shows a 'Sign in' button — cookies may be unauthenticated or expired."
                return True, f"Headless Meet loaded URL={page.url} (check manually if organization restricts guest joins)."
            finally:
                ctx.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Interactive Google Meet bot cookie exporter (MEET_BOT_COOKIES_B64)")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Clear existing storage/meet_bot_profile before launching browser sign-in",
    )
    parser.add_argument(
        "--export-only",
        action="store_true",
        help="Export cookies from existing storage/meet_bot_profile without opening a visible login browser",
    )
    parser.add_argument(
        "--verify-headless",
        action="store_true",
        help="Simulate cloud deployment by verifying the exported cookies in a clean headless browser",
    )
    parser.add_argument(
        "--no-clip",
        action="store_true",
        help="Skip copying MEET_BOT_COOKIES_B64 to clipboard",
    )
    args = parser.parse_args()

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("Playwright is not installed. Run: pip install playwright && playwright install chromium")
        return 1

    tmp_ctx = (
        tempfile.TemporaryDirectory(prefix="meet_bot_fresh_")
        if args.fresh
        else contextlib.nullcontext(settings.storage_path / "meet_bot_profile")
    )
    with tmp_ctx as raw_profile_dir:
        profile_dir = Path(raw_profile_dir)
        profile_dir.mkdir(parents=True, exist_ok=True)

        with sync_playwright() as p:
            launch_opts = {
                "user_data_dir": str(profile_dir),
                "headless": args.export_only,
                "ignore_default_args": ["--enable-automation"],
                "args": [
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                ],
            }
            if not args.export_only:
                try:
                    context = p.chromium.launch_persistent_context(**launch_opts, channel="chrome")
                except Exception:
                    context = p.chromium.launch_persistent_context(**launch_opts)
            else:
                context = p.chromium.launch_persistent_context(**launch_opts)
            try:
                page = context.pages[0] if context.pages else context.new_page()
                page.goto("https://meet.google.com/", wait_until="domcontentloaded", timeout=30000)

                if not args.export_only:
                    print("\n============================================================")
                    print("1. A Chromium browser window just opened on https://meet.google.com/")
                    print("2. Sign in with your dedicated Bot Google account (not already signed in? Click Sign in).")
                    print("3. Confirm you see 'New meeting' / 'Enter a code' on meet.google.com.")
                    print("4. Return here and press ENTER to export MEET_BOT_COOKIES_B64...")
                    print("============================================================\n")
                    input("Press ENTER once Google Meet sign-in is complete: ")

                all_cookies = context.cookies()
            finally:
                context.close()

    google_cookies = _normalize_cookies(all_cookies)
    auth_cookie_names = {c["name"] for c in google_cookies}
    has_auth = any(k in auth_cookie_names for k in ("SID", "__Secure-1PSID", "__Secure-3PSID"))

    if not google_cookies or not has_auth:
        print(
            f"\nWARNING: Only found {len(google_cookies)} Google cookies and no authenticated SID/__Secure-1PSID session cookies.\n"
            "Make sure you signed into your Bot Google account in the browser window before pressing ENTER."
        )
        return 2

    if args.verify_headless:
        print("\nVerifying exported cookies in an isolated headless Chromium session...")
        ok, msg = _verify_headless(google_cookies)
        print(f"Headless verification: {'PASS' if ok else 'FAIL'} — {msg}")
        if not ok:
            return 3

    payload = json.dumps(google_cookies, separators=(",", ":")).encode("utf-8")
    b64_token = base64.b64encode(payload).decode("ascii")

    out_file = settings.storage_path / "meet_bot_cookies_b64.txt"
    out_file.write_text(b64_token, encoding="utf-8")
    copied = False if args.no_clip else _copy_clipboard(b64_token)

    print(f"\nExported {len(google_cookies)} authenticated Google/Meet cookies.")
    print(f"Saved (gitignored) MEET_BOT_COOKIES_B64 to: {out_file.resolve()}")
    if copied:
        print("Copied MEET_BOT_COOKIES_B64 value directly to your Windows clipboard (Ctrl+V to paste).")
    print("Keep this token secret — do NOT commit it to git.")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
