"""
Smart Decision Savings & Proof Ledger Engine.

Answers: "How much do you save or gain if you choose the option DecisionLens
recommended over the alternative?" — adapting its metrics strictly to the
decision's field and latest market pricing or route parameters:
- Transport / Logistics / EV / Commute: Distance saved, Fuel saved, Environment harm prevented (CO2e), Cost saved, Transit time reclaimed
- Business / Finance / SaaS / Startup: Direct spend saved, Company profit & margin impact, Team velocity reclaimed
- Software / Cloud Architecture: Live cloud/license spend saved, Engineering hours saved, Server energy/CO2e when cluster nodes are avoided
- Operations / Legal / Governance: Risk/cost exposure avoided, Cycle time reclaimed, Stage 3 verification

Never pads inapplicable metrics with fake numbers or noisy N/A rows.
"""

import hashlib
import json
import logging
import math
import os
import re
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from app.config import settings
from app.models import Attachment, Decision
from app.services.ai import call_gemini_direct_rest, get_llm_client_and_model
from app.services.search import execute_web_search

logger = logging.getLogger("decisionlens.services.smart_ledger")

LEDGER_SCHEMA_VERSION = 3

# IPCC / DEFRA / CEA India published emission factors (kg CO2e per unit)
CO2_KG_PER_LITRE_PETROL = 2.31
CO2_KG_PER_LITRE_DIESEL = 2.68
CO2_KG_PER_KWH_GRID = 0.71  # India CEA weighted average grid factor

# Cloud / on-prem single always-on server/cache node nominal draw (Watts)
DEFAULT_SERVER_NODE_WATTS = 120.0
HOURS_PER_MONTH = 720.0
WEEKS_PER_MONTH = 4.33


def format_compact_currency(
    amount: float, currency_symbol: str = "₹", suffix: str = ""
) -> str:
    """Format monetary values cleanly with INR grouping or standard comma grouping."""
    if not isinstance(amount, (int, float)) or not math.isfinite(amount):
        amount = 0.0
    sign = "-" if amount < 0 else ""
    abs_val = abs(amount)

    if currency_symbol == "₹":
        if abs_val >= 10_000_000:
            return f"{sign}₹{abs_val / 10_000_000:.2f} Cr{suffix}"
        if abs_val >= 100_000:
            return f"{sign}₹{abs_val / 100_000:.2f} Lakh{suffix}"
        rounded = int(round(abs_val))
        s = str(rounded)
        if len(s) > 3:
            last3 = s[-3:]
            rest = s[:-3]
            groups = []
            while len(rest) > 2:
                groups.insert(0, rest[-2:])
                rest = rest[:-2]
            if rest:
                groups.insert(0, rest)
            formatted = ",".join(groups) + "," + last3
        else:
            formatted = s
        return f"{sign}₹{formatted}{suffix}"

    if abs_val >= 1_000_000:
        return f"{sign}{currency_symbol}{abs_val / 1_000_000:.2f}M{suffix}"
    rounded = int(round(abs_val))
    return f"{sign}{currency_symbol}{rounded:,}{suffix}"


def _format_num(val: float, decimals: int = 1) -> str:
    """Format float compactly without trailing zeros when integer."""
    if not isinstance(val, (int, float)) or not math.isfinite(val):
        val = 0.0
    if abs(val - round(val)) < 0.05:
        return f"{int(round(val)):,}"
    return f"{val:,.{decimals}f}"


def _collect_decision_corpus(decision: Decision, db: Session) -> Dict[str, Any]:
    """Gather structured Stage 1-3 data cleanly for deterministic extraction."""
    points = decision.points if isinstance(decision.points, dict) else {}
    gaps_data = decision.gaps if isinstance(decision.gaps, dict) else {}
    rec = decision.recommendation if isinstance(decision.recommendation, dict) else {}
    analysis = decision.analysis if isinstance(decision.analysis, dict) else {}

    raw_facts = points.get("facts") or points.get("verified_facts") or []
    raw_constraints = points.get("constraints") or []
    raw_goals = points.get("goals") or []
    facts_raw = raw_facts if isinstance(raw_facts, list) else []
    constraints_raw = raw_constraints if isinstance(raw_constraints, list) else []
    goals_raw = raw_goals if isinstance(raw_goals, list) else []

    def _to_text(item: Any) -> str:
        if isinstance(item, dict):
            return str(item.get("statement") or item.get("text") or item.get("label") or "")
        return "" if item is None else str(item)

    facts = [_to_text(f) for f in facts_raw if _to_text(f).strip()]
    constraints = [_to_text(c) for c in constraints_raw if _to_text(c).strip()]
    goals = [_to_text(g) for g in goals_raw if _to_text(g).strip()]

    raw_gaps = gaps_data.get("gaps") or gaps_data.get("items") or []
    gaps_list = raw_gaps if isinstance(raw_gaps, list) else []
    resolved_statuses = {"answered", "partially_resolved", "resolved", "researched", "research_completed"}
    resolved_gaps = [
        g for g in gaps_list
        if isinstance(g, dict) and (g.get("status") in resolved_statuses or bool(g.get("is_resolved")))
    ]
    open_gaps = [
        g for g in gaps_list
        if isinstance(g, dict)
        and g not in resolved_gaps
        and g.get("status") != "skipped"
    ]

    gap_answers = [
        f"{g.get('question', '')} -> {g.get('answer') or g.get('user_answer') or ''}"
        for g in resolved_gaps
        if (g.get("answer") or g.get("user_answer"))
    ]

    attachments = (
        db.query(Attachment)
        .filter(Attachment.decision_id == decision.id)
        .all()
    )
    attachment_texts = [
        f"{(getattr(a, 'original_name', None) or '')}: {(getattr(a, 'extracted_text', None) or '')[:1200]}"
        for a in attachments
        if (getattr(a, "extracted_text", None) or getattr(a, "original_name", None))
    ]

    stage1_sources: List[str] = []
    if (decision.raw_input or "").strip() or (decision.description or "").strip() or (decision.problem_statement or "").strip():
        stage1_sources.append("Notes & Brief")
    if (decision.transcript or "").strip():
        stage1_sources.append("Transcript")
    if attachments:
        stage1_sources.append(f"{len(attachments)} Attachment{'s' if len(attachments) != 1 else ''}")
    if not stage1_sources:
        stage1_sources.append("Title Context")

    canonical = rec.get("canonical_result") if isinstance(rec.get("canonical_result"), dict) else {}
    raw_alts = rec.get("alternatives_considered")
    alternatives = raw_alts if isinstance(raw_alts, list) else []
    winner_name = (
        canonical.get("winner_option_name")
        or next(
            (
                a.get("name")
                for a in alternatives
                if isinstance(a, dict) and a.get("is_recommended") and a.get("name")
            ),
            None,
        )
        or ""
    )
    runner_up_name = next(
        (
            a.get("name")
            for a in alternatives
            if isinstance(a, dict) and not a.get("is_recommended") and a.get("name")
        ),
        "",
    )

    # Extract "A vs B" from title or problem_statement if synthesis wasn't run yet
    if not winner_name or not runner_up_name:
        vs_match = re.search(
            r"\b([A-Za-z0-9][A-Za-z0-9 +./-]{1,45}?)\s+(?:vs\.?|versus|over)\s+([A-Za-z0-9][A-Za-z0-9 +./-]{1,45})(?:\b|$)",
            f"{decision.title or ''} {decision.problem_statement or ''}",
            re.IGNORECASE,
        )
        if vs_match:
            winner_name = winner_name or vs_match.group(1).strip()
            runner_up_name = runner_up_name or vs_match.group(2).strip()

    winner_name = winner_name or "Recommended Option"
    runner_up_name = runner_up_name or "Status Quo / Runner-Up"
    winner_score = canonical.get("winner_score")

    text_chunks = [
        decision.title or "",
        decision.description or "",
        decision.problem_statement or "",
        decision.raw_input or "",
        (decision.transcript or "")[:4000],
        rec.get("headline") or "",
        rec.get("recommendation_text") or "",
        *facts,
        *constraints,
        *goals,
        *gap_answers,
        *attachment_texts,
    ]
    user_text = "\n".join(c for c in text_chunks if c.strip())

    research_sources: List[str] = []
    research_dict = decision.research if isinstance(decision.research, dict) else {}
    raw_research_list = research_dict.get("sources") or research_dict.get("results") or []
    if isinstance(raw_research_list, list):
        for src in raw_research_list:
            if isinstance(src, dict) and src.get("url"):
                research_sources.append(str(src["url"]))

    blunder_shield = rec.get("blunder_shield") if isinstance(rec.get("blunder_shield"), dict) else {}
    return {
        "decision_id": decision.id,
        "title": decision.title or "Decision Analysis",
        "domain": str(decision.domain or analysis.get("domain") or "GENERAL").upper(),
        "user_text": user_text,
        "facts": facts,
        "constraints": constraints,
        "goals": goals,
        "gaps_list": gaps_list,
        "resolved_gaps": resolved_gaps,
        "open_gaps": open_gaps,
        "gap_answers": gap_answers,
        "stage1_sources": stage1_sources,
        "winner_name": winner_name,
        "runner_up_name": runner_up_name,
        "winner_score": winner_score,
        "version": rec.get("version") or 1,
        "is_stale": bool(rec.get("is_stale", False)),
        "has_synthesis": bool(rec.get("headline") or rec.get("confidence_assessment")),
        "research_sources": research_sources,
        "blunder_shield": blunder_shield,
    }


def _detect_currency(text: str) -> Tuple[str, str]:
    """Detect active currency symbol and code directly from user text context."""
    low = text.lower()
    inr_signals = (
        "₹" in text
        or bool(re.search(r"\b(?:inr|rs\.?|rupees?|lakhs?|crores?)\b", low))
        or any(
            city in low
            for city in (
                "india", "bengaluru", "bangalore", "mumbai", "delhi",
                "hyderabad", "pune", "chennai", "noida", "gurgaon", "gurugram",
            )
        )
    )
    usd_signals = "$" in text or bool(re.search(r"\b(?:usd|dollars?)\b", low))
    eur_signals = "€" in text or bool(re.search(r"\b(?:eur|euros?)\b", low))
    gbp_signals = "£" in text or bool(re.search(r"\b(?:gbp|pounds?)\b", low))

    if inr_signals and not (usd_signals and not ("₹" in text or "inr" in low or "lakh" in low)):
        return "₹", "INR"
    if eur_signals:
        return "€", "EUR"
    if gbp_signals:
        return "£", "GBP"
    if usd_signals:
        return "$", "USD"
    # Default cleanly to ₹ when INR context present else $
    return "₹" if inr_signals else "$", "INR" if inr_signals else "USD"


def _normalize_money_token(raw_num: str, unit: str, period: str) -> Optional[float]:
    """Convert matched currency number + scale unit + period into monthly float."""
    cleaned = (raw_num or "").replace(",", "").strip()
    if not cleaned or cleaned == ".":
        return None
    try:
        val = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(val):
        return None
    u = (unit or "").lower().strip()
    if u in ("k", "thousand"):
        val *= 1_000.0
    elif u in ("l", "lac", "lakh", "lakhs"):
        val *= 100_000.0
    elif u in ("m", "mn", "million"):
        val *= 1_000_000.0
    elif u in ("cr", "crore", "crores"):
        val *= 10_000_000.0

    p = (period or "").lower().strip()
    if p in ("yr", "year", "annum", "annual", "annually", "pa"):
        val /= 12.0
    elif p in ("wk", "week", "weekly"):
        val *= WEEKS_PER_MONTH
    elif p in ("day", "daily"):
        val *= 22.0
    return val


def _extract_grounded_parameters(corpus: Dict[str, Any]) -> Dict[str, Any]:
    """Extract all grounded quantitative inputs from Stage 1-3 text cleanly."""
    text = corpus["user_text"]
    low = text.lower()
    winner_low = corpus["winner_name"].lower()
    runner_low = corpus["runner_up_name"].lower()

    currency_symbol, currency_code = _detect_currency(text)

    # 1. Fuel unit price (₹102/L, Rs 95 per litre, $3.80/gal)
    fuel_price: Optional[float] = None
    fuel_verified = False
    fuel_match = re.search(
        r"(?:petrol|diesel|fuel)[^0-9₹$€£\n]{0,24}(?:[₹$€£]|inr|rs\.?)?\s*(\d+(?:\.\d+)?)\s*(?:/\s*(?:l|ltr|lit(?:re|er)s?)|per\s+lit(?:re|er))?",
        low,
    ) or re.search(
        r"(?:[₹$€£]|inr|rs\.?)\s*(\d+(?:\.\d+)?)\s*(?:/\s*(?:l|ltr|lit(?:re|er)s?)|per\s+lit(?:re|er))",
        low,
    )
    if fuel_match:
        cand = float(fuel_match.group(1))
        if 1.0 <= cand <= 300.0:
            fuel_price = cand
            fuel_verified = True

    # 2. Mileage (km/L or mpg)
    mileage: Optional[float] = None
    mileage_verified = False
    mileage_match = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:km/l|kmpl|km\s*/\s*lit(?:re|er)|km\s+per\s+lit(?:re|er))",
        low,
    ) or re.search(r"mileage\s*(?:of|is|:|=)?\s*(\d+(?:\.\d+)?)", low)
    if mileage_match:
        cand = float(mileage_match.group(1))
        if 3.0 <= cand <= 120.0:
            mileage = cand
            mileage_verified = True

    # 3. Distance (km/day, daily distance, round trip km)
    distance_km: Optional[float] = None
    distance_verified = False
    dist_match = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:km|kms|kilometers?)\b(?:\s*(?:/\s*day|per\s+day|daily|round\s*trip|each\s*way|one[\s-]way|commute))?",
        low,
    )
    if dist_match:
        cand = float(dist_match.group(1))
        span_ctx = low[max(0, dist_match.start() - 10):min(len(low), dist_match.end() + 20)]
        if ("each way" in span_ctx or "one way" in span_ctx or "one-way" in span_ctx) and cand <= 250:
            cand *= 2.0
        if 1.0 <= cand <= 1000.0:
            distance_km = cand
            distance_verified = True

    # 4. Commute / active days per month
    days_per_month: Optional[int] = None
    days_verified = False
    days_match = re.search(r"(\d{1,2})\s*days?\s*(?:/\s*mo|per\s+month|a\s+month|monthly)", low)
    if days_match:
        cand = int(days_match.group(1))
        if 1 <= cand <= 31:
            days_per_month = cand
            days_verified = True
    else:
        wk_days_match = re.search(r"(\d)\s*days?\s*(?:/\s*wk|per\s+week|a\s+week|weekly)", low)
        if wk_days_match:
            cand = int(wk_days_match.group(1))
            if 1 <= cand <= 7:
                days_per_month = round(cand * 4.33)
                days_verified = True

    # 5. Engineering / Team time metrics (hrs/week or weeks saved)
    eng_hours_weekly: Optional[float] = None
    eng_hours_verified = False
    hrs_match = re.search(
        r"(\d+(?:\.\d+)?)\s*(?:hrs?|hours?)\s*(?:/\s*wk|per\s+week|a\s+week|weekly)",
        low,
    )
    if hrs_match:
        cand = float(hrs_match.group(1))
        if 0.5 <= cand <= 200.0:
            eng_hours_weekly = cand
            eng_hours_verified = True
    else:
        wks_match = re.search(
            r"(?:save|saves|avoid|cut|faster\s+by|within)[^0-9\n]{0,20}(\d+(?:\.\d+)?)\s*weeks?",
            low,
        )
        if wks_match:
            weeks_saved = float(wks_match.group(1))
            # Convert project weeks saved over a 12-month horizon into weekly team equiv (40h * weeks / 52)
            eng_hours_weekly = round((weeks_saved * 40.0) / 52.0, 1)
            eng_hours_verified = True

    # 6. Monetary figures paired with sentences & runner-up vs recommended context
    # Ignore per-litre fuel rates when scanning recurring/project spend
    money_regex = re.compile(
        r"(?:[₹$€£]|inr|rs\.?)\s*(\d[\d,]*(?:\.\d+)?)\s*(k|thousand|l|lac|lakh|lakhs|m|mn|million|cr|crore|crores)?\s*(?:/\s*(mo|month|yr|year|wk|week|day)|per\s+(month|year|week|day|annum))?"
        r"|(\d[\d,]*(?:\.\d+)?)\s*(k|lakhs?|lacs?|crores?|million)\s*(?:/\s*(mo|month|yr|year)|per\s+(month|year))?",
        re.IGNORECASE,
    )

    winner_tokens = {w for w in re.split(r"\W+", winner_low) if len(w) > 2} - {"the", "and", "for", "with", "use", "option"}
    runner_tokens = {w for w in re.split(r"\W+", runner_low) if len(w) > 2} - {"the", "and", "for", "with", "use", "option", "status", "quo"}

    baseline_costs: List[float] = []
    recommended_costs: List[float] = []
    unassigned_costs: List[float] = []

    clauses = re.split(r"[\n.;]+|\b(?:whereas|while|compared to|instead of|vs\.?|versus)\b", text, flags=re.IGNORECASE)
    for clause in clauses:
        c_str = clause.strip()
        if not c_str:
            continue
        c_low = c_str.lower()
        has_runner = any(bool(re.search(rf"(?<!\w){re.escape(t)}(?!\w)", c_low)) for t in runner_tokens)
        has_winner = any(bool(re.search(rf"(?<!\w){re.escape(t)}(?!\w)", c_low)) for t in winner_tokens)

        for m in money_regex.finditer(c_str):
            raw_num = m.group(1) or m.group(5)
            if not raw_num:
                continue
            unit = m.group(2) or m.group(6) or ""
            period = m.group(3) or m.group(4) or m.group(7) or m.group(8) or ""

            # Skip per-litre / per-km / per-kWh unit rates
            post_window = c_low[m.end():min(len(c_low), m.end() + 14)]
            if re.match(r"^\s*(?:/\s*(?:l|ltr|lit|km|kwh|unit)|per\s+(?:lit|km|kwh))", post_window):
                continue

            val = _normalize_money_token(raw_num, unit, period)
            if val is None or val < 0:
                continue

            if has_runner and not has_winner:
                baseline_costs.append(val)
            elif has_winner and not has_runner:
                recommended_costs.append(val)
            elif any(k in c_low for k in ("save", "saving", "avoid", "current", "existing", "status quo", "waste", "spend")):
                if val > 0:
                    baseline_costs.append(val)
            elif val > 0:
                unassigned_costs.append(val)

        if has_winner and not has_runner and re.search(
            r"\b(?:zero\s+extra|no\s+extra|free\s+tier|already\s+included)\b", c_low
        ):
            recommended_costs.append(0.0)

    baseline_monthly: Optional[float] = max(baseline_costs) if baseline_costs else None
    recommended_monthly: Optional[float] = min(recommended_costs) if recommended_costs else None

    # If user gave two general costs without explicit labels, assume higher is runner-up baseline if > 0
    if baseline_monthly is None and len(unassigned_costs) >= 2:
        sorted_c = sorted(unassigned_costs, reverse=True)
        baseline_monthly = sorted_c[0]
        recommended_monthly = recommended_monthly if recommended_monthly is not None else sorted_c[1]
    elif baseline_monthly is None and len(unassigned_costs) == 1:
        baseline_monthly = unassigned_costs[0]

    return {
        "currency_symbol": currency_symbol,
        "currency_code": currency_code,
        "fuel_price": fuel_price,
        "fuel_verified": fuel_verified,
        "mileage": mileage,
        "mileage_verified": mileage_verified,
        "distance_km": distance_km,
        "distance_verified": distance_verified,
        "days_per_month": days_per_month,
        "days_verified": days_verified,
        "eng_hours_weekly": eng_hours_weekly,
        "eng_hours_verified": eng_hours_verified,
        "baseline_monthly_cost": baseline_monthly,
        "baseline_verified": baseline_monthly is not None,
        "recommended_monthly_cost": recommended_monthly,
        "recommended_verified": recommended_monthly is not None,
    }


def _has_keyword(text_lower: str, keywords: Tuple[str, ...]) -> bool:
    """Match keywords on word/token boundaries so substrings like 'ev' never match 'evaluate'."""
    pattern = r"(?<!\w)(?:" + "|".join(re.escape(k) for k in keywords) + r")(?!\w)"
    return bool(re.search(pattern, text_lower))


def _detect_archetype_and_mode(
    corpus: Dict[str, Any], extracted: Dict[str, Any]
) -> Tuple[str, str]:
    """Classify the savings formula engine mode accurately from Stage 1-3 context."""
    low = corpus["user_text"].lower()
    winner_low = corpus["winner_name"].lower()
    domain = corpus["domain"]

    transport_keywords = (
        "ev", "evs", "electric vehicle", "electric scooter", "electric car", "petrol",
        "diesel", "cng", "mileage", "km/l", "kmpl", "commute", "fleet", "delivery",
        "fuel", "vehicle", "car", "scooter", "bike", "ather", "ola electric", "nexon",
        "hybrid work", "work from home", "wfh", "route optimization", "logistics",
    )
    has_transport = (
        _has_keyword(low, transport_keywords)
        or extracted["distance_verified"]
        or extracted["mileage_verified"]
        or extracted["fuel_verified"]
    )

    if has_transport:
        wfh_terms = ("wfh", "work from home", "remote", "hybrid work", "metro", "bus", "carpool", "route")
        ev_terms = ("ev", "evs", "electric", "scooter", "car", "bike")
        is_wfh_or_route = _has_keyword(f"{winner_low} {low}", wfh_terms) and not _has_keyword(winner_low, ev_terms)
        if is_wfh_or_route:
            return "transport_commute_ev", "trip_reduction"

        ev_brand_terms = ("ev", "evs", "electric", "ather", "ola electric", "nexon.ev", "tiago.ev", "byd", "tesla")
        if _has_keyword(winner_low, ev_brand_terms) or _has_keyword(low, ev_brand_terms):
            return "transport_commute_ev", "ev_switch"
        return "transport_commute_ev", "efficiency_upgrade"

    software_keywords = (
        "postgresql", "postgres", "redis", "mysql", "mongodb", "database", "cache",
        "pgbouncer", "aws", "azure", "gcp", "cloud", "kubernetes", "k8s", "docker",
        "microservice", "monolith", "server", "api", "saas", "devops", "latency",
        "architecture", "backend", "frontend", "react", "python", "fastapi", "rag",
    )
    if domain in ("SOFTWARE", "ENGINEERING", "TECH", "PRODUCT") or _has_keyword(
        low, software_keywords
    ):
        return "software_infra_cost", "standard"

    business_keywords = (
        "profit", "margin", "revenue", "ebitda", "roi", "pricing", "subscription",
        "churn", "arr", "mrr", "vendor", "procurement", "unit economics",
        "company", "business", "sales", "marketing", "cost savings", "growth",
    )
    if domain in ("FINANCE", "BUSINESS", "SALES", "MARKETING", "PRICING", "PROCUREMENT") or _has_keyword(
        low, business_keywords
    ):
        return "business_profit_finance", "standard"

    return "operations_policy_general", "standard"


def _field_display_label(archetype: str) -> str:
    """Return human-readable field classification badge for the Smart Ledger."""
    labels = {
        "transport_commute_ev": "Transport & Route · Live Fuel & Emissions",
        "software_infra_cost": "Software & Cloud · Infra & Velocity",
        "business_profit_finance": "Business & Finance · Company Profit & Margin",
        "operations_policy_general": "Operations & Policy · Value & Risk Shield",
    }
    return labels.get(archetype, "Decision Value & Proof")


def _estimate_avoided_infra_nodes(corpus: Dict[str, Any], archetype: str) -> Tuple[int, float]:
    """Determine if recommended option eliminates separate always-on infrastructure nodes."""
    if archetype != "software_infra_cost":
        return 0, 0.0
    low = corpus["user_text"].lower()
    runner_low = corpus["runner_up_name"].lower()
    node_triggers = (
        "redis", "cluster", "microservice", "managed cache", "read replica",
        "separate server", "dedicated vm", "kafka", "elasticsearch", "elasticache",
        "ec2", "instance", "node", "multi-region",
    )
    if any(k in runner_low for k in node_triggers) or (
        any(k in low for k in ("avoid", "without", "single", "skip", "eliminate", "vs"))
        and any(k in low for k in node_triggers)
    ):
        return 1, DEFAULT_SERVER_NODE_WATTS
    return 0, 0.0


def _optional_live_enrichment(
    corpus: Dict[str, Any],
    archetype: str,
    extracted: Dict[str, Any],
    force_mock: bool = False,
) -> Dict[str, Any]:
    """
    Fetch verified latest market prices, fuel tariffs, route distance benchmarks,
    or vendor rates and fill missing numeric assumptions cleanly.
    Deterministic offline safe: skips cleanly in test/mock modes.
    """
    source_urls: List[str] = list(corpus["research_sources"])
    llm_overrides: Dict[str, Any] = {}
    market_benchmarks: List[str] = []
    is_test_env = os.getenv("TESTING", "").lower() in ("1", "true", "yes")
    provider = settings.active_ai_provider

    if force_mock or is_test_env or provider == "mock":
        return {
            "sources": source_urls[:4],
            "llm": llm_overrides,
            "market_benchmarks": market_benchmarks,
            "pricing_source": "Stage 1-3 Grounded Model",
        }

    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    today_year = datetime.now(timezone.utc).year
    low_text = corpus["user_text"].lower()
    city_match = re.search(
        r"\b(bengaluru|bangalore|mumbai|delhi|hyderabad|pune|chennai|noida|gurgaon|kolkata|india)\b",
        low_text,
    )
    loc_tag = city_match.group(1).title() if city_match else extracted["currency_code"]

    query_terms = [corpus["title"], corpus["winner_name"], corpus["runner_up_name"]]
    if archetype == "transport_commute_ev":
        query_terms = [
            f"petrol diesel fuel price today {loc_tag} {today_year}",
            f"{corpus['winner_name']} charging electricity cost route km",
        ]
    elif archetype == "software_infra_cost":
        query_terms.append(f"latest pricing monthly cost {today_year}")
    elif archetype == "business_profit_finance":
        query_terms.append(f"pricing margin benchmark {today_year}")
    else:
        query_terms.append(f"benchmark cost {today_year}")

    query = " ".join(t for t in query_terms if t and t != "Recommended Option")[:175]
    web_snippets: List[str] = []
    try:
        search_results = execute_web_search(query, force_mock=False)
        for res in (search_results or [])[:4]:
            if isinstance(res, dict):
                url = res.get("url") or ""
                if url and url not in source_urls and "example.com" not in url:
                    source_urls.append(url)
                title = res.get("title") or ""
                snippet = res.get("snippet") or res.get("content") or ""
                if title or snippet:
                    web_snippets.append(f"- {title}: {snippet[:280]}")
    except Exception as exc:
        logger.debug("Smart ledger live web lookup skipped/degraded: %s", exc)

    # Extract explicit live market price anchors from fetched snippets when available
    snippets_joined = "\n".join(web_snippets)
    if archetype == "transport_commute_ev" and not extracted["fuel_verified"] and snippets_joined:
        live_fuel_m = re.search(
            r"(?:petrol|diesel)[^0-9₹$€£\n]{0,30}(?:[₹$€£]|rs\.?)\s*(\d{2,3}(?:\.\d{1,2})?)",
            snippets_joined.lower(),
        )
        if live_fuel_m:
            live_fp = _safe_float(live_fuel_m.group(1), 1.0, 250.0)
            if live_fp:
                llm_overrides["fuel_price_per_l"] = live_fp
                market_benchmarks.append(
                    f"Live fuel rate {extracted['currency_symbol']}{live_fp}/L ({loc_tag})"
                )

    if source_urls and not market_benchmarks:
        market_benchmarks.append(f"{len(source_urls)} live market source(s) checked ({today_iso})")

    pricing_source = (
        f"Live Market & Route ({today_iso})"
        if source_urls
        else f"Stage 1-3 Grounded Model ({today_iso})"
    )

    try:
        client, model_name, prov_name = get_llm_client_and_model(task="default")
        if prov_name == "mock":
            return {
                "sources": source_urls[:4],
                "llm": llm_overrides,
                "market_benchmarks": market_benchmarks,
                "pricing_source": pricing_source,
            }

        prompt_sys = (
            "You extract realistic numeric baseline inputs for a Decision Savings & Proof Ledger. "
            "Do NOT compute totals or invent fake rows. Extract or conservatively estimate ONLY "
            "missing baseline parameters grounded in the provided Stage 1-3 facts and latest web snippets.\n"
            "Return STRICT JSON with keys:\n"
            "{\n"
            '  "ledger_title": "Short 3-5 word uppercase ledger title",\n'
            '  "baseline_monthly_cost": number or null,\n'
            '  "recommended_monthly_cost": number or null,\n'
            '  "eng_hours_saved_weekly": number or null,\n'
            '  "distance_km": number or null,\n'
            '  "days_per_month": integer or null,\n'
            '  "baseline_mileage_km_per_l": number or null,\n'
            '  "fuel_price_per_l": number or null\n'
            "}"
        )
        prompt_user = (
            f"Decision: {corpus['title']}\n"
            f"Domain: {corpus['domain']} | Archetype: {archetype} | Currency: {extracted['currency_symbol']} ({extracted['currency_code']})\n"
            f"Recommended Winner: {corpus['winner_name']}\n"
            f"Runner-Up / Baseline: {corpus['runner_up_name']}\n"
            f"Stage 1-2 Facts & Context:\n{corpus['user_text'][:2200]}\n"
            f"Live Web Snippets:\n{snippets_joined[:1500]}\n"
        )

        raw_json_str = ""
        if prov_name == "gemini":
            gemini_key = (settings.gemini_api_key or settings.google_api_key).strip()
            raw_json_str = call_gemini_direct_rest(
                model=model_name,
                system_prompt=prompt_sys,
                user_prompt=prompt_user,
                api_key=gemini_key,
                temperature=0.0,
            )
        else:
            resp = client.chat.completions.create(
                model=model_name,
                messages=[
                    {"role": "system", "content": prompt_sys},
                    {"role": "user", "content": prompt_user},
                ],
                temperature=0.0,
                response_format={"type": "json_object"},
            )
            raw_json_str = resp.choices[0].message.content or ""

        if raw_json_str:
            cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw_json_str.strip())
            parsed = json.loads(cleaned)
            if isinstance(parsed, dict):
                # Keep explicit live regex fuel price if already extracted from snippets
                for k, v in parsed.items():
                    if k not in llm_overrides and v is not None:
                        llm_overrides[k] = v
    except Exception as exc:
        logger.debug("Smart ledger LLM input extraction fallback used: %s", exc)

    return {
        "sources": source_urls[:4],
        "llm": llm_overrides,
        "market_benchmarks": market_benchmarks,
        "pricing_source": pricing_source,
    }


def _safe_float(val: Any, low: float, high: float) -> Optional[float]:
    try:
        if val is None or isinstance(val, bool):
            return None
        f = float(val)
        if math.isfinite(f) and low <= f <= high:
            return f
    except (TypeError, ValueError):
        pass
    return None


def _build_savings_model_and_controls(
    corpus: Dict[str, Any],
    extracted: Dict[str, Any],
    archetype: str,
    submode: str,
    llm_data: Dict[str, Any],
) -> Tuple[Dict[str, Any], List[Dict[str, Any]], str]:
    """Construct the synchronized calculation model and interactive calibrator sliders."""
    sym = extracted["currency_symbol"]
    is_inr = sym == "₹"
    winner = corpus["winner_name"]
    runner = corpus["runner_up_name"]

    if archetype == "transport_commute_ev":
        dist = (
            extracted["distance_km"]
            if extracted["distance_verified"]
            else (_safe_float(llm_data.get("distance_km"), 1.0, 500.0) or 30.0)
        )
        days = (
            float(extracted["days_per_month"])
            if extracted["days_verified"]
            else float(_safe_float(llm_data.get("days_per_month"), 1, 31) or 22)
        )
        mileage = (
            extracted["mileage"]
            if extracted["mileage_verified"]
            else (_safe_float(llm_data.get("baseline_mileage_km_per_l"), 4.0, 80.0) or (45.0 if "scooter" in corpus["user_text"].lower() or "bike" in corpus["user_text"].lower() else 15.0))
        )
        default_fuel = 102.0 if is_inr else 3.80
        fuel_price = (
            extracted["fuel_price"]
            if extracted["fuel_verified"]
            else (_safe_float(llm_data.get("fuel_price_per_l"), 1.0, 250.0) or default_fuel)
        )

        # Determine trip reduction ratio & EV offset parameters dynamically
        low = corpus["user_text"].lower()
        trip_reduction_ratio = 1.0
        if submode == "trip_reduction":
            wfh_days_m = re.search(r"(\d)\s*days?\s*(?:wfh|remote|work from home)", low)
            if wfh_days_m:
                trip_reduction_ratio = min(1.0, max(0.2, int(wfh_days_m.group(1)) / 5.0))
            elif "hybrid" in low:
                trip_reduction_ratio = 0.6
            elif "route" in low:
                trip_reduction_ratio = 0.25
            else:
                trip_reduction_ratio = 1.0

        is_2w = any(k in low for k in ("scooter", "bike", "ather", "ola electric", "two-wheeler", "2-wheeler"))
        ev_kwh_per_100km = 3.2 if is_2w else 14.0
        elec_rate = 8.0 if is_inr else 0.16
        recommended_mileage = mileage * 1.45 if submode == "efficiency_upgrade" else mileage
        avg_speed_kmh = 28.0 if is_inr else 42.0
        is_diesel = "diesel" in low and "petrol" not in low
        co2_per_litre = CO2_KG_PER_LITRE_DIESEL if is_diesel else CO2_KG_PER_LITRE_PETROL

        model = {
            "archetype": "transport_commute_ev",
            "submode": submode,
            "currency_symbol": sym,
            "winner_label": winner,
            "baseline_label": runner,
            "trip_reduction_ratio": round(trip_reduction_ratio, 2),
            "ev_kwh_per_100km": ev_kwh_per_100km,
            "electricity_rate_per_kwh": elec_rate,
            "recommended_mileage_km_per_l": round(recommended_mileage, 1),
            "avg_speed_kmh": avg_speed_kmh,
            "co2_kg_per_litre": co2_per_litre,
            "grid_co2_kg_per_kwh": CO2_KG_PER_KWH_GRID,
            "horizon_months": 12,
            "transport_verified": bool(
                extracted["distance_verified"]
                or extracted["mileage_verified"]
                or extracted["fuel_verified"]
            ),
        }

        controls = [
            {
                "key": "distance_km",
                "label": "Daily / Trip Distance",
                "value": round(dist, 1),
                "unit": "km/day",
                "min": 2,
                "max": max(150, int(dist * 3)),
                "step": 2,
                "source_type": "verified" if extracted["distance_verified"] else "assumption",
            },
            {
                "key": "days_per_month",
                "label": "Active Days / Month",
                "value": int(days),
                "unit": "days",
                "min": 4,
                "max": 30,
                "step": 1,
                "source_type": "verified" if extracted["days_verified"] else "assumption",
            },
            {
                "key": "mileage_km_per_l",
                "label": "Baseline Mileage",
                "value": round(mileage, 1),
                "unit": "km/L",
                "min": 5,
                "max": max(65, int(mileage * 2)),
                "step": 1,
                "source_type": "verified" if extracted["mileage_verified"] else "assumption",
            },
            {
                "key": "fuel_price_per_l",
                "label": "Fuel Price",
                "value": round(fuel_price, 1),
                "unit": f"{sym}/L",
                "min": 1 if not is_inr else 50,
                "max": 20 if not is_inr else 180,
                "step": 0.5 if not is_inr else 2,
                "source_type": "verified" if extracted["fuel_verified"] else "assumption",
            },
        ]
        default_title = f"{corpus['winner_name']} Savings Proof Ledger"
        return model, controls, (llm_data.get("ledger_title") or default_title)

    # Software Infra OR General Resource Procurement
    hourly_rate = 1800.0 if is_inr else 85.0
    default_base = (25000.0 if is_inr else 350.0) if archetype == "software_infra_cost" else (40000.0 if is_inr else 500.0)
    default_rec = 0.0

    baseline_cost = (
        extracted["baseline_monthly_cost"]
        if extracted["baseline_verified"]
        else (_safe_float(llm_data.get("baseline_monthly_cost"), 0.0, 50_000_000.0) or default_base)
    )
    rec_cost = (
        extracted["recommended_monthly_cost"]
        if extracted["recommended_verified"] and extracted["recommended_monthly_cost"] is not None
        else (
            _safe_float(llm_data.get("recommended_monthly_cost"), 0.0, 50_000_000.0)
            if llm_data.get("recommended_monthly_cost") is not None
            else default_rec
        )
    )
    # Guard against nonsensical baseline < rec unless explicitly stated by user
    if baseline_cost < rec_cost and not extracted["recommended_verified"]:
        rec_cost = round(baseline_cost * 0.25, 2)

    eng_hrs = (
        extracted["eng_hours_weekly"]
        if extracted["eng_hours_verified"]
        else (_safe_float(llm_data.get("eng_hours_saved_weekly"), 0.0, 120.0) or 4.0)
    )

    avoided_nodes, watts_per_node = _estimate_avoided_infra_nodes(corpus, archetype)

    cost_max = max(int(max(baseline_cost, 1000.0) * 3), 50000 if is_inr else 2000)
    cost_step = max(500 if is_inr else 25, int(cost_max // 40))
    # Clean step rounding
    if cost_step >= 1000:
        cost_step = (cost_step // 500) * 500

    model = {
        "archetype": archetype,
        "submode": submode,
        "currency_symbol": sym,
        "winner_label": winner,
        "baseline_label": runner,
        "hourly_rate": hourly_rate,
        "avoided_nodes": avoided_nodes,
        "watts_per_node": watts_per_node,
        "grid_co2_kg_per_kwh": CO2_KG_PER_KWH_GRID,
        "hours_per_month": HOURS_PER_MONTH,
        "money_verified": bool(extracted["baseline_verified"] or extracted["recommended_verified"]),
        "time_verified": bool(extracted["eng_hours_verified"]),
    }

    hrs_label = (
        "Eng Ops Saved / Wk"
        if archetype == "software_infra_cost"
        else ("Team Hours Saved / Wk" if archetype == "business_profit_finance" else "Cycle Hours Saved / Wk")
    )
    controls = [
        {
            "key": "baseline_monthly_cost",
            "label": "Runner-Up Monthly Spend",
            "value": round(baseline_cost, 0),
            "unit": f"{sym}/mo",
            "min": 0,
            "max": cost_max,
            "step": cost_step,
            "source_type": "verified" if extracted["baseline_verified"] else "assumption",
        },
        {
            "key": "recommended_monthly_cost",
            "label": "Chosen Monthly Spend",
            "value": round(rec_cost, 0),
            "unit": f"{sym}/mo",
            "min": 0,
            "max": cost_max,
            "step": cost_step,
            "source_type": "verified" if extracted["recommended_verified"] else "assumption",
        },
        {
            "key": "eng_hours_saved_weekly",
            "label": hrs_label,
            "value": round(eng_hrs, 1),
            "unit": "hrs/wk",
            "min": 0,
            "max": max(40, int(eng_hrs * 3)),
            "step": 1,
            "source_type": "verified" if extracted["eng_hours_verified"] else "assumption",
        },
        {
            "key": "horizon_months",
            "label": "Planning Horizon",
            "value": 12,
            "unit": "months",
            "min": 3,
            "max": 36,
            "step": 3,
            "source_type": "assumption",
        },
    ]
    default_title = (
        f"{corpus['winner_name']} vs {corpus['runner_up_name']} Savings"
        if len(corpus["winner_name"]) + len(corpus["runner_up_name"]) <= 42
        else f"{corpus['domain'].title()} Smart Savings Ledger"
    )
    return model, controls, (llm_data.get("ledger_title") or default_title)


def compute_ledger_from_model(
    savings_model: Dict[str, Any],
    control_values: Dict[str, float],
    stage_connection: Dict[str, Any],
    guardrail_meta: Optional[Dict[str, str]] = None,
) -> Dict[str, Any]:
    """
    Pure deterministic field-adaptive savings computation:
    Computes ONLY the real metrics that apply to this field if the user chooses
    DecisionLens's recommendation over the alternative (zero noisy N/A rows).
    Matches frontend `lib/ledgerMath.ts` formula-for-formula.
    """
    archetype = savings_model.get("archetype", "operations_policy_general")
    submode = savings_model.get("submode", "standard")
    sym = savings_model.get("currency_symbol", "₹")
    winner_label = savings_model.get("winner_label", "Recommended")
    baseline_label = savings_model.get("baseline_label", "Runner-Up")

    resolved_count = stage_connection.get("stage2_resolved_gaps", 0)
    open_count = stage_connection.get("stage2_open_gaps", 0)
    total_gaps = resolved_count + open_count
    winner_score = stage_connection.get("stage3_score")

    items: List[Dict[str, Any]] = []

    if archetype == "transport_commute_ev":
        dist = float(control_values.get("distance_km", 30.0))
        days = float(control_values.get("days_per_month", 22.0))
        mileage = max(1.0, float(control_values.get("mileage_km_per_l", 15.0)))
        fuel_price = float(control_values.get("fuel_price_per_l", 100.0))

        ratio = float(savings_model.get("trip_reduction_ratio", 1.0))
        ev_kwh_per_100 = float(savings_model.get("ev_kwh_per_100km", 14.0))
        elec_rate = float(savings_model.get("electricity_rate_per_kwh", 8.0))
        rec_mileage = max(mileage, float(savings_model.get("recommended_mileage_km_per_l", mileage)))
        avg_speed = max(5.0, float(savings_model.get("avg_speed_kmh", 30.0)))
        co2_per_l = float(savings_model.get("co2_kg_per_litre", CO2_KG_PER_LITRE_PETROL))
        grid_co2 = float(savings_model.get("grid_co2_kg_per_kwh", CO2_KG_PER_KWH_GRID))
        horizon = int(savings_model.get("horizon_months", 12))

        monthly_km = dist * days
        annual_km = monthly_km * horizon

        if submode == "ev_switch":
            fuel_baseline_l = monthly_km / mileage
            fuel_saved_l = fuel_baseline_l
            gross_fuel_spend = fuel_baseline_l * fuel_price
            ev_kwh = (monthly_km / 100.0) * ev_kwh_per_100
            ev_cost = ev_kwh * elec_rate
            net_money_mo = gross_fuel_spend - ev_cost
            net_co2_mo = max(0.0, (fuel_saved_l * co2_per_l) - (ev_kwh * grid_co2))

            dist_value = f"{_format_num(monthly_km, 0)} km/mo fossil-free"
            dist_formula = f"{_format_num(dist)} km × {int(days)} days = {_format_num(monthly_km, 0)} km/mo shifted off petrol/diesel"
            fuel_value = f"{_format_num(fuel_saved_l)} L petrol saved"
            fuel_formula = f"{_format_num(monthly_km, 0)} km ÷ {_format_num(mileage)} km/L = {_format_num(fuel_saved_l)} L/mo (vs {_format_num(ev_kwh)} kWh EV)"
            co2_value = f"{_format_num(net_co2_mo)} kg CO₂e/mo"
            co2_formula = f"({ _format_num(fuel_saved_l) } L × {co2_per_l}) − ({ _format_num(ev_kwh) } kWh × {grid_co2}) = {_format_num(net_co2_mo)} kg/mo ({_format_num(net_co2_mo * horizon, 0)} kg/yr)"
            money_formula = f"Fuel {format_compact_currency(gross_fuel_spend, sym)} − EV Power {format_compact_currency(ev_cost, sym)} = {format_compact_currency(net_money_mo, sym, '/mo')}"
            time_applicable = False
            time_val = ""
            time_formula = ""
        elif submode == "trip_reduction":
            saved_km_mo = monthly_km * ratio
            fuel_saved_l = saved_km_mo / mileage
            net_money_mo = fuel_saved_l * fuel_price
            ev_cost = 0.0
            gross_fuel_spend = net_money_mo
            net_co2_mo = fuel_saved_l * co2_per_l
            hours_saved_mo = saved_km_mo / avg_speed

            dist_value = f"{_format_num(saved_km_mo, 0)} km/mo avoided"
            dist_formula = f"{_format_num(dist)} km × {int(days)} days × {int(ratio * 100)}% reduction = {_format_num(saved_km_mo, 0)} km/mo ({_format_num(saved_km_mo * horizon, 0)} km/yr)"
            fuel_value = f"{_format_num(fuel_saved_l)} L fuel/mo"
            fuel_formula = f"{_format_num(saved_km_mo, 0)} km saved ÷ {_format_num(mileage)} km/L = {_format_num(fuel_saved_l)} L/mo"
            co2_value = f"{_format_num(net_co2_mo)} kg CO₂e/mo"
            co2_formula = f"{_format_num(fuel_saved_l)} L × {co2_per_l} kg/L = {_format_num(net_co2_mo)} kg/mo ({_format_num(net_co2_mo * horizon, 0)} kg/yr)"
            money_formula = f"{_format_num(fuel_saved_l)} L × {format_compact_currency(fuel_price, sym)}/L = {format_compact_currency(net_money_mo, sym, '/mo')}"
            time_applicable = True
            time_val = f"{_format_num(hours_saved_mo)} hrs/mo reclaimed"
            time_formula = f"{_format_num(saved_km_mo, 0)} km ÷ {_format_num(avg_speed, 0)} km/h avg commute = {_format_num(hours_saved_mo)} hrs/mo"
        else:
            base_fuel_l = monthly_km / mileage
            rec_fuel_l = monthly_km / rec_mileage
            fuel_saved_l = max(0.0, base_fuel_l - rec_fuel_l)
            gross_fuel_spend = base_fuel_l * fuel_price
            ev_cost = rec_fuel_l * fuel_price
            net_money_mo = fuel_saved_l * fuel_price
            net_co2_mo = fuel_saved_l * co2_per_l

            dist_value = f"{_format_num(annual_km, 0)} km/yr cleaner"
            dist_formula = f"{_format_num(dist)} km × {int(days)} days × {horizon} mo driven at higher efficiency ({_format_num(rec_mileage)} vs {_format_num(mileage)} km/L)"
            fuel_value = f"{_format_num(fuel_saved_l)} L/mo saved"
            fuel_formula = f"({ _format_num(monthly_km, 0) }÷{ _format_num(mileage) }) − ({ _format_num(monthly_km, 0) }÷{ _format_num(rec_mileage) }) = {_format_num(fuel_saved_l)} L/mo"
            co2_value = f"{_format_num(net_co2_mo)} kg CO₂e/mo"
            co2_formula = f"{_format_num(fuel_saved_l)} L × {co2_per_l} kg/L = {_format_num(net_co2_mo)} kg/mo ({_format_num(net_co2_mo * horizon, 0)} kg/yr)"
            money_formula = f"{_format_num(fuel_saved_l)} L × {format_compact_currency(fuel_price, sym)}/L = {format_compact_currency(net_money_mo, sym, '/mo')}"
            time_applicable = False
            time_val = ""
            time_formula = ""

        net_money_yr = net_money_mo * horizon
        transport_status = "verified" if savings_model.get("transport_verified") else "context"
        items = [
            {
                "pillar_key": "money",
                "item_name": f"Money Saved ({winner_label} vs {baseline_label})",
                "category": "Money Saved",
                "value_display": f"{format_compact_currency(net_money_mo, sym, '/mo')} ({format_compact_currency(net_money_yr, sym, '/yr')})",
                "baseline_value": format_compact_currency(gross_fuel_spend, sym, "/mo"),
                "recommended_value": format_compact_currency(ev_cost, sym, "/mo"),
                "proof_formula": money_formula,
                "is_applicable": True,
                "status": transport_status,
                "source_stage": "Stage 1-3",
            },
            {
                "pillar_key": "distance",
                "item_name": "Distance & Travel Saved",
                "category": "Distance & Travel",
                "value_display": dist_value,
                "baseline_value": f"{_format_num(monthly_km, 0)} km/mo ICE",
                "recommended_value": f"{_format_num(monthly_km * (0 if submode == 'ev_switch' else 1 - ratio), 0)} km/mo ICE",
                "proof_formula": dist_formula,
                "is_applicable": True,
                "status": transport_status,
                "source_stage": "Stage 1-2",
            },
            {
                "pillar_key": "fuel_energy",
                "item_name": "Fuel Saved",
                "category": "Fuel & Energy",
                "value_display": fuel_value,
                "baseline_value": f"{_format_num(monthly_km / mileage)} L/mo",
                "recommended_value": "EV / Reduced Fuel" if submode != "efficiency_upgrade" else f"{_format_num(monthly_km / rec_mileage)} L/mo",
                "proof_formula": fuel_formula,
                "is_applicable": True,
                "status": transport_status,
                "source_stage": "Stage 2-3",
            },
            {
                "pillar_key": "environment",
                "item_name": "Environment Harm Prevented",
                "category": "Environment (CO₂e)",
                "value_display": co2_value,
                "baseline_value": f"{_format_num((monthly_km / mileage) * co2_per_l)} kg/mo",
                "recommended_value": f"{_format_num(max(0.0, (monthly_km / mileage) * co2_per_l - net_co2_mo))} kg/mo",
                "proof_formula": co2_formula,
                "is_applicable": True,
                "status": transport_status,
                "source_stage": "Stage 3",
            },
        ]
        if time_applicable:
            items.insert(
                1,
                {
                    "pillar_key": "time",
                    "item_name": "Commute Time Saved",
                    "category": "Time & Effort",
                    "value_display": time_val,
                    "baseline_value": f"{_format_num(monthly_km / avg_speed)} hrs/mo",
                    "recommended_value": f"{_format_num((monthly_km * (1 - ratio)) / avg_speed)} hrs/mo",
                    "proof_formula": time_formula,
                    "is_applicable": True,
                    "status": transport_status,
                    "source_stage": "Stage 2",
                },
            )
        summary_label = f"Savings If You Choose {winner_label} ({horizon} Mo)"
        summary_value = f"{format_compact_currency(net_money_yr, sym)} · {_format_num(net_co2_mo * horizon, 0)} kg CO₂e cut"

    else:
        base_mo = float(control_values.get("baseline_monthly_cost", 25000.0))
        rec_mo = float(control_values.get("recommended_monthly_cost", 0.0))
        eng_hrs_wk = float(control_values.get("eng_hours_saved_weekly", 4.0))
        horizon = max(1, int(control_values.get("horizon_months", 12)))

        hourly_rate = float(savings_model.get("hourly_rate", 1800.0 if sym == "₹" else 85.0))
        avoided_nodes = int(savings_model.get("avoided_nodes", 0))
        watts_per_node = float(savings_model.get("watts_per_node", DEFAULT_SERVER_NODE_WATTS))
        grid_co2 = float(savings_model.get("grid_co2_kg_per_kwh", CO2_KG_PER_KWH_GRID))
        hrs_per_mo = float(savings_model.get("hours_per_month", HOURS_PER_MONTH))

        direct_mo = base_mo - rec_mo
        direct_total = direct_mo * horizon
        total_hours_saved = eng_hrs_wk * WEEKS_PER_MONTH * horizon
        eng_value_total = total_hours_saved * hourly_rate
        combined_total = direct_total + eng_value_total
        pct_saved = ((base_mo - rec_mo) / base_mo * 100.0) if base_mo > 0 else 0.0

        eng_sprints_label = (
            f"{_format_num(total_hours_saved, 0)} hrs ({_format_num(total_hours_saved / 40.0)} wks)"
        )
        money_status = "verified" if savings_model.get("money_verified") else "context"
        time_status = "verified" if savings_model.get("time_verified") and eng_hrs_wk > 0 else "context"

        if archetype == "business_profit_finance":
            items = [
                {
                    "pillar_key": "company_profit",
                    "item_name": "Net Profit Gain to Company",
                    "category": "Company Profit",
                    "value_display": f"+{format_compact_currency(combined_total, sym)} ({_format_num(pct_saved, 0)}% cost cut)",
                    "baseline_value": format_compact_currency(base_mo * horizon, sym),
                    "recommended_value": format_compact_currency(rec_mo * horizon, sym),
                    "proof_formula": (
                        f"Cash {format_compact_currency(direct_total, sym)} + Productivity {format_compact_currency(eng_value_total, sym)} "
                        f"= +{format_compact_currency(combined_total, sym)} EBITDA upside over {horizon} mo"
                    ),
                    "is_applicable": True,
                    "status": money_status,
                    "source_stage": "Stage 1-3",
                },
                {
                    "pillar_key": "money",
                    "item_name": "Direct Operating Spend Saved",
                    "category": "Cash Flow",
                    "value_display": f"{format_compact_currency(direct_total, sym)} ({format_compact_currency(direct_mo, sym, '/mo')})",
                    "baseline_value": format_compact_currency(base_mo, sym, "/mo"),
                    "recommended_value": format_compact_currency(rec_mo, sym, "/mo"),
                    "proof_formula": f"({format_compact_currency(base_mo, sym)} − {format_compact_currency(rec_mo, sym)}) × {horizon} mo = {format_compact_currency(direct_total, sym)}",
                    "is_applicable": True,
                    "status": money_status,
                    "source_stage": "Stage 1-2",
                },
                {
                    "pillar_key": "time",
                    "item_name": "Team Capacity Reclaimed",
                    "category": "Time & Output",
                    "value_display": eng_sprints_label,
                    "baseline_value": "Manual Overhead",
                    "recommended_value": f"-{_format_num(eng_hrs_wk)} hrs/wk",
                    "proof_formula": f"{_format_num(eng_hrs_wk)} hrs/wk × {WEEKS_PER_MONTH} wks/mo × {horizon} mo = {_format_num(total_hours_saved, 0)} hrs",
                    "is_applicable": True,
                    "status": time_status,
                    "source_stage": "Stage 2-3",
                },
            ]
            summary_label = f"Company Profit Impact If Chosen ({horizon} Mo)"
            summary_value = format_compact_currency(combined_total, sym)
        else:
            # software_infra_cost or operations_policy_general
            items = [
                {
                    "pillar_key": "money",
                    "item_name": (
                        "Infra & Profit Value Saved"
                        if archetype == "software_infra_cost"
                        else "Cost & Risk Exposure Saved"
                    ),
                    "category": "Money & Profit",
                    "value_display": f"{format_compact_currency(direct_total, sym)} cash ({format_compact_currency(combined_total, sym)} total)",
                    "baseline_value": format_compact_currency(base_mo * horizon, sym),
                    "recommended_value": format_compact_currency(rec_mo * horizon, sym),
                    "proof_formula": (
                        f"({format_compact_currency(base_mo, sym)} − {format_compact_currency(rec_mo, sym)}) × {horizon} mo = "
                        f"{format_compact_currency(direct_total, sym)} + {_format_num(total_hours_saved, 0)}h × {format_compact_currency(hourly_rate, sym)}/h"
                    ),
                    "is_applicable": True,
                    "status": money_status,
                    "source_stage": "Stage 1-3",
                },
                {
                    "pillar_key": "time",
                    "item_name": (
                        "Engineering Velocity Reclaimed"
                        if archetype == "software_infra_cost"
                        else "Cycle Time & Effort Saved"
                    ),
                    "category": "Time & Effort",
                    "value_display": eng_sprints_label,
                    "baseline_value": "Higher Maint Overhead",
                    "recommended_value": f"-{_format_num(eng_hrs_wk)} hrs/wk ops",
                    "proof_formula": f"{_format_num(eng_hrs_wk)} hrs/wk × {WEEKS_PER_MONTH} wks/mo × {horizon} mo = {_format_num(total_hours_saved, 0)} hrs saved",
                    "is_applicable": True,
                    "status": time_status,
                    "source_stage": "Stage 2-3",
                },
            ]

            if avoided_nodes > 0 and watts_per_node > 0:
                kwh_mo = (avoided_nodes * watts_per_node * hrs_per_mo) / 1000.0
                co2_mo = kwh_mo * grid_co2
                items.append(
                    {
                        "pillar_key": "fuel_energy",
                        "item_name": "Server Compute Energy Saved",
                        "category": "Infra Energy",
                        "value_display": f"{_format_num(kwh_mo)} kWh/mo server draw avoided",
                        "baseline_value": f"{avoided_nodes} Extra Node(s)",
                        "recommended_value": "Consolidated Tier",
                        "proof_formula": (
                            f"{avoided_nodes} avoided cluster node × {int(watts_per_node)}W × {int(hrs_per_mo)}h ÷ 1,000 = "
                            f"{_format_num(kwh_mo)} kWh/mo ({_format_num(kwh_mo * horizon, 0)} kWh/{horizon}mo)"
                        ),
                        "is_applicable": True,
                        "status": "context",
                        "source_stage": "Stage 2",
                    }
                )
                items.append(
                    {
                        "pillar_key": "environment",
                        "item_name": "Cloud Carbon Harm Prevented",
                        "category": "Environment (CO₂e)",
                        "value_display": f"{_format_num(co2_mo)} kg CO₂e/mo ({_format_num(co2_mo * horizon, 0)} kg)",
                        "baseline_value": f"{_format_num(co2_mo)} kg/mo",
                        "recommended_value": "0 kg extra tier",
                        "proof_formula": f"{_format_num(kwh_mo)} kWh/mo × {grid_co2} kg CO₂e/kWh (CEA grid factor) = {_format_num(co2_mo)} kg/mo",
                        "is_applicable": True,
                        "status": "context",
                        "source_stage": "Stage 3",
                    }
                )

            summary_label = f"Total Value If You Choose {winner_label} ({horizon} Mo)"
            summary_value = format_compact_currency(combined_total, sym)

    # Final Verification Guardrail row
    guard_status = "verified" if open_count == 0 else "gap_pending"
    score_str = f" · Score {winner_score}/100" if winner_score is not None else ""
    guard_extra = ""
    if guardrail_meta and guardrail_meta.get("capital_at_risk"):
        guard_extra = f" · Risk Shield {guardrail_meta['capital_at_risk']}"
    items.append(
        {
            "pillar_key": "guardrail",
            "item_name": "Stage 3 Evidence & Risk Guardrail",
            "category": "Verification & Risk",
            "value_display": f"{resolved_count}/{total_gaps} Gaps Cleared{score_str}",
            "baseline_value": f"{open_count} Open Gaps",
            "recommended_value": winner_label,
            "proof_formula": (
                f"Backed by {stage_connection.get('stage2_facts_count', 0)} structured Stage 2 facts, "
                f"{resolved_count} resolved unknowns{guard_extra}"
            ),
            "is_applicable": True,
            "status": guard_status,
            "source_stage": "Stage 3",
        }
    )

    return {
        "items": items[:6],
        "summary_label": summary_label,
        "summary_value": summary_value,
    }


def _build_cache_signature(corpus: Dict[str, Any]) -> str:
    """Create a deterministic cache signature for idempotent ledger persistence."""
    payload = {
        "schema": LEDGER_SCHEMA_VERSION,
        "version": corpus["version"],
        "winner": corpus["winner_name"],
        "runner_up": corpus["runner_up_name"],
        "facts_count": len(corpus["facts"]),
        "resolved_gaps": len(corpus["resolved_gaps"]),
        "gap_answers": corpus["gap_answers"],
        "is_stale": corpus["is_stale"],
    }
    encoded = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:16]


def get_or_build_smart_ledger(
    decision: Decision,
    db: Session,
    force_refresh: bool = False,
    force_mock: bool = False,
) -> Dict[str, Any]:
    """
    Retrieve persisted Smart Savings & Proof Ledger when still valid, or compute
    and persist a freshly grounded ledger deterministically across reloads.
    """
    corpus = _collect_decision_corpus(decision, db)
    cache_sig = _build_cache_signature(corpus)

    rec = dict(decision.recommendation) if isinstance(decision.recommendation, dict) else {}
    existing_ledger = rec.get("live_ledger")
    if (
        not force_refresh
        and isinstance(existing_ledger, dict)
        and existing_ledger.get("ledger_version") == LEDGER_SCHEMA_VERSION
        and existing_ledger.get("cache_signature") == cache_sig
    ):
        cached_copy = dict(existing_ledger)
        cached_copy["cached"] = True
        return cached_copy

    extracted = _extract_grounded_parameters(corpus)
    archetype, submode = _detect_archetype_and_mode(corpus, extracted)
    enrichment = _optional_live_enrichment(
        corpus, archetype, extracted, force_mock=force_mock
    )

    savings_model, controls, ledger_title = _build_savings_model_and_controls(
        corpus=corpus,
        extracted=extracted,
        archetype=archetype,
        submode=submode,
        llm_data=enrichment["llm"],
    )

    control_values = {c["key"]: float(c["value"]) for c in controls}
    stage_connection = {
        "stage1_sources": corpus["stage1_sources"],
        "stage2_facts_count": len(corpus["facts"]),
        "stage2_resolved_gaps": len(corpus["resolved_gaps"]),
        "stage2_open_gaps": len(corpus["open_gaps"]),
        "stage3_winner": corpus["winner_name"],
        "stage3_score": corpus["winner_score"],
    }

    raw_shield = corpus.get("blunder_shield")
    shield = raw_shield if isinstance(raw_shield, dict) else {}
    guardrail_meta = {
        "capital_at_risk": str(shield.get("capital_at_risk") or ""),
    }

    computed = compute_ledger_from_model(
        savings_model=savings_model,
        control_values=control_values,
        stage_connection=stage_connection,
        guardrail_meta=guardrail_meta,
    )

    today_iso = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    ledger_payload: Dict[str, Any] = {
        "ledger_version": LEDGER_SCHEMA_VERSION,
        "cache_signature": cache_sig,
        "cached": False,
        "as_of_date": today_iso,
        "pricing_source": enrichment["pricing_source"],
        "ledger_title": str(ledger_title).upper()[:64],
        "savings_headline": f"If you choose {corpus['winner_name']} over {corpus['runner_up_name']}",
        "field_label": _field_display_label(archetype),
        "market_benchmarks": enrichment.get("market_benchmarks", []),
        "decision_archetype": archetype,
        "is_financial": True,
        "currency": extracted["currency_code"],
        "summary_label": computed["summary_label"],
        "summary_value": computed["summary_value"],
        "recommended_option": corpus["winner_name"],
        "runner_up_option": corpus["runner_up_name"],
        "stage_connection": stage_connection,
        "items": computed["items"],
        "calibrator_controls": controls[:4],
        "savings_model": savings_model,
        "sources": enrichment["sources"],
    }

    # Persist onto decision.recommendation ONLY when synthesis already exists so GET /synthesis invariants stay intact
    if corpus["has_synthesis"]:
        rec["live_ledger"] = ledger_payload
        decision.recommendation = rec
        flag_modified(decision, "recommendation")
        db.commit()
        db.refresh(decision)

    return ledger_payload
