import json
import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.config import settings
from app.services.rag.chunking import TextChunk, TextChunker
from app.services.rag.router import DomainType, classify_decision_domain, classify_decision_domains
from app.services.rag.vector_store import InMemoryVectorStore, get_vector_store

logger = logging.getLogger("decisionlens.rag.domain")


# Verified canonical external references (with clickable authoritative URLs) per domain
DOMAIN_SOURCE_CATALOG: Dict[DomainType, Dict[str, str]] = {
    DomainType.SOFTWARE: {
        "source_title": "Technical Architecture & Cloud Standards (Google SRE / AWS Pricing / OWASP)",
        "source_url": "https://sre.google/sre-book/table-of-contents/",
    },
    DomainType.LEGAL: {
        "source_title": "Statutory & Open Commercial Standards (IndiaCode / MeitY DPDP / Common Paper)",
        "source_url": "https://www.indiacode.gov.in/",
    },
    DomainType.FINANCE: {
        "source_title": "FinOps Framework & Reserve Bank / Valuation Standards",
        "source_url": "https://www.finops.org/framework/",
    },
    DomainType.BUSINESS: {
        "source_title": "Enterprise Unit Economics & Governance Standards (FinOps / MeitY DPDP)",
        "source_url": "https://www.finops.org/framework/",
    },
    DomainType.PRODUCT: {
        "source_title": "Product Accessibility & Growth Standards (W3C WCAG 2.2)",
        "source_url": "https://www.w3.org/TR/WCAG22/",
    },
    DomainType.OPERATIONS: {
        "source_title": "Google SRE Workbook & DORA Reliability Standards",
        "source_url": "https://sre.google/workbook/table-of-contents/",
    },
    DomainType.REAL_ESTATE: {
        "source_title": "Real Estate (Regulation and Development) Act 2016 (IndiaCode)",
        "source_url": "https://www.indiacode.gov.in/",
    },
    DomainType.CAREER: {
        "source_title": "Open Engineering Career Ladders & Equity Standards",
        "source_url": "https://www.engineeringladders.com/",
    },
}


def _infer_section_reference(domain: DomainType, section_heading: str, content: str) -> Tuple[str, str]:
    """Attach the sharpest matching official citation title & URL for a chunk."""
    default_info = DOMAIN_SOURCE_CATALOG.get(
        domain,
        {"source_title": f"{domain.value.replace('_', ' ').title()} Domain Standard", "source_url": ""},
    )
    combined = f"{section_heading} {content}".lower()

    if domain == DomainType.SOFTWARE:
        if any(k in combined for k in ("nat gateway", "cloudfront", "egress", "aurora", "dynamodb", "lambda", "eks")):
            return "AWS Cloud & VPC Pricing Reference", "https://aws.amazon.com/vpc/pricing/"
        if any(k in combined for k in ("pgbouncer", "postgres", "postgresql", "acid", "connection pool")):
            return "PostgreSQL Official Architecture Docs", "https://www.postgresql.org/docs/"
        if any(k in combined for k in ("soc2", "owasp", "encryption", "tls", "data residency")):
            return "OWASP Application Security Verification Standard (ASVS)", "https://owasp.org/www-project-application-security-verification-standard/"
    elif domain == DomainType.LEGAL:
        if any(k in combined for k in ("dpdp", "data protection", "breach", "consent", "meity")):
            return "Digital Personal Data Protection Act, 2023 (MeitY)", "https://www.meity.gov.in/"
        if any(k in combined for k in ("non-compete", "section 27", "copyright", "indian contract")):
            return "Indian Contract Act 1872 & Copyright Act (IndiaCode)", "https://www.indiacode.gov.in/"
        if any(k in combined for k in ("liability", "indemn", "msa", "consequential", "termination")):
            return "Common Paper Open Commercial Contract Standards (CC BY 4.0)", "https://commonpaper.com/standards/"
    elif domain == DomainType.FINANCE:
        if any(k in combined for k in ("rbi", "npa", "dscr", "lending", "credit")):
            return "Reserve Bank of India (RBI) Prudential Guidelines", "https://www.rbi.org.in/"
        return "FinOps Foundation Framework & Capital Standards (CC BY 4.0)", "https://www.finops.org/framework/"
    elif domain == DomainType.BUSINESS:
        if any(k in combined for k in ("dpdp", "compliance")):
            return "MeitY DPDP Act 2023 & Governance Standards", "https://www.meity.gov.in/"
        return "FinOps & B2B SaaS Unit Economics Standards", "https://www.finops.org/framework/"
    elif domain == DomainType.OPERATIONS:
        if any(k in combined for k in ("dora", "mttr", "deployment frequency", "change failure")):
            return "DORA DevOps Research & Delivery Metrics", "https://dora.dev/"
    elif domain == DomainType.REAL_ESTATE:
        return "RERA Act 2016 & Property Title Standards (IndiaCode)", "https://www.indiacode.gov.in/"

    return default_info["source_title"], default_info["source_url"]


class DomainRAGService:
    """
    Manages multi-domain general awareness across Business, Legal, Software, Finance,
    Product, Operations, Real Estate, and Career — backed by verified source URLs and
    enriched continuously from verified primary-source web research.
    """

    def __init__(self, vector_store: Optional[InMemoryVectorStore] = None):
        self.vector_store = vector_store or get_vector_store()
        self.chunker = TextChunker(chunk_size=460, chunk_overlap=80)
        self._initialized = False
        self._live_cache_loaded = False

    def _live_cache_path(self) -> Path:
        return Path(settings.storage_path) / "domain_live_cache.jsonl"

    def initialize_knowledge_bases(self, force: bool = False) -> None:
        """Loads and indexes all 8 domain markdown playbooks plus verified live cache."""
        if self._initialized and not force:
            return

        base_dir = Path(__file__).resolve().parent.parent.parent / "data" / "domain_knowledge"
        domain_files = {
            DomainType.BUSINESS: base_dir / "business.md",
            DomainType.LEGAL: base_dir / "legal.md",
            DomainType.SOFTWARE: base_dir / "software.md",
            DomainType.REAL_ESTATE: base_dir / "real_estate.md",
            DomainType.FINANCE: base_dir / "finance.md",
            DomainType.PRODUCT: base_dir / "product.md",
            DomainType.OPERATIONS: base_dir / "operations.md",
            DomainType.CAREER: base_dir / "career.md",
        }

        for domain, file_path in domain_files.items():
            collection_name = f"domain_{domain.value}"
            if file_path.exists():
                try:
                    content = file_path.read_text(encoding="utf-8")
                    chunks = self.chunker.split_text(
                        content,
                        document_id=f"std_{domain.value}",
                        base_metadata={"domain": domain.value, "source_file": file_path.name},
                    )
                    for ch in chunks:
                        sec_h = ch.metadata.get("section_heading", "")
                        src_title, src_url = _infer_section_reference(domain, sec_h, ch.content)
                        ch.metadata["source_title"] = src_title
                        ch.metadata["source_url"] = ch.metadata.get("section_source_url") or src_url
                        ch.metadata["evidence_tier"] = "domain_standard"

                    self.vector_store.delete_collection(collection_name)
                    self.vector_store.add_chunks(collection_name, chunks)
                    logger.info(
                        "Indexed %s chunks into domain collection: %s",
                        len(chunks),
                        collection_name,
                    )
                except Exception as e:
                    logger.error("Failed to index domain knowledge for %s: %s", domain.value, e)

        self._load_live_verified_cache()
        self._initialized = True

    def _load_live_verified_cache(self) -> None:
        """Rehydrate previously verified primary-source web findings into domain collections."""
        if self._live_cache_loaded:
            return
        self._live_cache_loaded = True
        cache_path = self._live_cache_path()
        if not cache_path.exists():
            return
        try:
            grouped: Dict[str, List[TextChunk]] = {}
            for idx, line in enumerate(cache_path.read_text(encoding="utf-8").splitlines()):
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                dom = str(item.get("domain") or "business").lower()
                text_body = str(item.get("content") or "").strip()
                url = str(item.get("source_url") or "").strip()
                if not text_body or not url:
                    continue
                cid = item.get("id") or f"live_{dom}_{idx}"
                meta = {
                    "domain": dom,
                    "source_title": item.get("source_title") or "Verified Web Standard",
                    "source_url": url,
                    "fetched_at": item.get("fetched_at") or "",
                    "evidence_tier": "live_verified_standard",
                }
                grouped.setdefault(f"domain_{dom}", []).append(
                    TextChunk(
                        id=cid,
                        content=text_body,
                        metadata=meta,
                        start_char=0,
                        end_char=len(text_body),
                        chunk_index=idx,
                    )
                )
            for col_name, chunk_list in grouped.items():
                self.vector_store.add_chunks(col_name, chunk_list)
        except Exception as exc:
            logger.warning("Could not load live verified domain cache: %s", exc)

    def ingest_verified_web_findings(
        self,
        finding_text: str,
        sources: List[Dict[str, str]],
        domain_hint: Optional[str] = None,
    ) -> int:
        """
        Persist high-reliability primary_source findings from Stage 3 web search into the
        domain knowledge store so general awareness grows with real verified sources.
        """
        if not self._initialized:
            self.initialize_knowledge_bases()
        primary = [
            s
            for s in (sources or [])
            if isinstance(s, dict)
            and s.get("reliability_label") == "primary_source"
            and (s.get("url") or "").startswith("http")
            and "example.com" not in (s.get("url") or "")
        ]
        if not primary or not (finding_text or "").strip():
            return 0

        best_src = primary[0]
        src_url = best_src.get("url", "").strip()
        src_title = (best_src.get("source_title") or "Official Documentation").strip()

        dom_type = DomainType.GENERAL
        if domain_hint:
            try:
                dom_type = DomainType(domain_hint.strip().lower())
            except ValueError:
                dom_type = DomainType.GENERAL
        if dom_type == DomainType.GENERAL:
            dom_type, _ = classify_decision_domain(f"{src_title} {finding_text}")
        if dom_type == DomainType.GENERAL:
            dom_type = DomainType.BUSINESS

        clean_text = finding_text.strip()[:900]
        chunk_id = f"live_{dom_type.value}_{abs(hash((src_url, clean_text[:120]))) % 10**10}"
        meta = {
            "domain": dom_type.value,
            "source_title": src_title,
            "source_url": src_url,
            "evidence_tier": "live_verified_standard",
        }
        chunk = TextChunk(
            id=chunk_id,
            content=clean_text,
            metadata=meta,
            start_char=0,
            end_char=len(clean_text),
            chunk_index=0,
        )
        col_name = f"domain_{dom_type.value}"
        self.vector_store.add_chunks(col_name, [chunk])

        try:
            cache_path = self._live_cache_path()
            cache_path.parent.mkdir(parents=True, exist_ok=True)
            record = {
                "id": chunk_id,
                "domain": dom_type.value,
                "source_title": src_title,
                "source_url": src_url,
                "content": clean_text,
            }
            with cache_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as exc:
            logger.debug("Could not persist live verified domain cache line: %s", exc)
        return 1

    def retrieve_domain_blind_spots(
        self,
        domain: Any,
        query: str,
        top_k: int = 2,
        min_score: float = 0.0,
    ) -> List[Dict[str, Any]]:
        """Retrieve relevant domain standards and checklists for a single domain."""
        if not self._initialized:
            self.initialize_knowledge_bases()

        if isinstance(domain, str):
            clean_dom = domain.lower()
            try:
                dom_enum = DomainType(clean_dom)
            except ValueError:
                dom_enum = DomainType.GENERAL
        elif isinstance(domain, DomainType):
            dom_enum = domain
        else:
            dom_enum = DomainType.GENERAL

        if dom_enum == DomainType.GENERAL:
            return []

        collection_name = f"domain_{dom_enum.value}"
        return self.vector_store.similarity_search(collection_name, query, top_k=top_k, min_score=min_score)

    def retrieve_multi_domain_blind_spots(
        self,
        query: str,
        domains: Optional[List[DomainType]] = None,
        primary_domain: Optional[DomainType] = None,
        top_k_per_domain: int = 2,
        min_score: float = 0.25,
        max_total: int = 5,
    ) -> List[Dict[str, Any]]:
        """
        Retrieve relevant expert guidelines across MULTIPLE cross-cutting domains
        (e.g. Software + Legal + Finance) for holistic general awareness.
        """
        if not self._initialized:
            self.initialize_knowledge_bases()

        ordered_domains: List[DomainType] = []
        if primary_domain and primary_domain != DomainType.GENERAL:
            ordered_domains.append(primary_domain)

        detected = domains if domains is not None else [d for d, _ in classify_decision_domains(query, min_score=1, max_domains=3)]
        for d in detected:
            if d != DomainType.GENERAL and d not in ordered_domains:
                ordered_domains.append(d)

        if not ordered_domains:
            ordered_domains = [DomainType.BUSINESS]

        seen_ids = set()
        merged: List[Dict[str, Any]] = []
        for idx, dom in enumerate(ordered_domains[:3]):
            k = top_k_per_domain if idx == 0 else max(1, top_k_per_domain - 1)
            hits = self.retrieve_domain_blind_spots(dom, query, top_k=k, min_score=min_score)
            for h in hits:
                hid = str(h.get("id"))
                if hid in seen_ids:
                    continue
                seen_ids.add(hid)
                meta = dict(h.get("metadata") or {})
                meta.setdefault("domain", dom.value)
                src_t, src_u = _infer_section_reference(dom, meta.get("section_heading", ""), h.get("content", ""))
                meta.setdefault("source_title", src_t)
                meta.setdefault("source_url", src_u)
                h_copy = {**h, "metadata": meta}
                merged.append(h_copy)

        merged.sort(key=lambda item: float(item.get("score") or 0.0), reverse=True)
        return merged[:max_total]

    def retrieve_blind_spots_for_decision(
        self,
        decision_text: str,
        top_k: int = 2,
    ) -> Tuple[DomainType, List[Dict[str, Any]]]:
        """Classify decision domain and retrieve matching domain blind-spot standards."""
        domain, _ = classify_decision_domain(decision_text)
        if domain == DomainType.GENERAL:
            domain = DomainType.BUSINESS

        results = self.retrieve_domain_blind_spots(domain, decision_text, top_k=top_k)
        return domain, results

    def retrieve_guidelines(
        self,
        query: str,
        top_k: int = 2,
        domain: Optional[DomainType] = None,
    ) -> List[Dict[str, Any]]:
        """Primary interface returning top guidelines (supports single or multi-domain retrieval)."""
        if domain is not None and domain != DomainType.GENERAL:
            return self.retrieve_domain_blind_spots(domain, query, top_k=top_k)
        _, results = self.retrieve_blind_spots_for_decision(query, top_k=top_k)
        return results

    def guidelines_for_decision(
        self,
        decision: Any,
        query_text: str,
        top_k: int = 3,
    ) -> Tuple[Optional[DomainType], List[Dict[str, Any]]]:
        """Pick primary decision domain while blending cross-cutting secondary lenses when present."""
        stored = (getattr(decision, "domain", None) or "").strip().lower()
        domain: Optional[DomainType] = None
        if stored:
            alias_map = {
                "tech": DomainType.SOFTWARE,
                "engineering": DomainType.SOFTWARE,
                "it": DomainType.SOFTWARE,
                "education": DomainType.CAREER,
            }
            if stored in alias_map:
                domain = alias_map[stored]
            else:
                try:
                    domain = DomainType(stored)
                except ValueError:
                    domain = None

        if domain is None or domain == DomainType.GENERAL:
            detected_multi = classify_decision_domains(query_text, min_score=1, max_domains=3)
            if detected_multi:
                primary = detected_multi[0][0]
                hits = self.retrieve_multi_domain_blind_spots(
                    query=query_text,
                    domains=[d for d, _ in detected_multi],
                    primary_domain=primary,
                    top_k_per_domain=max(2, top_k),
                    min_score=0.18,
                    max_total=max(top_k, 4),
                )
                if not hits:
                    hits = self.retrieve_domain_blind_spots(primary, query_text, top_k=top_k, min_score=0.0)
                return primary, hits
            domain, results = self.retrieve_blind_spots_for_decision(query_text, top_k=top_k)
            return domain, results

        # Primary domain is set, ALSO check if decision touches cross-cutting legal/finance/software rules
        cross_domains = [d for d, _ in classify_decision_domains(query_text, min_score=2, max_domains=3) if d != domain]
        if cross_domains:
            hits = self.retrieve_multi_domain_blind_spots(
                query=query_text,
                domains=[domain] + cross_domains,
                primary_domain=domain,
                top_k_per_domain=max(2, top_k - 1),
                min_score=0.18,
                max_total=max(top_k, 4),
            )
            has_primary = any((h.get("metadata") or {}).get("domain") == domain.value for h in hits)
            if not has_primary:
                primary_hits = self.retrieve_domain_blind_spots(domain, query_text, top_k=max(1, top_k - 1), min_score=0.0)
                hits = (primary_hits + hits)[: max(top_k, 4)]
            if hits:
                return domain, hits

        return domain, self.retrieve_domain_blind_spots(domain, query_text, top_k=top_k, min_score=0.0)


_default_domain_rag_service: Optional[DomainRAGService] = None


def get_domain_rag_service() -> DomainRAGService:
    global _default_domain_rag_service
    if _default_domain_rag_service is None:
        _default_domain_rag_service = DomainRAGService()
        _default_domain_rag_service.initialize_knowledge_bases()
    return _default_domain_rag_service
