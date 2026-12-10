import json
import logging
import re
from typing import Any, Dict, List, Optional
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Decision
from app.schemas import (
    ActionItem,
    MeetingTakeawaysResponse,
    SilentRiskItem,
)
from app.services.ai import call_gemini_direct_rest, get_llm_client_and_model

logger = logging.getLogger("decisionlens.services.meeting_takeaways")


def _collect_meeting_grounding(
    decision: Decision,
    query_text: str,
    db: Optional[Session] = None,
) -> Dict[str, Any]:
    """Gather attached docs, multi-domain standards with URLs, and Stage 6 folder outcomes."""
    doc_hits: List[Dict[str, str]] = []
    domain_hits: List[Dict[str, str]] = []
    outcome_hits: List[Dict[str, Any]] = []

    dec_id = getattr(decision, "id", None)
    if dec_id:
        try:
            from app.services.rag.document_rag import get_document_rag_service

            doc_rag = get_document_rag_service()
            if doc_rag.has_indexed_documents(dec_id):
                for exc in doc_rag.retrieve_relevant_excerpts(dec_id, query=query_text, top_k=3):
                    meta = exc.get("metadata") or {}
                    if meta.get("source_type") in ("transcript", "decision_brief"):
                        continue
                    snippet = " ".join((exc.get("content") or "").split())[:260]
                    if snippet:
                        doc_hits.append({
                            "document_name": meta.get("document_name") or "Attached Document",
                            "snippet": snippet,
                        })
        except Exception as exc:
            logger.debug("Document RAG skipped in meeting takeaways: %s", exc)

    try:
        from app.services.rag.domain_rag import get_domain_rag_service

        dom_svc = get_domain_rag_service()
        _, hits = dom_svc.guidelines_for_decision(decision, query_text, top_k=3)
        for h in hits[:4]:
            meta = h.get("metadata") or {}
            snippet = " ".join((h.get("content") or "").split())[:240]
            if snippet:
                domain_hits.append({
                    "domain": (meta.get("domain") or "general").upper(),
                    "source_title": meta.get("source_title") or "Authoritative Standard",
                    "source_url": meta.get("source_url") or "",
                    "snippet": snippet,
                })
    except Exception as exc:
        logger.debug("Multi-domain RAG skipped in meeting takeaways: %s", exc)

    for o in (getattr(decision, "outcomes", None) or []):
        outcome_hits.append({
            "source": f"This Decision (Day {getattr(o, 'days_since_decision', 0)})",
            "chosen_option": getattr(o, "chosen_option", None) or "N/A",
            "utility_rating": getattr(o, "utility_rating", None),
            "implementation_status": getattr(o, "implementation_status", None) or "N/A",
            "lessons": (getattr(o, "lessons_learned", None) or getattr(o, "what_worked_well", None) or "")[:220],
            "challenges": [str(c) for c in (getattr(o, "unexpected_challenges", None) or [])[:2]],
        })

    if db is not None and getattr(decision, "folder_id", None):
        try:
            from app.services.folder_context import get_folder_precedents

            for p in get_folder_precedents(decision, db, limit=5):
                oi = p.get("outcome_info")
                if oi:
                    outcome_hits.append({
                        "source": f"Prior Decision #{p.get('id')}: {p.get('title')}",
                        "chosen_option": oi.get("chosen_option") or "N/A",
                        "utility_rating": oi.get("utility_rating"),
                        "implementation_status": oi.get("implementation_status") or "N/A",
                        "lessons": (oi.get("lessons_learned") or "")[:220],
                        "challenges": [str(c) for c in (oi.get("unexpected_challenges") or [])[:2]],
                    })
        except Exception as exc:
            logger.debug("Folder precedents skipped in meeting takeaways: %s", exc)

    return {
        "doc_hits": doc_hits,
        "domain_hits": domain_hits,
        "outcome_hits": outcome_hits,
    }


def generate_meeting_takeaways(
    decision: Decision,
    notes: Optional[List[Dict[str, Any]]] = None,
    transcript: Optional[str] = None,
    agenda: Optional[str] = None,
    force_mock: bool = False,
    db: Optional[Session] = None,
) -> MeetingTakeawaysResponse:
    """
    Synthesize enterprise meeting takeaways, silent stakeholder caveats,
    and action items into executive-ready outputs (Slack & Email formats).
    """
    title = decision.title
    active_transcript = (transcript or decision.transcript or "").strip()
    active_agenda = (agenda or decision.problem_statement or decision.description or title).strip()
    active_notes = notes or []

    # Check if notes are also in decision description or local format
    caveats: List[SilentRiskItem] = []
    for n in active_notes:
        cat = n.get("category", "risk")
        content = n.get("content", "")
        author = n.get("author", "Team Member")
        sev = "high" if cat in {"risk", "constraint"} else "medium"
        caveats.append(SilentRiskItem(role=author, category=cat, note=content, severity=sev))

    grounding_query = f"{title} {active_agenda} {active_transcript[:900]}".strip()
    grounding = _collect_meeting_grounding(decision, grounding_query, db=db)
    doc_hits = grounding["doc_hits"]
    domain_hits = grounding["domain_hits"]
    outcome_hits = grounding["outcome_hits"]

    if not force_mock:
        try:
            # Attempt LLM-based structured synthesis
            client, model, provider = get_llm_client_and_model(task="structuring")
            system_prompt = (
                "You are the Executive Meeting Synthesis Engine for DecisionLens. "
                "Analyze meeting dialogue, verbatim transcripts, stakeholder caveats, attached documents, "
                "multi-domain authoritative standards, and historical Stage 6 outcomes to extract grounded decisions, "
                "blind spots/contradictions, and assignable action items.\n"
                "Rules:\n"
                "- Actively cross-check meeting claims against Attached Documents, Multi-Domain Standards (include source URLs when relevant), "
                "and Stage 6 Outcomes/Precedents (citing utility ratings like X/10 and past challenges).\n"
                "- Surface any contradiction or unaddressed regulatory/cost/technical blind spot in hidden_risks and unresolved_questions.\n"
                "Return ONLY a valid JSON object matching this schema:\n"
                "{\n"
                '  "executive_summary": "Crisp 2-3 sentence overview of the meeting outcome, cross-checked against docs/standards/past outcomes",\n'
                '  "decisions_made": ["Decision 1", "Decision 2"],\n'
                '  "hidden_risks": [{"role": "DevOps / SRE | Legal / DPDP | Organizational Memory", "category": "risk", "note": "...", "severity": "high"}],\n'
                '  "action_items": [{"task": "...", "owner": "...", "priority": "high", "deadline": "This sprint"}],\n'
                '  "unresolved_questions": ["Question 1", "Question 2"],\n'
                '  "slack_markdown": "Full formatted Slack mrkdwn ready to paste into #engineering-leadership",\n'
                '  "email_body": "Full formatted executive email ready to send to leadership team"\n'
                "}"
            )

            doc_block = "\n".join(f"- [{d['document_name']}] {d['snippet']}" for d in doc_hits) or "None uploaded."
            domain_block = "\n".join(
                f"- [{d['domain']}] {d['source_title']}"
                + (f" ({d['source_url']})" if d['source_url'] else "")
                + f": {d['snippet']}"
                for d in domain_hits
            ) or "None retrieved."
            outcome_block = "\n".join(
                f"- {o['source']} | Option: {o['chosen_option']} | Utility: {o['utility_rating'] or 'N/A'}/10 | "
                f"Lessons: {o['lessons']}"
                + (f" | Challenges: {'; '.join(o['challenges'])}" if o["challenges"] else "")
                for o in outcome_hits[:4]
            ) or "No prior Stage 6 outcomes recorded."

            user_prompt = (
                f"MEETING TITLE: {title}\n"
                f"AGENDA & SCOPE: {active_agenda}\n\n"
                f"VERBATIM TRANSCRIPT:\n{active_transcript or 'No audio transcript captured.'}\n\n"
                f"SILENT STAKEHOLDER CAVEATS & OBJECTIONS:\n"
                + "\n".join([f"- [{c.category.upper()}] {c.role}: {c.note}" for c in caveats] or ["None logged."])
                + f"\n\nATTACHED DOCUMENTS:\n{doc_block}\n\n"
                + f"MULTI-DOMAIN AUTHORITATIVE STANDARDS:\n{domain_block}\n\n"
                + f"STAGE 6 OUTCOMES & FOLDER PRECEDENTS:\n{outcome_block}"
            )

            raw_json = None
            if client is not None:
                resp = client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "system", "content": system_prompt},
                        {"role": "user", "content": user_prompt},
                    ],
                    response_format={"type": "json_object"},
                    temperature=0.2,
                )
                raw_json = resp.choices[0].message.content

            if not raw_json and (settings.gemini_api_key or settings.google_api_key):
                gemini_key = (settings.gemini_api_key or settings.google_api_key).strip()
                fallback_model = settings.gemini_structuring_model or settings.gemini_model or "gemini-2.5-flash"
                raw_json = call_gemini_direct_rest(
                    model=fallback_model,
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    api_key=gemini_key,
                )

            if raw_json:
                data = json.loads(raw_json)
                return MeetingTakeawaysResponse(
                    decision_id=decision.id,
                    meeting_title=title,
                    executive_summary=data.get("executive_summary", f"Deliberation convened regarding {title}."),
                    decisions_made=data.get("decisions_made", [f"Aligned on evaluating strategic direction for {title}"]),
                    hidden_risks=[SilentRiskItem(**r) for r in data.get("hidden_risks", [])] or caveats,
                    action_items=[ActionItem(**a) for a in data.get("action_items", [])],
                    unresolved_questions=data.get("unresolved_questions", []),
                    slack_markdown=data.get("slack_markdown", ""),
                    email_body=data.get("email_body", ""),
                )
        except Exception as exc:
            logger.warning("LLM meeting takeaways generation failed (%s). Falling back to dynamic algorithmic extraction.", exc)

    # Epistemic Grounded Fallback (Deterministic, Transcript + Docs + Multi-Domain + Outcomes)
    transcript_sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?])\s+|\n+", active_transcript)
        if len(s.strip()) >= 20
    ]

    # 1. Decisions Made: extract from transcript signals or agenda scope
    decision_signals = [
        s for s in transcript_sentences
        if any(k in s.lower() for k in ("decided", "agreed", "approved", "reject", "choose", "stay on", "keep ", "replace", "target"))
    ]
    decisions_made = [s[:160] for s in decision_signals[:3]]
    if not decisions_made:
        decisions_made = [
            f"Consensus reached to advance deliberation on {title} into multi-lens structuring.",
            f"Scoped operational boundaries based on {active_agenda[:110]}",
        ]

    # Augment silent caveats dynamically with Stage 6 outcome lessons & multi-domain blind spots
    combined_risks: List[SilentRiskItem] = list(caveats)
    for o in outcome_hits[:2]:
        challenge_note = "; ".join(o["challenges"]) if o["challenges"] else o["lessons"]
        if challenge_note:
            combined_risks.append(
                SilentRiskItem(
                    role="Organizational Memory (Stage 6)",
                    category="precedent_warning",
                    note=f"{o['source']} (Utility {o['utility_rating'] or 'N/A'}/10): {challenge_note[:180]}",
                    severity="high" if (o.get("utility_rating") or 10) <= 6 else "medium",
                )
            )
    for d in domain_hits[:2]:
        ref = f" ({d['source_title']} — {d['source_url']})" if d["source_url"] else f" ({d['source_title']})"
        combined_risks.append(
            SilentRiskItem(
                role=f"{d['domain']} Advisor",
                category="domain_standard",
                note=f"{d['snippet'][:160]}{ref}",
                severity="medium",
            )
        )

    # 2. Action Items: dynamically derived from caveats, transcripts, docs, and outcomes
    action_items: List[ActionItem] = []
    for c in combined_risks[:4]:
        action_items.append(
            ActionItem(
                task=f"Resolve {c.category.replace('_', ' ')} flagged by {c.role}: '{c.note[:90]}'",
                owner=c.role.split("(")[0].strip("[] "),
                priority="high" if c.severity == "high" else "medium",
                deadline="Next technical review",
            )
        )
    if not action_items:
        action_items.append(
            ActionItem(
                task=f"Benchmark options against workspace constraints and uploaded evidence for {title}",
                owner="Lead Owner",
                priority="high",
                deadline="End of Week",
            )
        )

    # 3. Unresolved Questions: extract transcript questions + doc/domain checks
    transcript_questions = [s for s in transcript_sentences if "?" in s]
    unresolved: List[str] = [q[:160] for q in transcript_questions[:3]]
    for d in domain_hits[:2]:
        q_item = f"[{d['domain']}] How does the chosen path satisfy {d['source_title']}?"
        if d["source_url"]:
            q_item += f" ({d['source_url']})"
        if q_item not in unresolved:
            unresolved.append(q_item)
    if not unresolved:
        unresolved.append(f"What measurable 30-day success thresholds govern {title}?")

    exec_summary = (
        f"Deliberated on '{title}' with {len(caveats)} silent caveat(s), "
        f"{len(domain_hits)} cross-domain standard(s), {len(doc_hits)} doc excerpt(s), "
        f"and {len(outcome_hits)} Stage 6 outcome precedent(s) reviewed."
    )

    # Format Slack Markdown
    slack_md = (
        f"*📢 Executive Meeting Minutes: {title}*\n"
        f"• *Status:* Scoped & Cross-Checked in DecisionLens\n"
        f"• *Summary:* {exec_summary}\n\n"
        f"*🎯 Decisions Made:*\n"
        + "\n".join([f"• {d}" for d in decisions_made])
        + "\n\n*⚠️ Hidden Risks, Domain Standards & Past Outcomes:*\n"
        + ("\n".join([f"• *[{c.role}]* ({c.category.upper()}): {c.note}" for c in combined_risks]) if combined_risks else "• No active objections submitted.")
        + "\n\n*📋 Action Item Matrix:*\n"
        + "\n".join([f"• [ ] *{a.task}* — Owner: `{a.owner}` | Due: {a.deadline} ({a.priority.upper()})" for a in action_items])
        + f"\n\n🔗 _Full Deliberation Dossier: DecisionLens Room #{decision.id}_"
    )

    # Format Email Body
    email_body = (
        f"Subject: [Minutes & Takeaways] {title} - Decision Deliberation #{decision.id}\n\n"
        f"Team,\n\n"
        f"Here are the executive minutes and actionable takeaways from today's deliberation on {title}.\n\n"
        f"1. EXECUTIVE SUMMARY\n"
        f"{exec_summary}\n\n"
        f"2. KEY DECISIONS MADE\n"
        + "\n".join([f"- {d}" for d in decisions_made])
        + "\n\n3. RISKS, DOMAIN STANDARDS & OUTCOME PRECEDENTS\n"
        + ("\n".join([f"- [{c.category.upper()}] {c.role}: {c.note}" for c in combined_risks]) if combined_risks else "- None recorded.")
        + "\n\n4. ACTION ITEMS & DELIVERABLES\n"
        + "\n".join([f"- {a.task} | Owner: {a.owner} | Priority: {a.priority.capitalize()} | Due: {a.deadline}" for a in action_items])
        + "\n\n5. UNRESOLVED QUESTIONS FOR FOLLOW-UP\n"
        + "\n".join([f"- {q}" for q in unresolved])
        + f"\n\nBest regards,\nDecisionLens Deliberation Studio"
    )

    return MeetingTakeawaysResponse(
        decision_id=decision.id,
        meeting_title=title,
        executive_summary=exec_summary,
        decisions_made=decisions_made,
        hidden_risks=combined_risks,
        action_items=action_items,
        unresolved_questions=unresolved,
        slack_markdown=slack_md,
        email_body=email_body,
    )
