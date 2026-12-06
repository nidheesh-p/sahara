"""Semantic search engine for Sahara — text extraction and embedding-based retrieval."""

from __future__ import annotations

import hashlib
import logging
import posixpath
import sqlite3
import struct
import zipfile
from contextlib import contextmanager
from dataclasses import dataclass
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote
from xml.etree import ElementTree as ET

from sahara.search.hybrid import (
    build_fts_query,
    confidence_label,
    query_terms,
    reciprocal_rank_fusion,
    term_coverage,
    term_weight,
)

if TYPE_CHECKING:
    from sahara.ocr import OcrBackend
    from sahara.storage.state_db import StateDB

__all__ = [
    "IndexFileResult", "OcrCounters", "SEARCH_MODES", "SearchEngine", "TextExtractor",
]

logger = logging.getLogger(__name__)

CHUNK_SIZE = 1600       # chars ≈ 400 tokens
CHUNK_OVERLAP = 320     # chars ≈ 80 tokens overlap between adjacent chunks
EMBEDDING_MODEL_NAME = "BAAI/bge-small-en-v1.5"
EMBEDDING_DIM = 384     # BAAI/bge-small-en-v1.5 output dimension
SEARCH_MODES = ("hybrid", "vector", "keyword")
HYBRID_FETCH_FACTOR = 3  # hybrid fetches top_k * 3 files from each side before fusing


def load_embedding_model() -> Any:
    """Load the local embedding model, downloading it on first use.

    Raises RuntimeError with an install hint when the optional ``search`` extra
    (which provides fastembed) is not installed.
    """
    try:
        from fastembed import TextEmbedding  # type: ignore[import]
    except ImportError:
        raise RuntimeError(
            "fastembed is required for semantic search. "
            "Install it with: pip install 'sahara-memory[search]'"
        )
    with _quiet_hf_download():
        return TextEmbedding(model_name=EMBEDDING_MODEL_NAME)


@contextmanager
def _quiet_hf_download() -> Any:
    """Silence Hugging Face progress bars and warnings during model download.

    First use otherwise emits overprinting tqdm progress bars and a harmless
    "unauthenticated requests to the HF Hub" warning that clutter first-run
    setup output. Sahara prints its own clean status lines around the download.
    """
    from huggingface_hub.utils import (
        are_progress_bars_disabled,
        disable_progress_bars,
        enable_progress_bars,
    )
    from huggingface_hub.utils import logging as hf_logging

    was_disabled = are_progress_bars_disabled()
    old_verbosity = hf_logging.get_verbosity()
    try:
        disable_progress_bars()
        hf_logging.set_verbosity_error()
        yield
    finally:
        if not was_disabled:
            enable_progress_bars()
        hf_logging.set_verbosity(old_verbosity)


@dataclass(frozen=True)
class IndexFileResult:
    """Result of indexing one file."""

    indexed: bool
    reason: str


@dataclass
class OcrCounters:
    """Per-extractor OCR tallies, read by the indexer for its summary line."""

    ocr_done: int = 0
    ocr_skipped: int = 0  # too large, page cap, backend error, empty result
    ocr_unavailable_files: int = 0  # needed OCR but no backend was available


@contextmanager
def _quiet_pdf_logs() -> Any:
    """Suppress noisy pypdf parser logs while preserving Sahara-level errors."""
    names = ("pypdf", "pypdf._reader", "pypdf._page", "pypdf._cmap")
    loggers = [logging.getLogger(name) for name in names]
    old_levels = [log.level for log in loggers]
    try:
        for log in loggers:
            log.setLevel(logging.CRITICAL)
        yield
    finally:
        for log, level in zip(loggers, old_levels):
            log.setLevel(level)


class _HTMLTextExtractor(HTMLParser):
    """Collects visible text from XHTML, skipping script/style content."""

    _SKIP_TAGS = {"script", "style"}
    _BLOCK_TAGS = frozenset({
        "p", "div", "br", "hr", "section", "article", "aside", "header",
        "footer", "nav", "figure", "figcaption", "blockquote", "pre",
        "h1", "h2", "h3", "h4", "h5", "h6",
        "ul", "ol", "li", "dl", "dt", "dd",
        "table", "tr", "td", "th", "caption",
    })

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in self._SKIP_TAGS:
            self._skip_depth += 1
        if not self._skip_depth and tag in self._BLOCK_TAGS:
            self._parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if tag in self._SKIP_TAGS and self._skip_depth:
            self._skip_depth -= 1
        if not self._skip_depth and tag in self._BLOCK_TAGS:
            self._parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._skip_depth:
            self._parts.append(data)

    def get_text(self) -> str:
        return "".join(self._parts)


def _html_to_text(html: str) -> str:
    """Extract visible text from an XHTML string with whitespace collapsed."""
    parser = _HTMLTextExtractor()
    parser.feed(html)
    return " ".join(parser.get_text().split())


def _localname(tag: str) -> str:
    """Strip any XML namespace from an ElementTree tag (e.g. ``{ns}item``)."""
    return tag.rsplit("}", 1)[-1]


def _decode_xhtml(raw: bytes) -> str:
    """Decode EPUB document bytes, honoring a UTF byte-order mark when present."""
    if raw.startswith(b"\xef\xbb\xbf"):
        return raw.decode("utf-8-sig", errors="replace")
    if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        return raw.decode("utf-16", errors="replace")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.decode("utf-8", errors="replace")


class TextExtractor:
    """Extracts plain text from various file types for indexing."""

    SUPPORTED_EXTENSIONS = {
        ".txt", ".md", ".rst", ".py", ".js", ".ts", ".json",
        ".yaml", ".yml", ".toml", ".csv", ".html", ".xml",
    }
    BINARY_EXTENSIONS = {
        ".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".tif", ".tiff",
        ".bmp", ".ico", ".mp3", ".mp4", ".mov", ".avi", ".mkv", ".zip",
        ".gz", ".tar", ".7z", ".dmg", ".exe", ".bin",
    }

    OCR_IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".webp"}
    OCR_MAX_PDF_PAGES = 50  # pages actually OCR'd per PDF
    OCR_MIN_PAGE_CHARS = 20  # a PDF page with fewer non-whitespace characters is OCR'd
    OCR_MAX_IMAGE_BYTES = 20 * 1024 * 1024

    def __init__(self) -> None:
        self.ocr_enabled = False
        self.ocr_backend: OcrBackend | None = None
        self.ocr_counters = OcrCounters()

    def configure_ocr(self, enabled: bool, backend: OcrBackend | None) -> None:
        """Turn OCR on or off. With *backend* None, OCR stays inactive."""
        self.ocr_enabled = enabled
        self.ocr_backend = backend if enabled else None

    def accepts_ocr_image(self, suffix: str) -> bool:
        """True when an image with *suffix* will be read by OCR.

        Counts the file as ``ocr_unavailable_files`` when OCR is enabled but
        no backend is available.
        """
        if not self.ocr_enabled or suffix not in self.OCR_IMAGE_EXTENSIONS:
            return False
        if self.ocr_backend is None:
            self.ocr_counters.ocr_unavailable_files += 1
            return False
        return True

    def extract(self, file_path: Path) -> str | None:
        suffix = file_path.suffix.lower()
        if suffix == ".pdf":
            return self._extract_pdf(file_path)
        if suffix in self.BINARY_EXTENSIONS and self.accepts_ocr_image(suffix):
            return self._ocr_image_file(file_path)
        if suffix in (".docx", ".doc"):
            return self._extract_docx(file_path)
        if suffix == ".epub":
            return self._extract_epub(file_path)
        if suffix in self.BINARY_EXTENSIONS:
            return None
        if suffix in self.SUPPORTED_EXTENSIONS or self._looks_like_text(file_path):
            try:
                return file_path.read_text(encoding="utf-8", errors="replace")
            except OSError as exc:
                logger.debug("Cannot read %s: %s", file_path, exc)
                return None
        return None

    def _extract_pdf(self, file_path: Path) -> str | None:
        try:
            import pypdf  # type: ignore[import]
            with _quiet_pdf_logs():
                reader = pypdf.PdfReader(str(file_path))
                parts: list[str | None] = [page.extract_text() for page in reader.pages]
            if self.ocr_enabled:
                sparse = [
                    index for index, part in enumerate(parts)
                    if len("".join((part or "").split())) < self.OCR_MIN_PAGE_CHARS
                ]
                if sparse and self.ocr_backend is None:
                    self.ocr_counters.ocr_unavailable_files += 1
                elif sparse:
                    self._ocr_pdf_pages(file_path, reader.pages, parts, sparse)
            text = "\n".join(p for p in parts if p)
            return text or None
        except ImportError:
            logger.debug("pypdf not installed; cannot extract PDF text")
            return None
        except Exception as exc:
            logger.debug("PDF extraction failed for %s: %s", file_path, exc)
            return None

    def _ocr_image_file(self, file_path: Path) -> str | None:
        try:
            if file_path.stat().st_size > self.OCR_MAX_IMAGE_BYTES:
                logger.debug("OCR skipped %s: image too large", file_path.name)
                self.ocr_counters.ocr_skipped += 1
                return None
            data = file_path.read_bytes()
        except OSError as exc:
            logger.debug("Cannot read %s: %s", file_path, exc)
            return None
        return self._finish_ocr(file_path, [self._ocr_bytes(file_path, data)])

    def _ocr_pdf_pages(
        self, file_path: Path, pages: Any, texts: list[str | None], sparse: list[int]
    ) -> None:
        """OCR the embedded images of the *sparse* pages (no page rendering).

        Recognised text is merged into *texts* at each page's own index, so
        page order is preserved. Pages without images are left alone and do
        not count towards ``OCR_MAX_PDF_PAGES``.
        """
        ocr_pages = 0
        recognised = False
        empty_result = False
        for index in sparse:
            try:
                with _quiet_pdf_logs():
                    images = list(pages[index].images)
            except Exception as exc:
                logger.debug("Cannot list images in %s: %s", file_path.name, exc)
                self.ocr_counters.ocr_skipped += 1
                continue
            if not images:
                continue
            if ocr_pages >= self.OCR_MAX_PDF_PAGES:
                logger.debug(
                    "OCR of %s capped at %d pages", file_path.name, self.OCR_MAX_PDF_PAGES
                )
                self.ocr_counters.ocr_skipped += 1
                break
            ocr_pages += 1
            page_text = self._ocr_page_images(file_path, images)
            if page_text is None:
                continue
            if not page_text:
                empty_result = True
                continue
            existing = (texts[index] or "").strip()
            texts[index] = f"{existing}\n{page_text}" if existing else page_text
            recognised = True
        if recognised:
            logger.debug("OCR read %d page(s) of %s", ocr_pages, file_path.name)
            self.ocr_counters.ocr_done += 1
        elif empty_result:
            logger.debug("OCR found no text in %s", file_path.name)
            self.ocr_counters.ocr_skipped += 1

    def _ocr_page_images(self, file_path: Path, images: list[Any]) -> str | None:
        """OCR one page's images; None when no image reached the backend."""
        parts: list[str | None] = []
        for image in images:
            try:
                data = image.data
            except Exception as exc:
                logger.debug("Cannot decode image in %s: %s", file_path.name, exc)
                self.ocr_counters.ocr_skipped += 1
                continue
            if len(data) > self.OCR_MAX_IMAGE_BYTES:
                logger.debug("OCR skipped image in %s: too large", file_path.name)
                self.ocr_counters.ocr_skipped += 1
                continue
            parts.append(self._ocr_bytes(file_path, data))
        if all(p is None for p in parts):
            return None
        return "\n".join(p.strip() for p in parts if p and p.strip())

    def _ocr_bytes(self, file_path: Path, data: bytes) -> str | None:
        """Run the backend on one image; a backend error is counted, not raised."""
        assert self.ocr_backend is not None
        try:
            return self.ocr_backend.recognize(data)
        except Exception as exc:
            logger.debug(
                "OCR backend %s failed on %s: %s",
                self.ocr_backend.name, file_path.name, type(exc).__name__,
            )
            self.ocr_counters.ocr_skipped += 1
            return None

    def _finish_ocr(self, file_path: Path, parts: list[str | None]) -> str | None:
        text = "\n".join(p.strip() for p in parts if p and p.strip())
        if not text:
            if any(p is not None for p in parts) or not parts:
                logger.debug("OCR found no text in %s", file_path.name)
                self.ocr_counters.ocr_skipped += 1
            return None
        logger.debug("OCR read %s (%d characters)", file_path.name, len(text))
        self.ocr_counters.ocr_done += 1
        return text

    def _extract_docx(self, file_path: Path) -> str | None:
        try:
            import docx  # type: ignore[import]
            doc = docx.Document(str(file_path))
            text = "\n".join(p.text for p in doc.paragraphs if p.text)
            return text or None
        except ImportError:
            logger.debug("python-docx not installed; cannot extract DOCX text")
            return None
        except Exception as exc:
            logger.debug("DOCX extraction failed for %s: %s", file_path, exc)
            return None

    def _extract_epub(self, file_path: Path) -> str | None:
        # EPUB is a ZIP of XHTML documents; parsed with the standard library
        # only (no third-party reader) to keep Sahara's dependency tree
        # permissively licensed.
        try:
            with zipfile.ZipFile(file_path) as zf:
                opf_name = self._epub_opf_path(zf)
                if opf_name is None:
                    return None
                parts = []
                for name in self._epub_document_names(zf, opf_name):
                    try:
                        raw = zf.read(name)
                    except KeyError:
                        continue  # manifest references a missing file
                    parts.append(_html_to_text(_decode_xhtml(raw)))
            text = "\n".join(p for p in parts if p)
            return text or None
        except Exception as exc:
            logger.debug("EPUB extraction failed for %s: %s", file_path, exc)
            return None

    @staticmethod
    def _epub_opf_path(zf: zipfile.ZipFile) -> str | None:
        """Locate the OPF package document via ``META-INF/container.xml``."""
        try:
            root = ET.fromstring(zf.read("META-INF/container.xml"))
        except KeyError:
            return None
        for el in root.iter():
            if _localname(el.tag) == "rootfile" and el.get("full-path"):
                return el.get("full-path")
        return None

    @staticmethod
    def _epub_document_names(zf: zipfile.ZipFile, opf_name: str) -> list[str]:
        """ZIP names of XHTML documents in spine (reading) order.

        The OPF manifest maps item ids to hrefs; the spine lists itemrefs in
        reading order. Hrefs resolve relative to the OPF document's directory.
        The navigation document (manifest ``properties="nav"``) is skipped, as
        are non-XHTML items. Manifest documents absent from the spine are
        appended so no content is dropped.
        """
        root = ET.fromstring(zf.read(opf_name))
        base = posixpath.dirname(opf_name)
        xhtml_types = {"application/xhtml+xml", "text/html"}

        manifest: dict[str, str] = {}  # id -> href
        nav_ids: set[str] = set()
        for el in root.iter():
            if _localname(el.tag) != "item":
                continue
            item_id, href = el.get("id"), el.get("href")
            if item_id is None or href is None:
                continue
            if el.get("media-type", "") not in xhtml_types:
                continue
            manifest[item_id] = href
            if "nav" in (el.get("properties", "") or "").split():
                nav_ids.add(item_id)

        ordered_ids: list[str] = []
        seen: set[str] = set()
        for el in root.iter():
            if _localname(el.tag) != "itemref":
                continue
            idref = el.get("idref")
            if idref in manifest and idref not in seen:
                ordered_ids.append(idref)
                seen.add(idref)
        for item_id in manifest:  # append non-spine documents, manifest order
            if item_id not in seen:
                ordered_ids.append(item_id)
                seen.add(item_id)

        names: list[str] = []
        for item_id in ordered_ids:
            if item_id in nav_ids:
                continue
            href = unquote(manifest[item_id].split("#", 1)[0])
            names.append(posixpath.normpath(posixpath.join(base, href)))
        return names

    def _looks_like_text(self, file_path: Path) -> bool:
        try:
            with open(file_path, "rb") as fh:
                chunk = fh.read(512)
            non_text = sum(
                1 for b in chunk if b < 0x09 or (0x0E <= b <= 0x1F) or b == 0x7F
            )
            return len(chunk) == 0 or non_text / len(chunk) < 0.30
        except OSError:
            return False


def _split_chunks(text: str, size: int = CHUNK_SIZE, overlap: int = CHUNK_OVERLAP) -> list[str]:
    """Split text into overlapping character-level chunks."""
    if not text:
        return []
    chunks: list[str] = []
    start = 0
    step = size - overlap
    while start < len(text):
        chunks.append(text[start : start + size])
        if start + size >= len(text):
            break
        start += step
    return chunks


def _sanitize_text(text: str | None) -> str | None:
    """Replace lone UTF-16 surrogates (which the tokenizer rejects) with "?".

    Uses the same ``errors="replace"`` encoding the content hash already uses,
    so valid text is returned unchanged and every existing hash stays equal.
    """
    if not text:
        return text
    return text.encode("utf-8", errors="replace").decode("utf-8")


def _floats_to_bytes(vec: Any) -> bytes:
    """Serialise a float32 numpy/list vector to raw bytes for sqlite-vec."""
    try:
        return vec.astype("float32").tobytes()
    except AttributeError:
        return struct.pack(f"{len(vec)}f", *vec)


class SearchEngine:
    """Semantic search using chunked fastembed embeddings.

    Uses sqlite-vec virtual table (ANN) when available; degrades to in-memory
    cosine scan against the legacy embeddings table otherwise.
    """

    def __init__(self, db: StateDB) -> None:
        self._db = db
        self._extractor = TextExtractor()
        self._model: Any = None

    @property
    def extractor(self) -> TextExtractor:
        """The extractor used for indexing (OCR settings and counters live here)."""
        return self._extractor

    def _get_model(self) -> Any:
        if self._model is None:
            self._model = load_embedding_model()
        return self._model

    def _embed(self, texts: list[str]) -> list[Any]:
        model = self._get_model()
        return list(model.embed(texts))

    # ------------------------------------------------------------------
    # Indexing
    # ------------------------------------------------------------------

    def index_file(
        self,
        file_path: Path,
        storage_prefix: str,
        relative_path: str,
        force: bool = False,
    ) -> bool:
        """Index file_path for semantic search. Returns True if (re-)indexed."""
        return self.index_file_with_result(
            file_path, storage_prefix, relative_path, force=force
        ).indexed

    def index_file_with_result(
        self,
        file_path: Path,
        storage_prefix: str,
        relative_path: str,
        force: bool = False,
        managed_memory: bool = False,
    ) -> IndexFileResult:
        """Index file_path and return whether it was indexed plus a reason."""
        suffix = file_path.suffix.lower()
        if (
            suffix in TextExtractor.BINARY_EXTENSIONS
            and not self._extractor.accepts_ocr_image(suffix)
        ):
            return IndexFileResult(indexed=False, reason="unsupported")

        text = _sanitize_text(self._extractor.extract(file_path))
        if not text or not text.strip():
            return IndexFileResult(indexed=False, reason="no_text")

        if file_path.suffix.lower() == ".md":
            from sahara.memory.format import (
                classify_memory_document,
                searchable_text,
            )

            memory_kind = classify_memory_document(text)
            if memory_kind == "invalid" or (
                managed_memory and memory_kind != "valid"
            ):
                self._db.delete_search_index_for_file(
                    storage_prefix,
                    relative_path,
                )
                return IndexFileResult(indexed=False, reason="invalid_memory")
            if memory_kind == "valid":
                text = searchable_text(text)
        text = text.strip()
        content_hash = hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()

        if not force:
            existing_hash = self._db.get_chunk_content_hash(storage_prefix, relative_path)
            if existing_hash == content_hash:
                return IndexFileResult(indexed=False, reason="unchanged")

        chunks = _split_chunks(text)
        if not chunks:
            return IndexFileResult(indexed=False, reason="no_text")

        # Delete old chunks + vec rows before re-indexing
        old_ids = self._db.delete_chunks_for_file(storage_prefix, relative_path)
        if old_ids and self._db.has_vec_table():
            self._db.delete_vec_chunks(old_ids)

        embeddings = self._embed(chunks)

        use_vec = self._db.has_vec_table()
        for i, (chunk_text, emb) in enumerate(zip(chunks, embeddings)):
            chunk_id = self._db.upsert_chunk(
                storage_prefix=storage_prefix,
                relative_path=relative_path,
                chunk_index=i,
                content_hash=content_hash,
                chunk_text=chunk_text,
            )
            if use_vec:
                self._db.upsert_vec_chunk(chunk_id, _floats_to_bytes(emb))

        # Keep legacy embeddings table in sync (snippet + single-vector fallback)
        import json
        snippet = text[:500]
        embedding_json = json.dumps(embeddings[0].tolist())
        self._db.upsert_embedding(
            s3_prefix=storage_prefix,
            relative_path=relative_path,
            content_hash=content_hash,
            embedding_json=embedding_json,
            snippet=snippet,
        )
        return IndexFileResult(indexed=True, reason="indexed")

    # ------------------------------------------------------------------
    # Search
    # ------------------------------------------------------------------

    def search(
        self,
        query: str,
        top_k: int = 5,
        storage_prefix: str | None = None,
        candidate_paths: set[str] | None = None,
        mode: str = "hybrid",
    ) -> list[dict]:
        """Search for files matching query.

        ``mode`` is "hybrid" (vector plus FTS5 keyword search fused with
        Reciprocal Rank Fusion), "vector" or "keyword". Hybrid behaves as
        vector when the keyword index is unavailable.

        Returns list of dicts: {storage_prefix, relative_path, score, snippet,
        rrf_score, match, confidence, local_state}. ``score`` is the vector
        similarity of the file's best vector hit (0.0 if only keyword search
        found it); ``match`` is "vector", "keyword" or "both"; ``confidence``
        is "high", "medium" or "low" (see ``hybrid.confidence_label``) and
        only labels results, it never filters or reorders them.
        """
        if mode not in SEARCH_MODES:
            raise ValueError(f"unknown search mode {mode!r}; expected one of {SEARCH_MODES}")
        if candidate_paths == set():
            return []

        fetch_k = top_k if mode == "vector" else top_k * HYBRID_FETCH_FACTOR
        vector_hits: list[dict] = []
        keyword_hits: list[dict] = []
        if mode != "keyword":
            query_embs = self._embed([query])
            if not query_embs:
                return []
            vector_hits = self._vector_ranking(
                query_embs[0], fetch_k, storage_prefix, candidate_paths
            )
        if mode != "vector":
            keyword_hits = self._keyword_ranking(
                query, fetch_k, storage_prefix, candidate_paths
            )
        results = self._fuse(vector_hits, keyword_hits, top_k)
        self._label_confidence(query, results, vector_hits, keyword_hits, storage_prefix)
        for result in results:
            residency = self._db.get_storage_residency(
                result["storage_prefix"], result["relative_path"]
            )
            result["local_state"] = (
                residency["local_state"] if residency else "present"
            )
        return results

    def _vector_ranking(
        self,
        query_emb: Any,
        top_k: int,
        storage_prefix: str | None,
        candidate_paths: set[str] | None,
    ) -> list[dict]:
        """Per-file vector hits, best first, via sqlite-vec or the cosine fallback."""
        if self._db.has_vec_table():
            return self._search_vec(query_emb, top_k, storage_prefix, candidate_paths)
        return self._search_cosine(query_emb, top_k, storage_prefix, candidate_paths)

    def _keyword_ranking(
        self,
        query: str,
        top_k: int,
        storage_prefix: str | None,
        candidate_paths: set[str] | None,
    ) -> list[dict]:
        """Per-file FTS5 BM25 hits, best first; [] when keyword search is unavailable."""
        fts_query = build_fts_query(query)
        if not fts_query or not self._db.has_fts_table():
            return []
        rows = self._db.fts_keyword_search(
            fts_query,
            k=top_k * 4,
            storage_prefix=storage_prefix,
            candidate_paths=candidate_paths,
        )
        seen: dict[tuple, dict] = {}
        for row in rows:  # already ordered by bm25, best first
            key = (row["storage_prefix"], row["relative_path"])
            if key not in seen:
                seen[key] = {
                    "storage_prefix": row["storage_prefix"],
                    "relative_path": row["relative_path"],
                    "snippet": row.get("chunk_text", "")[:500],
                    "chunk_id": row.get("id"),
                }
        return list(seen.values())[:top_k]

    @staticmethod
    def _fuse(
        vector_hits: list[dict], keyword_hits: list[dict], top_k: int
    ) -> list[dict]:
        """Merge per-file hits with RRF; keep vector score and snippet when present."""
        def key(hit: dict) -> tuple[str, str]:
            return (hit["storage_prefix"], hit["relative_path"])

        by_vector = {key(h): h for h in vector_hits}
        by_keyword = {key(h): h for h in keyword_hits}
        rankings = [
            ranking
            for ranking in ([key(h) for h in vector_hits], [key(h) for h in keyword_hits])
            if ranking
        ]
        results: list[dict] = []
        for file_key, rrf_score in reciprocal_rank_fusion(rankings)[:top_k]:
            vec_hit = by_vector.get(file_key)
            kw_hit = by_keyword.get(file_key)
            if vec_hit and kw_hit:
                match = "both"
            else:
                match = "vector" if vec_hit else "keyword"
            base = vec_hit or kw_hit or {}
            results.append({
                "storage_prefix": file_key[0],
                "relative_path": file_key[1],
                "score": vec_hit["score"] if vec_hit else 0.0,
                "snippet": base.get("snippet", ""),
                "chunk_id": base.get("chunk_id") or (kw_hit or {}).get("chunk_id"),
                "rrf_score": rrf_score,
                "match": match,
            })
        return results

    def _label_confidence(
        self,
        query: str,
        results: list[dict],
        vector_hits: list[dict],
        keyword_hits: list[dict],
        storage_prefix: str | None,
    ) -> None:
        """Set ``confidence`` ("high", "medium", "low") on every result in place."""
        if not results:
            return

        def key(hit: dict) -> tuple[str, str]:
            return (hit["storage_prefix"], hit["relative_path"])

        vector_keys = {key(h) for h in vector_hits}
        keyword_rank = {key(h): rank for rank, h in enumerate(keyword_hits, start=1)}
        chunk_ids: dict[tuple[str, str], set[int]] = {}
        for hit in (*vector_hits, *keyword_hits):
            if hit.get("chunk_id") is not None:
                chunk_ids.setdefault(key(hit), set()).add(hit["chunk_id"])

        terms = query_terms(query)
        postings = self._term_postings(terms, storage_prefix)
        if postings is None:  # no keyword index: equal weights, judge the snippet
            weights = {term: 1.0 for term in terms}
        else:
            total = self._db.count_chunks(storage_prefix)
            weights = {term: term_weight(len(postings[term]), total) for term in terms}

        for result in results:
            file_key = key(result)
            if postings is None:
                present = set(query_terms(result.get("snippet", "")))
            else:
                ids = chunk_ids.get(file_key)
                present = {
                    term for term in terms
                    if any(
                        (row[0] in ids) if ids else (row[1], row[2]) == file_key
                        for row in postings[term]
                    )
                }
            result["confidence"] = confidence_label(
                result["match"],
                result["score"] if file_key in vector_keys else None,
                keyword_rank.get(file_key),
                term_coverage(weights, present),
            )

    def _term_postings(
        self, terms: list[str], storage_prefix: str | None
    ) -> dict[str, list[tuple]] | None:
        """``(chunk id, storage_prefix, relative_path)`` of every chunk holding each term.

        Returns None when the FTS5 keyword index is unavailable.
        """
        if not self._db.has_fts_table():
            return None
        sql = """
            SELECT c.id, c.storage_prefix, c.relative_path
            FROM chunks_fts
            JOIN chunks c ON c.id = chunks_fts.rowid
            WHERE chunks_fts MATCH ?
        """
        if storage_prefix is not None:
            sql += " AND c.storage_prefix = ?"
        postings: dict[str, list[tuple]] = {}
        try:
            for term in terms:
                params: list[object] = [f'"{term}"']
                if storage_prefix is not None:
                    params.append(storage_prefix)
                rows = self._db.conn.execute(sql, params).fetchall()
                postings[term] = [tuple(row) for row in rows]
        except sqlite3.Error:
            return None
        return postings

    def _search_vec(
        self,
        query_emb: Any,
        top_k: int,
        storage_prefix: str | None,
        candidate_paths: set[str] | None = None,
    ) -> list[dict]:
        query_bytes = _floats_to_bytes(query_emb)
        # Candidate filtering must happen before the final result limit. Fetch the
        # complete scoped chunk set when metadata filters supplied candidate paths.
        k = (
            self._db.count_chunks()
            if candidate_paths is not None
            else top_k * 4
        )
        raw = self._db.vec_knn_search(
            query_bytes,
            k=max(1, k),
            storage_prefix=storage_prefix,
        )
        if candidate_paths is not None:
            raw = [
                row for row in raw
                if row["relative_path"] in candidate_paths
            ]
        if not raw:
            return self._search_cosine(
                query_emb,
                top_k,
                storage_prefix,
                candidate_paths,
            )
        return self._dedup_to_top_k(raw, top_k)

    def _search_cosine(
        self,
        query_emb: Any,
        top_k: int,
        storage_prefix: str | None,
        candidate_paths: set[str] | None = None,
    ) -> list[dict]:
        """Fallback: O(n) cosine scan against legacy embeddings table."""
        import json

        import numpy as np

        query_vec = np.array(query_emb, dtype=np.float32)
        norm = np.linalg.norm(query_vec)
        if norm > 0:
            query_vec = query_vec / norm

        rows = self._db.list_embeddings(s3_prefix=storage_prefix)
        scored: list[dict] = []
        for row in rows:
            if (
                candidate_paths is not None
                and row["relative_path"] not in candidate_paths
            ):
                continue
            try:
                doc_vec = np.array(json.loads(row["embedding_json"]), dtype=np.float32)
                doc_norm = np.linalg.norm(doc_vec)
                if doc_norm > 0:
                    doc_vec = doc_vec / doc_norm
                score = float(np.dot(query_vec, doc_vec))
            except Exception:
                score = 0.0
            scored.append({
                "storage_prefix": row["s3_prefix"],
                "relative_path": row["relative_path"],
                "score": score,
                "snippet": row.get("snippet", ""),
            })
        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:top_k]

    @staticmethod
    def _dedup_to_top_k(rows: list[dict], top_k: int) -> list[dict]:
        """Keep best-scoring chunk per file; return top_k files."""
        seen: dict[tuple, dict] = {}
        for row in rows:
            key = (row["storage_prefix"], row["relative_path"])
            # vec0 reports L2 distance (lower is better). Embeddings are unit
            # vectors, so cosine similarity = 1 - d^2 / 2. This keeps ``score`` on
            # the same cosine scale as the fallback path, which the confidence and
            # not-present thresholds are tuned on. Clamp to [0, 1].
            distance = float(row.get("distance", 0.0))
            score = max(0.0, 1.0 - distance * distance / 2.0)
            if key not in seen or score > seen[key]["score"]:
                seen[key] = {
                    "storage_prefix": row["storage_prefix"],
                    "relative_path": row["relative_path"],
                    "score": score,
                    "snippet": row.get("chunk_text", "")[:500],
                    "chunk_id": row.get("id"),
                }
        results = sorted(seen.values(), key=lambda x: x["score"], reverse=True)
        return results[:top_k]
