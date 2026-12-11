import logging
import json
from typing import List, Optional
from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.database import get_db
import re
from datetime import datetime, timezone
from fastapi.responses import PlainTextResponse, JSONResponse, Response
from app.models import Decision, User, AnalysisSnapshot, RoadmapRecord, Attachment
from app.config import settings
from app.schemas import (
    DecisionSynthesis,
    RoadmapData,
    RoadmapUpdateRequest,
    SnapshotDetail,
    SnapshotSummary,
    SynthesisRequest,
    OverrideRequest,
)
from app.services.recommendation import (
    run_decision_synthesis,
    generate_domain_grounded_roadmap,
    validate_and_sanitize_roadmap_for_domain,
)
from app.services.smart_ledger import get_or_build_smart_ledger
from app.services.report_generator import (
    generate_decision_markdown_report,
    generate_decision_json_report,
    generate_decision_latex_report,
    generate_decision_interactive_pdf,
)
from app.auth import get_current_user, verify_ownership, verify_decision_access

logger = logging.getLogger("decisionlens.api.roadmap")

router = APIRouter(prefix="/decisions", tags=["Synthesis & Roadmap"])


@router.post(
    "/{decision_id}/synthesis",
    response_model=DecisionSynthesis,
    status_code=status.HTTP_200_OK,
    summary="Execute Final Decision Synthesis & Generate Roadmap",
)
def create_decision_synthesis(
    decision_id: int,
    payload: SynthesisRequest = SynthesisRequest(),
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Synthesize all inputs, resolved gaps, web research citations, and framework outputs
    into a grounded recommendation or conditional next step, alternatives, evidence,
    assumptions, risks, counterarguments, confidence assessment, and an actionable roadmap.
    Preserves prior analysis versions by creating an immutable AnalysisSnapshot record.
    """
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    try:
        synthesis = run_decision_synthesis(
            decision=decision,
            db=db,
            user_priorities=payload.user_priorities,
            force_mock=payload.force_mock,
        )
        return synthesis
    except Exception as exc:
        logger.error("Synthesis error for decision %s: %s", decision_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Synthesis failed: {str(exc)}",
        )


@router.get(
    "/{decision_id}/synthesis",
    response_model=DecisionSynthesis,
    status_code=status.HTTP_200_OK,
    summary="Get Latest Decision Synthesis",
)
def get_decision_synthesis(
    decision_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve the latest decision synthesis for a decision."""
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    if not decision.recommendation:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="No recommendation synthesis has been generated for this decision yet.",
        )

    rec_dict = dict(decision.recommendation)
    if not rec_dict.get("blunder_shield"):
        from app.services.recommendation import compute_blunder_shield
        analysis_data = decision.analysis or {}
        domain = getattr(decision, "domain", None) or analysis_data.get("domain") or "BUSINESS"
        winner_name = rec_dict.get("canonical_result", {}).get("winner_option_name") or rec_dict.get("headline") or "Primary Strategy"
        alts = rec_dict.get("alternatives_considered", [])
        runner_up_name = next(
            (
                a.get("name")
                for a in alts
                if isinstance(a, dict) and not a.get("is_recommended") and a.get("name")
            ),
            None,
        )
        risks = [r.get("risk") if isinstance(r, dict) else str(r) for r in rec_dict.get("risks_and_mitigations", [])]
        shield_obj = compute_blunder_shield(
            domain=domain,
            top_option_name=winner_name,
            risks=risks,
            runner_up_name=runner_up_name,
            decision_title=decision.title,
            problem_statement=decision.problem_statement or decision.title,
            decision_id=decision.id,
        )
        rec_dict["blunder_shield"] = shield_obj.model_dump()
        decision.recommendation = rec_dict
        db.commit()

    return DecisionSynthesis.model_validate(decision.recommendation)


@router.put(
    "/{decision_id}/synthesis/override",
    response_model=DecisionSynthesis,
    status_code=status.HTTP_200_OK,
    summary="Record or Revert Leadership Sovereign Override",
)
def record_decision_override(
    decision_id: int,
    payload: OverrideRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Allow executive leadership to sovereignly adopt, override, or revert the winner.
    Respects human-in-the-loop governance by persisting leadership rationale.
    """
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    if not decision.recommendation or not isinstance(decision.recommendation, dict):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Cannot override: Decision has not been synthesized yet.",
        )

    rec = dict(decision.recommendation)
    canonical = dict(rec.get("canonical_result") or {})
    prev_winner = canonical.get("winner_option_name") or rec.get("headline", "Option C")

    if payload.revert_to_ai:
        rec.pop("override", None)
        if canonical:
            canonical.pop("override", None)
            rec["canonical_result"] = canonical
        orig_winner = canonical.get("winner_option_name") or "Primary Recommendation"
        rec["headline"] = f"Executive Mandate: Proceed with '{orig_winner}'"
    else:
        if not payload.overridden_winner:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="overridden_winner must be specified when recording an override.",
            )
        override_data = {
            "overridden_winner": payload.overridden_winner,
            "reason": payload.reason or "Strategic mandate set by leadership.",
            "overridden_by": getattr(current_user, "email", "Executive Lead"),
            "previous_winner": prev_winner,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        rec["override"] = override_data
        if canonical:
            canonical["override"] = override_data
            rec["canonical_result"] = canonical
        rec["headline"] = f"Executive Override: Proceed with '{payload.overridden_winner}'"

    decision.recommendation = rec
    flag_modified(decision, "recommendation")
    db.commit()
    db.refresh(decision)

    return DecisionSynthesis.model_validate(decision.recommendation)


@router.get(
    "/{decision_id}/synthesis/snapshots",
    response_model=List[SnapshotSummary],
    status_code=status.HTTP_200_OK,
    summary="List Immutable Analysis Snapshots",
)
def list_analysis_snapshots(
    decision_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve all historical immutable analysis snapshots for a decision, ordered newest first."""
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    snapshots = (
        db.query(AnalysisSnapshot)
        .filter(AnalysisSnapshot.decision_id == decision_id)
        .order_by(AnalysisSnapshot.version.desc())
        .all()
    )
    return snapshots


@router.get(
    "/{decision_id}/synthesis/snapshots/{snapshot_id}",
    response_model=SnapshotDetail,
    status_code=status.HTTP_200_OK,
    summary="Get Specific Analysis Snapshot Details",
)
def get_analysis_snapshot_detail(
    decision_id: int,
    snapshot_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve a specific historical immutable snapshot preserving exact prior analysis state."""
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    snapshot = (
        db.query(AnalysisSnapshot)
        .filter(
            AnalysisSnapshot.id == snapshot_id,
            AnalysisSnapshot.decision_id == decision_id,
        )
        .first()
    )
    if not snapshot:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Analysis snapshot with ID {snapshot_id} not found for this decision",
        )

    return snapshot


@router.get(
    "/{decision_id}/roadmap",
    response_model=RoadmapData,
    status_code=status.HTTP_200_OK,
    summary="Get Active Execution Roadmap",
)
def get_active_roadmap(
    decision_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """Retrieve the current active editable execution roadmap."""
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    active_record = (
        db.query(RoadmapRecord)
        .filter(
            RoadmapRecord.decision_id == decision_id,
            RoadmapRecord.is_active.is_(True),
        )
        .order_by(RoadmapRecord.version.desc())
        .first()
    )

    # Domain-aware self-healing check: ensure active roadmap matches decision domain
    domain_val = getattr(decision, "domain", "") or ""
    if domain_val == "AUTO" or not domain_val:
        from app.services.framework_engine import detect_decision_domain
        domain_val = detect_decision_domain(decision)

    target_roadmap_data = None
    if active_record:
        target_roadmap_data = RoadmapData(
            title=active_record.title,
            phases=active_record.phases,
        )
    elif decision.roadmap and "phases" in decision.roadmap:
        target_roadmap_data = RoadmapData.model_validate(decision.roadmap)

    if target_roadmap_data:
        sanitized = validate_and_sanitize_roadmap_for_domain(
            roadmap=target_roadmap_data,
            domain=domain_val,
            decision_title=decision.title or "",
            problem_statement=decision.problem_statement or "",
        )
        if sanitized.phases != target_roadmap_data.phases:
            logger.info("Self-healed cross-domain contaminated roadmap for decision %s", decision_id)
            clean_phases = [p.model_dump() for p in sanitized.phases]
            if active_record:
                active_record.phases = clean_phases
                active_record.title = sanitized.title
                flag_modified(active_record, "phases")
            else:
                active_record = RoadmapRecord(
                    decision_id=decision.id,
                    owner_id=decision.owner_id,
                    version=1,
                    title=sanitized.title,
                    phases=clean_phases,
                    is_active=True,
                )
                db.add(active_record)

            if isinstance(decision.roadmap, dict):
                decision.roadmap["phases"] = clean_phases
                decision.roadmap["title"] = sanitized.title
                flag_modified(decision, "roadmap")
            if isinstance(decision.recommendation, dict) and "roadmap" in decision.recommendation:
                decision.recommendation["roadmap"] = sanitized.model_dump()
                flag_modified(decision, "recommendation")

            db.commit()
            if active_record:
                db.refresh(active_record)
            return sanitized

        return target_roadmap_data

    raise HTTPException(
        status_code=status.HTTP_404_NOT_FOUND,
        detail="No roadmap has been generated for this decision yet.",
    )


@router.put(
    "/{decision_id}/roadmap",
    response_model=RoadmapData,
    status_code=status.HTTP_200_OK,
    summary="Update/Edit Execution Roadmap",
)
def update_active_roadmap(
    decision_id: int,
    payload: RoadmapUpdateRequest,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Allow the user to edit roadmap tasks, phases, owners, and completion toggles.
    Preserves prior analysis snapshot versions without mutation.
    """
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    # Fetch active record or create one
    active_record = (
        db.query(RoadmapRecord)
        .filter(
            RoadmapRecord.decision_id == decision_id,
            RoadmapRecord.is_active.is_(True),
        )
        .order_by(RoadmapRecord.version.desc())
        .first()
    )

    domain_val = getattr(decision, "domain", "") or "BUSINESS"
    if domain_val == "AUTO" or not domain_val:
        from app.services.framework_engine import detect_decision_domain
        domain_val = detect_decision_domain(decision)

    sanitized = validate_and_sanitize_roadmap_for_domain(
        roadmap=payload,
        domain=domain_val,
        decision_title=decision.title or "",
        problem_statement=decision.problem_statement or "",
    )

    updated_phases = [p.model_dump() for p in sanitized.phases]
    updated_title = sanitized.title or payload.title or (active_record.title if active_record else "Implementation Roadmap")
    kickoff_anchor = payload.start_date or payload.kickoff_date or (decision.roadmap.get("kickoff_date") if isinstance(decision.roadmap, dict) else None)

    if active_record:
        active_record.phases = updated_phases
        active_record.title = updated_title
    else:
        active_record = RoadmapRecord(
            decision_id=decision.id,
            owner_id=decision.owner_id,
            version=1,
            title=updated_title,
            phases=updated_phases,
            is_active=True,
        )
        db.add(active_record)

    # Sync to decision model
    decision.roadmap = {
        "title": updated_title,
        "phases": updated_phases,
        "start_date": kickoff_anchor,
        "kickoff_date": kickoff_anchor,
    }

    db.commit()
    db.refresh(active_record)

    return RoadmapData(
        title=active_record.title,
        phases=active_record.phases,
        start_date=kickoff_anchor,
        kickoff_date=kickoff_anchor,
    )


# ==========================================
# Phase 11: Comprehensive Report Export
# ==========================================

@router.get(
    "/{decision_id}/export",
    summary="Export Comprehensive Decision Brief",
)
def export_decision_report(
    decision_id: int,
    format: str = "markdown",  # "markdown", "json", "latex", "tex", or "pdf"
    download: bool = False,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Generate an executive decision brief covering all intelligence stages.
    Supports interactive PDF, publication-ready LaTeX (.tex), Markdown, and JSON.
    """
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", decision.title)[:40] or f"decision_{decision.id}"
    fmt = format.lower().strip()

    # 1. Interactive PDF format (compiled via PyLaTeX with ReportLab fallback)
    if fmt in ("pdf", "latex_pdf", "pylatex_pdf", "pylatex"):
        from app.services.report_generator import compile_latex_with_pylatex
        tex_source = generate_decision_latex_report(decision)
        compiled_latex_pdf = compile_latex_with_pylatex(tex_source)
        pdf_bytes = compiled_latex_pdf if compiled_latex_pdf else generate_decision_interactive_pdf(decision)
        disposition = "attachment" if download else "inline"
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f"{disposition}; filename=\"{slug}_decision_dossier.pdf\""},
        )

    # 2. Interactive LaTeX format
    if fmt in ("latex", "tex"):
        tex_content = generate_decision_latex_report(decision)
        if download:
            return PlainTextResponse(
                content=tex_content,
                media_type="application/x-latex",
                headers={"Content-Disposition": f"attachment; filename=\"{slug}_decision_dossier.tex\""},
            )
        return {
            "decision_id": decision.id,
            "title": decision.title,
            "format": "latex",
            "content": tex_content,
        }

    # 3. JSON format
    if fmt == "json":
        json_data = generate_decision_json_report(decision)
        if download:
            return JSONResponse(
                content=json_data,
                headers={"Content-Disposition": f"attachment; filename=\"{slug}_decision_brief.json\""},
            )
        return json_data

    # 4. Markdown format (default)
    md_content = generate_decision_markdown_report(decision)
    if download:
        return PlainTextResponse(
            content=md_content,
            media_type="text/markdown",
            headers={"Content-Disposition": f"attachment; filename=\"{slug}_decision_brief.md\""},
        )

    return {
        "decision_id": decision.id,
        "title": decision.title,
        "format": "markdown",
        "content": md_content,
    }


@router.post(
    "/{decision_id}/export/save",
    summary="Save Exported Decision Brief to Attachments Library",
)
def save_decision_report_export(
    decision_id: int,
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
):
    """
    Generates the executive decision brief bundle (PDF, LaTeX .tex, and Markdown)
    and saves them as official attachment records in storage and database,
    making them permanently retrievable in the attachments library.
    """
    decision = db.query(Decision).filter(Decision.id == decision_id).first()
    if not decision:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Decision with ID {decision_id} not found",
        )
    verify_decision_access(db, decision, current_user)

    slug = re.sub(r"[^a-zA-Z0-9_-]", "_", decision.title)[:40] or f"decision_{decision.id}"
    timestamp_suffix = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")

    # 1. Generate & Save Markdown
    md_content = generate_decision_markdown_report(decision)
    md_filename = f"{slug}_Executive_Brief_{timestamp_suffix}.md"
    md_storage_path = settings.storage_path / f"export_{decision_id}_{timestamp_suffix}.md"
    with open(md_storage_path, "w", encoding="utf-8") as f:
        f.write(md_content)

    att_md = Attachment(
        owner_id=current_user.id,
        decision_id=decision.id,
        original_name=md_filename,
        stored_path=str(md_storage_path),
        media_type="text/markdown",
        file_size=len(md_content.encode("utf-8")),
        extracted_text=md_content,
    )
    db.add(att_md)

    # 2. Generate & Save Interactive LaTeX (.tex)
    tex_content = generate_decision_latex_report(decision)
    tex_filename = f"{slug}_Executive_Dossier_{timestamp_suffix}.tex"
    tex_storage_path = settings.storage_path / f"export_{decision_id}_{timestamp_suffix}.tex"
    with open(tex_storage_path, "w", encoding="utf-8") as f:
        f.write(tex_content)

    att_tex = Attachment(
        owner_id=current_user.id,
        decision_id=decision.id,
        original_name=tex_filename,
        stored_path=str(tex_storage_path),
        media_type="application/x-latex",
        file_size=len(tex_content.encode("utf-8")),
        extracted_text=tex_content,
    )
    db.add(att_tex)

    # 3. Generate & Save Interactive Dossier PDF (.pdf via PyLaTeX)
    from app.services.report_generator import compile_latex_with_pylatex
    compiled_pylatex_pdf = compile_latex_with_pylatex(tex_content)
    pdf_bytes = compiled_pylatex_pdf if compiled_pylatex_pdf else generate_decision_interactive_pdf(decision)
    pdf_filename = f"{slug}_Executive_Dossier_{timestamp_suffix}.pdf"
    pdf_storage_path = settings.storage_path / f"export_{decision_id}_{timestamp_suffix}.pdf"
    with open(pdf_storage_path, "wb") as f:
        f.write(pdf_bytes)

    att_pdf = Attachment(
        owner_id=current_user.id,
        decision_id=decision.id,
        original_name=pdf_filename,
        stored_path=str(pdf_storage_path),
        media_type="application/pdf",
        file_size=len(pdf_bytes),
        extracted_text=f"DecisionLens Interactive PDF Executive Dossier: {decision.title}",
    )
    db.add(att_pdf)

    db.commit()
    db.refresh(att_pdf)

    return {
        "attachment_id": att_pdf.id,
        "filename": md_filename,
        "pdf_filename": pdf_filename,
        "latex_filename": tex_filename,
        "file_size": len(pdf_bytes),
        "content": md_content,
        "created_at": att_pdf.created_at.isoformat(),
        "message": "Executive Dossier Bundle (PDF, LaTeX, and Markdown) successfully saved to attachments library.",
    }


@router.post(
    "/{decision_id}/live-cost-receipt",
    status_code=status.HTTP_200_OK,
    summary="Get or compute persisted Smart Savings & Proof Ledger grounded in Stage 1-3 + interactive calibrator",
)
def fetch_live_cost_receipt(
    decision_id: int,
    force_refresh: bool = Query(
        False,
        description="Bypass persisted ledger and recompute from current context & market pricing",
    ),
    force_mock: bool = Query(
        False,
        description="Deterministic offline computation without live web/LLM calls",
    ),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
):
    """
    Connect Stage 1 (notes, transcript, attachments), Stage 2 (facts, resolved gaps, research),
    and Stage 3 (MAUT winner & score) into a deterministic 5-pillar Smart Savings & Proof Ledger
    (Money, Time/Effort, Distance, Fuel/Energy, Environment CO2e + Execution Guardrail) persisted in
    decision.recommendation['live_ledger'] for stable cross-reload rendering.
    """
    decision = db.get(Decision, decision_id)
    if not decision:
        raise HTTPException(status_code=404, detail="Decision not found")
    verify_decision_access(db, decision, current_user)

    try:
        return get_or_build_smart_ledger(
            decision=decision,
            db=db,
            force_refresh=force_refresh,
            force_mock=force_mock,
        )
    except Exception as exc:
        logger.exception("Smart ledger computation failed for decision %s: %s", decision_id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Smart ledger computation failed: {exc}",
        )
