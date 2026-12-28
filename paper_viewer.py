"""
Bilingual Live Vector-SVG PDF Paper Viewer (中英双栏实时矢量论文预览器)
Reusable across any LaTeX paper project (ICML / NeurIPS / ICLR / ACL / IEEE / single- or two-column).

Usage:
    python paper_viewer.py --pdf "path/to/paper/main.pdf"
    python paper_viewer.py --pdf "path/to/main.pdf" --zh "path/to/main_zh.json" --port 8788
    python paper_viewer.py --paper-dir "path/to/paper_dir" --default "main.pdf" --port 8788
"""

from __future__ import annotations

import argparse
import base64
from collections import OrderedDict
import gzip
import http.server
import inspect
import json
import math
import mimetypes
import os
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

import pymupdf

for _stream in (sys.stdout, sys.stderr):
    try:
        if _stream is not None and hasattr(_stream, "reconfigure"):
            _stream.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))

from chengmen.frontend import load_page
import paper_lock
try:
    import paper_collab
except ImportError:
    paper_collab = None  # type: ignore[assignment]
try:
    import venue_refs
except ImportError:
    venue_refs = None  # type: ignore[assignment]
try:
    import paper_updater
except ImportError:
    paper_updater = None  # type: ignore[assignment]

# Runtime configuration populated in main()
PAPER_DIR: Path = Path.cwd()
DEFAULT_FILE: str = ""
EXPLICIT_ZH_PATH: Path | None = None
PORT: int = 8788
RENDER_SCALE: float = 2.8
MAX_POST_BODY_BYTES: int = 8 * 1024 * 1024  # 8 MiB (supports full .tex manuscript saves)
SESSION_TOKEN: str = secrets.token_urlsafe(32)
_HTTP_SERVER_REF: Any = None
_HTTP_UPDATER_INSTANCE: Any = None
_STANDALONE_INSTANCE_ID: str = secrets.token_hex(8)


def _rewrite_restart_args(raw_argv: list[str], bound_port: int) -> list[str]:
    """Preserve CLI args across standalone restart while replacing --port 0 with the actual bound port."""
    out: list[str] = []
    i = 0
    replaced = False
    while i < len(raw_argv):
        tok = raw_argv[i]
        if tok == "--port" and i + 1 < len(raw_argv):
            val = raw_argv[i + 1].strip()
            out.append("--port")
            out.append(str(bound_port) if val == "0" else val)
            replaced = True
            i += 2
            continue
        if tok.startswith("--port="):
            val = tok.split("=", 1)[1].strip()
            out.append(f"--port={bound_port}" if val == "0" else tok)
            replaced = True
            i += 1
            continue
        out.append(tok)
        i += 1
    if not replaced and bound_port:
        out.extend(["--port", str(bound_port)])
    return out


def _get_http_updater():
    global _HTTP_UPDATER_INSTANCE
    if paper_updater is None:
        raise RuntimeError("paper_updater module is unavailable")
    if _HTTP_UPDATER_INSTANCE is None:
        _HTTP_UPDATER_INSTANCE = paper_updater.PaperUpdater()
    return _HTTP_UPDATER_INSTANCE


class _LRUCache(OrderedDict):
    """Bounded LRU cache with optional total-byte cap and predicate eviction."""

    def __init__(
        self,
        max_items: int = 64,
        max_bytes: int | None = None,
        size_fn: Callable[[Any], int] | None = None,
    ):
        super().__init__()
        self.max_items = max(1, int(max_items))
        self.max_bytes = max_bytes
        self._size_fn = size_fn
        self._total_bytes = 0

    def _entry_size(self, value: Any) -> int:
        if self._size_fn is None:
            return 0
        try:
            return max(0, int(self._size_fn(value)))
        except Exception:
            return 0

    def get(self, key: Any, default: Any = None) -> Any:
        if key in self:
            self.move_to_end(key)
            return super().__getitem__(key)
        return default

    def __setitem__(self, key: Any, value: Any) -> None:
        if key in self:
            self._total_bytes -= self._entry_size(super().__getitem__(key))
            super().__delitem__(key)
        super().__setitem__(key, value)
        self._total_bytes += self._entry_size(value)
        self._enforce_limits()

    def __delitem__(self, key: Any) -> None:
        val = super().__getitem__(key)
        self._total_bytes -= self._entry_size(val)
        super().__delitem__(key)

    def clear(self) -> None:
        super().clear()
        self._total_bytes = 0

    def evict_where(self, predicate: Callable[[Any], bool]) -> None:
        for k in [k for k in list(self.keys()) if predicate(k)]:
            del self[k]

    def _enforce_limits(self) -> None:
        while len(self) > self.max_items:
            _, val = self.popitem(last=False)
            self._total_bytes -= self._entry_size(val)
        if self.max_bytes is not None:
            while len(self) > 1 and self._total_bytes > self.max_bytes:
                _, val = self.popitem(last=False)
                self._total_bytes -= self._entry_size(val)


_cache_lock = threading.Lock()
_mupdf_lock = threading.Lock()
_locks_io_lock = getattr(paper_lock, "_LOCK_IO_MUTEX", None) or threading.RLock()
_compile_locks_guard = threading.Lock()
_compile_locks: dict[str, threading.Lock] = {}


def _get_compile_lock(work_dir: Path) -> threading.Lock:
    key = os.path.normcase(str(Path(work_dir).resolve()))
    with _compile_locks_guard:
        lk = _compile_locks.get(key)
        if lk is None:
            lk = threading.Lock()
            _compile_locks[key] = lk
        return lk

_page_cache: _LRUCache = _LRUCache(max_items=96, max_bytes=128 * 1024 * 1024, size_fn=len)
_meta_cache: _LRUCache = _LRUCache(max_items=16)
_text_cache: _LRUCache = _LRUCache(max_items=16)
_region_cache: _LRUCache = _LRUCache(max_items=16)

ABBREVS = {
    "al.", "e.g.", "i.e.", "cf.", "vs.", "etc.", "fig.", "figs.", "tab.", "tabs.",
    "sec.", "secs.", "eq.", "eqs.", "app.", "ref.", "refs.", "corr.", "distr.",
    "mism.", "orig.", "sh.", "fwd.", "pp.", "tok.", "ms.", "no.", "vol.", "proc.",
}

# General academic bilingual hints for sentence-level alignment across paper domains
ZH_EN_HINTS = [
    ("摘要", "abstract"), ("引言", "introduction"), ("相关工作", "related work"),
    ("方法", "method"), ("框架", "framework"), ("模型", "model"),
    ("实验", "experiment"), ("消融", "ablation"), ("基线", "baseline"),
    ("结论", "conclusion"), ("局限", "limitation"), ("附录", "appendix"),
    ("数据集", "dataset"), ("基准", "benchmark"), ("准确率", "accuracy"),
    ("训练", "training"), ("推理", "inference"), ("延迟", "latency"),
    ("吞吐", "throughput"), ("内存", "memory"), ("显著", "significant"),
    ("置信区间", "ci"), ("对照", "control"), ("评估", "evaluat"),
    ("定理", "theorem"), ("引理", "lemma"), ("命题", "proposition"),
    ("证明", "proof"), ("公式", "equation"), ("算法", "algorithm"),
    ("表格", "table"), ("图表", "figure"), ("参数", "parameter"),
    ("梯度", "gradient"), ("损失", "loss"), ("优化", "optimiz"),
    ("解码", "decod"), ("编码", "encod"), ("注意力", "attention"),
    ("复杂度", "complexity"), ("泛化", "generaliz"), ("鲁棒", "robust"),
]

_STANDARD_HEADINGS = {
    "abstract", "references", "acknowledgments", "acknowledgements",
    "impact statement", "broader impact", "ethics statement",
    "reproducibility statement", "limitations", "appendix", "conclusion",
}

_ZH_SENT_RE = re.compile(r'[^\n。！？!?]+(?:[。！？!?]+[」”’）\)\]]*)?|\n+')


def split_zh_tokens(text: str) -> tuple[list[dict], list[str]]:
    if not text:
        return [], []
    tokens: list[dict] = []
    cleans: list[str] = []
    for raw_tok in _ZH_SENT_RE.findall(text):
        cleaned = raw_tok.strip()
        if cleaned:
            s_idx = len(cleans)
            cleans.append(cleaned)
            tokens.append({"t": raw_tok, "s": s_idx})
        else:
            tokens.append({"t": raw_tok, "s": None})
    return tokens, cleans


def _is_heading_words(ws: list[tuple]) -> bool:
    if not ws:
        return False
    line_set = {(w[0], w[6], w[7]) for w in ws}
    txt = " ".join(w[5] for w in ws).strip()
    if len(line_set) <= 2 and len(txt) < 96:
        if re.match(r'^(\d+(\.\d+)*\.?|[A-Z]\.)\s+[A-Z]', txt) or txt.lower() in _STANDARD_HEADINGS:
            return True
    return False


def _split_en_blocks_to_sentences(
    item_blocks: list[tuple[int, int]],
    words_by_page_bno: dict[tuple[int, int], list[tuple]],
    page_dims: list[tuple[float, float]],
    keep_first_heading: bool = False,
    bold_leads: set[tuple[int, int]] | None = None,
) -> list[dict]:
    blocks: list[list[tuple]] = []
    for p_idx, bno in item_blocks:
        wlist = words_by_page_bno.get((p_idx, bno))
        if wlist:
            blocks.append(wlist)
    if not blocks:
        return []

    has_body = any(not _is_heading_words(ws) for ws in blocks)
    raw_sents: list[dict] = []
    cur_words: list[tuple] = []

    def flush():
        nonlocal cur_words
        if not cur_words:
            return
        txt = re.sub(r'(\w)-\s+(\w)', r'\1\2', " ".join(w[5] for w in cur_words))
        line_groups: dict[tuple[int, int, int], list[float]] = {}
        line_order: list[tuple[int, int, int]] = []
        for (p_idx, wx0, wy0, wx1, wy1, _wstr, bno, lno, _wno) in cur_words:
            lk = (p_idx, bno, lno)
            if lk not in line_groups:
                line_groups[lk] = [wx0, wy0, wx1, wy1]
                line_order.append(lk)
            else:
                g = line_groups[lk]
                g[0] = min(g[0], wx0)
                g[1] = min(g[1], wy0)
                g[2] = max(g[2], wx1)
                g[3] = max(g[3], wy1)
        rects = []
        for lk in line_order:
            p_idx = lk[0]
            pw, ph = page_dims[p_idx]
            x0, y0, x1, y1 = line_groups[lk]
            rects.append({
                "page": p_idx + 1,
                "rect": [
                    round(max(0.0, (x0 - 1.5) / pw), 4),
                    round(max(0.0, (y0 - 1.2) / ph), 4),
                    round(min(1.0, (x1 + 1.5) / pw), 4),
                    round(min(1.0, (y1 + 1.2) / ph), 4),
                ],
            })
        raw_sents.append({"text": txt, "rects": rects})
        cur_words = []

    for bi, ws in enumerate(blocks):
        if has_body and _is_heading_words(ws):
            if keep_first_heading and bi == 0:
                cur_words.extend(ws)
                flush()
            continue
        for idx, w in enumerate(ws):
            cur_words.append(w)
            wstr = w[5]
            w_clean = wstr.rstrip('”"\')]}')
            if not w_clean or w_clean in (".", "..", "...") or w_clean[-1] not in ".?!":
                continue
            if w_clean.lower() in ABBREVS:
                continue
            if re.match(r'^(\d+(\.\d+)*|[a-zA-Z])\.$', w_clean):
                if len(cur_words) <= 2:
                    continue
                prev_w = cur_words[-2][5].lower().lstrip('([{"“')
                if prev_w in ("figure", "fig.", "table", "tab.", "section", "sec.", "appendix", "equation", "eq."):
                    continue
            # Merge run-in bold paragraph title (e.g. "Circular evaluation.", "Models."),
            # sub-item lead-in (e.g. "(i) Candidate alignment."), or theorem/proposition heading
            # (e.g. "Theorem 3.1 (Spherical Alignment and Recovery).") with its first sentence
            if w_clean.endswith(".") and idx + 1 < len(ws):
                first_raw = cur_words[0][5].lower() if cur_words else ""
                first_tok = first_raw.lstrip('([{"“')
                is_enum_leadin = bool(re.match(r'^\((?:i{1,3}|iv|v|vi|[a-e]|\d)\)$', first_raw))
                # A short declarative sentence is not necessarily a run-in heading.
                bold_heading = idx < 5 and bold_leads and (w[0], w[6]) in bold_leads
                if len(cur_words) <= 5 and (bold_heading or is_enum_leadin):
                    continue
                if len(cur_words) <= 12 and first_tok in (
                    "theorem", "proposition", "lemma", "corollary", "definition",
                    "assumption", "remark", "claim", "conjecture", "example",
                ):
                    continue
            nxt = ws[idx + 1][5] if idx + 1 < len(ws) else None
            if nxt is not None:
                if not re.match(r'^\((?:i{1,3}|iv|v|vi|[a-e]|\d)\)$', nxt.lower()):
                    nxt_c = nxt.lstrip('(“"[\'')
                    if nxt_c and (nxt_c[0].islower() or nxt_c.startswith(".")):
                        continue
            flush()
    flush()
    return raw_sents


def _extract_anchors(s: str) -> tuple[set[str], set[str]]:
    s_low = s.lower().replace(",", "")
    nums = set(re.findall(r'\d+(?:\.\d+)?', s_low))
    words = set(re.findall(r'[a-z][a-z0-9\-]{1,}', s_low))
    stop = {
        "the", "and", "for", "with", "that", "this", "from", "are", "was", "were",
        "into", "over", "only", "than", "when", "where", "which", "have", "has",
        "had", "its", "our", "can", "all", "both", "each", "more", "most", "such",
        "very", "also", "under", "after", "before", "between", "across", "using",
        "used", "uses",
    }
    return nums, (words - stop)


def _sent_sim(zh_clean: str, en_text: str, zk_pos: float, em_pos: float) -> float:
    pos_score = max(0.0, 1.0 - 1.6 * abs(zk_pos - em_pos))
    z_nums, z_words = _extract_anchors(zh_clean)
    e_nums, e_words = _extract_anchors(en_text)
    num_hit = len(z_nums & e_nums)
    word_hit = len(z_words & e_words)
    en_low = en_text.lower()
    hint_hit = sum(1 for zh_kw, en_kw in ZH_EN_HINTS if zh_kw in zh_clean and en_kw in en_low)
    q_zh = ("？" in zh_clean or "?" in zh_clean)
    q_en = ("?" in en_text)
    q_bonus = 0.9 if (q_zh and q_en) else (-0.35 if q_zh != q_en else 0.0)
    z_enums = set(re.findall(r'\((?:i{1,3}|iv|v|vi|[a-e]|\d)\)', zh_clean.lower()))
    e_enums = set(re.findall(r'\((?:i{1,3}|iv|v|vi|[a-e]|\d)\)', en_low))
    enum_bonus = 0.0
    if z_enums and e_enums:
        inter = z_enums & e_enums
        if z_enums == e_enums:
            enum_bonus = 1.8
        elif inter:
            enum_bonus = 1.2 * (len(inter) / len(z_enums | e_enums)) - 0.85 * len(z_enums ^ e_enums)
        else:
            enum_bonus = -1.2
    elif z_enums or e_enums:
        enum_bonus = -0.85
    len_ratio = min(len(zh_clean) * 2.5, max(1, len(en_text))) / max(len(zh_clean) * 2.5, max(1, len(en_text)), 1.0)
    return (
        pos_score
        + 0.85 * min(3, num_hit)
        + 0.40 * min(3, word_hit)
        + 0.35 * min(3, hint_hit)
        + 0.30 * len_ratio
        + q_bonus
        + enum_bonus
    )


def _align_zh_en(zh_cleans: list[str], en_texts: list[str]) -> list[list[int]]:
    K, M = len(zh_cleans), len(en_texts)
    if K == 0 or M == 0:
        return [[] for _ in range(K)]
    if K == 1:
        return [list(range(M))]
    if M == 1:
        return [[0] for _ in range(K)]

    NEG = -1e9
    dp = [[NEG] * (M + 1) for _ in range(K + 1)]
    back: list[list[tuple[int, int] | None]] = [[None] * (M + 1) for _ in range(K + 1)]
    dp[0][0] = 0.0

    max_step = min(8, max(3, int(math.ceil(max(M / K, K / M))) + 1))
    transitions: list[tuple[int, int]] = [(1, 1)]
    for d in range(2, max_step + 1):
        transitions.append((1, d))
        transitions.append((d, 1))

    for i in range(K + 1):
        for j in range(M + 1):
            if dp[i][j] <= NEG / 2:
                continue
            for di, dj in transitions:
                ni, nj = i + di, j + dj
                if ni > K or nj > M:
                    continue
                zc = " ".join(zh_cleans[i:ni])
                et = " ".join(en_texts[j:nj])
                sim = _sent_sim(zc, et, ((i + ni) / 2.0) / K, ((j + nj) / 2.0) / M)
                sc = sim * ((di + dj) / 2.0) - 1.15 * ((di - 1) + (dj - 1))
                if dp[i][j] + sc > dp[ni][nj]:
                    dp[ni][nj] = dp[i][j] + sc
                    back[ni][nj] = (i, j)

    if back[K][M] is None:
        if M >= K:
            fallback: list[list[int]] = []
            for z in range(K):
                lo = int(z * M / K)
                hi = int((z + 1) * M / K)
                if hi <= lo:
                    hi = min(M, lo + 1)
                fallback.append(list(range(lo, hi)))
            return fallback
        return [[min(M - 1, int(z * M / K))] for z in range(K)]

    mapping: list[list[int]] = [[] for _ in range(K)]
    ci, cj = K, M
    while ci > 0 or cj > 0:
        step = back[ci][cj]
        if step is None:
            break
        pi, pj = step
        es = list(range(pj, cj))
        for z_idx in range(pi, ci):
            mapping[z_idx].extend(es)
        ci, cj = pi, pj

    for z_idx in range(K):
        if not mapping[z_idx]:
            mapping[z_idx] = [min(range(M), key=lambda m: abs((z_idx + 0.5) / K - (m + 0.5) / M))]
    return mapping


def _norm(text: str) -> str:
    s = text.lower()
    s = s.replace("\u2013", "-").replace("\u2014", "-").replace("\u2212", "-")
    s = s.replace("\u2018", "'").replace("\u2019", "'").replace("\u201c", '"').replace("\u201d", '"')
    s = re.sub(r"[-\u00ad]\s+", "", s)
    s = s.replace("\u00ad", "")
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def _safe_str(val: Any) -> str:
    if val is None:
        return ""
    return val if isinstance(val, str) else str(val)


def _item_anchor_phrase(item: dict) -> str:
    anc = _safe_str(item.get("anchor")).strip()
    if anc:
        return _norm(anc)
    prev = _safe_str(item.get("en_preview")).strip()
    prev = re.sub(r"\\section\{([^}]*)\}", r"\1", prev)
    prev = re.sub(r"\[TODO[^\]]*\]", "", prev)
    words = _norm(prev).split()
    return " ".join(words[:7])


def _merge_rects_by_column(rects: list[tuple[float, float, float, float]], page_w: float) -> list[list[float]]:
    if not rects:
        return []
    mid = page_w / 2.0
    buckets: dict[str, list[tuple[float, float, float, float]]] = {"full": [], "left": [], "right": []}
    for x0, y0, x1, y1 in rects:
        if x0 < mid - 60 and x1 > mid + 60:
            buckets["full"].append((x0, y0, x1, y1))
        elif (x0 + x1) / 2.0 < mid:
            buckets["left"].append((x0, y0, x1, y1))
        else:
            buckets["right"].append((x0, y0, x1, y1))

    merged: list[list[float]] = []
    for grp in buckets.values():
        if not grp:
            continue
        grp.sort(key=lambda r: r[1])
        cur = list(grp[0])
        for r in grp[1:]:
            if r[1] <= cur[3] + 28:
                cur[0] = min(cur[0], r[0])
                cur[1] = min(cur[1], r[1])
                cur[2] = max(cur[2], r[2])
                cur[3] = max(cur[3], r[3])
            else:
                merged.append(cur)
                cur = list(r)
        merged.append(cur)
    return merged


def _estimate_body_left_x(words_or_spans: list[tuple[float, str]], pw: float) -> float | None:
    """Estimate left margin x0 of main body text so genuine body/table digits are never stripped."""
    xs = sorted(
        x0 for x0, txt in words_or_spans
        if pw * 0.055 <= x0 <= pw * 0.45 and re.search(r"[A-Za-z]{2}", txt)
    )
    if len(xs) < 4:
        return None
    return xs[len(xs) // 20]


def _is_margin_line_number(
    x0: float,
    x1: float,
    txt: str,
    pw: float,
    body_left_x: float | None = None,
) -> bool:
    tokens = str(txt or "").split()
    if not tokens or not all(t.isdigit() and len(t) <= 4 for t in tokens):
        return False
    if x1 - x0 >= 36:
        return False
    if body_left_x is not None:
        return x1 <= body_left_x - 3.5
    return x1 < pw * 0.080


def _read_pdf_snapshot(path: Path) -> tuple[bytes, float, int, int, bool]:
    """Atomically snapshot PDF bytes and verify stat stability against live LaTeX recompilation."""
    data = b""
    st2 = path.stat()
    for attempt in range(3):
        st1 = path.stat()
        data = path.read_bytes()
        st2 = path.stat()
        if (
            st1.st_mtime_ns == st2.st_mtime_ns
            and st1.st_size == st2.st_size
            and len(data) == st2.st_size
            and data
            and b"%%EOF" in data[-4096:]
        ):
            return data, st2.st_mtime, st2.st_mtime_ns, st2.st_size, True
        if attempt < 2:
            time.sleep(0.02)
    if not data:
        raise ValueError("PDF 正在写入或为空，请等待编译结束后重试")
    if st1.st_mtime_ns != st2.st_mtime_ns or st1.st_size != st2.st_size or len(data) != st2.st_size:
        raise ValueError("PDF 正在更新，请稍后重试")
    # Permit legacy PDFs with missing EOF markers, without caching a partial read.
    return data, st2.st_mtime, st2.st_mtime_ns, len(data), False


_FOOTNOTE_NOTICE_RE = re.compile(
    r"^(?:"
    r"preliminary\s+work\b|"
    r"under\s+review\b|"
    r"preprint\b|"
    r"proceedings\s+of\b|"
    r"published\s+as\s+a\s+conference\b|"
    r"correspondence\s+to\b|"
    r"copyright\b|"
    r"\*?\s*equal\s+contribution\b|"
    r"\d+\s*(?:anonymous\s+institution|department\s+of|university\s+of|institute\s+of)"
    r")"
)


def _filter_column_footnotes(
    col_blks: list[tuple[float, float, float, float, str, str, int, float]],
    col_rules: list[tuple[float, float, float]],
    ph: float,
    body_fs: float,
    prose_anchors: list[tuple[str, str]],
) -> list[tuple[float, float, float, float, str, str, int, float]]:
    """Strip bottom-of-column LaTeX footnotes (via footnote rule or conference notice fallback)
    so cross-column paragraphs never absorb footnote text mid-sentence."""
    if not col_blks:
        return col_blks

    def _matches_anchor(ntxt: str) -> bool:
        for _pid, panc in prose_anchors:
            if not panc:
                continue
            if ntxt.startswith(panc) or (len(panc) >= 12 and panc in ntxt):
                return True
        return False

    def _estimate_local_prose_fs(blks: list[tuple[float, float, float, float, str, str, int, float]]) -> float:
        # Use substantial prose blocks in this column (avoiding appendix-wide table skew on body_fs)
        long_fs = sorted(b[7] for b in blks if b[7] > 0.0 and len(b[4].strip()) >= 40)
        if long_fs:
            return long_fs[len(long_fs) // 2]
        any_fs = sorted(b[7] for b in blks if b[7] > 0.0)
        if any_fs:
            return any_fs[len(any_fs) // 2]
        return body_fs

    upper_blks = [b for b in col_blks if b[1] < ph * 0.78]
    ref_fs = max(body_fs, _estimate_local_prose_fs(upper_blks or col_blks))
    fn_max_fs = ref_fs - 0.45
    body_x0s = [b[0] for b in col_blks if b[7] >= fn_max_fs]
    col_left_x = min(body_x0s) if body_x0s else min(b[0] for b in col_blks)

    # 1. Geometric LaTeX \footnoterule detection: isolated left-aligned short horizontal rule
    #    in the lower half of the column where every block below it has footnote font size.
    cand_rules = [
        (rx0, rx1, ry)
        for (rx0, rx1, ry) in col_rules
        if abs(rx0 - col_left_x) <= 14.0
        and sum(1 for (_ox0, _ox1, oy) in col_rules if abs(oy - ry) <= 3.0) == 1
    ]
    cand_rules.sort(key=lambda r: r[2])

    kept = list(col_blks)
    for _rx0, _rx1, ry in cand_rules:
        below = [b for b in kept if b[1] >= ry - 2.0]
        if not below:
            continue
        above = [b for b in kept if b[1] < ry - 2.0]
        rule_ref_fs = max(body_fs, _estimate_local_prose_fs(above) if above else ref_fs)
        rule_fn_max_fs = rule_ref_fs - 0.45
        if all(0.0 < b[7] <= rule_fn_max_fs and not _matches_anchor(b[5]) for b in below):
            kept = above
            break

    # 2. Fallback for rule-less conference copyright / affiliation / correspondence footnotes
    #    sitting at the very bottom of the column.
    while kept:
        b = kept[-1]
        if (
            b[1] >= ph * 0.78
            and 0.0 < b[7] <= fn_max_fs
            and not _matches_anchor(b[5])
            and _FOOTNOTE_NOTICE_RE.match(b[5])
        ):
            kept.pop()
        else:
            break

    return kept


def _parse_manual_sent_align(manual_align: Any, n_zh: int, n_en: int) -> list[list[int]] | None:
    if not isinstance(manual_align, list) or len(manual_align) != n_zh:
        return None
    out: list[list[int]] = []
    seen_en: set[int] = set()
    for grp in manual_align:
        if not isinstance(grp, list):
            return None
        row: list[int] = []
        for m in grp:
            if isinstance(m, bool) or (isinstance(m, float) and not m.is_integer()):
                return None
            try:
                mi = int(m)
            except (TypeError, ValueError):
                return None
            if 0 <= mi < n_en:
                row.append(mi)
                seen_en.add(mi)
            else:
                return None
        if n_en > 0 and not row:
            return None
        out.append(row)
    if len(seen_en) != n_en:
        return None
    return out


_FLOAT_FIG_ANCHOR_RE = re.compile(r"^(?:figure|fig\.)\s+[A-Z]?\.?\d+(?:\.\d+)*[a-z]?\s*(?:[.:]|$)", re.I)
_FLOAT_TAB_ANCHOR_RE = re.compile(r"^(?:table|tab\.)\s+[A-Z]?\.?\d+(?:\.\d+)*[a-z]?\s*(?:[.:]|$)", re.I)


def _infer_item_kind(it: dict) -> str:
    raw = _safe_str(it.get("kind")).strip().lower()
    if raw:
        return raw
    anc = _safe_str(it.get("anchor")).strip()
    if _FLOAT_FIG_ANCHOR_RE.match(anc):
        return "figure"
    if _FLOAT_TAB_ANCHOR_RE.match(anc):
        return "table"
    return ""


_PARA_END_CHARS = frozenset(".?!:;)]}\u201d\"'\u3002\uff01\uff1f\uff1a\uff1b")
_BULLET_START_RE = re.compile(
    r"^(?:[\u2022\u2219\uf0b7\u25aa\u25e6\u2023\u25cf\u25cb\u25b8\u25b9\u2043\u27a2\u00b7\u2013\u2014*]|-\s+|\([0-9a-zivxlcdm]{1,4}\)\s+|\d{1,2}\.\s+)",
    re.IGNORECASE,
)
_ROMAN_HEADING_RAW_RE = re.compile(r"^(?:[IVXLCDM]+(?:-[A-Z0-9]+)?\.|[IVXLCDM]{2,}\.?)\s+\S")
_ENV_OR_APPENDIX_HEADING_RE = re.compile(
    r"^(?:appendix\s+[a-z0-9]+(?:\.\d+)*[:.\s]|(?:theorem|lemma|proposition|corollary|definition|remark|assumption|claim|example|proof|algorithm|problem|observation)\b)"
)
_CJK_HEADING_RAW_RE = re.compile(r"^(?:第[一二三四五六七八九十百0-9]+[章节部分条]|[一二三四五六七八九十]+[、.．]|附\s*录)")
_LINE_STYLE_BOLD_LEAD = 1
_LINE_STYLE_ALL_BOLD = 2


def _span_is_bold(span: dict) -> bool:
    try:
        if int(span.get("flags", 0)) & 16:
            return True
    except Exception:
        pass
    font = str(span.get("font") or "").lower()
    if not font:
        return False
    return (
        "bold" in font
        or "demi" in font
        or "semibold" in font
        or "heavy" in font
        or "black" in font
        or bool(re.search(r"(?:^|[-_+])(?:bx|bf|sb|bd|cmbx|nimbusromno9l-medi|lmbx)\d*", font))
    )


def _find_anchor_line_in_block(
    line_texts: list[str],
    panc: str,
    min_li: int = 0,
) -> tuple[int, int] | None:
    """Locate the first line index >= min_li where normalized anchor `panc` begins,
    returning `(line_idx, local_offset_in_line)` in O(log L) _norm calls while
    preserving cross-line hyphenation."""
    if not line_texts or not panc:
        return None
    n_lines = len(line_texts)
    start_li = max(0, int(min_li))
    if start_li >= n_lines:
        return None
    tail_min = _norm("\n".join(line_texts[start_li:]) + "\n")
    pos_all = tail_min.find(panc)
    if pos_all < 0:
        return None
    total_len = len(tail_min)
    # offset_start(i) = total_len - len(_norm("\n".join(line_texts[i:]) + "\n")) is monotonically non-decreasing.
    lo, hi = start_li, n_lines - 1
    best_i = start_li
    best_off = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if mid == start_li:
            off = 0
        else:
            off = max(0, total_len - len(_norm("\n".join(line_texts[mid:]) + "\n")))
        if off <= pos_all:
            best_i = mid
            best_off = off
            lo = mid + 1
        else:
            hi = mid - 1
    return (best_i, max(0, pos_all - best_off))


def _line_style_flags(ln: tuple) -> int:
    return int(ln[6]) if len(ln) > 6 else 0


def _median_line_gap(lines: list[tuple]) -> float:
    gaps = [
        lines[i][1] - lines[i - 1][3]
        for i in range(1, len(lines))
        if lines[i][4].strip() and lines[i - 1][4].strip()
    ]
    if not gaps:
        return 0.0
    gaps.sort()
    return gaps[len(gaps) // 2]


def _is_clean_paragraph_break(
    lines: list[tuple],
    split_li: int,
    local_pos: int,
) -> bool:
    """Return True when `split_li > 0` looks like a genuine paragraph/item start rather than
    a mid-sentence wrapped continuation line."""
    if split_li <= 0 or split_li >= len(lines) or local_pos > 64:
        return False
    prev_idx = split_li - 1
    while prev_idx >= 0 and not lines[prev_idx][4].strip():
        prev_idx -= 1
    if prev_idx < 0:
        return False
    prev_raw = lines[prev_idx][4].rstrip()
    if prev_raw.endswith(("-", "\u00ad")):
        return False

    cur_raw = lines[split_li][4].lstrip()
    if not cur_raw:
        return False
    if cur_raw[0].islower() and not (local_pos == 0 and prev_raw[-1] in _PARA_END_CHARS):
        return False

    blk_x0 = min(ln[0] for ln in lines if ln[4].strip())
    blk_x1 = max(ln[2] for ln in lines if ln[4].strip())
    prev_is_short = lines[prev_idx][2] < blk_x1 - 24.0
    if prev_is_short:
        return True

    # Full-width preceding line: punctuation alone is NOT sufficient (natural wrapped sentences
    # frequently end at the right margin with `.` or `[12].`). Require an explicit structural
    # paragraph-start cue on `split_li`.
    if prev_raw[-1] not in _PARA_END_CHARS:
        return False

    has_bullet = bool(_BULLET_START_RE.match(cur_raw))
    has_colon_intro = prev_raw[-1] in (":", "\uff1a")
    has_indent = lines[split_li][0] > blk_x0 + 6.0
    med_gap = _median_line_gap(lines)
    has_vgap = (lines[split_li][1] - lines[prev_idx][3]) > (med_gap + 1.5)
    cur_flags = _line_style_flags(lines[split_li])
    prev_flags = _line_style_flags(lines[prev_idx])
    has_bold_runin = bool(
        (cur_flags & _LINE_STYLE_BOLD_LEAD)
        and not (prev_flags & _LINE_STYLE_ALL_BOLD)
        and local_pos <= 4
    )
    return has_bullet or has_colon_intro or has_indent or has_vgap or has_bold_runin


def _is_clean_leading_split(
    lines: list[tuple],
    split_li: int,
    local_pos: int,
    body_fs: float,
    sec_heading_re: re.Pattern[str],
    *,
    require_continuation_cue: bool = False,
) -> bool:
    """Return True when lines[0:split_li] represent a genuine preceding paragraph/continuation
    (not a section/standard/Roman/theorem/bold/unnumbered heading or mid-sentence wrap)
    that should be split from lines[split_li:]."""
    if not _is_clean_paragraph_break(lines, split_li, local_pos):
        return False
    pre_lines = [ln for ln in lines[:split_li] if ln[4].strip()]
    if not pre_lines:
        return False
    pre_txt = "\n".join(ln[4] for ln in pre_lines)
    pre_raw_stripped = pre_txt.strip()
    pre_ntxt = _norm(pre_txt)
    if not pre_ntxt:
        return False

    w_sum = 0.0
    c_sum = 0
    all_bold = True
    for ln in pre_lines:
        n_ch = len(ln[4].strip())
        if n_ch > 0:
            if ln[5] > 0.0:
                w_sum += ln[5] * n_ch
                c_sum += n_ch
            if not (_line_style_flags(ln) & _LINE_STYLE_ALL_BOLD):
                all_bold = False
    pre_fs = (w_sum / c_sum) if c_sum > 0 else 0.0

    # Keep merged section/subsection/Roman/theorem/appendix/CJK/bold/unnumbered headings attached
    if len(pre_ntxt) <= 110 and (
        pre_ntxt in _STANDARD_HEADINGS
        or bool(sec_heading_re.match(pre_ntxt))
        or bool(_ROMAN_HEADING_RAW_RE.match(pre_raw_stripped))
        or bool(_ENV_OR_APPENDIX_HEADING_RE.match(pre_ntxt))
        or bool(_CJK_HEADING_RAW_RE.match(pre_raw_stripped))
        or (pre_fs > 0.0 and pre_fs >= body_fs + 0.45)
        or (all_bold and len(pre_lines) <= 2)
    ):
        return False

    # A single short non-sentence title-case line without terminal punctuation is an unnumbered heading
    last_pre_raw = pre_lines[-1][4].rstrip()
    if (
        len(pre_lines) == 1
        and len(pre_ntxt) <= 64
        and last_pre_raw[-1] not in _PARA_END_CHARS
        and pre_raw_stripped[0].isupper()
    ):
        return False

    if require_continuation_cue:
        # In Pass 1 (Tier-1 anchor within first 64 chars of an unclaimed block), only split off
        # leading line(s) when there is positive evidence they are a prior paragraph/continuation
        # rather than sentence 1 of the same paragraph.
        cur_raw = lines[split_li][4].lstrip()
        blk_x0 = min(ln[0] for ln in lines if ln[4].strip())
        med_gap = _median_line_gap(lines)
        prev_idx = split_li - 1
        while prev_idx >= 0 and not lines[prev_idx][4].strip():
            prev_idx -= 1
        starts_mid_sentence = bool(pre_raw_stripped and pre_raw_stripped[0].islower())
        cur_is_bullet = bool(_BULLET_START_RE.match(cur_raw))
        cur_is_indented = lines[split_li][0] > blk_x0 + 6.0
        cur_has_vgap = prev_idx >= 0 and (lines[split_li][1] - lines[prev_idx][3]) > (med_gap + 1.5)
        cur_has_bold_lead = bool(
            (_line_style_flags(lines[split_li]) & _LINE_STYLE_BOLD_LEAD)
            and not all_bold
            and local_pos <= 4
        )
        if not (starts_mid_sentence or cur_is_bullet or cur_is_indented or cur_has_vgap or cur_has_bold_lead):
            return False

    return True


def build_regions(
    pdf_path: Path,
    pdf_mtime: float,
    zh_mtime: float,
    items: list[dict],
    pdf_cache_ver: tuple[int, int] | None = None,
    zh_cache_ver: tuple[str, int] | None = None,
) -> tuple[list[dict], dict[str, dict]]:
    resolved_pdf = Path(pdf_path).resolve()
    pdf_key = str(resolved_pdf)
    if pdf_cache_ver is None:
        st = resolved_pdf.stat()
        pdf_cache_ver = (st.st_mtime_ns, st.st_size)
    if zh_cache_ver is None:
        # Direct callers can supply new anchors without touching a companion file.
        zh_cache_ver = (json.dumps(items, ensure_ascii=False, sort_keys=True), 0)
    key = (pdf_key, pdf_cache_ver, zh_mtime, zh_cache_ver)
    with _cache_lock:
        cached = _region_cache.get(key)
        if cached is not None:
            return cached

    pdf_bytes, _, snap_ns, snap_size, stable = _read_pdf_snapshot(resolved_pdf)
    key = (pdf_key, (snap_ns, snap_size), zh_mtime, zh_cache_ver)

    with _mupdf_lock:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            float_items = [it for it in items if _infer_item_kind(it) in ("figure", "table")]
            prose_items = [it for it in items if _infer_item_kind(it) not in ("figure", "table")]

            prose_anchors = [(it["id"], _item_anchor_phrase(it)) for it in prose_items]
            float_anchors = [(it["id"], _infer_item_kind(it), _item_anchor_phrase(it)) for it in float_items]

            page_dims: list[tuple[float, float]] = []
            raw_blocks_per_page: list[list[tuple[float, float, float, float, str, str, int, float]]] = []
            hrules_per_page: list[list[tuple[float, float, float]]] = []
            framed_boxes_per_page: list[list[tuple[float, float, float, float]]] = []
            words_by_page_bno: dict[tuple[int, int], list[tuple]] = {}
            block_lines_by_page_bno: dict[tuple[int, int], list[tuple[float, float, float, float, str, float, int]]] = {}
            next_synth_bno_per_page: list[int] = []
            body_fs_samples: list[float] = []

            for p_idx, page in enumerate(doc):
                pw = float(page.rect.width) or 1.0
                ph = float(page.rect.height) or 1.0
                page_dims.append((pw, ph))

                hrules: list[tuple[float, float, float]] = []
                raw_fboxes: list[tuple[float, float, float, float]] = []
                try:
                    for drw in page.get_drawings():
                        rr = drw.get("rect")
                        if rr is None:
                            continue
                        rw = float(rr.width)
                        rh = float(rr.height)
                        ry0 = float(rr.y0)
                        if rh <= 2.5 and 24.0 <= rw <= pw * 0.45 and ph * 0.50 <= ry0 <= ph * 0.915:
                            hrules.append((float(rr.x0), float(rr.x1), ry0))
                        elif rw >= pw * 0.28 and 36.0 <= rh <= ph * 0.82:
                            fill = drw.get("fill")
                            stroke = drw.get("color")
                            has_tinted_fill = bool(
                                isinstance(fill, (tuple, list))
                                and len(fill) >= 3
                                and any(float(c) < 0.992 for c in fill[:3])
                            )
                            if stroke is not None or has_tinted_fill:
                                raw_fboxes.append((float(rr.x0), ry0, float(rr.x1), float(rr.y1)))
                except Exception:
                    hrules = []
                    raw_fboxes = []
                hrules_per_page.append(hrules)
                # Collapse concentric border + inner-fill drawing pairs (e.g. tcolorbox/mdframed)
                dedup_fboxes: list[tuple[float, float, float, float]] = []
                raw_fboxes.sort(key=lambda r: (r[2] - r[0]) * (r[3] - r[1]), reverse=True)
                for fb in raw_fboxes:
                    if any(
                        fb[0] >= ex[0] - 8.0 and fb[1] >= ex[1] - 8.0
                        and fb[2] <= ex[2] + 8.0 and fb[3] <= ex[3] + 8.0
                        for ex in dedup_fboxes
                    ):
                        continue
                    dedup_fboxes.append(fb)
                framed_boxes_per_page.append(dedup_fboxes)

                page_words = page.get_text("words")
                body_left_x = _estimate_body_left_x(
                    [(float(w[0]), str(w[4])) for w in page_words], pw
                )

                dict_blks = page.get_text("dict", flags=pymupdf.TEXTFLAGS_BLOCKS).get("blocks", [])
                fs_by_bno: dict[int, float] = {}
                lines_by_bno: dict[int, list[tuple[float, float, float, float, str, float, int]]] = {}
                fs_by_bbox: dict[tuple[float, float, float, float], float] = {}
                lines_by_bbox: dict[tuple[float, float, float, float], list[tuple[float, float, float, float, str, float, int]]] = {}
                for db in dict_blks:
                    if db.get("type") != 0:
                        continue
                    w_sum, c_sum = 0.0, 0
                    txt_parts: list[str] = []
                    line_entries: list[tuple[float, float, float, float, str, float, int]] = []
                    for ln in db.get("lines", []):
                        lw_sum, lc_sum = 0.0, 0
                        l_parts: list[str] = []
                        lead_bold: bool | None = None
                        all_sp_bold = True
                        has_nonempty_sp = False
                        for sp in ln.get("spans", []):
                            raw_sp = sp.get("text", "")
                            l_parts.append(raw_sp)
                            st_txt = raw_sp.strip()
                            if st_txt:
                                has_nonempty_sp = True
                                sp_bold = _span_is_bold(sp)
                                if lead_bold is None:
                                    lead_bold = sp_bold
                                if not sp_bold:
                                    all_sp_bold = False
                                n_ch = len(st_txt)
                                sp_fs = float(sp.get("size", 0.0))
                                w_sum += sp_fs * n_ch
                                c_sum += n_ch
                                lw_sum += sp_fs * n_ch
                                lc_sum += n_ch
                                txt_parts.append(st_txt)
                        lx0, ly0, lx1, ly1 = ln["bbox"]
                        sflags = 0
                        if lead_bold:
                            sflags |= _LINE_STYLE_BOLD_LEAD
                        if has_nonempty_sp and all_sp_bold:
                            sflags |= _LINE_STYLE_ALL_BOLD
                        line_entries.append((
                            float(lx0),
                            float(ly0),
                            float(lx1),
                            float(ly1),
                            "".join(l_parts),
                            (lw_sum / lc_sum) if lc_sum > 0 else 0.0,
                            sflags,
                        ))
                    if c_sum > 0:
                        fs_val = w_sum / c_sum
                        bx0, by0, bx1, by1 = db["bbox"]
                        db_num = db.get("number")
                        if db_num is not None:
                            fs_by_bno[int(db_num)] = fs_val
                            lines_by_bno[int(db_num)] = line_entries
                        bkey = (round(bx0, 1), round(by0, 1), round(bx1, 1), round(by1, 1))
                        fs_by_bbox[bkey] = fs_val
                        lines_by_bbox[bkey] = line_entries
                        if (
                            c_sum >= 120
                            and by0 >= ph * 0.08
                            and by1 <= ph * 0.90
                            and not _is_margin_line_number(bx0, bx1, "0", pw, body_left_x)
                        ):
                            blk_joined = " ".join(txt_parts)
                            n_digits = sum(1 for ch in blk_joined if ch.isdigit())
                            n_cjk = sum(1 for ch in blk_joined if "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf")
                            n_alpha = sum(1 for ch in blk_joined if ch.isalpha())
                            alpha_words = [w for w in blk_joined.split() if sum(1 for ch in w if ch.isalpha()) >= 2]
                            # Exclude numeric/tabular blocks (e.g. wide Table 1 rows) while supporting both English and CJK prose
                            if (
                                (n_alpha > 0 or n_cjk > 0)
                                and (n_digits / max(1, n_digits + n_alpha)) <= 0.22
                                and (
                                    (len(alpha_words) >= 16 and any(p in blk_joined for p in (".", ",", ";", ":")))
                                    or (n_cjk >= 40 and any(p in blk_joined for p in ("。", "，", "；", "：", ".", ",", ";", ":")))
                                )
                            ):
                                body_fs_samples.append(fs_val)

                blks = []
                max_bno_on_page = -1
                for b in page.get_text("blocks"):
                    x0, y0, x1, y1, txt, bno, btype = b
                    if int(bno) > max_bno_on_page:
                        max_bno_on_page = int(bno)
                    if btype != 0:
                        continue
                    if _is_margin_line_number(x0, x1, txt, pw, body_left_x):
                        continue
                    if y1 < ph * 0.072:  # running header
                        continue
                    if y0 > ph * 0.915:  # page number footer
                        continue
                    ntxt = _norm(txt)
                    if not ntxt:
                        continue
                    bno_i = int(bno)
                    bkey = (round(x0, 1), round(y0, 1), round(x1, 1), round(y1, 1))
                    bfs = fs_by_bno.get(bno_i, fs_by_bbox.get(bkey, 0.0))
                    blines = lines_by_bno.get(bno_i)
                    if blines is None:
                        blines = lines_by_bbox.get(bkey)
                    if blines is None:
                        for (dx0, dy0, dx1, dy1), cand_lines in lines_by_bbox.items():
                            if (
                                abs(dx0 - x0) <= 0.6
                                and abs(dy0 - y0) <= 0.6
                                and abs(dx1 - x1) <= 0.6
                                and abs(dy1 - y1) <= 0.6
                            ):
                                blines = cand_lines
                                if bfs == 0.0:
                                    bfs = fs_by_bbox.get((dx0, dy0, dx1, dy1), 0.0)
                                break
                    if blines is not None:
                        block_lines_by_page_bno[(p_idx, bno_i)] = blines
                    blks.append((x0, y0, x1, y1, txt, ntxt, bno_i, bfs))
                raw_blocks_per_page.append(blks)

                for w in page_words:
                    wx0, wy0, wx1, wy1, wstr, bno, lno, wno = w
                    if int(bno) > max_bno_on_page:
                        max_bno_on_page = int(bno)
                    if _is_margin_line_number(wx0, wx1, str(wstr), pw, body_left_x):
                        continue
                    words_by_page_bno.setdefault((p_idx, int(bno)), []).append(
                        (p_idx, float(wx0), float(wy0), float(wx1), float(wy1), str(wstr), int(bno), int(lno), int(wno))
                    )
                next_synth_bno_per_page.append(max_bno_on_page + 1)

            if body_fs_samples:
                body_fs_samples.sort()
                body_fs = body_fs_samples[len(body_fs_samples) // 2]
            else:
                body_fs = 10.0

            for k_pb in words_by_page_bno:
                words_by_page_bno[k_pb].sort(key=lambda x: (x[7], x[8]))

            float_boxes_per_page: list[list[tuple[str, tuple[float, float, float, float]]]] = [[] for _ in range(len(doc))]
            item_blocks_by_id: dict[str, list[tuple[int, int]]] = {}
            matched_float_ids: set[str] = set()

            float_stop_re = re.compile(r"^(?:figure|fig\.|table|tab\.)\s+(?:[a-z]\.)?\d+\b")

            for p_idx, blks in enumerate(raw_blocks_per_page):
                pw, ph = page_dims[p_idx]
                mid = pw / 2.0
                for fid, fkind, fanc in float_anchors:
                    if fid in matched_float_ids or not fanc:
                        continue
                    cap_blk = None
                    for b in blks:
                        if b[5].startswith(fanc) or (fanc in b[5] and b[5].startswith(("figure ", "fig. ", "table ", "tab. "))):
                            cap_blk = b
                            break
                    if cap_blk is None:
                        continue
                    matched_float_ids.add(fid)
                    cx0, cy0, cx1, cy1 = cap_blk[0], cap_blk[1], cap_blk[2], cap_blk[3]
                    is_wide = (cx0 < mid - 40 and cx1 > mid + 40)
                    cap_b_list = [(p_idx, cap_blk[6])]

                    if fkind == "figure":
                        cap_end_y = cy1
                        for b in blks:
                            if b is cap_blk:
                                continue
                            if b[1] >= cy0 - 2 and b[1] <= cap_end_y + 14 and b[0] >= cx0 - 15 and b[2] <= cx1 + 20:
                                if any(anc and b[5].startswith(anc) for _, anc in prose_anchors):
                                    break
                                cap_end_y = max(cap_end_y, b[3])
                                cap_b_list.append((p_idx, b[6]))
                        bx0 = pw * 0.08 if is_wide else max(pw * 0.08, cx0 - 6.0)
                        bx1 = pw * 0.92 if is_wide else min(pw * 0.92, cx1 + 6.0)
                        prose_above = [
                            b[3] for b in blks
                            if b[3] < cy0 - 24
                            and b[0] < bx1 - 10 and b[2] > bx0 + 10
                            and (
                                (
                                    (b[2] - b[0]) > pw * 0.56
                                    and len(b[4]) >= 60
                                    and b[0] < bx0 + 25
                                    and b[4].strip().endswith((".", ":", "?", "!", ")", "]"))
                                )
                                or any(anc and b[5].startswith(anc) for _, anc in prose_anchors)
                            )
                        ]
                        if prose_above:
                            top_y = max(ph * 0.075, max(prose_above) + 4.0)
                        elif cy0 < ph * 0.46:
                            top_y = ph * 0.075
                        else:
                            top_y = max(ph * 0.075, cy0 - 110.0)
                            for b in blks:
                                if b[3] <= cy0 + 2 and b[1] >= cy0 - 135 and "[todo" in b[5]:
                                    top_y = min(top_y, b[1] - 18.0)
                        prev_floats_above = [
                            fb[3] for _, fb in float_boxes_per_page[p_idx]
                            if fb[3] < cy0 - 12 and fb[0] < bx1 - 10 and fb[2] > bx0 + 10
                        ]
                        if prev_floats_above:
                            top_y = max(top_y, max(prev_floats_above) + 4.0)
                        float_boxes_per_page[p_idx].append((fid, (bx0, top_y, bx1, cap_end_y + 4.0)))
                    else:
                        col_left = pw * 0.08 if is_wide else (pw * 0.08 if (cx0 + cx1) / 2.0 < mid else mid - 4.0)
                        col_right = pw * 0.92 if is_wide else (mid - 6.0 if (cx0 + cx1) / 2.0 < mid else pw * 0.92)
                        below = [
                            b for b in blks
                            if b[1] >= cy0 - 2
                            and col_left <= (b[0] + b[2]) / 2.0 <= col_right
                        ]
                        below.sort(key=lambda b: b[1])
                        end_y = cy1
                        cap_end_y = cy1
                        still_in_caption = True
                        seen_table_body = False
                        col_w = max(1.0, col_right - col_left)
                        for b in below:
                            if b is cap_blk:
                                continue
                            if b[5] == "references" or float_stop_re.match(b[5]):
                                break
                            if any(anc and b[5].startswith(anc) for _, anc in prose_anchors):
                                break
                            if b[1] > end_y + 40:
                                break
                            bfs = b[7]
                            bw = b[2] - b[0]
                            btxt_s = b[4].strip()
                            n_dig = sum(1 for ch in btxt_s if ch.isdigit())
                            n_cjk = sum(1 for ch in btxt_s if "\u4e00" <= ch <= "\u9fff" or "\u3400" <= ch <= "\u4dbf")
                            n_alp = sum(1 for ch in btxt_s if ch.isalpha())
                            alp_words = [w for w in btxt_s.split() if sum(1 for ch in w if ch.isalpha()) >= 2]
                            heading_num_re = re.match(
                                r"^(?:\d+(?:\.\d+)*\.?\s+[A-Za-z\u4e00-\u9fff]|[A-Z]\.\d+\.?\s+[A-Za-z\u4e00-\u9fff]|第[一二三四五六七八九十\d]+[章节部分])",
                                btxt_s,
                            )
                            looks_heading = (
                                (n_alp > 0 or n_cjk > 0)
                                and (n_dig / max(1, n_dig + n_alp)) <= 0.35
                                and (bfs >= body_fs + 0.5 or (bool(heading_num_re) and bfs >= body_fs - 0.35))
                            )
                            looks_prose = (
                                (n_alp > 0 or n_cjk > 0)
                                and (n_dig / max(1, n_dig + n_alp)) <= 0.25
                                and (
                                    (len(alp_words) >= 4 and (btxt_s.endswith((".", ":", "?", "!", ")", "]")) or ", " in btxt_s or ". " in btxt_s))
                                    or (n_cjk >= 12 and any(p in btxt_s for p in ("。", "，", "；", "：", "！", "？", ".", ",")))
                                )
                            )
                            if seen_table_body and looks_heading and not btxt_s.startswith(("*", "∗", "†", "‡", "§", "◊")):
                                break
                            if (not still_in_caption or b[1] > cap_end_y + 12) and bfs >= body_fs - 0.35 and (bw >= col_w * 0.55 or len(btxt_s) >= 45) and looks_prose:
                                break
                            if seen_table_body and b[1] > end_y + 16 and not btxt_s.startswith(("*", "∗", "†", "‡", "§", "◊", "Note", "note", "注")):
                                if bfs >= body_fs - 0.45 and (looks_prose or looks_heading):
                                    break
                            if still_in_caption and b[1] <= cap_end_y + 8 and (b[2] - b[0]) >= (cx1 - cx0) * 0.55:
                                cap_b_list.append((p_idx, b[6]))
                                cap_end_y = max(cap_end_y, b[3])
                            else:
                                still_in_caption = False
                                seen_table_body = True
                            end_y = max(end_y, b[3])
                        float_boxes_per_page[p_idx].append((fid, (col_left, max(ph * 0.073, cy0 - 4.0), col_right, end_y + 6.0)))
                    item_blocks_by_id[fid] = cap_b_list

            # Extract framed floating theorem/proposition/algorithm/callout boxes (e.g. tcolorbox/mdframed [t]/[b])
            # BEFORE assembling prose_stream so column-wrapped continuation prose below a framed float
            # stays seamlessly attached to the interrupted paragraph instead of being swallowed by the box.
            matched_framed_prose_ids: set[str] = set()
            cont_start_re = re.compile(r"^[a-z,;)\]]")
            proof_start_re = re.compile(r"^proof\b")
            for p_idx, blks in enumerate(raw_blocks_per_page):
                pw, ph = page_dims[p_idx]
                fboxes_existing = float_boxes_per_page[p_idx]
                for fx0, fy0, fx1, fy1 in framed_boxes_per_page[p_idx]:
                    # Skip boxes already covered by an extracted figure/table float
                    fcx, fcy = (fx0 + fx1) / 2.0, (fy0 + fy1) / 2.0
                    if any(ex0 <= fcx <= ex1 and ey0 <= fcy <= ey1 for _, (ex0, ey0, ex1, ey1) in fboxes_existing):
                        continue
                    in_box = [
                        b for b in blks
                        if (fx0 - 2.0) <= (b[0] + b[2]) / 2.0 <= (fx1 + 2.0)
                        and (fy0 - 2.0) <= (b[1] + b[3]) / 2.0 <= (fy1 + 2.0)
                    ]
                    if not in_box:
                        continue
                    in_box.sort(key=lambda b: (b[1], b[0]))
                    hits_in_box: list[tuple[str, int]] = []
                    seen_hit_pids: set[str] = set()
                    for bi, b in enumerate(in_box):
                        nt = b[5]
                        for pid, panc in prose_anchors:
                            if not panc or pid in matched_framed_prose_ids or pid in seen_hit_pids:
                                continue
                            if nt.startswith(panc) or (len(panc) >= 12 and panc in nt):
                                hits_in_box.append((pid, bi))
                                seen_hit_pids.add(pid)
                                break
                    if len(hits_in_box) != 1:
                        continue
                    hit_pid, hit_bi = hits_in_box[0]
                    if hit_bi != 0 and in_box[hit_bi][1] > fy0 + 48.0:
                        continue
                    # Inspect the very first prose block directly below this framed box in the same column
                    below_blks = [
                        b for b in blks
                        if b[1] >= fy1 - 2.0
                        and b[0] < fx1 - 6.0 and b[2] > fx0 + 6.0
                        and not any(ex0 <= (b[0] + b[2]) / 2.0 <= ex1 and ey0 <= (b[1] + b[3]) / 2.0 <= ey1 for _, (ex0, ey0, ex1, ey1) in fboxes_existing)
                    ]
                    below_blks.sort(key=lambda b: (b[1], b[0]))
                    first_below = below_blks[0] if below_blks else None
                    below_is_proof = bool(first_below and proof_start_re.match(first_below[5]))
                    below_is_cont = bool(first_below and cont_start_re.match(first_below[4].lstrip()))
                    below_has_anchor = bool(
                        first_below and any(
                            panc and pid not in matched_framed_prose_ids and pid != hit_pid
                            and (first_below[5].startswith(panc) or (len(panc) >= 12 and panc in first_below[5]))
                            for pid, panc in prose_anchors
                        )
                    )
                    at_float_edge = (fy0 <= ph * 0.16) or (fy1 >= ph * 0.84)
                    if below_is_cont or below_has_anchor or (at_float_edge and not below_is_proof):
                        fboxes_existing.append((hit_pid, (fx0, fy0, fx1, fy1)))
                        item_blocks_by_id[hit_pid] = [(p_idx, b[6]) for b in in_box]
                        matched_framed_prose_ids.add(hit_pid)

            prose_stream: list[tuple[int, tuple[float, float, float, float, str, str, int, float]]] = []
            for p_idx, blks in enumerate(raw_blocks_per_page):
                pw, ph = page_dims[p_idx]
                mid = pw / 2.0
                fboxes = float_boxes_per_page[p_idx]

                def in_float(b):
                    cx = (b[0] + b[2]) / 2.0
                    cy = (b[1] + b[3]) / 2.0
                    for _, (fx0, fy0, fx1, fy1) in fboxes:
                        if fx0 <= cx <= fx1 and fy0 <= cy <= fy1:
                            return True
                    return False

                pblks = [b for b in blks if not in_float(b)]
                wide_blks = [b for b in pblks if (b[2] - b[0]) > pw * 0.56 and b[0] < mid - 40 and b[2] > mid + 40]
                right_prose_blks = [b for b in pblks if b[0] > mid - 8 and (b[2] - b[0]) > pw * 0.24]
                wide_chars = sum(len(b[4]) for b in wide_blks)
                tot_chars = sum(len(b[4]) for b in pblks)
                is_onecol = (
                    len(pblks) > 0
                    and len(right_prose_blks) < 2
                    and (
                        (len(wide_blks) >= 2 and (wide_chars >= tot_chars * 0.35 or len(wide_blks) >= max(2, len(pblks) // 2)))
                        or (len(right_prose_blks) == 0 and len(wide_blks) >= 1)
                    )
                )

                def rule_in_float(r: tuple[float, float, float]) -> bool:
                    rcx = (r[0] + r[1]) / 2.0
                    rcy = r[2]
                    for _, (fx0, fy0, fx1, fy1) in fboxes:
                        if fx0 <= rcx <= fx1 and fy0 <= rcy <= fy1:
                            return True
                    return False

                page_rules = [r for r in hrules_per_page[p_idx] if not rule_in_float(r)]

                if is_onecol:
                    pblks.sort(key=lambda b: (b[1], b[0]))
                    pblks = _filter_column_footnotes(pblks, page_rules, ph, body_fs, prose_anchors)
                else:
                    full_top = [b for b in pblks if b[0] < mid - 60 and b[2] > mid + 60 and b[1] < ph * 0.28]
                    rest = [b for b in pblks if b not in full_top]
                    left_col = [b for b in rest if (b[0] + b[2]) / 2.0 < mid]
                    right_col = [b for b in rest if (b[0] + b[2]) / 2.0 >= mid]
                    full_top.sort(key=lambda b: b[1])
                    left_col.sort(key=lambda b: b[1])
                    right_col.sort(key=lambda b: b[1])
                    left_rules = [r for r in page_rules if (r[0] + r[1]) / 2.0 < mid]
                    right_rules = [r for r in page_rules if (r[0] + r[1]) / 2.0 >= mid]
                    left_col = _filter_column_footnotes(left_col, left_rules, ph, body_fs, prose_anchors)
                    right_col = _filter_column_footnotes(right_col, right_rules, ph, body_fs, prose_anchors)
                    pblks = full_top + left_col + right_col

                for b in pblks:
                    prose_stream.append((p_idx, b))

            item_page_rects: dict[tuple[str, int], list[tuple[float, float, float, float]]] = {}
            current_id: str | None = None
            used_prose_ids: set[str] = set(matched_framed_prose_ids)
            has_title_item = any(pid == "Title" for pid, _ in prose_anchors)
            title_anc = next((panc for pid, panc in prose_anchors if pid == "Title"), "")
            p0_ph = page_dims[0][1] if page_dims else 792.0
            p0_top_fs = [b[7] for p_i, b in prose_stream if p_i == 0 and b[1] < p0_ph * 0.25 and b[7] > 0]
            max_top_fs = max(p0_top_fs) if p0_top_fs else body_fs
            title_min_fs = max(body_fs + 1.5, max_top_fs - 1.5)
            title_matched_fs: float | None = None

            ref_heading_re = re.compile(r"^(?:\d+\.?\s+)?references$")
            sec_heading_re = re.compile(r"^(?:\d+(?:\.\d+)*\.?|[a-z](?:\.\d+)+\.?|[a-z]\.)\s+[a-z]")

            # Pre-identify Title start block on page 0 so prose matching never steals it
            title_start_idx: int | None = None
            if has_title_item and "Title" not in used_prose_ids:
                for k, (p_idx, b) in enumerate(prose_stream):
                    if p_idx != 0:
                        break
                    ntxt = b[5]
                    if ntxt == "abstract":
                        continue
                    anc_hit = bool(title_anc and (ntxt.startswith(title_anc) or (len(title_anc) >= 12 and title_anc in ntxt)))
                    fs_hit = (
                        b[1] < p0_ph * 0.22
                        and b[7] >= title_min_fs
                        and "anonymous" not in ntxt
                    )
                    if anc_hit or fs_hit:
                        title_start_idx = k
                        break

            ref_indices: set[int] = {
                k for k, (_, b) in enumerate(prose_stream)
                if len(b[5]) <= 24 and ref_heading_re.match(b[5])
            }

            # Global two-tier monotonic anchor assignment with line-accurate splitting of
            # merged PDF prose blocks (e.g. adjacent \noindent paragraphs or cross-page
            # continuations merged by PyMuPDF into a single text block):
            #   Tier 0: exact block prefix (`ntxt.startswith(panc)`)
            #   Tier 1: near-start match (`0 < pos <= 64`, e.g. inline section/paragraph heading prefix)
            #   Tier 2: deep mid-block substring (`len(panc) >= 12`, `pos > 64`), only used when an item
            #           has no Tier 0/1 match anywhere — preventing mid-paragraph echoes (such as a phrase
            #           in Abstract repeating an Introduction paragraph opener) from hijacking earlier blocks.
            block_line_items: dict[int, dict[int, str]] = {}
            prose_page_hints: dict[str, int] = {
                it["id"]: int(it.get("page", 0) or 0) for it in prose_items
            }
            ordered_prose = [
                (pid, panc) for pid, panc in prose_anchors
                if panc and pid != "Title" and pid not in used_prose_ids
            ]

            def _scan_anchor_candidates(panc: str) -> tuple[list[tuple[int, int, int]], list[tuple[int, int, int]]]:
                t01: list[tuple[int, int, int]] = []
                t2: list[tuple[int, int, int]] = []
                min_near = 8 if len(panc) >= 8 else max(len(panc), 4)
                for k, (_, b) in enumerate(prose_stream):
                    if k == title_start_idx or k in ref_indices:
                        continue
                    ntxt = b[5]
                    if ntxt.startswith(panc):
                        t01.append((0, 0, k))
                    elif len(panc) >= min_near:
                        pos = ntxt.find(panc)
                        if pos > 0:
                            if pos <= 64:
                                t01.append((1, pos, k))
                            elif len(panc) >= 12:
                                t2.append((2, pos, k))
                            elif len(panc) >= 6:
                                # Short anchors (e.g. "Proof.", "Case 1:") are only eligible for strict line-start splits
                                t2.append((3, pos, k))
                return t01, t2

            def _find_valid_line_match(
                k: int,
                panc: str,
                min_li: int = 0,
                max_local_pos: int = 64,
                require_para_break: bool = False,
                excluded_lines: dict[int, str] | set[int] | None = None,
            ) -> tuple[int, int] | None:
                p_i, blk = prose_stream[k]
                blines = block_lines_by_page_bno.get((p_i, blk[6]))
                if not blines:
                    return None
                ltexts = [ln[4] for ln in blines]
                search_li = max(0, int(min_li))
                while search_li < len(ltexts):
                    hit = _find_anchor_line_in_block(ltexts, panc, search_li)
                    if hit is None:
                        return None
                    li, local_pos = hit
                    if local_pos <= max_local_pos and (not excluded_lines or li not in excluded_lines):
                        if li == 0 or (
                            _is_clean_paragraph_break(blines, li, local_pos)
                            if require_para_break
                            else not (
                                next((lt.rstrip() for lt in reversed(ltexts[:li]) if lt.strip()), "")
                                .endswith(("-", "\u00ad"))
                            )
                        ):
                            return (li, local_pos)
                    search_li = li + 1
                return None

            cand_cache: dict[str, tuple[list[tuple[int, int, int]], list[tuple[int, int, int]]]] = {
                pid: _scan_anchor_candidates(panc) for pid, panc in ordered_prose
            }
            assigned_loc_by_pid: dict[str, tuple[int, int]] = {}
            cursor_k = (title_start_idx + 1) if title_start_idx is not None else 0

            # Pass 1: monotonically place all items with Tier 0/1 matches first
            for pid, panc in ordered_prose:
                t01, _ = cand_cache[pid]
                if not t01:
                    continue
                avail = [c for c in t01 if c[2] not in block_line_items]

                # Handle a short first paragraph (<64 chars) merged with this paragraph in the
                # immediately preceding occupied block: split it in place rather than jumping to a
                # distant later Tier-1 echo.
                prev_occ_k = cursor_k - 1
                has_near_t0 = any(
                    c[0] == 0 and cursor_k <= c[2] <= cursor_k + 6 for c in avail
                )
                if (
                    not has_near_t0
                    and prev_occ_k >= 0
                    and prev_occ_k in block_line_items
                    and any(c[2] == prev_occ_k for c in t01)
                ):
                    occ_lines = block_line_items[prev_occ_k]
                    is_abstract_with_fwd = (
                        "Abstract" in occ_lines.values()
                        and any(c[2] >= cursor_k for c in avail)
                    )
                    if not is_abstract_with_fwd and not (
                        prose_page_hints.get(pid, 0) >= 2
                        and prose_stream[prev_occ_k][0] == 0
                        and "Abstract" in occ_lines.values()
                    ):
                        m_occ = _find_valid_line_match(
                            prev_occ_k,
                            panc,
                            min_li=max(occ_lines) + 1,
                            require_para_break=True,
                            excluded_lines=occ_lines,
                        )
                        if m_occ is not None:
                            occ_lines[m_occ[0]] = pid
                            assigned_loc_by_pid[pid] = (prev_occ_k, m_occ[0])
                            continue

                if not avail:
                    continue
                after = [c for c in avail if c[2] >= cursor_k]
                pool = after if after else avail
                t0_pool = [c for c in pool if c[0] == 0]
                # Repeated headings and identical paragraph starts can occur on
                # several pages. A page hint only breaks ties between equal hits.
                hint = prose_page_hints.get(pid, 0)
                best = min(t0_pool or pool, key=lambda c: (
                    c[1], prose_stream[c[2]][0] + 1 != hint, c[2]
                ))
                best_k = best[2]
                best_li = 0
                if best[0] > 0:
                    m = _find_valid_line_match(best_k, panc, 0)
                    if m is not None and m[0] > 0:
                        p_i, blk = prose_stream[best_k]
                        blines = block_lines_by_page_bno.get((p_i, blk[6]), [])
                        if _is_clean_leading_split(
                            blines, m[0], m[1], body_fs, sec_heading_re, require_continuation_cue=True
                        ):
                            best_li = m[0]
                block_line_items.setdefault(best_k, {})[best_li] = pid
                assigned_loc_by_pid[pid] = (best_k, best_li)
                if best_k >= cursor_k and (best[0] == 0 or (best_k - cursor_k) <= 25):
                    cursor_k = best_k + 1

            # Pass 2: place remaining items inside the monotonic window of neighboring placed items,
            # allowing line-level splits inside merged blocks (both shared blocks and leading continuations)
            for idx_p, (pid, panc) in enumerate(ordered_prose):
                if pid in assigned_loc_by_pid:
                    continue
                t01, t2 = cand_cache[pid]
                all_cands = t01 + t2
                if not all_cands:
                    continue
                lo_k = (title_start_idx + 1) if title_start_idx is not None else 0
                lo_li = 0
                prev_pid_found: str | None = None
                for j in range(idx_p - 1, -1, -1):
                    prev_pid = ordered_prose[j][0]
                    if prev_pid in assigned_loc_by_pid:
                        pk, pli = assigned_loc_by_pid[prev_pid]
                        lo_k, lo_li = pk, pli + 1
                        prev_pid_found = prev_pid
                        break
                hi_k = len(prose_stream)
                hi_li = 0
                for j in range(idx_p + 1, len(ordered_prose)):
                    next_pid = ordered_prose[j][0]
                    if next_pid in assigned_loc_by_pid:
                        nk, nli = assigned_loc_by_pid[next_pid]
                        hi_k, hi_li = nk, nli
                        break

                hint_pg = prose_page_hints.get(pid, 0)
                resolved: list[tuple[int, int, int, bool]] = []  # (k, li, local_pos, is_split)
                for tier, pos, k in all_cands:
                    if k < lo_k:
                        continue
                    min_li = lo_li if k == lo_k else 0
                    existing_lines = block_line_items.get(k)
                    p_i, blk = prose_stream[k]
                    blines = block_lines_by_page_bno.get((p_i, blk[6]))
                    max_lpos = 4 if tier == 3 else 64
                    if existing_lines:
                        if not blines:
                            continue
                        # Never let a later-page item split inside Abstract on page 1
                        if hint_pg >= 2 and p_i == 0 and "Abstract" in existing_lines.values():
                            continue
                        m = _find_valid_line_match(
                            k, panc, min_li, max_local_pos=max_lpos, require_para_break=True, excluded_lines=existing_lines
                        )
                        if m is not None:
                            resolved.append((k, m[0], m[1], True))
                    else:
                        m = _find_valid_line_match(k, panc, min_li, max_local_pos=max_lpos) if blines else None
                        if (
                            m is not None
                            and m[0] > 0
                            and blines is not None
                            and _is_clean_leading_split(blines, m[0], m[1], body_fs, sec_heading_re)
                        ):
                            resolved.append((k, m[0], m[1], True))
                        elif min_li == 0 and tier != 3:
                            resolved.append((k, 0, pos, False))

                in_window = [c for c in resolved if (c[0], c[1]) < (hi_k, hi_li)]
                # When hint_pg >= 2 and a valid candidate already exists on page >= 2 inside the window,
                # prefer page >= 2 over splitting/echoing a page-1 block.
                if hint_pg >= 2 and in_window:
                    non_p0_win = [c for c in in_window if prose_stream[c[0]][0] > 0]
                    if non_p0_win:
                        in_window = non_p0_win
                if not in_window:
                    lo_on_p0 = (lo_k < len(prose_stream) and prose_stream[lo_k][0] == 0)
                    has_non_p0_resolved = any(prose_stream[c[0]][0] > 0 for c in resolved)
                    in_window = [
                        c for c in resolved
                        if not (
                            hint_pg >= 2
                            and prose_stream[c[0]][0] == 0
                            and not (
                                not has_non_p0_resolved
                                and c[3]
                                and c[2] <= 16
                                and lo_on_p0
                                and prev_pid_found not in (None, "Abstract")
                                and "Abstract" not in (block_line_items.get(c[0]) or {}).values()
                            )
                        )
                    ]
                if in_window:
                    # Prefer clean line-level splits & block-start matches over unverified mid-block Tier-2 echoes
                    best = min(
                        in_window,
                        key=lambda c: (0 if (c[3] or c[2] <= 64) else 1, c[0], c[1], c[2]),
                    )
                    best_k, best_li = best[0], best[1]
                    block_line_items.setdefault(best_k, {})[best_li] = pid
                    assigned_loc_by_pid[pid] = (best_k, best_li)

            # Materialize line-level splits into prose_stream, block_start_item, and words_by_page_bno
            split_prose_stream: list[tuple[int, tuple[float, float, float, float, str, str, int, float]]] = []
            block_start_item: dict[int, str] = {}
            new_title_start_idx: int | None = None
            new_ref_indices: set[int] = set()
            for k, (p_idx, b) in enumerate(prose_stream):
                line_map = block_line_items.get(k)
                split_lines = sorted(li for li in line_map if li > 0) if line_map else []
                blines = block_lines_by_page_bno.get((p_idx, b[6]))
                if not split_lines or not blines:
                    nk = len(split_prose_stream)
                    split_prose_stream.append((p_idx, b))
                    if k == title_start_idx:
                        new_title_start_idx = nk
                    if k in ref_indices:
                        new_ref_indices.add(nk)
                    if line_map and 0 in line_map:
                        block_start_item[nk] = line_map[0]
                    continue

                bounds = [0] + [li for li in split_lines if li < len(blines)] + [len(blines)]
                orig_words = words_by_page_bno.get((p_idx, b[6]), [])
                for seg_start, seg_end in zip(bounds[:-1], bounds[1:]):
                    seg_lines = blines[seg_start:seg_end]
                    if not seg_lines:
                        continue
                    sx0 = min(ln[0] for ln in seg_lines)
                    sy0 = min(ln[1] for ln in seg_lines)
                    sx1 = max(ln[2] for ln in seg_lines)
                    sy1 = max(ln[3] for ln in seg_lines)
                    stxt = "\n".join(ln[4] for ln in seg_lines)
                    sntxt = _norm(stxt)
                    sw_sum, sc_sum = 0.0, 0
                    for ln in seg_lines:
                        n_ch = len(ln[4].strip())
                        if n_ch > 0 and ln[5] > 0.0:
                            sw_sum += ln[5] * n_ch
                            sc_sum += n_ch
                    sfs = (sw_sum / sc_sum) if sc_sum > 0 else b[7]
                    sub_bno = next_synth_bno_per_page[p_idx]
                    next_synth_bno_per_page[p_idx] += 1
                    is_last_seg = (seg_end >= len(blines))
                    sub_words = [
                        (w[0], w[1], w[2], w[3], w[4], w[5], sub_bno, w[7], w[8])
                        for w in orig_words
                        if w[7] >= seg_start and (is_last_seg or w[7] < seg_end)
                    ]
                    block_lines_by_page_bno[(p_idx, sub_bno)] = seg_lines
                    if sub_words:
                        words_by_page_bno[(p_idx, sub_bno)] = sub_words
                    nk = len(split_prose_stream)
                    split_prose_stream.append((p_idx, (sx0, sy0, sx1, sy1, stxt, sntxt, sub_bno, sfs)))
                    if line_map and seg_start in line_map:
                        block_start_item[nk] = line_map[seg_start]

            prose_stream = split_prose_stream
            title_start_idx = new_title_start_idx
            ref_indices = new_ref_indices

            for k, (p_idx, b) in enumerate(prose_stream):
                ntxt = b[5]
                if k in ref_indices:
                    current_id = None
                    continue

                if k == title_start_idx:
                    current_id = "Title"
                    used_prose_ids.add("Title")
                    title_matched_fs = b[7] if b[7] > 0 else max_top_fs
                    item_page_rects.setdefault(("Title", p_idx), []).append((b[0], b[1], b[2], b[3]))
                    item_blocks_by_id.setdefault("Title", []).append((p_idx, b[6]))
                    continue

                matched_id = block_start_item.get(k)
                if matched_id is None and current_id is not None and (k + 1) in block_start_item:
                    next_id = block_start_item[k + 1]
                    if (
                        next_id != current_id
                        and len(ntxt) <= 90
                        and sec_heading_re.match(ntxt)
                        and (b[7] >= body_fs + 0.45 or current_id == "Abstract")
                    ):
                        matched_id = next_id

                if matched_id is not None:
                    current_id = matched_id
                    used_prose_ids.add(matched_id)
                elif current_id and k > 0:
                    # A partial translation must not claim the rest of the PDF.
                    # Preserve normal page breaks, including hyphenated continuations.
                    prev_page, prev = prose_stream[k - 1]
                    if p_idx != prev_page and prev[5].endswith((".", "!", "?")):
                        ended_early = prev[3] < page_dims[prev_page][1] * 0.72
                        new_heading = sec_heading_re.match(ntxt) and b[7] >= body_fs + 0.45
                        if ended_early or new_heading or p_idx > prev_page + 1:
                            current_id = None

                if current_id is not None:
                    if current_id == "Title":
                        # Only keep genuine title continuation lines (matching title font size), never author/affiliation blocks
                        min_cont_fs = max(body_fs + 1.5, (title_matched_fs or max_top_fs) - 1.5)
                        if p_idx != 0 or b[1] >= p0_ph * 0.24 or "anonymous" in ntxt or b[7] < min_cont_fs:
                            current_id = None
                            continue
                    item_page_rects.setdefault((current_id, p_idx), []).append((b[0], b[1], b[2], b[3]))
                    item_blocks_by_id.setdefault(current_id, []).append((p_idx, b[6]))

            regions: list[dict] = []
            for p_idx, fboxes in enumerate(float_boxes_per_page):
                pw, ph = page_dims[p_idx]
                for fid, (x0, y0, x1, y1) in fboxes:
                    col_rank = 0 if (x0 < pw * 0.35 and x1 > pw * 0.65) else (1 if (x0 + x1) / 2.0 < pw / 2.0 else 2)
                    regions.append({
                        "id": fid,
                        "page": p_idx + 1,
                        "col": col_rank,
                        "rect": [
                            round(max(0.0, x0 / pw), 4),
                            round(max(0.0, y0 / ph), 4),
                            round(min(1.0, x1 / pw), 4),
                            round(min(1.0, y1 / ph), 4),
                        ],
                    })

            prose_reg_rows: list[list[Any]] = []
            pad_x, pad_y = 4.0, 2.5
            for (pid, p_idx), rlist in item_page_rects.items():
                pw, ph = page_dims[p_idx]
                merged = _merge_rects_by_column(rlist, pw)
                for x0, y0, x1, y1 in merged:
                    col_rank = 0 if (x0 < pw * 0.35 and x1 > pw * 0.65) else (1 if (x0 + x1) / 2.0 < pw / 2.0 else 2)
                    prose_reg_rows.append([pid, p_idx, col_rank, x0, y0, x1, y1, y0 - pad_y, y1 + pad_y])

            # Prevent pad_y from creating or inflating overlap between vertically adjacent paragraphs
            # that share horizontal extent on the same page (handles single-column short lines & two-column layouts).
            by_page: dict[int, list[list[Any]]] = {}
            for row in prose_reg_rows:
                by_page.setdefault(row[1], []).append(row)
            for grp in by_page.values():
                grp.sort(key=lambda r: (r[4], r[6]))
                for idx_g in range(len(grp)):
                    prev_r = grp[idx_g]
                    for j_g in range(idx_g + 1, len(grp)):
                        cur_r = grp[j_g]
                        if cur_r[4] > prev_r[6] + 2.0 * pad_y + 1.0:
                            break
                        if prev_r[0] == cur_r[0]:
                            continue
                        if min(prev_r[5], cur_r[5]) <= max(prev_r[3], cur_r[3]):
                            continue
                        if prev_r[6] <= cur_r[4] + 2.0 * pad_y and prev_r[8] > cur_r[7]:
                            mid_y = (prev_r[6] + cur_r[4]) / 2.0
                            new_prev_y1 = max(max(prev_r[4], prev_r[7]), min(prev_r[8], mid_y))
                            new_cur_y0 = min(min(cur_r[6], cur_r[8]), max(cur_r[7], mid_y))
                            if new_prev_y1 <= new_cur_y0:
                                prev_r[8] = new_prev_y1
                                cur_r[7] = new_cur_y0

            for pid, p_idx, col_rank, x0, _y0, x1, _y1, py0, py1 in prose_reg_rows:
                pw, ph = page_dims[p_idx]
                regions.append({
                    "id": pid,
                    "page": p_idx + 1,
                    "col": col_rank,
                    "rect": [
                        round(max(0.0, (x0 - pad_x) / pw), 4),
                        round(max(0.0, py0 / ph), 4),
                        round(min(1.0, (x1 + pad_x) / pw), 4),
                        round(min(1.0, py1 / ph), 4),
                    ],
                })

            regions.sort(key=lambda r: (r["page"], r["col"], r["rect"][1], r["rect"][0]))
            for r in regions:
                r.pop("col", None)

            # Build bidirectional sentence-level alignment map per item
            sentence_map: dict[str, dict] = {}
            bold_leads = {
                key for key, lines in block_lines_by_page_bno.items()
                if lines and lines[0][6] & _LINE_STYLE_BOLD_LEAD
            }
            for it in items:
                cid = it["id"]
                zh_text = _safe_str(it.get("zh"))
                iblocks = item_blocks_by_id.get(cid, [])
                if not zh_text or not iblocks:
                    continue
                zh_tokens, zh_cleans = split_zh_tokens(zh_text)
                if not zh_cleans:
                    continue
                keep_hd = ("标题" in zh_text[:20])
                en_sents = _split_en_blocks_to_sentences(iblocks, words_by_page_bno, page_dims, keep_first_heading=keep_hd, bold_leads=bold_leads)
                if not en_sents:
                    continue
                manual_zh_to_en = _parse_manual_sent_align(it.get("sent_align"), len(zh_cleans), len(en_sents))
                if manual_zh_to_en is not None:
                    zh_to_en = manual_zh_to_en
                else:
                    zh_to_en = _align_zh_en(zh_cleans, [e["text"] for e in en_sents])

                en_to_zh: list[list[int]] = [[] for _ in range(len(en_sents))]
                for z_i, e_list in enumerate(zh_to_en):
                    for e_i in e_list:
                        if 0 <= e_i < len(en_sents) and z_i not in en_to_zh[e_i]:
                            en_to_zh[e_i].append(z_i)
                for e_i in range(len(en_sents)):
                    if not en_to_zh[e_i]:
                        nearest_z = min(
                            range(len(zh_cleans)),
                            key=lambda z_i: abs((z_i + 0.5) / len(zh_cleans) - (e_i + 0.5) / len(en_sents)),
                        )
                        en_to_zh[e_i] = [nearest_z]
                    en_sents[e_i]["zh"] = en_to_zh[e_i]

                sentence_map[cid] = {
                    "zh_tokens": zh_tokens,
                    "zh_to_en": zh_to_en,
                    "en_sents": en_sents,
                }
        finally:
            doc.close()

    result = (regions, sentence_map)
    if stable:
        with _cache_lock:
            _region_cache.evict_where(lambda k: k[0] == pdf_key and k != key)
            _region_cache[key] = result
    return result


def list_pdfs_in(paper_dir: Path) -> list[Path]:
    """Return sorted PDF Paths inside paper_dir (case-insensitive, blocking escaping symlinks)."""
    try:
        root = Path(paper_dir).resolve()
        if not root.exists() or not root.is_dir():
            return []
        entries: list[Path] = []
        for p in root.iterdir():
            if not p.is_file() or p.suffix.lower() != ".pdf":
                continue
            try:
                rp = p.resolve()
            except OSError:
                continue
            if root not in rp.parents:
                continue
            entries.append(rp)
    except OSError:
        return []
    return sorted(entries, key=lambda p: p.name.lower())


def list_pdfs() -> list[str]:
    names = [p.name for p in list_pdfs_in(PAPER_DIR)]
    return sorted(names, key=lambda name: (0 if name == DEFAULT_FILE else 1, name.lower()))


def resolve_pdf(name: str | None) -> Path:
    if name is not None:
        if not isinstance(name, str):
            raise ValueError("Invalid file parameter")
        if "/" in name or "\\" in name or ".." in name or "\x00" in name:
            raise ValueError("Invalid file parameter")
    pdfs = list_pdfs()
    if not pdfs:
        if DEFAULT_FILE:
            candidate = (PAPER_DIR / DEFAULT_FILE).resolve()
            if PAPER_DIR.resolve() in candidate.parents and candidate.is_file():
                return candidate
        raise FileNotFoundError(f"No PDF files found in directory: {PAPER_DIR.name}")
    chosen = name if name in pdfs else (DEFAULT_FILE if DEFAULT_FILE in pdfs else pdfs[0])
    path = (PAPER_DIR / chosen).resolve()
    if PAPER_DIR.resolve() not in path.parents:
        raise FileNotFoundError("Invalid PDF path")
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {chosen}")
    return path


def _peek_zh_target_file(zh_path: Path) -> str | None:
    try:
        raw = json.loads(zh_path.read_text(encoding="utf-8-sig"))
        if isinstance(raw, dict):
            f = raw.get("file")
            if isinstance(f, str) and f.strip():
                return f.strip()
    except Exception:
        pass
    return None


def resolve_zh_path_for(
    pdf_path: Path,
    explicit_zh: Path | None = None,
    *,
    default_file: str | None = None,
) -> Path | None:
    pdf_p = Path(pdf_path).resolve()
    if explicit_zh is not None:
        ez = Path(explicit_zh).resolve()
        if ez.is_file():
            if default_file and pdf_p.name == default_file:
                return ez
            tf = _peek_zh_target_file(ez)
            if tf is not None and tf == pdf_p.name:
                return ez
            if not default_file and tf is None and len(list_pdfs_in(pdf_p.parent)) <= 1:
                return ez
    stem = pdf_p.stem
    candidates = [
        pdf_p.parent / ".paper_viewer" / f"{stem}_zh.json",
        pdf_p.parent / f"{stem}_zh.json",
        Path(__file__).resolve().parent / "companions" / f"{stem}_zh.json",
    ]
    for c in candidates:
        if c.is_file():
            return c.resolve()
    return None


def resolve_zh_path(pdf_path: Path) -> Path | None:
    return resolve_zh_path_for(pdf_path, EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None)


def _sanitize_zh_items(raw_items: Any) -> tuple[list[dict], list[str]]:
    if raw_items is None:
        return [], ["'items' field is null; expected a list."]
    if not isinstance(raw_items, list):
        raise ValueError("Companion JSON 'items' must be a list")
    cleaned: list[dict] = []
    warnings: list[str] = []
    seen_ids: set[str] = set()
    for idx, it in enumerate(raw_items):
        if not isinstance(it, dict):
            warnings.append(f"Skipped invalid item at index {idx} (expected object)")
            continue
        raw_id = it.get("id")
        if not isinstance(raw_id, str) or not raw_id.strip():
            warnings.append(f"Skipped item at index {idx} missing valid string 'id'")
            continue
        item = dict(it)
        item["id"] = raw_id.strip()
        if item["id"] in seen_ids:
            warnings.append(f"Skipped duplicate companion id {item['id']!r} at index {idx}")
            continue
        seen_ids.add(item["id"])
        # Geometry must always come from the current PDF snapshot.
        item.pop("sent_map", None)
        try:
            pg = int(item.get("page", 1))
            item["page"] = pg if pg >= 1 else 1
        except (TypeError, ValueError):
            item["page"] = 1
        for k in ("lines", "section", "title", "anchor", "en_preview", "zh"):
            if k in item:
                item[k] = _safe_str(item[k])
        if "kind" in item and item["kind"] is not None:
            item["kind"] = _safe_str(item["kind"])
        item["is_todo"] = bool(item.get("is_todo", False))
        cleaned.append(item)
    return cleaned, warnings


def _load_zh_json(zh_path: Path) -> tuple[dict | None, str | None]:
    try:
        raw = json.loads(zh_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:
        return None, str(exc)
    if not isinstance(raw, dict):
        return None, "Companion JSON root must be a JSON object"
    if "items" in raw and not isinstance(raw.get("items"), list):
        return None, "Companion JSON 'items' must be a list"
    return raw, None


def _call_tex_path_for(pdf_path: Path, tex_hint: str | None = None, base_dir: Path | None = None) -> Path:
    hint = tex_hint.strip() if isinstance(tex_hint, str) and tex_hint.strip() else None
    try:
        sig = inspect.signature(paper_lock.tex_path_for)
        if "tex_hint" in sig.parameters:
            return paper_lock.tex_path_for(pdf_path, tex_hint=hint, base_dir=base_dir)
    except Exception:
        pass
    if hint:
        cand = Path(hint)
        if not cand.is_absolute():
            cand = (base_dir or pdf_path.parent) / cand
        try:
            rc = cand.resolve()
            is_confined = getattr(paper_lock, "_is_confined_tex_candidate", None)
            if callable(is_confined):
                if rc.is_file() and is_confined(rc, pdf_path.parent, allow_parent_sibling=True):
                    return rc
            else:
                rc.relative_to(pdf_path.parent.resolve())
                if rc.is_file() and rc.suffix.lower() == ".tex":
                    return rc
        except (OSError, ValueError):
            pass
    return paper_lock.tex_path_for(pdf_path)


def _resolve_tex_metadata(pdf_path: Path, zh_path: Path | None = None, raw_zh: dict | None = None) -> tuple[Path, str, str]:
    tex_hint = raw_zh.get("tex") if isinstance(raw_zh, dict) else None
    base_dir = zh_path.parent if zh_path is not None else pdf_path.parent
    tex_p = _call_tex_path_for(pdf_path, tex_hint=tex_hint, base_dir=base_dir)
    if tex_p.is_file():
        rp = tex_p.resolve()
        try:
            uri = rp.as_uri()
        except ValueError:
            uri = ""
        return rp, str(rp), uri
    return tex_p, "", ""


def _call_load_locks(pdf_path: Path) -> dict:
    with _locks_io_lock:
        if hasattr(paper_lock, "get_locks_for_pdf"):
            try:
                return paper_lock.get_locks_for_pdf(pdf_path)
            except TypeError:
                pass
        try:
            sig = inspect.signature(paper_lock.load_locks)
            if "strict" in sig.parameters:
                return paper_lock.load_locks(pdf_path, strict=False)
        except Exception:
            pass
        return paper_lock.load_locks(pdf_path)


def _call_update_locks_for_pdf(
    pdf_path: Path,
    items: list[dict],
    action: str,
    ids: list[str],
    mode: str | None,
    tex_path: Path | None = None,
) -> dict:
    with _locks_io_lock:
        sig = inspect.signature(paper_lock.update_locks_for_pdf)
        if "tex_path" in sig.parameters:
            return paper_lock.update_locks_for_pdf(
                pdf_path,
                action=action,
                ids=ids,
                mode=mode,
                items=items,
                tex_path=tex_path,
            )
        return paper_lock.update_locks_for_pdf(pdf_path, items, action=action, ids=ids, mode=mode)


def get_meta_for(
    pdf_path: Path,
    *,
    paper_dir: Path | None = None,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    pdir = Path(paper_dir).resolve() if paper_dir is not None else path.parent
    pdf_key = str(path)
    st = path.stat()
    key = (pdf_key, st.st_mtime_ns, st.st_size)

    with _cache_lock:
        cached = _meta_cache.get(key)

    if cached is not None:
        base_info = dict(cached)
    else:
        pdf_bytes, mtime, snap_ns, snap_size, stable = _read_pdf_snapshot(path)
        key = (pdf_key, snap_ns, snap_size)

        with _mupdf_lock:
            doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
            try:
                pages = [{"w": round(float(p.rect.width) or 1.0, 2), "h": round(float(p.rect.height) or 1.0, 2)} for p in doc]
                toc = [{"level": lvl, "title": title, "page": page} for lvl, title, page in doc.get_toc()]
                try:
                    named_dests = doc.resolve_names() or {}
                except Exception:
                    named_dests = {}
                links_per_page: list[list[dict]] = []
                n_pages = len(doc)
                for p in doc:
                    pw, ph = float(p.rect.width) or 1.0, float(p.rect.height) or 1.0
                    plinks: list[dict] = []
                    for lnk in p.get_links():
                        fr = lnk.get("from")
                        if not fr:
                            continue
                        rect_n = [
                            round(max(0.0, fr.x0 / pw), 4),
                            round(max(0.0, fr.y0 / ph), 4),
                            round(min(1.0, fr.x1 / pw), 4),
                            round(min(1.0, fr.y1 / ph), 4),
                        ]
                        kind = lnk.get("kind")
                        if kind == pymupdf.LINK_URI and lnk.get("uri"):
                            uri = str(lnk["uri"]).strip()
                            if uri.lower().startswith(("http://", "https://", "mailto:")):
                                plinks.append({"r": rect_n, "t": "uri", "u": uri})
                        elif kind in (pymupdf.LINK_GOTO, pymupdf.LINK_NAMED):
                            dst_p = lnk.get("page")
                            to_pt = lnk.get("to")
                            ndest = str(lnk.get("nameddest") or "")
                            is_pdf_bottom_up = (kind == pymupdf.LINK_NAMED)
                            if (dst_p is None or dst_p < 0) and ndest and ndest in named_dests:
                                resolved = named_dests[ndest]
                                dst_p = resolved.get("page")
                                to_pt = resolved.get("to")
                                is_pdf_bottom_up = True
                            if isinstance(dst_p, int) and 0 <= dst_p < n_pages:
                                dpw = float(doc[dst_p].rect.width) or 1.0
                                dph = float(doc[dst_p].rect.height) or 1.0
                                tx, ty = 0.0, 0.0
                                if to_pt is not None:
                                    try:
                                        raw_x = float(to_pt.x) if hasattr(to_pt, "x") else float(to_pt[0])
                                        raw_y = float(to_pt.y) if hasattr(to_pt, "y") else float(to_pt[1])
                                        tx = max(0.0, min(1.0, raw_x / dpw))
                                        y_top = (dph - raw_y) if is_pdf_bottom_up else raw_y
                                        ty = max(0.0, min(1.0, y_top / dph))
                                    except Exception:
                                        tx, ty = 0.0, 0.0
                                entry = {"r": rect_n, "t": "goto", "p": dst_p + 1, "x": round(tx, 4), "y": round(ty, 4)}
                                if ndest:
                                    entry["d"] = ndest
                                plinks.append(entry)
                    links_per_page.append(plinks)
                base_info = {
                    "file": path.name,
                    "pdf_path": str(path),
                    "page_count": n_pages,
                    "mtime": mtime,
                    "mtime_str": time.strftime("%H:%M:%S", time.localtime(mtime)),
                    "pages": pages,
                    "sizes": pages,
                    "toc": toc,
                    "links": links_per_page,
                }
            finally:
                doc.close()

        if stable:
            with _cache_lock:
                _meta_cache.evict_where(lambda k: k[0] == pdf_key and k != key)
                _page_cache.evict_where(lambda k: k[0] == pdf_key and (k[1], k[2]) != (snap_ns, snap_size))
                _text_cache.evict_where(lambda k: k[0] == pdf_key and k != key)
                _meta_cache[key] = dict(base_info)

    sibling_names = [p.name for p in list_pdfs_in(pdir)]
    if default_file:
        sibling_names.sort(key=lambda name: (0 if name == default_file else 1, name.lower()))
    elif path.name in sibling_names:
        sibling_names.sort(key=lambda name: (0 if name == path.name else 1, name.lower()))

    zh_path = resolve_zh_path_for(path, explicit_zh, default_file=default_file)
    raw_zh = None
    if zh_path is not None and zh_path.is_file():
        loaded, err = _load_zh_json(zh_path)
        if err is None and loaded is not None:
            tf = _safe_str(loaded.get("file") or path.name).strip()
            if not tf or tf == path.name:
                raw_zh = loaded
    tex_p, tex_path_str, tex_uri = _resolve_tex_metadata(path, zh_path, raw_zh)

    base_info["paper_dir"] = str(pdir)
    base_info["files"] = sibling_names
    base_info["tex_path"] = tex_path_str
    base_info["tex_uri"] = tex_uri
    base_info["tex_mtime"] = tex_p.stat().st_mtime if tex_p.is_file() else 0.0
    return base_info


def get_meta(filename: str | None) -> dict:
    path = resolve_pdf(filename)
    return get_meta_for(path, paper_dir=PAPER_DIR, explicit_zh=EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None)


def _get_text_layer_full(pdf_path: Path) -> dict:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    pdf_key = str(path)
    st = path.stat()
    key = (pdf_key, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _text_cache.get(key)
        if cached is not None:
            return cached

    pdf_bytes, mtime, snap_ns, snap_size, stable = _read_pdf_snapshot(path)
    key = (pdf_key, snap_ns, snap_size)

    pages_out: list[dict] = []
    with _mupdf_lock:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            for page in doc:
                pw = float(page.rect.width) or 1.0
                ph = float(page.rect.height) or 1.0
                mid = pw / 2.0

                dict_blks = page.get_text("dict").get("blocks", [])
                horiz_spans_for_margin: list[tuple[float, str]] = []
                horiz_lines: list[tuple[int, int, list[tuple[float, float, float, float, str]]]] = []
                for db in dict_blks:
                    if db.get("type") != 0:
                        continue
                    bno = int(db.get("number", 0))
                    for lno, ln in enumerate(db.get("lines", [])):
                        ldir = ln.get("dir", (1.0, 0.0))
                        dx = float(ldir[0]) if len(ldir) >= 1 else 1.0
                        dy = float(ldir[1]) if len(ldir) >= 2 else 0.0
                        if abs(dx) < 0.95 or abs(dy) > 0.30:
                            continue
                        span_items: list[tuple[float, float, float, float, str]] = []
                        for sp in ln.get("spans", []):
                            stxt = str(sp.get("text") or "")
                            if not stxt.strip():
                                continue
                            sb = sp.get("bbox")
                            if not sb or len(sb) != 4:
                                continue
                            sx0, sy0, sx1, sy1 = float(sb[0]), float(sb[1]), float(sb[2]), float(sb[3])
                            span_items.append((sx0, sy0, sx1, sy1, stxt))
                            horiz_spans_for_margin.append((sx0, stxt))
                        if span_items:
                            horiz_lines.append((bno, lno, span_items))

                body_left_x = _estimate_body_left_x(horiz_spans_for_margin, pw)

                raw_runs: list[tuple[float, float, float, float, str, int, int]] = []
                for bno, lno, spans in horiz_lines:
                    filtered_spans = [
                        sp for sp in spans
                        if not _is_margin_line_number(sp[0], sp[2], sp[4], pw, body_left_x)
                    ]
                    if not filtered_spans:
                        continue
                    filtered_spans.sort(key=lambda s: s[0])

                    def _flush_spans(grp: list[tuple[float, float, float, float, str]]) -> None:
                        rx0 = min(x[0] for x in grp)
                        ry0 = min(x[1] for x in grp)
                        rx1 = max(x[2] for x in grp)
                        ry1 = max(x[3] for x in grp)
                        if (ry1 - ry0) > (rx1 - rx0) * 1.8 and (ry1 - ry0) > 20.0:
                            return
                        parts: list[str] = []
                        prev_x1: float | None = None
                        for sx0, _sy0, sx1, _sy1, stxt in grp:
                            if prev_x1 is not None:
                                gap = sx0 - prev_x1
                                if gap > 1.2 and parts and not parts[-1].endswith(" ") and not stxt.startswith(" "):
                                    parts.append(" ")
                            parts.append(stxt)
                            prev_x1 = sx1
                        rtxt = "".join(parts).strip()
                        if rtxt:
                            raw_runs.append((rx0, ry0, rx1, ry1, rtxt, bno, lno))

                    cur = [filtered_spans[0]]
                    for sp in filtered_spans[1:]:
                        if sp[0] - cur[-1][2] > 14.0:
                            _flush_spans(cur)
                            cur = [sp]
                        else:
                            cur.append(sp)
                    _flush_spans(cur)

                wide_cnt = sum(1 for r in raw_runs if (r[2] - r[0]) > pw * 0.56 and r[0] < mid - 40 and r[2] > mid + 40)
                right_prose_cnt = sum(1 for r in raw_runs if r[0] > mid - 8 and (r[2] - r[0]) > pw * 0.24)
                is_onecol = len(raw_runs) > 0 and wide_cnt >= 3 and right_prose_cnt < 3
                if is_onecol:
                    raw_runs.sort(key=lambda r: (round(r[1], 1), r[0]))
                else:
                    top_ids = {
                        i for i, r in enumerate(raw_runs)
                        if r[0] < mid - 55 and r[2] > mid + 55 and r[1] < ph * 0.28
                    }
                    top_full = [raw_runs[i] for i in top_ids]
                    rest = [raw_runs[i] for i in range(len(raw_runs)) if i not in top_ids]
                    left_c = [r for r in rest if (r[0] + r[2]) / 2.0 < mid]
                    right_c = [r for r in rest if (r[0] + r[2]) / 2.0 >= mid]
                    top_full.sort(key=lambda r: (round(r[1], 1), r[0]))
                    left_c.sort(key=lambda r: (round(r[1], 1), r[0]))
                    right_c.sort(key=lambda r: (round(r[1], 1), r[0]))
                    raw_runs = top_full + left_c + right_c

                compact_runs: list[list] = []
                for idx, r in enumerate(raw_runs):
                    rx0, ry0, rx1, ry1, rtxt, bno, _lno = r
                    sep = " "
                    if idx + 1 < len(raw_runs):
                        nxt = raw_runs[idx + 1]
                        if nxt[5] != bno or abs(nxt[1] - ry0) > 22.0:
                            sep = "\n"
                    compact_runs.append([
                        round(rx0, 2),
                        round(ry0, 2),
                        round(max(1.0, rx1 - rx0), 2),
                        round(max(4.0, ry1 - ry0), 2),
                        rtxt,
                        sep,
                    ])
                pages_out.append({"w": round(pw, 2), "h": round(ph, 2), "runs": compact_runs})
        finally:
            doc.close()

    res = {"file": path.name, "mtime": mtime, "pages": pages_out}
    if stable:
        with _cache_lock:
            _text_cache.evict_where(lambda k: k[0] == pdf_key and k != key)
            _text_cache[key] = res
    return res


def get_text_layer_for(pdf_path: Path, page_idx: int | None = None) -> dict:
    full = _get_text_layer_full(pdf_path)
    if page_idx is None:
        return full
    idx = int(page_idx)
    pages = full["pages"]
    if idx < 0 or idx >= len(pages):
        raise IndexError("Page out of range")
    pg = pages[idx]
    return {
        "page": idx,
        "w": pg["w"],
        "h": pg["h"],
        "runs": pg["runs"],
        "file": full["file"],
        "mtime": full["mtime"],
    }


def get_text_layer(filename: str | None) -> dict:
    return get_text_layer_for(resolve_pdf(filename), page_idx=None)


def get_zh_for(
    pdf_path: Path,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    pdf_st = path.stat()
    pdf_mtime = pdf_st.st_mtime
    resolved_name = path.name
    zh_path = resolve_zh_path_for(path, explicit_zh, default_file=default_file)

    lp = paper_lock.lock_path_for(path)
    locks_mtime = lp.stat().st_mtime if lp.exists() else 0.0
    ldata = _call_load_locks(path)
    locks_dict = ldata.get("locks") or {}
    locked_set = set(locks_dict.keys())
    lock_mode = ldata.get("mode", "deny")
    fallback_tex_p, fallback_tex_path, fallback_tex_uri = _resolve_tex_metadata(path, None, None)

    if zh_path is None or not zh_path.is_file():
        return {
            "available": False,
            "file": resolved_name,
            "pdf_path": str(path),
            "zh_path": "",
            "tex": fallback_tex_p.name,
            "tex_path": fallback_tex_path,
            "tex_uri": fallback_tex_uri,
            "title_zh": "",
            "mtime": 0,
            "pdf_mtime": pdf_mtime,
            "locks_mtime": locks_mtime,
            "lock_mode": lock_mode,
            "mode": lock_mode,
            "locks": locks_dict,
            "locked_ids": sorted(locked_set),
            "mtime_str": "--:--:--",
            "note": f"未找到 {path.stem}_zh.json（可用 --zh 指定路径）",
            "error": None,
            "warnings": [],
            "items": [],
            "regions": [],
            "sentences": {},
        }

    zh_st = zh_path.stat()
    mtime = zh_st.st_mtime
    raw, err = _load_zh_json(zh_path)
    if err is not None or raw is None:
        return {
            "available": False,
            "file": resolved_name,
            "pdf_path": str(path),
            "zh_path": str(zh_path),
            "tex": fallback_tex_p.name,
            "tex_path": fallback_tex_path,
            "tex_uri": fallback_tex_uri,
            "title_zh": "",
            "mtime": mtime,
            "pdf_mtime": pdf_mtime,
            "locks_mtime": locks_mtime,
            "lock_mode": lock_mode,
            "mode": lock_mode,
            "locks": locks_dict,
            "locked_ids": sorted(locked_set),
            "mtime_str": "--:--:--",
            "note": None,
            "error": err or "Invalid companion JSON",
            "warnings": [],
            "items": [],
            "regions": [],
            "sentences": {},
        }

    target_file = _safe_str(raw.get("file") or resolved_name).strip()
    if target_file and resolved_name != target_file:
        return {
            "available": False,
            "file": resolved_name,
            "pdf_path": str(path),
            "zh_path": str(zh_path),
            "tex": fallback_tex_p.name,
            "tex_path": fallback_tex_path,
            "tex_uri": fallback_tex_uri,
            "title_zh": "",
            "mtime": mtime,
            "pdf_mtime": pdf_mtime,
            "locks_mtime": locks_mtime,
            "lock_mode": lock_mode,
            "mode": lock_mode,
            "locks": locks_dict,
            "locked_ids": sorted(locked_set),
            "mtime_str": time.strftime("%H:%M:%S", time.localtime(mtime)),
            "note": f"当前中文对照对应 {target_file}",
            "error": None,
            "warnings": [],
            "items": [],
            "regions": [],
            "sentences": {},
        }

    items, item_warnings = _sanitize_zh_items(raw.get("items", []))
    regions, sentence_map = build_regions(
        path,
        pdf_mtime,
        mtime,
        items,
        pdf_cache_ver=(pdf_st.st_mtime_ns, pdf_st.st_size),
        zh_cache_ver=(str(zh_path.resolve()), zh_st.st_size),
    )
    tex_p, tex_path_str, tex_uri = _resolve_tex_metadata(path, zh_path, raw)
    primary_page: dict[str, int] = {}
    for r in regions:
        primary_page.setdefault(r["id"], r["page"])
    for it in items:
        if it["id"] in primary_page:
            it["page"] = primary_page[it["id"]]
        if it["id"] in sentence_map:
            it["sent_map"] = sentence_map[it["id"]]
        it["section_group"] = paper_lock.section_group_key(it)
        it["locked"] = it["id"] in locked_set
    return {
        "available": True,
        "file": resolved_name,
        "pdf_path": str(path),
        "zh_path": str(zh_path),
        "tex": tex_p.name,
        "tex_path": tex_path_str,
        "tex_uri": tex_uri,
        "title_zh": _safe_str(raw.get("title_zh")),
        "mtime": mtime,
        "pdf_mtime": pdf_mtime,
        "locks_mtime": locks_mtime,
        "lock_mode": lock_mode,
        "mode": lock_mode,
        "locks": locks_dict,
        "locked_ids": sorted(locked_set),
        "mtime_str": time.strftime("%H:%M:%S", time.localtime(mtime)),
        "note": None,
        "error": None,
        "warnings": item_warnings,
        "items": items,
        "regions": regions,
        "sentences": sentence_map,
    }


def get_zh_companion(filename: str | None) -> dict:
    return get_zh_for(resolve_pdf(filename), explicit_zh=EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None)


def _render_page_svg_bytes(pdf_path: Path, page_idx: int) -> tuple[bytes, float]:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    pdf_key = str(path)
    st = path.stat()
    key = (pdf_key, st.st_mtime_ns, st.st_size, page_idx, "svg")
    with _cache_lock:
        cached = _page_cache.get(key)
        if cached is not None:
            return cached, st.st_mtime

    pdf_bytes, mtime, snap_ns, snap_size, stable = _read_pdf_snapshot(path)
    key = (pdf_key, snap_ns, snap_size, page_idx, "svg")

    with _mupdf_lock:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            if page_idx < 0 or page_idx >= len(doc):
                raise IndexError("Page out of range")
            page = doc[page_idx]
            svg_str = page.get_svg_image(matrix=pymupdf.Identity, text_as_path=True)
            svg_bytes = svg_str.encode("utf-8")
        finally:
            doc.close()

    if stable:
        with _cache_lock:
            _page_cache.evict_where(lambda k: k[0] == pdf_key and (k[1], k[2]) != (snap_ns, snap_size))
            _page_cache[key] = svg_bytes
    return svg_bytes, mtime


def render_page_svg_for(pdf_path: Path, page_idx: int) -> str:
    svg_bytes, _ = _render_page_svg_bytes(pdf_path, int(page_idx))
    return svg_bytes.decode("utf-8")


def render_page_svg(filename: str | None, page_idx: int) -> tuple[bytes, float]:
    return _render_page_svg_bytes(resolve_pdf(filename), int(page_idx))


def _render_page_png_bytes(pdf_path: Path, page_idx: int, scale: float = RENDER_SCALE) -> tuple[bytes, float]:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    clamped_scale = round(max(0.25, min(5.0, float(scale))), 3)
    pdf_key = str(path)
    st = path.stat()
    key = (pdf_key, st.st_mtime_ns, st.st_size, page_idx, f"png@{clamped_scale}")
    with _cache_lock:
        cached = _page_cache.get(key)
        if cached is not None:
            return cached, st.st_mtime

    pdf_bytes, mtime, snap_ns, snap_size, stable = _read_pdf_snapshot(path)
    key = (pdf_key, snap_ns, snap_size, page_idx, f"png@{clamped_scale}")

    with _mupdf_lock:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            if page_idx < 0 or page_idx >= len(doc):
                raise IndexError("Page out of range")
            page = doc[page_idx]
            pix = page.get_pixmap(matrix=pymupdf.Matrix(clamped_scale, clamped_scale), alpha=False)
            png_bytes = pix.tobytes("png")
        finally:
            doc.close()

    if stable:
        with _cache_lock:
            _page_cache.evict_where(lambda k: k[0] == pdf_key and (k[1], k[2]) != (snap_ns, snap_size))
            _page_cache[key] = png_bytes
    return png_bytes, mtime


def render_page_png_b64_for(pdf_path: Path, page_idx: int, zoom: float = 2.0) -> str:
    png_bytes, _ = _render_page_png_bytes(pdf_path, int(page_idx), scale=zoom)
    return base64.b64encode(png_bytes).decode("ascii")


def render_page_png(filename: str | None, page_idx: int) -> tuple[bytes, float]:
    return _render_page_png_bytes(resolve_pdf(filename), int(page_idx), scale=RENDER_SCALE)


def search_pdf_for(pdf_path: Path, query: str) -> list[dict]:
    q = query.strip()
    if not q:
        return []
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    pdf_bytes, _, _, _, _ = _read_pdf_snapshot(path)
    matches = []
    with _mupdf_lock:
        doc = pymupdf.open(stream=pdf_bytes, filetype="pdf")
        try:
            q_lower = q.lower()
            for idx, page in enumerate(doc):
                text = page.get_text("text")
                text_lower = text.lower()
                pos = text_lower.find(q_lower)
                if pos != -1:
                    count = text_lower.count(q_lower)
                    start = max(0, pos - 40)
                    end = min(len(text), pos + len(q) + 60)
                    snippet = " ".join(text[start:end].split())
                    matches.append({"page": idx + 1, "count": count, "snippet": snippet})
        finally:
            doc.close()
    return matches


def search_pdf(filename: str | None, query: str) -> list[dict]:
    return search_pdf_for(resolve_pdf(filename), query)


def _load_companion_items_for_tex(
    pdf_path: Path,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> tuple[Path | None, dict | None, list[dict]]:
    zh_path = resolve_zh_path_for(pdf_path, explicit_zh, default_file=default_file)
    if zh_path is None or not zh_path.is_file():
        return zh_path, None, []
    raw_zh, err = _load_zh_json(zh_path)
    if err is not None or raw_zh is None:
        return zh_path, None, []
    target_file = _safe_str(raw_zh.get("file") or pdf_path.name).strip()
    if target_file and target_file != pdf_path.name:
        return zh_path, None, []
    items, _ = _sanitize_zh_items(raw_zh.get("items", []))
    return zh_path, raw_zh, items


def _compute_tex_span_map(tex_text: str, items: list[dict]) -> dict[str, list[int]]:
    if not tex_text or not items or not hasattr(paper_lock, "locate_tex_spans"):
        return {}
    try:
        raw_spans = paper_lock.locate_tex_spans(tex_text, items)
    except Exception:
        return {}
    out: dict[str, list[int]] = {}
    for cid, sp in (raw_spans or {}).items():
        if isinstance(sp, dict) and isinstance(sp.get("start_line"), int) and isinstance(sp.get("end_line"), int):
            out[cid] = [int(sp["start_line"]), int(sp["end_line"])]
    return out


def _build_project_tex_index(
    root_tex: Path,
    items: list[dict],
    locked_set: set[str],
) -> tuple[list[dict], dict[str, dict]]:
    if not root_tex.is_file():
        return [], {}
    proj_files = (
        paper_lock.discover_tex_project_files(root_tex)
        if hasattr(paper_lock, "discover_tex_project_files")
        else [{"rel": root_tex.name, "path": root_tex, "is_root": True}]
    )
    proj_spans = (
        paper_lock.locate_project_tex_spans(root_tex, items)
        if (items and hasattr(paper_lock, "locate_project_tex_spans"))
        else {}
    )
    item_files: dict[str, dict] = {}
    counts_by_rel: dict[str, int] = {}
    locked_by_rel: dict[str, int] = {}
    for cid, sp in (proj_spans or {}).items():
        if not isinstance(sp, dict):
            continue
        sl, el = sp.get("start_line"), sp.get("end_line")
        if isinstance(sl, int) and isinstance(el, int):
            rel = str(sp.get("tex_rel") or root_tex.name)
            item_files[cid] = {"rel": rel, "span": [int(sl), int(el)]}
            counts_by_rel[rel] = counts_by_rel.get(rel, 0) + 1
            if cid in locked_set:
                locked_by_rel[rel] = locked_by_rel.get(rel, 0) + 1

    tex_files: list[dict] = []
    for pf in proj_files:
        fp = Path(pf["path"])
        rel = str(pf["rel"])
        lc = 0
        if fp.is_file():
            try:
                txt = fp.read_text(encoding="utf-8-sig", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                lc = len(txt.split("\n")) if txt else 1
            except OSError:
                lc = 0
        tex_files.append({
            "rel": rel,
            "is_root": bool(pf.get("is_root")),
            "lines": lc,
            "item_count": counts_by_rel.get(rel, 0),
            "locked_count": locked_by_rel.get(rel, 0),
        })
    return tex_files, item_files


_EDITABLE_TEXT_EXTS = frozenset({".tex", ".bib", ".cls", ".sty", ".bst", ".txt", ".md"})
_EDITABLE_SPECIAL_NAMES = frozenset({".gitignore", "latexmkrc", ".latexmkrc"})
_ASSET_EXTS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".svg", ".eps", ".webp"})
_UPLOADABLE_ASSET_EXTS = frozenset({".pdf", ".png", ".jpg", ".jpeg", ".svg", ".webp"})
_SKIP_PROJECT_DIRS = frozenset({
    ".git", ".hg", ".svn", ".paper_viewer", "__pycache__", "node_modules",
    ".pytest_cache", ".vscode", ".idea", ".venv", "venv",
})
_BUILD_ARTIFACT_EXTS = frozenset({
    ".aux", ".bbl", ".blg", ".log", ".out", ".toc", ".lof", ".lot",
    ".fls", ".fdb_latexmk", ".gz", ".nav", ".snm", ".vrb", ".bcf",
    ".xml", ".dvi", ".ps", ".tmp", ".synctex",
})
_MAX_UPLOAD_ASSET_BYTES = 6 * 1024 * 1024  # 6 MiB decoded (fits inside 8 MiB JSON POST cap)


def _is_forbidden_project_rel(norm_rel: str, name: str) -> bool:
    low_rel = norm_rel.replace("\\", "/").lower()
    low_name = name.lower()
    parts = [p for p in low_rel.split("/") if p]
    if any(p in _SKIP_PROJECT_DIRS for p in parts):
        return True
    if low_name.endswith(".locks.json") or low_name.endswith("_zh.json"):
        return True
    return False


def _resolve_project_file(
    root_tex: Path,
    rel_path: str | None,
    *,
    allowed_kind: str = "editable",
) -> tuple[Path, str]:
    """Resolve a relative project file strictly confined inside `root_tex.parent`."""
    root_p = Path(root_tex).resolve()
    root_dir = root_p.parent
    rel_raw = (rel_path or "").strip().replace("\\", "/")
    if not rel_raw or rel_raw == root_p.name:
        return root_p, root_p.name
    if rel_raw.startswith("/") or ":" in rel_raw or rel_raw.startswith("~"):
        raise ValueError(f"Invalid relative project path: {rel_path!r}")
    cand = (root_dir / rel_raw).resolve()
    try:
        norm_rel = cand.relative_to(root_dir).as_posix()
    except ValueError as exc:
        raise ValueError(f"Project file escapes manuscript directory: {rel_path!r}") from exc
    if _is_forbidden_project_rel(norm_rel, cand.name):
        raise ValueError(f"Protected or internal path is not allowed: {rel_path!r}")

    suf = cand.suffix.lower()
    is_editable = (suf in _EDITABLE_TEXT_EXTS) or (cand.name.lower() in _EDITABLE_SPECIAL_NAMES)
    is_asset = suf in _ASSET_EXTS
    if allowed_kind == "editable" and not is_editable:
        raise ValueError(f"Refusing non-editable file type: {cand.name}")
    if allowed_kind == "asset" and not is_asset:
        raise ValueError(f"Unsupported asset file type: {cand.name}")
    if allowed_kind == "upload_asset" and suf not in _UPLOADABLE_ASSET_EXTS:
        raise ValueError(f"Unsupported upload asset type: {cand.name}")
    if allowed_kind == "any_project" and not (is_editable or is_asset):
        raise ValueError(f"Unsupported project file type: {cand.name}")
    return cand, norm_rel


def _extract_project_symbols(root_tex: Path) -> dict[str, Any]:
    """Extract BibTeX citation keys, LaTeX \\label targets, custom macros, and figure assets for autocomplete."""
    root_p = Path(root_tex).resolve()
    root_dir = root_p.parent
    citations: list[dict[str, str]] = []
    seen_cite: set[str] = set()
    labels: list[dict[str, Any]] = []
    seen_labels: set[str] = set()
    macros: list[str] = []
    seen_macros: set[str] = set()
    figures: list[str] = []

    bib_entry_re = re.compile(r"@([a-zA-Z]+)\s*\{\s*([^,\s}]+)\s*,")
    bib_field_re = re.compile(r"\b(title|author|year)\s*=\s*(?:\{((?:[^{}]|\{[^{}]*\})*)\}|\"([^\"]*)\"|(\d{4}))", re.I)
    label_re = re.compile(r"\\label(?:\[[^\]]*\])?\{([^}]+)\}")
    macro_re = re.compile(r"\\(?:newcommand|renewcommand|providecommand|DeclareRobustCommand)\*?\s*\{\\([a-zA-Z]+)\}")

    total_bib_bytes = 0
    for cur_dir, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_PROJECT_DIRS and not d.startswith("."))
        cur_p = Path(cur_dir)
        try:
            rel_dir = cur_p.relative_to(root_dir)
            if len(rel_dir.parts) > 4:
                dirs[:] = []
                continue
        except ValueError:
            continue

        for fname in sorted(files):
            fp = cur_p / fname
            try:
                rel = fp.relative_to(root_dir).as_posix()
            except ValueError:
                continue
            if _is_forbidden_project_rel(rel, fname):
                continue
            suf = fp.suffix.lower()

            if suf == ".bib" and total_bib_bytes < 2 * 1024 * 1024:
                try:
                    raw = fp.read_text(encoding="utf-8-sig", errors="replace")
                    total_bib_bytes += len(raw)
                except OSError:
                    continue
                matches = list(bib_entry_re.finditer(raw))
                for idx, m in enumerate(matches):
                    etype = m.group(1).lower()
                    if etype in ("string", "preamble", "comment"):
                        continue
                    key = m.group(2).strip()
                    if not key or key in seen_cite:
                        continue
                    seen_cite.add(key)
                    end_pos = matches[idx + 1].start() if idx + 1 < len(matches) else len(raw)
                    chunk = raw[m.end():min(end_pos, m.end() + 1200)]
                    meta: dict[str, str] = {"key": key, "title": "", "author": "", "year": ""}
                    for fm in bib_field_re.finditer(chunk):
                        fk = fm.group(1).lower()
                        fv = (fm.group(2) or fm.group(3) or fm.group(4) or "").strip()
                        fv = re.sub(r"\s+", " ", fv.replace("{", "").replace("}", ""))
                        if fk in meta and not meta[fk]:
                            meta[fk] = fv[:100]
                    citations.append(meta)
                    if len(citations) >= 800:
                        break

            elif suf == ".tex":
                try:
                    raw = fp.read_text(encoding="utf-8-sig", errors="replace")
                except OSError:
                    continue
                for ln_no, ln in enumerate(raw.splitlines(), 1):
                    clean_ln = ln.split("%", 1)[0]
                    for lm in label_re.finditer(clean_ln):
                        lbl = lm.group(1).strip()
                        if lbl and lbl not in seen_labels and len(labels) < 800:
                            seen_labels.add(lbl)
                            labels.append({"label": lbl, "file": rel, "line": ln_no})
                    if fp == root_p or ln_no <= 200:
                        for mm in macro_re.finditer(clean_ln):
                            mname = "\\" + mm.group(1)
                            if mname not in seen_macros and len(macros) < 300:
                                seen_macros.add(mname)
                                macros.append(mname)

            elif suf in _ASSET_EXTS:
                # Skip root compiled manuscript PDF from insertable figures list
                if fp.parent == root_dir and suf == ".pdf" and fp.stem == root_p.stem:
                    continue
                if len(figures) < 400:
                    figures.append(rel)

    citations.sort(key=lambda x: x["key"].lower())
    labels.sort(key=lambda x: x["label"].lower())
    macros.sort(key=str.lower)
    figures.sort(key=str.lower)
    return {
        "citations": citations,
        "labels": labels,
        "macros": macros,
        "figures": figures,
    }


def list_project_files_for(
    pdf_path: Path,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    """List modular project files (TeX, Bib, styles, figures) and autocomplete symbols."""
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    zh_path, raw_zh, items = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, _root_str, _root_uri = _resolve_tex_metadata(path, zh_path, raw_zh)
    root_dir = root_tex.parent.resolve()
    ldata = _call_load_locks(path)
    locked_set = set((ldata.get("locks") or {}).keys())
    tex_files, _item_files = _build_project_tex_index(root_tex, items, locked_set)
    tex_by_rel = {tf["rel"]: tf for tf in tex_files}

    entries: list[dict[str, Any]] = []
    seen_rels: set[str] = set()
    for cur_dir, dirs, files in os.walk(root_dir):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_PROJECT_DIRS and not d.startswith("."))
        cur_p = Path(cur_dir)
        try:
            rel_dir = cur_p.relative_to(root_dir)
            if len(rel_dir.parts) > 4:
                dirs[:] = []
                continue
        except ValueError:
            continue
        for fname in sorted(files):
            fp = cur_p / fname
            try:
                rel = fp.relative_to(root_dir).as_posix()
            except ValueError:
                continue
            if _is_forbidden_project_rel(rel, fname):
                continue
            suf = fp.suffix.lower()
            if suf in _BUILD_ARTIFACT_EXTS and fname.lower() not in _EDITABLE_SPECIAL_NAMES:
                continue
            if fp.parent == root_dir and suf == ".pdf" and fp.stem == root_tex.stem:
                continue
            is_editable = (suf in _EDITABLE_TEXT_EXTS) or (fname.lower() in _EDITABLE_SPECIAL_NAMES)
            is_asset = suf in _ASSET_EXTS
            if not (is_editable or is_asset):
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            if suf == ".tex":
                kind = "tex"
            elif suf == ".bib":
                kind = "bib"
            elif suf in (".sty", ".cls", ".bst"):
                kind = "style"
            elif is_asset:
                kind = "asset"
            else:
                kind = "other"
            tinfo = tex_by_rel.get(rel)
            dir_part = str(rel_dir.as_posix()) if rel_dir.parts else ""
            entries.append({
                "rel": rel,
                "dir": dir_part,
                "name": fname,
                "kind": kind,
                "editable": is_editable,
                "size": st.st_size,
                "mtime": st.st_mtime,
                "is_root": bool(tinfo["is_root"]) if tinfo else (rel == root_tex.name),
                "included": bool(tinfo is not None),
                "lines": int(tinfo["lines"]) if tinfo else 0,
                "locked_count": int(tinfo["locked_count"]) if tinfo else 0,
            })
            seen_rels.add(rel)
            if len(entries) >= 500:
                break
        if len(entries) >= 500:
            break

    kind_rank = {"tex": 0, "bib": 1, "style": 2, "asset": 3, "other": 4}
    entries.sort(key=lambda e: (0 if e["is_root"] else 1, kind_rank.get(e["kind"], 9), e["dir"], e["name"].lower()))
    symbols = _extract_project_symbols(root_tex)
    return {
        "ok": True,
        "file": path.name,
        "root_tex": root_tex.name,
        "root_dir": str(root_dir),
        "files": entries,
        "symbols": symbols,
    }


def manage_project_file_for(
    pdf_path: Path,
    *,
    action: str,
    rel_path: str,
    new_rel_path: str | None = None,
    content_b64: str | None = None,
    text_content: str | None = None,
    overwrite: bool = False,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    """Create/rename editable files or upload/preview figure assets strictly within the paper directory."""
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    zh_path, raw_zh, _items = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, _root_str, _root_uri = _resolve_tex_metadata(path, zh_path, raw_zh)

    act = (action or "").strip().lower()
    if act == "create_file":
        target, norm_rel = _resolve_project_file(root_tex, rel_path, allowed_kind="editable")
        if target.exists() and not overwrite:
            raise ValueError(f"File already exists: {norm_rel}")
        target.parent.mkdir(parents=True, exist_ok=True)
        init_txt = text_content if isinstance(text_content, str) else ""
        if not init_txt and target.suffix.lower() == ".tex":
            depth = len(Path(norm_rel).parts) - 1
            rel_root = ("../" * depth) + root_tex.name
            init_txt = f"% !TeX root = {rel_root}\n"
        target.write_text(init_txt, encoding="utf-8")
        return {"ok": True, "action": act, "rel": norm_rel, "size": target.stat().st_size}

    if act == "rename_file":
        if not new_rel_path or not isinstance(new_rel_path, str):
            raise ValueError("'new_rel_path' is required for rename_file.")
        src, src_rel = _resolve_project_file(root_tex, rel_path, allowed_kind="any_project")
        dst, dst_rel = _resolve_project_file(root_tex, new_rel_path, allowed_kind="any_project")
        if not src.is_file():
            raise FileNotFoundError(f"Source file not found: {src_rel}")
        if src == root_tex.resolve():
            raise ValueError("Refusing to rename the main root TeX entry file.")
        if src == path.resolve():
            raise ValueError("Refusing to rename the active PDF file.")
        if dst.exists():
            raise ValueError(f"Destination already exists: {dst_rel}")
        # Protect files that hold active paragraph/section locks
        ldata = _call_load_locks(path)
        norm_src_rel = os.path.normcase(src_rel)
        for cid, entry in (ldata.get("locks") or {}).items():
            if isinstance(entry, dict):
                erel = os.path.normcase(str(entry.get("tex_rel") or root_tex.name).replace("\\", "/"))
                if erel == norm_src_rel:
                    raise ValueError(f"Cannot rename {src_rel}: contains locked item '{cid}'. Unlock it first.")
        dst.parent.mkdir(parents=True, exist_ok=True)
        src.rename(dst)
        return {"ok": True, "action": act, "old_rel": src_rel, "rel": dst_rel}

    if act == "upload_asset":
        if not isinstance(content_b64, str) or not content_b64.strip():
            raise ValueError("'content_b64' is required for upload_asset.")
        target, norm_rel = _resolve_project_file(root_tex, rel_path, allowed_kind="upload_asset")
        if target.exists() and not overwrite:
            raise ValueError(f"Asset already exists: {norm_rel}")
        raw_b64 = content_b64.strip()
        if "," in raw_b64 and raw_b64.lower().startswith("data:"):
            raw_b64 = raw_b64.split(",", 1)[1]
        try:
            raw_bytes = base64.b64decode(raw_b64, validate=True)
        except Exception as exc:
            raise ValueError(f"Invalid base64 payload: {exc}") from exc
        if len(raw_bytes) > _MAX_UPLOAD_ASSET_BYTES:
            raise ValueError(f"Asset exceeds {_MAX_UPLOAD_ASSET_BYTES // (1024 * 1024)} MiB limit.")
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp", delete=False) as tf:
                tmp_path = Path(tf.name)
                tf.write(raw_bytes)
                tf.flush()
                os.fsync(tf.fileno())
            os.replace(tmp_path, target)
            tmp_path = None
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
        snippet = f"\\includegraphics[width=\\linewidth]{{{norm_rel}}}"
        return {"ok": True, "action": act, "rel": norm_rel, "size": len(raw_bytes), "include_snippet": snippet}

    if act == "preview_asset":
        target, norm_rel = _resolve_project_file(root_tex, rel_path, allowed_kind="asset")
        if not target.is_file():
            raise FileNotFoundError(f"Asset not found: {norm_rel}")
        suf = target.suffix.lower()
        size = target.stat().st_size
        if suf == ".pdf":
            pdf_bytes = target.read_bytes()
            with _mupdf_lock:
                with pymupdf.open(stream=pdf_bytes, filetype="pdf") as adoc:
                    pcount = len(adoc)
                    if pcount == 0:
                        raise ValueError("Empty PDF asset.")
                    pg = adoc[0]
                    mat = pymupdf.Matrix(1.6, 1.6)
                    pix = pg.get_pixmap(matrix=mat, alpha=False)
                    png_bytes = pix.tobytes("png")
                    w, h = pix.width, pix.height
            data_uri = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
            return {
                "ok": True, "action": act, "rel": norm_rel, "mime": "application/pdf",
                "data_uri": data_uri, "width": w, "height": h, "page_count": pcount, "size": size,
                "include_snippet": f"\\includegraphics[width=\\linewidth]{{{norm_rel}}}",
            }
        if suf in (".png", ".jpg", ".jpeg", ".webp", ".svg"):
            if size > 4 * 1024 * 1024:
                raise ValueError("Image asset too large to preview inline (>4 MiB).")
            mime = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
            raw_bytes = target.read_bytes()
            data_uri = f"data:{mime};base64," + base64.b64encode(raw_bytes).decode("ascii")
            return {
                "ok": True, "action": act, "rel": norm_rel, "mime": mime,
                "data_uri": data_uri, "size": size,
                "include_snippet": f"\\includegraphics[width=\\linewidth]{{{norm_rel}}}",
            }
        return {
            "ok": True, "action": act, "rel": norm_rel, "mime": "application/octet-stream",
            "data_uri": "", "size": size,
            "include_snippet": f"\\includegraphics[width=\\linewidth]{{{norm_rel}}}",
        }

    raise ValueError(f"Unsupported project file action: {action!r}")


def get_tex_for(
    pdf_path: Path,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
    tex_rel: str | None = None,
) -> dict:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    zh_path, raw_zh, items = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, root_tex_path_str, _root_uri = _resolve_tex_metadata(path, zh_path, raw_zh)
    ldata = _call_load_locks(path)
    locked_ids = sorted((ldata.get("locks") or {}).keys())
    locked_set = set(locked_ids)

    if tex_rel and not str(tex_rel).strip().lower().endswith(".tex"):
        tex_p, active_rel = _resolve_project_file(root_tex, tex_rel, allowed_kind="editable")
    elif hasattr(paper_lock, "resolve_project_subfile"):
        tex_p, active_rel = paper_lock.resolve_project_subfile(root_tex, tex_rel)
    else:
        tex_p, active_rel = root_tex, root_tex.name

    tex_files, item_files = _build_project_tex_index(root_tex, items, locked_set)

    if not tex_p.is_file():
        return {
            "available": False,
            "file": path.name,
            "pdf_path": str(path),
            "tex": active_rel,
            "root_tex": root_tex.name,
            "tex_rel": active_rel,
            "tex_path": str(tex_p),
            "tex_uri": "",
            "tex_files": tex_files,
            "item_files": item_files,
            "content": "",
            "line_count": 0,
            "mtime": 0.0,
            "mtime_str": "--:--:--",
            "crlf": False,
            "spans": {},
            "locked_ids": locked_ids,
            "error": f"未找到对应的 LaTeX 源码文件：{tex_p}",
        }

    raw_bytes = tex_p.read_bytes()
    has_crlf = b"\r\n" in raw_bytes
    text = raw_bytes.decode("utf-8-sig", errors="replace")
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    st = tex_p.stat()
    if item_files:
        spans = {cid: info["span"] for cid, info in item_files.items() if info["rel"] == active_rel}
    else:
        spans = _compute_tex_span_map(norm_text, items)
    line_count = len(norm_text.split("\n")) if norm_text else 1
    try:
        target_uri = tex_p.resolve().as_uri()
    except ValueError:
        target_uri = ""

    return {
        "available": True,
        "file": path.name,
        "pdf_path": str(path),
        "tex": active_rel,
        "root_tex": root_tex.name,
        "tex_rel": active_rel,
        "tex_path": str(tex_p) if active_rel != root_tex.name else (root_tex_path_str or str(tex_p)),
        "tex_uri": target_uri,
        "tex_files": tex_files,
        "item_files": item_files,
        "content": norm_text,
        "line_count": line_count,
        "mtime": st.st_mtime,
        "mtime_str": time.strftime("%H:%M:%S", time.localtime(st.st_mtime)),
        "crlf": has_crlf,
        "spans": spans,
        "locked_ids": locked_ids,
        "error": None,
    }


def get_tex(filename: str | None, tex_rel: str | None = None) -> dict:
    return get_tex_for(
        resolve_pdf(filename),
        explicit_zh=EXPLICIT_ZH_PATH,
        default_file=DEFAULT_FILE or None,
        tex_rel=tex_rel,
    )


def save_tex_for(
    pdf_path: Path,
    content: str,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
    expected_mtime: float | None = None,
    force: bool = False,
    tex_rel: str | None = None,
) -> dict:
    if not isinstance(content, str):
        raise ValueError("'content' must be a string.")
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")

    zh_path, raw_zh, items = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, root_tex_path_str, _root_uri = _resolve_tex_metadata(path, zh_path, raw_zh)
    if tex_rel and not str(tex_rel).strip().lower().endswith(".tex"):
        tex_p, active_rel = _resolve_project_file(root_tex, tex_rel, allowed_kind="editable")
    elif hasattr(paper_lock, "resolve_project_subfile"):
        tex_p, active_rel = paper_lock.resolve_project_subfile(root_tex, tex_rel)
    else:
        tex_p, active_rel = root_tex, root_tex.name

    is_allowed_ext = (tex_p.suffix.lower() in _EDITABLE_TEXT_EXTS) or (tex_p.name.lower() in _EDITABLE_SPECIAL_NAMES)
    if (not is_allowed_ext) or tex_p.name.lower().endswith(".locks.json") or tex_p.name.lower().endswith("_zh.json"):
        raise ValueError(f"Refusing to write non-editable file: {tex_p.name}")
    if not tex_p.is_file():
        raise FileNotFoundError(f"Source file not found: {tex_p}")

    cur_st = tex_p.stat()
    if expected_mtime is not None and not force:
        try:
            exp_mt = float(expected_mtime)
        except (TypeError, ValueError):
            exp_mt = None
        if exp_mt is not None and exp_mt > 0 and abs(cur_st.st_mtime - exp_mt) > 0.05:
            return {
                "ok": False,
                "conflict": True,
                "tex": active_rel,
                "tex_rel": active_rel,
                "tex_path": str(tex_p),
                "current_mtime": cur_st.st_mtime,
                "mtime_str": time.strftime("%H:%M:%S", time.localtime(cur_st.st_mtime)),
                "error": f"磁盘上的 {active_rel} 已被外部更新；请先点「重读」合并，或再次点击保存强制覆盖。",
            }

    old_bytes = tex_p.read_bytes()
    use_crlf = b"\r\n" in old_bytes
    norm_text = content.replace("\r\n", "\n").replace("\r", "\n")
    out_newline = "\r\n" if use_crlf else "\n"

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline=out_newline,
            dir=tex_p.parent,
            prefix=f".{tex_p.name}.",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = Path(tf.name)
            tf.write(norm_text)
            tf.flush()
            os.fsync(tf.fileno())

        last_err: OSError | None = None
        for attempt in range(8):
            try:
                os.replace(tmp_path, tex_p)
                tmp_path = None
                last_err = None
                break
            except PermissionError as exc:
                last_err = exc
                time.sleep(0.01 * (attempt + 1))
        if last_err is not None:
            raise last_err
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass

    # Re-anchor existing paragraph/section locks across the project after human author edit
    locked_set: set[str] = set()
    with _locks_io_lock:
        try:
            ldata = paper_lock.load_locks(path, strict=False)
            locks_dict = ldata.get("locks") if isinstance(ldata.get("locks"), dict) else {}
            locked_set = set(locks_dict.keys())
            if tex_p.suffix.lower() == ".tex" and locks_dict and items:
                if hasattr(paper_lock, "locate_project_tex_spans"):
                    located = paper_lock.locate_project_tex_spans(root_tex, items)
                elif hasattr(paper_lock, "locate_tex_spans"):
                    located = paper_lock.locate_tex_spans(norm_text, items)
                else:
                    located = {}
                updated_any = False
                for cid, entry in list(locks_dict.items()):
                    if cid in located and isinstance(entry, dict):
                        sp = located[cid]
                        snip = sp.get("tex_snippet", "")
                        if sp.get("tex_rel"):
                            entry["tex_rel"] = str(sp["tex_rel"])
                        entry["tex_start_line"] = sp["start_line"]
                        entry["tex_end_line"] = sp["end_line"]
                        entry["tex_snippet"] = snip
                        entry["tex_sha256"] = paper_lock._sha256(snip)
                        if "tex_chunks" in sp:
                            entry["tex_chunks"] = sp["tex_chunks"]
                        if "tex_chunk_lines" in sp:
                            entry["tex_chunk_lines"] = sp["tex_chunk_lines"]
                        updated_any = True
                if updated_any:
                    paper_lock.save_locks(path, ldata)
        except Exception:
            pass

    tex_files, item_files = _build_project_tex_index(root_tex, items, locked_set)
    if item_files:
        spans = {cid: info["span"] for cid, info in item_files.items() if info["rel"] == active_rel}
    else:
        spans = _compute_tex_span_map(norm_text, items)

    new_st = tex_p.stat()
    line_count = len(norm_text.split("\n")) if norm_text else 1
    try:
        target_uri = tex_p.resolve().as_uri()
    except ValueError:
        target_uri = ""
    return {
        "ok": True,
        "conflict": False,
        "file": path.name,
        "tex": active_rel,
        "root_tex": root_tex.name,
        "tex_rel": active_rel,
        "tex_path": str(tex_p) if active_rel != root_tex.name else (root_tex_path_str or str(tex_p)),
        "tex_uri": target_uri,
        "tex_files": tex_files,
        "item_files": item_files,
        "line_count": line_count,
        "mtime": new_st.st_mtime,
        "mtime_str": time.strftime("%H:%M:%S", time.localtime(new_st.st_mtime)),
        "spans": spans,
    }


def _parse_latex_diagnostics_rich(
    log_text: str,
    *,
    blg_text: str = "",
    root_tex_name: str = "",
) -> tuple[list[dict], list[str], list[dict]]:
    """Parse LaTeX `.log` and optional BibTeX `.blg` into (errors, legacy_warnings, rich_diagnostics)."""
    errors: list[dict] = []
    warnings: list[str] = []
    diagnostics: list[dict] = []
    if not log_text and not blg_text:
        return errors, warnings, diagnostics

    file_stack: list[str] = [root_tex_name] if root_tex_name else []
    open_file_re = re.compile(r"\((?:\./|\.\\)?([^\s()\"']+\.(?:tex|sty|cls|bbl|bib))", re.I)

    def _cur_tex_file() -> str:
        for fn in reversed(file_stack):
            if fn.lower().endswith(".tex"):
                return fn
        return root_tex_name

    lines = (log_text or "").splitlines()
    i = 0
    while i < len(lines):
        ln = lines[i]
        s = ln.strip()

        # Lightweight paren-based TeX input file tracking
        for m_of in open_file_re.finditer(ln):
            rel_f = m_of.group(1).replace("\\", "/").lstrip("./")
            if rel_f and not rel_f.startswith("/") and ":" not in rel_f:
                file_stack.append(rel_f)
        if ")" in ln and len(file_stack) > 1:
            n_open = ln.count("(")
            n_close = ln.count(")")
            for _ in range(max(0, n_close - n_open)):
                if len(file_stack) > 1:
                    file_stack.pop()

        cur_f = _cur_tex_file()

        if s.startswith("!"):
            msg = s[1:].strip() or s
            line_num: int | None = None
            for j in range(i + 1, min(len(lines), i + 8)):
                m_ln = re.match(r"^l\.(\d+)\b", lines[j].strip())
                if m_ln:
                    line_num = int(m_ln.group(1))
                    snippet = lines[j].strip()[len(m_ln.group(0)):].strip()
                    if snippet:
                        msg = f"{msg} ({snippet[:90]})"
                    break
            item = {"severity": "error", "category": "latex", "file": cur_f, "line": line_num, "message": msg}
            if len(errors) < 20:
                errors.append({"line": line_num, "message": msg, "file": cur_f})
            if len(diagnostics) < 80:
                diagnostics.append(item)
        else:
            m_fl = re.match(r"^(?:\./|\.\\)?([^:\s]+\.tex):(\d+):\s*(.+)$", s)
            if m_fl and ("error" in s.lower() or "undefined" in s.lower() or "missing" in s.lower()):
                ef = m_fl.group(1).replace("\\", "/")
                eln = int(m_fl.group(2))
                emsg = m_fl.group(3).strip()
                if len(errors) < 20:
                    errors.append({"line": eln, "message": emsg, "file": ef})
                if len(diagnostics) < 80:
                    diagnostics.append({"severity": "error", "category": "latex", "file": ef, "line": eln, "message": emsg})
            elif "Overfull \\hbox" in s or "Overfull \\vbox" in s:
                if len(warnings) < 24:
                    warnings.append(s)
                m_at = re.search(r"at lines?\s+(\d+)", s)
                wln = int(m_at.group(1)) if m_at else None
                if len(diagnostics) < 80:
                    diagnostics.append({"severity": "warning", "category": "box", "file": cur_f, "line": wln, "message": s})
            elif s.startswith(("LaTeX Warning:", "Package natbib Warning:", "Package hyperref Warning:", "Package cleveref Warning:")):
                # Join single continuation line if TeX wrapped the warning
                full_w = s
                if i + 1 < len(lines) and lines[i + 1].startswith(("               ", "                ", "(")):
                    nxt = lines[i + 1].strip()
                    if nxt and not nxt.startswith(("!", "LaTeX ", "Package ", "Overfull", "Underfull")):
                        full_w = f"{s} {nxt}"
                m_in = re.search(r"on input line (\d+)", full_w)
                wln = int(m_in.group(1)) if m_in else None
                cat = "ref" if ("Citation" in full_w or "Reference" in full_w or "Label" in full_w) else "warning"
                if len(warnings) < 24:
                    warnings.append(full_w)
                if len(diagnostics) < 80:
                    diagnostics.append({"severity": "warning", "category": cat, "file": cur_f, "line": wln, "message": full_w})
        i += 1

    if blg_text:
        for bln in blg_text.splitlines():
            bs = bln.strip()
            if bs.startswith("Warning--") or "error message" in bs.lower():
                sev = "error" if "error message" in bs.lower() else "warning"
                if len(warnings) < 24 and sev == "warning":
                    warnings.append(f"BibTeX: {bs}")
                if len(diagnostics) < 80:
                    diagnostics.append({"severity": sev, "category": "bibtex", "file": "", "line": None, "message": f"BibTeX: {bs}"})

    return errors, warnings, diagnostics


def _parse_latex_log_diagnostics(log_text: str) -> tuple[list[dict], list[str]]:
    errors, warnings, _diag = _parse_latex_diagnostics_rich(log_text)
    return errors, warnings


def compile_tex_for(
    pdf_path: Path,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
    engine: str = "auto",
    run_bibtex: bool | str = "auto",
) -> dict:
    path = Path(pdf_path).resolve()
    zh_path, raw_zh, _ = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    tex_p, tex_path_str, _ = _resolve_tex_metadata(path, zh_path, raw_zh)
    if not tex_p.is_file():
        raise FileNotFoundError(f"TeX source file not found: {tex_p}")

    work_dir = tex_p.parent.resolve()
    tex_text = tex_p.read_text(encoding="utf-8-sig", errors="replace")

    chosen = (engine or "auto").strip().lower()
    if chosen not in ("auto", "pdflatex", "xelatex", "lualatex"):
        raise ValueError(f"Unsupported LaTeX engine: {engine!r}")
    if chosen == "auto":
        header_head = "\n".join(
            ln for ln in tex_text.splitlines()[:120] if not ln.lstrip().startswith("%")
        )
        if re.search(r"\\usepackage(?:\[[^\]]*\])?\{(?:xeCJK|fontspec)\}", header_head):
            chosen = "xelatex"
        else:
            chosen = "pdflatex"

    bin_path = shutil.which(chosen)
    if not bin_path:
        return {
            "ok": False,
            "engine": chosen,
            "returncode": -1,
            "elapsed_sec": 0.0,
            "errors": [{"line": None, "message": f"未在系统 PATH 中找到编译器 `{chosen}`", "file": tex_p.name}],
            "warnings": [],
            "diagnostics": [{"severity": "error", "category": "latex", "file": tex_p.name, "line": None, "message": f"未在系统 PATH 中找到编译器 `{chosen}`"}],
            "synctex_available": False,
            "bibtex_ran": False,
            "log_tail": "",
            "error": f"LaTeX compiler '{chosen}' not found on PATH.",
        }

    env = dict(os.environ)
    style_subdirs: list[str] = []
    try:
        for child in sorted(work_dir.iterdir()):
            if child.is_dir() and not child.name.startswith("."):
                has_style = any(
                    f.suffix.lower() in (".sty", ".cls", ".bst")
                    for f in child.iterdir()
                    if f.is_file()
                )
                if has_style:
                    style_subdirs.append(f"./{child.name}//")
    except OSError:
        pass

    if style_subdirs:
        sep = os.pathsep
        prefix = sep.join(style_subdirs) + sep
        env["TEXINPUTS"] = prefix + env.get("TEXINPUTS", "")
        env["BSTINPUTS"] = prefix + env.get("BSTINPUTS", "")

    cmd = [bin_path, "-no-shell-escape", "-interaction=nonstopmode", "-synctex=1", tex_p.stem]
    t0 = time.monotonic()
    passes = 0
    bibtex_ran = False
    proc_rc = 0
    out_tail = ""
    log_file = work_dir / f"{tex_p.stem}.log"
    aux_file = work_dir / f"{tex_p.stem}.aux"
    bbl_file = work_dir / f"{tex_p.stem}.bbl"
    blg_file = work_dir / f"{tex_p.stem}.blg"

    def _run_latex_pass() -> tuple[int, str, str]:
        p = subprocess.run(
            cmd,
            cwd=str(work_dir),
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=50,
        )
        tail = "\n".join((p.stdout or "").splitlines()[-40:])
        ltxt = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else (p.stdout or "")
        return p.returncode, tail, ltxt

    with _get_compile_lock(work_dir):
        try:
            if log_file.is_file():
                log_file.unlink()
        except OSError:
            pass
        try:
            passes += 1
            proc_rc, out_tail, log_txt = _run_latex_pass()

            # Run bibtex automatically if bibliography data is present and stale/missing or requested
            if proc_rc == 0:
                need_bib = False
                if run_bibtex is True or str(run_bibtex).lower() == "true":
                    need_bib = True
                elif str(run_bibtex).lower() == "auto" and aux_file.is_file():
                    aux_txt = aux_file.read_text(encoding="utf-8", errors="replace")
                    if "\\bibdata{" in aux_txt:
                        if not bbl_file.is_file() or "Citation `" in log_txt or "undefined citations" in log_txt.lower():
                            need_bib = True
                        else:
                            bbl_mt = bbl_file.stat().st_mtime
                            for bf in work_dir.glob("*.bib"):
                                if bf.stat().st_mtime > bbl_mt:
                                    need_bib = True
                                    break
                bibtex_bin = shutil.which("bibtex")
                if need_bib and bibtex_bin:
                    bibtex_ran = True
                    subprocess.run(
                        [bibtex_bin, tex_p.stem],
                        cwd=str(work_dir),
                        env=env,
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=25,
                    )
                    # Two follow-up passes after bibtex to settle citations & cross-refs
                    for _ in range(2):
                        passes += 1
                        proc_rc, out_tail, log_txt = _run_latex_pass()
                        if proc_rc != 0:
                            break
                elif "Rerun to get" in log_txt or "Label(s) may have changed" in log_txt:
                    passes += 1
                    proc_rc, out_tail, log_txt = _run_latex_pass()
        except subprocess.TimeoutExpired:
            return {
                "ok": False,
                "engine": chosen,
                "returncode": -2,
                "elapsed_sec": round(time.monotonic() - t0, 2),
                "errors": [{"line": None, "message": f"{chosen} 编译超时（>50s），请检查是否存在死循环宏或缺失输入提示", "file": tex_p.name}],
                "warnings": [],
                "diagnostics": [{"severity": "error", "category": "latex", "file": tex_p.name, "line": None, "message": f"{chosen} 编译超时（>50s）"}],
                "synctex_available": False,
                "bibtex_ran": bibtex_ran,
                "log_tail": out_tail,
                "error": f"{chosen} timed out after 50s.",
            }

        elapsed = round(time.monotonic() - t0, 2)
        log_txt = log_file.read_text(encoding="utf-8", errors="replace") if log_file.is_file() else out_tail
        blg_txt = blg_file.read_text(encoding="utf-8", errors="replace") if blg_file.is_file() else ""
        errors, warnings, diagnostics = _parse_latex_diagnostics_rich(log_txt, blg_text=blg_txt, root_tex_name=tex_p.name)

        built_pdf = work_dir / f"{tex_p.stem}.pdf"
        target_pdf = built_pdf if built_pdf.is_file() else path
        ok = target_pdf.is_file() and (proc_rc == 0 or (not errors and "Output written on" in log_txt))
        pdf_mt = target_pdf.stat().st_mtime if target_pdf.is_file() else 0.0
        synctex_ok = (work_dir / f"{tex_p.stem}.synctex.gz").is_file() or (work_dir / f"{tex_p.stem}.synctex").is_file()
        log_tail_lines = log_txt.splitlines()[-120:]
        if blg_txt:
            blg_warn_lines = [l for l in blg_txt.splitlines() if "Warning--" in l or "error" in l.lower()]
            if blg_warn_lines:
                log_tail_lines.append("--- BibTeX (.blg) ---")
                log_tail_lines.extend(blg_warn_lines[:20])

        return {
            "ok": ok,
            "engine": chosen,
            "passes": passes,
            "bibtex_ran": bibtex_ran,
            "synctex_available": synctex_ok,
            "returncode": proc_rc,
            "elapsed_sec": elapsed,
            "tex": tex_p.name,
            "tex_path": tex_path_str or str(tex_p),
            "built_pdf": str(target_pdf),
            "pdf_mtime": pdf_mt,
            "pdf_mtime_str": time.strftime("%H:%M:%S", time.localtime(pdf_mt)) if pdf_mt else "--:--:--",
            "errors": errors,
            "warnings": warnings,
            "diagnostics": diagnostics,
            "log_tail": "\n".join(log_tail_lines),
            "error": errors[0]["message"] if (not ok and errors) else (None if ok else f"{chosen} exited with code {proc_rc}"),
        }


# =====================================================================
# SyncTeX Bidirectional Jump (CLI + pure-Python .synctex.gz fallback)
# =====================================================================

def _synctex_file_for(pdf_path: Path) -> Path | None:
    p = Path(pdf_path).resolve()
    gz = p.with_suffix(".synctex.gz")
    if gz.is_file():
        return gz
    raw = p.with_suffix(".synctex")
    if raw.is_file():
        return raw
    return None


def _parse_synctex_gz_fallback(synctex_file: Path) -> tuple[dict[int, Path], list[dict[str, Any]]]:
    """Lightweight pure-Python `.synctex(.gz)` box parser used when `synctex` CLI is unavailable."""
    raw = gzip.decompress(synctex_file.read_bytes()).decode("utf-8", errors="replace") if synctex_file.suffix.lower() == ".gz" else synctex_file.read_text(encoding="utf-8", errors="replace")
    inputs: dict[int, Path] = {}
    boxes: list[dict[str, Any]] = []
    unit = 1.0
    mag = 1000.0
    cur_page = 0
    # TeX scaled points -> PDF points factor: (unit * mag / 1000) / 65536 * (72 / 72.27)
    box_re = re.compile(r"^[\[\(vhkx](\d+),(\d+)(?:,\d+)?:(-?\d+),(-?\d+)(?::(-?\d+),(-?\d+),(-?\d+))?")
    for ln in raw.splitlines():
        if ln.startswith("Input:"):
            parts = ln.split(":", 2)
            if len(parts) == 3:
                try:
                    inputs[int(parts[1])] = Path(parts[2].strip())
                except ValueError:
                    pass
        elif ln.startswith("Unit:"):
            try:
                unit = float(ln.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif ln.startswith("Magnification:"):
            try:
                mag = float(ln.split(":", 1)[1].strip())
            except ValueError:
                pass
        elif ln.startswith("{"):
            try:
                cur_page = int(ln[1:].strip())
            except ValueError:
                pass
        elif ln.startswith("}"):
            cur_page = 0
        elif cur_page > 0:
            m = box_re.match(ln)
            if m:
                scale = (unit * (mag / 1000.0)) / 65536.0 * (72.0 / 72.27)
                tag = int(m.group(1))
                line_no = int(m.group(2))
                h = int(m.group(3)) * scale
                v = int(m.group(4)) * scale
                w = (int(m.group(5)) * scale) if m.group(5) is not None else 180.0
                ht = (int(m.group(6)) * scale) if m.group(6) is not None else 12.0
                boxes.append({"page": cur_page, "tag": tag, "line": line_no, "h": h, "v": v, "w": max(16.0, abs(w)), "ht": max(10.0, abs(ht))})
    return inputs, boxes


def _normalize_synctex_input_to_rel(raw_input: str, root_dir: Path) -> str:
    cleaned = raw_input.strip().replace("\\", "/")
    cleaned = re.sub(r"/\./", "/", cleaned)
    cand = Path(cleaned)
    if not cand.is_absolute():
        cand = (root_dir / cand).resolve()
    else:
        try:
            cand = cand.resolve()
        except OSError:
            pass
    try:
        return cand.relative_to(root_dir).as_posix()
    except ValueError:
        # Try case-insensitive match on Windows
        low_root = str(root_dir).replace("\\", "/").lower().rstrip("/") + "/"
        low_cand = str(cand).replace("\\", "/").lower()
        if low_cand.startswith(low_root):
            return str(cand).replace("\\", "/")[len(low_root):]
        return ""


def synctex_forward_for(
    pdf_path: Path,
    tex_rel: str | None,
    line: int,
    col: int = 1,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    """Forward SyncTeX: map `(tex_rel, line)` -> exact PDF `(page, rect)` ratios."""
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    stx = _synctex_file_for(path)
    if stx is None:
        return {"ok": False, "available": False, "error": "尚未生成 .synctex.gz，请先点击「保存并编译」一次以启用精准行级跳转。"}

    zh_path, raw_zh, _ = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, _, _ = _resolve_tex_metadata(path, zh_path, raw_zh)
    tex_p, active_rel = _resolve_project_file(root_tex, tex_rel, allowed_kind="editable")
    ln_no = max(1, int(line))
    col_no = max(1, int(col))

    pdf_bytes = path.read_bytes()
    with _mupdf_lock:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            page_sizes = [(float(pg.rect.width), float(pg.rect.height)) for pg in doc]

    hits: list[dict[str, Any]] = []
    synctex_bin = shutil.which("synctex")
    if synctex_bin:
        out_candidates = (str(path.name), str(path)) if path.parent == root_tex.parent else (str(path), str(path.name))
        for tex_arg in (active_rel, str(tex_p)):
            if hits:
                break
            for out_arg in out_candidates:
                if hits:
                    break
                try:
                    proc = subprocess.run(
                        [synctex_bin, "view", "-i", f"{ln_no}:{col_no}:{tex_arg}", "-o", out_arg],
                        cwd=str(root_tex.parent),
                        stdin=subprocess.DEVNULL,
                        capture_output=True,
                        text=True,
                        encoding="utf-8",
                        errors="replace",
                        timeout=6,
                    )
                    cur: dict[str, float] = {}
                    for raw_ln in (proc.stdout or "").splitlines():
                        s = raw_ln.strip()
                        if s.startswith("Page:"):
                            if "page" in cur:
                                hits.append(dict(cur))
                            cur = {"page": float(s.split(":", 1)[1].strip())}
                        elif s.startswith(("h:", "v:", "W:", "H:", "x:", "y:")):
                            k, v = s.split(":", 1)
                            try:
                                cur[k] = float(v.strip())
                            except ValueError:
                                pass
                    if "page" in cur:
                        hits.append(dict(cur))
                except Exception:
                    hits = []

    if not hits:
        try:
            inputs, boxes = _parse_synctex_gz_fallback(stx)
            root_dir = root_tex.parent.resolve()
            match_tags = {
                tag for tag, ip in inputs.items()
                if (rel_ip := _normalize_synctex_input_to_rel(str(ip), root_dir))
                and rel_ip.lower() == active_rel.lower()
            }
            cands = [b for b in boxes if b["tag"] in match_tags]
            if cands:
                best = min(cands, key=lambda b: abs(b["line"] - ln_no))
                hits = [{"page": float(best["page"]), "h": best["h"], "v": best["v"], "W": best["w"], "H": best["ht"]}]
        except Exception:
            hits = []

    if not hits:
        return {"ok": False, "available": True, "tex_rel": active_rel, "line": ln_no, "error": "SyncTeX 未在该行找到对应 PDF 框（可能是注释或导言区）"}

    best_hit = hits[0]
    page_num = max(1, min(len(page_sizes), int(best_hit.get("page", 1))))
    pw, ph = page_sizes[page_num - 1]
    hx = float(best_hit.get("h", best_hit.get("x", 72.0)))
    vy = float(best_hit.get("v", best_hit.get("y", 100.0)))
    ww = max(24.0, float(best_hit.get("W", 220.0)))
    hh = max(11.0, float(best_hit.get("H", 13.0)))
    x0 = max(0.0, min(0.98, hx / pw))
    y0 = max(0.0, min(0.98, (vy - hh) / ph))
    x1 = max(x0 + 0.02, min(1.0, (hx + ww) / pw))
    y1 = max(y0 + 0.012, min(1.0, (vy + 3.0) / ph))
    return {
        "ok": True,
        "available": True,
        "tex_rel": active_rel,
        "line": ln_no,
        "page": page_num,
        "rect": [round(x0, 5), round(y0, 5), round(x1, 5), round(y1, 5)],
    }


def synctex_inverse_for(
    pdf_path: Path,
    page: int,
    x_pt: float,
    y_pt: float,
    *,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    """Inverse SyncTeX: map PDF `(page, x_pt, y_pt)` -> exact `(tex_rel, line)`."""
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    stx = _synctex_file_for(path)
    if stx is None:
        return {"ok": False, "available": False, "error": "尚未生成 .synctex.gz，请先点击「保存并编译」一次。"}

    zh_path, raw_zh, _ = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, _, _ = _resolve_tex_metadata(path, zh_path, raw_zh)
    root_dir = root_tex.parent.resolve()
    pg_no = max(1, int(page))

    found_input = ""
    found_line = 0
    found_col = 1
    synctex_bin = shutil.which("synctex")
    if synctex_bin:
        pdf_candidates = (path.name, str(path)) if path.parent == root_dir else (str(path), path.name)
        for pdf_arg in pdf_candidates:
            if found_input and found_line > 0:
                break
            try:
                proc = subprocess.run(
                    [synctex_bin, "edit", "-o", f"{pg_no}:{float(x_pt):.2f}:{float(y_pt):.2f}:{pdf_arg}"],
                    cwd=str(root_dir),
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=6,
                )
                for raw_ln in (proc.stdout or "").splitlines():
                    s = raw_ln.strip()
                    if s.startswith("Input:") and not found_input:
                        found_input = s.split(":", 1)[1].strip()
                    elif s.startswith("Line:") and not found_line:
                        try:
                            found_line = int(s.split(":", 1)[1].strip())
                        except ValueError:
                            pass
                    elif s.startswith("Column:"):
                        try:
                            found_col = max(1, int(s.split(":", 1)[1].strip()))
                        except ValueError:
                            pass
            except Exception:
                found_input = ""
                found_line = 0

    if not found_input or found_line <= 0:
        try:
            inputs, boxes = _parse_synctex_gz_fallback(stx)
            pg_boxes = [b for b in boxes if b["page"] == pg_no and b["tag"] in inputs]
            if pg_boxes:
                xf = float(x_pt)
                yf = float(y_pt)
                def _stx_box_dist(b: dict[str, Any]) -> tuple[float, float]:
                    bx0 = float(b["h"])
                    bx1 = bx0 + float(b["w"])
                    dx = 0.0 if bx0 <= xf <= bx1 else min(abs(xf - bx0), abs(xf - bx1))
                    by0 = float(b["v"]) - float(b["ht"])
                    by1 = float(b["v"]) + 3.0
                    dy = 0.0 if by0 <= yf <= by1 else min(abs(yf - by0), abs(yf - by1))
                    return (dx * 6.0 + dy * 4.0, float(b["w"]) * float(b["ht"]))
                best = min(pg_boxes, key=_stx_box_dist)
                found_input = str(inputs[best["tag"]])
                found_line = int(best["line"])
        except Exception:
            pass

    if not found_input or found_line <= 0:
        return {"ok": False, "available": True, "page": pg_no, "error": "未找到该坐标对应的 LaTeX 源码行"}

    rel = _normalize_synctex_input_to_rel(found_input, root_dir)
    if not rel:
        return {"ok": False, "available": True, "page": pg_no, "error": f"SyncTeX 命中项目外文件：{Path(found_input).name}"}
    # Confine strictly to editable project files inside root_dir
    try:
        _tp, norm_rel = _resolve_project_file(root_tex, rel, allowed_kind="editable")
    except ValueError:
        return {"ok": False, "available": True, "page": pg_no, "error": f"SyncTeX 命中外部或非编辑文件：{rel}"}
    return {
        "ok": True,
        "available": True,
        "page": pg_no,
        "tex_rel": norm_rel,
        "line": found_line,
        "col": found_col,
    }


# =====================================================================
# Local Git / GitHub Sync Helper (status / diff / pull / push)
# =====================================================================

def _run_git(cwd: Path, args: list[str], timeout: int = 25) -> subprocess.CompletedProcess:
    git_bin = shutil.which("git")
    if not git_bin:
        raise RuntimeError("未在系统 PATH 中找到 `git`，请先安装 Git。")
    return subprocess.run(
        [git_bin, "-c", "core.quotePath=false", *args],
        cwd=str(cwd),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
    )


def _collect_git_status(work_dir: Path) -> dict[str, Any]:
    git_bin = shutil.which("git")
    if not git_bin:
        return {"ok": False, "git_available": False, "is_repo": False, "error": "系统未安装 Git"}
    # Only attach to a git repo rooted at work_dir (or its immediate parent project folder),
    # never an unrelated ancestor such as the user's home directory.
    wd = work_dir.resolve()
    if not ((wd / ".git").exists() or (wd.parent != wd and (wd.parent / ".git").exists())):
        return {"ok": True, "git_available": True, "is_repo": False, "work_dir": str(wd)}

    top = _run_git(wd, ["rev-parse", "--show-toplevel"], timeout=6)
    if top.returncode != 0:
        return {"ok": True, "git_available": True, "is_repo": False, "work_dir": str(wd)}
    top_path = Path(top.stdout.strip()).resolve()
    if top_path not in (wd, wd.parent):
        return {"ok": True, "git_available": True, "is_repo": False, "work_dir": str(wd)}

    branch = _run_git(wd, ["rev-parse", "--abbrev-ref", "HEAD"], timeout=6).stdout.strip()
    upstream_p = _run_git(wd, ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"], timeout=6)
    upstream = upstream_p.stdout.strip() if upstream_p.returncode == 0 else ""
    remote_p = _run_git(wd, ["remote", "get-url", "origin"], timeout=6)
    remote_url = remote_p.stdout.strip() if remote_p.returncode == 0 else ""

    ahead, behind = 0, 0
    if upstream:
        ab = _run_git(wd, ["rev-list", "--left-right", "--count", f"HEAD...{upstream}"], timeout=6)
        if ab.returncode == 0:
            parts = ab.stdout.strip().split()
            if len(parts) == 2:
                try:
                    ahead, behind = int(parts[0]), int(parts[1])
                except ValueError:
                    pass

    porc = _run_git(wd, ["status", "--porcelain=v1", "-uall", "--", "."], timeout=10)
    changes: list[dict[str, str]] = []
    has_conflicts = False
    for ln in (porc.stdout or "").splitlines():
        if len(ln) >= 4:
            st_code = ln[:2]
            rel_p = ln[3:].strip().strip('"')
            if "U" in st_code or st_code in ("AA", "DD"):
                has_conflicts = True
            changes.append({"status": st_code.strip() or st_code, "path": rel_p})

    log_p = _run_git(wd, ["log", "-n", "8", "--pretty=format:%h\t%ad\t%an\t%s", "--date=short"], timeout=8)
    commits: list[dict[str, str]] = []
    if log_p.returncode == 0:
        for ln in (log_p.stdout or "").splitlines():
            parts = ln.split("\t", 3)
            if len(parts) == 4:
                commits.append({
                    "hash": parts[0],
                    "date": parts[1],
                    "when": parts[1],
                    "author": parts[2],
                    "subject": parts[3],
                })

    stat_p = _run_git(wd, ["diff", "--stat", "--", "."], timeout=8)
    return {
        "ok": True,
        "git_available": True,
        "is_repo": True,
        "repo_root": str(top_path),
        "branch": branch,
        "upstream": upstream,
        "remote_url": remote_url,
        "ahead": ahead,
        "behind": behind,
        "clean": len(changes) == 0,
        "has_conflicts": has_conflicts,
        "changes": changes[:100],
        "commits": commits,
        "recent_commits": commits,
        "diff_stat": (stat_p.stdout or "").strip()[:2000],
    }


def git_sync_for(
    pdf_path: Path,
    *,
    action: str = "status",
    message: str | None = None,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    """Run safe Git status/diff/pull/push operations for the manuscript repository."""
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    zh_path, raw_zh, _ = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, _, _ = _resolve_tex_metadata(path, zh_path, raw_zh)
    work_dir = root_tex.parent.resolve()

    act = (action or "status").strip().lower()
    if act == "status":
        return _collect_git_status(work_dir)

    st0 = _collect_git_status(work_dir)
    if not st0.get("is_repo"):
        return {**st0, "ok": False, "error": "当前论文目录尚未初始化 Git 仓库。"}

    if act == "diff":
        d = _run_git(work_dir, ["diff", "HEAD", "--", "."], timeout=10)
        txt = d.stdout or ""
        truncated = len(txt) > 120_000
        return {
            "ok": True,
            "action": "diff",
            "diff": txt[:120_000],
            "truncated": truncated,
            "branch": st0.get("branch", ""),
        }

    if act == "pull":
        if st0.get("has_conflicts"):
            return {**st0, "ok": False, "action": "pull", "error": "当前存在未解决的合并冲突，请先处理冲突后再拉取。"}
        if not st0.get("remote_url"):
            return {**st0, "ok": False, "action": "pull", "error": "尚未配置远端仓库 origin，无法拉取。"}
        prev_head = _run_git(work_dir, ["rev-parse", "HEAD"], timeout=6).stdout.strip()
        p = _run_git(work_dir, ["pull", "--rebase", "--autostash"], timeout=30)
        new_head = _run_git(work_dir, ["rev-parse", "HEAD"], timeout=6).stdout.strip()
        out_txt = ((p.stdout or "") + "\n" + (p.stderr or "")).strip()
        st1 = _collect_git_status(work_dir)
        return {
            **st1,
            "ok": p.returncode == 0,
            "action": "pull",
            "updated": bool(p.returncode == 0 and new_head and new_head != prev_head),
            "output": out_txt[:2000],
            "error": None if p.returncode == 0 else (out_txt[:400] or f"git pull failed (rc={p.returncode})"),
        }

    if act == "push":
        if st0.get("has_conflicts"):
            return {**st0, "ok": False, "action": "push", "error": "存在未解决冲突，已拒绝提交推送。"}
        add_p = _run_git(work_dir, ["add", "-A", "--", "."], timeout=12)
        if add_p.returncode != 0:
            err = (add_p.stderr or add_p.stdout or "git add failed").strip()
            return {**st0, "ok": False, "action": "push", "error": err}

        # Safety check: never allow `.locks.json` or `.paper_viewer/` to be committed!
        staged_p = _run_git(work_dir, ["diff", "--cached", "--name-only"], timeout=8)
        staged_files = [ln.strip() for ln in (staged_p.stdout or "").splitlines() if ln.strip()]
        bad_staged = [f for f in staged_files if _is_forbidden_project_rel(f, Path(f).name)]
        if bad_staged:
            repo_root = Path(st0["repo_root"]) if st0.get("repo_root") else work_dir
            rst_p = _run_git(repo_root, ["reset", "HEAD", "--", *bad_staged], timeout=8)
            if rst_p.returncode != 0:
                _run_git(repo_root, ["rm", "--cached", "--", *bad_staged], timeout=8)
            return {
                **_collect_git_status(work_dir),
                "ok": False,
                "action": "push",
                "error": f"已拦截提交受保护的本地伴随/锁文件：{', '.join(bad_staged[:4])}（请加入 .gitignore）",
            }

        committed = False
        commit_hash = ""
        if staged_files:
            msg_clean = re.sub(r"[\r\n]+", " ", str(message or "").strip())
            if not msg_clean:
                msg_clean = "chore: update manuscript from Chengmen Paper Viewer"
            c_p = _run_git(work_dir, ["commit", "-m", msg_clean[:200]], timeout=15)
            if c_p.returncode != 0:
                err = (c_p.stderr or c_p.stdout or "git commit failed").strip()
                return {**_collect_git_status(work_dir), "ok": False, "action": "push", "error": err[:400]}
            committed = True
            commit_hash = _run_git(work_dir, ["rev-parse", "--short", "HEAD"], timeout=6).stdout.strip()

        pushed = False
        push_out = ""
        if st0.get("remote_url"):
            push_args = ["push"] if st0.get("upstream") else ["push", "-u", "origin", st0.get("branch") or "HEAD"]
            p_p = _run_git(work_dir, push_args, timeout=30)
            push_out = ((p_p.stdout or "") + "\n" + (p_p.stderr or "")).strip()
            if p_p.returncode != 0:
                return {
                    **_collect_git_status(work_dir),
                    "ok": False,
                    "action": "push",
                    "committed": committed,
                    "commit_hash": commit_hash,
                    "pushed": False,
                    "output": push_out[:2000],
                    "error": push_out[:400] or f"git push failed (rc={p_p.returncode})",
                }
            pushed = True
        else:
            push_out = "已本地提交（未配置 origin 远端，跳过 push）"

        st1 = _collect_git_status(work_dir)
        return {
            **st1,
            "ok": True,
            "action": "push",
            "committed": committed,
            "commit_hash": commit_hash,
            "pushed": pushed,
            "output": push_out[:2000],
            "error": None,
        }

    raise ValueError(f"Unsupported git action: {action!r}")


# =====================================================================
# Phase 2 Wrappers: Comments, Git History & Track-Changes Diff PDF
# =====================================================================

def _require_collab():
    if paper_collab is None:
        raise RuntimeError("paper_collab module is not available.")
    return paper_collab


def manage_comments_for(
    pdf_path: Path,
    *,
    action: str = "list",
    thread_id: str | None = None,
    item_id: str | None = None,
    tex_rel: str | None = None,
    line_start: int | None = None,
    line_end: int | None = None,
    quote: str | None = None,
    author: str | None = None,
    text: str | None = None,
    include_resolved: bool = False,
) -> dict[str, Any]:
    return _require_collab().manage_comments_for(
        pdf_path,
        action=action,
        thread_id=thread_id,
        item_id=item_id,
        tex_rel=tex_rel,
        line_start=line_start,
        line_end=line_end,
        quote=quote,
        author=author,
        text=text,
        include_resolved=include_resolved,
    )


def git_history_for(
    pdf_path: Path,
    *,
    action: str = "timeline",
    rev: str | None = None,
    rev_a: str | None = None,
    rev_b: str | None = None,
    rel_path: str | None = None,
    limit: int = 25,
    force: bool = False,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    zh_path, raw_zh, _ = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, _, _ = _resolve_tex_metadata(path, zh_path, raw_zh)
    return _require_collab().git_history_for(
        path,
        root_tex=root_tex,
        action=action,
        rev=rev,
        rev_a=rev_a,
        rev_b=rev_b,
        rel_path=rel_path,
        limit=limit,
        force=force,
        resolve_project_file_fn=_resolve_project_file,
        save_tex_fn=lambda pp, content, force=True, tex_rel=None: save_tex_for(
            pp, content, explicit_zh=explicit_zh, default_file=default_file, force=force, tex_rel=tex_rel
        ),
    )


def build_diff_pdf_for(
    pdf_path: Path,
    *,
    rev_a: str = "HEAD~1",
    rev_b: str = "WORKTREE",
    engine: str = "auto",
    multi_author: bool = False,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    zh_path, raw_zh, _ = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
    root_tex, _, _ = _resolve_tex_metadata(path, zh_path, raw_zh)
    res = _require_collab().build_diff_pdf_for(
        path, root_tex=root_tex, rev_a=rev_a, rev_b=rev_b, engine=engine, multi_author=bool(multi_author)
    )
    if res.get("ok"):
        dp = Path(res["diff_pdf_path"])
        res["pages"] = get_diff_pdf_meta_for(path).get("pages", [])
        res["mtime"] = dp.stat().st_mtime if dp.is_file() else 0.0
    return res


def manage_edits_for(
    pdf_path: Path,
    *,
    action: str = "get",
    rel_path: str | None = None,
    explicit_zh: Path | None = None,
    default_file: str | None = None,
) -> dict[str, Any]:
    path = Path(pdf_path).resolve()
    if not path.is_file():
        raise FileNotFoundError(f"PDF not found: {path.name}")
    root_tex = None
    try:
        zh_path, raw_zh, _ = _load_companion_items_for_tex(path, explicit_zh=explicit_zh, default_file=default_file)
        root_tex, _, _ = _resolve_tex_metadata(path, zh_path, raw_zh)
    except Exception:
        root_tex = None
    return _require_collab().manage_edits(path, root_tex=root_tex, action=action, rel_path=rel_path)


def get_diff_pdf_meta_for(pdf_path: Path) -> dict[str, Any]:
    path = Path(pdf_path).resolve()
    dp = _require_collab().diff_pdf_path_for(path)
    if not dp.is_file():
        return {"ok": False, "available": False, "file": dp.name, "page_count": 0, "pages": []}
    pdf_bytes = dp.read_bytes()
    with _mupdf_lock:
        with pymupdf.open(stream=pdf_bytes, filetype="pdf") as doc:
            pages = [{"w": round(pg.rect.width, 2), "h": round(pg.rect.height, 2)} for pg in doc]
    st = dp.stat()
    return {
        "ok": True,
        "available": True,
        "file": dp.name,
        "diff_pdf_path": str(dp),
        "page_count": len(pages),
        "pages": pages,
        "mtime": st.st_mtime,
        "mtime_str": time.strftime("%H:%M:%S", time.localtime(st.st_mtime)),
    }


def render_diff_pdf_page_svg_for(pdf_path: Path, page_idx: int) -> str:
    dp = _require_collab().diff_pdf_path_for(Path(pdf_path).resolve())
    if not dp.is_file():
        raise FileNotFoundError("Diff PDF has not been built yet.")
    return render_page_svg_for(dp, int(page_idx))


def manage_lan_room_for(
    pdf_path: Path | None = None,
    *,
    action: str = "status",
    port: int = 8790,
    host: str = "0.0.0.0",
    data_dir: Path | str | None = None,
    url: str | None = None,
) -> dict[str, Any]:
    return _require_collab().manage_lan_room(
        pdf_path,
        action=action,
        port=port,
        host=host,
        data_dir=data_dir,
        url=url,
    )


_HTTP_SCAN_ROOTS: list[str] = []


def list_projects_for(
    *,
    workspace_uris: list[str] | None = None,
    recent_papers: list[dict[str, Any]] | None = None,
    project_last_paper: dict[str, dict[str, Any]] | None = None,
    scan_roots: list[str] | None = None,
    current_pdf: Path | str | None = None,
    include_all_pdfs: bool = False,
) -> dict[str, Any]:
    return _require_collab().list_projects_catalog(
        workspace_uris=workspace_uris,
        recent_papers=recent_papers,
        project_last_paper=project_last_paper,
        scan_roots=scan_roots,
        current_pdf=current_pdf,
        include_all_pdfs=include_all_pdfs,
    )


def collab_http_proxy_for(
    target_url: str,
    *,
    method: str = "POST",
    token: str = "",
    payload: dict[str, Any] | None = None,
    timeout: float = 25.0,
) -> dict[str, Any]:
    return _require_collab().collab_http_proxy(
        target_url,
        method=method,
        token=token,
        payload=payload,
        timeout=timeout,
    )


HTML_PAGE = load_page()
_VIEWER_UI_VERSION = paper_updater.get_local_version() if paper_updater else ""
_VIEWER_UI_HASH = paper_updater.get_local_ui_hash() if paper_updater else ""



def render_viewer_html(
    *,
    mode: str = "http",
    viewer_token: str = "",
    csp_nonce: str = "",
    mcp_bridge_js: str = "",
) -> str:
    """Render the self-contained viewer HTML for either standalone HTTP mode or Antigravity MCP App mode."""
    if mode not in ("http", "mcp-app"):
        raise ValueError(f"Unsupported viewer mode: {mode!r}")
    if mode == "mcp-app":
        safe_bridge = re.sub(r"</(script)", r"<\/\1", mcp_bridge_js or "", flags=re.IGNORECASE)
        bridge_block = (
            '  <script>window.__CHENGMEN_MODE__ = "mcp-app";</script>\n'
            f"  <script>\n{safe_bridge}\n  </script>\n"
        )
        nonce_attr = ""
        token_json = '""'
        mode_json = '"mcp-app"'
    else:
        bridge_block = ""
        nonce_attr = f' nonce="{csp_nonce}"' if csp_nonce else ""
        token_json = json.dumps(viewer_token)
        mode_json = '"http"'

    return (
        HTML_PAGE
        .replace("__MCP_BRIDGE_BLOCK__", bridge_block)
        .replace("__SCRIPT_NONCE_ATTR__", nonce_attr)
        .replace("__VIEWER_MODE__", mode_json)
        .replace("__VIEWER_SESSION_TOKEN__", token_json)
        .replace("__VIEWER_UI_VERSION__", json.dumps(_VIEWER_UI_VERSION).replace("<", "\\u003c"))
        .replace("__VIEWER_UI_HASH__", json.dumps(_VIEWER_UI_HASH).replace("<", "\\u003c"))
    )


class ViewerHandler(http.server.BaseHTTPRequestHandler):
    timeout = 60

    def log_message(self, format, *args):
        pass

    def _allowed_hosts(self) -> set[str]:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}"}
        if port == 80:
            hosts.update({"127.0.0.1", "localhost", "[::1]"})
        return hosts

    def _allowed_origins(self) -> set[str]:
        port = self.server.server_address[1]
        origins = {f"http://127.0.0.1:{port}", f"http://localhost:{port}", f"http://[::1]:{port}"}
        if port == 80:
            origins.update({"http://127.0.0.1", "http://localhost", "http://[::1]"})
        return origins

    def _is_valid_host(self) -> bool:
        host = (self.headers.get("Host") or "").strip().lower()
        return host in self._allowed_hosts()

    def _is_valid_origin_or_referer(self) -> bool:
        allowed = self._allowed_origins()
        origin = (self.headers.get("Origin") or "").strip()
        if origin:
            return origin.lower() in allowed
        referer = (self.headers.get("Referer") or "").strip()
        if referer:
            p = urllib.parse.urlparse(referer)
            return f"{p.scheme}://{p.netloc}".lower() in allowed
        return True

    def _send(self, code: int, body: bytes, content_type: str, extra_headers: dict[str, str] | None = None):
        try:
            self.send_response(code)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.send_header("Referrer-Policy", "no-referrer")
            if extra_headers:
                for hk, hv in extra_headers.items():
                    self.send_header(hk, hv)
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def _send_json(self, code: int, payload: Any):
        self._send(code, json.dumps(payload, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    def _render_html_page(self) -> tuple[bytes, dict[str, str]]:
        nonce = secrets.token_urlsafe(16)
        html = render_viewer_html(mode="http", viewer_token=SESSION_TOKEN, csp_nonce=nonce)
        csp = (
            f"default-src 'self'; "
            f"script-src 'nonce-{nonce}'; "
            f"style-src 'self' 'unsafe-inline'; "
            f"img-src 'self' data: blob:; "
            f"connect-src 'self' http://127.0.0.1:* ws://127.0.0.1:* http://localhost:* ws://localhost:*; "
            f"object-src 'none'; "
            f"base-uri 'none'; "
            f"frame-ancestors 'self'"
        )
        return html.encode("utf-8"), {"Content-Security-Policy": csp}

    def do_GET(self):
        if not self._is_valid_host():
            self._send(403, b"Forbidden: invalid Host header", "text/plain; charset=utf-8")
            return

        parsed = urllib.parse.urlparse(self.path)
        qs = urllib.parse.parse_qs(parsed.query)
        file_param = qs.get("file", [None])[0]

        try:
            if parsed.path in ("/", "/index.html"):
                body, headers = self._render_html_page()
                self._send(200, body, "text/html; charset=utf-8", extra_headers=headers)
            elif parsed.path == "/api/meta":
                data = get_meta(file_param)
                self._send_json(200, data)
            elif parsed.path == "/api/text":
                data = get_text_layer(file_param)
                self._send_json(200, data)
            elif parsed.path == "/api/zh":
                data = get_zh_companion(file_param)
                self._send_json(200, data)
            elif parsed.path == "/api/tex":
                tex_rel_param = qs.get("tex_rel", [None])[0]
                data = get_tex(file_param, tex_rel=tex_rel_param)
                self._send_json(200, data)
            elif parsed.path == "/api/files":
                pdf_path = resolve_pdf(file_param)
                data = list_project_files_for(pdf_path, explicit_zh=EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None)
                self._send_json(200, data)
            elif parsed.path == "/api/asset":
                rel_param = qs.get("rel", [""])[0]
                pdf_path = resolve_pdf(file_param)
                data = manage_project_file_for(
                    pdf_path, action="preview_asset", rel_path=rel_param,
                    explicit_zh=EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, data)
            elif parsed.path == "/api/synctex":
                pdf_path = resolve_pdf(file_param)
                direction = (qs.get("dir", ["forward"])[0] or "forward").strip().lower()
                if direction == "inverse":
                    pg = int(qs.get("page", ["1"])[0])
                    x_pt = float(qs.get("x", ["72"])[0])
                    y_pt = float(qs.get("y", ["100"])[0])
                    data = synctex_inverse_for(
                        pdf_path, pg, x_pt, y_pt,
                        explicit_zh=EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None,
                    )
                else:
                    trel = qs.get("tex_rel", [None])[0]
                    ln = int(qs.get("line", ["1"])[0])
                    col = int(qs.get("col", ["1"])[0])
                    data = synctex_forward_for(
                        pdf_path, trel, ln, col,
                        explicit_zh=EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None,
                    )
                self._send_json(200, data)
            elif parsed.path == "/api/git":
                pdf_path = resolve_pdf(file_param)
                act = qs.get("action", ["status"])[0]
                if act not in ("status", "diff"):
                    raise ValueError("GET /api/git only supports status or diff")
                data = git_sync_for(
                    pdf_path, action=act,
                    explicit_zh=EXPLICIT_ZH_PATH, default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, data)
            elif parsed.path == "/api/venue_refs":
                if venue_refs is None:
                    raise RuntimeError("venue_refs module is not available")
                pdf_path = resolve_pdf(file_param)
                data = venue_refs.get_venue_refs_for(pdf_path)
                self._send_json(200, data)
            elif parsed.path == "/api/comments":
                pdf_path = resolve_pdf(file_param)
                act = qs.get("action", ["list"])[0]
                if act not in ("list", "export_markdown"):
                    raise ValueError("GET /api/comments only supports list or export_markdown")
                inc_res = qs.get("include_resolved", ["0"])[0] in ("1", "true", "yes")
                data = manage_comments_for(pdf_path, action=act, include_resolved=inc_res)
                self._send_json(200, data)
            elif parsed.path == "/api/history":
                pdf_path = resolve_pdf(file_param)
                act = qs.get("action", ["timeline"])[0]
                if act not in ("timeline", "show_commit", "file_at_rev", "compare_revs"):
                    raise ValueError("GET /api/history only supports read-only actions")
                data = git_history_for(
                    pdf_path,
                    action=act,
                    rev=qs.get("rev", [None])[0],
                    rev_a=qs.get("rev_a", [None])[0],
                    rev_b=qs.get("rev_b", [None])[0],
                    rel_path=qs.get("rel", [None])[0],
                    limit=int(qs.get("limit", ["25"])[0]),
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, data)
            elif parsed.path == "/api/diff_pdf/meta":
                pdf_path = resolve_pdf(file_param)
                data = get_diff_pdf_meta_for(pdf_path)
                self._send_json(200, data)
            elif parsed.path == "/api/edits":
                pdf_path = resolve_pdf(file_param)
                act = qs.get("action", ["get"])[0]
                if act not in ("get", "git_blame"):
                    act = "get"
                data = manage_edits_for(
                    pdf_path,
                    action=act,
                    rel_path=qs.get("rel", [None])[0],
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, data)
            elif parsed.path == "/api/projects":
                try:
                    cur_pdf = resolve_pdf(file_param)
                except Exception:
                    cur_pdf = None
                inc_all = qs.get("include_all", ["0"])[0] in ("1", "true", "yes")
                ws_list = [w for w in qs.get("workspace", []) if w.strip()]
                data = list_projects_for(
                    workspace_uris=ws_list or None,
                    scan_roots=list(_HTTP_SCAN_ROOTS),
                    current_pdf=cur_pdf,
                    include_all_pdfs=inc_all,
                )
                self._send_json(200, data)
            elif parsed.path == "/api/healthz":
                ver = paper_updater.get_local_version() if paper_updater is not None else "0.0.0"
                self._send_json(200, {"ok": True, "version": ver, "instanceId": _STANDALONE_INSTANCE_ID, "mode": "standalone"})
            elif parsed.path == "/api/update":
                upd = _get_http_updater()
                data = upd.get_status()
                self._send_json(200, data)
            elif parsed.path == "/api/lan_room":
                try:
                    pdf_path = resolve_pdf(file_param)
                except Exception:
                    pdf_path = None
                data = manage_lan_room_for(pdf_path, action="status")
                self._send_json(200, data)
            elif parsed.path.startswith("/api/diff_pdf/page/") and parsed.path.endswith(".svg"):
                idx_str = parsed.path[len("/api/diff_pdf/page/"):-len(".svg")]
                try:
                    page_idx = int(idx_str)
                except ValueError:
                    raise ValueError("Invalid diff page index")
                pdf_path = resolve_pdf(file_param)
                svg_txt = render_diff_pdf_page_svg_for(pdf_path, page_idx)
                self._send(200, svg_txt.encode("utf-8"), "image/svg+xml; charset=utf-8")
            elif parsed.path == "/api/locks":
                pdf_path = resolve_pdf(file_param)
                ldata = _call_load_locks(pdf_path)
                lp = paper_lock.lock_path_for(pdf_path)
                out = {
                    "file": pdf_path.name,
                    "tex": ldata.get("tex", pdf_path.with_suffix(".tex").name),
                    "mode": ldata.get("mode", "deny"),
                    "locked_ids": sorted((ldata.get("locks") or {}).keys()),
                    "locks": ldata.get("locks") or {},
                    "locks_mtime": lp.stat().st_mtime if lp.exists() else 0.0,
                }
                self._send_json(200, out)
            elif parsed.path == "/api/search":
                q = qs.get("q", [""])[0]
                matches = search_pdf(file_param, q)
                self._send_json(200, {"matches": matches})
            elif parsed.path.startswith("/api/page/") and parsed.path.endswith(".svg"):
                idx_str = parsed.path[len("/api/page/"):-len(".svg")]
                try:
                    page_idx = int(idx_str)
                except ValueError:
                    raise ValueError("Invalid page index")
                svg_bytes, _ = render_page_svg(file_param, page_idx)
                self._send(200, svg_bytes, "image/svg+xml; charset=utf-8")
            elif parsed.path.startswith("/api/page/") and parsed.path.endswith(".png"):
                idx_str = parsed.path[len("/api/page/"):-len(".png")]
                try:
                    page_idx = int(idx_str)
                except ValueError:
                    raise ValueError("Invalid page index")
                png_bytes, _ = render_page_png(file_param, page_idx)
                self._send(200, png_bytes, "image/png")
            else:
                self._send(404, b"Not Found", "text/plain; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except ValueError as e:
            self._send(400, str(e).encode("utf-8"), "text/plain; charset=utf-8")
        except (FileNotFoundError, IndexError) as e:
            self._send(404, str(e).encode("utf-8"), "text/plain; charset=utf-8")
        except Exception:
            self._send(500, b"Internal Server Error", "text/plain; charset=utf-8")

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        if parsed.path not in ("/api/locks", "/api/tex", "/api/compile", "/api/files", "/api/git", "/api/comments", "/api/history", "/api/diff_pdf", "/api/edits", "/api/projects", "/api/lan_room", "/api/venue_refs", "/api/venue_refs/search", "/api/venue_refs/download", "/api/update", "/api/restart", "/api/clipboard"):
            self._send(404, b"Not Found", "text/plain; charset=utf-8")
            return

        if not self._is_valid_host():
            self._send_json(403, {"error": "Forbidden: invalid Host header"})
            return
        if not self._is_valid_origin_or_referer():
            self._send_json(403, {"error": "Forbidden: cross-origin request rejected"})
            return

        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_json(415, {"error": "Unsupported Media Type: expected application/json"})
            return

        token_hdr = (self.headers.get("X-Viewer-Token") or "").strip()
        if not token_hdr or not secrets.compare_digest(token_hdr, SESSION_TOKEN):
            self._send_json(403, {"error": "Forbidden: missing or invalid X-Viewer-Token"})
            return

        raw_len = self.headers.get("Content-Length")
        if raw_len is None:
            length = 0
        else:
            try:
                length = int(raw_len.strip())
            except ValueError:
                self._send_json(400, {"error": "Invalid Content-Length header"})
                return
        if length < 0:
            self._send_json(400, {"error": "Invalid negative Content-Length"})
            return
        if length > MAX_POST_BODY_BYTES:
            self._send_json(413, {"error": f"Payload Too Large (limit {MAX_POST_BODY_BYTES} bytes)"})
            return

        try:
            body = self.rfile.read(length) if length > 0 else b"{}"
            try:
                payload = json.loads(body.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                self._send_json(400, {"error": f"Invalid JSON body: {exc}"})
                return

            if not isinstance(payload, dict):
                self._send_json(400, {"error": "JSON payload must be an object"})
                return

            file_param = payload.get("file")
            if file_param is not None and not isinstance(file_param, str):
                self._send_json(400, {"error": "'file' must be a string"})
                return

            if parsed.path == "/api/clipboard":
                txt = payload.get("text")
                if not isinstance(txt, str):
                    self._send_json(400, {"error": "'text' must be a string"})
                    return
                res = copy_text_to_os_clipboard(txt)
                self._send_json(200 if res.get("ok") else 500, res)
                return

            if parsed.path == "/api/tex":
                content = payload.get("content")
                if not isinstance(content, str):
                    self._send_json(400, {"error": "'content' must be a string"})
                    return
                tex_rel_arg = payload.get("tex_rel")
                if tex_rel_arg is not None and not isinstance(tex_rel_arg, str):
                    self._send_json(400, {"error": "'tex_rel' must be a string or null"})
                    return
                pdf_path = resolve_pdf(file_param)
                out = save_tex_for(
                    pdf_path,
                    content,
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                    expected_mtime=payload.get("expected_mtime"),
                    force=bool(payload.get("force")),
                    tex_rel=tex_rel_arg,
                )
                self._send_json(409 if out.get("conflict") else 200, out)
                return

            if parsed.path == "/api/files":
                pdf_path = resolve_pdf(file_param)
                out = manage_project_file_for(
                    pdf_path,
                    action=str(payload.get("action") or ""),
                    rel_path=str(payload.get("rel_path") or ""),
                    new_rel_path=payload.get("new_rel_path"),
                    content_b64=payload.get("content_b64"),
                    text_content=payload.get("text_content"),
                    overwrite=bool(payload.get("overwrite")),
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/git":
                pdf_path = resolve_pdf(file_param)
                out = git_sync_for(
                    pdf_path,
                    action=str(payload.get("action") or "status"),
                    message=payload.get("message"),
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/venue_refs":
                if venue_refs is None:
                    self._send_json(500, {"error": "venue_refs module is not available"})
                    return
                pdf_path = resolve_pdf(file_param)
                out = venue_refs.save_venue_refs_for(pdf_path, payload)
                self._send_json(200, out)
                return

            if parsed.path == "/api/venue_refs/search":
                if venue_refs is None:
                    self._send_json(500, {"error": "venue_refs module is not available"})
                    return
                pdf_path = resolve_pdf(file_param)
                out = venue_refs.search_venue_refs_for(
                    pdf_path,
                    target_venue=str(payload.get("target_venue") or ""),
                    domain_keywords=payload.get("domain_keywords"),
                    venue_type=str(payload.get("venue_type") or ""),
                    limit=int(payload.get("limit") or 24),
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/venue_refs/download":
                if venue_refs is None:
                    self._send_json(500, {"error": "venue_refs module is not available"})
                    return
                pdf_path = resolve_pdf(file_param)
                paper_obj = payload.get("paper")
                if not isinstance(paper_obj, dict):
                    self._send_json(400, {"error": "'paper' must be a JSON object"})
                    return
                out = venue_refs.download_venue_ref_for(pdf_path, paper_obj)
                self._send_json(200, out)
                return

            if parsed.path == "/api/comments":
                pdf_path = resolve_pdf(file_param)
                out = manage_comments_for(
                    pdf_path,
                    action=str(payload.get("action") or "list"),
                    thread_id=payload.get("thread_id"),
                    item_id=payload.get("item_id"),
                    tex_rel=payload.get("tex_rel"),
                    line_start=payload.get("line_start"),
                    line_end=payload.get("line_end"),
                    quote=payload.get("quote"),
                    author=payload.get("author"),
                    text=payload.get("text"),
                    include_resolved=bool(payload.get("include_resolved")),
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/history":
                pdf_path = resolve_pdf(file_param)
                out = git_history_for(
                    pdf_path,
                    action=str(payload.get("action") or "timeline"),
                    rev=payload.get("rev"),
                    rev_a=payload.get("rev_a"),
                    rev_b=payload.get("rev_b"),
                    rel_path=payload.get("rel_path"),
                    limit=int(payload.get("limit") or 25),
                    force=bool(payload.get("force")),
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/diff_pdf":
                pdf_path = resolve_pdf(file_param)
                out = build_diff_pdf_for(
                    pdf_path,
                    rev_a=str(payload.get("rev_a") or "HEAD~1"),
                    rev_b=str(payload.get("rev_b") or "WORKTREE"),
                    engine=str(payload.get("engine") or "auto"),
                    multi_author=bool(payload.get("multi_author")),
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/edits":
                pdf_path = resolve_pdf(file_param)
                out = manage_edits_for(
                    pdf_path,
                    action=str(payload.get("action") or "get"),
                    rel_path=payload.get("rel_path"),
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/projects":
                add_r = str(payload.get("add_root") or "").strip()
                rem_r = str(payload.get("remove_root") or "").strip()
                collab = _require_collab()
                if add_r:
                    rp = collab.uri_to_local_path(add_r)
                    if rp is None or not rp.is_dir():
                        self._send_json(400, {"ok": False, "error": f"目录不存在: {add_r}"})
                        return
                    rk = collab.norm_path_key(rp)
                    if all(collab.norm_path_key(x) != rk for x in _HTTP_SCAN_ROOTS):
                        _HTTP_SCAN_ROOTS.append(str(rp))
                if rem_r:
                    rk = collab.norm_path_key(rem_r)
                    _HTTP_SCAN_ROOTS[:] = [x for x in _HTTP_SCAN_ROOTS if collab.norm_path_key(x) != rk]
                try:
                    cur_pdf = resolve_pdf(file_param)
                except Exception:
                    cur_pdf = None
                ws_uris = payload.get("workspace_uris") if isinstance(payload.get("workspace_uris"), list) else None
                out = list_projects_for(
                    workspace_uris=ws_uris,
                    scan_roots=list(_HTTP_SCAN_ROOTS),
                    current_pdf=cur_pdf,
                    include_all_pdfs=bool(payload.get("include_all_pdfs")),
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/update":
                upd = _get_http_updater()
                act = str(payload.get("action") or "status").strip().lower()
                if act == "status":
                    out = upd.get_status()
                elif act == "check":
                    out = upd.check_for_updates(force=bool(payload.get("force")))
                elif act == "set_config":
                    out = upd.set_config(
                        policy=payload.get("policy"),
                        channel=payload.get("channel"),
                        mirror_url=payload.get("mirror_url"),
                        skipped_version=payload.get("skipped_version"),
                        check_interval_hours=payload.get("check_interval_hours"),
                        clear_host_reload_notice=bool(payload.get("clear_host_reload_notice")),
                    )
                elif act == "apply":
                    out = upd.apply_update(
                        auto_pip=bool(payload.get("auto_pip")),
                        force=bool(payload.get("force")),
                    )
                elif act == "rollback":
                    out = upd.rollback_update(
                        backup_id=str(payload.get("backup_id") or "").strip() or None
                    )
                else:
                    self._send_json(400, {"ok": False, "error": f"Unknown update action: {act}"})
                    return
                self._send_json(200, out)
                return

            if parsed.path == "/api/restart":
                if _HTTP_SERVER_REF is None:
                    self._send_json(400, {"ok": False, "error": "Standalone restart unavailable in embedded server"})
                    return
                ver = paper_updater.get_local_version() if paper_updater is not None else "0.0.0"
                self._send_json(200, {"ok": True, "restarting": True, "version": ver, "instanceId": _STANDALONE_INSTANCE_ID})

                def _do_standalone_restart() -> None:
                    time.sleep(0.35)
                    srv_ref = _HTTP_SERVER_REF
                    bound_port = PORT
                    try:
                        if srv_ref is not None:
                            bound_port = int(srv_ref.server_address[1]) or PORT
                            srv_ref.shutdown()
                            srv_ref.server_close()
                    except Exception:
                        pass
                    try:
                        script_path = str(Path(__file__).resolve())
                        restart_args = _rewrite_restart_args(list(sys.argv[1:]), bound_port)
                        cmd = [sys.executable, script_path, *restart_args]
                        if os.name == "nt":
                            subprocess.Popen(cmd, close_fds=True)
                            os._exit(0)
                        else:
                            os.execv(sys.executable, cmd)
                    except Exception:
                        os._exit(0)

                threading.Thread(target=_do_standalone_restart, daemon=False).start()
                return

            if parsed.path == "/api/lan_room":
                act = str(payload.get("action") or "status").strip().lower()
                try:
                    pdf_path = resolve_pdf(file_param) if (act != "stop" or file_param) else None
                except Exception:
                    pdf_path = None
                out = manage_lan_room_for(
                    pdf_path,
                    action=act,
                    port=int(payload.get("port") or 8790),
                    host=str(payload.get("host") or "0.0.0.0"),
                    url=payload.get("url"),
                )
                self._send_json(200, out)
                return

            if parsed.path == "/api/compile":
                pdf_path = resolve_pdf(file_param)
                content = payload.get("content")
                tex_rel_arg = payload.get("tex_rel")
                if tex_rel_arg is not None and not isinstance(tex_rel_arg, str):
                    self._send_json(400, {"error": "'tex_rel' must be a string or null"})
                    return
                save_res = None
                if content is not None:
                    if not isinstance(content, str):
                        self._send_json(400, {"error": "'content' must be a string"})
                        return
                    save_res = save_tex_for(
                        pdf_path,
                        content,
                        explicit_zh=EXPLICIT_ZH_PATH,
                        default_file=DEFAULT_FILE or None,
                        expected_mtime=payload.get("expected_mtime"),
                        force=bool(payload.get("force")),
                        tex_rel=tex_rel_arg,
                    )
                    if not save_res.get("ok"):
                        self._send_json(409 if save_res.get("conflict") else 400, save_res)
                        return
                engine = payload.get("engine", "auto")
                if not isinstance(engine, str):
                    self._send_json(400, {"error": "'engine' must be a string"})
                    return
                run_bibtex = payload.get("run_bibtex", "auto")
                comp = compile_tex_for(
                    pdf_path,
                    explicit_zh=EXPLICIT_ZH_PATH,
                    default_file=DEFAULT_FILE or None,
                    engine=engine,
                    run_bibtex=run_bibtex,
                )
                if save_res:
                    comp["saved"] = True
                    comp["tex_mtime"] = save_res.get("mtime")
                    comp["tex_mtime_str"] = save_res.get("mtime_str")
                    comp["spans"] = save_res.get("spans", {})
                    comp["item_files"] = save_res.get("item_files", {})
                    comp["tex_files"] = save_res.get("tex_files", [])
                self._send_json(200, comp)
                return

            action = payload.get("action")
            if action not in ("lock", "unlock", "toggle", "set_mode"):
                self._send_json(400, {"error": "Invalid 'action': must be one of lock, unlock, toggle, set_mode"})
                return

            mode = payload.get("mode")
            if action == "set_mode":
                if mode not in ("deny", "force_ask"):
                    self._send_json(400, {"error": "Invalid 'mode': must be 'deny' or 'force_ask'"})
                    return
                ids: list[str] = []
            else:
                raw_ids = payload.get("ids", [])
                if not isinstance(raw_ids, list) or not all(isinstance(x, str) and x.strip() for x in raw_ids):
                    self._send_json(400, {"error": "'ids' must be a list of non-empty strings"})
                    return
                ids = [x.strip() for x in raw_ids]
                if mode is not None and mode not in ("deny", "force_ask"):
                    self._send_json(400, {"error": "Invalid 'mode': must be 'deny' or 'force_ask'"})
                    return

            pdf_path = resolve_pdf(file_param)
            zh_path = resolve_zh_path(pdf_path)
            items: list[dict] = []
            tex_path: Path | None = None
            if zh_path is not None and zh_path.is_file():
                raw_zh, zh_err = _load_zh_json(zh_path)
                if zh_err is not None or raw_zh is None:
                    if action in ("lock", "toggle"):
                        self._send_json(400, {"error": f"Companion JSON error: {zh_err}"})
                        return
                else:
                    target_file = _safe_str(raw_zh.get("file") or pdf_path.name).strip()
                    if target_file and target_file != pdf_path.name:
                        if action in ("lock", "toggle"):
                            self._send_json(400, {"error": f"Companion JSON belongs to {target_file}, not {pdf_path.name}"})
                            return
                    else:
                        items, _ = _sanitize_zh_items(raw_zh.get("items", []))
                        tex_path = _call_tex_path_for(pdf_path, tex_hint=raw_zh.get("tex"), base_dir=zh_path.parent)

            ldata = _call_update_locks_for_pdf(pdf_path, items, action=action, ids=ids, mode=mode, tex_path=tex_path)
            lp = paper_lock.lock_path_for(pdf_path)
            out = {
                "ok": True,
                "file": pdf_path.name,
                "tex": ldata.get("tex", (tex_path or pdf_path.with_suffix(".tex")).name),
                "mode": ldata.get("mode", "deny"),
                "locked_ids": sorted((ldata.get("locks") or {}).keys()),
                "locks_mtime": lp.stat().st_mtime if lp.exists() else 0.0,
                "unmatched": ldata.get("unmatched") or [],
                "warnings": ldata.get("warnings") or [],
            }
            self._send_json(200, out)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except ValueError as e:
            self._send_json(400, {"error": str(e)})
        except FileNotFoundError as e:
            self._send_json(404, {"error": str(e)})
        except Exception:
            self._send_json(500, {"error": "Internal server error while updating locks"})


_CLIPBOARD_LOCK = threading.Lock()


def copy_text_to_os_clipboard(text: str) -> dict:
    """Write UTF-8 text directly to the local OS clipboard (fallback for sandboxed iframes)."""
    if not isinstance(text, str):
        raise ValueError("'text' must be a string")
    if len(text.encode("utf-8")) > 512 * 1024:
        raise ValueError("Clipboard text exceeds 512 KB limit")

    clean_text = text.replace("\x00", "")

    if sys.platform == "win32":
        with _CLIPBOARD_LOCK:
            try:
                import ctypes
                from ctypes import wintypes

                CF_UNICODETEXT = 13
                GMEM_MOVEABLE = 0x0002

                user32 = ctypes.windll.user32
                kernel32 = ctypes.windll.kernel32
                user32.OpenClipboard.argtypes = [wintypes.HWND]
                user32.OpenClipboard.restype = wintypes.BOOL
                user32.EmptyClipboard.argtypes = []
                user32.EmptyClipboard.restype = wintypes.BOOL
                user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
                user32.SetClipboardData.restype = wintypes.HANDLE
                user32.CloseClipboard.argtypes = []
                user32.CloseClipboard.restype = wintypes.BOOL
                kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
                kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
                kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
                kernel32.GlobalLock.restype = wintypes.LPVOID
                kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
                kernel32.GlobalUnlock.restype = wintypes.BOOL
                kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
                kernel32.GlobalFree.restype = wintypes.HGLOBAL

                buf = clean_text.encode("utf-16-le") + b"\x00\x00"
                h_mem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(buf))
                if not h_mem:
                    raise OSError("GlobalAlloc failed")
                ptr = kernel32.GlobalLock(h_mem)
                if not ptr:
                    kernel32.GlobalFree(h_mem)
                    raise OSError("GlobalLock failed")
                ctypes.memmove(ptr, buf, len(buf))
                kernel32.GlobalUnlock(h_mem)

                opened = False
                for _ in range(5):
                    if user32.OpenClipboard(None):
                        opened = True
                        break
                    time.sleep(0.02)
                if not opened:
                    kernel32.GlobalFree(h_mem)
                    raise OSError("OpenClipboard failed")
                try:
                    if not user32.EmptyClipboard():
                        kernel32.GlobalFree(h_mem)
                        raise OSError("EmptyClipboard failed")
                    if not user32.SetClipboardData(CF_UNICODETEXT, h_mem):
                        kernel32.GlobalFree(h_mem)
                        raise OSError("SetClipboardData failed")
                finally:
                    user32.CloseClipboard()
                return {"ok": True, "method": "win32"}
            except Exception as exc:
                try:
                    subprocess.run(
                        ["clip.exe"],
                        input=b"\xff\xfe" + clean_text.encode("utf-16-le"),
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                        check=True,
                        timeout=5,
                    )
                    return {"ok": True, "method": "clip.exe"}
                except Exception:
                    return {"ok": False, "error": f"Windows clipboard error: {exc}"}

    if sys.platform == "darwin":
        try:
            subprocess.run(
                ["pbcopy"],
                input=clean_text.encode("utf-8"),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                close_fds=True,
                check=True,
                timeout=5,
            )
            return {"ok": True, "method": "pbcopy"}
        except Exception as exc:
            return {"ok": False, "error": f"macOS clipboard error: {exc}"}

    for cmd in (["wl-copy"], ["xclip", "-selection", "clipboard"], ["xsel", "--clipboard", "--input"]):
        if shutil.which(cmd[0]):
            try:
                subprocess.run(
                    cmd,
                    input=clean_text.encode("utf-8"),
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                    check=True,
                    timeout=5,
                )
                return {"ok": True, "method": cmd[0]}
            except Exception:
                continue
    return {"ok": False, "error": "No system clipboard utility available"}


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live Bilingual Vector-SVG PDF Paper Viewer")
    parser.add_argument("--pdf", type=str, default=None, help="Path to target PDF file (e.g. paper/main.pdf)")
    parser.add_argument("--paper-dir", type=str, default=None, help="Directory containing PDF files (if --pdf is not given)")
    parser.add_argument("--default", type=str, default=None, help="Default PDF filename inside --paper-dir")
    parser.add_argument("--zh", type=str, default=None, help="Optional path to Chinese companion JSON")
    parser.add_argument("--port", type=int, default=8788, help="Local HTTP port (0-65535, default: 8788)")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None):
    global PAPER_DIR, DEFAULT_FILE, EXPLICIT_ZH_PATH, PORT, SESSION_TOKEN, _HTTP_SERVER_REF
    args = parse_args(argv)
    if args.port < 0 or args.port > 65535:
        raise SystemExit(f"Invalid --port {args.port}: must be between 0 and 65535")
    PORT = args.port
    EXPLICIT_ZH_PATH = None

    if args.pdf:
        pdf_path = Path(args.pdf).resolve()
        if not pdf_path.exists() or not pdf_path.is_file():
            raise SystemExit(f"PDF file not found: {pdf_path}")
        if pdf_path.suffix.lower() != ".pdf":
            raise SystemExit(f"Not a PDF file: {pdf_path}")
        PAPER_DIR = pdf_path.parent
        DEFAULT_FILE = pdf_path.name
    elif args.paper_dir:
        paper_dir = Path(args.paper_dir).resolve()
        if not paper_dir.exists() or not paper_dir.is_dir():
            raise SystemExit(f"Paper directory not found: {paper_dir}")
        PAPER_DIR = paper_dir
        default_name = (args.default or "").strip()
        if default_name:
            if "/" in default_name or "\\" in default_name or ".." in default_name:
                raise SystemExit(f"Invalid --default filename: {default_name}")
            if not (PAPER_DIR / default_name).is_file():
                print(f"[paper_viewer] Warning: default PDF '{default_name}' not found in {PAPER_DIR}", file=sys.stderr, flush=True)
        DEFAULT_FILE = default_name
    else:
        raise SystemExit("Please pass --pdf <path/to/main.pdf> or --paper-dir <path/to/dir>")

    if args.zh:
        zh_path = Path(args.zh).resolve()
        if not zh_path.exists() or not zh_path.is_file():
            raise SystemExit(f"Companion JSON file not found: {zh_path}")
        EXPLICIT_ZH_PATH = zh_path

    SESSION_TOKEN = secrets.token_urlsafe(32)
    try:
        server = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), ViewerHandler)
    except OSError as exc:
        raise SystemExit(f"Failed to bind 127.0.0.1:{PORT}: {exc}")

    PORT = server.server_address[1]
    _HTTP_SERVER_REF = server
    target_display = (PAPER_DIR / DEFAULT_FILE) if DEFAULT_FILE else PAPER_DIR
    print(f"[paper_viewer] Serving {target_display} at http://127.0.0.1:{PORT}", flush=True)
    if EXPLICIT_ZH_PATH:
        print(f"[paper_viewer] Companion JSON: {EXPLICIT_ZH_PATH}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        _HTTP_SERVER_REF = None
        server.server_close()


if __name__ == "__main__":
    main()
