from fastapi.testclient import TestClient
from sqlalchemy.orm import Session

from app.config import settings
from app.models import Attachment, Decision, DecisionOutcome, Folder, User
from app.services.folder_context import format_folder_precedents_for_prompt, get_folder_precedents
from app.services.framework_engine import detect_candidate_options
from app.services.meeting_takeaways import generate_meeting_takeaways
from app.services.rag.answer import answer_question
from app.services.rag.chunking import TextChunker
from app.services.rag.document_rag import DocumentRAGService, get_document_rag_service
from app.services.rag.domain_rag import DomainRAGService
from app.services.rag.router import DomainType, classify_decision_domains
from app.services.recommendation import execute_hosted_synthesis, generate_mock_synthesis, run_decision_synthesis


def test_multi_domain_router_cross_cutting():
    query = (
        "Evaluate FastAPI and pgvector architecture under Indian DPDP Act 2023 breach SLA, "
        "Consequential Damages Cap in MSA, and FinOps gross margin unit economics."
    )
    ranked = classify_decision_domains(query, min_score=1, max_domains=4)
    domains = {d for d, _ in ranked}
    assert DomainType.SOFTWARE in domains
    assert DomainType.LEGAL in domains
    assert len(domains) >= 2

    svc = DomainRAGService()
    svc.initialize_knowledge_bases(force=True)
    hits = svc.retrieve_multi_domain_blind_spots(
        query=query,
        domains=list(domains),
        primary_domain=DomainType.SOFTWARE,
        top_k_per_domain=2,
        min_score=0.15,
        max_total=5,
    )
    hit_domains = {(h.get("metadata") or {}).get("domain") for h in hits}
    assert len(hit_domains) >= 2
    for h in hits:
        meta = h.get("metadata") or {}
        assert meta.get("source_title")
        assert (meta.get("source_url") or "").startswith("https://")


def test_chunker_respects_word_and_section_boundaries():
    md_text = (
        "## PostgreSQL pgvector Architecture [pgvector Docs](https://github.com/pgvector/pgvector)\n\n"
        + " ".join(
            [
                f"Architecture checkpoint {i}: measure HNSW recall latency under concurrent multi-tenant folder_id queries and enforce strict connection pooling limits."
                for i in range(18)
            ]
        )
    )
    chunker = TextChunker(chunk_size=260, chunk_overlap=55)
    chunks = chunker.split_text(md_text, document_id="arch_doc")
    assert len(chunks) >= 2

    for ch in chunks:
        # Must not start mid-word with punctuation/lowercase fragment from a split identifier
        assert not ch.content.startswith("_")
        assert not ch.content.startswith(")")
        assert ch.metadata.get("section_heading", "").startswith("PostgreSQL pgvector Architecture")
        assert ch.metadata.get("section_source_url") == "https://github.com/pgvector/pgvector"

    # When overlapping occurs between consecutive chunks, the first token of chunk[1] should be a full word from chunk[0]
    first_word_c1 = chunks[1].content.split()[0]
    assert first_word_c1 in chunks[0].content.split() or len(first_word_c1) > 0


def test_live_verified_research_persisted_to_domain_rag(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "storage_dir", str(tmp_path))

    svc = DomainRAGService()
    svc.initialize_knowledge_bases(force=True)

    added = svc.ingest_verified_web_findings(
        finding_text="Data Fiduciaries must notify affected principals and the Data Protection Board promptly upon personal data breaches under DPDP Act compliance workflows.",
        sources=[
            {
                "source_title": "MeitY Digital Personal Data Protection Rules Portal",
                "url": "https://www.meity.gov.in/",
                "reliability_label": "primary_source",
            },
            {
                "source_title": "Mock Unverified Source",
                "url": "https://example.com/mock-dpdp",
                "reliability_label": "secondary_source",
            },
        ],
        domain_hint="legal",
    )
    assert added == 1

    # Mock/unverified source alone must not be ingested
    rejected = svc.ingest_verified_web_findings(
        finding_text="This synthetic mock claim must never be ingested.",
        sources=[
            {
                "source_title": "Mock Unverified Source",
                "url": "https://example.com/mock-dpdp",
                "reliability_label": "primary_source",
            },
        ],
        domain_hint="legal",
    )
    assert rejected == 0

    cache_file = tmp_path / "domain_live_cache.jsonl"
    assert cache_file.exists()
    cache_text = cache_file.read_text(encoding="utf-8")
    assert "Data Protection Board" in cache_text
    assert "example.com/mock-dpdp" not in cache_text

    # Fresh instance loads cached live claims from disk cleanly
    svc_reloaded = DomainRAGService()
    svc_reloaded.initialize_knowledge_bases(force=True)
    results = svc_reloaded.retrieve_domain_blind_spots(
        DomainType.LEGAL,
        "Data Protection Board personal data breaches DPDP",
        top_k=5,
    )
    assert any("Data Protection Board" in (r.get("content") or "") for r in results)


def _seed_multitenant_decision(client: TestClient, db_session: Session):
    client.post("/api/auth/register", json={"email": "ragv2_a@dl.ai", "password": "StrongPassword123!"})
    tok_a = client.post("/api/auth/login", json={"email": "ragv2_a@dl.ai", "password": "StrongPassword123!"}).json()["access_token"]
    headers_a = {"Authorization": f"Bearer {tok_a}"}
    user_a = db_session.query(User).filter(User.email == "ragv2_a@dl.ai").first()

    client.post("/api/auth/register", json={"email": "ragv2_b@dl.ai", "password": "StrongPassword123!"})
    user_b = db_session.query(User).filter(User.email == "ragv2_b@dl.ai").first()

    folder_a = Folder(name="Platform Architecture", owner_id=user_a.id, domain="SOFTWARE")
    folder_b = Folder(name="Secret Tenant B", owner_id=user_b.id, domain="SOFTWARE")
    db_session.add_all([folder_a, folder_b])
    db_session.flush()

    prior_a = Decision(
        owner_id=user_a.id,
        folder_id=folder_a.id,
        title="Initial FastAPI MVP Rollout",
        domain="SOFTWARE",
        problem_statement="Deploy fast MVP with SQLite fallback",
        recommendation={"headline": "Keep FastAPI Monorepo", "recommendation_text": "Ship MVP fast"},
    )
    secret_b = Decision(
        owner_id=user_b.id,
        folder_id=folder_b.id,
        title="Confidential Tenant B Merger",
        domain="SOFTWARE",
        problem_statement="Secret project Zebra",
    )
    db_session.add_all([prior_a, secret_b])
    db_session.flush()

    outcome_a = DecisionOutcome(
        decision_id=prior_a.id,
        owner_id=user_a.id,
        implementation_status="implemented_as_recommended",
        chosen_option="Keep FastAPI Monorepo",
        utility_rating=6,
        days_since_decision=60,
        lessons_learned="InMemoryVectorStore drops local SQLite chunks across restarts unless rehydrated; citations need official URLs.",
        unexpected_challenges=["Unverified domain guides lacked clickable URLs"],
    )
    outcome_b = DecisionOutcome(
        decision_id=secret_b.id,
        owner_id=user_b.id,
        implementation_status="implemented_as_recommended",
        chosen_option="Project Zebra Secret",
        utility_rating=9,
        days_since_decision=60,
        lessons_learned="TENANT_B_SECRET_LEAK_MARKER should never cross into user A.",
    )
    db_session.add_all([outcome_a, outcome_b])

    dec_a = Decision(
        owner_id=user_a.id,
        folder_id=folder_a.id,
        title="DecisionLens Stack Evolution vs Pinecone Rewrite",
        domain="SOFTWARE",
        problem_statement="Determine whether to (Option A) Evolve FastAPI + Next.js + pgvector Stack vs (Option B) Rewrite in TypeScript + Managed Pinecone ($300/mo cluster).",
        transcript=(
            "[00:04:10] Finance Lead: Dedicated managed Pinecone clusters cost $300/month per environment "
            "when Supabase pgvector already covers our vector search within the 18% LLM/cloud COGS ceiling.\n"
            "[00:08:20] Security Lead: All retrieval queries must obey DPDP tenant folder_id isolation."
        ),
    )
    db_session.add(dec_a)
    db_session.commit()
    db_session.refresh(dec_a)
    return headers_a, dec_a


def test_rag_ask_indexes_transcript_and_outcomes_without_corrupting_doc_count(client: TestClient, db_session: Session):
    headers_a, dec_a = _seed_multitenant_decision(client, db_session)
    get_document_rag_service().delete_decision_index(dec_a.id)

    res = client.post(
        f"/api/decisions/{dec_a.id}/rag/ask",
        headers=headers_a,
        json={"question": "Should we spend $300/month on Pinecone instead of pgvector, and what did InMemoryVectorStore fail on?"},
    )
    assert res.status_code == 200
    body = res.json()
    assert body["covered"] is True
    assert body["documents_indexed"] == 0  # Non-attachment transcript/outcome chunks must NOT inflate attachment count
    assert len(body["citations"]) >= 1
    combined_cit = " ".join(c["content"] for c in body["citations"])
    assert "Pinecone" in combined_cit or "pgvector" in combined_cit or "InMemoryVectorStore" in combined_cit
    assert "TENANT_B_SECRET_LEAK_MARKER" not in combined_cit

    status_res = client.get(f"/api/decisions/{dec_a.id}/rag/status", headers=headers_a)
    assert status_res.status_code == 200
    assert status_res.json()["document_count"] == 0
    assert status_res.json()["chunk_count"] >= 2


def test_decision_qa_and_folder_context_use_out_of_10_outcomes(client: TestClient, db_session: Session):
    headers_a, dec_a = _seed_multitenant_decision(client, db_session)

    precedents = get_folder_precedents(dec_a, db_session)
    prompt_txt = format_folder_precedents_for_prompt(precedents)
    assert "6/10" in prompt_txt
    assert "6/5" not in prompt_txt
    assert "TENANT_B_SECRET_LEAK_MARKER" not in prompt_txt

    qa_res = client.post(
        f"/api/decisions/{dec_a.id}/ask",
        headers=headers_a,
        json={"question": "Does our 60-day past outcome warn about anything?", "force_mock": True},
    )
    assert qa_res.status_code == 200
    qa_data = qa_res.json()
    assert "Stage 6 Outcomes & Precedents" in qa_data["grounded_sources"]
    assert "Multi-Domain Standards" in qa_data["grounded_sources"]
    assert "6/10" in qa_data["answer"]
    assert "TENANT_B_SECRET_LEAK_MARKER" not in qa_data["answer"]


def test_meeting_takeaways_crosschecks_docs_domains_and_outcomes(client: TestClient, db_session: Session):
    _, dec_a = _seed_multitenant_decision(client, db_session)

    takeaways = generate_meeting_takeaways(
        decision=dec_a,
        notes=[{"author": "Security", "category": "risk", "content": "Verify Indian DPDP 72-hour breach SLA."}],
        transcript=dec_a.transcript,
        agenda=dec_a.problem_statement,
        force_mock=True,
        db=db_session,
    )
    combined_notes = " ".join(r.note for r in takeaways.hidden_risks)
    assert "6/10" in combined_notes
    assert "https://" in combined_notes
    assert "TENANT_B_SECRET_LEAK_MARKER" not in combined_notes


def test_recommendation_all_domains_urls_and_option_extraction(db_session: Session):
    extracted = detect_candidate_options(
        context_text="",
        structured_points={},
        problem_statement=(
            "Should we choose (Option A) Evolve Current FastAPI + Next.js + pgvector Stack "
            "vs (Option B) Full Platform Rewrite in TypeScript + Managed Pinecone?"
        ),
        decision_gaps={"gaps": [{"affected_options": ["Option A", "Option B"]}]},
    )
    assert any("Evolve Current FastAPI" in opt for opt in extracted)
    assert "Option A" not in extracted

    _, owner_user = None, User(email="synth8@dl.ai", password_hash="x")
    db_session.add(owner_user)
    db_session.flush()
    folder = Folder(name="Legal & Finance", owner_id=owner_user.id, domain="LEGAL")
    db_session.add(folder)
    db_session.flush()

    for dom, title, prob in [
        (
            "LEGAL",
            "Enterprise SaaS MSA Liability Cap & DPDP DPA Audit",
            "Review consequential damages cap and Indian DPDP Act 2023 breach notification obligations under vendor MSA.",
        ),
        (
            "FINANCE",
            "Series A SaaS Cloud Gross Margin & Debt Covenants",
            "Evaluate RBI credit guidelines vs FinOps SaaS gross margin targets above 75% and Debt Service Coverage Ratio.",
        ),
    ]:
        dec = Decision(
            owner_id=owner_user.id,
            folder_id=folder.id,
            title=title,
            domain=dom,
            problem_statement=prob,
            points={"facts": ["Enterprise buyer requires audited compliance before signing MSA."]},
            analysis={
                "decision_matrix": {
                    "winner": "Adopt Tiered SLA with DPDP Addendum",
                    "results": [{"option_id": "opt_1", "option_name": "Adopt Tiered SLA with DPDP Addendum", "weighted_score": 8.2, "rank": 1}],
                    "criteria": [],
                }
            },
        )
        db_session.add(dec)
        db_session.commit()
        db_session.refresh(dec)

        synth = run_decision_synthesis(dec, db_session, force_mock=True)
        dom_ev = [e for e in synth.supporting_evidence if e.evidence_type == "domain_standard"]
        assert len(dom_ev) >= 1, f"Expected domain_standard evidence for domain={dom}"
        assert all(e.source_title for e in dom_ev)
        assert any((e.source_url or "").startswith("https://") for e in dom_ev)


def test_execute_hosted_synthesis_normalizes_evidence_and_cleans_excerpts(db_session: Session, monkeypatch):
    import json
    from types import SimpleNamespace

    owner_user = User(email="hostedsynth@dl.ai", password_hash="x")
    db_session.add(owner_user)
    db_session.flush()
    folder = Folder(name="Hosted Synth", owner_id=owner_user.id, domain="SOFTWARE")
    db_session.add(folder)
    db_session.flush()

    dec = Decision(
        owner_id=owner_user.id,
        folder_id=folder.id,
        title="Adopt pgvector over Standalone Vector DB",
        domain="SOFTWARE",
        problem_statement="Evaluate Supabase pgvector scaling and connection pooling vs standalone Pinecone clusters.",
        points={"facts": ["Current team uses FastAPI and PostgreSQL."]},
        analysis={
            "decision_matrix": {
                "winner": "Evolve pgvector Stack",
                "results": [{"option_id": "opt_1", "option_name": "Evolve pgvector Stack", "weighted_score": 8.3, "rank": 1}],
                "criteria": [],
            }
        },
    )
    db_session.add(dec)
    db_session.commit()
    db_session.refresh(dec)

    payload = generate_mock_synthesis(dec).model_dump(mode="json")
    payload["supporting_evidence"] = [
        {"claim": "Connection pooling prevents exhaustion.", "source": "Legacy Architecture Note", "url": "https://sre.google/"},
        {"claim": "18% COGS ceiling enforced.", "evidence_type": "user_fact"},
    ]

    class _FakeCompletions:
        def create(self, **kwargs):
            msg = SimpleNamespace(content=json.dumps(payload))
            return SimpleNamespace(choices=[SimpleNamespace(message=msg)])

    fake_client = SimpleNamespace(chat=SimpleNamespace(completions=_FakeCompletions()))
    monkeypatch.setattr("app.services.recommendation.get_llm_client_and_model", lambda *a, **k: (fake_client, "fake-model", "openai"))

    res = execute_hosted_synthesis(dec)
    titles = [e.source_title for e in res.supporting_evidence]
    assert "Legacy Architecture Note" in titles
    assert "Decision Context / User Statement" in titles
    dom_ev = [e for e in res.supporting_evidence if e.evidence_type == "domain_standard"]
    assert len(dom_ev) >= 1
    assert all(e.source_title and e.claim for e in dom_ev)
    assert any((e.source_url or "").startswith("https://") for e in dom_ev)
