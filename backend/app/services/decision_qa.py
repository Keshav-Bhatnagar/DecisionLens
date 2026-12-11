import json
import logging
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session

from app.models import Decision
from app.services.ai import get_llm_client_and_model

logger = logging.getLogger("decisionlens.decision_qa")


def _extract_outcome_summaries(decision: Decision, db: Optional[Session] = None) -> List[Dict[str, Any]]:
    """Collect Stage 6 outcome reviews on this decision and across prior folder records."""
    items: List[Dict[str, Any]] = []
    if getattr(decision, "outcomes", None):
        for o in decision.outcomes:
            items.append({
                "source": f"This Decision (Day {getattr(o, 'days_since_decision', 0)})",
                "chosen_option": o.chosen_option,
                "utility_rating": o.utility_rating,
                "implementation_status": o.implementation_status,
                "lessons_learned": o.lessons_learned or o.what_worked_well or "",
                "challenges": o.unexpected_challenges or [],
            })

    if db is not None and getattr(decision, "folder_id", None):
        try:
            from app.services.folder_context import get_folder_precedents
            for p in get_folder_precedents(decision, db, limit=5):
                oi = p.get("outcome_info")
                if oi:
                    items.append({
                        "source": f"Prior Folder Decision #{p.get('id')}: {p.get('title')}",
                        "chosen_option": oi.get("chosen_option"),
                        "utility_rating": oi.get("utility_rating"),
                        "implementation_status": oi.get("implementation_status"),
                        "lessons_learned": oi.get("lessons_learned") or "",
                        "challenges": oi.get("unexpected_challenges") or [],
                    })
        except Exception as exc:
            logger.debug("Could not load folder precedents in Ask AI: %s", exc)
    return items


def _build_decision_context(
    decision: Decision,
    question: str,
    db: Optional[Session] = None,
) -> Tuple[str, List[str]]:
    """
    Assemble a concise, epistemically grounded context bundle from all stages
    of the decision record, folder outcomes, RAG documents, and multi-domain standards.
    """
    sections: List[str] = []
    sources: List[str] = []

    title = decision.title or f"Decision #{decision.id}"
    domain = decision.domain or "GENERAL"
    sections.append(f"DECISION TITLE: {title}\nDOMAIN: {domain}")

    if decision.problem_statement or decision.description:
        notes = "\n".join(p for p in [decision.problem_statement, decision.description] if p and p.strip())
        if notes:
            sections.append(f"PROBLEM STATEMENT & NOTES:\n{notes}")
            sources.append("Problem Statement & Notes")

    if decision.transcript:
        transcript_snippet = decision.transcript.strip()[:1600]
        sections.append(f"MEETING TRANSCRIPT / NOTES:\n{transcript_snippet}")
        sources.append("Meeting Transcript")

    if decision.points and isinstance(decision.points, dict):
        sf = decision.points
        options = sf.get("options") or sf.get("alternatives") or []
        facts = sf.get("facts") or sf.get("key_facts") or sf.get("points") or []
        constraints = sf.get("constraints") or []
        sf_summary = {
            "options": options[:8],
            "key_facts": facts[:10],
            "constraints": constraints[:8],
        }
        sections.append(f"STAGE 1 STRUCTURED FINDINGS:\n{json.dumps(sf_summary, default=str)}")
        sources.append("Stage 1 Findings")

    raw_gaps = decision.gaps
    if isinstance(raw_gaps, dict):
        gaps = raw_gaps.get("gaps") or raw_gaps.get("items") or []
    elif isinstance(raw_gaps, list):
        gaps = raw_gaps
    else:
        gaps = []

    if gaps:
        resolved_count = sum(1 for g in gaps if isinstance(g, dict) and g.get("is_resolved"))
        open_count = len(gaps) - resolved_count
        gap_lines = []
        for g in gaps[:10]:
            if not isinstance(g, dict):
                continue
            q_text = g.get("question") or g.get("description") or ""
            ans = g.get("user_answer") or g.get("answer") or ("Open / Unresolved" if not g.get("is_resolved") else "Resolved")
            gap_lines.append(f"- {q_text} -> {ans}")
        if gap_lines:
            sections.append("STAGE 2 UNKNOWNS & GAPS:\n" + "\n".join(gap_lines))
            sources.append(f"Stage 2 Gaps ({resolved_count} resolved, {open_count} open)")

    if decision.analysis and isinstance(decision.analysis, dict):
        fa = decision.analysis
        fa_summary = {
            "winner": fa.get("winner") or fa.get("recommended_option"),
            "winner_score": fa.get("winner_score"),
            "option_scores": fa.get("option_scores") or fa.get("scores") or [],
            "red_team_objections": (fa.get("red_team_objections") or [])[:4],
        }
        sections.append(f"MAUT & DECISION GAUNTLET:\n{json.dumps(fa_summary, default=str)}")
        sources.append("MAUT & Gauntlet Scores")

    if decision.recommendation and isinstance(decision.recommendation, dict):
        rec = decision.recommendation
        roadmap = (decision.roadmap if isinstance(decision.roadmap, dict) and decision.roadmap else None) or rec.get("roadmap") or {}
        phases_compact = []
        for ph in (roadmap.get("phases") or [])[:4]:
            if not isinstance(ph, dict):
                continue
            phases_compact.append({
                "title": ph.get("title"),
                "timeline": ph.get("timeline"),
                "tasks": [
                    {"title": t.get("title"), "timeline": t.get("timeline"), "owner": t.get("owner_role")}
                    for t in (ph.get("tasks") or [])[:5]
                    if isinstance(t, dict)
                ],
            })
        rec_summary = {
            "version": rec.get("version"),
            "headline": rec.get("headline"),
            "executive_summary": rec.get("executive_summary"),
            "decision_status": rec.get("decision_status"),
            "risks_and_mitigations": (rec.get("risks_and_mitigations") or [])[:5],
            "conditional_triggers": (rec.get("conditional_triggers") or [])[:5],
            "roadmap_phases": phases_compact,
        }
        sections.append(f"STAGE 3 SYNTHESIS & ROADMAP:\n{json.dumps(rec_summary, default=str)}")
        sources.append(f"Executive Synthesis v{rec.get('version', 1)}")

    # Include indexed document excerpts if available
    try:
        from app.services.rag.document_rag import get_document_rag_service

        doc_rag = get_document_rag_service()
        if doc_rag.has_indexed_documents(decision.id):
            excerpts = doc_rag.retrieve_relevant_excerpts(decision.id, query=question, top_k=3)
            if excerpts:
                doc_lines = []
                for idx, exc in enumerate(excerpts, start=1):
                    doc_name = exc.get("metadata", {}).get("document_name", "Document")
                    content = (exc.get("content") or "").strip()[:350]
                    if content:
                        doc_lines.append(f"[{idx}] ({doc_name}): {content}")
                if doc_lines:
                    sections.append("ATTACHED DOCUMENT EXCERPTS:\n" + "\n".join(doc_lines))
                    sources.append(f"Attached Docs ({len(doc_lines)} excerpts)")
    except Exception as exc:
        logger.warning("RAG lookup skipped in decision Q&A for decision %s: %s", decision.id, exc)

    # Include Stage 6 outcome reviews on this decision and prior folder decisions
    outcome_items = _extract_outcome_summaries(decision, db)
    if outcome_items:
        out_lines = []
        for idx, oi in enumerate(outcome_items[:6], start=1):
            challenges_txt = "; ".join(str(c) for c in (oi.get("challenges") or [])[:3])
            out_lines.append(
                f"[{idx}] {oi['source']} | Chosen: {oi.get('chosen_option') or 'N/A'} | "
                f"Status: {oi.get('implementation_status') or 'N/A'} | Utility: {oi.get('utility_rating') or 'N/A'}/10 | "
                f"Lessons: {(oi.get('lessons_learned') or '')[:220]}"
                + (f" | Challenges: {challenges_txt[:180]}" if challenges_txt else "")
            )
        sections.append("STAGE 6 OUTCOME REVIEWS & PRIOR FOLDER PRECEDENTS:\n" + "\n".join(out_lines))
        sources.append("Stage 6 Outcomes & Precedents")

    # Include multi-domain general awareness & authoritative standards
    try:
        from app.services.rag.domain_rag import get_domain_rag_service

        dom_svc = get_domain_rag_service()
        domain_query = f"{decision.title or ''} {decision.problem_statement or ''} {question}".strip()
        _, domain_hits = dom_svc.guidelines_for_decision(decision, domain_query, top_k=3)
        if domain_hits:
            dom_lines = []
            for idx, hit in enumerate(domain_hits[:4], start=1):
                meta = hit.get("metadata") or {}
                dom_name = (meta.get("domain") or "general").upper()
                src_title = meta.get("source_title") or "Authoritative Standard"
                src_url = meta.get("source_url") or ""
                url_part = f" | {src_url}" if src_url else ""
                snippet = " ".join((hit.get("content") or "").split())[:260]
                if snippet:
                    dom_lines.append(f"[{idx}] [{dom_name}] {src_title}{url_part}: {snippet}")
            if dom_lines:
                sections.append("MULTI-DOMAIN GENERAL AWARENESS & STANDARDS:\n" + "\n".join(dom_lines))
                sources.append("Multi-Domain Standards")
    except Exception as exc:
        logger.debug("Multi-domain RAG skipped in decision Q&A for decision %s: %s", decision.id, exc)

    return "\n\n".join(sections), sources


def _build_deterministic_answer(
    decision: Decision,
    question: str,
    outcome_items: Optional[List[Dict[str, Any]]] = None,
) -> str:
    """
    Compute a dynamic, grounded fallback answer from the decision's actual
    scores, gaps, risks, outcomes, and roadmap when no live LLM is configured.
    """
    q_lower = question.lower()
    rec = decision.recommendation if isinstance(decision.recommendation, dict) else {}
    fa = decision.analysis if isinstance(decision.analysis, dict) else {}
    raw_gaps = decision.gaps
    if isinstance(raw_gaps, dict):
        gaps = raw_gaps.get("gaps") or raw_gaps.get("items") or []
    elif isinstance(raw_gaps, list):
        gaps = raw_gaps
    else:
        gaps = []

    headline = rec.get("headline") or fa.get("winner") or decision.title
    summary = rec.get("executive_summary") or decision.problem_statement or ""
    parts: List[str] = [f"Based on the current decision record for **{decision.title or 'this decision'}** ({headline}):"]

    if any(k in q_lower for k in ("risk", "blunder", "downside", "fail", "worry", "concern")):
        risks = rec.get("risks_and_mitigations") or []
        if risks:
            bullets = []
            for r in risks[:3]:
                if isinstance(r, dict):
                    bullets.append(f"- **{r.get('risk', 'Risk')}** — Mitigation: {r.get('mitigation', 'Monitor closely')}")
            if bullets:
                parts.append("**Key Risks & Mitigations:**\n" + "\n".join(bullets))

    if any(k in q_lower for k in ("roadmap", "timeline", "deadline", "week", "day", "schedule", "plan", "task", "next")):
        phases = (rec.get("roadmap") or {}).get("phases") or []
        if phases:
            p_lines = [
                f"- **{p.get('title')}** ({p.get('timeline', 'TBD')}): {len(p.get('tasks') or [])} tasks"
                for p in phases[:3]
                if isinstance(p, dict)
            ]
            parts.append("**Execution Roadmap:**\n" + "\n".join(p_lines))

    if any(k in q_lower for k in ("gap", "unknown", "missing", "question", "assumption")):
        if gaps:
            g_lines = []
            for g in gaps[:4]:
                if isinstance(g, dict):
                    status_lbl = "Resolved" if g.get("is_resolved") else "Open"
                    g_lines.append(f"- [{status_lbl}] {g.get('question') or g.get('description')}")
            parts.append("**Tracked Unknowns & Gaps:**\n" + "\n".join(g_lines))

    if any(k in q_lower for k in ("score", "why", "option", "compare", "alternative", "rank", "maut", "winner")):
        scores = fa.get("option_scores") or fa.get("scores") or []
        if isinstance(scores, list) and scores:
            s_lines = [
                f"- {s.get('option_name') or s.get('name')}: {s.get('total_score') or s.get('score')}/10"
                for s in scores[:4]
                if isinstance(s, dict)
            ]
            if s_lines:
                parts.append("**Evaluated Option Scores:**\n" + "\n".join(s_lines))

    resolved_outcomes = outcome_items if outcome_items is not None else _extract_outcome_summaries(decision)
    if resolved_outcomes and any(
        k in q_lower for k in ("outcome", "history", "lesson", "warn", "60-day", "past", "result", "utility", "rating", "precedent", "folder")
    ):
        o_lines = []
        for oi in resolved_outcomes[:4]:
            challenges_txt = "; ".join(str(c) for c in (oi.get("challenges") or [])[:2])
            o_lines.append(
                f"- **{oi['source']}** (Utility {oi.get('utility_rating') or 'N/A'}/10, {oi.get('implementation_status') or 'N/A'}): "
                f"{(oi.get('lessons_learned') or 'No lesson noted')[:220]}"
                + (f" — Challenges: {challenges_txt[:150]}" if challenges_txt else "")
            )
        parts.append("**Stage 6 Outcomes & Folder Precedents:**\n" + "\n".join(o_lines))

    if len(parts) == 1:
        # Check if the question overlaps meaningfully with the decision summary/problem statement
        q_tokens = {w for w in q_lower.split() if len(w) >= 4}
        summary_low = summary.lower()
        if summary and any(t in summary_low for t in q_tokens):
            parts.append(summary[:500])
        else:
            return "I do not know — this information is not present in the decision record."

    return "\n\n".join(parts)


def answer_decision_question(
    decision: Decision,
    question: str,
    history: Optional[List[Dict[str, str]]] = None,
    force_mock: bool = False,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """
    Answer a follow-up question grounded in the full decision record
    (notes, transcript, Stage 1 findings, Stage 2 gaps, MAUT scores, Stage 3 synthesis & roadmap,
    Stage 6 outcomes & folder precedents, attached docs, and multi-domain standards).
    """
    outcome_items = _extract_outcome_summaries(decision, db)
    context_text, sources = _build_decision_context(decision, question, db=db)

    if not force_mock:
        client, model, provider = get_llm_client_and_model("synthesis")
        if client and provider != "mock":
            system_prompt = (
                "You are DecisionLens's Executive Decision Advisor.\n"
                "Answer the user's question strictly from the provided DECISION RECORD.\n"
                "Rules:\n"
                "- If the information needed to answer the question IS present in the Decision Record, give a thorough, crisp, executive-grade answer citing exact option names, scores, constraints, resolved/open gaps, risks, outcome utility ratings (e.g. X/10), or roadmap timelines.\n"
                "- If the information is NOT present in the Decision Record, do NOT guess, extrapolate, or give generic advice. Reply clearly: \"I do not know — this information is not present in the decision record.\" (you may add 1 short sentence naming what specific data or gap is missing).\n"
                "- Only reference Multi-Domain Standards when directly tied to an option or constraint in the record."
            )

            history_block = ""
            if history:
                recent = history[-6:]
                formatted = []
                for turn in recent:
                    role = (turn.get("role") or "user").upper()
                    content = (turn.get("content") or "").strip()[:500]
                    if content:
                        formatted.append(f"{role}: {content}")
                if formatted:
                    history_block = "RECENT Q&A CONTEXT:\n" + "\n".join(formatted) + "\n\n"

            user_prompt = (
                f"DECISION RECORD:\n{context_text}\n\n"
                f"{history_block}"
                f"USER QUESTION: {question.strip()}"
            )

            try:
                raw_answer: Optional[str] = None
                if provider in ("azure", "gemini", "openai"):
                    resp = client.chat.completions.create(
                        model=model,
                        messages=[
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt},
                        ],
                        temperature=0.2,
                    )
                    raw_answer = resp.choices[0].message.content

                if raw_answer and raw_answer.strip():
                    return {
                        "question": question.strip(),
                        "answer": raw_answer.strip(),
                        "grounded_sources": sources,
                        "provider": provider,
                    }
            except Exception as exc:
                logger.warning("LLM decision Q&A failed, falling back to deterministic synthesis: %s", exc)

    return {
        "question": question.strip(),
        "answer": _build_deterministic_answer(decision, question, outcome_items=outcome_items),
        "grounded_sources": sources,
        "provider": "deterministic",
    }
