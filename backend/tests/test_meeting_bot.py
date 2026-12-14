import pytest
from app.models import Decision, Folder, GoogleMeetBotSession, MeetingPrivateInput, User
from app.services.meeting_bot import (
    add_private_chat_message,
    create_or_join_bot_session,
    finish_bot_session_and_analyze,
    ingest_speech_chunk,
    validate_google_meet_url,
)
from app.services.structuring import assemble_decision_input_context


def test_validate_google_meet_url():
    valid_urls = [
        "https://meet.google.com/abc-defg-hij",
        "http://meet.google.com/abc-defg-hij",
        "meet.google.com/abc-defg-hij",
        "abc-defg-hij",
        "https://meet.google.com/xyz-uvwx-rst?authuser=0",
    ]
    for url in valid_urls:
        is_valid, norm_url, code = validate_google_meet_url(url)
        assert is_valid is True, f"Failed for {url}"
        assert "meet.google.com" in norm_url

    invalid_urls = [
        "",
        "https://zoom.us/j/123456789",
        "just random text",
    ]
    for url in invalid_urls:
        is_valid, _, _ = validate_google_meet_url(url)
        assert is_valid is False, f"Should be invalid: {url}"


def test_create_and_join_bot_session(db_session, registered_user):
    user = registered_user["user"]
    folder = Folder(name="Cloud Projects", owner_id=user.id)
    db_session.add(folder)
    db_session.commit()

    decision = Decision(
        title="PostgreSQL vs DynamoDB",
        domain="SOFTWARE",
        owner_id=user.id,
        folder_id=folder.id,
    )
    db_session.add(decision)
    db_session.commit()

    session = create_or_join_bot_session(
        db=db_session,
        decision=decision,
        meet_url="https://meet.google.com/abc-defg-hij",
        bot_name="DecisionLens Tech Bot",
    )

    assert session.id is not None
    assert session.status == "active"
    assert session.meet_url == "https://meet.google.com/abc-defg-hij"
    assert session.bot_name == "DecisionLens Tech Bot"
    assert session.private_chat_token is not None
    assert len(session.private_chat_token) > 10


def test_speech_stream_and_distraction_filtering(db_session, registered_user):
    user = registered_user["user"]
    folder = Folder(name="Tech", owner_id=user.id)
    db_session.add(folder)
    db_session.commit()

    decision = Decision(
        title="Database Migration Architecture",
        problem_statement="Should we move from MySQL to Aurora PostgreSQL for our payments workload?",
        owner_id=user.id,
        folder_id=folder.id,
    )
    db_session.add(decision)
    db_session.commit()

    session = create_or_join_bot_session(
        db=db_session,
        decision=decision,
        meet_url="https://meet.google.com/xyz-uvwx-rst",
    )

    # Ingest speech chunks: technical discussion + tangents
    ingest_speech_chunk(db_session, session, "Hey team, anyone ordering pizza or burgers for lunch?", speaker="Dan (PM)")
    ingest_speech_chunk(db_session, session, "Can everyone hear me? Is my mic working?", speaker="Sarah (DevOps)")
    ingest_speech_chunk(db_session, session, "Aurora PostgreSQL supports 15 read replicas with under 10ms replication lag.", speaker="Alex (Architect)")
    ingest_speech_chunk(db_session, session, "The peak write throughput is 8,000 IOPS on our checkout ledger.", speaker="David (Backend)")

    assert "pizza or burgers" in session.raw_transcript
    assert "8,000 IOPS" in session.raw_transcript

    # Finish meeting and analyze
    res = finish_bot_session_and_analyze(db_session, decision, session, force_mock=True)

    assert res.session.status == "completed"
    assert res.tangents_filtered_count >= 1
    assert "pizza or burgers" not in res.transcript
    assert "Aurora PostgreSQL" in res.transcript
    assert decision.transcript == res.transcript


def test_private_chat_message_and_analysis_integration(db_session, registered_user):
    user = registered_user["user"]
    folder = Folder(name="Platform", owner_id=user.id)
    db_session.add(folder)
    db_session.commit()

    decision = Decision(
        title="Microservices Cutover",
        problem_statement="Moving monolithic backend to 12 microservices on AWS EKS.",
        owner_id=user.id,
        folder_id=folder.id,
    )
    db_session.add(decision)
    db_session.commit()

    session = create_or_join_bot_session(
        db=db_session,
        decision=decision,
        meet_url="https://meet.google.com/abc-defg-hij",
    )

    # Ingest public meeting speech
    ingest_speech_chunk(db_session, session, "We have full team consensus to break into 12 microservices immediately.", speaker="VP of Engineering")

    # Participant privately tells bot about an unspoken operational blocker
    private_msg = add_private_chat_message(
        db=db_session,
        decision=decision,
        session=session,
        message="The on-call rotation currently has only 2 engineers with Kubernetes operator experience. A 12-microservice cutover will cause extreme alert fatigue and downtime.",
        author_name="Anonymous SRE",
        author_role="DevOps / SRE",
        is_anonymous=True,
        category="concern",
        impact_level="critical",
        force_mock=True,
    )

    assert private_msg.id is not None
    assert "DecisionLens Bot" in private_msg.bot_response
    assert private_msg.category == "concern"

    # Verify assemble_decision_input_context includes the private inputs
    agg_text, sources = assemble_decision_input_context(decision, db=db_session)
    assert "CONFIDENTIAL PARTICIPANT INPUTS (PRIVATE BOT CHAT)" in agg_text
    assert "Kubernetes operator experience" in agg_text
    assert "Confidential Participant Input" in sources

    # Finish meeting and run structuring
    res = finish_bot_session_and_analyze(db_session, decision, session, force_mock=True)

    assert res.private_inputs_count == 1
    assert res.structured_findings is not None
    findings = res.structured_findings

    # Check that confidential participant concerns were factored into cons
    cons_text = " ".join(findings.cons)
    assert any("kubernetes operator experience" in c.lower() or "operational" in c.lower() for c in findings.cons)


def test_meeting_bot_api_endpoints(client, registered_user):
    auth_headers = {"Authorization": f"Bearer {registered_user['token']}"}
    # Create folder and decision
    folder_resp = client.post("/api/folders", json={"name": "API Meeting Tests"}, headers=auth_headers)
    assert folder_resp.status_code == 201
    folder_id = folder_resp.json()["id"]

    dec_resp = client.post(
        "/api/decisions",
        json={"title": "Cloudflare vs AWS CloudFront", "folder_id": folder_id, "domain": "SOFTWARE"},
        headers=auth_headers,
    )
    assert dec_resp.status_code == 201
    decision_id = dec_resp.json()["id"]

    # 1. Join Google Meet
    join_resp = client.post(
        f"/api/decisions/{decision_id}/bot/join-meet",
        json={
            "meet_url": "https://meet.google.com/top-meet-ing",
            "bot_name": "DecisionLens Scribe",
            "language": "en",
        },
        headers=auth_headers,
    )
    assert join_resp.status_code == 201
    session_data = join_resp.json()
    session_id = session_data["id"]
    token = session_data["private_chat_token"]
    assert session_data["status"] == "active"
    assert session_data["meet_url"] == "https://meet.google.com/top-meet-ing"

    # 2. Stream speech
    stream_resp = client.post(
        f"/api/decisions/{decision_id}/bot/sessions/{session_id}/speech-stream",
        json={
            "speaker": "Network Architect",
            "text": "Cloudflare Workers edge compute has lower cold-start latency than AWS Lambda@Edge.",
            "timestamp": "11:05",
        },
        headers=auth_headers,
    )
    assert stream_resp.status_code == 200
    assert "Cloudflare Workers" in stream_resp.json()["raw_transcript"]

    # 3. Public participant joins private chat using invite token (No auth required!)
    invite_info_resp = client.get(f"/api/bot/invite/{token}")
    assert invite_info_resp.status_code == 200
    assert invite_info_resp.json()["decision_title"] == "Cloudflare vs AWS CloudFront"

    # Public participant sends private message to bot
    public_chat_resp = client.post(
        f"/api/bot/invite/{token}/chat?force_mock=true",
        json={
            "message": "Enterprise plan pricing with Cloudflare requires an annual minimum commitment of $60,000.",
            "author_role": "FinOps / Finance",
            "category": "fact",
            "is_anonymous": True,
        },
    )
    assert public_chat_resp.status_code == 201
    assert "DecisionLens Bot" in public_chat_resp.json()["bot_response"]

    # 4. Check private chat history
    history_resp = client.get(f"/api/bot/invite/{token}/history")
    assert history_resp.status_code == 200
    assert len(history_resp.json()) == 1
    assert history_resp.json()[0]["author_role"] == "FinOps / Finance"

    # 5. Finish meeting & analyze
    finish_resp = client.post(
        f"/api/decisions/{decision_id}/bot/sessions/{session_id}/finish-and-analyze?force_mock=true",
        headers=auth_headers,
    )
    assert finish_resp.status_code == 200
    finish_data = finish_resp.json()
    assert finish_data["session"]["status"] == "completed"
    assert finish_data["private_inputs_count"] == 1
    assert "Cloudflare Workers" in finish_data["transcript"]
    assert finish_data["structured_findings"] is not None


def test_new_meeting_invite_closes_previous_and_late_chunk_keeps_completed(db_session, registered_user):
    user = registered_user["user"]
    folder = Folder(name="Infra", owner_id=user.id)
    db_session.add(folder)
    db_session.commit()

    decision = Decision(
        title="Redis vs Memcached",
        domain="SOFTWARE",
        owner_id=user.id,
        folder_id=folder.id,
    )
    db_session.add(decision)
    db_session.commit()

    s1 = create_or_join_bot_session(
        db=db_session,
        decision=decision,
        meet_url="https://meet.google.com/aaa-bbbb-ccc",
    )
    assert s1.status == "active"

    # Inviting bot to a different Meet URL must close s1 and create a fresh session
    s2 = create_or_join_bot_session(
        db=db_session,
        decision=decision,
        meet_url="https://meet.google.com/ddd-eeee-fff",
    )
    db_session.refresh(s1)
    assert s2.id != s1.id
    assert s1.status == "completed"
    assert s1.ended_at is not None
    assert s2.status == "active"
    assert s2.meet_url == "https://meet.google.com/ddd-eeee-fff"

    # Late audio chunk arriving after s1 is completed must NOT flip s1 back to active
    ingest_speech_chunk(db_session, s1, "Final buffered sentence", speaker="Host")
    db_session.refresh(s1)
    assert s1.status == "completed"
    assert "Final buffered sentence" in s1.raw_transcript


def test_meet_runner_trim_overlap():
    from app.services.meet_runner import MeetBotRunner

    prev = "Learn all about databases in this course designed to help you"
    nxt = "designed to help you understand the complexities of database architecture"
    trimmed = MeetBotRunner._trim_overlap(prev, nxt)
    assert trimmed == "understand the complexities of database architecture"

    # Non-overlapping sentence should remain untouched
    unrelated = "The storage engine manages pages on disk."
    assert MeetBotRunner._trim_overlap(prev, unrelated) == unrelated

    runner = MeetBotRunner(session_id=999, meet_url="https://meet.google.com/abc-defg-hij")
    assert runner.get_pending_stats() == (0, 0)
    assert runner.stop_event.is_set() is False


def test_force_new_session_on_same_meet_url_starts_clean_transcript(db_session, registered_user):
    user = registered_user["user"]
    folder = Folder(name="Infra 2", owner_id=user.id)
    db_session.add(folder)
    db_session.commit()

    decision = Decision(
        title="Kafka vs RabbitMQ",
        domain="SOFTWARE",
        owner_id=user.id,
        folder_id=folder.id,
    )
    db_session.add(decision)
    db_session.commit()

    s1 = create_or_join_bot_session(
        db=db_session,
        decision=decision,
        meet_url="https://meet.google.com/zzz-aaaa-bbb",
    )
    ingest_speech_chunk(db_session, s1, "Old disrupted meeting text", speaker="Host")
    assert "Old disrupted meeting text" in s1.raw_transcript

    # Re-inviting with force_new=True (even to the same URL) must close s1 and create a clean s2
    s2 = create_or_join_bot_session(
        db=db_session,
        decision=decision,
        meet_url="https://meet.google.com/zzz-aaaa-bbb",
        force_new=True,
    )
    db_session.refresh(s1)
    assert s2.id != s1.id
    assert s1.status == "completed"
    assert s2.status == "active"
    assert s2.raw_transcript == ""


def test_meet_runner_cookie_normalization_and_headless_diagnostics(monkeypatch):
    import base64
    import json
    import time
    from app.services.meet_runner import _load_meet_bot_cookies, _format_prejoin_failure_note

    future_ts = int(time.time()) + 86400
    sample_cookies = [
        {"name": "SID", "value": "test_sid_val", "domain": ".google.com", "sameSite": "no_restriction"},
        {"name": "HSID", "value": "test_hsid", "domain": ".google.com", "sameSite": "lax", "expires": future_ts},
        {"name": "EXPIRED_TRACKER", "value": "stale", "domain": ".google.com", "expires": 1000},
        {"name": "BAD", "value": "skip_no_domain"},
    ]
    encoded = base64.b64encode(json.dumps(sample_cookies).encode("utf-8")).decode("ascii")
    monkeypatch.setenv("MEET_BOT_COOKIES_B64", encoded)

    loaded = _load_meet_bot_cookies()
    assert len(loaded) == 2
    assert loaded[0]["sameSite"] == "None"
    assert loaded[1]["sameSite"] == "Lax"
    assert loaded[1]["expires"] == float(future_ts)

    # All-expired auth cookies must yield [] so guest mode is not poisoned
    only_expired = [{"name": "SID", "value": "old", "domain": ".google.com", "expires": 1000}]
    monkeypatch.setenv(
        "MEET_BOT_COOKIES_B64",
        base64.b64encode(json.dumps(only_expired).encode("utf-8")).decode("ascii"),
    )
    assert _load_meet_bot_cookies() == []

    # SAPISID-only cookie jars without SID/__Secure-1PSID must not pass as authenticated
    sapisid_only = [{"name": "SAPISID", "value": "stale_only", "domain": ".google.com", "expires": future_ts}]
    monkeypatch.setenv(
        "MEET_BOT_COOKIES_B64",
        base64.b64encode(json.dumps(sapisid_only).encode("utf-8")).decode("ascii"),
    )
    assert _load_meet_bot_cookies() == []

    # Never clear explicitly loaded MEET_BOT_COOKIES_B64 even when credentials are set on fresh container
    from app.services.meet_runner import _should_clear_profile_cookies

    assert _should_clear_profile_cookies(loaded, True, False, "", "bot@example.com") is False
    assert _should_clear_profile_cookies([], True, False, "", "bot@example.com") is True
    assert _should_clear_profile_cookies([], True, False, "bot@example.com", "bot@example.com") is False

    # Cloud headless failure diagnostics must never tell deployed users to use an invisible local browser window
    no_cookie_msg = _format_prejoin_failure_note(
        headless=True, cookies_count=0, page_url="https://accounts.google.com/v3/signin", guest_blocked=True
    )
    assert "opened browser window" not in no_cookie_msg
    assert "Share Meet Tab Audio" in no_cookie_msg
    assert "MEET_BOT_COOKIES_B64" in no_cookie_msg

    with_cookie_msg = _format_prejoin_failure_note(
        headless=True, cookies_count=12, page_url="https://meet.google.com/abc-defg-hij", guest_blocked=True
    )
    assert "opened browser window" not in with_cookie_msg
    assert "12 cookies" in with_cookie_msg
    assert "Share Meet Tab Audio" in with_cookie_msg


def test_totp_generator_and_bot_credentials_flow(monkeypatch):
    from app.services.meet_runner import (
        generate_totp_code,
        _load_meet_bot_credentials,
        _attempt_google_account_signin,
    )

    # Standard RFC 6238 SHA-1 test vector ("12345678901234567890" base32)
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert generate_totp_code(rfc_secret, for_time=59) == "287082"
    assert generate_totp_code(rfc_secret, for_time=1111111109) == "081804"

    monkeypatch.setenv("MEET_BOT_EMAIL", "bot.account@example.com")
    monkeypatch.setenv("MEET_BOT_PASSWORD", "test_only_pwd")
    monkeypatch.setenv("MEET_BOT_TOTP_SECRET", rfc_secret)
    email, pwd, totp = _load_meet_bot_credentials()
    assert (email, pwd, totp) == ("bot.account@example.com", "test_only_pwd", rfc_secret)

    # Lightweight stub supporting dynamic callable visibility matching Playwright Locator semantics
    class _FakeLoc:
        def __init__(self, visible=False, on_fill=None, on_click=None):
            self._visible = visible
            self._on_fill = on_fill
            self._on_click = on_click
            self.first = self

        def _eval(self):
            return bool(self._visible() if callable(self._visible) else self._visible)

        def count(self):
            return 1 if self._eval() else 0

        def is_visible(self):
            return self._eval()

        def wait_for(self, **kwargs):
            if not self._eval():
                raise RuntimeError("not visible")

        def fill(self, value):
            if self._on_fill:
                self._on_fill(value)

        def click(self):
            if self._on_click:
                self._on_click()

    class _FakeChallengePage:
        def __init__(self):
            self.url = "https://accounts.google.com/v3/signin"
            self.step = "email"

        def locator(self, selector):
            if "identifierId" in selector:
                return _FakeLoc(visible=lambda: self.step == "email")
            if "identifierNext" in selector:
                return _FakeLoc(visible=True, on_click=lambda: setattr(self, "step", "challenge"))
            if "CAPTCHA" in selector:
                return _FakeLoc(visible=lambda: self.step == "challenge")
            return _FakeLoc(visible=False)

    ok_ch, msg_ch = _attempt_google_account_signin(_FakeChallengePage(), email, pwd, totp)
    assert ok_ch is False
    assert "challenge" in msg_ch.lower()

    # Lightweight stub verifying email -> password -> TOTP -> Meet redirect
    class _FakeSuccessPage:
        def __init__(self):
            self.url = "https://accounts.google.com/v3/signin"
            self.step = "email"
            self.entered = {}

        def locator(self, selector):
            if "identifierId" in selector:
                return _FakeLoc(visible=lambda: self.step == "email", on_fill=lambda v: self.entered.__setitem__("email", v))
            if "identifierNext" in selector:
                return _FakeLoc(visible=True, on_click=lambda: setattr(self, "step", "pwd"))
            if "Passwd" in selector:
                return _FakeLoc(visible=lambda: self.step == "pwd", on_fill=lambda v: self.entered.__setitem__("pwd", v))
            if "passwordNext" in selector:
                return _FakeLoc(visible=True, on_click=lambda: setattr(self, "step", "totp"))
            if "totpPin" in selector:
                return _FakeLoc(visible=lambda: self.step == "totp", on_fill=lambda v: self.entered.__setitem__("totp", v))
            if "totpNext" in selector:
                return _FakeLoc(
                    visible=True,
                    on_click=lambda: setattr(self, "url", "https://meet.google.com/abc-defg-hij"),
                )
            return _FakeLoc(visible=False)

    succ_page = _FakeSuccessPage()
    ok_succ, msg_succ = _attempt_google_account_signin(succ_page, email, pwd, totp)
    assert ok_succ is True
    assert msg_succ == ""
    assert succ_page.entered["email"] == email
    assert succ_page.entered["pwd"] == pwd
    assert len(succ_page.entered["totp"]) == 6
    assert succ_page.entered["totp"].isdigit()

    # Verify ServiceLogin redirect from Meet + Google Account Chooser ("Use another account") handling
    class _FakeChooserPage:
        def __init__(self):
            self.url = "https://meet.google.com/abc-defg-hij"
            self.step = "meet"
            self.entered = {}

        def wait_for_timeout(self, ms):
            pass

        def goto(self, url, **kwargs):
            self.url = url
            self.step = "chooser"

        def locator(self, selector):
            if "Use another account" in selector:
                return _FakeLoc(
                    visible=lambda: self.step == "chooser",
                    on_click=lambda: setattr(self, "step", "email"),
                )
            if "identifierId" in selector:
                return _FakeLoc(visible=lambda: self.step == "email", on_fill=lambda v: self.entered.__setitem__("email", v))
            if "identifierNext" in selector:
                return _FakeLoc(visible=lambda: self.step == "email", on_click=lambda: setattr(self, "step", "pwd"))
            if "Passwd" in selector:
                return _FakeLoc(visible=lambda: self.step == "pwd", on_fill=lambda v: self.entered.__setitem__("pwd", v))
            if "passwordNext" in selector:
                return _FakeLoc(
                    visible=lambda: self.step == "pwd",
                    on_click=lambda: setattr(self, "url", "https://meet.google.com/abc-defg-hij"),
                )
            return _FakeLoc(visible=False)

    chooser_page = _FakeChooserPage()
    ok_ch2, msg_ch2 = _attempt_google_account_signin(
        chooser_page, email, pwd, totp, continue_url="https://meet.google.com/abc-defg-hij"
    )
    assert ok_ch2 is True
    assert msg_ch2 == ""
    assert chooser_page.entered["email"] == email
    assert chooser_page.entered["pwd"] == pwd

    # Verify post-password Google onboarding prompt ("Not now" passkey/recovery) auto-dismisses -> Meet
    class _FakeOnboardingPage:
        def __init__(self):
            self.url = "https://accounts.google.com/v3/signin"
            self.step = "email"

        def wait_for_timeout(self, ms):
            pass

        def locator(self, selector):
            if "identifierId" in selector:
                return _FakeLoc(visible=lambda: self.step == "email")
            if "identifierNext" in selector:
                return _FakeLoc(visible=lambda: self.step == "email", on_click=lambda: setattr(self, "step", "pwd"))
            if "Passwd" in selector:
                return _FakeLoc(visible=lambda: self.step == "pwd")
            if "passwordNext" in selector:
                return _FakeLoc(visible=lambda: self.step == "pwd", on_click=lambda: setattr(self, "step", "passkey"))
            if "Not now" in selector:
                return _FakeLoc(
                    visible=lambda: self.step == "passkey",
                    on_click=lambda: setattr(self, "url", "https://meet.google.com/abc-defg-hij"),
                )
            return _FakeLoc(visible=False)

    onb_page = _FakeOnboardingPage()
    ok_onb, msg_onb = _attempt_google_account_signin(onb_page, email, pwd, totp)
    assert ok_onb is True
    assert msg_onb == ""

    # Handle /v3/signin/confirmidentifier ('Verify it’s you' -> Next button without email field)
    class _FakeConfirmIdentifierPage:
        def __init__(self):
            self.url = "https://accounts.google.com/v3/signin/confirmidentifier?continue=https://meet.google.com/abc-defg-hij"
            self.step = "confirm"

        def locator(self, selector):
            if "h1" in selector:
                return _FakeLoc(visible=False)
            if "identifierNext" in selector and "Next" in selector:
                return _FakeLoc(visible=lambda: self.step == "confirm", on_click=lambda: setattr(self, "step", "pwd"))
            if "Passwd" in selector:
                return _FakeLoc(visible=lambda: self.step == "pwd")
            if "passwordNext" in selector:
                return _FakeLoc(
                    visible=lambda: self.step == "pwd",
                    on_click=lambda: setattr(self, "url", "https://meet.google.com/abc-defg-hij"),
                )
            return _FakeLoc(visible=False)

    confirm_page = _FakeConfirmIdentifierPage()
    ok_conf, msg_conf = _attempt_google_account_signin(confirm_page, email, pwd, totp)
    assert ok_conf is True
    assert msg_conf == ""

    # Verify stale Chromium lockfiles are unlinked safely without deleting session state
    from app.services.meet_runner import _cleanup_stale_profile_locks
    import tempfile
    from pathlib import Path

    with tempfile.TemporaryDirectory() as tmpd:
        pdir = Path(tmpd)
        (pdir / "SingletonLock").write_text("stale", encoding="utf-8")
        (pdir / "lockfile").write_text("stale", encoding="utf-8")
        (pdir / ".dl_auth_email").write_text("bot@example.com", encoding="utf-8")
        _cleanup_stale_profile_locks(pdir)
        assert not (pdir / "SingletonLock").exists()
        assert not (pdir / "lockfile").exists()
        assert (pdir / ".dl_auth_email").exists()

    # Smart Guest-First Check: do NOT invoke credentials if guest Ask to join succeeded
    from app.services.meet_runner import should_attempt_credential_fallback

    assert should_attempt_credential_fallback(True, False, "https://meet.google.com/abc-defg-hij", True) is False
    assert should_attempt_credential_fallback(False, True, "https://meet.google.com/abc-defg-hij", True) is True
    assert should_attempt_credential_fallback(False, False, "https://accounts.google.com/v3/signin", True) is True
    assert should_attempt_credential_fallback(False, True, "https://accounts.google.com/v3/signin", False) is False

    # Failure note must guide user to invite configured bot email as participant
    from app.services.meet_runner import _format_prejoin_failure_note

    invite_msg = _format_prejoin_failure_note(
        headless=True,
        cookies_count=0,
        page_url="https://accounts.google.com/v3/signin",
        guest_blocked=True,
        has_credentials=True,
        auth_detail="Google security challenge blocked login.",
        bot_email="bot.invite@example.com",
    )
    assert "bot.invite@example.com" in invite_msg
    assert "participant" in invite_msg.lower()


def test_tab_audio_skip_browser_and_audio_chunk_transcription(client, db_session, registered_user, monkeypatch):
    import io
    import json
    import struct
    import wave

    monkeypatch.setenv("MEET_BOT_EMAIL", "invite.bot@example.com")
    monkeypatch.setenv("MEET_BOT_PASSWORD", "super_secret_never_leak")
    monkeypatch.setenv("MEET_BOT_TOTP_SECRET", "JBSWY3DPEHPK3PXP")

    headers = {"Authorization": f"Bearer {registered_user['token']}"}
    user = registered_user["user"]
    folder = Folder(name="Tab Audio Folder", owner_id=user.id)
    db_session.add(folder)
    db_session.commit()

    decision = Decision(
        title="Postgres Read Replica vs Caching",
        domain="SOFTWARE",
        owner_id=user.id,
        folder_id=folder.id,
    )
    db_session.add(decision)
    db_session.commit()

    # 1. Start session with skip_browser=True (Tab Audio mode)
    join_res = client.post(
        f"/api/decisions/{decision.id}/bot/join-meet",
        json={
            "meet_url": "https://meet.google.com/tab-audio-live",
            "bot_name": "DecisionLens Bot",
            "skip_browser": True,
        },
        headers=headers,
    )
    assert join_res.status_code == 201
    session_data = join_res.json()
    session_id = session_data["id"]
    assert session_data["status"] == "active"
    assert "Shared Meet Tab Audio" in session_data["runner_note"]

    # Simulate cloud browser failure before user fails over to Shared Tab Audio
    db_session_obj = db_session.get(GoogleMeetBotSession, session_id)
    db_session_obj.status = "failed"
    db_session.commit()

    # 2. Construct valid 0.2s 16kHz mono PCM WAV payload
    wav_io = io.BytesIO()
    with wave.open(wav_io, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(16000)
        wf.writeframes(struct.pack("<" + "h" * 3200, *([1000] * 3200)))
    wav_bytes = wav_io.getvalue()

    chunk_res = client.post(
        f"/api/decisions/{decision.id}/bot/sessions/{session_id}/audio-chunk?force_mock=true",
        files={"file": ("tab_audio_chunk.wav", wav_bytes, "audio/wav")},
        data={"speaker": "Alice (Meet)"},
        headers=headers,
    )
    assert chunk_res.status_code == 200
    chunk_data = chunk_res.json()
    assert chunk_data["status"] == "active"
    assert chunk_data["audio_chunks_received"] == 1
    assert "Alice (Meet):" in chunk_data["raw_transcript"]
    assert chunk_data["bot_invite_email"] == "invite.bot@example.com"
    serialized = json.dumps(chunk_data)
    assert "super_secret_never_leak" not in serialized
    assert "JBSWY3DPEHPK3PXP" not in serialized


def test_reconcile_orphaned_connecting_meet_sessions(db_session, registered_user, monkeypatch):
    from app.services.meet_runner import reconcile_orphaned_meet_sessions

    monkeypatch.setenv("MEET_BOT_EMAIL", "invite.bot@example.com")
    user = registered_user["user"]
    folder = Folder(name="Orphan Cleanup", owner_id=user.id)
    db_session.add(folder)
    db_session.commit()

    decision = Decision(title="Orphan Meet Cleanup", domain="SOFTWARE", owner_id=user.id, folder_id=folder.id)
    db_session.add(decision)
    db_session.commit()

    stuck_browser = GoogleMeetBotSession(
        decision_id=decision.id,
        meet_url="https://meet.google.com/abc-defg-hij",
        bot_name="DecisionLens Bot",
        status="connecting",
        private_chat_token="tok-orphan-1",
        metadata_json={"runner_note": "Navigating to Google Meet..."},
    )
    active_tab_audio = GoogleMeetBotSession(
        decision_id=decision.id,
        meet_url="https://meet.google.com/xyz-uvwx-rst",
        bot_name="DecisionLens Bot",
        status="active",
        private_chat_token="tok-tab-2",
        metadata_json={"runner_note": "Capturing live Meet tab audio..."},
    )
    db_session.add_all([stuck_browser, active_tab_audio])
    db_session.commit()

    fixed_count = reconcile_orphaned_meet_sessions(db_session=db_session)
    assert fixed_count == 1
    db_session.refresh(stuck_browser)
    db_session.refresh(active_tab_audio)

    assert stuck_browser.status == "failed"
    assert "Retry Send Bot" in stuck_browser.metadata_json["runner_note"]
    assert "invite.bot@example.com" in stuck_browser.metadata_json["runner_note"]
    assert active_tab_audio.status == "active"


def test_split_worker_https_relay_lifecycle_and_security(client, db_session, registered_user, monkeypatch):
    from app.models import BotJob
    from app.services.meet_runner import MeetBotRunner
    from app.worker import clear_relay_worker_registry
    from scripts.meet_relay_worker import HttpRelayEventSink

    clear_relay_worker_registry()
    try:
        headers = {"Authorization": f"Bearer {registered_user['token']}"}
        user = registered_user["user"]
        folder = Folder(name="Relay Folder", owner_id=user.id)
        db_session.add(folder)
        db_session.commit()

        decision = Decision(title="Relay Architecture", domain="SOFTWARE", owner_id=user.id, folder_id=folder.id)
        db_session.add(decision)
        db_session.commit()

        # 1. Fail closed when MEET_BOT_RELAY_TOKEN is unset
        import app.api.meeting_bot as meeting_bot_api
        monkeypatch.delenv("MEET_BOT_RELAY_TOKEN", raising=False)
        monkeypatch.setattr(meeting_bot_api.settings, "meet_bot_relay_token", "", raising=False)
        res_unconf = client.post("/api/bot/relay/claim", json={"worker_id": "win-pc-1"})
        assert res_unconf.status_code == 503

        # 2. Enforce secret match cleanly (403 on wrong token)
        relay_secret = "relay-secret-token-test-9988"
        monkeypatch.setenv("MEET_BOT_RELAY_TOKEN", relay_secret)
        res_bad = client.post(
            "/api/bot/relay/claim",
            json={"worker_id": "win-pc-1"},
            headers={"X-Meet-Relay-Token": "wrong-token"},
        )
        assert res_bad.status_code == 403

        # 3. Poll once with valid token -> marks PC relay online and finds empty queue
        relay_headers = {"X-Meet-Relay-Token": relay_secret}
        claim_empty = client.post("/api/bot/relay/claim", json={"worker_id": "win-pc-1"}, headers=relay_headers)
        assert claim_empty.status_code == 200
        assert claim_empty.json()["job"] is None

        status_res = client.get(f"/api/decisions/{decision.id}/bot/relay-status", headers=headers)
        assert status_res.status_code == 200
        status_json = status_res.json()
        assert status_json["relay_configured"] is True
        assert status_json["relay_worker_online"] is True
        assert status_json["active_workers"] == 1

        # 4. Dispatch Meet bot while relay is online -> queues BotJob instead of spawning server Chrome
        join_res = client.post(
            f"/api/decisions/{decision.id}/bot/join-meet",
            json={"meet_url": "https://meet.google.com/rel-ayjb-123", "bot_name": "DecisionLens Bot"},
            headers=headers,
        )
        assert join_res.status_code == 201
        session_data = join_res.json()
        session_id = session_data["id"]
        assert session_data["status"] == "connecting"
        assert session_data["relay_worker_online"] is True
        assert "Local PC Relay Worker" in session_data["runner_note"]

        # 5. Relay claims job atomically; second worker sees None
        claim_hit = client.post("/api/bot/relay/claim", json={"worker_id": "win-pc-1"}, headers=relay_headers)
        assert claim_hit.status_code == 200
        job_payload = claim_hit.json()["job"]
        assert job_payload is not None
        assert job_payload["session_id"] == session_id
        job_id = job_payload["job_id"]

        claim_second = client.post("/api/bot/relay/claim", json={"worker_id": "win-pc-2"}, headers=relay_headers)
        assert claim_second.json()["job"] is None

        # 6. Verify HttpRelayEventSink + MeetBotRunner sink delegation against FastAPI TestClient
        class _TestClientHttpShim:
            def post(self, url, json=None, headers=None, timeout=15.0):
                path = url.replace("https://azure.local", "")
                return client.post(path, json=json, headers=headers)

        sink = HttpRelayEventSink(
            client=_TestClientHttpShim(),
            base_url="https://azure.local",
            relay_token=relay_secret,
            job_id=job_id,
            worker_id="win-pc-1",
        )
        runner = MeetBotRunner(
            session_id=session_id,
            meet_url=job_payload["meet_url"],
            event_sink=sink,
        )
        runner._update_status("active", "Clicked 'Join now' — capturing residential audio.")
        runner._track_pending_bytes["default"] = 4096
        runner._record_progress("WebRTC live tracks active", increment_chunk=False)
        runner._emit_transcript_chunk(
            clean_text="PgBouncer reduces memory spikes during exam peaks.",
            speaker="Harneet",
            allow_completed=False,
            increment_on_sink=True,
        )

        # Confirm live session reflects remote telemetry + transcript
        live_res = client.get(f"/api/decisions/{decision.id}/bot/sessions/{session_id}", headers=headers)
        assert live_res.status_code == 200
        live_data = live_res.json()
        assert live_data["status"] == "active"
        assert live_data["pending_chunks"] == 1
        assert live_data["audio_chunks_received"] == 1
        assert "Harneet: PgBouncer reduces memory spikes" in live_data["raw_transcript"]

        # 7. User ends call on server -> worker heartbeat receives should_stop=True and completes job
        fin_res = client.post(
            f"/api/decisions/{decision.id}/bot/sessions/{session_id}/finish-and-analyze?force_mock=true",
            headers=headers,
        )
        assert fin_res.status_code == 200
        sink._last_stop_poll = 0.0
        assert sink.should_stop(0, 0) is True
        sink.mark_job_done(ok=True)

        db_job = db_session.get(BotJob, job_id)
        db_session.refresh(db_job)
        assert db_job.status == "completed"
    finally:
        clear_relay_worker_registry()


def test_microsoft_teams_url_validation_and_prejoin_prompts():
    from app.services.meeting_bot import validate_google_meet_url
    from app.services.meet_runner import _is_teams_url

    ok_ms, norm_ms, _ = validate_google_meet_url(
        "https://teams.microsoft.com/l/meetup-join/19%3ameeting_abc123/0"
    )
    assert ok_ms is True
    assert "teams.microsoft.com" in norm_ms
    assert _is_teams_url(norm_ms) is True

    ok_live, norm_live, code_live = validate_google_meet_url(
        "https://teams.live.com/meet/938472910384"
    )
    assert ok_live is True
    assert code_live == "938472910384"
    assert _is_teams_url(norm_live) is True
    assert _is_teams_url("https://meet.google.com/abc-defg-hij") is False


def test_azure_stream_error_triggers_3s_batched_fallback(monkeypatch):
    import numpy as np
    from app.services import meet_runner as mr_svc
    from app.services.meet_runner import MeetBotRunner

    runner = MeetBotRunner("sess-azure-fb", 1, "https://teams.live.com/meet/938472910384")

    # Simulate an Azure Speech SDK WebSocket connection error
    runner._on_azure_stream_error(
        "Azure STT error: Connection failed (no connection to the remote host). Internal"
    )
    assert runner._azure_failed is True
    assert "Connection failed" in runner._last_err
    assert runner._get_azure_stream() is None

    calls = []
    ingested = []

    def fake_transcribe_pcm_array(audio_float32, language="en", model_size="small", initial_prompt=None):
        calls.append(len(audio_float32))
        return "We need connection pooling on PostgreSQL."

    monkeypatch.setattr(mr_svc, "transcribe_pcm_array", fake_transcribe_pcm_array)
    monkeypatch.setattr(runner, "_record_progress", lambda *args, **kwargs: None)
    monkeypatch.setattr(
        runner,
        "_emit_transcript_chunk",
        lambda clean_text, speaker="Meeting Audio", **kwargs: ingested.append((speaker, clean_text)),
    )

    chunk_1s = np.ones(16000, dtype=np.float32) * 0.2
    # First two 1s chunks should buffer without invoking fallback yet
    runner._ingest_pcm_audio(chunk_1s, speaker="Teams Guest", source_label="WebRTC")
    runner._ingest_pcm_audio(chunk_1s, speaker="Teams Guest", source_label="WebRTC")
    assert calls == []

    # Third 1s chunk reaches 48000 samples (3s) and triggers batched transcription
    runner._ingest_pcm_audio(chunk_1s, speaker="Teams Guest", source_label="WebRTC")
    assert calls == [48000]
    assert ingested == [("Teams Guest", "We need connection pooling on PostgreSQL.")]
    assert runner._fallback_pcm_samples == 0
    assert runner._fallback_pcm_chunks == []


def test_transcribe_pcm_cloud_rest_writes_valid_wav(monkeypatch):
    import wave
    import numpy as np
    from app.services import audio as audio_svc

    observed = {}

    def fake_transcribe_audio_file(file_path, language="en", force_mock=True):
        observed["force_mock"] = force_mock
        with wave.open(str(file_path), "rb") as wf:
            observed["channels"] = wf.getnchannels()
            observed["sampwidth"] = wf.getsampwidth()
            observed["framerate"] = wf.getframerate()
            observed["nframes"] = wf.getnframes()
        return "Aurora Serverless reduces idle cost by 40 percent."

    monkeypatch.setattr(audio_svc, "transcribe_audio_file", fake_transcribe_audio_file)

    pcm = np.sin(np.linspace(0, 10, 48000, dtype=np.float32)) * 0.25
    text = audio_svc._transcribe_pcm_via_cloud_rest(pcm, language="en")
    assert text == "Aurora Serverless reduces idle cost by 40 percent."
    assert observed == {
        "force_mock": False,
        "channels": 1,
        "sampwidth": 2,
        "framerate": 16000,
        "nframes": 48000,
    }


