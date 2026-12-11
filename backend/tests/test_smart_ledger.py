"""
Regression and mathematical-integrity tests for the Smart Savings & Proof Planning Ledger.
Covers:
- Transport / EV physical savings (Money, Distance, Fuel, CO2e)
- Software / Cloud infra savings + honest N/A handling for non-physical axes
- Non-compute / policy decisions (no fabricated physical fuel/CO2e or verified lies)
- Database persistence across reloads, gap invalidation, and explicit ?force_refresh=true
- Live calibrator recalculation invariants
"""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.models import Attachment, Decision, Folder, User
from app.services.smart_ledger import compute_ledger_from_model


@pytest.fixture
def ledger_auth_headers(client: TestClient):
    email = "ledger_user@decisionlens.ai"
    password = "SecurePassword123!"
    client.post("/api/auth/register", json={"email": email, "password": password})
    login_res = client.post("/api/auth/login", json={"email": email, "password": password})
    token = login_res.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def ledger_user(db_session: Session, ledger_auth_headers: dict):
    return db_session.query(User).filter(User.email == "ledger_user@decisionlens.ai").first()


@pytest.fixture
def ledger_folder(client: TestClient, ledger_auth_headers: dict, db_session: Session):
    res = client.post(
        "/api/folders",
        json={"name": "Ledger Workspace", "description": "Smart ledger verification"},
        headers=ledger_auth_headers,
    )
    fid = res.json()["id"]
    return db_session.query(Folder).filter(Folder.id == fid).first()


def _base_recommendation(winner: str, runner_up: str, score: float = 84.0) -> dict:
    return {
        "decision_id": 1,
        "synthesis_type": "recommendation",
        "decision_status": "READY",
        "headline": f"Select {winner} over {runner_up}",
        "recommendation_text": f"Adopt {winner} for durable operational value.",
        "conditional_triggers": [],
        "alternatives_considered": [
            {"name": winner, "is_recommended": True, "score": score},
            {"name": runner_up, "is_recommended": False, "score": 68.0},
        ],
        "supporting_evidence": [],
        "assumptions": [],
        "risks_and_mitigations": [],
        "counterarguments": [],
        "confidence_assessment": {"level": "HIGH", "score": 0.85, "rationale": "Grounded facts"},
        "roadmap": {"title": "Execution Roadmap", "phases": []},
        "canonical_result": {
            "decision_id": 1,
            "winner_option_name": winner,
            "winner_score": score,
            "ranking": [],
        },
        "domain": "OPERATIONS",
        "is_stale": False,
        "created_at": "2026-12-11T00:00:00Z",
        "version": 1,
    }


def test_ev_commute_ledger_computes_exact_fuel_distance_money_and_co2(
    client: TestClient,
    ledger_auth_headers: dict,
    ledger_user: User,
    ledger_folder: Folder,
    db_session: Session,
):
    decision = Decision(
        owner_id=ledger_user.id,
        folder_id=ledger_folder.id,
        title="Office Commute Fleet: Ather EV vs Petrol Scooter",
        problem_statement="Daily commute of 40 km across 22 days per month with current scooter mileage 45 km/L and petrol at ₹102/L in Bengaluru.",
        domain="OPERATIONS",
        raw_input="Distance is 40 km/day, 22 days per month. Current petrol scooter gives 45 km/L at ₹102/L.",
        points={"facts": ["40 km daily commute across 22 days per month", "Petrol costs ₹102/L, baseline mileage 45 km/L"]},
        gaps={"gaps": [{"id": "g1", "question": "Daily distance?", "status": "answered", "answer": "40 km"}]},
        recommendation=_base_recommendation("Ather EV Scooter", "Petrol Scooter", 89.0),
    )
    db_session.add(decision)
    db_session.commit()
    db_session.refresh(decision)

    res = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_mock=true",
        headers=ledger_auth_headers,
    )
    assert res.status_code == 200
    data = res.json()

    assert data["ledger_version"] == 3
    assert data["currency"] == "INR"
    assert data["decision_archetype"] == "transport_commute_ev"
    assert data["cached"] is False
    assert "If you choose Ather EV Scooter" in data["savings_headline"]
    assert "Transport" in data["field_label"]

    pillars = {item["pillar_key"]: item for item in data["items"]}
    assert {"money", "distance", "fuel_energy", "environment", "guardrail"} <= set(pillars.keys())
    assert "time" not in pillars  # Pure powertrain switch avoids noisy N/A route duration row

    # 40 km * 22 days = 880 km/mo
    assert "880 km/mo fossil-free" in pillars["distance"]["value_display"]
    # 880 / 45 = 19.6 L/mo
    assert "19.6 L petrol saved" in pillars["fuel_energy"]["value_display"]
    assert "kg CO" in pillars["environment"]["value_display"]
    assert pillars["money"]["is_applicable"] is True
    assert pillars["fuel_energy"]["is_applicable"] is True
    assert pillars["environment"]["is_applicable"] is True
    assert "Proof:" not in pillars["money"]["proof_formula"]  # raw formula text cleanly returned
    assert "880 km" in pillars["fuel_energy"]["proof_formula"]

    # Verified controls extracted directly from text
    ctrls = {c["key"]: c for c in data["calibrator_controls"]}
    assert ctrls["distance_km"]["value"] == 40.0
    assert ctrls["distance_km"]["source_type"] == "verified"
    assert ctrls["days_per_month"]["value"] == 22
    assert ctrls["mileage_km_per_l"]["value"] == 45.0
    assert ctrls["fuel_price_per_l"]["value"] == 102.0


def test_software_infra_ledger_computes_real_spend_and_avoids_fake_km(
    client: TestClient,
    ledger_auth_headers: dict,
    ledger_user: User,
    ledger_folder: Folder,
    db_session: Session,
):
    decision = Decision(
        owner_id=ledger_user.id,
        folder_id=ledger_folder.id,
        title="Backend Cache Scaling: PostgreSQL + PgBouncer vs Managed Redis",
        problem_statement="Managed Redis costs ₹25,000/month whereas PostgreSQL + PgBouncer costs ₹0 extra and saves 6 hours/week in ops.",
        domain="SOFTWARE",
        raw_input="Managed Redis costs ₹25,000/mo in Bengaluru Mumbai workloads; PostgreSQL + PgBouncer is ₹0 extra.",
        points={"facts": ["Managed Redis tier quoted at ₹25,000/mo", "PgBouncer saves 6 hours/week Ops burden"]},
        gaps={"gaps": [{"id": "g1", "question": "Budget cap?", "status": "answered", "answer": "₹25,000/mo max"}]},
        recommendation=_base_recommendation("PostgreSQL + PgBouncer", "Managed Redis", 86.0),
    )
    db_session.add(decision)
    db_session.commit()
    db_session.refresh(decision)

    res = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_mock=true",
        headers=ledger_auth_headers,
    )
    assert res.status_code == 200
    data = res.json()

    assert data["decision_archetype"] == "software_infra_cost"
    pillars = {item["pillar_key"]: item for item in data["items"]}

    # Cash saving: ₹25,000 * 12 = ₹3.00 Lakh
    assert "₹3.00 Lakh cash" in pillars["money"]["value_display"]
    assert pillars["money"]["status"] == "verified"

    # Non-transport digital architecture omits irrelevant commute distance clutter
    assert "distance" not in pillars

    # Skipping separate Managed Redis server cluster reflects explicit server power avoidance
    assert pillars["fuel_energy"]["is_applicable"] is True
    assert "kWh/mo" in pillars["fuel_energy"]["value_display"]
    assert "CO" in pillars["environment"]["value_display"]


def test_business_profit_ledger_computes_company_profit_and_margin(
    client: TestClient,
    ledger_auth_headers: dict,
    ledger_user: User,
    ledger_folder: Folder,
    db_session: Session,
):
    decision = Decision(
        owner_id=ledger_user.id,
        folder_id=ledger_folder.id,
        title="B2B Support Ops: Self-Hosted Copilot vs Third-Party Enterprise Suite",
        problem_statement="Evaluate annual profit impact for the company: Third-Party Enterprise Suite costs $2,500/mo while Self-Hosted Copilot costs $500/mo and saves 8 hours/week.",
        domain="BUSINESS",
        raw_input="Enterprise suite is $2,500/month. Self-Hosted Copilot runs at $500/mo and saves 8 hrs/week.",
        points={"facts": ["Third-Party Enterprise Suite costs $2,500/mo", "Self-Hosted Copilot costs $500/mo"]},
        gaps={"gaps": []},
        recommendation=_base_recommendation("Self-Hosted Copilot", "Third-Party Enterprise Suite", 88.0),
    )
    db_session.add(decision)
    db_session.commit()
    db_session.refresh(decision)

    res = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_mock=true",
        headers=ledger_auth_headers,
    )
    assert res.status_code == 200
    data = res.json()
    assert data["decision_archetype"] == "business_profit_finance"
    assert "Company Profit" in data["field_label"]

    pillars = {item["pillar_key"]: item for item in data["items"]}
    assert "company_profit" in pillars
    assert "distance" not in pillars
    assert "fuel_energy" not in pillars
    assert "80% cost cut" in pillars["company_profit"]["value_display"]
    assert "$24,000" in pillars["money"]["value_display"]


def test_non_physical_policy_decision_omits_fake_energy_and_verified_tags(
    client: TestClient,
    ledger_auth_headers: dict,
    ledger_user: User,
    ledger_folder: Folder,
    db_session: Session,
):
    decision = Decision(
        owner_id=ledger_user.id,
        folder_id=ledger_folder.id,
        title="Vendor NDA Mutual Indemnification Clause A vs Clause B",
        problem_statement="Evaluate legal indemnification language across partner contract templates without budget figures.",
        domain="LEGAL",
        raw_input="Standard NDA clause review between Clause A and Clause B.",
        points={"facts": ["Mutual indemnification protects IP ownership"]},
        gaps={"gaps": []},
        recommendation=_base_recommendation("Clause A", "Clause B", 80.0),
    )
    db_session.add(decision)
    db_session.commit()
    db_session.refresh(decision)

    res = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_mock=true",
        headers=ledger_auth_headers,
    )
    assert res.status_code == 200
    pillars = {item["pillar_key"]: item for item in res.json()["items"]}

    assert "distance" not in pillars
    assert "fuel_energy" not in pillars
    assert "environment" not in pillars
    # Since no user cost was supplied, money row must not lie and mark itself 'verified'
    assert pillars["money"]["status"] == "context"


def test_ledger_persistence_gap_invalidation_and_force_refresh(
    client: TestClient,
    ledger_auth_headers: dict,
    ledger_user: User,
    ledger_folder: Folder,
    db_session: Session,
):
    decision = Decision(
        owner_id=ledger_user.id,
        folder_id=ledger_folder.id,
        title="EV Fleet Expansion vs Leasing Petrol Vans",
        problem_statement="30 km route 20 days per month, 15 km/L at ₹100/L.",
        domain="OPERATIONS",
        gaps={"gaps": [{"id": "g1", "question": "Route length?", "status": "open", "answer": None}]},
        recommendation=_base_recommendation("EV Vans", "Petrol Vans", 82.0),
    )
    db_session.add(decision)
    db_session.commit()
    db_session.refresh(decision)

    # First build computes & persists into decision.recommendation['live_ledger']
    first = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_mock=true",
        headers=ledger_auth_headers,
    ).json()
    assert first["cached"] is False
    assert first["stage_connection"]["stage2_resolved_gaps"] == 0

    # Reload / repeat call serves identical persisted ledger deterministically
    second = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_mock=true",
        headers=ledger_auth_headers,
    ).json()
    assert second["cached"] is True
    assert second["cache_signature"] == first["cache_signature"]
    assert second["summary_value"] == first["summary_value"]

    # Force refresh bypasses cache intentionally
    refreshed = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_refresh=true&force_mock=true",
        headers=ledger_auth_headers,
    ).json()
    assert refreshed["cached"] is False

    # Answering a gap changes cache signature and updates persisted guardrail count
    decision.gaps = {
        "gaps": [{"id": "g1", "question": "Route length?", "status": "answered", "answer": "60 km/day"}]
    }
    db_session.commit()

    after_gap = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt?force_mock=true",
        headers=ledger_auth_headers,
    ).json()
    assert after_gap["cached"] is False
    assert after_gap["cache_signature"] != first["cache_signature"]
    assert after_gap["stage_connection"]["stage2_resolved_gaps"] == 1


def test_calibrator_slider_change_scales_savings_monotonically():
    model = {
        "archetype": "transport_commute_ev",
        "submode": "trip_reduction",
        "currency_symbol": "₹",
        "winner_label": "Hybrid WFH",
        "baseline_label": "Full Office Commute",
        "trip_reduction_ratio": 0.6,
        "avg_speed_kmh": 30.0,
        "co2_kg_per_litre": 2.31,
        "horizon_months": 12,
        "transport_verified": True,
    }
    stage_conn = {"stage2_facts_count": 2, "stage2_resolved_gaps": 1, "stage2_open_gaps": 0, "stage3_score": 85}

    low = compute_ledger_from_model(
        model,
        {"distance_km": 25.0, "days_per_month": 20.0, "mileage_km_per_l": 15.0, "fuel_price_per_l": 100.0},
        stage_conn,
    )
    high = compute_ledger_from_model(
        model,
        {"distance_km": 50.0, "days_per_month": 20.0, "mileage_km_per_l": 15.0, "fuel_price_per_l": 100.0},
        stage_conn,
    )

    low_dist = next(i for i in low["items"] if i["pillar_key"] == "distance")["value_display"]
    high_dist = next(i for i in high["items"] if i["pillar_key"] == "distance")["value_display"]
    assert "300 km/mo avoided" in low_dist
    assert "600 km/mo avoided" in high_dist
    assert low["summary_value"] != high["summary_value"]


def test_ledger_handles_attachments_punctuation_and_live_enrichment_prompt(
    client: TestClient,
    ledger_auth_headers: dict,
    ledger_user: User,
    ledger_folder: Folder,
    db_session: Session,
    monkeypatch,
):
    from types import SimpleNamespace
    import app.services.smart_ledger as smart_ledger

    decision = Decision(
        owner_id=ledger_user.id,
        folder_id=ledger_folder.id,
        title="Redis Cluster vs Single PostgreSQL Instance",
        problem_statement="Evaluate managed Redis cost vs PostgreSQL during exam spikes. Bad tokens: $ , INR , Rs.,",
        domain="SOFTWARE",
        raw_input="Check attachment quote.",
        points=[],  # Deliberately malformed non-dict JSON to confirm crash resilience
        gaps={"gaps": []},
        research=[],
        recommendation=_base_recommendation("PostgreSQL", "Managed Redis Cluster", 87.0),
    )
    db_session.add(decision)
    db_session.commit()
    db_session.refresh(decision)

    attachment = Attachment(
        owner_id=ledger_user.id,
        decision_id=decision.id,
        original_name="cloud_quote.pdf",
        stored_path="/tmp/cloud_quote.pdf",
        media_type="application/pdf",
        file_size=1024,
        extracted_text="Managed Redis Cluster vendor quote is ₹18,500/mo plus $ , ops tax.",
    )
    db_session.add(attachment)
    db_session.commit()

    # Exercise live non-mock LLM parameter extraction path (catches missing corpus/extracted keys)
    monkeypatch.setenv("TESTING", "0")
    monkeypatch.setattr(smart_ledger.settings, "ai_provider", "openai", raising=False)
    monkeypatch.setattr(smart_ledger, "execute_web_search", lambda *a, **kw: [])

    def _fake_create(**kwargs):
        msg = SimpleNamespace(content='{"ledger_title": "POSTGRES VS REDIS", "eng_hours_saved_weekly": 5}')
        return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=_fake_create)))
    monkeypatch.setattr(smart_ledger, "get_llm_client_and_model", lambda task="default": (fake_client, "gpt-4o-mini", "openai"))

    res = client.post(
        f"/api/decisions/{decision.id}/live-cost-receipt",
        headers=ledger_auth_headers,
    )
    assert res.status_code == 200
    data = res.json()
    assert data["ledger_title"] == "POSTGRES VS REDIS"
    assert "1 Attachment" in data["stage_connection"]["stage1_sources"]
    ctrls = {c["key"]: c for c in data["calibrator_controls"]}
    assert ctrls["baseline_monthly_cost"]["value"] == 18500
    assert ctrls["eng_hours_saved_weekly"]["value"] == 5.0
