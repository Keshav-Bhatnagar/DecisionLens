import base64
import contextlib
import hashlib
import hmac
import json
import logging
import os
import queue
import struct
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Dict, List, Optional
from urllib.parse import quote, urlparse

from app.config import Settings, settings
from app.database import SessionLocal
from app.models import GoogleMeetBotSession
from app.services.audio import AzureStreamingTranscriber, get_ffmpeg_binary, transcribe_pcm_array
from app.services.meeting_bot import ingest_speech_chunk

STEALTH_INIT_JS = """
(() => {
  try {
    Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
  } catch (_) {}
})();
"""


def _build_headless_user_agent() -> str:
    """Return a Chromium UA aligned with the runtime OS platform to avoid platform-mismatch bot blocks."""
    if sys.platform.startswith("linux"):
        return (
            "Mozilla/5.0 (X11; Linux x86_64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    if sys.platform == "darwin":
        return (
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    return (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    )


def generate_totp_code(secret_b32: str, for_time: Optional[float] = None) -> str:
    """Compute 6-digit RFC 6238 SHA-1 TOTP code using pure Python stdlib (no extra packages)."""
    clean_secret = secret_b32.strip().replace(" ", "").replace("-", "").upper()
    if not clean_secret:
        raise ValueError("Empty TOTP secret")
    pad_len = (-len(clean_secret)) % 8
    key = base64.b32decode(clean_secret + ("=" * pad_len), casefold=True)
    ts = int(for_time if for_time is not None else time.time())
    counter = ts // 30
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % 1_000_000
    return f"{code_int:06d}"


def _load_meet_bot_credentials() -> tuple[str, str, str]:
    """
    Read dedicated throwaway Bot Gmail credentials from os.environ, cached settings,
    or a fresh Settings() pass over backend/.env (so edits without server restart still apply).
    """
    email = (
        os.environ.get("MEET_BOT_EMAIL", "").strip()
        or (getattr(settings, "meet_bot_email", "") or "").strip()
    )
    password = (
        os.environ.get("MEET_BOT_PASSWORD", "").strip()
        or (getattr(settings, "meet_bot_password", "") or "").strip()
    )
    totp_secret = (
        os.environ.get("MEET_BOT_TOTP_SECRET", "").strip()
        or (getattr(settings, "meet_bot_totp_secret", "") or "").strip()
    )
    if not email or not password:
        try:
            fresh = Settings()
            email = email or (getattr(fresh, "meet_bot_email", "") or "").strip()
            password = password or (getattr(fresh, "meet_bot_password", "") or "").strip()
            totp_secret = totp_secret or (getattr(fresh, "meet_bot_totp_secret", "") or "").strip()
        except Exception:
            pass
    return email, password, totp_secret


def _normalize_playwright_cookies(raw_cookies: list, drop_expired: bool = True) -> List[dict]:
    """Normalize Chrome/Playwright cookie objects and discard stale/expired cookies."""
    same_site_map = {
        "strict": "Strict",
        "lax": "Lax",
        "none": "None",
        "no_restriction": "None",
    }
    now_ts = time.time()
    cleaned: List[dict] = []
    for c in raw_cookies:
        if not isinstance(c, dict) or not c.get("name") or c.get("value") is None:
            continue
        domain = str(c.get("domain") or "").strip()
        if not domain:
            continue
        expires = c.get("expires") if "expires" in c else c.get("expirationDate")
        if drop_expired and isinstance(expires, (int, float)) and 0 < expires < (now_ts - 30):
            continue
        item: dict = {
            "name": str(c["name"]),
            "value": str(c["value"]),
            "domain": domain,
            "path": str(c.get("path") or "/"),
            "httpOnly": bool(c.get("httpOnly", False)),
            "secure": bool(c.get("secure", False)),
        }
        if isinstance(expires, (int, float)) and expires > 0:
            item["expires"] = float(expires)
        raw_ss = str(c.get("sameSite") or "").strip().lower()
        if raw_ss in same_site_map:
            item["sameSite"] = same_site_map[raw_ss]
        cleaned.append(item)
    return cleaned


def _load_meet_bot_cookies() -> List[dict]:
    """
    Resolve active (non-expired) Google/Meet session cookies from:
    1. MEET_BOT_COOKIES_B64 environment variable
    2. Pydantic settings.meet_bot_cookies_b64 (.env)
    3. Local storage/meet_bot_cookies_b64.txt file if present

    Returns [] if no active auth session cookie remains so expired cookies do not poison guest mode.
    """
    raw_b64 = (
        os.environ.get("MEET_BOT_COOKIES_B64", "").strip()
        or (getattr(settings, "meet_bot_cookies_b64", "") or "").strip()
    )
    if not raw_b64:
        cookie_file = settings.storage_path / "meet_bot_cookies_b64.txt"
        if cookie_file.exists():
            try:
                raw_b64 = cookie_file.read_text(encoding="utf-8").strip()
            except Exception as exc:
                logger.warning("Could not read meet_bot_cookies_b64.txt: %s", exc)
                raw_b64 = ""

    if not raw_b64:
        return []

    try:
        decoded = base64.b64decode(raw_b64).decode("utf-8")
        parsed = json.loads(decoded)
        if isinstance(parsed, list):
            valid = _normalize_playwright_cookies(parsed, drop_expired=True)
            auth_names = {"SID", "__Secure-1PSID", "__Secure-3PSID"}
            if any(c.get("name") in auth_names for c in valid):
                return valid
            logger.info("Meet cookies exist (%d items) but contain no active Google SID/__Secure-1PSID session cookie.", len(valid))
    except Exception as exc:
        logger.warning("Failed to decode/parse MEET_BOT_COOKIES_B64: %s", exc)
    return []


def _format_prejoin_failure_note(
    headless: bool,
    cookies_count: int,
    page_url: str,
    guest_blocked: bool,
    has_credentials: bool = False,
    auth_detail: str = "",
    bot_email: str = "",
) -> str:
    """Return an honest, actionable status note tailored to local vs cloud-headless execution."""
    invite_hint = (
        f"Invite '{bot_email}' with active MEET_BOT_COOKIES_B64 (or set Workspace Host Controls -> Open)"
        if bot_email
        else "Configure active MEET_BOT_COOKIES_B64 or set Workspace Host Controls -> Open"
    )
    if not headless:
        if auth_detail:
            return f"{auth_detail} ({invite_hint}.)"
        if guest_blocked:
            return (
                f"Guest access blocked by Meet — {invite_hint}, or sign in once in the opened browser window."
            )
        return "Please sign in once in the opened browser window if Google requires login."

    if auth_detail:
        if cookies_count == 0:
            participant_part = f" for '{bot_email}' (participant invite)" if bot_email else ""
            return (
                f"{auth_detail} Google blocks fresh password logins from cloud IPs and unsigned guests on personal Open calls. "
                f"Click 'Share Meet Tab Audio' below (works immediately without login) or set MEET_BOT_COOKIES_B64{participant_part}."
            )
        return f"{auth_detail} Click 'Share Meet Tab Audio' below or refresh stale MEET_BOT_COOKIES_B64."

    on_google_login = "accounts.google.com" in (page_url or "").lower()
    if cookies_count == 0 and not has_credentials:
        if guest_blocked or on_google_login:
            return (
                "Meet blocked guest entry from cloud server — personal @gmail.com hosts require signed-in Google cookies (MEET_BOT_COOKIES_B64). "
                "Click 'Share Meet Tab Audio' below for instant capture."
            )
        return (
            "Cloud bot could not reach Meet pre-join — click 'Share Meet Tab Audio' below for instant capture."
        )

    if guest_blocked or on_google_login:
        prefix = (
            f"Loaded {cookies_count} cookies from MEET_BOT_COOKIES_B64, but Google requested verification (cookies may be stale or Meet restricted guest entry)."
            if cookies_count > 0
            else "Google Meet blocked unsigned cloud entry."
        )
        return f"{prefix} Click 'Share Meet Tab Audio' below or {invite_hint}."
    return f"Could not reach Meet join button — click 'Share Meet Tab Audio' below or {invite_hint}."


def should_attempt_credential_fallback(
    joined_clicked: bool,
    guest_blocked: bool,
    page_url: str,
    has_credentials: bool,
) -> bool:
    """Only fall back to accounts.google.com credentials when guest/open join could not succeed."""
    if joined_clicked or not has_credentials:
        return False
    return bool(guest_blocked or "accounts.google.com" in (page_url or "").lower())


def _should_clear_profile_cookies(
    loaded_cookies: list,
    has_credentials: bool,
    use_guest_temp: bool,
    recorded_email: str,
    bot_email: str,
) -> bool:
    """Never wipe explicitly loaded MEET_BOT_COOKIES_B64 when bot credentials are also set."""
    if loaded_cookies or use_guest_temp or not has_credentials:
        return False
    return (recorded_email or "").strip().lower() != (bot_email or "").strip().lower()


def _cleanup_stale_profile_locks(profile_dir: Path) -> None:
    """Remove stale Chromium lockfiles left behind by crashed processes or container restarts."""
    for name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile"):
        lock_path = profile_dir / name
        try:
            if lock_path.is_symlink() or lock_path.exists():
                lock_path.unlink(missing_ok=True)
        except OSError:
            pass


def _describe_page_screen(page) -> str:
    """Return sanitized host/path + visible heading for actionable Google auth diagnostics."""
    parsed_u = urlparse(page.url or "")
    safe_loc = f"{parsed_u.netloc}{parsed_u.path}"[:90] if parsed_u.netloc else "unknown"
    heading_txt = ""
    try:
        h1 = page.locator("h1").first
        if h1.count() > 0 and h1.is_visible():
            heading_txt = (h1.inner_text() or "").strip()[:60]
    except Exception:
        pass
    return f"{safe_loc}{f' · {heading_txt}' if heading_txt else ''}"


def _attempt_google_account_signin(
    page,
    email: str,
    password: str,
    totp_secret: str = "",
    continue_url: str = "",
    status_cb=None,
) -> tuple[bool, str]:
    """
    Attempt automated sign-in into accounts.google.com using dedicated Bot Gmail env credentials.
    Handles Google Account Chooser, /confirmidentifier ('Verify it's you' -> Next), direct
    ServiceLogin fallback, and stops cleanly on CAPTCHA/2FA challenges.
    Returns (signed_in_ok, failure_detail).
    """
    if not email or not password:
        return False, ""

    try:
        if "accounts.google.com" not in (page.url or "").lower():
            sign_in_link = page.locator(
                "a:has-text('Sign in'), button:has-text('Sign in'), [role='button']:has-text('Sign in')"
            ).first
            if sign_in_link.count() > 0 and sign_in_link.is_visible():
                sign_in_link.click()
                page.wait_for_timeout(2000)

        if "accounts.google.com" not in (page.url or "").lower() and continue_url:
            if status_cb:
                status_cb("connecting", "Opening Google account login...")
            login_url = f"https://accounts.google.com/ServiceLogin?continue={quote(continue_url, safe='')}"
            page.goto(login_url, wait_until="domcontentloaded", timeout=15000)
            page.wait_for_timeout(600)

        cur_url_low = (page.url or "").lower()
        if "meet.google.com" in cur_url_low and "accounts.google.com" not in cur_url_low:
            return True, ""
        if "accounts.google.com" not in cur_url_low:
            return False, ""

        # Step 0: Handle Google Account Chooser if prior sessions are listed
        email_input = page.locator("input[type='email'], #identifierId").first
        pwd_input = page.locator("input[type='password'], input[name='Passwd']").first
        if (email_input.count() == 0 or not email_input.is_visible()) and (
            pwd_input.count() == 0 or not pwd_input.is_visible()
        ):
            listed_acct = page.locator(f"[data-identifier='{email}']").first
            if listed_acct.count() > 0 and listed_acct.is_visible():
                listed_acct.click()
                page.wait_for_timeout(800)
            else:
                use_another = page.locator("text=/Use another account|Add another account/i").first
                if use_another.count() > 0 and use_another.is_visible():
                    use_another.click()
                    page.wait_for_timeout(600)

        cur_url_low = (page.url or "").lower()
        if "meet.google.com" in cur_url_low and "accounts.google.com" not in cur_url_low:
            return True, ""

        # Step 1: Email entry OR /v3/signin/confirmidentifier ('Verify it’s you' -> Next button)
        if pwd_input.count() == 0 or not pwd_input.is_visible():
            next_btn = page.locator("#identifierNext button, #identifierNext, button:has-text('Next')").first
            step1_deadline = time.monotonic() + 6.0
            did_submit_identifier = False
            while time.monotonic() < step1_deadline:
                cur_url_low = (page.url or "").lower()
                if "meet.google.com" in cur_url_low and "accounts.google.com" not in cur_url_low:
                    return True, ""
                if pwd_input.count() > 0 and pwd_input.is_visible():
                    did_submit_identifier = True
                    break
                if email_input.count() > 0 and email_input.is_visible():
                    if status_cb:
                        status_cb("connecting", "Submitting bot email...")
                    email_input.fill(email)
                    next_btn.click()
                    did_submit_identifier = True
                    break
                if "confirmidentifier" in cur_url_low or (
                    next_btn.count() > 0 and next_btn.is_visible()
                ):
                    if status_cb:
                        status_cb("connecting", "Confirming bot account verification...")
                    if next_btn.count() > 0 and next_btn.is_visible():
                        next_btn.click()
                        did_submit_identifier = True
                        break
                time.sleep(0.25)

            if not did_submit_identifier and (pwd_input.count() == 0 or not pwd_input.is_visible()):
                return False, f"Google sign-in halted before email/confirm step ({_describe_page_screen(page)})."

        # Step 2: Wait for password prompt or security/CAPTCHA gate
        challenge_loc = page.locator(
            "text=/browser or app may not be secure|Type the text you hear|CAPTCHA|Confirm you['’]re not a robot/i"
        ).first

        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline:
            cur_url_low = (page.url or "").lower()
            if "meet.google.com" in cur_url_low and "accounts.google.com" not in cur_url_low:
                return True, ""
            if pwd_input.count() > 0 and pwd_input.is_visible():
                break
            if challenge_loc.count() > 0 and challenge_loc.is_visible():
                return False, f"Google anti-bot/security challenge blocked login ({_describe_page_screen(page)})."
            time.sleep(0.25)

        if pwd_input.count() == 0 or not pwd_input.is_visible():
            return False, f"Google did not display password field ({_describe_page_screen(page)})."

        if status_cb:
            status_cb("connecting", "Submitting bot password...")
        pwd_input.fill(password)
        pwd_next = page.locator("#passwordNext button, #passwordNext, button:has-text('Next')").first
        pwd_next.click()

        # Step 3: Monitor for redirect back to meet.google.com, TOTP, onboarding prompts, or security challenges
        challenge_post_loc = page.locator(
            "text=/browser or app may not be secure|Type the text you hear|Verify it['’]s you|CAPTCHA|Confirm you['’]re not a robot/i"
        ).first
        onboarding_dismiss_labels = (
            "Not now",
            "No thanks",
            "Skip",
            "I agree",
            "Done",
            "Confirm",
        )
        totp_submitted = False
        auth_deadline = time.monotonic() + 20.0
        while time.monotonic() < auth_deadline:
            cur_url = (page.url or "").lower()
            if "meet.google.com" in cur_url and "accounts.google.com" not in cur_url:
                return True, ""

            if challenge_post_loc.count() > 0 and challenge_post_loc.is_visible():
                return False, f"Google security/CAPTCHA verification paused automatic login ({_describe_page_screen(page)})."

            bad_pwd = page.locator("text=/Wrong password|Couldn['’]t sign you in|Couldn['’]t find your Google Account/i").first
            if bad_pwd.count() > 0 and bad_pwd.is_visible():
                return False, "Dedicated bot Gmail email/password was rejected by Google."

            totp_input = page.locator("input[name='totpPin'], #totpPin").first
            if not totp_submitted and totp_input.count() > 0 and totp_input.is_visible():
                if not totp_secret:
                    return False, "Google requested Authenticator 6-digit code (set MEET_BOT_TOTP_SECRET)."
                if status_cb:
                    status_cb("connecting", "Submitting 2FA Authenticator code...")
                totp_input.fill(generate_totp_code(totp_secret))
                totp_next = page.locator("#totpNext button, #totpNext, button:has-text('Next')").first
                if totp_next.count() > 0:
                    totp_next.click()
                    totp_submitted = True
                    time.sleep(0.8)
                    continue

            phone_challenge = page.locator(
                "text=/Check your|Tap Yes on your phone|2-Step Verification|Get a verification code|Confirm it['’]s you/i"
            ).first
            if phone_challenge.count() > 0 and phone_challenge.is_visible():
                if totp_secret and page.locator("button:has-text('Try another way')").count() > 0 and not totp_submitted:
                    try:
                        page.locator("button:has-text('Try another way')").first.click()
                        time.sleep(0.6)
                        auth_app_opt = page.locator("text=/Authenticator|verification code/i").first
                        if auth_app_opt.count() > 0 and auth_app_opt.is_visible():
                            auth_app_opt.click()
                            time.sleep(0.6)
                            continue
                    except Exception:
                        pass
                return False, "Google requested phone/2FA verification — approve once in browser or set MEET_BOT_TOTP_SECRET."

            # Dismiss benign post-password prompts on new accounts (Passkey / "Not now" / Recovery "Skip" / "Done")
            dismissed_onboarding = False
            for lbl in onboarding_dismiss_labels:
                btn = page.locator(
                    f"button:has-text('{lbl}'), [role='button']:has-text('{lbl}')"
                ).first
                try:
                    if btn.count() > 0 and btn.is_visible():
                        btn.click()
                        dismissed_onboarding = True
                        time.sleep(0.6)
                        break
                except Exception:
                    pass
            if dismissed_onboarding:
                continue

            time.sleep(0.35)

        if "meet.google.com" in (page.url or "").lower() and "accounts.google.com" not in (page.url or "").lower():
            return True, ""

        return False, f"Google sign-in paused before redirect ({_describe_page_screen(page)}) — use Share Meet Tab Audio below."
    except Exception as exc:
        screen = ""
        try:
            screen = _describe_page_screen(page)
        except Exception:
            screen = "unknown"
        logger.warning("Automated Google bot sign-in did not complete (%s): %s", screen, exc)
        return False, f"Google sign-in paused on {screen} ({type(exc).__name__})."


def _click_meet_prejoin_prompts(page, bot_name: str, timeout_sec: float = 15.0) -> tuple[bool, bool, str]:
    """
    Poll Meet pre-join screen for up to timeout_sec to clear cookie/media banners,
    fill guest bot name, and click Join/Ask to join on both button and role=button elements.
    Returns (joined_clicked, guest_blocked, last_join_label).
    """
    deadline = time.monotonic() + timeout_sec
    dismiss_labels = (
        "Accept all",
        "Reject all",
        "I agree",
        "Continue without microphone and camera",
        "Continue without microphone",
        "Got it",
        "Dismiss",
    )
    join_labels = ("Ask to join", "Join now", "Switch here", "Ready to join", "Join")

    while time.monotonic() < deadline:
        # 1. Clear cookie consent or mic/camera prompts first
        for label in dismiss_labels:
            loc = page.locator(f"button:has-text('{label}'), [role='button']:has-text('{label}')").first
            try:
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    time.sleep(0.5)
            except Exception:
                pass

        # 2. Mute mic & camera before joining
        for media_label in ("Turn off microphone", "Turn off camera"):
            media_btn = page.locator(f"[aria-label*='{media_label}' i]").first
            try:
                if media_btn.count() > 0 and media_btn.is_visible():
                    media_btn.click()
                    time.sleep(0.3)
            except Exception:
                pass

        # 3. Fill guest display name if prompted (only when empty or different to avoid resetting React state)
        name_input = page.locator("input[aria-label*='Your name' i], input[placeholder*='name' i]").first
        try:
            if name_input.count() > 0 and name_input.is_visible():
                current_val = (name_input.input_value() or "").strip()
                if current_val != bot_name:
                    name_input.fill(bot_name)
                    time.sleep(0.35)
        except Exception:
            pass

        # 4. Attempt click on Ask to join / Join now / Join (verify enabled before returning success)
        for join_label in join_labels:
            join_btn = page.locator(
                f"button:has-text('{join_label}'), [role='button']:has-text('{join_label}')"
            ).first
            try:
                if join_btn.count() > 0 and join_btn.is_visible():
                    aria_disabled = (join_btn.get_attribute("aria-disabled") or "").lower() == "true"
                    if not aria_disabled and join_btn.is_enabled():
                        join_btn.click()
                        return True, False, join_label
            except Exception:
                pass

        # Stop polling early if Google explicitly rejected guest join or redirected to Google Account Sign-In
        cur_url = (page.url or "").lower()
        if "accounts.google.com" in cur_url:
            return False, True, ""

        blocked_loc = page.locator(
            "text=/You can't join|You cannot join|aren't allowed to join|You must sign in|Sign in to continue|Sign in to join/i"
        ).first
        try:
            if blocked_loc.count() > 0 and blocked_loc.is_visible():
                return False, True, ""
        except Exception:
            pass

        time.sleep(0.5)

    # Do not confuse a benign top-header 'Sign in' link with a sign-in block if guest name input was active
    sign_in_prompt = page.locator(
        "text=/Sign in to join|You must sign in|You can't join|Sign in with a Google Account/i"
    ).first
    sign_in_btn = page.locator("button:has-text('Sign in'), [role='button']:has-text('Sign in')").first
    has_name_box = False
    try:
        ni = page.locator("input[aria-label*='Your name' i], input[placeholder*='name' i]").first
        has_name_box = ni.count() > 0 and ni.is_visible()
    except Exception:
        pass
    blocked = False
    try:
        explicit_block = sign_in_prompt.count() > 0 and sign_in_prompt.is_visible()
        header_or_cta_signin = (not has_name_box) and sign_in_btn.count() > 0 and sign_in_btn.is_visible()
        blocked = bool(explicit_block or header_or_cta_signin)
    except Exception:
        pass
    return False, blocked, ""


def _is_teams_url(url: str) -> bool:
    """Return True if the meeting URL points to Microsoft Teams Web."""
    low = (url or "").lower()
    return "teams.microsoft.com" in low or "teams.live.com" in low


def _click_teams_prejoin_prompts(page, bot_name: str, timeout_sec: float = 15.0) -> tuple[bool, bool, str]:
    """
    Poll Microsoft Teams Web pre-join screen to choose browser mode, mute mic/camera,
    fill guest name, and click Join now.
    Returns (joined_clicked, guest_blocked, last_join_label).
    """
    deadline = time.monotonic() + timeout_sec
    dismiss_labels = (
        "Continue on this browser",
        "Join on the web instead",
        "Use web app",
        "Continue without audio or video",
        "Dismiss",
        "Accept",
    )

    while time.monotonic() < deadline:
        for label in dismiss_labels:
            loc = page.locator(f"button:has-text('{label}'), a:has-text('{label}'), [role='button']:has-text('{label}')").first
            try:
                if loc.count() > 0 and loc.is_visible():
                    loc.click()
                    time.sleep(0.6)
            except Exception:
                pass

        for media_sel in (
            "[data-tid='toggle-mute'][aria-pressed='true']",
            "[aria-label*='Mute microphone' i]",
            "[aria-label*='Turn camera off' i]",
        ):
            media_btn = page.locator(media_sel).first
            try:
                if media_btn.count() > 0 and media_btn.is_visible():
                    media_btn.click()
                    time.sleep(0.25)
            except Exception:
                pass

        name_input = page.locator(
            "input[data-tid='prejoin-display-name-input'], input[placeholder*='Type your name' i], input[aria-label*='Type your name' i]"
        ).first
        try:
            if name_input.count() > 0 and name_input.is_visible():
                if (name_input.input_value() or "").strip() != bot_name:
                    name_input.fill(bot_name)
                    time.sleep(0.35)
        except Exception:
            pass

        join_btn = page.locator(
            "button[data-tid='prejoin-join-button'], button:has-text('Join now'), button:has-text('Join meeting'), button:has-text('Join as a guest'), [role='button']:has-text('Join now')"
        ).first
        try:
            if join_btn.count() > 0 and join_btn.is_visible():
                aria_disabled = (join_btn.get_attribute("aria-disabled") or "").lower() == "true"
                if not aria_disabled and join_btn.is_enabled():
                    join_btn.click()
                    return True, False, "Join now"
        except Exception:
            pass

        blocked_loc = page.locator(
            "text=/Sign in to join|You need to sign in|We couldn't connect you|This meeting is only for/i"
        ).first
        try:
            if blocked_loc.count() > 0 and blocked_loc.is_visible():
                return False, True, ""
        except Exception:
            pass

        time.sleep(0.5)

    return False, False, ""


logger = logging.getLogger("decisionlens.meet_runner")

# JavaScript injected before Google Meet loads to capture incoming WebRTC remote audio
WEBRTC_AUDIO_HOOK_JS = """
(() => {
  if (window.__dlAudioHookInstalled) return;
  window.__dlAudioHookInstalled = true;

  const AudioCtx = window.AudioContext || window.webkitAudioContext;
  let ctx = null;
  let dest = null;
  let recorder = null;
  const attachedTrackIds = new Set();
  const speakerCounts = {};

  function detectActiveMeetSpeaker() {
    try {
      // Google Meet renders participant tiles with data-participant-id and active-speaker / audio-level indicators
      const tiles = document.querySelectorAll('[data-participant-id], [data-requested-participant-id]');
      const unmutedNames = [];
      for (const tile of tiles) {
        const nameEl =
          tile.querySelector('[data-self-name]') ||
          tile.querySelector('.zWGUib, .XEazBc, .cS7aqe, span[dir="auto"]');
        let name = (nameEl && nameEl.textContent || '').trim();
        if (name.length >= 2 && name.length % 2 === 0) {
          const half = name.slice(0, name.length / 2);
          if (half === name.slice(name.length / 2)) name = half;
        }
        const isSelfOrBot = !name || name.length >= 60 || /\\(you\\)|^you$|decisionlens/i.test(name);
        // Check for unmuted / active speaking indicator inside the tile
        const speakingEl = tile.querySelector('[aria-label*="speaking" i], [data-is-speaking="true"], .IisKdb');
        const hasAudioBars = tile.querySelector('[jscontroller][aria-hidden="true"] div[style*="height"]');
        if ((speakingEl || hasAudioBars) && !isSelfOrBot) {
          return name;
        }
        const isMuted = Boolean(tile.querySelector('[aria-label*="muted" i], [data-is-muted="true"]'));
        if (!isMuted && !isSelfOrBot) {
          unmutedNames.push(name);
        }
      }
      if (unmutedNames.length === 1) {
        return unmutedNames[0];
      }
      // Fallback: check Google Meet live caption speaker label if captions happen to be visible
      const capSpeakers = document.querySelectorAll('.NWpY1d, .zs7s8d');
      if (capSpeakers.length > 0) {
        const last = (capSpeakers[capSpeakers.length - 1].textContent || '').trim();
        if (last && last.length < 60) return last;
      }
    } catch (_) {}
    return '';
  }

  setInterval(() => {
    const spk = detectActiveMeetSpeaker();
    if (spk) {
      speakerCounts[spk] = (speakerCounts[spk] || 0) + 1;
    }
  }, 600);

  function consumeTopSpeaker() {
    let best = '';
    let bestCount = 0;
    for (const [name, cnt] of Object.entries(speakerCounts)) {
      if (cnt > bestCount) {
        best = name;
        bestCount = cnt;
      }
      delete speakerCounts[name];
    }
    return best || 'Meeting Audio';
  }
  window.__dlConsumeTopSpeaker = consumeTopSpeaker;

  let mixerGain = null;
  let pcmProcessor = null;
  let silentGain = null;
  let pcmBuffers = [];
  let accumulatedSamples = 0;

  function encodeBytesToBase64(bytes) {
    let binary = '';
    const chunkSize = 0x8000;
    for (let i = 0; i < bytes.length; i += chunkSize) {
      binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
    }
    return btoa(binary);
  }

  let lastSampleRate = 48000;

  const trackedObjects = [];
  window.__dlDiag = { pcCount: 0, trackCount: 0, liveTracks: 0, mutedTracks: 0, framesRead: 0, pcmChunks: 0, lastRms: 0, lastError: '' };

  setInterval(() => {
    let live = 0;
    let muted = 0;
    for (const t of trackedObjects) {
      if (t.readyState === 'live') {
        if (t.muted) muted += 1;
        else live += 1;
      }
    }
    window.__dlDiag.liveTracks = live;
    window.__dlDiag.mutedTracks = muted;
  }, 1000);

  function flushPcmChunk(force = false) {
    if (accumulatedSamples === 0) return;
    const srcRate = (ctx && ctx.sampleRate) || lastSampleRate || 48000;
    const targetMinSamples = srcRate * 5; // 5-second live chunks
    if (!force && accumulatedSamples < targetMinSamples) return;

    const totalLen = accumulatedSamples;
    const merged = new Float32Array(totalLen);
    let offset = 0;
    for (const buf of pcmBuffers) {
      merged.set(buf, offset);
      offset += buf.length;
    }
    pcmBuffers = [];
    accumulatedSamples = 0;

    // Downsample from srcRate (e.g. 48000) to 16000 Hz Int16 PCM
    const dstRate = 16000;
    const ratio = srcRate / dstRate;
    const outLen = Math.floor(merged.length / ratio);
    if (outLen < 1600) return;

    const int16 = new Int16Array(outLen);
    let sumSq = 0;
    for (let i = 0; i < outLen; i++) {
      const sample = Math.max(-1, Math.min(1, merged[Math.floor(i * ratio)]));
      sumSq += sample * sample;
      int16[i] = sample < 0 ? sample * 0x8000 : sample * 0x7fff;
    }
    const rms = Math.sqrt(sumSq / outLen);
    const speaker = consumeTopSpeaker();
    window.__dlDiag.pcmChunks += 1;
    window.__dlDiag.lastRms = Number(rms.toFixed(5));

    console.log('[DecisionLens Bot] PCM chunk samples=' + outLen + ' rms=' + rms.toFixed(5) + ' rate=' + srcRate + ' speaker=' + speaker);
    if (rms < 0.0005) {
      if (typeof window.__dl_onBotProgress === 'function') {
        window.__dl_onBotProgress('Audio connected (' + attachedTrackIds.size + ' track(s), silence RMS ' + rms.toFixed(4) + ') — waiting for audible speech...', false);
      }
      return; // Skip pure digital silence
    }

    if (typeof window.__dl_onBotProgress === 'function') {
      window.__dl_onBotProgress('Audio detected (RMS ' + rms.toFixed(3) + ') · Transcribing via faster-whisper...', true);
    }
    if (typeof window.__dl_onPcmChunk === 'function') {
      window.__dl_onPcmChunk(encodeBytesToBase64(new Uint8Array(int16.buffer)), speaker);
    }
  }

  function pushPcmSamples(float32Samples, sampleRate) {
    if (!float32Samples || float32Samples.length === 0) return;
    lastSampleRate = sampleRate || 48000;
    pcmBuffers.push(float32Samples);
    accumulatedSamples += float32Samples.length;
    flushPcmChunk(false);
  }

  function ensureRecorder() {
    if (!ctx) {
      ctx = new AudioCtx();
      mixerGain = ctx.createGain();
      mixerGain.gain.value = 1.0;

      pcmProcessor = ctx.createScriptProcessor(4096, 1, 1);
      pcmProcessor.onaudioprocess = (evt) => {
        const input = evt.inputBuffer.getChannelData(0);
        if (!input || input.length === 0) return;
        pushPcmSamples(new Float32Array(input), ctx.sampleRate);
      };

      silentGain = ctx.createGain();
      silentGain.gain.value = 0.0001;

      mixerGain.connect(pcmProcessor);
      pcmProcessor.connect(silentGain);
      silentGain.connect(ctx.destination);
    }
    if (ctx.state === 'suspended') {
      ctx.resume().catch(() => {});
    }
  }

  function extractWebmHeader(u8) {
    // Matroska Cluster tag: 0x1F 0x43 0xB6 0x75
    for (let i = 0; i + 3 < u8.length; i++) {
      if (u8[i] === 0x1f && u8[i + 1] === 0x43 && u8[i + 2] === 0xb6 && u8[i + 3] === 0x75) {
        return i > 0 ? u8.slice(0, i) : null;
      }
    }
    return null;
  }

  function uint8ToB64(u8) {
    let binary = '';
    const step = 0x8000;
    for (let i = 0; i < u8.length; i += step) {
      binary += String.fromCharCode.apply(null, u8.subarray(i, i + step));
    }
    return btoa(binary);
  }

  function attachTrack(track) {
    if (!track || track.kind !== 'audio' || attachedTrackIds.has(track.id)) return;
    attachedTrackIds.add(track.id);
    trackedObjects.push(track);
    window.__dlDiag.trackCount = attachedTrackIds.size;

    try {
      const mimeType = MediaRecorder.isTypeSupported('audio/webm;codecs=opus')
        ? 'audio/webm;codecs=opus'
        : (MediaRecorder.isTypeSupported('audio/webm') ? 'audio/webm' : '');
      const stream = new MediaStream([track]);

      // Chromium requires an active audio sink + AudioContext decode for WebRTC MediaRecorder
      const sinkAudio = document.createElement('audio');
      sinkAudio.srcObject = stream;
      sinkAudio.volume = 1.0;
      sinkAudio.autoplay = true;
      sinkAudio.style.display = 'none';
      if (document.documentElement) {
        document.documentElement.appendChild(sinkAudio);
      }
      sinkAudio.play().catch(() => {});

      let usedScriptProc = false;
      try {
        if (AudioCtx) {
          if (!ctx) ctx = new AudioCtx();
          if (ctx.state === 'suspended') ctx.resume().catch(() => {});
          const srcNode = ctx.createMediaStreamSource(stream);
          if (typeof ctx.createScriptProcessor === 'function') {
            const proc = ctx.createScriptProcessor(4096, 1, 1);
            let pcmAcc = [];
            let pcmCount = 0;
            const inRate = ctx.sampleRate || 48000;
            const step = inRate / 16000;
            proc.onaudioprocess = (ev) => {
              try {
                const input = ev.inputBuffer.getChannelData(0);
                if (!input || input.length === 0) return;
                pcmAcc.push(new Float32Array(input));
                pcmCount += input.length;
                if (pcmCount >= inRate) {
                  const chunksToFlush = pcmAcc;
                  const totalIn = pcmCount;
                  pcmAcc = [];
                  pcmCount = 0;
                  setTimeout(async () => {
                    try {
                      const totalOut = Math.floor(totalIn / step);
                      const outI16 = new Int16Array(totalOut);
                      const flat = new Float32Array(totalIn);
                      let off = 0;
                      for (const arr of chunksToFlush) {
                        flat.set(arr, off);
                        off += arr.length;
                      }
                      let sumSq = 0;
                      for (let i = 0; i < totalOut; i++) {
                        const s = Math.max(-1, Math.min(1, flat[Math.floor(i * step)] || 0));
                        sumSq += s * s;
                        outI16[i] = s < 0 ? s * 0x8000 : s * 0x7fff;
                      }
                      const rms = Math.sqrt(sumSq / Math.max(1, totalOut));
                      window.__dlDiag.framesRead += 1;
                      window.__dlDiag.pcmChunks += 1;
                      if (rms > window.__dlDiag.lastRms) window.__dlDiag.lastRms = rms;
                      if (rms >= 0.0005 && typeof window.__dl_onPcmChunk === 'function') {
                        const u8 = new Uint8Array(outI16.buffer);
                        await window.__dl_onPcmChunk(uint8ToB64(u8), detectActiveMeetSpeaker());
                      }
                    } catch (err) {
                      window.__dlDiag.lastError = String(err).slice(0, 80);
                    }
                  }, 0);
                }
              } catch (_) {}
            };
            srcNode.connect(proc);
            proc.connect(ctx.destination);
            usedScriptProc = true;
          } else {
            srcNode.connect(ctx.destination);
          }
        }
      } catch (_) {}
      if (usedScriptProc) {
        return;
      }

      const rec = mimeType ? new MediaRecorder(stream, { mimeType }) : new MediaRecorder(stream);
      let trackWebmHeader = null;

      rec.onerror = (e) => {
        window.__dlDiag.lastError = String((e && e.error) || e || 'MediaRecorder error');
      };

      rec.ondataavailable = async (ev) => {
        try {
          if (!ev.data || ev.data.size === 0) return;
          const buf = new Uint8Array(await ev.data.arrayBuffer());
          window.__dlDiag.framesRead += 1;
          window.__dlDiag.pcmChunks += 1;
          const b64 = uint8ToB64(buf);
          const speaker = detectActiveMeetSpeaker();
          if (typeof window.__dl_onWebmChunk === 'function') {
            window.__dl_onWebmChunk(b64, speaker, track.id || 'default');
          }
        } catch (err) {
          window.__dlDiag.lastError = String(err);
          console.warn('[DecisionLens Bot] MediaRecorder chunk error:', err);
        }
      };

      rec.start(2500);
      window.__dlActiveRecorders = window.__dlActiveRecorders || [];
      window.__dlActiveRecorders.push(rec);

      track.addEventListener('ended', () => {
        try {
          if (rec.state !== 'inactive') rec.stop();
          sinkAudio.srcObject = null;
          sinkAudio.remove();
        } catch (_) {}
      });

      console.log('[DecisionLens Bot] Attached remote audio track via MediaRecorder:', track.id, mimeType || 'default');
      if (typeof window.__dl_onBotProgress === 'function') {
        window.__dl_onBotProgress('Audio connected (' + attachedTrackIds.size + ' track(s)) — recording speech...', false);
      }
    } catch (err) {
      window.__dlDiag.lastError = String(err);
      console.warn('[DecisionLens Bot] Failed to attach MediaRecorder to track:', err);
    }
  }

  const OrigRTCPC = window.RTCPeerConnection;
  window.__dlPeerConnections = window.__dlPeerConnections || [];
  if (OrigRTCPC) {
    window.RTCPeerConnection = function (...args) {
      window.__dlDiag.pcCount += 1;
      const pc = new OrigRTCPC(...args);
      window.__dlPeerConnections.push(pc);
      pc.addEventListener('track', (event) => {
        if (event.track && event.track.kind === 'audio') {
          attachTrack(event.track);
        }
      });
      return pc;
    };
    window.RTCPeerConnection.prototype = OrigRTCPC.prototype;
    Object.setPrototypeOf(window.RTCPeerConnection, OrigRTCPC);
  }

  // Fallback: also capture audio tracks from HTMLMediaElement.srcObject (play + periodic DOM scan)
  const origPlay = HTMLMediaElement.prototype.play;
  HTMLMediaElement.prototype.play = function (...args) {
    try {
      if (this.srcObject && typeof this.srcObject.getAudioTracks === 'function') {
        for (const t of this.srcObject.getAudioTracks()) {
          attachTrack(t);
        }
      }
    } catch (_) {}
    return origPlay.apply(this, args);
  };

  setInterval(async () => {
    try {
      const mediaEls = document.querySelectorAll('audio, video');
      let playingAud = 0;
      let totalAud = 0;
      for (const el of mediaEls) {
        if (el.tagName === 'AUDIO') {
          totalAud += 1;
          if (!el.paused && !el.muted && el.volume > 0) playingAud += 1;
        }
        if (el.srcObject && typeof el.srcObject.getAudioTracks === 'function') {
          for (const t of el.srcObject.getAudioTracks()) {
            attachTrack(t);
          }
        }
      }
      window.__dlDiag.audTotal = totalAud;
      window.__dlDiag.audPlaying = playingAud;
      let totalPackets = 0;
      let totalEnergy = 0;
      for (const pc of (window.__dlPeerConnections || [])) {
        if (typeof pc.getReceivers === 'function') {
          for (const r of pc.getReceivers()) {
            if (r.track && r.track.kind === 'audio') {
              attachTrack(r.track);
            }
          }
        }
        if (typeof pc.getStats === 'function') {
          const stats = await pc.getStats();
          stats.forEach((report) => {
            if (report.type === 'inbound-rtp' && (report.kind === 'audio' || report.mediaType === 'audio')) {
              totalPackets += report.packetsReceived || 0;
              totalEnergy += report.totalAudioEnergy || 0;
            }
          });
        }
      }
      window.__dlDiag.rtpPackets = totalPackets;
      window.__dlDiag.rtpEnergy = totalEnergy;
    } catch (_) {}
  }, 2000);

  window.__dlResumeAudio = () => {
    try {
      if (ctx && ctx.state === 'suspended') {
        ctx.resume().catch(() => {});
      }
    } catch (_) {}
  };

  window.__dlFlushAudio = () => {
    try {
      const recs = window.__dlActiveRecorders || [];
      for (const r of recs) {
        if (r && r.state === 'recording' && typeof r.requestData === 'function') {
          r.requestData();
        }
      }
    } catch (_) {}
  };
})();
"""


class MeetBotRunner:
    """Manages a persistent Playwright Chromium session that joins Google Meet and captures raw WebRTC audio."""

    def __init__(
        self,
        session_id: int,
        meet_url: str,
        bot_name: str = "DecisionLens Bot",
        language: str = "en",
        headless: bool = False,
        event_sink=None,
        profile_dir: Optional[Path] = None,
        prefer_chrome_channel: bool = False,
        skip_env_cookies: bool = False,
    ):
        self.session_id = session_id
        self.meet_url = meet_url
        self.bot_name = bot_name
        self.language = language if language in ("en", "hi") else "en"
        self.headless = headless
        self.event_sink = event_sink
        self.profile_dir = profile_dir
        self.prefer_chrome_channel = prefer_chrome_channel
        self.skip_env_cookies = skip_env_cookies
        self.stop_event = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._tx_lock = threading.Lock()
        self._last_rms = 0.0
        self._max_rms = 0.0
        self._last_err = ""
        self._last_bytes = 0
        self._max_bytes = 0
        self._last_webrtc_audio_at = 0.0
        self._loopback_chunks = 0
        self._active_speaker = ""
        self._active_speaker_at = 0.0
        self._consent_announced = False
        self._webrtc_q: queue.Queue = queue.Queue(maxsize=240)
        self._webrtc_worker_started = False
        self._thread: Optional[threading.Thread] = None
        self._track_webm_buffers: Dict[str, bytearray] = {}
        self._track_decoded_sec: Dict[str, float] = {}
        self._track_pending_bytes: Dict[str, int] = {}
        self._track_last_decode_at: Dict[str, float] = {}
        self._track_last_speaker: Dict[str, str] = {}
        self._last_prompt: str = ""
        self._last_transcript_tail: str = ""
        self._is_transcribing: bool = False
        self._azure_stream: Optional[AzureStreamingTranscriber] = None
        self._azure_failed: bool = False
        self._azure_lock = threading.Lock()
        self._fallback_pcm_chunks: List[Any] = []
        self._fallback_pcm_samples: int = 0
        self._fallback_last_speaker: str = "Meeting Audio"

    def start(self) -> None:
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"meet-bot-{self.session_id}",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self.stop_event.set()

    def _announce_consent_in_chat(self, page) -> None:
        """Post a one-time DPDP/privacy consent notice in Google Meet chat after admission."""
        if self._consent_announced:
            return
        try:
            leave_btn = page.locator("[aria-label*='Leave call' i]").first
            if leave_btn.count() == 0 or not leave_btn.is_visible():
                return

            chat_input = page.locator(
                "textarea[aria-label*='Send a message' i], textarea[placeholder*='message' i]"
            ).first
            if chat_input.count() == 0 or not chat_input.is_visible():
                chat_btn = page.locator(
                    "button[aria-label*='Chat with everyone' i], button[aria-label*='chat' i]"
                ).first
                if chat_btn.count() > 0 and chat_btn.is_visible():
                    chat_btn.click()
                    page.wait_for_timeout(400)

            chat_input = page.locator(
                "textarea[aria-label*='Send a message' i], textarea[placeholder*='message' i]"
            ).first
            if chat_input.count() > 0 and chat_input.is_visible():
                notice = (
                    f"{self.bot_name} has joined to audit meeting takeaways and surface missing gaps. "
                    "Audio transcription is active (DPDP PII redaction enabled)."
                )
                chat_input.fill(notice)
                chat_input.press("Enter")
                self._consent_announced = True
                logger.info("Posted Meet consent announcement for session=%s", self.session_id)
        except Exception as exc:
            logger.debug("Meet consent chat announcement skipped (session=%s): %s", self.session_id, exc)

    def _announce_leaving_in_chat(self, page) -> None:
        """Post a polite goodbye notice in Google Meet chat before the bot disconnects."""
        try:
            leave_btn = page.locator("[aria-label*='Leave call' i]").first
            if leave_btn.count() == 0 or not leave_btn.is_visible():
                return

            chat_input = page.locator(
                "textarea[aria-label*='Send a message' i], textarea[placeholder*='message' i]"
            ).first
            if chat_input.count() == 0 or not chat_input.is_visible():
                chat_btn = page.locator(
                    "button[aria-label*='Chat with everyone' i], button[aria-label*='chat' i]"
                ).first
                if chat_btn.count() > 0 and chat_btn.is_visible():
                    chat_btn.click()
                    page.wait_for_timeout(300)

            chat_input = page.locator(
                "textarea[aria-label*='Send a message' i], textarea[placeholder*='message' i]"
            ).first
            if chat_input.count() > 0 and chat_input.is_visible():
                notice = (
                    f"{self.bot_name} is leaving the meeting. "
                    "Captured audio has been transcribed and saved to DecisionLens."
                )
                chat_input.fill(notice)
                chat_input.press("Enter")
                page.wait_for_timeout(300)
                logger.info("Posted Meet leaving announcement for session=%s", self.session_id)
        except Exception as exc:
            logger.debug("Meet leaving chat announcement skipped (session=%s): %s", self.session_id, exc)

    def _update_status(self, new_status: str, note: Optional[str] = None) -> None:
        if self.event_sink is not None:
            try:
                if self.event_sink.update_status(new_status, note):
                    self.stop()
            except Exception as exc:
                logger.warning("Remote sink status update failed for session=%s: %s", self.session_id, exc)
            return

        db = SessionLocal()
        try:
            sess = db.get(GoogleMeetBotSession, self.session_id)
            if sess:
                sess.status = new_status
                if note:
                    meta = dict(sess.metadata_json or {})
                    meta["runner_note"] = note
                    sess.metadata_json = meta
                db.commit()
        except Exception as exc:
            logger.warning("Failed to update session %s status: %s", self.session_id, exc)
        finally:
            db.close()

    def _record_progress(self, note: str, increment_chunk: bool = False) -> None:
        if self.event_sink is not None:
            try:
                pending, buffered = self.get_pending_stats()
                if self.event_sink.record_progress(note, increment_chunk, pending, buffered):
                    self.stop()
            except Exception as exc:
                logger.debug("Remote sink progress update failed for session=%s: %s", self.session_id, exc)
            return

        db = SessionLocal()
        try:
            sess = db.get(GoogleMeetBotSession, self.session_id)
            if sess and sess.status not in ("completed", "failed"):
                meta = dict(sess.metadata_json or {})
                meta["runner_note"] = note
                if increment_chunk:
                    meta["audio_chunks_received"] = int(meta.get("audio_chunks_received") or 0) + 1
                sess.metadata_json = meta
                db.commit()
        except Exception as exc:
            logger.debug("Progress update failed for session=%s: %s", self.session_id, exc)
        finally:
            db.close()

    def _emit_transcript_chunk(
        self,
        clean_text: str,
        speaker: str,
        allow_completed: bool,
        progress_note: Optional[str] = None,
        increment_on_sink: bool = False,
    ) -> None:
        """Persist finalized speech text to local DB or stream cleanly to remote relay sink."""
        spk = (speaker or "Meeting Audio").strip() or "Meeting Audio"
        if self.event_sink is not None:
            try:
                if self.event_sink.ingest_transcript(
                    clean_text,
                    spk,
                    allow_completed=allow_completed,
                    increment_chunk=increment_on_sink,
                ):
                    self.stop()
            except Exception as exc:
                logger.warning("Remote sink transcript push failed for session=%s: %s", self.session_id, exc)
            return

        db = SessionLocal()
        try:
            sess = db.get(GoogleMeetBotSession, self.session_id)
            if sess and (allow_completed or sess.status not in ("completed", "failed")):
                ingest_speech_chunk(
                    db=db,
                    session=sess,
                    text=clean_text,
                    speaker=spk,
                )
                if progress_note:
                    self._record_progress(progress_note, increment_chunk=increment_on_sink)
        finally:
            db.close()

    def _is_remotely_stopped(self) -> bool:
        """Check whether the server session ended/failed (e.g. user clicked End Call & Analyze)."""
        if self.event_sink is not None:
            try:
                pending, buffered = self.get_pending_stats()
                return bool(self.event_sink.should_stop(pending, buffered))
            except Exception:
                return False

        db = SessionLocal()
        try:
            sess = db.get(GoogleMeetBotSession, self.session_id)
            return bool(not sess or sess.status in ("completed", "failed"))
        finally:
            db.close()

    @staticmethod
    def _trim_overlap(prev_tail: str, new_text: str) -> str:
        """Remove repeated boundary words caused by overlapping audio windows."""
        if not prev_tail or not new_text:
            return new_text
        import re

        def _norm(w: str) -> str:
            return re.sub(r"[^\w']", "", w.lower())

        prev_words = prev_tail.split()
        new_words = new_text.split()
        if not prev_words or not new_words:
            return new_text

        max_k = min(14, len(prev_words), len(new_words))
        for k in range(max_k, 1, -1):
            if [_norm(w) for w in prev_words[-k:]] == [_norm(w) for w in new_words[:k]]:
                return " ".join(new_words[k:]).strip()
        if len(new_words[0]) >= 5 and _norm(prev_words[-1]) == _norm(new_words[0]):
            return " ".join(new_words[1:]).strip()
        return new_text

    def _on_azure_recognized(self, text: str, allow_completed: bool = True) -> None:
        """Persist finalized Azure AI Speech sentence immediately with active speaker attribution."""
        clean = (text or "").strip()
        if not clean:
            return
        spk_name = (
            self._active_speaker
            if (self._active_speaker and time.monotonic() - self._active_speaker_at < 12.0)
            else "Meeting Audio"
        )
        print(
            f"[MeetBot] session={self.session_id} src=AzureSTT speaker={spk_name!r} -> {clean[:120]!r}",
            flush=True,
        )
        self._emit_transcript_chunk(
            clean_text=clean,
            speaker=spk_name,
            allow_completed=allow_completed,
            progress_note=f"Azure STT: {clean[:60]}...",
            increment_on_sink=True,
        )

    def _on_azure_stream_error(self, msg: str) -> None:
        self._last_err = (msg or "")[:80]
        self._azure_failed = True

    def _get_azure_stream(self) -> Optional[AzureStreamingTranscriber]:
        """Lazily initialize Azure AI Speech continuous stream when configured."""
        if self._azure_failed or not settings.azure_speech_key or not settings.azure_speech_region:
            return None
        with self._azure_lock:
            if self._azure_stream is not None and self._azure_stream.is_alive:
                return self._azure_stream
            if self._azure_failed:
                return None
            try:
                self._azure_stream = AzureStreamingTranscriber(
                    language=self.language,
                    on_text=self._on_azure_recognized,
                    on_error=self._on_azure_stream_error,
                )
                logger.info(
                    "Azure AI Speech continuous streaming active for session=%s (region=%s)",
                    self.session_id,
                    settings.azure_speech_region,
                )
                return self._azure_stream
            except Exception as exc:
                self._azure_failed = True
                logger.warning("Azure AI Speech unavailable, falling back to Whisper/REST: %s", exc)
                return None

    def _ingest_pcm_audio(
        self,
        audio_float32,
        speaker: str = "Meeting Audio",
        source_label: str = "WebRTC",
        allow_completed: bool = False,
    ) -> None:
        """Compute RMS, stream to Azure AI Speech (if configured) or transcribe via REST/Whisper."""
        import numpy as np

        if len(audio_float32) < 1600:
            return
        rms = float(np.sqrt(np.mean(np.square(audio_float32))))
        self._last_rms = rms if rms >= 0.0005 else max(self._last_rms * 0.5, rms)
        if rms > self._max_rms:
            self._max_rms = rms

        azure_stream = self._get_azure_stream()
        if azure_stream is not None and azure_stream.is_alive:
            if rms >= 0.0005:
                self._record_progress(f"{source_label} → Azure STT streaming (RMS {rms:.4f})...")
            azure_stream.push_pcm(audio_float32)
            return

        if rms < 0.0005 and self._fallback_pcm_samples == 0:
            return

        # Batch 1s chunks into ~3s windows for REST / Whisper fallback transcription
        if speaker and speaker.strip() and speaker.strip() != "Meeting Audio":
            self._fallback_last_speaker = speaker.strip()
        self._fallback_pcm_chunks.append(audio_float32)
        self._fallback_pcm_samples += len(audio_float32)
        if not allow_completed and self._fallback_pcm_samples < 48000:
            return

        batch_audio = (
            np.concatenate(self._fallback_pcm_chunks)
            if len(self._fallback_pcm_chunks) > 1
            else self._fallback_pcm_chunks[0]
        )
        self._fallback_pcm_chunks = []
        self._fallback_pcm_samples = 0
        speaker = self._fallback_last_speaker or speaker

        self._record_progress(
            f"{source_label} audio detected (RMS {rms:.4f}) · Transcribing...",
            increment_chunk=True,
        )

        clean = ""
        with self._tx_lock:
            self._is_transcribing = True
            try:
                transcript = transcribe_pcm_array(
                    audio_float32=batch_audio,
                    language=self.language,
                    initial_prompt=self._last_prompt or None,
                )
                clean = (transcript or "").strip()
                clean = self._trim_overlap(self._last_transcript_tail, clean)
                if clean:
                    self._last_prompt = (self._last_prompt + " " + clean).strip()[-400:]
                    self._last_transcript_tail = clean
            except Exception as exc:
                self._last_err = f"tx: {str(exc)[:60]}"
                logger.warning("Fallback PCM transcription error: %s", exc)
            finally:
                self._is_transcribing = False
        print(
            f"[MeetBot] session={self.session_id} src={source_label} rms={rms:.5f} speaker={speaker!r} -> {clean[:120]!r}",
            flush=True,
        )
        noise_markers = {"[no audible speech]", "(no audible speech)", "[silence]", "(silence)"}
        if clean and clean.lower() not in noise_markers:
            self._emit_transcript_chunk(
                clean_text=clean,
                speaker=speaker,
                allow_completed=allow_completed,
                progress_note=f"Transcribed live speech ({len(clean)} chars)...",
                increment_on_sink=False,
            )

    def _linux_pulse_loopback_loop(self) -> None:
        """Capture headless Chromium audio on Linux via PulseAudio virtual_speaker.monitor + ffmpeg."""
        import subprocess
        import numpy as np

        ffmpeg_bin = get_ffmpeg_binary()
        if not ffmpeg_bin:
            return
        cmd = [
            ffmpeg_bin,
            "-nostdin",
            "-loglevel",
            "error",
            "-f",
            "pulse",
            "-i",
            "virtual_speaker.monitor",
            "-ac",
            "1",
            "-ar",
            "16000",
            "-f",
            "s16le",
            "-",
        ]
        proc = None
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
            bytes_per_3sec = 16000 * 2 * 3  # 16kHz mono s16le * 3s = 96,000 bytes
            while not self.stop_event.is_set():
                if proc.stdout is None:
                    break
                raw = proc.stdout.read(bytes_per_3sec)
                if not raw:
                    break
                if len(raw) < 3200:
                    continue
                self._loopback_chunks += 1
                if time.monotonic() - self._last_webrtc_audio_at < 10.0:
                    continue
                chunk = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
                spk_name = (
                    self._active_speaker
                    if (self._active_speaker and time.monotonic() - self._active_speaker_at < 10.0)
                    else "Meeting Audio"
                )
                self._ingest_pcm_audio(chunk, speaker=spk_name, source_label="PulseLoopback")
        except Exception as exc:
            logger.debug("Linux PulseAudio loopback unavailable for session=%s: %s", self.session_id, exc)
        finally:
            if proc is not None:
                try:
                    proc.terminate()
                    proc.wait(timeout=2)
                except Exception:
                    try:
                        proc.kill()
                    except Exception:
                        pass

    def _loopback_capture_loop(self) -> None:
        """Fallback OS speaker loopback capture (Windows WASAPI or Linux PulseAudio monitor)."""
        if sys.platform.startswith("linux"):
            self._linux_pulse_loopback_loop()
            return
        if os.name != "nt":
            return
        com_inited = False
        try:
            import ctypes

            ctypes.windll.ole32.CoInitialize(None)
            com_inited = True
        except Exception:
            pass

        try:
            import queue
            import numpy as np
            import soundcard as sc

            spk = sc.default_speaker()
            if not spk:
                return
            mic = sc.get_microphone(id=str(spk.name), include_loopback=True)
            if not mic:
                return
            print(f"[MeetBot] session={self.session_id} WASAPI loopback active on {spk.name!r}", flush=True)

            audio_q: "queue.Queue[Optional[np.ndarray]]" = queue.Queue(maxsize=30)

            def _worker() -> None:
                buf = []
                while True:
                    item = audio_q.get()
                    if item is None:
                        break
                    buf.append(item)
                    if len(buf) < 3:
                        continue
                    chunk = np.concatenate(buf)
                    buf = []
                    self._loopback_chunks += 1
                    if time.monotonic() - self._last_webrtc_audio_at < 10.0:
                        continue
                    spk_name = (
                        self._active_speaker
                        if (self._active_speaker and time.monotonic() - self._active_speaker_at < 10.0)
                        else "Meeting Audio"
                    )
                    self._ingest_pcm_audio(chunk, speaker=spk_name, source_label="Loopback")
                if buf and not self.stop_event.is_set():
                    chunk = np.concatenate(buf)
                    spk_name = (
                        self._active_speaker
                        if (self._active_speaker and time.monotonic() - self._active_speaker_at < 10.0)
                        else "Meeting Audio"
                    )
                    self._ingest_pcm_audio(chunk, speaker=spk_name, source_label="Loopback")

            worker_t = threading.Thread(
                target=_worker,
                name=f"meet-loopback-worker-{self.session_id}",
                daemon=True,
            )
            worker_t.start()

            with mic.recorder(samplerate=16000, channels=1) as rec:
                while not self.stop_event.is_set():
                    # Continuous 1s frames so Whisper latency never drops audio between 5s chunks
                    data = rec.record(numframes=16000)
                    if self.stop_event.is_set():
                        break
                    frame = np.asarray(data, dtype=np.float32).flatten()
                    try:
                        audio_q.put_nowait(frame)
                    except queue.Full:
                        try:
                            audio_q.get_nowait()
                        except queue.Empty:
                            pass
                        audio_q.put_nowait(frame)

            try:
                audio_q.put_nowait(None)
            except queue.Full:
                pass
        except Exception as exc:
            logger.debug("Loopback capture unavailable for session=%s: %s", self.session_id, exc)
        finally:
            if com_inited:
                try:
                    import ctypes

                    ctypes.windll.ole32.CoUninitialize()
                except Exception:
                    pass

    def _enqueue_pcm_b64(
        self,
        b64_pcm16: str,
        speaker: str = "Meeting Audio",
    ) -> None:
        import numpy as np

        try:
            raw = base64.b64decode(b64_pcm16)
            if len(raw) < 3200:
                return
            audio_float32 = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768.0
            self._last_bytes = len(raw)
            if len(raw) > self._max_bytes:
                self._max_bytes = len(raw)
            self._last_webrtc_audio_at = time.monotonic()
            threading.Thread(
                target=self._ingest_pcm_audio,
                args=(audio_float32, speaker, "WebRTC-PCM", False),
                daemon=True,
            ).start()
        except Exception as exc:
            self._last_err = f"pcm_enq: {str(exc)[:60]}"
            logger.debug("PCM chunk ingest error: %s", exc)

    def _enqueue_webrtc_chunk(
        self,
        b64_webm: str,
        speaker: str = "Meeting Audio",
        track_id: str = "default",
    ) -> None:
        if not self._webrtc_worker_started:
            self._webrtc_worker_started = True
            threading.Thread(target=self._webrtc_worker_loop, daemon=True).start()
        try:
            self._webrtc_q.put_nowait((b64_webm, speaker, track_id))
        except queue.Full:
            logger.warning("[MeetBot %s] WebRTC audio queue full; dropping oldest chunk", self.session_id)
            try:
                self._webrtc_q.get_nowait()
                self._webrtc_q.put_nowait((b64_webm, speaker, track_id))
            except Exception:
                pass

    def _webrtc_worker_loop(self) -> None:
        while not self.stop_event.is_set():
            try:
                b64_webm, speaker, track_id = self._webrtc_q.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._transcribe_chunk(b64_webm, speaker, track_id=track_id)
            except Exception as exc:
                logger.warning("[MeetBot %s] WebRTC worker error: %s", self.session_id, exc)
            finally:
                self._webrtc_q.task_done()

    def _flush_all_tracks(self, allow_completed: bool = False) -> None:
        """Force-transcribe any remaining buffered WebRTC audio across all tracks."""
        for tid in list(self._track_webm_buffers.keys()):
            if self._track_pending_bytes.get(tid, 0) > 0:
                spk = self._track_last_speaker.get(tid) or "Meeting Audio"
                self._transcribe_chunk(
                    "",
                    speaker=spk,
                    track_id=tid,
                    force_flush=True,
                    allow_completed=allow_completed,
                )

    def _transcribe_chunk(
        self,
        b64_webm: str,
        speaker: str = "Meeting Audio",
        track_id: str = "default",
        force_flush: bool = False,
        allow_completed: bool = False,
    ) -> None:
        if not b64_webm and not force_flush:
            return
        tmp_path: Optional[Path] = None
        try:
            import subprocess
            import numpy as np

            if b64_webm:
                raw_bytes = base64.b64decode(b64_webm)
                self._last_bytes = len(raw_bytes)
                if len(raw_bytes) > self._max_bytes:
                    self._max_bytes = len(raw_bytes)
                buf = self._track_webm_buffers.setdefault(track_id, bytearray())
                buf.extend(raw_bytes)
                self._track_pending_bytes[track_id] = self._track_pending_bytes.get(track_id, 0) + len(raw_bytes)
            else:
                buf = self._track_webm_buffers.get(track_id)
                if not buf:
                    return

            now = time.monotonic()
            last_at = self._track_last_decode_at.setdefault(track_id, now)
            pending_bytes = self._track_pending_bytes.get(track_id, 0)
            decoded_sec = self._track_decoded_sec.get(track_id, 0.0)
            elapsed = now - last_at

            prev_speaker = self._track_last_speaker.get(track_id, "")
            norm_speaker = (speaker or "Meeting Audio").strip()
            speaker_changed = (
                bool(prev_speaker)
                and prev_speaker != "Meeting Audio"
                and norm_speaker != "Meeting Audio"
                and norm_speaker != prev_speaker
            )
            if norm_speaker != "Meeting Audio" or not prev_speaker:
                self._track_last_speaker[track_id] = norm_speaker

            azure_active = bool(
                not self._azure_failed
                and settings.azure_speech_key
                and settings.azure_speech_region
            )
            # With Azure continuous streaming, push PCM every ~3s with zero overlap;
            # with local Whisper, batch into 120s windows (or 20s speaker turns).
            if not force_flush:
                if azure_active:
                    if elapsed < 3.0 and pending_bytes < 8000:
                        return
                else:
                    ready_2min = elapsed >= 120.0 or pending_bytes >= 360000
                    ready_speaker_turn = speaker_changed and elapsed >= 20.0
                    if not (ready_2min or ready_speaker_turn):
                        return
                    if ready_speaker_turn and prev_speaker:
                        speaker = prev_speaker
                if len(buf) < 4000:
                    return

            with tempfile.NamedTemporaryFile(suffix=".webm", delete=False) as tmp:
                tmp.write(buf)
                tmp_path = Path(tmp.name)

            ffmpeg_bin = get_ffmpeg_binary()
            if not ffmpeg_bin:
                self._last_err = "ffmpeg not found"
                return

            overlap_sec = 0.0 if azure_active else 2.0
            seek_sec = max(0.0, decoded_sec - overlap_sec)
            cmd = [ffmpeg_bin, "-nostdin", "-threads", "0", "-i", str(tmp_path)]
            if seek_sec > 0.05:
                cmd.extend(["-ss", f"{seek_sec:.3f}"])
            cmd.extend(["-f", "s16le", "-ac", "1", "-acodec", "pcm_s16le", "-ar", "16000", "-"])

            proc = subprocess.run(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=45,
            )
            if proc.returncode != 0 or not proc.stdout:
                err_msg = proc.stderr.decode("utf-8", errors="ignore")[-160:].strip()
                self._last_err = f"ffmpeg rc={proc.returncode}: {err_msg[:80]}"
                print(
                    f"[MeetBot] FFmpeg decode failed session={self.session_id} rc={proc.returncode}: {err_msg}",
                    flush=True,
                )
                return

            audio_float32 = np.frombuffer(proc.stdout, dtype=np.int16).astype(np.float32) / 32768.0
            new_dur = len(audio_float32) / 16000.0
            if not force_flush and new_dur < 2.0:
                return
            if len(audio_float32) < 1600:
                self._last_err = f"short pcm ({len(audio_float32)})"
                return

            self._track_decoded_sec[track_id] = seek_sec + new_dur
            self._track_pending_bytes[track_id] = 0
            self._track_last_decode_at[track_id] = now

            self._last_err = ""
            rms = float(np.sqrt(np.mean(np.square(audio_float32))))
            if rms >= 0.0005:
                self._last_webrtc_audio_at = time.monotonic()
            self._ingest_pcm_audio(
                audio_float32,
                speaker=speaker,
                source_label="WebRTC",
                allow_completed=allow_completed,
            )
        except Exception as exc:
            print(f"[MeetBot] WebM transcription error session={self.session_id}: {exc}", flush=True)
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass

    def _run_loop(self) -> None:
        try:
            from playwright.sync_api import sync_playwright
        except ImportError:
            logger.error("Playwright is not installed in this Python environment.")
            self._update_status("failed", "Playwright not installed on backend.")
            return

        loaded_cookies = [] if self.skip_env_cookies else _load_meet_bot_cookies()
        bot_email, bot_password, bot_totp = _load_meet_bot_credentials()
        has_credentials = bool(bot_email and bot_password)
        use_guest_temp = (
            self.headless
            and self.profile_dir is None
            and not loaded_cookies
            and not has_credentials
        )

        if self.profile_dir is not None:
            profile_ctx = contextlib.nullcontext(self.profile_dir)
        elif use_guest_temp:
            profile_ctx = tempfile.TemporaryDirectory(prefix="meet_bot_guest_")
        else:
            profile_ctx = contextlib.nullcontext(settings.storage_path / "meet_bot_profile")

        self._update_status(
            "connecting",
            "Launching browser to join Microsoft Teams..."
            if _is_teams_url(self.meet_url)
            else "Launching browser to join Google Meet...",
        )

        try:
            with profile_ctx as raw_profile_dir, sync_playwright() as p:
                profile_dir = Path(raw_profile_dir)
                profile_dir.mkdir(parents=True, exist_ok=True)
                _cleanup_stale_profile_locks(profile_dir)
                launch_args = [
                    "--use-fake-ui-for-media-stream",
                    "--use-fake-device-for-media-stream",
                    "--autoplay-policy=no-user-gesture-required",
                    "--disable-blink-features=AutomationControlled",
                    "--no-sandbox",
                    "--disable-setuid-sandbox",
                    "--disable-dev-shm-usage",
                    "--disable-gpu",
                    "--disable-extensions",
                    "--disable-background-networking",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-sync",
                    "--password-store=basic",
                    "--no-first-run",
                    "--no-default-browser-check",
                ]
                context_kwargs = {
                    "user_data_dir": str(profile_dir),
                    "headless": self.headless,
                    "timeout": 20000,
                    "viewport": {"width": 1280, "height": 800},
                    "locale": "en-US",
                    "args": launch_args,
                    "ignore_default_args": ["--enable-automation"],
                    "permissions": ["microphone", "camera"],
                }
                if sys.platform.startswith("linux"):
                    context_kwargs["env"] = {
                        **os.environ,
                        "DBUS_SESSION_BUS_ADDRESS": "disabled:",
                    }
                if self.headless:
                    context_kwargs["user_agent"] = _build_headless_user_agent()
                if self.prefer_chrome_channel and not self.headless:
                    try:
                        context = p.chromium.launch_persistent_context(**context_kwargs, channel="chrome")
                    except Exception:
                        context = p.chromium.launch_persistent_context(**context_kwargs)
                else:
                    context = p.chromium.launch_persistent_context(**context_kwargs)
                auth_marker_file = profile_dir / ".dl_auth_email"
                recorded_email = ""
                if not loaded_cookies and not self.skip_env_cookies and has_credentials and not use_guest_temp:
                    try:
                        if auth_marker_file.exists():
                            recorded_email = auth_marker_file.read_text(encoding="utf-8").strip().lower()
                    except OSError:
                        pass
                if not self.skip_env_cookies and _should_clear_profile_cookies(
                    loaded_cookies=loaded_cookies,
                    has_credentials=has_credentials,
                    use_guest_temp=use_guest_temp,
                    recorded_email=recorded_email,
                    bot_email=bot_email,
                ):
                    # Clear stale/manual browser session cookies only when not injecting MEET_BOT_COOKIES_B64
                    try:
                        context.clear_cookies()
                    except Exception as clr_exc:
                        logger.debug("Could not clear old cookies: %s", clr_exc)
                if loaded_cookies:
                    try:
                        context.add_cookies(loaded_cookies)
                        logger.info("Loaded %d active Meet bot cookies into Playwright context", len(loaded_cookies))
                    except Exception as cookie_exc:
                        logger.warning("Failed to load Meet bot cookies: %s", cookie_exc)
                try:
                    page = context.pages[0] if context.pages else context.new_page()
                    page.on(
                        "console",
                        lambda msg: print(f"[MeetBot Browser] {msg.text}", flush=True)
                        if "[DecisionLens Bot]" in msg.text
                        else None,
                    )
                    page.add_init_script(STEALTH_INIT_JS)
                    page.add_init_script(WEBRTC_AUDIO_HOOK_JS)
                    page.expose_function(
                        "__dl_onBotProgress",
                        lambda note, inc=False: threading.Thread(
                            target=self._record_progress,
                            args=(note, bool(inc)),
                            daemon=True,
                        ).start(),
                    )
                    page.expose_function(
                        "__dl_onPcmChunk",
                        lambda b64, speaker="Meeting Audio": self._enqueue_pcm_b64(b64, speaker),
                    )
                    page.expose_function(
                        "__dl_onWebmChunk",
                        lambda b64, speaker="Meeting Audio", track_id="default": self._enqueue_webrtc_chunk(
                            b64, speaker, track_id
                        ),
                    )

                    is_teams = _is_teams_url(self.meet_url)
                    self._update_status(
                        "connecting",
                        "Navigating to Microsoft Teams..."
                        if is_teams
                        else "Navigating to Google Meet (checking guest/open access)...",
                    )
                    try:
                        page.goto(self.meet_url, wait_until="domcontentloaded", timeout=15000)
                    except Exception as goto_exc:
                        if "Timeout" in str(goto_exc):
                            logger.warning("Meet goto domcontentloaded timed out, switching to commit: %s", goto_exc)
                            page.goto(self.meet_url, wait_until="commit", timeout=18000)
                        else:
                            raise
                    if is_teams:
                        try:
                            page.locator(
                                "button:has-text('Continue on this browser'), button:has-text('Join on the web instead'), button[data-tid='prejoin-join-button'], button:has-text('Join now'), input[data-tid='prejoin-display-name-input'], input[placeholder*='Type your name' i]"
                            ).first.wait_for(state="visible", timeout=12000)
                        except Exception:
                            time.sleep(1.0)
                        joined_clicked, guest_blocked, join_label = _click_teams_prejoin_prompts(
                            page=page,
                            bot_name=self.bot_name,
                            timeout_sec=25.0,
                        )
                        auth_detail = ""
                    else:
                        try:
                            page.locator(
                                "button:has-text('Ask to join'), button:has-text('Join now'), button:has-text('Continue without microphone and camera'), button:has-text('Continue without microphone'), input[aria-label*='name' i], input[placeholder*='name' i], text=/You can't join|Sign in to join|Sign in to continue/i"
                            ).first.wait_for(state="visible", timeout=10000)
                        except Exception:
                            time.sleep(0.8)

                        # Smart Guest-First Check: Try Open/Guest join or existing session cookies FIRST.
                        # Only invoke dedicated .env credentials if Google Meet explicitly forces Sign-In.
                        joined_clicked, guest_blocked, join_label = _click_meet_prejoin_prompts(
                            page=page,
                            bot_name=self.bot_name,
                            timeout_sec=12.0 if self.headless else 5.0,
                        )
                        auth_detail = ""
                        if should_attempt_credential_fallback(
                            joined_clicked=joined_clicked,
                            guest_blocked=guest_blocked,
                            page_url=page.url or "",
                            has_credentials=has_credentials,
                        ):
                            self._update_status(
                                "connecting",
                                "Meet requires login — authenticating dedicated DecisionLens Bot Google account...",
                            )
                            signed_ok, auth_detail = _attempt_google_account_signin(
                                page=page,
                                email=bot_email,
                                password=bot_password,
                                totp_secret=bot_totp,
                                continue_url=self.meet_url,
                                status_cb=self._update_status,
                            )
                            if signed_ok:
                                try:
                                    auth_marker_file.write_text(bot_email.lower(), encoding="utf-8")
                                except OSError:
                                    pass
                                if self.meet_url.split("?")[0] not in (page.url or ""):
                                    page.goto(self.meet_url, wait_until="domcontentloaded", timeout=15000)
                                    time.sleep(1.0)
                                joined_clicked, guest_blocked, join_label = _click_meet_prejoin_prompts(
                                    page=page,
                                    bot_name=self.bot_name,
                                    timeout_sec=8.0,
                                )

                    if joined_clicked:
                        try:
                            page.evaluate("window.__dlResumeAudio && window.__dlResumeAudio()")
                        except Exception:
                            pass
                        self._update_status(
                            "active",
                            f"Clicked '{join_label}' — waiting for host admission or capturing audio.",
                        )
                    else:
                        if is_teams:
                            note_msg = (
                                "Could not reach Microsoft Teams Join button (the meeting may require Teams sign-in or timed out loading). "
                                "Ensure guest access is enabled, or click 'Share Call Tab Audio' below."
                            )
                        else:
                            note_msg = _format_prejoin_failure_note(
                                headless=self.headless,
                                cookies_count=len(loaded_cookies),
                                page_url=page.url or "",
                                guest_blocked=guest_blocked,
                                has_credentials=has_credentials,
                                auth_detail=auth_detail,
                                bot_email=bot_email,
                            )
                        logger.warning(
                            "Meet pre-join failed (session=%s headless=%s cookies=%d url=%s blocked=%s)",
                            self.session_id,
                            self.headless,
                            len(loaded_cookies),
                            page.url,
                            guest_blocked,
                        )
                        fail_status = "failed" if (self.headless and (guest_blocked or auth_detail)) else "connecting"
                        self._update_status(fail_status, note_msg)

                    # Start Windows WASAPI speaker loopback fallback thread alongside WebRTC capture
                    threading.Thread(
                        target=self._loopback_capture_loop,
                        name=f"meet-loopback-{self.session_id}",
                        daemon=True,
                    ).start()

                    # Stay in the meeting until stopped or call ends
                    meet_code = self.meet_url.rstrip("/").split("/")[-1].split("?")[0]
                    was_in_call = False
                    rejoin_attempts = 0
                    zero_pc_ticks = 0
                    loop_ticks = 0
                    while not self.stop_event.is_set():
                        if page.is_closed():
                            self._update_status("completed", "Bot browser tab closed.")
                            break
                        page.wait_for_timeout(2000)
                        loop_ticks += 1
                        if not self._consent_announced:
                            self._announce_consent_in_chat(page)
                        try:
                            leave_btn = page.locator("[aria-label*='Leave call' i]").first
                            if leave_btn.count() > 0 and leave_btn.is_visible():
                                was_in_call = True
                                zero_pc_ticks = 0
                        except Exception:
                            pass
                        try:
                            top_spk = page.evaluate(
                                "window.__dlConsumeTopSpeaker ? window.__dlConsumeTopSpeaker() : ''"
                            )
                            if isinstance(top_spk, str) and top_spk.strip() and top_spk != "Meeting Audio":
                                self._active_speaker = top_spk.strip()
                                self._active_speaker_at = time.monotonic()
                        except Exception:
                            pass
                        if loop_ticks % 2 == 0:
                            try:
                                diag = page.evaluate("window.__dlDiag || null")
                                if isinstance(diag, dict):
                                    if was_in_call and int(diag.get("pcCount", 0) or 0) == 0:
                                        zero_pc_ticks += 1
                                        if zero_pc_ticks >= 5:
                                            self._record_progress("WebRTC audio stream interrupted — monitoring for reconnect...")
                                    else:
                                        zero_pc_ticks = 0
                                if isinstance(diag, dict) and (diag.get("trackCount", 0) > 0 or diag.get("lastError") or self._last_err):
                                    combined_err = self._last_err or diag.get("lastError") or ""
                                    err_part = f" · Err: {combined_err}" if combined_err else ""
                                    rms_val = max(float(diag.get("lastRms", 0) or 0), float(self._last_rms or 0))
                                    bytes_part = f" · {self._last_bytes}B (max {self._max_bytes}B)" if self._last_bytes else ""
                                    lb_part = f" · LB={self._loopback_chunks}" if self._loopback_chunks else ""
                                    rtp_part = f" · RTP {diag.get('rtpPackets', 0)}p/E={float(diag.get('rtpEnergy', 0) or 0):.2f} · pc={diag.get('pcCount', 0)} aud={diag.get('audPlaying', 0)}/{diag.get('audTotal', 0)}{lb_part}"
                                    self._record_progress(
                                        f"Tracks: {diag.get('trackCount')} (live: {diag.get('liveTracks', 0)}, muted: {diag.get('mutedTracks', 0)}) · Frames: {diag.get('framesRead', 0)} · Chunks: {diag.get('pcmChunks')}{bytes_part} · RMS: {rms_val:.4f} (max {self._max_rms:.4f}){rtp_part}{err_part}"
                                    )
                            except Exception:
                                pass
                        # If user finished manual 2FA in visible browser on local, retry Meet join prompts once back on Meet
                        if (
                            not joined_clicked
                            and not was_in_call
                            and "meet.google.com" in (page.url or "").lower()
                            and "accounts.google.com" not in (page.url or "").lower()
                            and loop_ticks % 2 == 0
                        ):
                            j_ok, _, j_lbl = _click_meet_prejoin_prompts(
                                page=page,
                                bot_name=self.bot_name,
                                timeout_sec=1.5,
                            )
                            if j_ok:
                                joined_clicked = True
                                if has_credentials:
                                    try:
                                        auth_marker_file.write_text(bot_email.lower(), encoding="utf-8")
                                    except OSError:
                                        pass
                                self._update_status(
                                    "active",
                                    f"Clicked '{j_lbl}' — waiting for host admission or capturing audio.",
                                )
                        # Detect if Google Meet call has ended or glitched in the browser DOM
                        try:
                            blocked_loc = page.locator("text=/You can't join|You cannot join|aren't allowed to join/i").first
                            if blocked_loc.count() > 0 and blocked_loc.is_visible():
                                block_hint = (
                                    f"Add '{bot_email}' as a participant in your Meet / Calendar invite (or set Host Controls -> Open)"
                                    if bot_email
                                    else "Set Google Meet Host Controls -> Meeting access -> Open"
                                )
                                self._update_status(
                                    "failed",
                                    f"Google Meet blocked bot entry — {block_hint}, or click 'Share Meet Tab Audio' below.",
                                )
                                break
                            ended_loc = page.locator(
                                "text=/You left the meeting|You've left the call|The meeting has ended|The call ended|Your meeting has ended|Return to home screen|Returning to home screen|You've been removed|No one responded to your request|Meeting ended/i"
                            ).first
                            if ended_loc.count() > 0 and ended_loc.is_visible():
                                logger.info("Google Meet ended in browser for session=%s", self.session_id)
                                self._update_status("completed", "Google Meet call ended.")
                                break
                            if (
                                not is_teams
                                and meet_code
                                and (was_in_call or joined_clicked)
                                and "accounts.google.com" not in (page.url or "").lower()
                                and loop_ticks > 3
                                and meet_code not in (page.url or "")
                            ):
                                logger.info("Google Meet redirected away from %s for session=%s", meet_code, self.session_id)
                                self._update_status("completed", "Google Meet call ended (returned to home screen).")
                                break
                            glitch_loc = page.locator(
                                "text=/Trying to reconnect|You lost your network connection|Check your network connection|Reconnecting|Audio may be degraded/i"
                            ).first
                            if glitch_loc.count() > 0 and glitch_loc.is_visible():
                                self._record_progress("Meet network glitch detected — flushing buffered audio & waiting for reconnect...")
                                self._flush_all_tracks(allow_completed=False)
                            rejoin_btn = page.locator("button:has-text('Rejoin')").first
                            if was_in_call and rejoin_btn.count() > 0 and rejoin_btn.is_visible():
                                self._flush_all_tracks(allow_completed=False)
                                if rejoin_attempts < 3:
                                    rejoin_attempts += 1
                                    self._record_progress(f"Meet glitch/drop detected — auto-rejoining (attempt {rejoin_attempts}/3)...")
                                    rejoin_btn.click()
                                    page.wait_for_timeout(2000)
                                else:
                                    self._update_status("failed", "Repeated Meet disconnects — could not rejoin call.")
                                    break
                        except Exception:
                            pass

                        # Check if user ended session in DB (or via remote relay heartbeat)
                        if self._is_remotely_stopped():
                            break

                    # Announce leaving in Meet chat if still in call, then flush final audio
                    if was_in_call and not page.is_closed():
                        self._announce_leaving_in_chat(page)
                    try:
                        page.evaluate("window.__dlFlushAudio && window.__dlFlushAudio()")
                        page.wait_for_timeout(800)
                    except Exception:
                        pass
                    self._flush_all_tracks(allow_completed=True)
                    if self._azure_stream is not None:
                        self._azure_stream.close(timeout=5.0)
                finally:
                    try:
                        context.close()
                    except Exception:
                        pass
        except Exception as exc:
            msg = str(exc)
            if "has been closed" in msg:
                logger.info("Bot browser closed for session=%s", self.session_id)
                self._update_status("completed", "Bot browser window closed.")
            else:
                logger.exception("MeetBotRunner error for session=%s: %s", self.session_id, exc)
                self._update_status("failed", f"Bot runner error: {exc}")
        finally:
            self.stop_event.set()
            _ACTIVE_RUNNERS.pop(self.session_id, None)

    def get_pending_stats(self) -> tuple[int, int]:
        """Return (pending_chunks, buffered_seconds) currently awaiting transcription."""
        q_size = self._webrtc_q.qsize()
        pending_tracks = sum(1 for b in self._track_pending_bytes.values() if b > 0)
        pending_chunks = q_size + pending_tracks + (1 if self._is_transcribing else 0)
        now = time.monotonic()
        buffered_sec = 0
        for tid, b in list(self._track_pending_bytes.items()):
            if b > 0:
                last_at = self._track_last_decode_at.get(tid, now)
                buffered_sec = max(buffered_sec, int(max(0.0, now - last_at)))
        return pending_chunks, min(buffered_sec, 120)


_ACTIVE_RUNNERS: Dict[int, MeetBotRunner] = {}
_RUNNER_LOCK = threading.Lock()


def start_meet_bot_background(
    session_id: int,
    meet_url: str,
    bot_name: str = "DecisionLens Bot",
    language: str = "en",
) -> None:
    """Spawn a background Playwright MeetBotRunner unless running inside pytest."""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        logger.debug("Skipping live Playwright launch during pytest (session=%s).", session_id)
        return

    stale_runners = []
    with _RUNNER_LOCK:
        for active_id, active_runner in list(_ACTIVE_RUNNERS.items()):
            if active_id != session_id:
                active_runner.stop()
                stale_runners.append(active_runner)

    # Wait briefly for any previous Playwright context to release meet_bot_profile
    for stale in stale_runners:
        if stale._thread and stale._thread.is_alive():
            stale._thread.join(timeout=5.0)

    with _RUNNER_LOCK:
        if session_id in _ACTIVE_RUNNERS:
            return
        headless = (
            os.environ.get("MEET_BOT_HEADLESS", "").lower() == "true"
            or bool(getattr(settings, "meet_bot_headless", False))
        )
        runner = MeetBotRunner(
            session_id=session_id,
            meet_url=meet_url,
            bot_name=bot_name,
            language=language,
            headless=headless,
        )
        _ACTIVE_RUNNERS[session_id] = runner
        runner.start()


def get_runner_pending_stats(session_id: int) -> tuple[int, int]:
    """Return live (pending_chunks, buffered_seconds) for an active runner, or (0, 0)."""
    runner = _ACTIVE_RUNNERS.get(session_id)
    if not runner:
        return 0, 0
    return runner.get_pending_stats()


def stop_meet_bot(session_id: int, wait_timeout: float = 0.0) -> None:
    """Signal an active MeetBotRunner to flush audio and leave the meeting."""
    runner: Optional[MeetBotRunner] = None
    with _RUNNER_LOCK:
        runner = _ACTIVE_RUNNERS.get(session_id)
        if runner:
            runner.stop()
    if runner and wait_timeout > 0 and runner._thread and runner._thread.is_alive():
        runner._thread.join(timeout=wait_timeout)


def reconcile_orphaned_meet_sessions(db_session=None) -> int:
    """Mark orphaned browser 'connecting' Meet sessions as failed after server restart."""
    from sqlalchemy import select
    from sqlalchemy.orm.attributes import flag_modified
    import app.database as app_db

    owns_db = db_session is None
    db = app_db.SessionLocal() if owns_db else db_session
    updated = 0
    try:
        rows = db.scalars(
            select(GoogleMeetBotSession).where(GoogleMeetBotSession.status == "connecting")
        ).all()
        bot_email, _, _ = _load_meet_bot_credentials()
        invite_hint = (
            f" after adding '{bot_email}' as a participant"
            if bot_email
            else ""
        )
        for sess in rows:
            if sess.id in _ACTIVE_RUNNERS:
                continue
            meta = dict(sess.metadata_json or {})
            prev_note = str(meta.get("runner_note") or "")
            if "tab audio" in prev_note.lower():
                continue
            sess.status = "failed"
            meta["runner_note"] = (
                f"Bot session was interrupted on server restart ({prev_note or 'connecting'}). "
                f"Click 'Retry Send Bot'{invite_hint} or use 'Share Meet Tab Audio (1-Click)'."
            )
            sess.metadata_json = meta
            flag_modified(sess, "metadata_json")
            updated += 1
        if updated:
            db.commit()
            logger.info("Reconciled %d orphaned connecting Meet bot session(s) on startup.", updated)
        return updated
    except Exception as exc:
        logger.warning("Could not reconcile orphaned Meet sessions: %s", exc)
        return 0
    finally:
        if owns_db:
            db.close()

