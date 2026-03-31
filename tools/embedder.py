"""Semantic search — sentence-transformer embeddings + cosine similarity.

Storage:
  .xindex/ppt_vectors.npy       — float32 matrix [N, 384]
  .xindex/ppt_vector_meta.json  — ordered list of doc_id (row index → doc_id)
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

import numpy as np

from .extractor import SlideDoc

# Model constants
MODEL_NAME = "paraphrase-multilingual-MiniLM-L12-v2"
EMBEDDING_DIM = 384

# ── Embedding text preparation ────────────────────────────────────────────────


def _doc_to_embedding_text(doc: SlideDoc) -> str:
    """Build the text that gets embedded for a slide."""
    parts: list[str] = []
    if doc.title:
        parts.append(doc.title + ".")
    if doc.body:
        parts.append(doc.body)
    if doc.notes:
        parts.append(doc.notes)
    if doc.visual_summary:
        parts.append(doc.visual_summary)
    return " ".join(parts)


# ── Build vectors ─────────────────────────────────────────────────────────────

_model_cache = None


def _get_model():
    global _model_cache
    if _model_cache is None:
        from sentence_transformers import SentenceTransformer

        _model_cache = SentenceTransformer(MODEL_NAME)
    return _model_cache


def build_vectors(
    docs: list[SlideDoc],
    vectors_file: Path,
    meta_file: Path,
    batch_size: int = 64,
    show_progress: bool = True,
) -> int:
    """Encode all docs and save vectors + metadata.

    Returns number of vectors created.
    """
    if not docs:
        return 0

    model = _get_model()
    texts = [_doc_to_embedding_text(d) for d in docs]
    doc_ids = [d.doc_id for d in docs]

    embeddings = model.encode(
        texts,
        batch_size=batch_size,
        show_progress_bar=show_progress,
        normalize_embeddings=True,
    )

    vectors_file.parent.mkdir(parents=True, exist_ok=True)
    np.save(str(vectors_file), embeddings.astype(np.float32))

    meta_file.write_text(
        json.dumps(doc_ids, ensure_ascii=False),
        encoding="utf-8",
    )

    return len(docs)


def update_vectors(
    new_docs: list[SlideDoc],
    removed_doc_ids: set[str],
    vectors_file: Path,
    meta_file: Path,
    batch_size: int = 64,
    show_progress: bool = True,
) -> int:
    """Incremental update: remove old vectors, append new ones.

    Returns total vector count after update.
    """
    # Load existing
    old_vectors: Optional[np.ndarray] = None
    old_ids: list[str] = []

    if vectors_file.exists() and meta_file.exists():
        old_vectors = np.load(str(vectors_file))
        old_ids = json.loads(meta_file.read_text(encoding="utf-8"))

    # Filter out removed
    if old_vectors is not None and old_ids:
        keep_mask = [i for i, doc_id in enumerate(old_ids) if doc_id not in removed_doc_ids]
        if keep_mask:
            kept_vectors = old_vectors[keep_mask]
            kept_ids = [old_ids[i] for i in keep_mask]
        else:
            kept_vectors = np.empty((0, EMBEDDING_DIM), dtype=np.float32)
            kept_ids = []
    else:
        kept_vectors = np.empty((0, EMBEDDING_DIM), dtype=np.float32)
        kept_ids = []

    # Encode new docs
    if new_docs:
        model = _get_model()
        texts = [_doc_to_embedding_text(d) for d in new_docs]
        new_vectors = model.encode(
            texts,
            batch_size=batch_size,
            show_progress_bar=show_progress,
            normalize_embeddings=True,
        ).astype(np.float32)
        new_ids = [d.doc_id for d in new_docs]

        final_vectors = np.vstack([kept_vectors, new_vectors]) if len(kept_vectors) > 0 else new_vectors
        final_ids = kept_ids + new_ids
    else:
        final_vectors = kept_vectors
        final_ids = kept_ids

    vectors_file.parent.mkdir(parents=True, exist_ok=True)
    np.save(str(vectors_file), final_vectors)
    meta_file.write_text(
        json.dumps(final_ids, ensure_ascii=False),
        encoding="utf-8",
    )

    return len(final_ids)


# ── Semantic search ───────────────────────────────────────────────────────────


def semantic_search(
    query: str,
    vectors_file: Path,
    meta_file: Path,
    top_k: int = 8,
) -> list[tuple[float, str]]:
    """Search by semantic similarity.

    Returns list of (score, doc_id) sorted descending.
    """
    if not vectors_file.exists() or not meta_file.exists():
        return []

    vectors = np.load(str(vectors_file))
    doc_ids = json.loads(meta_file.read_text(encoding="utf-8"))

    if len(vectors) == 0:
        return []

    model = _get_model()
    query_vec = model.encode(
        [query], normalize_embeddings=True
    ).astype(np.float32)[0]  # shape: (384,)

    # Cosine similarity (vectors already normalized)
    scores = vectors @ query_vec  # shape: (N,)

    # Top-K
    if len(scores) <= top_k:
        top_indices = np.argsort(-scores)
    else:
        top_indices = np.argpartition(-scores, top_k)[:top_k]
        top_indices = top_indices[np.argsort(-scores[top_indices])]

    results: list[tuple[float, str]] = [
        (float(scores[i]), doc_ids[i]) for i in top_indices
    ]
    return results
