#!/usr/bin/env python3
"""XIndex CLI — unified entry point for PPT indexing and search.

Usage:
    python -m tools.cli build <source_dir> [--full|--incremental] [--vision] [--embed]
    python -m tools.cli search "<query>" [--top-k 8] [--mode hybrid|keyword|semantic] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

# ── .env auto-loader (no extra dependencies) ─────────────────────────────────

def _load_dotenv(env_file: Path = Path(".env")) -> None:
    """Load KEY=VALUE pairs from a .env file into os.environ (if not already set)."""
    if not env_file.exists():
        return
    for line in env_file.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value

_load_dotenv()  # Always auto-load at import time

# ── Default paths ─────────────────────────────────────────────────────────────

DEFAULT_INDEX = Path(".xindex/ppt_index.json")
DEFAULT_VECTORS = Path(".xindex/ppt_vectors.npy")
DEFAULT_VECTOR_META = Path(".xindex/ppt_vector_meta.json")

# ── Snippet helper ────────────────────────────────────────────────────────────


def make_snippet(text: str, query_tokens: list[str], max_len: int = 200) -> str:
    clean = " ".join(text.split())
    if len(clean) <= max_len:
        return clean

    first_hit = -1
    lowered = clean.lower()
    for token in query_tokens:
        i = lowered.find(token)
        if i >= 0 and (first_hit < 0 or i < first_hit):
            first_hit = i

    if first_hit < 0:
        return clean[: max_len - 3] + "..."

    half = max_len // 2
    start = max(first_hit - half, 0)
    end = min(start + max_len, len(clean))
    snippet = clean[start:end]
    if start > 0:
        snippet = "..." + snippet
    if end < len(clean):
        snippet = snippet + "..."
    return snippet


# ── Build command ─────────────────────────────────────────────────────────────


def cmd_build(args: argparse.Namespace) -> int:
    from .indexer import build_full, build_incremental, load_index
    from .extractor import SlideDoc, enrich_with_vision

    source_dir = args.source_dir.resolve()
    index_file = args.index

    if args.incremental:
        added, updated, deleted = build_incremental(source_dir, index_file)
        print(f"Incremental update: +{added} added, ~{updated} modified, -{deleted} deleted")
    else:
        pptx_count, slide_count = build_full(source_dir, index_file)
        print(f"Full build: {pptx_count} files, {slide_count} slides")

    # Vision enrichment
    if args.vision:
        data = load_index(index_file)
        if data:
            docs = [SlideDoc.from_dict(d) for d in data.get("docs", [])]
            threshold = max(args.vision_shape_threshold, 0)
            need_vision = [
                d
                for d in docs
                if not d.visual_summary and d.shape_count >= threshold
            ]
            if need_vision:
                # Group by file
                from collections import defaultdict
                by_file: dict[str, list[SlideDoc]] = defaultdict(list)
                for d in need_vision:
                    by_file[d.file_path].append(d)

                total = len(need_vision)
                done = 0
                for rel_path, file_docs in by_file.items():
                    pptx_path = source_dir / rel_path
                    if not pptx_path.exists():
                        continue
                    print(
                        f"  [vision] processing {rel_path} ({len(file_docs)} slides, "
                        f"shape>={threshold}, classifier>={args.vision_classifier_threshold})..."
                    )

                    def _progress(doc):
                        nonlocal done
                        done += 1
                        print(f"    [{done}/{total}] slide {doc.slide_number} done")

                    enrich_with_vision(
                        file_docs,
                        pptx_path,
                        min_shape_count=threshold,
                        classifier_threshold=args.vision_classifier_threshold,
                        max_image_size=args.vision_max_image_size,
                        progress_callback=_progress,
                    )

                # Update index with enriched docs
                doc_map = {d.doc_id: d for d in docs}
                for d in need_vision:
                    doc_map[d.doc_id] = d
                final_docs = list(doc_map.values())

                from .indexer import save_index
                manifest = data.get("manifest", {})
                save_index(index_file, source_dir, manifest, final_docs)
                print(
                    f"Vision enrichment complete: {done}/{total} eligible slides described "
                    f"(shape>={threshold}, classifier>={args.vision_classifier_threshold}, "
                    f"img<={args.vision_max_image_size}px)"
                )
            else:
                print(
                    f"No slides need vision enrichment at shape threshold >= {threshold}"
                )

    # Embedding
    if args.embed:
        data = load_index(index_file)
        if data:
            docs = [SlideDoc.from_dict(d) for d in data.get("docs", [])]
            from .embedder import build_vectors
            count = build_vectors(
                docs, args.vectors, args.vector_meta, show_progress=True
            )
            print(f"Embedded {count} slide vectors → {args.vectors}")

    return 0


# ── Search command ────────────────────────────────────────────────────────────


def cmd_search(args: argparse.Namespace) -> int:
    from .extractor import tokenize, SlideDoc
    from .indexer import keyword_search

    query = args.query
    top_k = args.top_k
    mode = args.mode
    as_json = args.json

    # Keyword search
    kw_results: list[tuple[float, SlideDoc]] = []
    if mode in ("keyword", "hybrid"):
        kw_results = keyword_search(args.index, query, top_k=top_k * 2)

    # Semantic search
    sem_results: list[tuple[float, str]] = []
    if mode in ("semantic", "hybrid"):
        if args.vectors.exists() and args.vector_meta.exists():
            from .embedder import semantic_search
            sem_results = semantic_search(
                query, args.vectors, args.vector_meta, top_k=top_k * 2
            )
        elif mode == "semantic":
            print("No embedding vectors found. Run: build --embed first", file=sys.stderr)
            return 2
        # else: hybrid mode degrades to keyword-only silently

    # Merge results
    if mode == "keyword":
        merged = _format_keyword(kw_results[:top_k])
    elif mode == "semantic":
        # Need to resolve doc_ids to SlideDoc
        from .indexer import load_index
        data = load_index(args.index)
        doc_map = {}
        if data:
            doc_map = {d["doc_id"]: SlideDoc.from_dict(d) for d in data.get("docs", [])}
        merged = _format_semantic(sem_results[:top_k], doc_map)
    else:
        # Hybrid merge
        from .indexer import load_index
        data = load_index(args.index)
        doc_map = {}
        if data:
            doc_map = {d["doc_id"]: SlideDoc.from_dict(d) for d in data.get("docs", [])}
        merged = _hybrid_merge(kw_results, sem_results, doc_map, top_k)

    if not merged:
        print("No matches found")
        return 1

    query_tokens = tokenize(query)

    if as_json:
        output = []
        for score, doc in merged:
            output.append({
                "score": round(score, 4),
                "file_path": doc.file_path,
                "slide_number": doc.slide_number,
                "title": doc.title,
                "snippet": make_snippet(doc.text, query_tokens),
                "doc_id": doc.doc_id,
            })
        print(json.dumps(output, ensure_ascii=False, indent=2))
        return 0

    for idx, (score, doc) in enumerate(merged, start=1):
        snippet = make_snippet(doc.text, query_tokens)
        title_display = f' "{doc.title}"' if doc.title else ""
        print(f"[{idx}] score={score:.4f}")
        print(f"    file : {doc.file_path}")
        print(f"    slide: #{doc.slide_number}{title_display}")
        if doc.visual_summary:
            vs = doc.visual_summary[:120]
            if len(doc.visual_summary) > 120:
                vs += "..."
            print(f"    visual: {vs}")
        print(f"    text : {snippet}")
        print()

    return 0


# ── Merge helpers ─────────────────────────────────────────────────────────────

from .extractor import SlideDoc as _SD


def _format_keyword(results: list[tuple[float, _SD]]) -> list[tuple[float, _SD]]:
    return results


def _format_semantic(
    results: list[tuple[float, str]], doc_map: dict[str, _SD]
) -> list[tuple[float, _SD]]:
    out: list[tuple[float, _SD]] = []
    for score, doc_id in results:
        doc = doc_map.get(doc_id)
        if doc:
            out.append((score, doc))
    return out


def _hybrid_merge(
    kw_results: list[tuple[float, _SD]],
    sem_results: list[tuple[float, str]],
    doc_map: dict[str, _SD],
    top_k: int,
    keyword_weight: float = 0.4,
    semantic_weight: float = 0.6,
) -> list[tuple[float, _SD]]:
    """Merge keyword and semantic scores with normalization."""
    # Normalize keyword scores to [0, 1]
    kw_max = max((s for s, _ in kw_results), default=1.0) or 1.0
    kw_norm: dict[str, float] = {d.doc_id: s / kw_max for s, d in kw_results}

    # Semantic scores are already cosine similarity in [-1, 1], typically [0, 1]
    sem_norm: dict[str, float] = {}
    if sem_results:
        sem_max = max((s for s, _ in sem_results), default=1.0) or 1.0
        sem_norm = {doc_id: s / sem_max for s, doc_id in sem_results}

    # Union of all doc_ids
    all_ids = set(kw_norm.keys()) | set(sem_norm.keys())

    scored: list[tuple[float, _SD]] = []
    for doc_id in all_ids:
        kw_s = kw_norm.get(doc_id, 0.0)
        sem_s = sem_norm.get(doc_id, 0.0)
        final = keyword_weight * kw_s + semantic_weight * sem_s

        # Resolve doc
        doc = doc_map.get(doc_id)
        if doc is None:
            # Try from kw_results
            for _, d in kw_results:
                if d.doc_id == doc_id:
                    doc = d
                    break
        if doc:
            scored.append((final, doc))

    scored.sort(key=lambda x: x[0], reverse=True)
    return scored[:top_k]


# ── Arg parsing ───────────────────────────────────────────────────────────────


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="XIndex — local PPT reference index"
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # build
    p_build = sub.add_parser("build", help="Build or update the index")
    p_build.add_argument("source_dir", type=Path, help="Folder to scan for PPTX files")
    p_build.add_argument(
        "--index", type=Path, default=DEFAULT_INDEX, help="Index file path"
    )
    mode_group = p_build.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--full", action="store_true", default=True, help="Full rebuild (default)"
    )
    mode_group.add_argument(
        "--incremental", action="store_true", help="Incremental update"
    )
    p_build.add_argument(
        "--vision", action="store_true", help="Enrich with Vision LLM descriptions"
    )
    p_build.add_argument(
        "--vision-shape-threshold",
        type=int,
        default=20,
        help="Only run vision for slides with at least this many shapes (default: 20; use 0 for all slides)",
    )
    p_build.add_argument(
        "--vision-max-image-size",
        type=int,
        default=768,
        help="Max pixel dimension for images sent to vision model (default: 768; lower = cheaper tokens)",
    )
    p_build.add_argument(
        "--vision-classifier-threshold",
        type=float,
        default=0.3,
        help="Heuristic complexity score [0.0–1.0] required to pass stage-1 filter "
             "(default: 0.3; set 0.0 to disable and send all shape-count candidates to model)",
    )
    p_build.add_argument(
        "--embed", action="store_true", help="Generate embedding vectors"
    )
    p_build.add_argument(
        "--vectors", type=Path, default=DEFAULT_VECTORS, help="Vectors file path"
    )
    p_build.add_argument(
        "--vector-meta", type=Path, default=DEFAULT_VECTOR_META, help="Vector metadata file"
    )

    # search
    p_search = sub.add_parser("search", help="Search the index")
    p_search.add_argument("query", type=str, help="Search query")
    p_search.add_argument(
        "--index", type=Path, default=DEFAULT_INDEX, help="Index file path"
    )
    p_search.add_argument("--top-k", type=int, default=8, help="Max results")
    p_search.add_argument(
        "--mode",
        choices=["hybrid", "keyword", "semantic"],
        default="hybrid",
        help="Search mode (default: hybrid, falls back to keyword if no vectors)",
    )
    p_search.add_argument("--json", action="store_true", help="JSON output")
    p_search.add_argument(
        "--vectors", type=Path, default=DEFAULT_VECTORS, help="Vectors file path"
    )
    p_search.add_argument(
        "--vector-meta", type=Path, default=DEFAULT_VECTOR_META, help="Vector metadata file"
    )

    return parser.parse_args()


def main() -> int:
    args = parse_args()
    if args.command == "build":
        return cmd_build(args)
    if args.command == "search":
        return cmd_search(args)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
