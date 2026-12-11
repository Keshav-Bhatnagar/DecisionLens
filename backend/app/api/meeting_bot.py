import hmac
import logging
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import List, Optional

from fastapi import APIRouter, Depends, File, Form, Header, HTTPException, Query, UploadFile, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.auth import get_current_user, verify_decision_access
from app.config import settings
from app.database import get_db
from app.models import BotJob, Decision, GoogleMeetBotSession, MeetingPrivateInput, User
from app.schemas import (
    BotFinishAndAnalyzeResponse,
    GoogleMeetBotSessionResponse,
    GoogleMeetJoinRequest,
    GoogleMeetSpeechStreamRequest,
    MeetRelayClaimRequest,
    MeetRelayClaimResponse,
    MeetRelayEventRequest,
    MeetRelayEventResponse,
    MeetRelayJobPayload,
    MeetRelayStatusResponse,
    PrivateChatMessageCreate,
    PrivateChatMessageResponse,
    PublicBotInviteInfo,
)
from app.services.meeting_bot import (
    add_private_chat_message,
    create_or_join_bot_session,
    finish_bot_session_and_analyze,
    ingest_speech_chunk,
    validate_google_meet_url,
)
from app.services.meet_runner import (
    _load_meet_bot_credentials,
    get_runner_pending_stats,
    start_meet_bot_background,
    stop_meet_bot,
)
from app.worker import (
    claim_next_bot_job,
    enqueue_bot_job,
    get_active_relay_workers,
    is_relay_worker_online,
    mark_relay_worker_seen,
)

logger = logging.getLogger("decisionlens.api.meeting_bot")

router = APIRouter(tags=["Google Meet Bot & Private Chat"])


def _resolved_relay_token() -> str:
    return (
        os.environ.get("MEET_BOT_RELAY_TOKEN", "").strip()
        or (getattr(settings, "meet_bot_relay_token", "") or "").strip()
    )


def _require_meet_relay_token(x_meet_relay_token: Optional[str]) -> str:
    expected = _resolved_relay_token()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="MEET_BOT_RELAY_TOKEN is not configured on this server.",
        )
    provided = (x_meet_relay_token or "").strip()
    if not provided or not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid or missing X-Meet-Relay-Token.",
        )
    return expected


def _to_session_response(
    session: GoogleMeetBotSession,
    db: Session,
    msg_count: Optional[int] = None,
) -> GoogleMeetBotSessionResponse:
    # Count private messages once when not pre-fetched (avoids N+1 queries in list_bot_sessions)
    if msg_count is None:
        msg_count = db.scalar(
            select(func.count(MeetingPrivateInput.id))
            .where(MeetingPrivateInput.decision_id == session.decision_id)
        ) or 0

    meta = session.metadata_json or {}
    pending_chunks, buffered_seconds = get_runner_pending_stats(session.id)
    if (
        pending_chunks == 0
        and buffered_seconds == 0
        and session.status in ("connecting", "active", "transcribing")
    ):
        pending_chunks = int(meta.get("relay_pending_chunks") or 0)
        buffered_seconds = int(meta.get("relay_buffered_seconds") or 0)

    bot_email, _, _ = _load_meet_bot_credentials()
    return GoogleMeetBotSessionResponse(
        id=session.id,
        decision_id=session.decision_id,
        meet_url=session.meet_url,
        bot_name=session.bot_name,
        status=session.status,
        language=session.language,
        recording_enabled=session.recording_enabled,
        distraction_filtering_enabled=session.distraction_filtering_enabled,
        started_at=session.started_at,
        ended_at=session.ended_at,
        raw_transcript=session.raw_transcript,
        cleaned_transcript=session.cleaned_transcript,
        participant_count=session.participant_count,
        private_chat_token=session.private_chat_token,
        private_chat_url=f"/meet-chat/{session.private_chat_token}",
        private_message_count=msg_count,
        runner_note=meta.get("runner_note"),
        bot_invite_email=bot_email or None,
        audio_chunks_received=int(meta.get("audio_chunks_received") or 0),
        pending_chunks=pending_chunks,
        buffered_seconds=buffered_seconds,
        relay_worker_online=is_relay_worker_online(),
        created_at=session.created_at,
        updated_at=session.updated_at,
    )


# =========================================================================
# Decision-Scoped Bot Endpoints (Authenticated)
# =========================================================================

@router.post(
    "/decisions/{decision_id}/bot/join-meet",
    response_model=GoogleMeetBotSessionResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Dispatch DecisionLens Bot to join a Google Meet call",
)
def join_google_meet(
    decision_id: int,
    req: GoogleMeetJoinRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")

    verify_decision_access(db, decision, current_user)

    is_valid, _, _ = validate_google_meet_url(req.meet_url)
    if not is_valid:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid meeting URL. Paste a Google Meet (https://meet.google.com/abc-defg-hij) or Microsoft Teams (https://teams.microsoft.com/... or https://teams.live.com/...) link.",
        )

    try:
        session = create_or_join_bot_session(
            db=db,
            decision=decision,
            meet_url=req.meet_url,
            bot_name=req.bot_name or "DecisionLens Bot",
            language=req.language or "en",
            recording_enabled=req.recording_enabled if req.recording_enabled is not None else True,
            distraction_filtering=req.distraction_filtering if req.distraction_filtering is not None else True,
            force_new=bool(req.force_new),
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))

    if req.skip_browser:
        meta = dict(session.metadata_json or {})
        meta["runner_note"] = "Listening via Shared Meet Tab Audio — streaming live speech..."
        session.metadata_json = meta
        flag_modified(session, "metadata_json")
        db.commit()
        db.refresh(session)
    elif is_relay_worker_online():
        enqueue_bot_job(
            db=db,
            session_id=session.id,
            meet_url=session.meet_url,
            bot_name=session.bot_name,
            language=session.language,
        )
        meta = dict(session.metadata_json or {})
        meta["runner_note"] = "Dispatched to Local PC Relay Worker (residential IP) — opening Chrome..."
        meta["relay_pending_chunks"] = 0
        meta["relay_buffered_seconds"] = 0
        session.status = "connecting"
        session.metadata_json = meta
        flag_modified(session, "metadata_json")
        db.commit()
        db.refresh(session)
    else:
        start_meet_bot_background(
            session_id=session.id,
            meet_url=session.meet_url,
            bot_name=session.bot_name,
            language=session.language,
        )

    return _to_session_response(session, db)


@router.get(
    "/decisions/{decision_id}/bot/relay-status",
    response_model=MeetRelayStatusResponse,
    summary="Check whether a local PC Meet bot relay worker is online",
)
def get_decision_bot_relay_status(
    decision_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")
    verify_decision_access(db, decision, current_user)
    workers = get_active_relay_workers()
    return MeetRelayStatusResponse(
        relay_configured=bool(_resolved_relay_token()),
        relay_worker_online=len(workers) > 0,
        active_workers=len(workers),
        worker_ids=workers,
    )


@router.get(
    "/decisions/{decision_id}/bot/sessions",
    response_model=List[GoogleMeetBotSessionResponse],
    summary="List all Google Meet bot sessions for a decision",
)
def list_bot_sessions(
    decision_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")

    verify_decision_access(db, decision, current_user)

    stmt = (
        select(GoogleMeetBotSession)
        .where(GoogleMeetBotSession.decision_id == decision_id)
        .order_by(GoogleMeetBotSession.created_at.desc())
    )
    sessions = db.scalars(stmt).all()
    msg_count = db.scalar(
        select(func.count(MeetingPrivateInput.id))
        .where(MeetingPrivateInput.decision_id == decision_id)
    ) or 0
    return [_to_session_response(s, db, msg_count=msg_count) for s in sessions]


@router.get(
    "/decisions/{decision_id}/bot/sessions/{session_id}",
    response_model=GoogleMeetBotSessionResponse,
    summary="Get details and status of a Google Meet bot session",
)
def get_bot_session(
    decision_id: int,
    session_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")

    verify_decision_access(db, decision, current_user)

    session = db.get(GoogleMeetBotSession, session_id)
    if not session or session.decision_id != decision_id:
        raise HTTPException(status_code=404, detail="Bot session not found")

    return _to_session_response(session, db)


@router.post(
    "/decisions/{decision_id}/bot/sessions/{session_id}/speech-stream",
    response_model=GoogleMeetBotSessionResponse,
    summary="Stream live transcribed speech from Google Meet into the bot session",
)
def stream_speech(
    decision_id: int,
    session_id: int,
    req: GoogleMeetSpeechStreamRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")

    verify_decision_access(db, decision, current_user)

    session = db.get(GoogleMeetBotSession, session_id)
    if not session or session.decision_id != decision_id:
        raise HTTPException(status_code=404, detail="Bot session not found")

    updated_session = ingest_speech_chunk(
        db=db,
        session=session,
        text=req.text,
        speaker=req.speaker or "Speaker",
        timestamp=req.timestamp,
    )
    return _to_session_response(updated_session, db)


@router.post(
    "/decisions/{decision_id}/bot/sessions/{session_id}/audio-chunk",
    response_model=GoogleMeetBotSessionResponse,
    summary="Transcribe an uploaded audio chunk (from shared Meet browser tab) into the bot session",
)
async def upload_bot_audio_chunk(
    decision_id: int,
    session_id: int,
    file: UploadFile = File(..., description="PCM WAV or WebM audio clip from browser tab capture"),
    speaker: str = Form("Meet Tab Audio"),
    force_mock: bool = Query(False, description="Deterministic mock transcript for testing"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    from app.services.audio import get_audio_extension, transcribe_audio_file

    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")
    verify_decision_access(db, decision, current_user)

    session = db.get(GoogleMeetBotSession, session_id)
    if not session or session.decision_id != decision_id:
        raise HTTPException(status_code=404, detail="Bot session not found")

    if session.status == "completed":
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="This Meet session has already ended.",
        )

    raw_bytes = await file.read()
    if len(raw_bytes) > 10 * 1024 * 1024:
        raise HTTPException(
            status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
            detail="Audio chunk exceeds 10 MB limit.",
        )
    if len(raw_bytes) < 128:
        return _to_session_response(session, db)

    ext = get_audio_extension(file.filename or "chunk.wav") or ".wav"
    if ext not in (".wav", ".webm", ".ogg", ".mp3", ".m4a"):
        ext = ".wav"

    tmp_path: Optional[Path] = None
    transcript_text = ""
    try:
        with tempfile.NamedTemporaryFile(suffix=ext, delete=False) as tmp:
            tmp.write(raw_bytes)
            tmp_path = Path(tmp.name)

        transcript_text = transcribe_audio_file(
            audio_path=tmp_path,
            language=session.language if session.language in ("en", "hi") else "en",
            force_mock=force_mock,
        )
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    # If the user switched to Shared Tab Audio after headless browser was blocked, reactivate cleanly
    if session.status == "failed":
        session.status = "active"

    meta = dict(session.metadata_json or {})
    meta["runner_note"] = "Capturing live Meet tab audio..."
    if transcript_text and transcript_text.strip():
        meta["audio_chunks_received"] = int(meta.get("audio_chunks_received") or 0) + 1
    session.metadata_json = meta
    flag_modified(session, "metadata_json")
    db.commit()

    if transcript_text and transcript_text.strip():
        session = ingest_speech_chunk(
            db=db,
            session=session,
            text=transcript_text.strip(),
            speaker=speaker.strip() or "Meet Tab Audio",
        )
    else:
        db.refresh(session)

    return _to_session_response(session, db)


@router.post(
    "/decisions/{decision_id}/bot/sessions/{session_id}/private-chat",
    response_model=PrivateChatMessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Send a private confidential message to the bot (facts, concerns, reasons, opinions)",
)
def post_private_chat_message(
    decision_id: int,
    session_id: int,
    req: PrivateChatMessageCreate,
    force_mock: bool = Query(False, description="Use deterministic bot response"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")

    session = db.get(GoogleMeetBotSession, session_id)
    if not session or session.decision_id != decision_id:
        raise HTTPException(status_code=404, detail="Bot session not found")

    author_name = current_user.display_name or current_user.email or "Participant"
    if req.is_anonymous:
        author_name = "Anonymous"

    msg = add_private_chat_message(
        db=db,
        decision=decision,
        session=session,
        message=req.message,
        author_name=author_name,
        author_role=req.author_role or "Participant",
        is_anonymous=req.is_anonymous if req.is_anonymous is not None else True,
        category=req.category or "concern",
        impact_level=req.impact_level or "high",
        force_mock=force_mock,
    )

    return PrivateChatMessageResponse(
        id=msg.id,
        decision_id=msg.decision_id,
        session_id=msg.session_id,
        author_name=msg.author_name,
        author_role=msg.author_role,
        is_anonymous=msg.is_anonymous,
        category=msg.category,
        message=msg.message,
        bot_response=msg.bot_response,
        impact_level=msg.impact_level,
        status=msg.status,
        created_at=msg.created_at,
    )


@router.get(
    "/decisions/{decision_id}/bot/sessions/{session_id}/private-chat",
    response_model=List[PrivateChatMessageResponse],
    summary="Get all private chat messages exchanged with the bot",
)
def get_private_chat_messages(
    decision_id: int,
    session_id: int,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")

    verify_decision_access(db, decision, current_user)

    stmt = (
        select(MeetingPrivateInput)
        .where(
            MeetingPrivateInput.decision_id == decision_id,
            MeetingPrivateInput.status == "active",
        )
        .order_by(MeetingPrivateInput.created_at.asc())
    )
    msgs = db.scalars(stmt).all()

    return [
        PrivateChatMessageResponse(
            id=m.id,
            decision_id=m.decision_id,
            session_id=m.session_id,
            author_name=m.author_name,
            author_role=m.author_role,
            is_anonymous=m.is_anonymous,
            category=m.category,
            message=m.message,
            bot_response=m.bot_response,
            impact_level=m.impact_level,
            status=m.status,
            created_at=m.created_at,
        )
        for m in msgs
    ]


# =========================================================================
# Split-Worker HTTPS Relay Endpoints (Authenticated via X-Meet-Relay-Token)
# =========================================================================


@router.post(
    "/bot/relay/claim",
    response_model=MeetRelayClaimResponse,
    summary="Heartbeat from a residential Meet relay worker and claim the next queued BotJob",
)
def relay_claim_bot_job(
    req: MeetRelayClaimRequest,
    x_meet_relay_token: Optional[str] = Header(None, alias="X-Meet-Relay-Token"),
    db: Session = Depends(get_db),
):
    _require_meet_relay_token(x_meet_relay_token)
    mark_relay_worker_seen(req.worker_id)

    for _ in range(3):
        job = claim_next_bot_job(db, worker_id=req.worker_id, max_age_seconds=300)
        if not job:
            return MeetRelayClaimResponse(job=None)

        session = db.get(GoogleMeetBotSession, job.session_id)
        if not session or session.status in ("completed", "failed"):
            job.status = "completed"
            job.completed_at = datetime.now(timezone.utc)
            db.commit()
            continue

        return MeetRelayClaimResponse(
            job=MeetRelayJobPayload(
                job_id=job.id,
                session_id=session.id,
                decision_id=session.decision_id,
                meet_url=job.meet_url,
                bot_name=job.bot_name,
                language=job.language,
            )
        )
    return MeetRelayClaimResponse(job=None)


@router.post(
    "/bot/relay/jobs/{job_id}/event",
    response_model=MeetRelayEventResponse,
    summary="Receive status, heartbeat, or transcribed speech chunks from a residential relay worker",
)
def relay_report_job_event(
    job_id: int,
    req: MeetRelayEventRequest,
    x_meet_relay_token: Optional[str] = Header(None, alias="X-Meet-Relay-Token"),
    db: Session = Depends(get_db),
):
    _require_meet_relay_token(x_meet_relay_token)
    mark_relay_worker_seen(req.worker_id)

    job = db.get(BotJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Bot job not found")
    if job.worker_id and job.worker_id != req.worker_id:
        raise HTTPException(status_code=403, detail="Bot job is locked by another worker.")

    session = db.get(GoogleMeetBotSession, job.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Bot session not found")

    meta = dict(session.metadata_json or {})
    meta["relay_worker_id"] = req.worker_id
    if req.pending_chunks is not None:
        meta["relay_pending_chunks"] = max(0, int(req.pending_chunks))
    if req.buffered_seconds is not None:
        meta["relay_buffered_seconds"] = max(0, int(req.buffered_seconds))

    allowed_statuses = {"connecting", "active", "transcribing", "completed", "failed"}
    if req.event_type == "status":
        if req.status in allowed_statuses and session.status != "completed":
            session.status = req.status
        if req.note and session.status != "completed":
            meta["runner_note"] = req.note
        if req.status in ("completed", "failed"):
            meta["relay_pending_chunks"] = 0
            meta["relay_buffered_seconds"] = 0
    elif req.event_type == "progress":
        if session.status not in ("completed", "failed"):
            if req.note:
                meta["runner_note"] = req.note
            if req.increment_chunk:
                meta["audio_chunks_received"] = int(meta.get("audio_chunks_received") or 0) + 1
    elif req.event_type == "transcript":
        clean_text = (req.text or "").strip()
        if clean_text and (req.allow_completed or session.status not in ("completed", "failed")):
            if req.increment_chunk:
                meta["audio_chunks_received"] = int(meta.get("audio_chunks_received") or 0) + 1
            session.metadata_json = meta
            flag_modified(session, "metadata_json")
            db.commit()
            session = ingest_speech_chunk(
                db=db,
                session=session,
                text=clean_text,
                speaker=(req.speaker or "Meeting Audio").strip() or "Meeting Audio",
            )
            return MeetRelayEventResponse(
                ok=True,
                should_stop=session.status in ("completed", "failed"),
                session_status=session.status,
            )
    elif req.event_type in ("complete", "failed"):
        job.status = "completed" if req.event_type == "complete" else "failed"
        job.completed_at = datetime.now(timezone.utc)
        if req.error_message:
            job.error_message = req.error_message[:500]
        meta["relay_pending_chunks"] = 0
        meta["relay_buffered_seconds"] = 0
        if req.event_type == "failed" and session.status not in ("completed", "failed"):
            session.status = "failed"
            meta["runner_note"] = req.note or req.error_message or "Local relay worker failed."

    session.metadata_json = meta
    flag_modified(session, "metadata_json")
    db.commit()
    db.refresh(session)
    return MeetRelayEventResponse(
        ok=True,
        should_stop=session.status in ("completed", "failed"),
        session_status=session.status,
    )


@router.post(
    "/decisions/{decision_id}/bot/sessions/{session_id}/finish-and-analyze",
    response_model=BotFinishAndAnalyzeResponse,
    summary="Finish Google Meet bot session, scrub tangents, and execute DecisionLens cognitive analysis",
)
def finish_meeting_and_analyze(
    decision_id: int,
    session_id: int,
    force_mock: bool = Query(False, description="Use deterministic AI structuring"),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")

    verify_decision_access(db, decision, current_user)

    session = db.get(GoogleMeetBotSession, session_id)
    if not session or session.decision_id != decision_id:
        raise HTTPException(status_code=404, detail="Bot session not found")

    stop_meet_bot(session_id, wait_timeout=30.0)
    db.refresh(session)

    result = finish_bot_session_and_analyze(
        db=db,
        decision=decision,
        session=session,
        force_mock=force_mock,
    )
    return result


# =========================================================================
# Public Participant Private Chat Endpoints (Token-based, No Auth Required)
# =========================================================================

@router.get(
    "/bot/invite/{token}",
    response_model=PublicBotInviteInfo,
    summary="Lookup meeting context for a confidential participant invite link",
)
def get_public_bot_invite_info(
    token: str,
    db: Session = Depends(get_db),
):
    stmt = select(GoogleMeetBotSession).where(GoogleMeetBotSession.private_chat_token == token)
    session = db.scalars(stmt).first()
    if not session:
        raise HTTPException(status_code=404, detail="Invalid or expired meeting invite token")

    decision = db.get(Decision, session.decision_id)
    decision_title = decision.title if decision else "Architecture Decision"

    return PublicBotInviteInfo(
        session_id=session.id,
        decision_id=session.decision_id,
        decision_title=decision_title,
        meet_url=session.meet_url,
        bot_name=session.bot_name,
        status=session.status,
        token=token,
    )


@router.post(
    "/bot/invite/{token}/chat",
    response_model=PrivateChatMessageResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Send a private confidential message to the bot using an invite token",
)
def public_participant_private_chat(
    token: str,
    req: PrivateChatMessageCreate,
    force_mock: bool = Query(False, description="Use deterministic bot response"),
    db: Session = Depends(get_db),
):
    stmt = select(GoogleMeetBotSession).where(GoogleMeetBotSession.private_chat_token == token)
    session = db.scalars(stmt).first()
    if not session:
        raise HTTPException(status_code=404, detail="Invalid or expired meeting invite token")

    decision = db.get(Decision, session.decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Associated decision no longer exists")

    msg = add_private_chat_message(
        db=db,
        decision=decision,
        session=session,
        message=req.message,
        author_name=req.author_name or "Anonymous",
        author_role=req.author_role or "Participant",
        is_anonymous=req.is_anonymous if req.is_anonymous is not None else True,
        category=req.category or "concern",
        impact_level=req.impact_level or "high",
        force_mock=force_mock,
    )

    return PrivateChatMessageResponse(
        id=msg.id,
        decision_id=msg.decision_id,
        session_id=msg.session_id,
        author_name=msg.author_name,
        author_role=msg.author_role,
        is_anonymous=msg.is_anonymous,
        category=msg.category,
        message=msg.message,
        bot_response=msg.bot_response,
        impact_level=msg.impact_level,
        status=msg.status,
        created_at=msg.created_at,
    )


@router.get(
    "/bot/invite/{token}/history",
    response_model=List[PrivateChatMessageResponse],
    summary="Get recent chat history for this participant session token",
)
def public_participant_chat_history(
    token: str,
    db: Session = Depends(get_db),
):
    stmt = select(GoogleMeetBotSession).where(GoogleMeetBotSession.private_chat_token == token)
    session = db.scalars(stmt).first()
    if not session:
        raise HTTPException(status_code=404, detail="Invalid or expired meeting invite token")

    msg_stmt = (
        select(MeetingPrivateInput)
        .where(
            MeetingPrivateInput.decision_id == session.decision_id,
            MeetingPrivateInput.session_id == session.id,
            MeetingPrivateInput.status == "active",
        )
        .order_by(MeetingPrivateInput.created_at.asc())
    )
    msgs = db.scalars(msg_stmt).all()

    return [
        PrivateChatMessageResponse(
            id=m.id,
            decision_id=m.decision_id,
            session_id=m.session_id,
            author_name=m.author_name,
            author_role=m.author_role,
            is_anonymous=m.is_anonymous,
            category=m.category,
            message=m.message,
            bot_response=m.bot_response,
            impact_level=m.impact_level,
            status=m.status,
            created_at=m.created_at,
        )
        for m in msgs
    ]


# =========================================================================
# Split-Worker HTTPS Relay Endpoints (Authenticated via X-Meet-Relay-Token)
# =========================================================================


@router.post(
    "/bot/relay/claim",
    response_model=MeetRelayClaimResponse,
    summary="Heartbeat from a residential Meet relay worker and claim the next queued BotJob",
)
def relay_claim_bot_job(
    req: MeetRelayClaimRequest,
    x_meet_relay_token: Optional[str] = Header(None, alias="X-Meet-Relay-Token"),
    db: Session = Depends(get_db),
):
    _require_meet_relay_token(x_meet_relay_token)
    mark_relay_worker_seen(req.worker_id)

    for _ in range(3):
        job = claim_next_bot_job(db, worker_id=req.worker_id, max_age_seconds=300)
        if not job:
            return MeetRelayClaimResponse(job=None)

        session = db.get(GoogleMeetBotSession, job.session_id)
        if not session or session.status in ("completed", "failed"):
            job.status = "completed"
            job.completed_at = datetime.now(timezone.utc)
            db.commit()
            continue

        return MeetRelayClaimResponse(
            job=MeetRelayJobPayload(
                job_id=job.id,
                session_id=session.id,
                decision_id=session.decision_id,
                meet_url=job.meet_url,
                bot_name=job.bot_name,
                language=job.language,
            )
        )
    return MeetRelayClaimResponse(job=None)


@router.post(
    "/bot/relay/jobs/{job_id}/event",
    response_model=MeetRelayEventResponse,
    summary="Receive status, heartbeat, or transcribed speech chunks from a residential relay worker",
)
def relay_report_job_event(
    job_id: int,
    req: MeetRelayEventRequest,
    x_meet_relay_token: Optional[str] = Header(None, alias="X-Meet-Relay-Token"),
    db: Session = Depends(get_db),
):
    _require_meet_relay_token(x_meet_relay_token)
    mark_relay_worker_seen(req.worker_id)

    job = db.get(BotJob, job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Bot job not found")
    if job.worker_id and job.worker_id != req.worker_id:
        raise HTTPException(status_code=403, detail="Bot job is locked by another worker.")

    session = db.get(GoogleMeetBotSession, job.session_id)
    if not session:
        raise HTTPException(status_code=404, detail="Bot session not found")

    meta = dict(session.metadata_json or {})
    meta["relay_worker_id"] = req.worker_id
    if req.pending_chunks is not None:
        meta["relay_pending_chunks"] = max(0, int(req.pending_chunks))
    if req.buffered_seconds is not None:
        meta["relay_buffered_seconds"] = max(0, int(req.buffered_seconds))

    allowed_statuses = {"connecting", "active", "transcribing", "completed", "failed"}
    if req.event_type == "status":
        if req.status in allowed_statuses and session.status != "completed":
            session.status = req.status
        if req.note and session.status != "completed":
            meta["runner_note"] = req.note
        if req.status in ("completed", "failed"):
            meta["relay_pending_chunks"] = 0
            meta["relay_buffered_seconds"] = 0
    elif req.event_type == "progress":
        if session.status not in ("completed", "failed"):
            if req.note:
                meta["runner_note"] = req.note
            if req.increment_chunk:
                meta["audio_chunks_received"] = int(meta.get("audio_chunks_received") or 0) + 1
    elif req.event_type == "transcript":
        clean_text = (req.text or "").strip()
        if clean_text and (req.allow_completed or session.status not in ("completed", "failed")):
            if req.increment_chunk:
                meta["audio_chunks_received"] = int(meta.get("audio_chunks_received") or 0) + 1
            session.metadata_json = meta
            flag_modified(session, "metadata_json")
            db.commit()
            session = ingest_speech_chunk(
                db=db,
                session=session,
                text=clean_text,
                speaker=(req.speaker or "Meeting Audio").strip() or "Meeting Audio",
            )
            return MeetRelayEventResponse(
                ok=True,
                should_stop=session.status in ("completed", "failed"),
                session_status=session.status,
            )
    elif req.event_type in ("complete", "failed"):
        job.status = "completed" if req.event_type == "complete" else "failed"
        job.completed_at = datetime.now(timezone.utc)
        if req.error_message:
            job.error_message = req.error_message[:500]
        meta["relay_pending_chunks"] = 0
        meta["relay_buffered_seconds"] = 0
        if req.event_type == "failed" and session.status not in ("completed", "failed"):
            session.status = "failed"
            meta["runner_note"] = req.note or req.error_message or "Local relay worker failed."

    session.metadata_json = meta
    flag_modified(session, "metadata_json")
    db.commit()
    db.refresh(session)
    return MeetRelayEventResponse(
        ok=True,
        should_stop=session.status in ("completed", "failed"),
        session_status=session.status,
    )
