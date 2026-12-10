from enum import Enum
import re
from typing import List, Optional, Tuple


class DomainType(str, Enum):
    BUSINESS = "business"
    LEGAL = "legal"
    SOFTWARE = "software"
    REAL_ESTATE = "real_estate"
    FINANCE = "finance"
    PRODUCT = "product"
    OPERATIONS = "operations"
    CAREER = "career"
    GENERAL = "general"


DOMAIN_KEYWORDS = {
    DomainType.BUSINESS: [
        "business", "revenue", "pricing", "margin", "cac", "ltv", "arr", "mrr",
        "runway", "burn multiple", "churn", "unit economics", "saas", "procurement",
        "b2b", "sales cycle", "enterprise", "vendor", "contract value", "acv",
        "growth", "monetization", "gross margin", "ebitda", "fundraising", "pitch",
        "market growth", "go-to-market", "gtm", "pilot", "customer acquisition"
    ],
    DomainType.LEGAL: [
        "contract", "liability", "clause", "non-compete", "agreement", "nda",
        "terms of service", "tos", "indemnity", "indemnification", "statute",
        "regulation", "intellectual property", "ip", "patent", "copyright",
        "breach", "settlement", "litigation", "cure period", "termination for cause",
        "arbitration", "jurisdiction", "governing law", "dpdp", "gdpr", "soc-2",
        "soc2", "compliance", "data residency", "msa", "dpa", "privacy", "breach sla"
    ],
    DomainType.SOFTWARE: [
        "database", "architecture", "aws", "gcp", "azure", "cloud", "docker",
        "kubernetes", "microservices", "monolith", "latency", "scale", "scalability",
        "nosql", "sql", "postgres", "postgresql", "mongodb", "dynamodb", "redis", "kafka",
        "api", "backend", "frontend", "serverless", "lambda", "framework",
        "refactor", "tech stack", "uptime", "sla", "devops", "ci/cd", "pgbouncer",
        "pooling", "cluster", "sharding", "iops", "throughput", "sre", "pgvector",
        "pinecone", "fastapi", "nextjs", "next.js", "rag", "embeddings", "llm"
    ],
    DomainType.REAL_ESTATE: [
        "land", "property", "real estate", "acre", "acres", "plot", "sqft", "square feet",
        "zoning", "fsi", "far", "encumbrance", "buyout", "tenant", "lease", "landlord", "residential",
        "commercial plot", "joint venture", "jda", "outright purchase", "title deed", "patta",
        "land parcel", "construction", "real-estate", "rera", "circle rate", "setback", "tdr"
    ],
    DomainType.FINANCE: [
        "portfolio", "equity", "venture capital", "debt", "bond", "dividend",
        "hedge fund", "cap table", "valuation", "seed round", "series a", "series b",
        "roi", "irr", "wacc", "dscr", "icr", "credit facility", "loan", "asset allocation",
        "liquidity", "haircut", "treasury", "working capital", "cash conversion cycle",
        "cogs", "cost ceiling", "unit cost", "break-even", "opex", "capex", "finops", "gst", "rbi"
    ],
    DomainType.PRODUCT: [
        "product", "feature", "user retention", "onboarding", "churn", "ui/ux",
        "user journey", "mvp", "persona", "activation rate", "freemium", "conversion rate",
        "rice score", "aha moment", "time-to-value", "ttv", "experimentation", "a/b test",
        "cannibalization", "cohort", "dunning", "user trust", "adoption"
    ],
    DomainType.OPERATIONS: [
        "supply chain", "warehouse", "logistics", "procurement", "inventory",
        "supplier", "manufacturing", "fulfillment", "vendor negotiation", "sla", "freight",
        "eoq", "safety stock", "otif", "bullwhip", "reorder point", "tco", "six sigma",
        "incoterms", "queueing", "concurrent", "incident", "mttr", "runbook"
    ],
    DomainType.CAREER: [
        "career", "job offer", "salary", "promotion", "resume", "resignation",
        "notice period", "hiring", "compensation", "employer", "work-life balance",
        "headcount", "role transition", "interview", "severance", "rsu", "options",
        "burnout", "esop", "vesting"
    ],
}


class DomainRouter:
    """
    Intelligent multi-label domain router that identifies primary and cross-cutting
    subject domains (e.g. Software + Legal + Finance) for a decision context.
    """

    def classify_multi(
        self,
        text: str,
        min_score: int = 1,
        max_domains: int = 3,
    ) -> List[Tuple[DomainType, float]]:
        """
        Return top cross-cutting domains ordered by relevance score, with normalized confidences.
        """
        if not text or not text.strip():
            return []

        cleaned = text.lower()
        scored: List[Tuple[DomainType, int]] = []

        for domain, keywords in DOMAIN_KEYWORDS.items():
            score = 0
            for kw in keywords:
                matches = len(re.findall(r"\b" + re.escape(kw) + r"\b", cleaned))
                if matches:
                    score += matches
            if score >= min_score:
                scored.append((domain, score))

        if not scored:
            return []

        scored.sort(key=lambda item: item[1], reverse=True)
        top_raw = scored[0][1]

        results: List[Tuple[DomainType, float]] = []
        for dom, raw_sc in scored[:max_domains]:
            # Include secondary cross-cutting domains if meaningful relative to primary signal
            if results and raw_sc < max(min_score, top_raw * 0.25):
                continue
            conf = round(min(1.0, raw_sc / 3.0), 2)
            results.append((dom, conf))
        return results

    def classify(self, text: str) -> Tuple[DomainType, float]:
        """Classifies input text into its strongest single domain."""
        ranked = self.classify_multi(text, min_score=1, max_domains=1)
        if not ranked:
            return DomainType.GENERAL, 0.0
        return ranked[0]


_default_router: Optional[DomainRouter] = None


def classify_decision_domain(text: str) -> Tuple[DomainType, float]:
    global _default_router
    if _default_router is None:
        _default_router = DomainRouter()
    return _default_router.classify(text)


def classify_decision_domains(
    text: str,
    min_score: int = 1,
    max_domains: int = 3,
) -> List[Tuple[DomainType, float]]:
    global _default_router
    if _default_router is None:
        _default_router = DomainRouter()
    return _default_router.classify_multi(text, min_score=min_score, max_domains=max_domains)
