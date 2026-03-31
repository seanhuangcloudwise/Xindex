"""PPTX content extractor — extracts structured text from all slide elements.

Handles: title, body text, tables, speaker notes, SmartArt nodes, chart labels.
Optionally: Vision LLM description of slide images (--vision).
"""

from __future__ import annotations

import base64
import os
import re
import subprocess
import tempfile
import time
import zipfile
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional
from xml.etree import ElementTree

# ── Namespaces ────────────────────────────────────────────────────────────────

_NS = {
    "a": "http://schemas.openxmlformats.org/drawingml/2006/main",
    "p": "http://schemas.openxmlformats.org/presentationml/2006/main",
    "r": "http://schemas.openxmlformats.org/officeDocument/2006/relationships",
    "c": "http://schemas.openxmlformats.org/drawingml/2006/chart",
    "dgm": "http://schemas.openxmlformats.org/drawingml/2006/diagram",
}

for prefix, uri in _NS.items():
    ElementTree.register_namespace(prefix, uri)

# ── Tokenizer ─────────────────────────────────────────────────────────────────

WORD_RE = re.compile(r"[A-Za-z0-9_]+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


def tokenize(text: str) -> list[str]:
    lowered = text.lower()
    tokens = WORD_RE.findall(lowered)
    tokens.extend(CJK_RE.findall(lowered))
    return tokens


# ── Data Model ────────────────────────────────────────────────────────────────


@dataclass
class SlideDoc:
    doc_id: str
    file_path: str
    file_mtime: float
    slide_number: int
    shape_count: int = 0
    has_picture: bool = False       # slide contains embedded images (<p:pic>)
    has_graphic_frame: bool = False  # slide contains charts / SmartArt / tables
    title: str = ""
    body: str = ""
    notes: str = ""
    visual_summary: str = ""
    token_freq: dict[str, int] = field(default_factory=dict)

    @property
    def text(self) -> str:
        """Backward-compatible full text (all fields concatenated)."""
        parts = [self.title, self.body, self.notes, self.visual_summary]
        return "\n".join(p for p in parts if p)

    def build_token_freq(self, title_weight: int = 3) -> None:
        """Build token frequency map with title boosting."""
        freq: Counter[str] = Counter()
        freq.update(tokenize(self.body))
        freq.update(tokenize(self.notes))
        freq.update(tokenize(self.visual_summary))
        # Title tokens get extra weight
        title_tokens = tokenize(self.title)
        for _ in range(title_weight):
            freq.update(title_tokens)
        self.token_freq = dict(freq)

    def to_dict(self) -> dict:
        return {
            "doc_id": self.doc_id,
            "file_path": self.file_path,
            "file_mtime": self.file_mtime,
            "slide_number": self.slide_number,
            "shape_count": self.shape_count,
            "has_picture": self.has_picture,
            "has_graphic_frame": self.has_graphic_frame,
            "title": self.title,
            "body": self.body,
            "notes": self.notes,
            "visual_summary": self.visual_summary,
            "token_freq": self.token_freq,
        }

    @classmethod
    def from_dict(cls, d: dict) -> SlideDoc:
        return cls(
            doc_id=d["doc_id"],
            file_path=d["file_path"],
            file_mtime=d["file_mtime"],
            slide_number=d["slide_number"],
            shape_count=d.get("shape_count", 0),
            has_picture=d.get("has_picture", False),
            has_graphic_frame=d.get("has_graphic_frame", False),
            title=d.get("title", ""),
            body=d.get("body", d.get("text", "")),
            notes=d.get("notes", ""),
            visual_summary=d.get("visual_summary", ""),
            token_freq=d.get("token_freq", {}),
        )


# ── XML helpers ───────────────────────────────────────────────────────────────


def _collect_text(root: ElementTree.Element) -> str:
    """Collect all <a:t> text nodes from an XML tree."""
    chunks: list[str] = []
    ns_t = f"{{{_NS['a']}}}t"
    for elem in root.iter():
        if elem.tag == ns_t and elem.text:
            value = elem.text.strip()
            if value:
                chunks.append(value)
    return "\n".join(chunks)


def _safe_parse(xml_bytes: bytes) -> Optional[ElementTree.Element]:
    try:
        return ElementTree.fromstring(xml_bytes)
    except ElementTree.ParseError:
        return None


# ── Slide XML parsing ────────────────────────────────────────────────────────


def _parse_slide_xml(root: ElementTree.Element) -> tuple[str, str, int, bool, bool]:
    """Parse a slide XML → (title, body_text, shape_count, has_picture, has_graphic_frame).

    Title is identified by <p:ph type="title"> or <p:ph type="ctrTitle">.
    Everything else goes into body.
    """
    title_parts: list[str] = []
    body_parts: list[str] = []
    shape_count = 0
    has_picture = False
    has_graphic_frame = False
    ns_sp = f"{{{_NS['p']}}}sp"
    ns_pic = f"{{{_NS['p']}}}pic"
    ns_cxnSp = f"{{{_NS['p']}}}cxnSp"
    ns_ph = f"{{{_NS['p']}}}ph"
    ns_graphicFrame = f"{{{_NS['p']}}}graphicFrame"
    ns_tbl = f"{{{_NS['a']}}}tbl"
    ns_tc = f"{{{_NS['a']}}}tc"
    ns_grpSp = f"{{{_NS['p']}}}grpSp"

    def _process_shapes(parent: ElementTree.Element) -> None:
        nonlocal shape_count, has_picture, has_graphic_frame
        for child in parent:
            # Shape with potential placeholder
            if child.tag == ns_sp:
                shape_count += 1
                is_title = False
                for ph in child.iter(ns_ph):
                    ph_type = ph.get("type", "")
                    if ph_type in ("title", "ctrTitle"):
                        is_title = True
                        break
                text = _collect_text(child)
                if text:
                    if is_title:
                        title_parts.append(text)
                    else:
                        body_parts.append(text)

            elif child.tag in (ns_pic, ns_cxnSp):
                shape_count += 1
                if child.tag == ns_pic:
                    has_picture = True

            # Tables inside graphicFrame
            elif child.tag == ns_graphicFrame:
                shape_count += 1
                has_graphic_frame = True
                for tbl in child.iter(ns_tbl):
                    for tc in tbl.iter(ns_tc):
                        cell_text = _collect_text(tc)
                        if cell_text:
                            body_parts.append(cell_text)

            # Group shapes — recurse
            elif child.tag == ns_grpSp:
                shape_count += 1
                _process_shapes(child)

    # Process the spTree (shape tree)
    sp_tree = root.find(f".//{{{_NS['p']}}}spTree")
    if sp_tree is not None:
        _process_shapes(sp_tree)

    return "\n".join(title_parts), "\n".join(body_parts), shape_count, has_picture, has_graphic_frame


# ── Notes XML parsing ────────────────────────────────────────────────────────


def _parse_notes(zf: zipfile.ZipFile, slide_idx: int) -> str:
    """Extract speaker notes for a given slide number."""
    notes_path = f"ppt/notesSlides/notesSlide{slide_idx}.xml"
    try:
        data = zf.read(notes_path)
    except KeyError:
        return ""
    root = _safe_parse(data)
    if root is None:
        return ""
    return _collect_text(root)


# ── SmartArt parsing ─────────────────────────────────────────────────────────


def _parse_smartart(zf: zipfile.ZipFile) -> dict[str, str]:
    """Extract SmartArt text grouped by diagram data file.

    Returns {diagram_data_filename: text}.
    """
    results: dict[str, str] = {}
    for name in zf.namelist():
        if name.startswith("ppt/diagrams/data") and name.endswith(".xml"):
            root = _safe_parse(zf.read(name))
            if root is None:
                continue
            text = _collect_text(root)
            if text:
                results[name] = text
    return results


# ── Chart parsing ─────────────────────────────────────────────────────────────


def _parse_charts(zf: zipfile.ZipFile) -> dict[str, str]:
    """Extract chart labels/series names grouped by chart file.

    Returns {chart_filename: text}.
    """
    results: dict[str, str] = {}
    for name in zf.namelist():
        if name.startswith("ppt/charts/chart") and name.endswith(".xml"):
            root = _safe_parse(zf.read(name))
            if root is None:
                continue
            text = _collect_text(root)
            if text:
                results[name] = text
    return results


# ── Slide-to-diagram/chart relationship ──────────────────────────────────────


def _build_slide_rel_map(zf: zipfile.ZipFile) -> dict[str, list[str]]:
    """Build mapping: slide XML name → list of related diagram/chart XML paths.

    Parses ppt/slides/_rels/slideN.xml.rels to find relationships.
    """
    rel_map: dict[str, list[str]] = {}
    for name in zf.namelist():
        if name.startswith("ppt/slides/_rels/slide") and name.endswith(".xml.rels"):
            slide_name = name.replace("/_rels/", "/").replace(".rels", "")
            root = _safe_parse(zf.read(name))
            if root is None:
                continue
            targets: list[str] = []
            for rel in root.iter():
                target = rel.get("Target", "")
                if target and (".." in target or "/" in target):
                    # Normalize relative paths like ../diagrams/data1.xml
                    if target.startswith("../"):
                        resolved = "ppt/" + target[3:]
                    else:
                        resolved = target
                    if "diagrams/" in resolved or "charts/" in resolved:
                        targets.append(resolved)
            if targets:
                rel_map[slide_name] = targets
    return rel_map


# ── Main extraction ──────────────────────────────────────────────────────────


def extract_pptx(pptx_path: Path, root_dir: Path) -> list[SlideDoc]:
    """Extract all slides from a PPTX file into SlideDoc objects.

    Args:
        pptx_path: Absolute path to the .pptx file.
        root_dir: Root directory for computing relative paths.

    Returns:
        List of SlideDoc (one per slide with content).
    """
    docs: list[SlideDoc] = []
    try:
        stat = pptx_path.stat()
    except FileNotFoundError:
        return docs

    relative = str(pptx_path.relative_to(root_dir))

    try:
        with zipfile.ZipFile(pptx_path) as zf:
            # Gather supplementary content
            smartart_texts = _parse_smartart(zf)
            chart_texts = _parse_charts(zf)
            rel_map = _build_slide_rel_map(zf)

            # Enumerate slides
            slide_names = sorted(
                n
                for n in zf.namelist()
                if re.match(r"ppt/slides/slide\d+\.xml$", n)
            )

            for idx, slide_name in enumerate(slide_names, start=1):
                data = zf.read(slide_name)
                root = _safe_parse(data)
                if root is None:
                    continue

                title, body, shape_count, has_picture, has_graphic_frame = _parse_slide_xml(root)

                # Append related SmartArt / Chart text to body
                extra_parts: list[str] = []
                for target in rel_map.get(slide_name, []):
                    if target in smartart_texts:
                        extra_parts.append(smartart_texts[target])
                    if target in chart_texts:
                        extra_parts.append(chart_texts[target])
                if extra_parts:
                    body = body + "\n" + "\n".join(extra_parts) if body else "\n".join(extra_parts)

                # Speaker notes
                notes = _parse_notes(zf, idx)

                # Skip empty slides
                if not title and not body and not notes:
                    continue

                doc_id = f"{relative}#slide-{idx}"
                doc = SlideDoc(
                    doc_id=doc_id,
                    file_path=relative,
                    file_mtime=stat.st_mtime,
                    slide_number=idx,
                    shape_count=shape_count,
                    has_picture=has_picture,
                    has_graphic_frame=has_graphic_frame,
                    title=title,
                    body=body,
                    notes=notes,
                )
                doc.build_token_freq()
                docs.append(doc)

    except zipfile.BadZipFile:
        return docs

    return docs


# ── Vision LLM ────────────────────────────────────────────────────────────────

_VISION_PROMPT = (
    "请用2-3句话描述这张PPT幻灯片在表达什么内容和观点，"
    "重点关注图形和视觉元素的含义。如果有文字，也请概括文字主旨。"
    "请同时使用中文和英文作答。"
)

_SOFFICE_CANDIDATES = [
    "/Applications/LibreOffice.app/Contents/MacOS/soffice",
    "soffice",
]

_PDFTOPPM_CANDIDATES = [
    "/opt/homebrew/bin/pdftoppm",
    "pdftoppm",
]


def _find_soffice() -> Optional[str]:
    for candidate in _SOFFICE_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    # Try PATH lookup
    try:
        result = subprocess.run(
            ["which", "soffice"], capture_output=True, text=True, check=False
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except FileNotFoundError:
        pass
    return None


def _find_pdftoppm() -> Optional[str]:
    for candidate in _PDFTOPPM_CANDIDATES:
        if Path(candidate).exists():
            return candidate
    try:
        result = subprocess.run(
            ["which", "pdftoppm"], capture_output=True, text=True, check=False
        )
        if result.returncode == 0:
            return result.stdout.strip()
    except FileNotFoundError:
        pass
    return None


def render_slides_to_png(
    pptx_path: Path,
    output_dir: Path,
    timeout_seconds: int = 60,
) -> list[Path]:
    """Render a PPTX to per-slide PNG images.

    Conversion path: PPTX -> PDF via LibreOffice, then PDF -> PNG via pdftoppm.

    Returns list of PNG paths sorted by slide order.
    """
    soffice = _find_soffice()
    if soffice is None:
        raise RuntimeError(
            "LibreOffice not found. Install it: brew install --cask libreoffice"
        )

    pdftoppm = _find_pdftoppm()
    if pdftoppm is None:
        raise RuntimeError(
            "pdftoppm not found. Install poppler: brew install poppler"
        )

    output_dir.mkdir(parents=True, exist_ok=True)
    pdf_dir = output_dir / "pdf"
    png_dir = output_dir / "png"
    pdf_dir.mkdir(parents=True, exist_ok=True)
    png_dir.mkdir(parents=True, exist_ok=True)

    subprocess.run(
        [
            soffice,
            "--headless",
            "--convert-to",
            "pdf",
            "--outdir",
            str(pdf_dir),
            str(pptx_path),
        ],
        capture_output=True,
        check=True,
        timeout=timeout_seconds,
    )

    pdf_path = pdf_dir / f"{pptx_path.stem}.pdf"
    if not pdf_path.exists():
        pdfs = sorted(pdf_dir.glob("*.pdf"))
        if not pdfs:
            raise RuntimeError(f"PDF render failed for {pptx_path.name}")
        pdf_path = pdfs[0]

    subprocess.run(
        [
            pdftoppm,
            "-png",
            str(pdf_path),
            str(png_dir / "slide"),
        ],
        capture_output=True,
        check=True,
        timeout=timeout_seconds,
    )

    pngs = sorted(png_dir.glob("slide-*.png"))
    return pngs


def _encode_image_base64(image_path: Path, max_size: int = 768) -> str:
    """Read image and return base64 string. Optionally resize to control token cost."""
    try:
        from PIL import Image
        import io

        with Image.open(image_path) as img:
            if max(img.size) > max_size:
                img.thumbnail((max_size, max_size))
            buf = io.BytesIO()
            img.save(buf, format="PNG")
            return base64.b64encode(buf.getvalue()).decode("ascii")
    except ImportError:
        # Pillow not installed — send raw file
        return base64.b64encode(image_path.read_bytes()).decode("ascii")


def describe_slide_image(
    image_path: Path,
    github_token: Optional[str] = None,
    max_image_size: int = 768,
    retry_on_429: bool = True,
) -> str:
    """Call GitHub Models API (gpt-4o) with a slide image → natural language description."""
    try:
        from openai import OpenAI, RateLimitError
    except ImportError:
        raise ImportError("openai package required: pip install openai>=1.0")

    token = github_token or os.environ.get("GITHUB_TOKEN", "")
    if not token:
        raise RuntimeError(
            "GITHUB_TOKEN not set.\n"
            "Add it to .env file at workspace root:\n"
            "  echo 'GITHUB_TOKEN=ghp_yourtoken' >> /Volumes/work/Workspace/XIndex/.env"
        )

    client = OpenAI(
        base_url="https://models.inference.ai.azure.com",
        api_key=token,
    )

    img_b64 = _encode_image_base64(image_path, max_size=max_image_size)

    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": _VISION_PROMPT},
                {
                    "type": "image_url",
                    "image_url": {"url": f"data:image/png;base64,{img_b64}"},
                },
            ],
        }
    ]

    max_attempts = 5
    for attempt in range(max_attempts):
        try:
            response = client.chat.completions.create(
                model="gpt-4o",
                messages=messages,
                max_tokens=300,
            )
            return response.choices[0].message.content.strip()
        except RateLimitError:
            if not retry_on_429 or attempt >= max_attempts - 1:
                raise
            wait = 2 ** attempt * 4  # 4, 8, 16, 32, 64 seconds
            time.sleep(wait)

    return ""



# ── Heuristic complexity classifier ──────────────────────────────────────────


def _heuristic_complexity(doc: "SlideDoc") -> float:
    """Score a slide's visual complexity in [0.0, 1.0] using structural signals.

    Returns higher scores for image-heavy or graphic-heavy slides so that only
    slides with genuinely complex visuals are sent to the expensive Vision model.
    """
    score = 0.0
    if doc.has_picture:
        score += 0.45
    if doc.has_graphic_frame:
        score += 0.35
    if doc.shape_count >= 30:
        score += 0.25
    elif doc.shape_count >= 20:
        score += 0.15
    elif doc.shape_count >= 10:
        score += 0.05
    # Penalise text-only slides
    body_len = len(doc.body or "")
    if body_len > 400 and not doc.has_picture and not doc.has_graphic_frame:
        score -= 0.25
    return max(0.0, min(1.0, score))


def enrich_with_vision(
    docs: list[SlideDoc],
    pptx_path: Path,
    github_token: Optional[str] = None,
    min_shape_count: int = 20,
    classifier_threshold: float = 0.3,
    max_image_size: int = 768,
    progress_callback=None,
) -> list[SlideDoc]:
    """Add visual_summary to SlideDoc list by rendering + Vision LLM.

    Two-stage strategy:
      Stage 1 (cheap): Heuristic complexity filter — only slides whose score
                       >= classifier_threshold proceed to stage 2.
                       Set classifier_threshold=0.0 to skip stage 1.
      Stage 2 (expensive): gpt-4o generates bilingual visual_summary.

    Only processes docs where visual_summary is empty.
    """
    # Pre-filter by shape count (coarse gate)
    shape_candidates = [
        d
        for d in docs
        if not d.visual_summary and d.shape_count >= min_shape_count
    ]
    if not shape_candidates:
        return docs

    # Stage 1: heuristic complexity filter
    if classifier_threshold > 0.0:
        docs_needing_vision = [
            d for d in shape_candidates
            if _heuristic_complexity(d) >= classifier_threshold
        ]
        skipped = len(shape_candidates) - len(docs_needing_vision)
        if skipped:
            import sys
            print(
                f"  [vision] stage-1 filtered out {skipped} low-complexity slides",
                file=sys.stderr,
            )
    else:
        docs_needing_vision = shape_candidates

    if not docs_needing_vision:
        return docs

    with tempfile.TemporaryDirectory(prefix="xindex_slides_") as tmpdir:
        tmp_path = Path(tmpdir)
        try:
            pngs = render_slides_to_png(pptx_path, tmp_path, timeout_seconds=60)
        except subprocess.TimeoutExpired:
            import sys
            print(
                f"  [vision] skip file (render timeout >60s): {pptx_path.name}",
                file=sys.stderr,
            )
            return docs
        except Exception as e:
            import sys
            print(
                f"  [vision] skip file (render failed): {pptx_path.name}: {e}",
                file=sys.stderr,
            )
            return docs

        # Map slide number → PNG (best effort: assume sorted order matches)
        png_by_slide: dict[int, Path] = {}
        for i, png in enumerate(pngs, start=1):
            png_by_slide[i] = png

        for doc in docs_needing_vision:
            png = png_by_slide.get(doc.slide_number)
            if png is None or not png.exists():
                continue
            try:
                summary = describe_slide_image(
                    png,
                    github_token=github_token,
                    max_image_size=max_image_size,
                )
                doc.visual_summary = summary
                doc.build_token_freq()  # Rebuild with new content
                if progress_callback:
                    progress_callback(doc)
            except Exception as e:
                # Log and continue — don't break the whole batch
                import sys
                print(f"  [vision] skip slide {doc.slide_number}: {e}", file=sys.stderr)

    return docs
