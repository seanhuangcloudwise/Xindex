"""Keyword index — build, incremental update, and TF-IDF search.

Index format (ppt_index.json):
{
    "version": 3,
    "created_at": "...",
    "source_dir": "/abs/path",
    "total_pptx_files": N,
    "total_docs": N,
    "manifest": { "rel/path.pptx": mtime_float, ... },
    "doc_freq": { "token": count, ... },
    "docs": [ SlideDoc.to_dict(), ... ]
}
"""

from __future__ import annotations

import json
import math
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from .extractor import SlideDoc, extract_pptx, tokenize

INDEX_VERSION = 4


def _scan_pptx_files(source_dir: Path) -> dict[str, float]:
    """Scan directory → {relative_path: mtime}."""
    manifest: dict[str, float] = {}
    for p in sorted(source_dir.rglob("*.pptx")):
        try:
            manifest[str(p.relative_to(source_dir))] = p.stat().st_mtime
        except (FileNotFoundError, OSError):
            continue
    return manifest


def _compute_doc_freq(docs: list[SlideDoc]) -> dict[str, int]:
    freq: Counter[str] = Counter()
    for d in docs:
        freq.update(d.token_freq.keys())
    return dict(freq)


def load_index(index_file: Path) -> Optional[dict]:
    """Load existing index, return None if missing or incompatible."""
    if not index_file.exists():
        return None
    try:
        data = json.loads(index_file.read_text(encoding="utf-8"))
        if data.get("version", 0) < INDEX_VERSION:
            return None
        return data
    except (json.JSONDecodeError, KeyError):
        return None


def save_index(
    index_file: Path,
    source_dir: Path,
    manifest: dict[str, float],
    docs: list[SlideDoc],
) -> None:
    """Write index JSON to disk."""
    index_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": INDEX_VERSION,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "source_dir": str(source_dir),
        "total_pptx_files": len(manifest),
        "total_docs": len(docs),
        "manifest": manifest,
        "doc_freq": _compute_doc_freq(docs),
        "docs": [d.to_dict() for d in docs],
    }
    index_file.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


# ── Build ─────────────────────────────────────────────────────────────────────


def build_full(source_dir: Path, index_file: Path) -> tuple[int, int]:
    """Full rebuild: scan all PPTX files, extract, write index.

    Returns (pptx_count, slide_count).
    """
    source_dir = source_dir.resolve()
    manifest = _scan_pptx_files(source_dir)
    all_docs: list[SlideDoc] = []

    for rel_path in manifest:
        pptx_path = source_dir / rel_path
        docs = extract_pptx(pptx_path, source_dir)
        all_docs.extend(docs)

    save_index(index_file, source_dir, manifest, all_docs)
    return len(manifest), len(all_docs)


def build_incremental(source_dir: Path, index_file: Path) -> tuple[int, int, int]:
    """Incremental update: only re-extract new/modified files, remove deleted.

    Returns (added_count, updated_count, deleted_count).
    """
    source_dir = source_dir.resolve()
    old_data = load_index(index_file)

    if old_data is None:
        pptx_count, slide_count = build_full(source_dir, index_file)
        return pptx_count, 0, 0

    old_manifest: dict[str, float] = old_data.get("manifest", {})
    old_docs = [SlideDoc.from_dict(d) for d in old_data.get("docs", [])]
    new_manifest = _scan_pptx_files(source_dir)

    # Diff
    added = set(new_manifest) - set(old_manifest)
    deleted = set(old_manifest) - set(new_manifest)
    modified = {
        p
        for p in set(new_manifest) & set(old_manifest)
        if new_manifest[p] != old_manifest[p]
    }
    changed = added | modified

    # Remove docs from deleted or modified files
    remove_files = deleted | modified
    kept_docs = [d for d in old_docs if d.file_path not in remove_files]

    # Extract new/modified
    new_docs: list[SlideDoc] = []
    for rel_path in sorted(changed):
        pptx_path = source_dir / rel_path
        new_docs.extend(extract_pptx(pptx_path, source_dir))

    all_docs = kept_docs + new_docs
    save_index(index_file, source_dir, new_manifest, all_docs)
    return len(added), len(modified), len(deleted)


# ── Search ────────────────────────────────────────────────────────────────────


def idf(token: str, total_docs: int, doc_freq: dict[str, int]) -> float:
    df = doc_freq.get(token, 0)
    return math.log((total_docs + 1) / (df + 1)) + 1.0


def keyword_search(
    index_file: Path,
    query: str,
    top_k: int = 8,
    min_score: float = 0.05,
) -> list[tuple[float, SlideDoc]]:
    """Keyword search using TF-IDF on the index.

    Returns list of (score, SlideDoc) sorted descending by score.
    """
    data = load_index(index_file)
    if data is None:
        return []

    docs = [SlideDoc.from_dict(d) for d in data.get("docs", [])]
    doc_freq_map: dict[str, int] = data.get("doc_freq", {})
    total_docs = max(int(data.get("total_docs", len(docs))), 1)

    query_tokens = tokenize(query)
    if not query_tokens:
        return []

    results: list[tuple[float, SlideDoc]] = []
    for doc in docs:
        score = 0.0
        for token in query_tokens:
            tf = doc.token_freq.get(token, 0)
            if tf <= 0:
                continue
            score += (1.0 + math.log(tf)) * idf(token, total_docs, doc_freq_map)
        if score >= min_score:
            results.append((score, doc))

    results.sort(key=lambda item: item[0], reverse=True)
    return results[:top_k]
