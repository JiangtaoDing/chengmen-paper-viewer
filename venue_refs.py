#!/usr/bin/env python3
"""Target venue & top-exemplar reference paper manager for Chengmen Paper Viewer.

Implements the global venue-benchmark workflow:
1. Per-paper target venue configuration stored at `<paper_dir>/.paper_viewer/venue_refs.json`.
2. Local reference library scanning under `<project_root>/ref_papers/` plus sibling
   Chinese/English reference directories (`*参考论文*`, `*参照论文*`, `*ref_papers*`).
3. Multi-source live search prioritizing top-tier exemplars strictly by user tier order:
      Best Paper / Outstanding  >  Spotlight  >  Oral  >  High-Impact (journal / fallback)
   using official ICML/NeurIPS/ICLR virtual catalogs (locally cached), OpenReview API v2,
   OpenAlex works/sources API, and arXiv exact-title PDF resolution.
4. Safe allowlisted HTTPS PDF downloading (`%PDF-` header validation, 50 MiB cap,
   redirect host re-validation, atomic rename into `<project_root>/ref_papers/`).

Pure Python standard library (zero external dependencies).
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import ipaddress
import json
import os
import posixpath
import re
import socket
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

SCHEMA_VERSION = 1
DEFAULT_MIN_REF_PAPERS = 12
DEFAULT_TIER_PRIORITY = ["Best Paper", "Outstanding", "Spotlight", "Oral", "High-Impact"]
MAX_PDF_BYTES = 50 * 1024 * 1024  # 50 MiB hard cap
CATALOG_CACHE_TTL_SEC = 7 * 24 * 3600  # 7 days
USER_AGENT = "ChengmenPaperViewer/1.0 (+https://antigravity.dev; mailto:research@chengmen.local)"
_VENUE_REFS_LOCK = threading.RLock()

ALLOWED_PDF_HOSTS: frozenset[str] = frozenset({
    "arxiv.org",
    "export.arxiv.org",
    "proceedings.mlr.press",
    "raw.githubusercontent.com",
    "proceedings.neurips.cc",
    "papers.nips.cc",
    "aclanthology.org",
    "openaccess.thecvf.com",
    "ojs.aaai.org",
    "cdn.aaai.org",
    "jmlr.org",
    "www.jmlr.org",
    "www.ijcai.org",
    "openreview.net",
    "api2.openreview.net",
    "europepmc.org",
    "pmc.ncbi.nlm.nih.gov",
    "www.nature.com",
    "www.science.org",
    "link.springer.com",
    "dl.acm.org",
    "ieeexplore.ieee.org",
    "icml.cc",
    "neurips.cc",
    "iclr.cc",
    "static.googleusercontent.com",
    "biorxiv.org",
    "www.biorxiv.org",
    "medrxiv.org",
    "www.medrxiv.org",
})

# Common venue abbreviations -> canonical search names / OpenAlex source IDs / conference family
VENUE_ALIASES: dict[str, dict[str, str]] = {
    "icml": {
        "canonical": "International Conference on Machine Learning",
        "openalex_id": "S4306419644",
        "virtual_slug": "icml",
        "openreview_domain": "ICML.cc",
        "venue_type": "conference",
    },
    "neurips": {
        "canonical": "Advances in Neural Information Processing Systems",
        "openalex_id": "S4306420609",
        "virtual_slug": "neurips",
        "openreview_domain": "NeurIPS.cc",
        "venue_type": "conference",
    },
    "nips": {
        "canonical": "Advances in Neural Information Processing Systems",
        "openalex_id": "S4306420609",
        "virtual_slug": "neurips",
        "openreview_domain": "NeurIPS.cc",
        "venue_type": "conference",
    },
    "iclr": {
        "canonical": "International Conference on Learning Representations",
        "openalex_id": "S4306419637",
        "virtual_slug": "iclr",
        "openreview_domain": "ICLR.cc",
        "venue_type": "conference",
    },
    "acl": {
        "canonical": "Annual Meeting of the Association for Computational Linguistics",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "conference",
    },
    "emnlp": {
        "canonical": "Conference on Empirical Methods in Natural Language Processing",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "conference",
    },
    "cvpr": {
        "canonical": "IEEE/CVF Conference on Computer Vision and Pattern Recognition",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "conference",
    },
    "iccv": {
        "canonical": "IEEE/CVF International Conference on Computer Vision",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "conference",
    },
    "eccv": {
        "canonical": "European Conference on Computer Vision",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "conference",
    },
    "aaai": {
        "canonical": "AAAI Conference on Artificial Intelligence",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "conference",
    },
    "kdd": {
        "canonical": "ACM SIGKDD Conference on Knowledge Discovery and Data Mining",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "conference",
    },
    "colm": {
        "canonical": "Conference on Language Modeling",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "colmweb.org",
        "venue_type": "conference",
    },
    "tpami": {
        "canonical": "IEEE Transactions on Pattern Analysis and Machine Intelligence",
        "openalex_id": "S199944782",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "journal",
    },
    "jmlr": {
        "canonical": "Journal of Machine Learning Research",
        "openalex_id": "S118988714",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "journal",
    },
    "tmlr": {
        "canonical": "Transactions on Machine Learning Research",
        "openalex_id": "",
        "virtual_slug": "",
        "openreview_domain": "TMLR",
        "venue_type": "journal",
    },
    "nature": {
        "canonical": "Nature",
        "openalex_id": "S137773608",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "journal",
    },
    "science": {
        "canonical": "Science",
        "openalex_id": "S3880285",
        "virtual_slug": "",
        "openreview_domain": "",
        "venue_type": "journal",
    },
}

_STOPWORDS: frozenset[str] = frozenset({
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into",
    "is", "it", "of", "on", "or", "that", "the", "their", "this", "to", "via",
    "with", "without", "using", "toward", "towards", "based", "over", "under",
    "models", "model", "learning", "neural", "networks", "network", "methods", "method",
})

_VIRTUAL_BASE_URLS: dict[str, str] = {
    "icml": "https://icml.cc/static/virtual/data/icml-{year}-orals-posters.json",
    "neurips": "https://neurips.cc/static/virtual/data/neurips-{year}-orals-posters.json",
    "iclr": "https://iclr.cc/static/virtual/data/iclr-{year}-orals-posters.json",
}


# ---------------------------------------------------------------------------
# Path resolution & persistence
# ---------------------------------------------------------------------------

def _utc_now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_project_root(pdf_path: Path) -> Path:
    """Resolve the project root containing `ref_papers/` or `.harness/project.json`."""
    p = Path(pdf_path).resolve()
    paper_dir = p if p.is_dir() else p.parent
    cur = paper_dir
    for _ in range(4):
        if (cur / ".harness" / "project.json").exists() or (cur / "ref_papers").is_dir():
            return cur
        if cur.parent == cur:
            break
        cur = cur.parent
    if paper_dir.name.lower() in ("paper", "papers", "manuscript", "latex", "tex", "draft", "submission"):
        if paper_dir.parent != paper_dir and paper_dir.parent.exists():
            return paper_dir.parent
    return paper_dir


def resolve_venue_refs_path(pdf_path: Path) -> Path:
    """Return `<paper_dir>/.paper_viewer/venue_refs.json`."""
    p = Path(pdf_path).resolve()
    paper_dir = p if p.is_dir() else p.parent
    return paper_dir / ".paper_viewer" / "venue_refs.json"


def resolve_ref_papers_dir(pdf_path: Path) -> Path:
    """Return `<project_root>/ref_papers`."""
    return resolve_project_root(pdf_path) / "ref_papers"


def _infer_venue_from_context(pdf_path: Path, project_root: Path) -> tuple[str, str]:
    """Infer `(target_venue, venue_type)` from `.harness/project.json` or PDF filename."""
    harness_json = project_root / ".harness" / "project.json"
    if harness_json.exists():
        try:
            hd = json.loads(harness_json.read_text(encoding="utf-8-sig"))
            tv = str(hd.get("target_venue") or hd.get("venue") or "").strip()
            if tv:
                vt = _guess_venue_type(tv)
                return tv, vt
        except Exception:
            pass
    stem = Path(pdf_path).stem.lower()
    m = re.search(r"(icml|neurips|iclr|acl|emnlp|cvpr|iccv|eccv|aaai|kdd|colm|tpami|jmlr|tmlr)[_\-\s]?(20\d{2})?", stem)
    if m:
        name = m.group(1).upper()
        if name == "NEURIPS":
            name = "NeurIPS"
        yr = m.group(2) or str(_dt.datetime.now().year + 1)
        vt = _guess_venue_type(name)
        return (f"{name} {yr}" if vt == "conference" else name), vt
    return "", "conference"


def _guess_venue_type(target_venue: str) -> str:
    low = (target_venue or "").lower()
    for kw in ("journal", "transactions", "trans.", "tpami", "jmlr", "tmlr", "nature", "science", "pnas", "review", "letters", "csur"):
        if kw in low:
            return "journal"
    for alias, info in VENUE_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", low):
            return info["venue_type"]
    return "conference"


def _normalize_title_key(title: str) -> str:
    return re.sub(r"[^a-z0-9]+", "", (title or "").lower())


def _slugify(text: str, max_len: int = 44) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "_", (text or "").strip()).strip("_")
    if not cleaned:
        cleaned = "paper"
    return cleaned[:max_len].rstrip("_") or "paper"


def _make_paper_id(title: str, url: str = "") -> str:
    basis = (_normalize_title_key(title) or url or "paper").encode("utf-8")
    return "ref_" + hashlib.sha1(basis).hexdigest()[:10]


def _default_config(pdf_path: Path, project_root: Path | None = None) -> dict[str, Any]:
    root = project_root if project_root is not None else resolve_project_root(pdf_path)
    tv, vt = _infer_venue_from_context(pdf_path, root)
    return {
        "version": SCHEMA_VERSION,
        "target_venue": tv,
        "venue_type": vt,
        "domain_keywords": [],
        "min_ref_papers": DEFAULT_MIN_REF_PAPERS,
        "tier_priority": list(DEFAULT_TIER_PRIORITY),
        "ref_dirs": ["ref_papers"],
        "style_guide_path": "ref_papers/VENUE_STYLE_BENCHMARK.md",
        "style_summary": "",
        "papers": [],
        "updated_at": _utc_now_iso(),
    }


def _sanitize_paper_entry(raw: dict[str, Any]) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    title = str(raw.get("title") or "").strip()
    local_path = str(raw.get("local_path") or "").strip()
    if not title and not local_path:
        return None
    if not title:
        title = Path(local_path).stem
    tier_raw = str(raw.get("tier") or "").strip()
    venue_raw = str(raw.get("venue") or "").strip()
    rank, norm_tier = classify_tier(tier_raw or venue_raw, extra=str(raw.get("tier_note") or ""))
    if tier_raw and tier_raw in ("Best Paper", "Outstanding", "Spotlight", "Oral", "High-Impact", "Poster", "Local Dossier"):
        norm_tier = tier_raw
    url = str(raw.get("url") or "").strip()
    pdf_url = str(raw.get("pdf_url") or "").strip()
    authors_raw = raw.get("authors")
    if isinstance(authors_raw, list):
        authors = [str(a).strip() for a in authors_raw if str(a).strip()][:12]
    elif isinstance(authors_raw, str) and authors_raw.strip():
        authors = [a.strip() for a in authors_raw.split(",") if a.strip()][:12]
    else:
        authors = []
    try:
        year = int(raw.get("year")) if raw.get("year") not in (None, "") else None
    except (TypeError, ValueError):
        year = None
    try:
        citations = int(raw.get("citations")) if raw.get("citations") not in (None, "") else None
    except (TypeError, ValueError):
        citations = None
    return {
        "id": str(raw.get("id") or _make_paper_id(title, url or local_path)).strip()[:48],
        "title": title[:300],
        "authors": authors,
        "venue": venue_raw[:120],
        "tier": norm_tier,
        "tier_rank": rank if norm_tier != "Local Dossier" else 2,
        "year": year,
        "citations": citations,
        "url": url[:500],
        "pdf_url": pdf_url[:500],
        "local_path": local_path[:400],
        "selected": bool(raw.get("selected", True)),
        "takeaway": str(raw.get("takeaway") or "").strip()[:500],
        "abstract": str(raw.get("abstract") or "").strip()[:1200],
        "source": str(raw.get("source") or "manual").strip()[:40],
    }


def _safe_int(val: Any) -> int | None:
    if val in (None, ""):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


_ALLOWED_STYLE_GUIDE_EXTS: frozenset[str] = frozenset({".md", ".txt", ".rst"})


def _has_unsafe_rel_parts(rel: str) -> bool:
    s = str(rel or "").strip().replace("\\", "/")
    if not s or s.startswith("/") or re.match(r"^[A-Za-z]:", s):
        return True
    parts = [pt for pt in s.split("/") if pt not in ("", ".")]
    if not parts:
        return True
    for pt in parts:
        if pt == ".." or pt.startswith("."):
            return True
    return False


def _is_safe_ref_dir_rel(rel: str) -> bool:
    return not _has_unsafe_rel_parts(rel)


def _is_safe_style_guide_rel(rel: str) -> bool:
    if _has_unsafe_rel_parts(rel):
        return False
    return Path(str(rel).strip()).suffix.lower() in _ALLOWED_STYLE_GUIDE_EXTS


def _scan_local_ref_assets(project_root: Path, ref_dirs: list[str]) -> dict[str, Any]:
    """Auto-discover local PDFs and review dossiers in `ref_papers/` and sibling ref folders."""
    discovered_dirs: list[Path] = []
    seen_dirs: set[Path] = set()

    for rel in ref_dirs:
        if not rel or not _is_safe_ref_dir_rel(rel):
            continue
        cand = (project_root / rel).resolve()
        if _is_within(cand, project_root) and cand.is_dir() and cand not in seen_dirs:
            try:
                rel_parts = cand.relative_to(project_root.resolve()).parts
                if any(pt.startswith(".") for pt in rel_parts):
                    continue
            except ValueError:
                continue
            seen_dirs.add(cand)
            discovered_dirs.append(cand)

    try:
        for child in sorted(project_root.iterdir(), key=lambda x: x.name.lower()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            nm = child.name.lower()
            if any(tok in nm for tok in ("ref_papers", "reference_papers", "参考论文", "参照论文")):
                res = child.resolve()
                if _is_within(res, project_root) and res not in seen_dirs:
                    seen_dirs.add(res)
                    discovered_dirs.append(res)
    except OSError:
        pass

    local_pdfs: list[dict[str, Any]] = []
    local_notes: list[dict[str, Any]] = []
    for d in discovered_dirs:
        try:
            for f in sorted(d.iterdir(), key=lambda x: x.name.lower()):
                if not f.is_file() or f.name.startswith("."):
                    continue
                ext = f.suffix.lower()
                if ext not in (".pdf", ".md"):
                    continue
                res_f = f.resolve()
                if not _is_within(res_f, project_root):
                    continue
                rel = res_f.relative_to(project_root.resolve()).as_posix()
                rec = {
                    "name": f.name,
                    "rel_path": rel,
                    "abs_path": str(res_f),
                    "dir": d.name,
                    "size_kb": round(res_f.stat().st_size / 1024.0, 1),
                    "ext": ext,
                }
                if ext == ".pdf":
                    local_pdfs.append(rec)
                else:
                    local_notes.append(rec)
        except OSError:
            continue

    return {
        "dirs": [d.relative_to(project_root.resolve()).as_posix() for d in discovered_dirs],
        "pdfs": local_pdfs,
        "notes": local_notes,
    }


def _is_within(target: Path, root: Path) -> bool:
    try:
        target.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def _resolve_local_path_exists(
    project_root: Path,
    local_path: str,
    *,
    allowed_exts: frozenset[str] | None = None,
    reject_dot_parts: bool = False,
) -> tuple[bool, str]:
    if not local_path:
        return False, ""
    lp = Path(local_path)
    if reject_dot_parts and lp.is_absolute():
        return False, ""
    cand = lp if lp.is_absolute() else (project_root / lp)
    try:
        res = cand.resolve()
        root_res = project_root.resolve()
        rel = res.relative_to(root_res)
        if not res.is_file():
            return False, ""
        if reject_dot_parts and any(pt.startswith(".") for pt in rel.parts):
            return False, ""
        if allowed_exts is not None and res.suffix.lower() not in allowed_exts:
            return False, ""
        return True, str(res)
    except (OSError, ValueError):
        pass
    return False, ""


def get_venue_refs_for(pdf_path: Path, *, restrict_to_paper_dir: bool = False) -> dict[str, Any]:
    """Load `<paper_dir>/.paper_viewer/venue_refs.json` enriched with live local disk status."""
    pdf_p = Path(pdf_path).resolve()
    project_root = pdf_p.parent.resolve() if restrict_to_paper_dir else resolve_project_root(pdf_p)
    cfg_path = resolve_venue_refs_path(pdf_p)
    ref_dir = (project_root / "ref_papers").resolve() if restrict_to_paper_dir else resolve_ref_papers_dir(pdf_p)

    data = _default_config(pdf_p, project_root=project_root)
    exists_on_disk = False
    if cfg_path.exists():
        try:
            raw = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
            if isinstance(raw, dict):
                exists_on_disk = True
                for k in ("target_venue", "venue_type", "style_guide_path", "style_summary", "updated_at"):
                    if k in raw and isinstance(raw[k], str):
                        data[k] = raw[k].strip()
                if isinstance(raw.get("domain_keywords"), list):
                    data["domain_keywords"] = [str(x).strip() for x in raw["domain_keywords"] if str(x).strip()][:24]
                if isinstance(raw.get("min_ref_papers"), int) and raw["min_ref_papers"] >= 1:
                    data["min_ref_papers"] = min(100, raw["min_ref_papers"])
                if isinstance(raw.get("tier_priority"), list) and raw["tier_priority"]:
                    data["tier_priority"] = [str(x).strip() for x in raw["tier_priority"] if str(x).strip()][:8]
                if isinstance(raw.get("ref_dirs"), list) and raw["ref_dirs"]:
                    data["ref_dirs"] = [str(x).strip() for x in raw["ref_dirs"] if str(x).strip()][:8]
                cleaned_papers = []
                for p in (raw.get("papers") or []):
                    sp = _sanitize_paper_entry(p)
                    if sp:
                        cleaned_papers.append(sp)
                data["papers"] = cleaned_papers
        except Exception:
            pass

    if not data["target_venue"]:
        tv, vt = _infer_venue_from_context(pdf_p, project_root)
        data["target_venue"] = tv
        if not data["venue_type"]:
            data["venue_type"] = vt

    local_scan = _scan_local_ref_assets(project_root, data.get("ref_dirs") or ["ref_papers"])

    # Enrich each registered paper with live file existence & abs path
    registered_rel_paths: set[str] = set()
    downloaded_count = 0
    selected_count = 0
    tier_counts: dict[str, int] = {}
    for p in data["papers"]:
        exists_f, abs_f = _resolve_local_path_exists(project_root, p.get("local_path", ""))
        p["local_exists"] = exists_f
        p["local_abs_path"] = abs_f
        if exists_f and p.get("local_path"):
            registered_rel_paths.add(Path(p["local_path"]).as_posix().lower())
            if abs_f.lower().endswith(".pdf"):
                downloaded_count += 1
        if p.get("selected"):
            selected_count += 1
        t = p.get("tier") or "Other"
        tier_counts[t] = tier_counts.get(t, 0) + 1

    # Also compute unregistered local PDFs in ref_papers/ so user can see them immediately
    unregistered_pdfs = [
        item for item in local_scan["pdfs"]
        if item["rel_path"].lower() not in registered_rel_paths
    ]
    total_local_pdfs = len(local_scan["pdfs"])

    # Read style guide markdown excerpt if present and style_summary empty
    style_guide_excerpt = ""
    sg_rel = data.get("style_guide_path") or "ref_papers/VENUE_STYLE_BENCHMARK.md"
    if not _is_safe_style_guide_rel(sg_rel):
        sg_rel = "ref_papers/VENUE_STYLE_BENCHMARK.md"
    sg_ok, sg_abs = _resolve_local_path_exists(
        project_root,
        sg_rel,
        allowed_exts=_ALLOWED_STYLE_GUIDE_EXTS,
        reject_dot_parts=True,
    )
    if sg_ok:
        try:
            style_guide_excerpt = Path(sg_abs).read_text(encoding="utf-8", errors="ignore")[:3000].strip()
        except OSError:
            style_guide_excerpt = ""

    min_req = int(data.get("min_ref_papers") or DEFAULT_MIN_REF_PAPERS)
    effective_pdf_count = max(downloaded_count, total_local_pdfs)
    quota_met = bool(data["target_venue"]) and (effective_pdf_count >= min_req)

    return {
        "ok": True,
        "exists": exists_on_disk,
        "config_path": str(cfg_path),
        "project_root": str(project_root),
        "ref_papers_dir": str(ref_dir),
        "style_guide_exists": sg_ok,
        "style_guide_abs_path": sg_abs,
        "style_guide_excerpt": style_guide_excerpt,
        "local_scan": local_scan,
        "unregistered_pdfs": unregistered_pdfs,
        "stats": {
            "registered_count": len(data["papers"]),
            "selected_count": selected_count,
            "downloaded_pdf_count": downloaded_count,
            "total_local_pdf_count": total_local_pdfs,
            "local_dossier_count": len(local_scan["notes"]),
            "min_ref_papers": min_req,
            "quota_met": quota_met,
            "tier_counts": tier_counts,
        },
        **data,
    }


def save_venue_refs_for(
    pdf_path: Path,
    payload: dict[str, Any],
    *,
    restrict_to_paper_dir: bool = False,
) -> dict[str, Any]:
    """Validate and atomically persist `<paper_dir>/.paper_viewer/venue_refs.json`."""
    if not isinstance(payload, dict):
        raise ValueError("Venue refs payload must be a JSON object.")
    pdf_p = Path(pdf_path).resolve()
    cfg_path = resolve_venue_refs_path(pdf_p)
    with _VENUE_REFS_LOCK:
        current = get_venue_refs_for(pdf_p, restrict_to_paper_dir=restrict_to_paper_dir)

        target_venue = str(payload.get("target_venue", current.get("target_venue", ""))).strip()[:160]
        venue_type = str(payload.get("venue_type", current.get("venue_type", "conference"))).strip().lower()
        if venue_type not in ("conference", "journal"):
            venue_type = _guess_venue_type(target_venue)

        raw_kw = payload.get("domain_keywords", current.get("domain_keywords", []))
        if isinstance(raw_kw, str):
            domain_keywords = [k.strip() for k in re.split(r"[,;\n，；]+", raw_kw) if k.strip()][:24]
        elif isinstance(raw_kw, list):
            domain_keywords = [str(k).strip() for k in raw_kw if str(k).strip()][:24]
        else:
            domain_keywords = []

        try:
            min_ref_papers = int(payload.get("min_ref_papers", current.get("min_ref_papers", DEFAULT_MIN_REF_PAPERS)))
        except (TypeError, ValueError):
            min_ref_papers = DEFAULT_MIN_REF_PAPERS
        min_ref_papers = max(1, min(100, min_ref_papers))

        tier_priority = payload.get("tier_priority", current.get("tier_priority", DEFAULT_TIER_PRIORITY))
        if not isinstance(tier_priority, list) or not tier_priority:
            tier_priority = list(DEFAULT_TIER_PRIORITY)
        tier_priority = [str(x).strip() for x in tier_priority if str(x).strip()][:8]

        ref_dirs = payload.get("ref_dirs", current.get("ref_dirs", ["ref_papers"]))
        if not isinstance(ref_dirs, list) or not ref_dirs:
            ref_dirs = ["ref_papers"]
        ref_dirs = [str(x).strip() for x in ref_dirs if _is_safe_ref_dir_rel(str(x).strip())][:8] or ["ref_papers"]

        style_guide_path = str(payload.get("style_guide_path", current.get("style_guide_path", "ref_papers/VENUE_STYLE_BENCHMARK.md"))).strip()
        if not _is_safe_style_guide_rel(style_guide_path):
            style_guide_path = "ref_papers/VENUE_STYLE_BENCHMARK.md"
        style_summary = str(payload.get("style_summary", current.get("style_summary", ""))).strip()[:4000]

        raw_papers = payload.get("papers", current.get("papers", []))
        papers: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        if isinstance(raw_papers, list):
            for item in raw_papers[:120]:
                sp = _sanitize_paper_entry(item)
                if not sp:
                    continue
                if sp["id"] in seen_ids:
                    continue
                seen_ids.add(sp["id"])
                papers.append(sp)

        doc = {
            "version": SCHEMA_VERSION,
            "target_venue": target_venue,
            "venue_type": venue_type,
            "domain_keywords": domain_keywords,
            "min_ref_papers": min_ref_papers,
            "tier_priority": tier_priority,
            "ref_dirs": ref_dirs,
            "style_guide_path": style_guide_path,
            "style_summary": style_summary,
            "papers": papers,
            "updated_at": _utc_now_iso(),
        }

        cfg_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = cfg_path.parent / f".{cfg_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_text(json.dumps(doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            os.replace(tmp, cfg_path)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass
        return get_venue_refs_for(pdf_p, restrict_to_paper_dir=restrict_to_paper_dir)


# ---------------------------------------------------------------------------
# Tier classification & relevance ranking
# ---------------------------------------------------------------------------

def classify_tier(venue_or_decision: str, event_type: str = "", extra: str = "") -> tuple[int, str]:
    """Classify a paper into strict tier priority:
      0 -> Best Paper (Best Paper / Outstanding / Honorable Mention / Award)
      1 -> Spotlight  (Spotlight / Featured / Editor's Pick / Notable-Top-5%)
      2 -> Oral       (Oral / Plenary / Notable-Top-25%)
      3 -> High-Impact (Journal / Top-Cited Fallback)
      4 -> Poster     (Regular Poster / Other)
    """
    blob = f"{venue_or_decision or ''} {event_type or ''} {extra or ''}".lower()
    if any(k in blob for k in (
        "best paper", "outstanding paper", "outstanding", "honorable mention",
        "test of time", "best student paper", "paper award",
    )):
        return 0, "Best Paper"
    if any(k in blob for k in (
        "spotlight", "featured", "editor's pick", "editors' pick",
        "notable-top-5%", "notable top 5", "top 5%",
    )):
        return 1, "Spotlight"
    if any(k in blob for k in (
        "oral", "plenary", "notable-top-25%", "notable top 25", "top 25%",
    )):
        return 2, "Oral"
    if any(k in blob for k in ("high-impact", "high impact", "journal", "transactions", "nature", "science")):
        return 3, "High-Impact"
    return 4, "Poster"


def _extract_query_terms(domain_keywords: list[str]) -> tuple[list[str], list[str]]:
    phrases: list[str] = []
    tokens: list[str] = []
    seen_t: set[str] = set()
    for kw in domain_keywords:
        s = re.sub(r"\s+", " ", str(kw or "").strip().lower())
        if not s:
            continue
        if " " in s or "-" in s:
            phrases.append(s)
        for tok in re.findall(r"[a-z0-9]+", s):
            if len(tok) >= 2 and tok not in _STOPWORDS and tok not in seen_t:
                seen_t.add(tok)
                tokens.append(tok)
    return phrases, tokens


def score_domain_relevance(paper: dict[str, Any], domain_keywords: list[str]) -> float:
    """Compute weighted domain relevance across title (3x), topic/keywords (1.8x), abstract (1x)."""
    phrases, tokens = _extract_query_terms(domain_keywords)
    if not phrases and not tokens:
        return 1.0
    title = str(paper.get("title") or "").lower()
    topic = str(paper.get("topic") or "").lower()
    abstract = str(paper.get("abstract") or "").lower()

    score = 0.0
    matched_units = 0
    for ph in phrases:
        ph_alt = ph.replace("-", " ")
        hit = False
        if ph in title or ph_alt in title:
            score += 4.5
            hit = True
        if ph in topic or ph_alt in topic:
            score += 2.5
            hit = True
        if ph in abstract or ph_alt in abstract:
            score += 2.0
            hit = True
        if hit:
            matched_units += 1

    for tok in tokens:
        pat = rf"\b{re.escape(tok)}\b"
        hit = False
        if re.search(pat, title):
            score += 2.2
            hit = True
        if re.search(pat, topic):
            score += 1.2
            hit = True
        if re.search(pat, abstract):
            score += 0.9
            hit = True
        if hit:
            matched_units += 1

    # Small breadth bonus for matching multiple distinct terms/phrases
    if matched_units >= 2:
        score += 0.75 * min(matched_units, 6)
    return round(score, 3)


def rank_top_exemplars(
    candidates: list[dict[str, Any]],
    domain_keywords: list[str],
    min_ref_papers: int = DEFAULT_MIN_REF_PAPERS,
    limit: int = 24,
    venue_type: str = "conference",
) -> list[dict[str, Any]]:
    """Deduplicate, score relevance, and rank strictly by:
      Conference: Best Paper / Outstanding -> Spotlight -> Oral -> High-Impact fallback (only if < limit)
      Journal:    Best Paper / Featured -> High-Impact (sorted by relevance & citations)
    """
    dedup: dict[str, dict[str, Any]] = {}
    for c in candidates:
        title = str(c.get("title") or "").strip()
        if not title:
            continue
        k = _normalize_title_key(title)
        if not k:
            continue
        rank, tier_lbl = classify_tier(
            str(c.get("tier") or c.get("decision") or c.get("venue") or ""),
            str(c.get("event_type") or ""),
            str(c.get("extra") or ""),
        )
        if venue_type == "journal" and rank == 4:
            rank, tier_lbl = 3, "High-Impact"

        entry = dict(c)
        entry["id"] = str(c.get("id") or _make_paper_id(title, str(c.get("url") or "")))
        entry["tier_rank"] = rank
        entry["tier"] = tier_lbl
        entry["year"] = _safe_int(c.get("year"))
        entry["citations"] = _safe_int(c.get("citations"))

        prev = dedup.get(k)
        if prev is None:
            dedup[k] = entry
        else:
            # Merge: preserve highest prestige tier, richer abstract, pdf_url, and max citations
            if entry["tier_rank"] < prev["tier_rank"]:
                prev["tier_rank"] = entry["tier_rank"]
                prev["tier"] = entry["tier"]
                if entry.get("venue"):
                    prev["venue"] = entry["venue"]
            if (entry.get("citations") or -1) > (prev.get("citations") or -1):
                prev["citations"] = entry["citations"]
            if not prev.get("pdf_url") and entry.get("pdf_url"):
                prev["pdf_url"] = entry["pdf_url"]
            if len(entry.get("abstract") or "") > len(prev.get("abstract") or ""):
                prev["abstract"] = entry["abstract"]
            if not prev.get("authors") and entry.get("authors"):
                prev["authors"] = entry["authors"]
            if not prev.get("url") and entry.get("url"):
                prev["url"] = entry["url"]

    scored: list[dict[str, Any]] = []
    has_kw = bool([k for k in domain_keywords if str(k).strip()])
    for item in dedup.values():
        rel = score_domain_relevance(item, domain_keywords)
        if has_kw and rel <= 0.0:
            continue
        item["relevance_score"] = rel
        scored.append(item)

    if venue_type == "journal":
        tier_top = [x for x in scored if x["tier_rank"] in (0, 1)]
        tier_rest = [x for x in scored if x["tier_rank"] >= 2]
        tier_top.sort(key=lambda x: (x["tier_rank"], -x["relevance_score"], -(x.get("citations") or 0), -(x.get("year") or 0)))
        tier_rest.sort(key=lambda x: (-x["relevance_score"], -(x.get("citations") or 0), -(x.get("year") or 0)))
        for x in tier_rest:
            x["tier"] = "High-Impact"
            x["tier_rank"] = 3
        return (tier_top + tier_rest)[:limit]

    # Conference strict tiering: Priority 1 = Best Paper + Spotlight; Priority 2 = Oral; Priority 3 = Fallback only if needed
    bucket_best_spot = [x for x in scored if x["tier_rank"] in (0, 1)]
    bucket_oral = [x for x in scored if x["tier_rank"] == 2]
    bucket_fallback = [x for x in scored if x["tier_rank"] >= 3]

    bucket_best_spot.sort(key=lambda x: (x["tier_rank"], -x["relevance_score"], -(x.get("year") or 0), -(x.get("citations") or 0)))
    bucket_oral.sort(key=lambda x: (-x["relevance_score"], -(x.get("year") or 0), -(x.get("citations") or 0)))
    bucket_fallback.sort(key=lambda x: (-x["relevance_score"], -(x.get("citations") or 0), -(x.get("year") or 0)))

    out = list(bucket_best_spot)
    if len(out) < limit:
        out.extend(bucket_oral[: max(0, limit - len(out))])
    # Only bring in High-Impact / Poster fallback if Best + Spotlight + Oral cannot satisfy quota/limit
    if len(out) < max(min_ref_papers, limit):
        need = max(0, limit - len(out))
        for fb in bucket_fallback[:need]:
            if (fb.get("citations") or 0) >= 30 and fb["tier"] == "Poster":
                fb["tier"] = "High-Impact"
                fb["tier_rank"] = 3
            out.append(fb)
    return out[:limit]


# ---------------------------------------------------------------------------
# Multi-source scholarly search (Virtual Catalog + OpenReview v2 + OpenAlex)
# ---------------------------------------------------------------------------

def _parse_venue_query(target_venue: str, venue_type: str = "") -> dict[str, Any]:
    raw = (target_venue or "").strip()
    yr_m = re.search(r"\b(20\d{2})\b", raw)
    target_year = int(yr_m.group(1)) if yr_m else _dt.datetime.now().year
    base = re.sub(r"\b20\d{2}\b", "", raw).strip(" -_,/()")
    base_low = base.lower()
    matched_alias = None
    for alias, info in VENUE_ALIASES.items():
        if re.search(rf"\b{re.escape(alias)}\b", base_low) or info["canonical"].lower() == base_low:
            matched_alias = info
            break
    vt = venue_type if venue_type in ("conference", "journal") else (
        matched_alias["venue_type"] if matched_alias else _guess_venue_type(raw)
    )
    now_yr = _dt.datetime.now().year
    # Look back across the latest 3 completed/published conference editions (<= current year)
    anchor_yr = min(target_year, now_yr)
    recent_years = [anchor_yr, anchor_yr - 1, anchor_yr - 2]
    return {
        "raw": raw,
        "base": base or raw,
        "target_year": target_year,
        "recent_years": recent_years,
        "venue_type": vt,
        "canonical": matched_alias["canonical"] if matched_alias else (base or raw),
        "openalex_id": matched_alias["openalex_id"] if matched_alias else "",
        "virtual_slug": matched_alias["virtual_slug"] if matched_alias else "",
        "openreview_domain": matched_alias["openreview_domain"] if matched_alias else "",
    }


def _http_get_json(url: str, timeout: int = 20) -> Any:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _catalog_cache_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "chengmen_venue_cache"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _load_virtual_catalog_top_tier(slug: str, year: int) -> list[dict[str, Any]]:
    """Fetch & locally cache official ICML/NeurIPS/ICLR virtual JSON (compact top-tier + full index)."""
    if slug not in _VIRTUAL_BASE_URLS:
        return []
    cache_file = _catalog_cache_dir() / f"{slug}_{year}_top_v1.json"
    if cache_file.exists():
        try:
            age = time.time() - cache_file.stat().st_mtime
            if age < CATALOG_CACHE_TTL_SEC:
                cached = json.loads(cache_file.read_text(encoding="utf-8"))
                if isinstance(cached, list):
                    return cached
        except Exception:
            pass

    url = _VIRTUAL_BASE_URLS[slug].format(year=year)
    try:
        raw = _http_get_json(url, timeout=30)
    except Exception:
        return []

    results = raw.get("results") if isinstance(raw, dict) else []
    if not isinstance(results, list):
        return []

    venue_label_prefix = slug.upper() if slug != "neurips" else "NeurIPS"
    compact: list[dict[str, Any]] = []
    for rec in results:
        if not isinstance(rec, dict):
            continue
        title = str(rec.get("name") or "").strip()
        if not title:
            continue
        decision = str(rec.get("decision") or "").strip()
        event_type = str(rec.get("event_type") or rec.get("eventtype") or "").strip()
        rank, tier_lbl = classify_tier(decision, event_type)
        # Keep all Best Paper / Spotlight / Oral papers (rank <= 2) in the fast cache
        if rank > 2:
            continue
        authors = []
        for a in (rec.get("authors") or [])[:12]:
            if isinstance(a, dict) and a.get("fullname"):
                authors.append(str(a["fullname"]).strip())
            elif isinstance(a, str) and a.strip():
                authors.append(a.strip())
        paper_url = str(rec.get("paper_url") or rec.get("url") or "").strip()
        if not paper_url and rec.get("virtualsite_url"):
            paper_url = f"https://{slug}.cc{rec['virtualsite_url']}"
        pdf_url = str(rec.get("paper_pdf_url") or "").strip()
        if pdf_url.lower() in ("none", "null"):
            pdf_url = ""
        # Convert PMLR HTML landing page (e.g. proceedings.mlr.press/v235/foo24a.html) to direct PDF URL
        m_pmlr = re.match(r"^(https://proceedings\.mlr\.press/v\d+/([A-Za-z0-9_\-]+))\.html$", pdf_url)
        if m_pmlr:
            pdf_url = f"{m_pmlr.group(1)}/{m_pmlr.group(2)}.pdf"
        if not pdf_url and "openreview.net/forum?id=" in paper_url:
            fid = paper_url.split("id=", 1)[1].split("&", 1)[0].strip()
            if fid:
                pdf_url = f"https://openreview.net/pdf?id={fid}"
        compact.append({
            "id": _make_paper_id(title, paper_url),
            "title": title,
            "authors": authors,
            "venue": f"{venue_label_prefix} {year} {tier_lbl}",
            "decision": decision,
            "event_type": event_type,
            "tier": tier_lbl,
            "tier_rank": rank,
            "year": year,
            "citations": None,
            "url": paper_url,
            "pdf_url": pdf_url,
            "topic": str(rec.get("topic") or "").strip(),
            "abstract": str(rec.get("abstract") or "").strip()[:1200],
            "source": f"{slug}_virtual",
        })

    try:
        tmp = cache_file.parent / f".{cache_file.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        tmp.write_text(json.dumps(compact, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, cache_file)
    except OSError:
        pass
    return compact


def _search_openreview_v2(or_domain: str, years: list[int], keywords: list[str], limit_per_year: int = 40) -> list[dict[str, Any]]:
    """Query OpenReview API v2 `/notes/search` for venues hosted on OpenReview."""
    if not or_domain:
        return []
    term = " ".join(keywords[:6]).strip()
    if not term:
        return []
    out: list[dict[str, Any]] = []
    for yr in years[:2]:
        group = or_domain if or_domain == "TMLR" else f"{or_domain}/{yr}/Conference"
        u = (
            "https://api2.openreview.net/notes/search?"
            + urllib.parse.urlencode({"term": term, "group": group, "limit": str(limit_per_year)})
        )
        try:
            data = _http_get_json(u, timeout=18)
        except Exception:
            continue
        for note in (data.get("notes") or []):
            content = note.get("content") or {}
            if not isinstance(content, dict):
                continue

            def _val(key: str) -> Any:
                v = content.get(key)
                return v.get("value") if isinstance(v, dict) else v

            venue_str = str(_val("venue") or "").strip()
            if not venue_str or "submitted" in venue_str.lower() or "withdrawn" in venue_str.lower() or "rejected" in venue_str.lower():
                continue
            title = str(_val("title") or "").strip()
            if not title:
                continue
            fid = str(note.get("forum") or note.get("id") or "").strip()
            authors_v = _val("authors")
            authors = [str(a).strip() for a in authors_v[:12]] if isinstance(authors_v, list) else []
            abstract = str(_val("abstract") or "").strip()[:1200]
            rank, tier_lbl = classify_tier(venue_str)
            out.append({
                "id": _make_paper_id(title, fid),
                "title": title,
                "authors": authors,
                "venue": venue_str,
                "tier": tier_lbl,
                "tier_rank": rank,
                "year": yr,
                "citations": None,
                "url": f"https://openreview.net/forum?id={fid}" if fid else "",
                "pdf_url": f"https://openreview.net/pdf?id={fid}" if fid else "",
                "topic": " ".join(str(x) for x in (_val("keywords") or [])[:8]) if isinstance(_val("keywords"), list) else "",
                "abstract": abstract,
                "source": "openreview",
            })
        if or_domain == "TMLR":
            break
    return out


def _reconstruct_openalex_abstract(inv_idx: dict[str, list[int]] | None) -> str:
    if not isinstance(inv_idx, dict) or not inv_idx:
        return ""
    pairs: list[tuple[int, str]] = []
    for word, positions in inv_idx.items():
        if not isinstance(positions, list):
            continue
        for pos in positions:
            if isinstance(pos, int):
                pairs.append((pos, word))
    if not pairs:
        return ""
    pairs.sort(key=lambda x: x[0])
    return " ".join(w for _, w in pairs[:220])


def _resolve_openalex_source_id(venue_info: dict[str, Any]) -> str:
    if venue_info.get("openalex_id"):
        return venue_info["openalex_id"]
    query = (venue_info.get("canonical") or venue_info.get("base") or "").strip()
    if not query:
        return ""
    u = "https://api.openalex.org/sources?" + urllib.parse.urlencode({"search": query, "per-page": "3"})
    try:
        data = _http_get_json(u, timeout=15)
        res = data.get("results") or []
        if res and isinstance(res[0], dict) and res[0].get("id"):
            return str(res[0]["id"]).rsplit("/", 1)[-1]
    except Exception:
        pass
    return ""


def _extract_openalex_pdf_url(work: dict[str, Any]) -> str:
    oa = work.get("open_access") or {}
    best_oa = work.get("best_oa_location") or {}
    candidates = [
        best_oa.get("pdf_url"),
        oa.get("oa_url"),
    ]
    for loc in (work.get("locations") or []):
        if isinstance(loc, dict):
            candidates.append(loc.get("pdf_url"))
            landing = str(loc.get("landing_page_url") or "")
            if "arxiv.org/abs/" in landing:
                aid = landing.split("arxiv.org/abs/", 1)[1].split("?", 1)[0].strip()
                if aid:
                    candidates.append(f"https://arxiv.org/pdf/{aid}.pdf")
    for c in candidates:
        s = str(c or "").strip()
        if s and _is_allowed_pdf_url(s):
            if "arxiv.org/abs/" in s:
                aid = s.split("arxiv.org/abs/", 1)[1].split("?", 1)[0].strip()
                return f"https://arxiv.org/pdf/{aid}.pdf"
            return s
    return ""


def _search_openalex(venue_info: dict[str, Any], keywords: list[str], limit: int = 25) -> list[dict[str, Any]]:
    """Query OpenAlex works filtered to the target venue source ID, sorted by citation impact."""
    source_id = _resolve_openalex_source_id(venue_info)
    q = " ".join(keywords[:6]).strip()
    if not q and not source_id:
        return []
    min_year = max(2019, (venue_info.get("target_year") or _dt.datetime.now().year) - 5)
    filters = [f"publication_year:>{min_year - 1}"]
    if source_id:
        filters.append(f"locations.source.id:{source_id}")
    params: dict[str, str] = {
        "filter": ",".join(filters),
        "sort": "cited_by_count:desc",
        "per-page": str(min(50, max(10, limit))),
    }
    if q:
        params["search"] = q
    u = "https://api.openalex.org/works?" + urllib.parse.urlencode(params)
    try:
        data = _http_get_json(u, timeout=18)
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for w in (data.get("results") or []):
        if not isinstance(w, dict):
            continue
        title = str(w.get("title") or w.get("display_name") or "").strip()
        if not title:
            continue
        authors = []
        for au in (w.get("authorships") or [])[:12]:
            nm = ((au.get("author") or {}).get("display_name") or "").strip()
            if nm:
                authors.append(nm)
        yr = w.get("publication_year")
        cites = w.get("cited_by_count")
        src_name = ((w.get("primary_location") or {}).get("source") or {}).get("display_name") or venue_info.get("base") or ""
        pdf_url = _extract_openalex_pdf_url(w)
        landing = ((w.get("primary_location") or {}).get("landing_page_url") or w.get("doi") or w.get("id") or "")
        tier_lbl = "High-Impact"
        tier_rank = 3
        out.append({
            "id": _make_paper_id(title, str(landing)),
            "title": title,
            "authors": authors,
            "venue": f"{src_name} {yr}".strip(),
            "tier": tier_lbl,
            "tier_rank": tier_rank,
            "year": yr,
            "citations": cites,
            "url": str(landing),
            "pdf_url": pdf_url,
            "topic": " ".join(str((c or {}).get("display_name") or "") for c in (w.get("concepts") or [])[:6]),
            "abstract": _reconstruct_openalex_abstract(w.get("abstract_inverted_index")),
            "source": "openalex",
        })
    return out


def search_top_venue_papers(
    target_venue: str,
    domain_keywords: list[str],
    venue_type: str = "",
    min_ref_papers: int = DEFAULT_MIN_REF_PAPERS,
    limit: int = 24,
) -> dict[str, Any]:
    """Search top-tier exemplars for `target_venue` and rank strictly by Best/Spotlight > Oral > High-Impact."""
    vinfo = _parse_venue_query(target_venue, venue_type=venue_type)
    kw_list = [str(k).strip() for k in (domain_keywords or []) if str(k).strip()]
    candidates: list[dict[str, Any]] = []
    sources_used: list[str] = []

    # 1. Official ICML/NeurIPS/ICLR virtual catalogs (100% authentic Best/Spotlight/Oral metadata)
    if vinfo["virtual_slug"]:
        for yr in vinfo["recent_years"]:
            rows = _load_virtual_catalog_top_tier(vinfo["virtual_slug"], yr)
            if rows:
                candidates.extend(rows)
                sources_used.append(f"{vinfo['virtual_slug']}-{yr}-virtual")

    # 2. OpenReview v2 search (supplementary for non-virtual OpenReview venues like COLM/TMLR or extra hits)
    if vinfo["openreview_domain"] and (not vinfo["virtual_slug"] or len(candidates) < min_ref_papers):
        or_rows = _search_openreview_v2(vinfo["openreview_domain"], vinfo["recent_years"], kw_list, limit_per_year=35)
        if or_rows:
            candidates.extend(or_rows)
            sources_used.append("openreview-v2")

    # 3. OpenAlex source-filtered works (essential for ALL journals, ACL/CVPR/AAAI, and citation enrichment)
    oa_rows = _search_openalex(vinfo, kw_list, limit=max(25, limit))
    if oa_rows:
        candidates.extend(oa_rows)
        sources_used.append("openalex")

    ranked = rank_top_exemplars(
        candidates,
        domain_keywords=kw_list,
        min_ref_papers=min_ref_papers,
        limit=limit,
        venue_type=vinfo["venue_type"],
    )

    tier_breakdown: dict[str, int] = {}
    for r in ranked:
        t = r.get("tier") or "Other"
        tier_breakdown[t] = tier_breakdown.get(t, 0) + 1

    return {
        "ok": True,
        "target_venue": target_venue,
        "venue_type": vinfo["venue_type"],
        "domain_keywords": kw_list,
        "sources_used": sources_used,
        "total_candidates_scanned": len(candidates),
        "tier_breakdown": tier_breakdown,
        "results": ranked,
    }


# ---------------------------------------------------------------------------
# Safe allowlisted PDF download + automatic arXiv/OpenAlex fallback resolution
# ---------------------------------------------------------------------------

def _is_public_ip_host(hostname: str) -> bool:
    if not hostname:
        return False
    low = hostname.lower()
    if low in ("localhost", "127.0.0.1", "::1"):
        return False
    try:
        ip = ipaddress.ip_address(low)
        return ip.is_global
    except ValueError:
        return True


def _is_allowed_pdf_url(url: str) -> bool:
    try:
        parsed = urllib.parse.urlparse((url or "").strip())
    except Exception:
        return False
    if parsed.scheme.lower() != "https":
        return False
    host = (parsed.hostname or "").lower()
    if host not in ALLOWED_PDF_HOSTS:
        return False
    if not _is_public_ip_host(host):
        return False
    # Reject backslash / dot-dot path traversal tricks in URL paths
    raw_path = parsed.path or ""
    if "\\" in raw_path or ".." in raw_path.split("/"):
        return False
    # Tighten raw.githubusercontent.com strictly to PMLR mlresearch proceedings
    if host == "raw.githubusercontent.com" and not posixpath.normpath(raw_path).startswith("/mlresearch/"):
        return False
    return True


_TUN_FAKE_IP_NET = ipaddress.ip_network("198.18.0.0/15")


def _verify_resolved_host_public(hostname: str) -> bool:
    """Reject loopback / link-local / metadata / private IPs for allowlisted hosts.

    Respects system HTTP(S) proxy configurations and RFC 2544 TUN fake-IP ranges
    (198.18.0.0/15, commonly used by local academic VPN/TUN proxies on Windows/macOS)
    since `hostname` has already passed the strict `ALLOWED_PDF_HOSTS` allowlist.
    """
    proxies = urllib.request.getproxies()
    if proxies.get("https") or proxies.get("http") or proxies.get("all"):
        return True
    try:
        infos = socket.getaddrinfo(hostname, 443, type=socket.SOCK_STREAM)
        for info in infos:
            addr = info[4][0]
            ip = ipaddress.ip_address(addr)
            if ip.version == 4 and ip in _TUN_FAKE_IP_NET:
                continue
            if ip.is_loopback or ip.is_link_local or ip.is_multicast or ip.is_unspecified or ip.is_private or ip.is_reserved:
                return False
        return bool(infos)
    except Exception:
        return False


class _SafeAcademicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        if not _is_allowed_pdf_url(resolved):
            raise ValueError(f"Blocked redirect to non-allowlisted host: {resolved}")
        host = (urllib.parse.urlparse(resolved).hostname or "").lower()
        if not _verify_resolved_host_public(host):
            raise ValueError(f"Blocked redirect to non-public IP for host: {host}")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _title_token_overlap(a: str, b: str) -> float:
    ta = {t for t in re.findall(r"[a-z0-9]+", (a or "").lower()) if len(t) >= 2}
    tb = {t for t in re.findall(r"[a-z0-9]+", (b or "").lower()) if len(t) >= 2}
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / max(len(ta), len(tb))


def resolve_arxiv_pdf_by_title(title: str) -> str:
    """Resolve an arXiv PDF URL strictly verifying high title similarity (>= 0.80)."""
    clean = re.sub(r"[^A-Za-z0-9:\-\s]+", " ", (title or "").strip())
    clean = re.sub(r"\s+", " ", clean).strip()
    if not clean:
        return ""
    # Try quoted exact title first, then top words
    queries = [f'ti:"{clean[:140]}"']
    words = [w for w in clean.split() if len(w) >= 3][:8]
    if len(words) >= 3:
        queries.append("all:" + " AND all:".join(words))

    ns = {"a": "http://www.w3.org/2005/Atom"}
    for q in queries:
        u = "https://export.arxiv.org/api/query?" + urllib.parse.urlencode({"search_query": q, "max_results": "5"})
        try:
            req = urllib.request.Request(u, headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(req, timeout=15) as r:
                root = ET.fromstring(r.read())
        except Exception:
            continue
        best_url = ""
        best_sim = 0.0
        for entry in root.findall("a:entry", ns):
            etitle = (entry.findtext("a:title", "", ns) or "").replace("\n", " ").strip()
            sim = _title_token_overlap(title, etitle)
            if sim > best_sim:
                eid = (entry.findtext("a:id", "", ns) or "").strip()
                m = re.search(r"arxiv\.org/abs/([0-9]+\.[0-9]+(?:v\d+)?|[a-z\-]+/\d+(?:v\d+)?)", eid)
                if m:
                    best_sim = sim
                    best_url = f"https://arxiv.org/pdf/{m.group(1)}.pdf"
        if best_url and best_sim >= 0.78:
            return best_url
    return ""


def resolve_openalex_pdf_by_title(title: str) -> str:
    """Resolve an open-access PDF URL via OpenAlex exact title search."""
    clean = re.sub(r"\s+", " ", (title or "").strip())
    if not clean:
        return ""
    u = "https://api.openalex.org/works?" + urllib.parse.urlencode({"search": clean[:160], "per-page": "5"})
    try:
        data = _http_get_json(u, timeout=15)
    except Exception:
        return ""
    for w in (data.get("results") or []):
        wtitle = str(w.get("title") or w.get("display_name") or "").strip()
        if _title_token_overlap(title, wtitle) >= 0.80:
            pdf = _extract_openalex_pdf_url(w)
            if pdf:
                return pdf
    return ""


def _download_pdf_bytes(url: str, timeout: int = 35) -> tuple[bytes, str]:
    """Download PDF bytes from an allowlisted HTTPS URL, validating `%PDF-` magic and 50 MiB cap."""
    if not _is_allowed_pdf_url(url):
        raise ValueError(f"URL host is not in academic PDF allowlist: {url}")
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    if not _verify_resolved_host_public(host):
        raise ValueError(f"Blocked non-public resolved IP for host: {host}")

    opener = urllib.request.build_opener(_SafeAcademicRedirectHandler())
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "Mozilla/5.0 (compatible; ChengmenPaperViewer/1.0)",
            "Accept": "application/pdf,*/*;q=0.8",
        },
    )
    with opener.open(req, timeout=timeout) as resp:
        final_url = resp.geturl()
        if not _is_allowed_pdf_url(final_url):
            raise ValueError(f"Final redirected URL is not allowlisted: {final_url}")
        chunks: list[bytes] = []
        total = 0
        while True:
            buf = resp.read(65536)
            if not buf:
                break
            total += len(buf)
            if total > MAX_PDF_BYTES:
                raise ValueError(f"PDF exceeds maximum size limit ({MAX_PDF_BYTES // (1024 * 1024)} MiB)")
            chunks.append(buf)
        data = b"".join(chunks)
    if len(data) < 1024 or not data[:5].startswith(b"%PDF-"):
        raise ValueError(f"Downloaded payload from {final_url} is not a valid PDF (missing %PDF- header)")
    return data, final_url


def build_ref_pdf_filename(paper: dict[str, Any]) -> str:
    venue_tok = _slugify(str(paper.get("venue") or "Ref").split()[0], max_len=14)
    yr = str(paper.get("year") or "")
    tier_tok = _slugify(str(paper.get("tier") or "Paper"), max_len=14)
    title_tok = _slugify(str(paper.get("title") or "paper"), max_len=46)
    parts = [p for p in (f"{venue_tok}{yr}" if yr and yr not in venue_tok else venue_tok, tier_tok, title_tok) if p]
    return "_".join(parts) + ".pdf"


def download_venue_ref_for(
    pdf_path: Path,
    paper: dict[str, Any],
    *,
    restrict_to_paper_dir: bool = False,
) -> dict[str, Any]:
    """Download one reference paper PDF into `<project_root>/ref_papers/` and register it in `venue_refs.json`."""
    if not isinstance(paper, dict):
        raise ValueError("Paper metadata must be a JSON object.")
    sp = _sanitize_paper_entry(paper)
    if not sp:
        raise ValueError("Paper entry requires at least a title.")

    pdf_p = Path(pdf_path).resolve()
    project_root = pdf_p.parent.resolve() if restrict_to_paper_dir else resolve_project_root(pdf_p)
    ref_dir = (project_root / "ref_papers").resolve() if restrict_to_paper_dir else resolve_ref_papers_dir(pdf_p)
    ref_dir.mkdir(parents=True, exist_ok=True)

    # Candidate URL waterfall:
    # 1. Explicit pdf_url (skip openreview.net/pdf if another direct PDF exists, or try and fall back)
    # 2. OpenAlex open-access PDF by exact title (returns PMLR/arXiv/publisher OA PDFs)
    # 3. arXiv exact-title PDF resolution
    cand_urls: list[str] = []
    raw_pdf_url = sp.get("pdf_url") or ""
    m_pmlr = re.match(r"^(https://proceedings\.mlr\.press/v\d+/([A-Za-z0-9_\-]+))\.html$", raw_pdf_url)
    if m_pmlr:
        raw_pdf_url = f"{m_pmlr.group(1)}/{m_pmlr.group(2)}.pdf"
    if raw_pdf_url and "openreview.net" not in raw_pdf_url.lower():
        cand_urls.append(raw_pdf_url)

    # Check if raw_pdf_url was explicitly disallowed -> fail fast if no title fallback is desired?
    # Wait: if the caller explicitly passes an unsafe URL (e.g., http:// or evil.com), reject immediately!
    if raw_pdf_url and not _is_allowed_pdf_url(raw_pdf_url):
        raise ValueError(f"Blocked disallowed PDF URL: {raw_pdf_url}")

    # Resolve fallback academic URLs lazily if primary fails
    errors: list[str] = []
    pdf_bytes: bytes | None = None
    used_url = ""

    def _try_url(u: str) -> bool:
        nonlocal pdf_bytes, used_url
        if not u:
            return False
        try:
            pdf_bytes, used_url = _download_pdf_bytes(u)
            return True
        except Exception as exc:
            errors.append(f"{u}: {exc}")
            return False

    for u in cand_urls:
        if _try_url(u):
            break

    if pdf_bytes is None:
        oa_pdf = resolve_openalex_pdf_by_title(sp["title"])
        if oa_pdf and oa_pdf not in cand_urls:
            _try_url(oa_pdf)

    if pdf_bytes is None:
        ax_pdf = resolve_arxiv_pdf_by_title(sp["title"])
        if ax_pdf and ax_pdf not in cand_urls:
            _try_url(ax_pdf)

    if pdf_bytes is None and raw_pdf_url and "openreview.net" in raw_pdf_url.lower():
        _try_url(raw_pdf_url)

    if pdf_bytes is None:
        raise RuntimeError(
            f"Unable to download verified PDF for '{sp['title']}'. Attempts: "
            + ("; ".join(errors[-3:]) if errors else "no open-access PDF URL found")
        )

    # Place file and upsert into venue_refs.json under lock to avoid filename collisions & lost updates
    with _VENUE_REFS_LOCK:
        cur = get_venue_refs_for(pdf_p, restrict_to_paper_dir=restrict_to_paper_dir)
        papers = list(cur.get("papers") or [])
        norm_k = _normalize_title_key(sp["title"])
        filename = build_ref_pdf_filename(sp)
        dest = (ref_dir / filename).resolve()
        if not _is_within(dest, ref_dir):
            raise ValueError("Resolved destination path escapes ref_papers directory.")
        cand_rel_low = dest.relative_to(project_root.resolve()).as_posix().lower()
        owned_by_same = any(
            (existing.get("id") == sp["id"] or _normalize_title_key(existing.get("title", "")) == norm_k)
            and Path(str(existing.get("local_path") or "")).as_posix().lower() == cand_rel_low
            for existing in papers
        )
        if dest.exists() and not owned_by_same:
            suffix_tag = re.sub(r"[^a-zA-Z0-9]", "", sp["id"])[-6:] or hashlib.sha1(sp["title"].encode("utf-8")).hexdigest()[:6]
            stem = dest.stem
            alt = (ref_dir / f"{stem}_{suffix_tag}.pdf").resolve()
            n_try = 2
            while alt.exists():
                alt = (ref_dir / f"{stem}_{suffix_tag}_{n_try}.pdf").resolve()
                n_try += 1
            if not _is_within(alt, ref_dir):
                raise ValueError("Resolved destination path escapes ref_papers directory.")
            dest = alt

        tmp = dest.parent / f".{dest.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            tmp.write_bytes(pdf_bytes)
            os.replace(tmp, dest)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

        rel_path = dest.relative_to(project_root.resolve()).as_posix()
        sp["local_path"] = rel_path
        sp["pdf_url"] = used_url or sp.get("pdf_url", "")
        sp["selected"] = True

        replaced = False
        for idx, existing in enumerate(papers):
            if existing.get("id") == sp["id"] or _normalize_title_key(existing.get("title", "")) == norm_k:
                merged = dict(existing)
                merged.update({k: v for k, v in sp.items() if v not in (None, "", [])})
                merged["local_path"] = rel_path
                merged["selected"] = True
                papers[idx] = merged
                replaced = True
                break
        if not replaced:
            papers.append(sp)

        updated = save_venue_refs_for(
            pdf_p,
            {**cur, "papers": papers},
            restrict_to_paper_dir=restrict_to_paper_dir,
        )
    return {
        "ok": True,
        "downloaded": {
            "id": sp["id"],
            "title": sp["title"],
            "tier": sp["tier"],
            "venue": sp["venue"],
            "pdf_url": used_url,
            "local_path": rel_path,
            "abs_path": str(dest),
            "size_kb": round(len(pdf_bytes) / 1024.0, 1),
        },
        "venue_refs": updated,
    }


def search_venue_refs_for(
    pdf_path: Path,
    target_venue: str = "",
    domain_keywords: list[str] | str | None = None,
    venue_type: str = "",
    limit: int = 24,
    *,
    restrict_to_paper_dir: bool = False,
) -> dict[str, Any]:
    """Search top-tier venue papers using current config defaults when parameters are omitted."""
    cur = get_venue_refs_for(pdf_path, restrict_to_paper_dir=restrict_to_paper_dir)
    tv = (target_venue or cur.get("target_venue") or "").strip()
    if not tv:
        raise ValueError("Please specify target_venue (e.g., 'ICML 2027' or 'IEEE TPAMI').")
    vt = (venue_type or cur.get("venue_type") or "").strip().lower()
    if isinstance(domain_keywords, str):
        kw = [k.strip() for k in re.split(r"[,;\n，；]+", domain_keywords) if k.strip()]
    elif isinstance(domain_keywords, list):
        kw = [str(k).strip() for k in domain_keywords if str(k).strip()]
    else:
        kw = list(cur.get("domain_keywords") or [])
    min_req = int(cur.get("min_ref_papers") or DEFAULT_MIN_REF_PAPERS)
    res = search_top_venue_papers(
        target_venue=tv,
        domain_keywords=kw,
        venue_type=vt,
        min_ref_papers=min_req,
        limit=max(1, min(40, int(limit or 24))),
    )
    # Mark candidates already downloaded in current library
    existing_keys = {
        _normalize_title_key(p.get("title", "")): p
        for p in (cur.get("papers") or [])
        if p.get("local_exists")
    }
    for item in res["results"]:
        ex = existing_keys.get(_normalize_title_key(item.get("title", "")))
        item["already_downloaded"] = bool(ex)
        if ex:
            item["local_path"] = ex.get("local_path", "")
    return res
