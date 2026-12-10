import re
from dataclasses import dataclass
from typing import Dict, List, Optional, Tuple


@dataclass
class TextChunk:
    id: str
    content: str
    metadata: dict
    start_char: int
    end_char: int
    chunk_index: int


_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")
_SOURCE_URL_LINE_RE = re.compile(
    r"^(?:Reference\s+Standards?|Sources?|Source[- ]?URLs?)\s*:\s*(.+)$",
    re.IGNORECASE,
)


def _snap_word_overlap(text: str, overlap_len: int) -> str:
    """Take up to overlap_len trailing characters without slicing inside a word."""
    if not text or overlap_len <= 0:
        return ""
    if len(text) <= overlap_len:
        return text.strip()
    start = len(text) - overlap_len
    # Move forward to the next whitespace boundary so we never cut a word in half
    while start < len(text) and not text[start].isspace():
        start += 1
    snapped = text[start:].strip()
    if snapped:
        return snapped
    # Fallback: step backward to previous whitespace if trailing token is huge
    prev = text.rfind(" ", 0, len(text) - overlap_len)
    return text[prev + 1 :].strip() if prev != -1 else text[-overlap_len:].strip()


def _split_sentences_clean(text: str) -> List[str]:
    """Split text on sentence boundaries cleanly while preserving bullet lines."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    units: List[str] = []
    for ln in lines:
        if len(ln) <= 320 or ln.startswith(("-", "*", "•")) or re.match(r"^\d+[\.\)]\s", ln):
            parts = re.split(r"(?<=[.!?])\s+(?=[A-Z0-9\[(])", ln)
        else:
            parts = re.split(r"(?<=[.!?])\s+", ln)
        for p in parts:
            s = p.strip()
            if s:
                units.append(s)
    return units


class TextChunker:
    """
    Structure-aware text chunker with word-boundary overlap, Markdown heading tracking,
    and sentence preservation so chunks never start or end mid-token.
    """

    def __init__(
        self,
        chunk_size: int = 500,
        chunk_overlap: int = 100,
        min_chunk_size: int = 80,
    ):
        self.chunk_size = chunk_size
        self.chunk_overlap = chunk_overlap
        self.min_chunk_size = min_chunk_size

    def split_text(
        self,
        text: str,
        document_id: str = "doc",
        base_metadata: Optional[dict] = None,
    ) -> List[TextChunk]:
        if not text or not text.strip():
            return []

        clean_text = text.strip()
        base_meta: Dict = dict(base_metadata or {})
        paragraphs = re.split(r"\n\s*\n", clean_text)

        chunks: List[TextChunk] = []
        current_buffer = ""
        current_start = 0
        chunk_idx = 0
        active_h1 = ""
        active_h2 = ""
        active_section_meta: Dict[str, str] = {}
        active_buffer_heading = ""
        active_buffer_meta: Dict[str, str] = {}

        def _flush(buf: str, start_pos: int, heading: str, sec_meta: Dict[str, str]) -> int:
            nonlocal chunk_idx
            body = buf.strip()
            if not body:
                return start_pos
            end_pos = start_pos + len(body)
            chunk_meta = {**base_meta, **sec_meta, "chunk_index": chunk_idx}
            if heading:
                chunk_meta["section_heading"] = heading
                # Prepend section context when chunk content lacks the heading itself
                if heading not in body and not body.startswith("#"):
                    content = f"[{heading}] {body}"
                else:
                    content = body
            else:
                content = body

            chunks.append(
                TextChunk(
                    id=f"{document_id}_chunk_{chunk_idx}",
                    content=content,
                    metadata=chunk_meta,
                    start_char=start_pos,
                    end_char=end_pos,
                    chunk_index=chunk_idx,
                )
            )
            chunk_idx += 1
            return end_pos

        for para in paragraphs:
            para = para.strip()
            if not para:
                continue

            # Track headings & inline section source hints if paragraph starts with headings
            para_lines = para.splitlines()
            first_match = _HEADING_RE.match(para_lines[0].strip()) if para_lines else None
            if first_match:
                level = len(first_match.group(1))
                htitle = first_match.group(2).strip()
                if level == 1:
                    active_h1 = htitle
                    active_h2 = ""
                    active_section_meta = {}
                else:
                    active_h2 = htitle
                    active_section_meta = {}
                # Flush accumulated buffer at major section boundaries if big enough
                if current_buffer.strip() and len(current_buffer.strip()) >= self.min_chunk_size:
                    _flush(current_buffer, current_start, active_buffer_heading, active_buffer_meta)
                    current_buffer = ""

            # Check for source URL metadata on heading links or explicit Source/Reference lines
            url_match = re.search(r"https?://[^\s\)\]>]+", para)
            if url_match and (first_match or _SOURCE_URL_LINE_RE.match(para) or "Source" in para[:40]):
                active_section_meta = {**active_section_meta, "section_source_url": url_match.group(0).rstrip(".,;")}

            current_heading = " > ".join([h for h in (active_h1, active_h2) if h]) if (active_h1 or active_h2) else ""
            if not current_buffer:
                active_buffer_heading = current_heading
                active_buffer_meta = dict(active_section_meta)

            units: List[str] = _split_sentences_clean(para) if len(para) > self.chunk_size else [para]
            sep = " " if len(para) > self.chunk_size else "\n\n"

            for unit in units:
                unit = unit.strip()
                if not unit:
                    continue
                if len(unit) > self.chunk_size:
                    # Hard-split extraordinarily long unbroken tokens cleanly on spaces if needed
                    words = unit.split()
                    sub = ""
                    for w in words:
                        if sub and len(sub) + len(w) + 1 > self.chunk_size:
                            end_pos = _flush(sub, current_start, active_buffer_heading, active_buffer_meta)
                            overlap = _snap_word_overlap(sub, self.chunk_overlap)
                            sub = f"{overlap} {w}".strip() if overlap else w
                            current_start = max(0, end_pos - len(overlap))
                        else:
                            sub = f"{sub} {w}".strip() if sub else w
                    unit = sub

                candidate_len = len(current_buffer) + len(sep) + len(unit) if current_buffer else len(unit)
                if current_buffer and candidate_len > self.chunk_size and len(current_buffer) >= self.min_chunk_size:
                    end_pos = _flush(current_buffer, current_start, active_buffer_heading, active_buffer_meta)
                    overlap = _snap_word_overlap(current_buffer, self.chunk_overlap)
                    current_buffer = f"{overlap}{sep}{unit}".strip() if overlap else unit
                    current_start = max(0, end_pos - len(overlap))
                    active_buffer_heading = current_heading
                    active_buffer_meta = dict(active_section_meta)
                else:
                    current_buffer = f"{current_buffer}{sep}{unit}".strip() if current_buffer else unit

        # Flush remaining buffer cleanly
        if current_buffer.strip() and (len(current_buffer.strip()) >= 20 or not chunks):
            _flush(current_buffer, current_start, active_buffer_heading, active_buffer_meta)

        return chunks
