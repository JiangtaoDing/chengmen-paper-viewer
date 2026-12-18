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
import hashlib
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
                if len(cur_words) <= 5 and (idx < 5 or is_enum_leadin):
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
        ):
            return data, st2.st_mtime, st2.st_mtime_ns, st2.st_size, True
        if attempt < 2:
            time.sleep(0.02)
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
            if isinstance(m, bool):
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
    if n_en > 0 and max(seen_en, default=-1) < n_en - 1:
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
                best = min(t0_pool, key=lambda c: c[2]) if t0_pool else min(pool, key=lambda c: (c[1], c[2]))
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
                en_sents = _split_en_blocks_to_sentences(iblocks, words_by_page_bno, page_dims, keep_first_heading=keep_hd)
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


def _read_viewer_ui_build_meta() -> tuple[str, str]:
    """Capture the plugin version and normalized paper_viewer.py SHA-256 prefix at module load time."""
    here = Path(__file__).resolve()
    ver = ""
    try:
        pjson = here.parent / "plugin.json"
        if pjson.is_file():
            raw = pjson.read_text(encoding="utf-8-sig")
            cleaned = re.sub(r",(\s*[}\]])", r"\1", raw)
            obj = json.loads(cleaned)
            if isinstance(obj, dict):
                ver = str(obj.get("version") or "").strip()
    except Exception:
        ver = ""
    ui_hash = ""
    try:
        raw_bytes = here.read_bytes()
        if b"\x00" not in raw_bytes:
            raw_bytes = raw_bytes.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        ui_hash = hashlib.sha256(raw_bytes).hexdigest()[:12]
    except Exception:
        ui_hash = ""
    return ver, ui_hash


_VIEWER_UI_VERSION, _VIEWER_UI_HASH = _read_viewer_ui_build_meta()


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


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>Paper Bilingual Vector Preview</title>
  <style>
    :root {
      color-scheme: dark;
      --bg: var(--color-background-primary, #1a1c20);
      --toolbar: var(--color-background-secondary, #25282e);
      --panel: var(--color-background-secondary, #202228);
      --card: #282b33;
      --popover-bg: #252830;
      --card-hover: #2f333d;
      --card-active: #2a354a;
      --border: var(--color-border-primary, #3a3e47);
      --border-subtle: var(--color-border-secondary, #333845);
      --text: var(--color-text-primary, #eaecef);
      --zh-text: var(--color-text-primary, #eef1f6);
      --muted: var(--color-text-secondary, #98a0ad);
      --tertiary: var(--color-text-tertiary, #7f8794);
      --accent: var(--color-ring-info, #6aa1ff);
      --accent-soft: rgba(106, 161, 255, 0.16);
      --todo: var(--color-text-warning, #f6b73c);
      --todo-soft: rgba(246, 183, 60, 0.16);
      --btn-bg: #32363f;
      --btn-hover: #404550;
    }
    [data-theme="light"] {
      color-scheme: light;
      --bg: var(--color-background-primary, #f4f6f9);
      --toolbar: var(--color-background-secondary, #ffffff);
      --panel: var(--color-background-secondary, #f8f9fb);
      --card: #ffffff;
      --popover-bg: #ffffff;
      --card-hover: #eef2f7;
      --card-active: rgba(37, 99, 235, 0.10);
      --border: var(--color-border-primary, #d5dbe4);
      --border-subtle: var(--color-border-secondary, #e2e8f0);
      --text: var(--color-text-primary, #1b2230);
      --zh-text: var(--color-text-primary, #1f2937);
      --muted: var(--color-text-secondary, #5f6b7d);
      --tertiary: var(--color-text-tertiary, #7a8599);
      --accent: var(--color-ring-info, #2563eb);
      --accent-soft: rgba(37, 99, 235, 0.12);
      --btn-bg: #eef2f7;
      --btn-hover: #dde4ee;
    }
    /* Guaranteed opaque surface tokens on <body> so host inline :root theme variables never make popovers translucent */
    body {
      --bg: #1a1c20;
      --toolbar: #25282e;
      --panel: #202228;
      --cm-popover-bg: #252830;
      --card: #282b33;
      --btn-bg: #32363f;
    }
    [data-theme="light"] body {
      --bg: #f4f6f9;
      --toolbar: #ffffff;
      --panel: #f8f9fb;
      --cm-popover-bg: #ffffff;
      --card: #ffffff;
      --btn-bg: #eef2f7;
    }
    * { box-sizing: border-box; }
    html, body {
      margin: 0;
      padding: 0;
      position: fixed;
      inset: 0;
      width: 100%;
      height: 100%;
      background: var(--bg);
      color: var(--text);
      font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", Roboto, sans-serif);
      font-size: 13px;
      overflow: hidden;
      overflow: clip;
    }
    .app {
      display: flex;
      flex-direction: column;
      width: 100%;
      height: 100%;
      background: var(--bg);
      color: var(--text);
      font-family: var(--font-sans, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Microsoft YaHei", Roboto, sans-serif);
      overflow: hidden;
      overflow: clip;
    }
    .toolbar {
      display: flex;
      align-items: center;
      flex-shrink: 0;
      gap: 5px;
      padding: 5px 8px;
      background: var(--toolbar);
      border-bottom: 1px solid var(--border);
      flex-wrap: wrap;
      position: relative;
      z-index: 95;
    }
    .group {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      max-width: 100%;
      gap: 4px;
    }
    .sep {
      width: 1px;
      height: 18px;
      background: var(--border);
      margin: 0 2px;
    }
    select, input, button {
      background: var(--btn-bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 5px;
      height: 26px;
      font-size: 12px;
      padding: 0 7px;
      outline: none;
    }
    select {
      color-scheme: dark;
      background-color: var(--btn-bg);
      color: var(--text);
    }
    select option, select optgroup {
      background-color: #25282e;
      color: #eaecef;
    }
    [data-theme="light"] select {
      color-scheme: light;
    }
    [data-theme="light"] select option, [data-theme="light"] select optgroup {
      background-color: #ffffff;
      color: #1b2230;
    }
    button {
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      min-width: 26px;
      white-space: nowrap;
    }
    button:hover { background: var(--btn-hover); }
    button.active {
      border-color: var(--accent);
      color: #a9caff;
      background: var(--accent-soft);
    }
    [data-theme="light"] button.active {
      color: var(--accent);
    }
    #fileSelect { max-width: 145px; }
    #pageInput { width: 38px; text-align: center; }
    #searchInput { width: 112px; }
    .muted { color: var(--muted); font-size: 12px; }
    .spacer { flex: 1; }
    .live-badge {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11px;
      color: var(--muted);
      padding: 0 4px;
    }
    .dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: #34a853;
      display: inline-block;
    }
    .dot.updating { background: #fbbc04; }

    .body-wrap {
      display: flex;
      flex: 1;
      overflow: hidden;
      position: relative;
      min-height: 0;
    }
    .search-drawer {
      display: none;
      width: 220px;
      background: #22252b;
      border-right: 1px solid var(--border);
      overflow-y: auto;
      padding: 8px;
      flex-shrink: 0;
    }
    .search-drawer.open { display: block; }
    .search-item {
      padding: 6px 8px;
      border-radius: 5px;
      cursor: pointer;
      margin-bottom: 4px;
      background: #2b2f37;
      border: 1px solid transparent;
    }
    .search-item:hover { border-color: var(--accent); }
    .search-item .pg { font-weight: 600; color: var(--accent); font-size: 11px; }
    .search-item .snip { color: var(--muted); font-size: 11px; margin-top: 2px; line-height: 1.35; }

    .split-container {
      display: flex;
      flex: 1;
      min-width: 0;
      min-height: 0;
      overflow: hidden;
    }
    .split-container.dir-row { flex-direction: row; }
    .split-container.dir-col { flex-direction: column; }

    .viewer {
      flex: 1 1 58%;
      min-width: 240px;
      min-height: 180px;
      background: var(--bg);
      overflow: auto;
      scroll-behavior: auto;
      cursor: grab;
    }
    .viewer-inner {
      min-width: 100%;
      width: max-content;
      padding: 14px 16px 36px;
      display: flex;
      flex-direction: column;
      align-items: center;
      gap: 14px;
    }
    .viewer.panning {
      cursor: grabbing !important;
      user-select: none;
    }
    .viewer.panning .page-card {
      cursor: grabbing !important;
    }
    .page-card {
      position: relative;
      background: #ffffff;
      box-shadow: 0 4px 18px rgba(0, 0, 0, 0.45);
      border-radius: 2px;
      overflow: hidden;
      flex-shrink: 0;
      cursor: grab;
    }
    .page-card.has-hover { cursor: pointer; }
    .page-card.has-link-hover,
    .page-card.has-link-hover .pdf-tl-span { cursor: pointer !important; }
    #backJumpBtn:disabled { opacity: 0.36; cursor: default; }
    #backJumpBtn:disabled:hover { background: var(--btn-bg); }
    .page-card img {
      display: block;
      width: 100%;
      height: 100%;
      user-select: none;
      pointer-events: none;
    }
    .page-overlay {
      position: absolute;
      inset: 0;
      pointer-events: none;
      z-index: 5;
    }
    .page-text-layer {
      position: absolute;
      inset: 0;
      overflow: hidden;
      z-index: 4;
      line-height: 1.0;
      font-size: 0;
      user-select: text;
      -webkit-user-select: text;
    }
    .viewer.panning .page-text-layer,
    .viewer.force-pan .page-text-layer {
      pointer-events: none;
      user-select: none;
    }
    .pdf-tl-span {
      position: absolute;
      color: transparent;
      white-space: pre;
      transform-origin: 0% 0%;
      line-height: 1.0;
      font-family: "Times New Roman", Times, Georgia, serif;
      cursor: text;
      user-select: text;
      -webkit-user-select: text;
    }
    .pdf-tl-span::selection {
      background: rgba(59, 130, 246, 0.28);
      color: transparent;
    }
    .pdf-flash-box {
      position: absolute;
      background: rgba(59, 130, 246, 0.14);
      border: 2px solid rgba(59, 130, 246, 0.92);
      border-radius: 4px;
      pointer-events: none;
      box-shadow: 0 0 0 3px rgba(59, 130, 246, 0.18);
      animation: pdfFlashFade 1.15s ease-out forwards;
    }
    .pdf-sent-hover-box {
      position: absolute;
      background: rgba(253, 224, 71, 0.30);
      border-bottom: 1.5px dashed rgba(217, 119, 6, 0.72);
      border-radius: 2px;
      pointer-events: none;
      mix-blend-mode: multiply;
    }
    .pdf-sent-hl-box {
      position: absolute;
      background: rgba(253, 224, 71, 0.56);
      border-bottom: 2px solid rgba(217, 119, 6, 0.95);
      border-radius: 2px;
      pointer-events: none;
      mix-blend-mode: multiply;
      animation: sentPulse 0.38s ease-out;
    }
    .pdf-link-hover-box {
      position: absolute;
      background: rgba(59, 130, 246, 0.16);
      border-bottom: 2px solid rgba(37, 99, 235, 0.95);
      border-radius: 2px;
      pointer-events: none;
      mix-blend-mode: multiply;
    }
    .pdf-link-target-ring {
      position: absolute;
      width: 28px;
      height: 28px;
      margin-left: -14px;
      margin-top: -14px;
      border-radius: 50%;
      border: 2.5px solid rgba(37, 99, 235, 0.92);
      background: rgba(59, 130, 246, 0.18);
      pointer-events: none;
      box-shadow: 0 0 0 4px rgba(59, 130, 246, 0.22);
      animation: linkTargetPulse 1.25s ease-out forwards;
    }
    @keyframes linkTargetPulse {
      0% { transform: scale(0.55); opacity: 1; }
      45% { transform: scale(1.25); opacity: 0.92; }
      100% { transform: scale(1.65); opacity: 0; }
    }
    @keyframes pdfFlashFade {
      0% { opacity: 1; background: rgba(59, 130, 246, 0.24); box-shadow: 0 0 0 4px rgba(59, 130, 246, 0.28); }
      45% { opacity: 0.92; background: rgba(59, 130, 246, 0.10); box-shadow: 0 0 0 2px rgba(59, 130, 246, 0.14); }
      100% { opacity: 0; background: rgba(59, 130, 246, 0); box-shadow: none; }
    }
    @keyframes sentPulse {
      0% { background: rgba(251, 191, 36, 0.82); }
      100% { background: rgba(253, 224, 71, 0.56); }
    }
    .hover-pill {
      position: fixed;
      background: rgba(27, 30, 38, 0.94);
      border: 1px solid var(--accent);
      color: #dbe8ff;
      font-size: 11px;
      padding: 3px 8px;
      border-radius: 5px;
      pointer-events: none;
      z-index: 60;
      display: none;
      max-width: 280px;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      box-shadow: 0 3px 10px rgba(0, 0, 0, 0.4);
    }
    .page-badge {
      position: absolute;
      right: 8px;
      bottom: 6px;
      background: rgba(24, 25, 28, 0.75);
      color: #e8eaed;
      font-size: 11px;
      padding: 2px 6px;
      border-radius: 4px;
      pointer-events: none;
      z-index: 6;
    }

    .splitter {
      background: var(--border);
      flex-shrink: 0;
      position: relative;
      transition: background 0.15s;
      z-index: 10;
    }
    .splitter:hover, .splitter.dragging { background: var(--accent); }
    .split-container.dir-row > .splitter {
      width: 5px;
      cursor: col-resize;
    }
    .split-container.dir-col > .splitter {
      height: 5px;
      cursor: row-resize;
    }
    .splitter.hidden, .zh-pane.hidden, .tex-pane-host.hidden { display: none; }

    .tex-pane-host {
      flex: 0 0 34%;
      min-width: 210px;
      min-height: 180px;
      background: var(--panel);
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .split-container.tri-col { flex-direction: row !important; }
    .split-container.tri-col > #viewer { order: 1; min-width: 210px; }
    .split-container.tri-col > #splitter { order: 2; width: 5px; height: auto; cursor: col-resize; }
    .split-container.tri-col > #zhPane { order: 3; min-width: 200px; }
    .split-container.tri-col > #splitterTex { order: 4; width: 5px; height: auto; cursor: col-resize; }
    .split-container.tri-col > #texPaneHost { order: 5; }
    @media (max-width: 720px) {
      .viewer { min-width: 150px; }
      .zh-pane { min-width: 160px; }
      .tex-pane-host { min-width: 150px; }
      .split-container.tri-col > #zhPane { min-width: 150px; }
      .split-container.tri-col > #viewer { min-width: 150px; }
    }
    .tex-solo-header {
      padding: 7px 10px;
      border-bottom: 1px solid var(--border);
      background: #23262d;
      display: flex;
      flex-direction: column;
      gap: 6px;
      flex-shrink: 0;
    }
    [data-theme="light"] .tex-solo-header {
      background: var(--toolbar);
    }

    .zh-pane {
      flex: 0 0 42%;
      min-width: 260px;
      min-height: 180px;
      background: var(--panel);
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .zh-header {
      padding: 8px 10px;
      border-bottom: 1px solid var(--border);
      background: #23262d;
      display: flex;
      flex-direction: column;
      gap: 6px;
      flex-shrink: 0;
    }
    .zh-header-top {
      display: flex;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      row-gap: 4px;
      gap: 6px;
    }
    .zh-title {
      font-weight: 600;
      font-size: 13px;
      color: var(--text);
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .zh-title .pill {
      font-size: 10px;
      font-weight: 500;
      padding: 1px 6px;
      border-radius: 99px;
      background: var(--accent-soft);
      color: #a9caff;
    }
    .zh-controls {
      display: flex;
      align-items: center;
      gap: 4px;
      flex-wrap: wrap;
    }
    .zh-controls button {
      height: 23px;
      font-size: 11px;
      padding: 0 7px;
    }
    .zh-filter-input {
      flex: 1;
      min-width: 90px;
      height: 23px;
      font-size: 11px;
      padding: 0 7px;
      background: #1b1d22;
    }
    .zh-list {
      flex: 1;
      overflow-y: auto;
      padding: 10px;
      display: flex;
      flex-direction: column;
      gap: 9px;
    }
    .zh-card {
      background: var(--card);
      border: 1px solid #353944;
      border-left: 3px solid transparent;
      border-radius: 7px;
      padding: 9px 11px;
      cursor: pointer;
      transition: border-color 0.15s, background 0.15s, box-shadow 0.2s;
    }
    .zh-card:hover {
      background: var(--card-hover);
      border-color: #4b5263;
    }
    .zh-card.is-current-page {
      border-left-color: var(--accent);
      background: #272d3a;
    }
    .zh-card.is-selected {
      border-color: var(--accent);
      border-left-color: var(--accent);
      background: var(--card-active);
      box-shadow: 0 0 0 1px rgba(106, 161, 255, 0.35);
    }
    .zh-card.is-todo {
      border-left-color: var(--todo);
    }
    .zh-card.is-locked {
      border-color: #36506e;
      border-left-color: #38bdf8;
      background: #232b36;
    }
    .zh-card.is-locked.is-selected {
      border-color: #38bdf8;
      background: #263549;
    }
    .badge-lock {
      background: rgba(56, 189, 248, 0.16);
      color: #7dd3fc;
      border: 1px solid rgba(56, 189, 248, 0.35);
    }
    .lock-card-btn {
      height: 20px;
      font-size: 10.5px;
      padding: 0 6px;
      background: transparent;
      border: 1px solid #444956;
      color: #a9b3c4;
    }
    .lock-card-btn:hover {
      border-color: #38bdf8;
      color: #e0f2fe;
      background: rgba(56, 189, 248, 0.12);
    }
    .lock-card-btn.is-locked {
      background: rgba(56, 189, 248, 0.18);
      border-color: rgba(56, 189, 248, 0.65);
      color: #7dd3fc;
      font-weight: 600;
    }
    .lock-menu-wrap {
      position: relative;
      display: inline-flex;
    }
    .lock-popover {
      display: none;
      position: fixed;
      top: 40px;
      left: 8px;
      width: min(268px, calc(100vw - 16px));
      max-width: calc(100vw - 16px);
      max-height: 72vh;
      overflow-y: auto;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--border);
      border-radius: 8px;
      box-shadow: 0 10px 28px rgba(0, 0, 0, 0.55);
      padding: 9px;
      z-index: 120;
    }
    .lock-mode-status { color: #7dd3fc; }
    [data-theme="light"] .lock-mode-status { color: #0369a1; }
    .lock-popover.open { display: block; }
    .lock-pop-title {
      font-size: 11px;
      color: var(--muted);
      margin-bottom: 6px;
      display: flex;
      justify-content: space-between;
      align-items: center;
    }
    .lock-mode-row {
      display: flex;
      gap: 4px;
      margin-bottom: 8px;
      padding-bottom: 8px;
      border-bottom: 1px solid #333845;
    }
    .lock-mode-row button {
      flex: 1;
      height: 24px;
      font-size: 11px;
      padding: 0 6px;
    }
    .lock-mode-row button.active {
      border-color: #38bdf8;
      color: #7dd3fc;
      background: rgba(56, 189, 248, 0.16);
    }
    .lock-sec-list {
      max-height: 270px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .lock-sec-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 4px 6px;
      border-radius: 5px;
      background: #2a2f39;
      font-size: 11.5px;
    }
    .lock-sec-row .sec-name {
      font-weight: 600;
      color: #dce4f2;
    }
    .lock-sec-row .sec-cnt {
      font-size: 10.5px;
      color: var(--muted);
      margin-left: 4px;
    }
    .lock-sec-row button {
      height: 21px;
      font-size: 10.5px;
      padding: 0 7px;
    }
    .lock-sec-row button.all-locked {
      border-color: rgba(56, 189, 248, 0.6);
      color: #7dd3fc;
      background: rgba(56, 189, 248, 0.16);
    }
    .pdf-lock-rail {
      position: absolute;
      border-left: 2.5px solid rgba(56, 189, 248, 0.72);
      pointer-events: none;
    }
    .pdf-author-bar {
      position: absolute;
      width: 3.5px;
      border-radius: 2px;
      pointer-events: auto;
      cursor: pointer;
      opacity: 0.92;
      transition: transform 0.12s ease, opacity 0.12s ease;
    }
    .pdf-author-bar:hover {
      transform: scaleX(1.65);
      opacity: 1;
    }
    .pdf-author-wash {
      position: absolute;
      border-radius: 2px;
      pointer-events: none;
    }
    .pdf-comment-wash {
      position: absolute;
      border-radius: 3px;
      background: rgba(245, 158, 11, 0.09);
      border-right: 2px solid rgba(245, 158, 11, 0.55);
      pointer-events: none;
    }
    .pdf-comment-sent-hl {
      position: absolute;
      border-radius: 2px;
      background: rgba(245, 158, 11, 0.17);
      border-bottom: 1.8px solid rgba(245, 158, 11, 0.85);
      pointer-events: none;
    }
    .pdf-comment-pin {
      position: absolute;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 2px;
      min-width: 22px;
      height: 18px;
      padding: 0 5px;
      border-radius: 99px;
      background: rgba(245, 158, 11, 0.94);
      color: #181a20;
      border: 1px solid rgba(254, 243, 199, 0.85);
      font-size: 10px;
      font-weight: 700;
      line-height: 1;
      box-shadow: 0 2px 6px rgba(0, 0, 0, 0.35);
      pointer-events: auto;
      cursor: pointer;
      z-index: 6;
      transform: translate(-50%, -15%);
      transition: transform 0.12s ease, background 0.12s ease;
    }
    .pdf-comment-pin:hover {
      background: #fbbf24;
      transform: translate(-50%, -15%) scale(1.12);
    }
    .zh-card.has-author {
      border-left-width: 3.5px;
      border-left-style: solid;
      border-left-color: var(--card-author-col, var(--accent));
    }
    .zh-card-author-pill {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      font-size: 10px;
      font-weight: 600;
      padding: 1px 6px;
      border-radius: 99px;
      border: 1px solid var(--card-author-border, rgba(106, 161, 255, 0.45));
      background: var(--card-author-bg, rgba(106, 161, 255, 0.12));
      color: var(--text);
      cursor: pointer;
      line-height: 1.35;
    }
    .zh-card-author-pill:hover {
      filter: brightness(1.12);
    }
    .author-dot {
      display: inline-block;
      width: 7px;
      height: 7px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .author-legend-bar {
      display: none;
      align-items: center;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 6px 10px;
      padding: 4px 10px;
      background: var(--toolbar);
      border-bottom: 1px solid var(--border-subtle);
      font-size: 11px;
      color: var(--text);
      flex-shrink: 0;
    }
    .author-legend-bar.open {
      display: flex;
    }
    .author-legend-left {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
      min-width: 0;
      flex: 1;
    }
    .author-legend-title {
      font-weight: 600;
      color: var(--muted);
      font-size: 10.5px;
      white-space: nowrap;
    }
    .author-legend-chips {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
    }
    .author-chip {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      height: 22px;
      padding: 0 8px;
      border-radius: 99px;
      border: 1px solid var(--border);
      background: var(--btn-bg);
      color: var(--text);
      font-size: 11px;
      cursor: pointer;
      white-space: nowrap;
    }
    .author-chip:hover {
      border-color: var(--accent);
    }
    .author-legend-actions {
      display: flex;
      align-items: center;
      gap: 4px;
      flex-shrink: 0;
      flex-wrap: wrap;
    }
    .author-legend-actions button {
      height: 22px;
      font-size: 10.5px;
      padding: 0 7px;
      white-space: nowrap;
    }
    .author-legend-actions button.active {
      border-color: var(--accent);
      color: var(--accent);
      background: var(--accent-soft);
    }
    .zh-card.flash-ring {
      animation: cardFlash 0.75s ease-out;
    }
    @keyframes cardFlash {
      0% { box-shadow: 0 0 0 3px rgba(106, 161, 255, 0.85); background: #334566; }
      100% { box-shadow: 0 0 0 1px rgba(106, 161, 255, 0.35); background: var(--card-active); }
    }
    .zh-card-meta {
      display: flex;
      align-items: center;
      gap: 5px;
      flex-wrap: wrap;
      margin-bottom: 4px;
    }
    .badge {
      font-size: 10.5px;
      padding: 1px 6px;
      border-radius: 4px;
      font-weight: 600;
      line-height: 1.4;
    }
    .badge-id {
      background: var(--accent-soft);
      color: #a9caff;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    }
    .badge-page {
      background: #333845;
      color: #cfd6e3;
    }
    .badge-lines {
      background: #2c303a;
      color: var(--muted);
      font-weight: 400;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    }
    .badge-todo {
      background: var(--todo-soft);
      color: var(--todo);
    }
    .copy-id-btn {
      margin-left: auto;
      height: 20px;
      font-size: 10.5px;
      padding: 0 6px;
      opacity: 0.72;
      background: transparent;
      border-color: #444956;
    }
    .zh-card:hover .copy-id-btn { opacity: 1; }
    .zh-card-heading {
      font-size: 12px;
      font-weight: 600;
      color: #d6e0f0;
      margin-bottom: 4px;
    }
    .zh-card-heading .sec {
      color: var(--muted);
      font-weight: 500;
    }
    .zh-en-preview {
      font-size: 11px;
      color: #8f98a8;
      line-height: 15.5px;
      max-height: 32px;
      margin-bottom: 6px;
      padding: 0 7px;
      border-left: 2px solid #3f4554;
      overflow: hidden;
      text-overflow: ellipsis;
      display: -webkit-box;
      -webkit-line-clamp: 2;
      -webkit-box-orient: vertical;
    }
    .zh-en-preview.is-sent-preview {
      border-left-color: #f59e0b;
      color: #dbe6f8;
      background: rgba(245, 158, 11, 0.08);
      border-radius: 0 4px 4px 0;
    }
    .zh-body {
      font-size: 13.5px;
      line-height: 1.68;
      color: var(--zh-text);
      white-space: pre-line;
      word-break: break-word;
    }
    .zh-sent {
      border-radius: 3px;
      cursor: pointer;
      transition: background 0.1s;
    }
    .zh-sent:hover, .zh-sent.is-hover {
      background: rgba(250, 204, 21, 0.16);
      color: #fff9db;
    }
    .zh-sent.is-active {
      background: rgba(250, 204, 21, 0.30);
      color: #fffdf0;
      box-shadow: inset 0 -1.5px 0 rgba(250, 204, 21, 0.92);
    }
    .zh-empty {
      color: var(--muted);
      text-align: center;
      padding: 28px 12px;
      font-size: 12.5px;
      line-height: 1.6;
    }
    .zh-tip {
      font-size: 11px;
      color: var(--muted);
      padding: 5px 10px;
      border-top: 1px solid var(--border);
      background: #22252c;
      flex-shrink: 0;
    }

    .toast {
      position: fixed;
      right: 16px;
      bottom: 16px;
      background: var(--toolbar);
      border: 1px solid var(--accent);
      color: var(--text);
      padding: 6px 12px;
      border-radius: 6px;
      font-size: 12px;
      opacity: 0;
      transition: opacity 0.25s;
      pointer-events: none;
      z-index: 150;
    }
    .toast.show { opacity: 1; }

    .mcp-only { display: none; }
    body.is-mcp-app .mcp-only { display: inline-flex; }
    .mcp-cap-hidden { display: none !important; }
    .mcp-action-btn {
      height: 20px;
      font-size: 10.5px;
      padding: 0 6px;
      background: transparent;
      border: 1px solid var(--border);
      color: var(--muted);
    }
    .mcp-action-btn:hover {
      border-color: var(--accent);
      color: var(--text);
      background: var(--accent-soft);
    }
    .sel-action-bar {
      position: fixed;
      display: none;
      align-items: center;
      gap: 4px;
      padding: 4px 6px;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--accent);
      border-radius: 7px;
      box-shadow: 0 6px 20px rgba(0, 0, 0, 0.42);
      z-index: 45;
    }
    .sel-action-bar.open { display: flex; }
    .sel-action-bar button {
      height: 22px;
      font-size: 11px;
      padding: 0 8px;
    }
    .card-pick-btn {
      width: 18px;
      height: 18px;
      min-width: 18px;
      padding: 0;
      border-radius: 4px;
      border: 1px solid var(--border);
      background: transparent;
      color: transparent;
      font-size: 11px;
      font-weight: 700;
      line-height: 1;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      cursor: pointer;
      transition: all 0.12s ease;
    }
    .card-pick-btn:hover {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: var(--accent);
    }
    .card-pick-btn.is-picked {
      border-color: var(--accent);
      background: var(--accent);
      color: #ffffff;
    }
    .zh-card.is-picked {
      border-color: var(--accent);
      box-shadow: inset 3px 0 0 var(--accent);
      background: var(--card-active);
    }
    .batch-review-bar {
      display: none;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
      padding: 6px 10px;
      background: var(--toolbar);
      border-bottom: 1px solid var(--accent);
      font-size: 11px;
    }
    .batch-review-bar.open { display: flex; }
    .batch-count-pill {
      padding: 1px 7px;
      border-radius: 999px;
      background: var(--accent-soft);
      color: var(--accent);
      font-weight: 700;
      font-size: 11px;
    }
    .batch-ids-preview {
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 10.5px;
      max-width: 190px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .batch-review-bar button {
      height: 22px;
      font-size: 11px;
      padding: 0 7px;
    }
    .batch-review-bar button.primary {
      background: var(--accent-soft);
      border-color: var(--accent);
      color: var(--text);
      font-weight: 600;
    }
    .review-modal-backdrop {
      position: fixed;
      inset: 0;
      display: none;
      align-items: center;
      justify-content: center;
      background: rgba(10, 12, 18, 0.58);
      backdrop-filter: blur(2px);
      z-index: 120;
      padding: 16px;
    }
    .review-modal-backdrop.open { display: flex; }
    .review-modal {
      width: 100%;
      max-width: 560px;
      max-height: 86vh;
      overflow-y: auto;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--accent);
      border-radius: 10px;
      box-shadow: 0 16px 42px rgba(0, 0, 0, 0.55);
      padding: 14px 16px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      color: var(--text);
    }
    .review-modal-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .review-modal-title {
      font-size: 13.5px;
      font-weight: 700;
      color: var(--text);
      display: flex;
      align-items: center;
      gap: 6px;
    }
    .review-modal-kbd {
      font-size: 10.5px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    }
    .review-targets {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      align-items: center;
      max-height: 82px;
      overflow-y: auto;
      padding: 6px 8px;
      border-radius: 6px;
      background: var(--bg);
      border: 1px solid var(--border-subtle);
    }
    .review-target-chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 7px;
      border-radius: 5px;
      background: var(--accent-soft);
      border: 1px solid rgba(106, 161, 255, 0.35);
      color: var(--text);
      font-size: 11px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    }
    .review-target-chip.is-locked {
      border-color: rgba(56, 189, 248, 0.65);
    }
    .review-target-chip button {
      border: none;
      background: transparent;
      color: var(--muted);
      padding: 0 2px;
      height: 14px;
      font-size: 11px;
      line-height: 1;
      cursor: pointer;
    }
    .review-target-chip button:hover { color: var(--text); }
    .review-excerpt-box {
      display: none;
      padding: 6px 9px;
      border-radius: 6px;
      background: var(--bg);
      border-left: 3px solid var(--accent);
      font-size: 11.5px;
      color: var(--muted);
      max-height: 76px;
      overflow-y: auto;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .review-excerpt-box.open { display: block; }
    .review-presets {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }
    .review-preset-btn {
      height: 24px;
      font-size: 11px;
      padding: 0 8px;
      border-radius: 999px;
      background: var(--btn-bg);
      border: 1px solid var(--border);
      color: var(--text);
      cursor: pointer;
    }
    .review-preset-btn:hover,
    .review-preset-btn.active {
      border-color: var(--accent);
      background: var(--accent-soft);
    }
    .review-prompt-input {
      width: 100%;
      min-height: 92px;
      max-height: 220px;
      resize: vertical;
      padding: 8px 10px;
      border-radius: 7px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--text);
      font-size: 12.5px;
      line-height: 1.5;
      font-family: inherit;
      outline: none;
    }
    .review-prompt-input:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 2px var(--accent-soft);
    }
    .review-modal-foot {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
    }
    .review-lock-hint {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11px;
      color: var(--muted);
      cursor: pointer;
      user-select: none;
    }
    .review-modal-actions {
      display: flex;
      align-items: center;
      gap: 6px;
      margin-left: auto;
    }
    .review-modal-actions button {
      height: 27px;
      font-size: 11.5px;
      padding: 0 11px;
      border-radius: 6px;
    }
    .review-modal-actions button.primary {
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
      font-weight: 600;
    }
    .review-modal-actions button.primary:hover {
      filter: brightness(1.08);
    }
    .empty-guide {
      position: absolute;
      inset: 0;
      display: none;
      align-items: center;
      justify-content: center;
      background: var(--bg);
      z-index: 40;
      padding: 20px;
      overflow-y: auto;
    }
    .empty-guide.open { display: flex; }
    .empty-guide-card {
      width: 100%;
      max-width: 780px;
      max-height: min(88vh, 720px);
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 16px 18px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      box-shadow: 0 8px 28px rgba(0, 0, 0, 0.25);
      overflow: hidden;
    }
    .empty-guide-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .proj-picker-controls {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 6px 10px;
    }
    .proj-picker-controls input[type="text"] {
      flex: 1;
      min-width: 180px;
      height: 28px;
      font-size: 12px;
      padding: 0 10px;
    }
    .proj-chk-label {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-size: 11.5px;
      color: var(--muted);
      cursor: pointer;
      user-select: none;
      white-space: nowrap;
    }
    .proj-picker-grid {
      display: grid;
      grid-template-columns: minmax(190px, 240px) minmax(0, 1fr);
      gap: 10px;
      min-height: 220px;
      max-height: 340px;
      flex: 1;
      overflow: hidden;
    }
    @media (max-width: 620px) {
      .proj-picker-grid {
        grid-template-columns: 1fr;
        max-height: 380px;
      }
    }
    .proj-sidebar-list, .proj-papers-list {
      display: flex;
      flex-direction: column;
      gap: 5px;
      overflow-y: auto;
      padding: 4px;
      border-radius: 7px;
      background: var(--panel);
      border: 1px solid var(--border-subtle);
    }
    .proj-item-btn {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      width: 100%;
      padding: 7px 9px;
      border-radius: 6px;
      border: 1px solid transparent;
      background: transparent;
      color: var(--text);
      text-align: left;
      cursor: pointer;
      height: auto;
      line-height: 1.35;
    }
    .proj-item-btn:hover {
      background: var(--card-hover);
      border-color: var(--border);
    }
    .proj-item-btn.active {
      background: var(--accent-soft);
      border-color: var(--accent);
    }
    .proj-item-name {
      font-size: 12px;
      font-weight: 600;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      flex: 1;
    }
    .proj-item-cnt {
      font-size: 10px;
      padding: 1px 6px;
      border-radius: 99px;
      background: var(--btn-bg);
      color: var(--muted);
      flex-shrink: 0;
    }
    .proj-paper-card {
      display: flex;
      flex-direction: column;
      gap: 3px;
      width: 100%;
      padding: 8px 10px;
      border-radius: 6px;
      border: 1px solid var(--border-subtle);
      background: var(--card);
      color: var(--text);
      text-align: left;
      cursor: pointer;
      height: auto;
      line-height: 1.4;
    }
    .proj-paper-card:hover {
      border-color: var(--accent);
      background: var(--card-hover);
    }
    .proj-paper-card.is-active {
      border-color: var(--accent);
      background: var(--card-active);
    }
    .proj-paper-top {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
    }
    .proj-paper-file {
      font-size: 12.5px;
      font-weight: 600;
      color: var(--text);
    }
    .proj-tag {
      font-size: 10px;
      padding: 0 5px;
      border-radius: 4px;
      font-weight: 600;
      line-height: 1.5;
      background: var(--btn-bg);
      color: var(--muted);
    }
    .proj-tag.primary { background: rgba(16, 185, 129, 0.16); color: #34d399; }
    .proj-tag.active { background: var(--accent-soft); color: var(--accent); }
    .proj-tag.last { background: rgba(245, 158, 11, 0.16); color: #fbbf24; }
    [data-theme="light"] .proj-tag.primary { color: #047857; }
    [data-theme="light"] .proj-tag.last { color: #b45309; }
    .proj-paper-title {
      font-size: 11.5px;
      color: var(--zh-text);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .proj-paper-rel {
      font-size: 10.5px;
      color: var(--muted);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .proj-roots-bar {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
      padding-top: 4px;
      border-top: 1px solid var(--border-subtle);
      font-size: 11px;
    }
    .proj-root-chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 1px 7px;
      border-radius: 99px;
      background: var(--panel);
      border: 1px solid var(--border);
      color: var(--muted);
      font-size: 10.5px;
    }
    .proj-root-chip button {
      height: 15px;
      width: 15px;
      padding: 0;
      border: none;
      background: transparent;
      color: var(--muted);
      font-size: 11px;
    }
    .proj-manual-details {
      border-top: 1px solid var(--border-subtle);
      padding-top: 6px;
      font-size: 11.5px;
      color: var(--muted);
    }
    .proj-manual-details summary {
      cursor: pointer;
      user-select: none;
      margin-bottom: 6px;
    }
    .diff-pdf-banner-actions {
      display: flex;
      align-items: center;
      gap: 5px;
      flex-shrink: 0;
      flex-wrap: wrap;
    }
    .empty-guide-title {
      font-size: 16px;
      font-weight: 700;
      color: var(--text);
    }
    .empty-guide-sub {
      font-size: 12px;
      color: var(--muted);
      line-height: 1.5;
    }
    .empty-guide-form {
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .empty-guide-form input {
      width: 100%;
      height: 30px;
      font-size: 12px;
      padding: 0 10px;
    }
    .empty-guide-actions {
      display: flex;
      gap: 8px;
      align-items: center;
    }
    .empty-guide-actions button.primary {
      background: var(--accent-soft);
      border-color: var(--accent);
      color: var(--text);
      font-weight: 600;
      height: 30px;
      padding: 0 14px;
    }
    .recent-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
      max-height: 220px;
      overflow-y: auto;
    }
    .recent-item {
      display: flex;
      flex-direction: column;
      gap: 2px;
      padding: 8px 10px;
      border-radius: 6px;
      border: 1px solid var(--border-subtle);
      background: var(--panel);
      cursor: pointer;
      text-align: left;
    }
    .recent-item:hover {
      border-color: var(--accent);
      background: var(--card-hover);
    }
    .recent-item-name {
      font-size: 12.5px;
      font-weight: 600;
      color: var(--text);
    }
    .recent-item-path {
      font-size: 11px;
      color: var(--muted);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }

    /* Right-pane mode tabs & built-in LaTeX source editor */
    .pane-tabs {
      display: inline-flex;
      align-items: center;
      flex-wrap: wrap;
      max-width: 100%;
      gap: 3px;
      background: var(--bg);
      padding: 2px;
      border-radius: 6px;
      border: 1px solid var(--border-subtle);
    }
    .pane-tab {
      height: 22px;
      font-size: 11.5px;
      font-weight: 600;
      padding: 0 8px;
      border: 1px solid transparent;
      border-radius: 4px;
      background: transparent;
      color: var(--muted);
      gap: 5px;
    }
    .pane-tab:hover {
      color: var(--text);
      background: var(--card-hover);
    }
    .pane-tab.active {
      background: var(--card);
      color: var(--text);
      border-color: var(--accent);
      box-shadow: 0 1px 3px rgba(0, 0, 0, 0.2);
    }
    .pane-tab .pill {
      font-size: 10px;
      font-weight: 500;
      padding: 0 5px;
      border-radius: 99px;
      background: var(--accent-soft);
      color: var(--accent);
    }
    .pane-tab .pill.dirty-pill {
      background: rgba(245, 158, 11, 0.22);
      color: #fbbf24;
    }
    [data-theme="light"] .zh-header {
      background: var(--toolbar);
    }
    [data-theme="light"] .zh-tip {
      background: var(--toolbar);
    }
    [data-theme="light"] .zh-filter-input {
      background: var(--bg);
    }
    [data-theme="light"] .search-drawer {
      background: var(--panel);
    }
    [data-theme="light"] .search-item {
      background: var(--card);
      border-color: var(--border-subtle);
    }
    [data-theme="light"] .zh-card:hover {
      border-color: #b6c2d3;
    }
    [data-theme="light"] .zh-card.is-current-page {
      background: #eef4ff;
    }
    [data-theme="light"] .zh-card.is-locked {
      background: #f0f9ff;
      border-color: #7dd3fc;
      border-left-color: #0284c7;
    }
    [data-theme="light"] .zh-card.is-locked.is-selected {
      background: #e0f2fe;
      border-color: #0284c7;
    }
    [data-theme="light"] .badge-id {
      color: #1d4ed8;
    }
    [data-theme="light"] .badge-page {
      background: #e2e8f0;
      color: #334155;
    }
    [data-theme="light"] .badge-lines {
      background: #eef2f7;
      color: #475569;
    }
    [data-theme="light"] .badge-lock {
      background: rgba(2, 132, 199, 0.12);
      color: #0369a1;
      border-color: rgba(2, 132, 199, 0.32);
    }
    [data-theme="light"] .lock-card-btn {
      border-color: var(--border);
      color: var(--muted);
    }
    [data-theme="light"] .copy-id-btn {
      border-color: var(--border);
    }
    [data-theme="light"] .lock-sec-row {
      background: var(--btn-bg);
    }
    [data-theme="light"] .lock-sec-row .sec-name {
      color: var(--text);
    }
    [data-theme="light"] .lock-sec-row button.all-locked {
      border-color: rgba(2, 132, 199, 0.45);
      color: #0369a1;
      background: rgba(2, 132, 199, 0.12);
    }
    [data-theme="light"] .zh-title .pill {
      color: #1d4ed8;
    }
    [data-theme="light"] .zh-card {
      border-color: var(--border);
    }
    [data-theme="light"] .lock-mode-row button.active {
      border-color: #0284c7;
      color: #0369a1;
      background: rgba(2, 132, 199, 0.12);
    }
    [data-theme="light"] .zh-card-heading {
      color: #1e293b;
    }
    [data-theme="light"] .zh-en-preview {
      color: #64748b;
      border-left-color: #cbd5e1;
    }
    [data-theme="light"] .zh-en-preview.is-sent-preview {
      color: #1e293b;
      border-left-color: #d97706;
      background: rgba(245, 158, 11, 0.12);
    }
    [data-theme="light"] .zh-sent:hover,
    [data-theme="light"] .zh-sent.is-hover {
      background: rgba(250, 204, 21, 0.28);
      color: #111827;
    }
    [data-theme="light"] .zh-sent.is-active {
      background: rgba(250, 204, 21, 0.46);
      color: #111827;
      box-shadow: inset 0 -1.5px 0 rgba(217, 119, 6, 0.92);
    }
    .edit-tex-card-btn {
      height: 20px;
      font-size: 10.5px;
      padding: 0 6px;
      background: transparent;
      border: 1px solid var(--border);
      color: var(--muted);
    }
    .edit-tex-card-btn:hover,
    .edit-tex-card-btn.active {
      border-color: var(--accent);
      color: var(--text);
      background: var(--accent-soft);
      font-weight: 600;
    }
    .inline-tex-editor {
      margin-top: 8px;
      padding: 8px 9px;
      border-radius: 7px;
      border: 1px solid var(--accent);
      background: var(--bg);
      display: flex;
      flex-direction: column;
      gap: 7px;
      cursor: default;
    }
    .inline-tex-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
      font-size: 10.5px;
      color: var(--muted);
    }
    .inline-tex-loc {
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      color: var(--accent);
      font-weight: 600;
    }
    .inline-tex-head-btns {
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }
    .inline-tex-head-btns button {
      height: 20px;
      font-size: 10px;
      padding: 0 6px;
    }
    .inline-tex-field {
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .inline-tex-label {
      font-size: 10.5px;
      font-weight: 600;
      color: var(--muted);
      display: flex;
      align-items: center;
      justify-content: space-between;
    }
    .inline-tex-title-input {
      width: 100%;
      height: 28px;
      font-size: 12px;
      font-weight: 600;
      padding: 0 8px;
      background: var(--panel);
      color: var(--text);
      border: 1px solid var(--accent);
      border-radius: 5px;
      font-family: ui-monospace, SFMono-Regular, "JetBrains Mono", Consolas, monospace;
    }
    .inline-tex-area {
      width: 100%;
      min-height: 76px;
      max-height: 260px;
      padding: 7px 8px;
      background: var(--panel);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 5px;
      font-family: ui-monospace, SFMono-Regular, "JetBrains Mono", Consolas, monospace;
      font-size: 12px;
      line-height: 1.5;
      resize: vertical;
      outline: none;
    }
    .inline-tex-area:focus,
    .inline-tex-title-input:focus {
      border-color: var(--accent);
      box-shadow: 0 0 0 2px var(--accent-soft);
    }
    .inline-tex-err {
      padding: 5px 7px;
      border-radius: 5px;
      background: rgba(220, 38, 38, 0.14);
      border: 1px solid rgba(239, 68, 68, 0.45);
      color: #fca5a5;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 10.5px;
      line-height: 1.4;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    [data-theme="light"] .inline-tex-err { color: #b91c1c; }
    .inline-tex-actions {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
    }
    .inline-tex-actions-left,
    .inline-tex-actions-right {
      display: inline-flex;
      align-items: center;
      gap: 5px;
    }
    .inline-tex-actions button {
      height: 24px;
      font-size: 11px;
      padding: 0 8px;
    }
    .tex-controls {
      display: none;
      align-items: center;
      gap: 4px;
      flex-wrap: wrap;
    }
    .tex-controls.open { display: flex; }
    .zh-controls.hidden { display: none; }
    .tex-file-select {
      max-width: 168px;
      height: 23px;
      font-size: 11px;
      padding: 0 5px;
      font-weight: 600;
      border-color: var(--accent);
    }
    .tex-jump-select {
      max-width: 156px;
      height: 23px;
      font-size: 11px;
      padding: 0 5px;
    }
    .tex-search-input {
      flex: 1;
      min-width: 88px;
      height: 23px;
      font-size: 11px;
      padding: 0 7px;
      background: var(--bg);
    }
    .tex-controls button {
      height: 23px;
      font-size: 11px;
      padding: 0 7px;
    }
    .tex-save-btn.is-dirty {
      border-color: #f59e0b;
      color: #fbbf24;
      background: rgba(245, 158, 11, 0.14);
      font-weight: 600;
    }
    [data-theme="light"] .tex-save-btn.is-dirty {
      color: #b45309;
    }
    .tex-compile-btn {
      border-color: var(--accent);
      background: var(--accent-soft);
      font-weight: 600;
    }
    .tex-view-wrap {
      display: none;
      flex: 1;
      min-height: 0;
      flex-direction: column;
      overflow: hidden;
    }
    .tex-view-wrap.open { display: flex; }
    .zh-list.hidden, .zh-tip.hidden { display: none; }
    .tex-span-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 4px 10px;
      font-size: 11px;
      color: var(--muted);
      background: var(--card);
      border-bottom: 1px solid var(--border-subtle);
      flex-shrink: 0;
    }
    .tex-span-bar .span-info {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .tex-span-bar .span-lock-tag {
      color: #38bdf8;
      font-weight: 600;
      margin-left: 6px;
    }
    .tex-span-bar button {
      height: 20px;
      font-size: 10.5px;
      padding: 0 6px;
      flex-shrink: 0;
    }
    .tex-diag-bar {
      display: none;
      flex-direction: column;
      max-height: 175px;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      font-size: 11px;
      flex-shrink: 0;
    }
    .tex-diag-bar.open { display: flex; }
    .tex-diag-bar.has-errors {
      border-bottom-color: rgba(239, 68, 68, 0.55);
    }
    .tex-diag-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 4px 8px;
      background: var(--card);
      border-bottom: 1px solid var(--border-subtle);
      flex-shrink: 0;
    }
    .tex-diag-tabs {
      display: flex;
      align-items: center;
      gap: 4px;
      flex-wrap: wrap;
    }
    .tex-diag-tab {
      height: 20px;
      font-size: 10.5px;
      padding: 0 7px;
      border-radius: 4px;
    }
    .tex-diag-tab.active {
      border-color: var(--accent);
      background: var(--accent-soft);
      color: var(--text);
      font-weight: 600;
    }
    .tex-diag-body {
      overflow-y: auto;
      padding: 5px 8px;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .tex-diag-item {
      display: flex;
      align-items: baseline;
      gap: 6px;
      cursor: pointer;
      color: #fca5a5;
      padding: 3px 6px;
      border-radius: 4px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      line-height: 1.4;
    }
    .tex-diag-item.is-warn { color: #fcd34d; }
    [data-theme="light"] .tex-diag-item { color: #b91c1c; }
    [data-theme="light"] .tex-diag-item.is-warn { color: #b45309; }
    .tex-diag-item:hover { background: rgba(106, 161, 255, 0.14); }
    .tex-diag-loc {
      flex-shrink: 0;
      font-size: 10px;
      padding: 0 5px;
      border-radius: 3px;
      background: var(--btn-bg);
      color: var(--accent);
    }
    .tex-diag-log {
      margin: 0;
      white-space: pre-wrap;
      word-break: break-all;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 10.5px;
      line-height: 1.42;
      color: var(--muted);
      user-select: text;
    }
    /* Phase 1: TeXPage-grade workspace (file tree + find/replace + syntax editor + autocomplete) */
    .tex-workspace {
      display: flex;
      flex: 1;
      min-height: 0;
      overflow: hidden;
    }
    .tex-file-tree {
      width: 184px;
      flex-shrink: 0;
      display: flex;
      flex-direction: column;
      background: var(--panel);
      border-right: 1px solid var(--border);
      overflow: hidden;
    }
    .tex-file-tree.collapsed { display: none; }
    .tex-file-tree.drop-hover {
      outline: 2px dashed var(--accent);
      outline-offset: -3px;
      background: var(--accent-soft);
    }
    .tex-tree-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 4px;
      padding: 5px 7px;
      border-bottom: 1px solid var(--border-subtle);
      background: var(--card);
      font-size: 11px;
      font-weight: 600;
      color: var(--text);
      flex-shrink: 0;
    }
    .tex-tree-actions {
      display: flex;
      gap: 3px;
    }
    .tex-tree-actions button {
      height: 20px;
      font-size: 10px;
      padding: 0 5px;
    }
    .tex-tree-list {
      flex: 1;
      overflow-y: auto;
      padding: 4px 5px 12px;
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .tex-tree-group {
      font-size: 10px;
      font-weight: 600;
      color: var(--tertiary);
      text-transform: uppercase;
      letter-spacing: 0.03em;
      padding: 6px 5px 2px;
    }
    .tex-tree-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 4px;
      padding: 4px 6px;
      border-radius: 5px;
      font-size: 11.5px;
      color: var(--text);
      cursor: pointer;
      border: 1px solid transparent;
    }
    .tex-tree-item:hover {
      background: var(--card-hover);
    }
    .tex-tree-item.active {
      background: var(--accent-soft);
      border-color: var(--accent);
      font-weight: 600;
    }
    .tex-tree-item-main {
      display: flex;
      align-items: center;
      gap: 5px;
      min-width: 0;
      flex: 1;
    }
    .tex-tree-name {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .tex-tree-meta {
      display: inline-flex;
      align-items: center;
      gap: 3px;
      flex-shrink: 0;
      font-size: 10px;
      color: var(--muted);
    }
    .tex-tree-rename {
      opacity: 0;
      height: 17px;
      font-size: 10px;
      padding: 0 4px;
      border-radius: 3px;
    }
    .tex-tree-item:hover .tex-tree-rename { opacity: 1; }
    .tex-editor-main {
      flex: 1;
      min-width: 0;
      display: flex;
      flex-direction: column;
      overflow: hidden;
    }
    .tex-find-bar {
      display: none;
      align-items: center;
      gap: 5px;
      flex-wrap: wrap;
      padding: 5px 8px;
      background: var(--card);
      border-bottom: 1px solid var(--border-subtle);
      flex-shrink: 0;
    }
    .tex-find-bar.open { display: flex; }
    .tex-find-bar input {
      height: 23px;
      font-size: 11px;
      padding: 0 7px;
      width: 135px;
      background: var(--bg);
    }
    .tex-find-bar button {
      height: 23px;
      font-size: 10.5px;
      padding: 0 6px;
    }
    .tex-find-count {
      font-size: 10.5px;
      color: var(--muted);
      min-width: 36px;
      text-align: center;
    }
    .tex-asset-preview {
      display: none;
      flex-direction: column;
      gap: 6px;
      padding: 8px 10px;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      flex-shrink: 0;
    }
    .tex-asset-preview.open { display: flex; }
    .tex-asset-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      font-size: 11.5px;
    }
    .tex-asset-body {
      display: flex;
      align-items: center;
      gap: 10px;
    }
    .tex-asset-img {
      max-height: 130px;
      max-width: 240px;
      border-radius: 5px;
      border: 1px solid var(--border);
      background: #ffffff;
      object-fit: contain;
    }
    .tex-asset-code {
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 11px;
      color: var(--accent);
      background: var(--bg);
      padding: 4px 7px;
      border-radius: 4px;
      border: 1px solid var(--border-subtle);
      word-break: break-all;
      user-select: text;
    }
    .tex-engine-select {
      height: 23px;
      font-size: 11px;
      padding: 0 4px;
      max-width: 82px;
    }
    .tex-editor-box {
      position: relative;
      flex: 1;
      min-height: 0;
      display: flex;
      overflow: hidden;
      background: var(--bg);
    }
    .tex-gutter {
      width: 56px;
      flex-shrink: 0;
      overflow: hidden;
      padding: 10px 6px 28px 4px;
      background: var(--panel);
      border-right: 1px solid var(--border-subtle);
      color: var(--tertiary);
      font-family: ui-monospace, SFMono-Regular, "JetBrains Mono", Consolas, monospace;
      font-size: 12.5px;
      line-height: 20px;
      text-align: right;
      user-select: none;
    }
    .tex-gutter-ln {
      height: 20px;
      padding-right: 2px;
      padding-left: 2px;
      border-left: 3px solid transparent;
      border-right: 2px solid transparent;
      cursor: pointer;
    }
    .tex-gutter-ln.has-author {
      border-left-color: var(--author-col, var(--accent));
      background: var(--author-bg, transparent);
    }
    .tex-gutter-ln.is-span-line {
      color: var(--accent);
      font-weight: 600;
      border-right-color: var(--accent);
      background: var(--accent-soft);
    }
    .tex-gutter-ln.is-locked-line {
      border-right-color: rgba(56, 189, 248, 0.65);
    }
    .tex-gutter-ln.is-err-line {
      color: #f87171;
      font-weight: 700;
      border-right-color: #ef4444;
      background: rgba(239, 68, 68, 0.14);
    }
    .tex-editor-stage {
      position: relative;
      flex: 1;
      min-width: 0;
      height: 100%;
      overflow: hidden;
      background: var(--bg);
    }
    .tex-highlight {
      position: absolute;
      top: 0;
      left: 0;
      bottom: 0;
      margin: 0;
      padding: 10px 12px 28px 10px;
      box-sizing: border-box;
      pointer-events: none;
      overflow: hidden;
      background: transparent;
      color: var(--text);
      font-family: ui-monospace, SFMono-Regular, "JetBrains Mono", Consolas, monospace;
      font-size: 12.5px;
      line-height: 20px;
      font-variant-ligatures: none;
      font-kerning: none;
      tab-size: 2;
      white-space: pre-wrap;
      word-break: break-word;
      z-index: 1;
    }
    .tex-highlight.nowrap {
      white-space: pre;
      word-break: normal;
    }
    .tex-highlight.nowrap .tex-hl-line {
      width: max-content;
      min-width: 100%;
    }
    .tex-hl-line {
      min-height: 20px;
    }
    .tex-hl-line.is-active-line {
      background: rgba(106, 161, 255, 0.08);
    }
    .tex-hl-line.is-err-line {
      background: rgba(239, 68, 68, 0.13);
    }
    .tex-hl-line.has-author {
      background: var(--author-bg, transparent);
    }
    /* Color-only tokens (no bold/italic width drift against transparent <textarea>) */
    .hl-comment { color: #6e7b8b; }
    .hl-sec { color: #f59e0b; }
    .hl-env { color: #c084fc; }
    .hl-ref { color: #38bdf8; }
    .hl-cmd { color: #7cb3ff; }
    .hl-math { color: #4ade80; }
    .hl-brace { color: #fbbf24; }
    [data-theme="light"] .hl-comment { color: #64748b; }
    [data-theme="light"] .hl-sec { color: #b45309; }
    [data-theme="light"] .hl-env { color: #7e22ce; }
    [data-theme="light"] .hl-ref { color: #0284c7; }
    [data-theme="light"] .hl-cmd { color: #1d4ed8; }
    [data-theme="light"] .hl-math { color: #15803d; }
    [data-theme="light"] .hl-brace { color: #b45309; }
    .tex-textarea {
      position: relative;
      z-index: 2;
      display: block;
      width: 100%;
      height: 100%;
      margin: 0;
      padding: 10px 12px 28px 10px;
      box-sizing: border-box;
      border: none;
      border-radius: 0;
      outline: none;
      resize: none;
      background: transparent;
      color: transparent;
      caret-color: var(--text);
      font-family: ui-monospace, SFMono-Regular, "JetBrains Mono", Consolas, monospace;
      font-size: 12.5px;
      line-height: 20px;
      font-variant-ligatures: none;
      font-kerning: none;
      tab-size: 2;
      overflow-y: auto;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .tex-textarea::selection {
      background: rgba(106, 161, 255, 0.34);
      color: transparent;
    }
    .tex-editor-stage.plain-mode .tex-highlight { display: none; }
    .tex-editor-stage.plain-mode .tex-textarea {
      background: var(--bg);
      color: var(--text);
    }
    .tex-editor-stage.plain-mode .tex-textarea::selection {
      color: inherit;
    }
    .tex-textarea.nowrap {
      white-space: pre;
      word-break: normal;
      overflow-x: auto;
    }
    .tex-ac-popup {
      display: none;
      position: absolute;
      z-index: 30;
      min-width: 220px;
      max-width: 340px;
      max-height: 210px;
      overflow-y: auto;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--accent);
      border-radius: 6px;
      box-shadow: 0 8px 24px rgba(0, 0, 0, 0.42);
      padding: 3px;
    }
    .tex-ac-popup.open { display: block; }
    .tex-ac-item {
      display: flex;
      flex-direction: column;
      gap: 1px;
      padding: 4px 7px;
      border-radius: 4px;
      cursor: pointer;
      font-size: 11.5px;
    }
    .tex-ac-item:hover, .tex-ac-item.active {
      background: var(--accent-soft);
    }
    .tex-ac-label {
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-weight: 600;
      color: var(--text);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    .tex-ac-detail {
      font-size: 10px;
      color: var(--muted);
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
    /* SyncTeX bidirectional cyan flash indicator on PDF */
    .synctex-flash-box {
      position: absolute;
      border: 2px solid #06b6d4;
      background: rgba(6, 182, 212, 0.24);
      border-radius: 3px;
      pointer-events: none;
      box-shadow: 0 0 0 3px rgba(6, 182, 212, 0.18);
      animation: synctexPulse 1.8s ease-out forwards;
      z-index: 8;
    }
    @keyframes synctexPulse {
      0% { opacity: 1; transform: scale(1.015); }
      65% { opacity: 0.92; transform: scale(1); }
      100% { opacity: 0; transform: scale(1); }
    }
    /* Git sync toolbar popover */
    .git-menu-wrap { position: relative; }
    .git-popover {
      display: none;
      position: fixed;
      top: 40px;
      left: 8px;
      width: min(356px, calc(100vw - 16px));
      max-width: calc(100vw - 16px);
      max-height: 72vh;
      overflow-y: auto;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--border);
      border-radius: 8px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.48);
      padding: 10px;
      z-index: 120;
      flex-direction: column;
      gap: 8px;
      font-size: 11.5px;
    }
    .git-popover.open { display: flex; }
    /* Phase 3: Multi-user Live OT + Async Draft Collaboration UI */
    .collab-menu-wrap { position: relative; }
    .collab-popover {
      display: none;
      position: fixed;
      top: 40px;
      left: 8px;
      width: min(376px, calc(100vw - 16px));
      max-width: calc(100vw - 16px);
      max-height: 76vh;
      overflow-x: hidden;
      overflow-y: auto;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--border);
      border-radius: 8px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.48);
      padding: 10px;
      z-index: 120;
      flex-direction: column;
      gap: 8px;
      font-size: 11.5px;
    }
    .collab-popover.open { display: flex; }
    /* Release updater toolbar button & popover */
    .upd-menu-wrap { position: relative; }
    .upd-btn {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      height: 26px;
      padding: 0 7px;
      font-size: 11px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      color: var(--muted);
    }
    .upd-btn.has-update {
      color: #86efac;
      border-color: rgba(34, 197, 94, 0.55);
      background: rgba(34, 197, 94, 0.14);
      font-weight: 600;
    }
    [data-theme="light"] .upd-btn.has-update {
      color: #15803d;
      border-color: rgba(21, 128, 61, 0.45);
      background: rgba(34, 197, 94, 0.12);
    }
    .upd-btn.stale-ui {
      color: #fcd34d;
      border-color: rgba(245, 158, 11, 0.6);
      background: rgba(245, 158, 11, 0.16);
      font-weight: 600;
    }
    [data-theme="light"] .upd-btn.stale-ui {
      color: #b45309;
      border-color: rgba(180, 83, 9, 0.45);
      background: rgba(245, 158, 11, 0.14);
    }
    .upd-dot {
      width: 6px;
      height: 6px;
      border-radius: 50%;
      background: #22c55e;
      display: none;
      flex-shrink: 0;
      box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.24);
    }
    .upd-btn.has-update .upd-dot { display: inline-block; }
    .upd-btn.stale-ui .upd-dot {
      display: inline-block;
      background: #f59e0b;
      box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.28);
    }
    .upd-popover {
      display: none;
      position: fixed;
      top: 40px;
      left: 8px;
      width: min(356px, calc(100vw - 16px));
      max-width: calc(100vw - 16px);
      max-height: 76vh;
      overflow-x: hidden;
      overflow-y: auto;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--border);
      border-radius: 8px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.48);
      padding: 10px;
      z-index: 120;
      flex-direction: column;
      gap: 8px;
      font-size: 11.5px;
    }
    .upd-popover.open { display: flex; }
    /* Compact collapsible top-toolbar overflow menu */
    .toolbar-more-wrap { position: relative; }
    .toolbar-more-popover {
      display: none;
      position: fixed;
      top: 40px;
      left: 8px;
      width: min(326px, calc(100vw - 16px));
      max-width: calc(100vw - 16px);
      max-height: 76vh;
      overflow-x: hidden;
      overflow-y: auto;
      background: var(--cm-popover-bg, #252830);
      border: 1px solid var(--border);
      border-radius: 8px;
      box-shadow: 0 12px 32px rgba(0, 0, 0, 0.48);
      padding: 10px;
      z-index: 120;
      flex-direction: column;
      gap: 9px;
      font-size: 11.5px;
    }
    .toolbar-more-popover.open { display: flex; }
    .toolbar-more-sec {
      display: flex;
      flex-direction: column;
      gap: 5px;
    }
    .toolbar-more-sec + .toolbar-more-sec {
      padding-top: 8px;
      border-top: 1px solid var(--border-subtle, var(--border));
    }
    .toolbar-more-title {
      display: flex;
      align-items: center;
      justify-content: space-between;
      font-size: 10.5px;
      font-weight: 600;
      color: var(--muted);
    }
    .toolbar-more-search {
      display: flex;
      align-items: center;
      gap: 5px;
    }
    .toolbar-more-search #searchInput {
      flex: 1;
      width: auto;
      min-width: 0;
    }
    .toolbar-more-grid {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }
    .toolbar-more-grid > button {
      height: 25px;
      font-size: 11.5px;
      padding: 0 8px;
    }
    .toolbar-more-footer {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
    }
    .upd-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    .upd-ver-pill {
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 11px;
      font-weight: 600;
      color: var(--text);
    }
    .upd-mode-badge {
      font-size: 10px;
      padding: 1px 6px;
      border-radius: 999px;
      background: var(--btn-bg);
      color: var(--muted);
      border: 1px solid var(--border-subtle);
    }
    .upd-notice-banner {
      display: none;
      flex-direction: column;
      gap: 4px;
      padding: 6px 8px;
      border-radius: 6px;
      background: rgba(245, 158, 11, 0.12);
      border: 1px solid rgba(245, 158, 11, 0.4);
      color: var(--text);
      font-size: 11px;
      line-height: 1.45;
    }
    .upd-notice-banner.open { display: flex; }
    .upd-notes-box {
      display: none;
      max-height: 140px;
      overflow-y: auto;
      padding: 6px 8px;
      border-radius: 5px;
      background: var(--bg);
      border: 1px solid var(--border-subtle);
      color: var(--text);
      font-size: 11px;
      line-height: 1.5;
      white-space: pre-wrap;
      word-break: break-word;
    }
    .upd-notes-box.open { display: block; }
    .upd-actions-row {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
      align-items: center;
    }
    .upd-actions-row button {
      height: 25px;
      font-size: 11px;
      padding: 0 9px;
    }
    .upd-settings-box {
      display: flex;
      flex-direction: column;
      gap: 6px;
      padding-top: 6px;
      border-top: 1px solid var(--border-subtle);
    }
    .upd-setting-row {
      display: flex;
      align-items: center;
      gap: 6px;
      font-size: 11px;
    }
    .upd-setting-row label {
      min-width: 62px;
      color: var(--muted);
      flex-shrink: 0;
    }
    .upd-setting-row select, .upd-setting-row input {
      flex: 1;
      min-width: 0;
      max-width: 100%;
      height: 24px;
      font-size: 11px;
      padding: 0 6px;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 4px;
      box-sizing: border-box;
    }
    .upd-mirror-chips {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
      padding-left: 68px;
    }
    .upd-mirror-chips button {
      height: 20px;
      font-size: 10px;
      padding: 0 6px;
    }
    .collab-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    .collab-status-pill {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-weight: 600;
      font-size: 11.5px;
      color: var(--text);
    }
    .collab-dot {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      background: var(--muted);
      display: inline-block;
      flex-shrink: 0;
    }
    .collab-dot.online { background: #22c55e; box-shadow: 0 0 0 3px rgba(34, 197, 94, 0.22); }
    .collab-dot.draft { background: #f59e0b; box-shadow: 0 0 0 3px rgba(245, 158, 11, 0.22); }
    .collab-role-badge {
      font-size: 10px;
      padding: 1px 6px;
      border-radius: 99px;
      background: var(--accent-soft);
      color: var(--accent);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      text-transform: uppercase;
    }
    .collab-members-list {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
      padding: 5px 6px;
      background: var(--bg);
      border: 1px solid var(--border-subtle);
      border-radius: 5px;
      min-height: 28px;
      align-items: center;
    }
    .collab-member-chip {
      display: inline-flex;
      align-items: center;
      gap: 4px;
      padding: 2px 6px;
      border-radius: 99px;
      background: var(--btn-bg);
      border: 1px solid var(--border);
      font-size: 10.5px;
      color: var(--text);
      cursor: pointer;
    }
    .collab-member-chip:hover { border-color: var(--accent); }
    .collab-member-swatch {
      width: 7px;
      height: 7px;
      border-radius: 50%;
      flex-shrink: 0;
    }
    .collab-mode-seg {
      display: grid;
      grid-template-columns: 1fr 1fr;
      gap: 4px;
      background: var(--bg);
      padding: 3px;
      border-radius: 6px;
      border: 1px solid var(--border-subtle);
    }
    .collab-mode-seg button {
      height: 24px;
      font-size: 11px;
      border-radius: 4px;
      border: 1px solid transparent;
      background: transparent;
      color: var(--muted);
    }
    .collab-mode-seg button.active {
      background: var(--accent-soft);
      color: var(--accent);
      border-color: var(--accent);
      font-weight: 600;
    }
    .collab-draft-box {
      display: none;
      flex-direction: column;
      gap: 6px;
      padding: 7px 8px;
      border-radius: 6px;
      background: rgba(245, 158, 11, 0.08);
      border: 1px solid rgba(245, 158, 11, 0.35);
    }
    .collab-draft-box.open { display: flex; }
    .collab-draft-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 5px;
    }
    .collab-draft-actions button {
      height: 24px;
      font-size: 11px;
      padding: 0 8px;
    }
    .collab-invite-box {
      display: flex;
      flex-direction: column;
      gap: 4px;
      padding-top: 4px;
      border-top: 1px solid var(--border-subtle);
    }
    .collab-invite-btns {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
    }
    .collab-invite-btns button {
      height: 22px;
      font-size: 10.5px;
      padding: 0 7px;
    }
    .collab-connect-form {
      display: flex;
      flex-direction: column;
      gap: 5px;
      padding-top: 4px;
      border-top: 1px solid var(--border-subtle);
    }
    .collab-connect-form input {
      width: 100%;
      box-sizing: border-box;
      height: 25px;
      font-size: 11px;
      padding: 0 7px;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 4px;
    }
    .collab-lan-box {
      display: flex;
      flex-direction: column;
      gap: 6px;
      padding: 7px 8px;
      border-radius: 6px;
      background: rgba(34, 197, 94, 0.08);
      border: 1px solid rgba(34, 197, 94, 0.30);
    }
    .collab-lan-row {
      display: flex;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
      min-width: 0;
    }
    .collab-lan-stop-btn {
      border-color: rgba(239, 68, 68, 0.5);
      color: #fca5a5;
    }
    [data-theme="light"] .collab-lan-stop-btn {
      border-color: rgba(220, 38, 38, 0.45);
      color: #b91c1c;
      background: rgba(239, 68, 68, 0.08);
    }
    .collab-lan-port {
      width: 64px;
      height: 25px;
      font-size: 11px;
      padding: 0 6px;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 4px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    }
    .collab-lan-url-preview {
      width: 100%;
      box-sizing: border-box;
      height: 24px;
      font-size: 10.5px;
      padding: 0 6px;
      background: var(--bg);
      color: var(--accent);
      border: 1px solid var(--border-subtle);
      border-radius: 4px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    }
    .tex-collab-strip {
      display: none;
      align-items: center;
      flex-wrap: wrap;
      gap: 5px;
      padding: 3px 8px;
      background: var(--toolbar);
      border-bottom: 1px solid var(--border-subtle);
      font-size: 10.5px;
      color: var(--muted);
    }
    .tex-collab-strip.open { display: flex; }
    .collab-draft-banner {
      display: none;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 5px 9px;
      background: rgba(245, 158, 11, 0.14);
      border-bottom: 1px solid rgba(245, 158, 11, 0.42);
      color: var(--text);
      font-size: 11px;
    }
    .collab-draft-banner.open { display: flex; }
    .collab-draft-banner.conflict {
      background: rgba(239, 68, 68, 0.16);
      border-bottom-color: rgba(239, 68, 68, 0.5);
    }
    .git-pop-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
    }
    .git-branch-badge {
      display: inline-flex;
      align-items: center;
      gap: 5px;
      font-weight: 600;
      color: var(--accent);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 11.5px;
    }
    .git-ab-pill {
      font-size: 10px;
      padding: 1px 6px;
      border-radius: 99px;
      background: var(--btn-bg);
      color: var(--muted);
    }
    .git-changes-list {
      max-height: 120px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 3px;
      background: var(--bg);
      border: 1px solid var(--border-subtle);
      border-radius: 5px;
      padding: 5px 6px;
    }
    .git-change-row {
      display: flex;
      align-items: center;
      gap: 6px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 10.5px;
    }
    .git-st-tag {
      width: 18px;
      text-align: center;
      font-weight: 700;
      border-radius: 3px;
      background: var(--btn-bg);
      color: #fbbf24;
      flex-shrink: 0;
    }
    .git-actions-row {
      display: flex;
      align-items: center;
      gap: 5px;
    }
    .git-actions-row input {
      flex: 1;
      height: 25px;
      font-size: 11px;
      padding: 0 7px;
      background: var(--bg);
    }
    .git-diff-box {
      display: none;
      max-height: 180px;
      overflow: auto;
      margin: 0;
      padding: 6px 8px;
      background: var(--bg);
      border: 1px solid var(--border-subtle);
      border-radius: 5px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 10px;
      line-height: 1.4;
      white-space: pre;
      user-select: text;
    }
    .git-diff-box.open { display: block; }
    .git-diff-add { color: #4ade80; }
    .git-diff-del { color: #f87171; }
    .git-diff-hunk { color: #38bdf8; }
    .git-commits-list {
      display: flex;
      flex-direction: column;
      gap: 3px;
      border-top: 1px solid var(--border-subtle);
      padding-top: 6px;
    }
    .git-commit-row {
      display: flex;
      align-items: baseline;
      gap: 6px;
      font-size: 10.5px;
      color: var(--muted);
    }
    .git-commit-sha {
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      color: var(--accent);
      flex-shrink: 0;
    }
    .git-commit-sub {
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      flex: 1;
      color: var(--text);
    }
    .tex-mirror {
      position: absolute;
      visibility: hidden;
      pointer-events: none;
      top: 0;
      left: 56px;
      padding: 10px 12px 28px 10px;
      box-sizing: border-box;
      font-family: ui-monospace, SFMono-Regular, "JetBrains Mono", Consolas, monospace;
      font-size: 12.5px;
      line-height: 20px;
      font-variant-ligatures: none;
      font-kerning: none;
      tab-size: 2;
      white-space: pre-wrap;
      word-break: break-word;
      overflow: hidden;
      z-index: -1;
    }
    .tex-mirror-ln {
      min-height: 20px;
    }
    /* Phase 2: Review Comments, Version History Timeline & Diff PDF Banner */
    .diff-pdf-banner {
      display: none;
      position: sticky;
      top: 0;
      left: 0;
      z-index: 35;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 6px 12px;
      background: linear-gradient(90deg, rgba(37, 99, 235, 0.94), rgba(124, 58, 237, 0.94));
      color: #ffffff;
      font-size: 11.5px;
      font-weight: 600;
      box-shadow: 0 3px 12px rgba(0, 0, 0, 0.35);
    }
    .diff-pdf-banner.open { display: flex; }
    .diff-pdf-banner button {
      height: 23px;
      font-size: 11px;
      padding: 0 9px;
      background: rgba(255, 255, 255, 0.18);
      border: 1px solid rgba(255, 255, 255, 0.45);
      color: #ffffff;
    }
    .diff-pdf-banner button:hover { background: rgba(255, 255, 255, 0.30); }
    .side-subview {
      display: none;
      flex: 1;
      min-height: 0;
      flex-direction: column;
      overflow: hidden;
    }
    .side-subview.open { display: flex; }
    .subview-bar {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
      padding: 6px 10px;
      background: var(--card);
      border-bottom: 1px solid var(--border-subtle);
      font-size: 11px;
      flex-shrink: 0;
    }
    .subview-bar button {
      height: 22px;
      font-size: 11px;
      padding: 0 7px;
    }
    .subview-bar input, .subview-bar select {
      height: 22px;
      font-size: 11px;
      padding: 0 6px;
      background: var(--bg);
    }
    .subview-scroll {
      flex: 1;
      overflow-y: auto;
      padding: 9px 10px 24px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .comment-composer, .comment-thread, .hist-card, .hist-compare-box {
      background: var(--card);
      border: 1px solid var(--border-subtle);
      border-radius: 8px;
      padding: 8px 10px;
      display: flex;
      flex-direction: column;
      gap: 6px;
      font-size: 11.5px;
    }
    .comment-thread.is-resolved { opacity: 0.72; }
    .comment-thread.is-flash {
      border-color: rgba(245, 158, 11, 0.95);
      box-shadow: 0 0 0 2px rgba(245, 158, 11, 0.32);
      transition: box-shadow 0.2s ease, border-color 0.2s ease;
    }
    .comment-thread-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      flex-wrap: wrap;
    }
    .comment-loc-btn {
      height: 20px;
      font-size: 10.5px;
      padding: 0 6px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      color: var(--accent);
      border-color: rgba(106, 161, 255, 0.45);
      background: var(--accent-soft);
    }
    .comment-quote {
      padding: 4px 7px;
      border-left: 2.5px solid var(--accent);
      background: var(--bg);
      color: var(--muted);
      font-size: 11px;
      border-radius: 0 4px 4px 0;
      font-style: italic;
    }
    .comment-msg {
      padding: 5px 7px;
      border-radius: 5px;
      background: var(--bg);
      display: flex;
      flex-direction: column;
      gap: 2px;
    }
    .comment-msg-meta {
      display: flex;
      justify-content: space-between;
      font-size: 10px;
      color: var(--muted);
    }
    .comment-msg-author { font-weight: 600; color: var(--text); }
    .comment-msg-body { color: var(--zh-text); white-space: pre-wrap; word-break: break-word; line-height: 1.45; }
    .comment-reply-row {
      display: flex;
      gap: 5px;
      align-items: center;
    }
    .comment-reply-row input {
      flex: 1;
      height: 24px;
      font-size: 11px;
      padding: 0 7px;
      background: var(--bg);
    }
    .comment-actions-row {
      display: flex;
      gap: 5px;
      flex-wrap: wrap;
      align-items: center;
    }
    .comment-actions-row button {
      height: 21px;
      font-size: 10.5px;
      padding: 0 7px;
    }
    .hist-compare-row {
      display: flex;
      align-items: center;
      gap: 5px;
      flex-wrap: wrap;
    }
    .hist-compare-row select {
      flex: 1;
      min-width: 110px;
      height: 24px;
      font-size: 11px;
    }
    .hist-diff-box {
      display: none;
      max-height: 260px;
      overflow: auto;
      margin: 0;
      padding: 7px 8px;
      background: var(--bg);
      border: 1px solid var(--border-subtle);
      border-radius: 6px;
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 10.5px;
      line-height: 1.42;
      white-space: pre;
      user-select: text;
    }
    .hist-diff-box.open { display: block; }
    .hist-file-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 6px;
      padding: 3px 6px;
      border-radius: 4px;
      background: var(--bg);
      font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
      font-size: 10.5px;
    }
    .hist-file-row button {
      height: 19px;
      font-size: 10px;
      padding: 0 6px;
    }
    /* Target Venue & Top-Exemplar Reference Library UI */
    #venueRefsBtn.vr-ok {
      border-color: rgba(34, 197, 94, 0.55);
      background: rgba(34, 197, 94, 0.14);
      color: #4ade80;
    }
    #venueRefsBtn.vr-warn {
      border-color: rgba(245, 158, 11, 0.6);
      background: rgba(245, 158, 11, 0.15);
      color: #fbbf24;
    }
    [data-theme="light"] #venueRefsBtn.vr-ok {
      color: #15803d;
      background: rgba(34, 197, 94, 0.12);
    }
    [data-theme="light"] #venueRefsBtn.vr-warn {
      color: #b45309;
      background: rgba(245, 158, 11, 0.14);
    }
    .vr-modal-backdrop {
      position: fixed;
      inset: 0;
      z-index: 225;
      background: rgba(0, 0, 0, 0.58);
      display: none;
      align-items: center;
      justify-content: center;
      padding: 16px;
      backdrop-filter: blur(2px);
    }
    .vr-modal-backdrop.open { display: flex; }
    .vr-modal {
      width: min(860px, 95vw);
      max-height: 90vh;
      display: flex;
      flex-direction: column;
      gap: 10px;
      background: var(--cm-popover-bg, #252830);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px 16px;
      box-shadow: 0 18px 48px rgba(0, 0, 0, 0.52);
      overflow: hidden;
    }
    .vr-modal-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      flex-wrap: wrap;
    }
    .vr-modal-title {
      font-size: 14px;
      font-weight: 700;
      display: flex;
      align-items: center;
      gap: 8px;
    }
    .vr-quota-pill {
      font-size: 11px;
      font-weight: 600;
      padding: 2px 8px;
      border-radius: 99px;
      background: rgba(245, 158, 11, 0.18);
      color: #fbbf24;
      border: 1px solid rgba(245, 158, 11, 0.45);
    }
    .vr-quota-pill.ok {
      background: rgba(34, 197, 94, 0.16);
      color: #4ade80;
      border-color: rgba(34, 197, 94, 0.45);
    }
    [data-theme="light"] .vr-quota-pill { color: #b45309; }
    [data-theme="light"] .vr-quota-pill.ok { color: #15803d; }
    .vr-modal-body {
      flex: 1 1 auto;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 12px;
      padding-right: 4px;
    }
    .vr-form-grid {
      display: grid;
      grid-template-columns: 1.5fr 1.1fr 0.65fr;
      align-items: end;
      gap: 8px;
    }
    @media (max-width: 620px) {
      .vr-form-grid {
        grid-template-columns: 1fr;
      }
    }
    .vr-field {
      display: flex;
      flex-direction: column;
      gap: 4px;
      min-width: 0;
    }
    .vr-field label {
      font-size: 11px;
      color: var(--muted);
      font-weight: 500;
    }
    .vr-field input, .vr-field select, .vr-field textarea {
      width: 100%;
      padding: 6px 8px;
      background: var(--bg);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      font-size: 12px;
      font-family: inherit;
    }
    .vr-field textarea {
      resize: vertical;
      line-height: 1.5;
    }
    .vr-actions-bar {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 7px;
    }
    .vr-actions-bar button.primary {
      background: var(--accent);
      border-color: var(--accent);
      color: #ffffff;
      font-weight: 600;
    }
    .vr-section-box {
      background: var(--panel);
      border: 1px solid var(--border-subtle);
      border-radius: 8px;
      padding: 10px 11px;
      display: flex;
      flex-direction: column;
      gap: 8px;
    }
    .vr-section-head {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      flex-wrap: wrap;
      font-size: 12px;
      font-weight: 600;
    }
    .vr-list {
      display: flex;
      flex-direction: column;
      gap: 6px;
      max-height: 250px;
      overflow-y: auto;
    }
    .vr-paper-row {
      display: flex;
      align-items: flex-start;
      gap: 8px;
      padding: 7px 8px;
      background: var(--card);
      border: 1px solid var(--border-subtle);
      border-radius: 6px;
      font-size: 11.5px;
    }
    .vr-paper-row input[type="checkbox"] {
      margin-top: 3px;
      flex-shrink: 0;
    }
    .vr-paper-main {
      flex: 1 1 auto;
      min-width: 0;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .vr-paper-title {
      font-weight: 600;
      color: var(--text);
      line-height: 1.38;
      word-break: break-word;
    }
    .vr-paper-meta {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 5px;
      font-size: 10.5px;
      color: var(--muted);
    }
    .vr-paper-btns {
      display: flex;
      flex-direction: column;
      gap: 4px;
      flex-shrink: 0;
    }
    .vr-paper-btns button {
      height: 22px;
      font-size: 10.5px;
      padding: 0 7px;
      white-space: nowrap;
    }
    .vr-tier-badge {
      display: inline-flex;
      align-items: center;
      font-size: 10px;
      font-weight: 700;
      padding: 1px 6px;
      border-radius: 4px;
      white-space: nowrap;
    }
    .vr-tier-best { background: rgba(245, 158, 11, 0.22); color: #fbbf24; border: 1px solid rgba(245, 158, 11, 0.5); }
    .vr-tier-spotlight { background: rgba(168, 85, 247, 0.22); color: #d8b4fe; border: 1px solid rgba(168, 85, 247, 0.5); }
    .vr-tier-oral { background: rgba(59, 130, 246, 0.22); color: #93c5fd; border: 1px solid rgba(59, 130, 246, 0.5); }
    .vr-tier-high { background: rgba(34, 197, 94, 0.18); color: #86efac; border: 1px solid rgba(34, 197, 94, 0.45); }
    .vr-tier-other { background: var(--btn-bg); color: var(--muted); border: 1px solid var(--border); }
    [data-theme="light"] .vr-tier-best { color: #b45309; }
    [data-theme="light"] .vr-tier-spotlight { color: #7e22ce; }
    [data-theme="light"] .vr-tier-oral { color: #1d4ed8; }
    [data-theme="light"] .vr-tier-high { color: #15803d; }
    .vr-status-line {
      font-size: 11px;
      color: var(--muted);
      min-height: 16px;
    }
    .review-venue-row {
      display: flex;
      align-items: center;
      gap: 8px;
      flex-wrap: wrap;
    }
    .review-venue-pill {
      font-size: 10.5px;
      padding: 1px 7px;
      border-radius: 99px;
      border: 1px solid var(--border);
      background: var(--bg);
      color: var(--accent);
      cursor: pointer;
    }
    .review-venue-pill:hover { background: var(--accent-soft); }
  </style>
</head>
<body>
  <div class="app">
    <div class="toolbar">
      <div class="group">
        <select id="fileSelect" title="选择 PDF"></select>
        <button id="openPaperPickerBtn" class="mcp-only" title="打开本地 PDF 文件或切换论文目录">📂 换论文</button>
      </div>
      <div class="sep"></div>
      <div class="group">
        <button id="prevBtn" title="上一页">◀</button>
        <input id="pageInput" type="number" min="1" value="1" />
        <span class="muted">/ <span id="pageCount">-</span></span>
        <button id="nextBtn" title="下一页">▶</button>
      </div>
      <div class="sep"></div>
      <div class="group">
        <button id="zoomOutBtn" title="缩小">−</button>
        <span id="zoomLabel" class="muted" style="min-width:34px;text-align:center;">适应</span>
        <button id="zoomInBtn" title="放大">+</button>
        <button id="fitBtn" class="active" title="适应宽度">适应</button>
        <button id="triColBtn" title="三栏并列同时查看：论文 PDF | 中文对照 | LaTeX 源码 (Alt+3)">三栏</button>
      </div>
      <div class="spacer"></div>
      <div class="group">
        <div class="collab-menu-wrap">
          <button id="collabMenuBtn" title="多人实时同屏协同 / TeXPage 风格异步草稿与邀请链接">🌐 协同</button>
          <div id="collabPopover" class="collab-popover">
            <div class="collab-head">
              <span class="collab-status-pill">
                <span id="collabStatusDot" class="collab-dot"></span>
                <span id="collabStatusLabel">单机模式（未连接房间）</span>
              </span>
              <span id="collabRoleBadge" class="collab-role-badge" style="display:none;">VIEWER</span>
            </div>
            <div id="collabRoomMeta" class="muted" style="font-size:10.5px;">同实验室局域网可直接点下方「🏠 一键局域网开房」，或粘贴他人分享的邀请链接加入。</div>
            <div id="collabLanBox" class="collab-lan-box">
              <div class="collab-lan-row">
                <span id="collabLanStatus" style="font-weight:600;font-size:11px;flex:1;min-width:0;">🏠 局域网一键开房</span>
                <input id="collabLanPortInput" class="collab-lan-port" type="number" min="1024" max="65535" value="8790" title="局域网协同监听端口（默认 8790）" />
                <button id="collabLanStartBtn" class="tex-compile-btn" style="height:25px;font-size:11px;padding:0 10px;white-space:nowrap;">🏠 一键开房</button>
                <button id="collabLanAttachBtn" class="tex-compile-btn" style="display:none;height:25px;font-size:11px;padding:0 8px;white-space:nowrap;" title="以房主身份接入当前运行中的局域网房间">🔗 接入房间</button>
                <button id="collabLanStopBtn" class="collab-lan-stop-btn" style="display:none;height:25px;font-size:11px;padding:0 8px;white-space:nowrap;">⏹ 关房</button>
              </div>
              <div id="collabLanActivePanel" style="display:none;flex-direction:column;gap:5px;">
                <div class="collab-lan-row">
                  <span class="muted" style="font-size:10.5px;white-space:nowrap;">局域网地址:</span>
                  <select id="collabLanIpSelect" style="flex:1;min-width:0;max-width:100%;height:23px;font-size:11px;"></select>
                </div>
                <input id="collabLanEditorPreview" class="collab-lan-url-preview" type="text" readonly title="发给同实验室合作者的编辑链接（点击自动全选）" />
                <div class="collab-lan-row" style="justify-content:space-between;flex-wrap:wrap;gap:4px;">
                  <button id="collabLanOpenBrowserBtn" style="height:21px;font-size:10.5px;padding:0 7px;white-space:nowrap;" title="在系统浏览器打开房间链接（直连 WebSocket）">🌐 浏览器打开</button>
                  <button id="collabLanRotateBtn" style="height:21px;font-size:10.5px;padding:0 7px;white-space:nowrap;" title="轮换房间令牌并吊销所有旧邀请链接（平时关房重开会自动保留旧链接）">🔄 换新链接</button>
                  <button id="collabLanFwBtn" style="height:21px;font-size:10.5px;padding:0 7px;white-space:nowrap;" title="同局域网同学连不上时放行端口">📋 防火墙放行命令</button>
                </div>
              </div>
              <div id="collabLanOtherRoomsNote" class="muted" style="display:none;font-size:10.5px;line-height:1.45;padding-top:2px;"></div>
            </div>
            <div id="collabOnlineSection" style="display:none;flex-direction:column;gap:7px;">
              <div class="collab-mode-seg">
                <button id="collabModeLiveBtn" class="active" title="所有修改通过 OT 实时同步到全员屏幕">⚡ 实时同屏</button>
                <button id="collabModeDraftBtn" title="修改仅保存在个人隔离草稿区，可独立预览 PDF 后三路合并提交">📝 异步草稿</button>
              </div>
              <div id="collabDraftBox" class="collab-draft-box">
                <div id="collabDraftInfo" style="font-size:11px;font-weight:500;">个人草稿模式：修改不会影响公共稿</div>
                <div class="collab-draft-actions">
                  <button id="collabDraftSaveBtn" title="将当前编辑内容保存到个人草稿区">💾 保存草稿</button>
                  <button id="collabDraftPreviewBtn" title="在隔离沙箱中编译个人预览 PDF（不影响公共 PDF）">👁 个人预览 PDF</button>
                  <button id="collabDraftMergeBtn" class="tex-compile-btn" title="运行三路合并将个人草稿提交到公共稿">🔀 合并提交</button>
                  <button id="collabDraftDiscardBtn" title="放弃当前文件的个人草稿">🗑 放弃</button>
                </div>
              </div>
              <div>
                <div class="muted" style="font-size:10.5px;margin-bottom:3px;">在线协作者（点击跳转到对方光标行）</div>
                <div id="collabMembersList" class="collab-members-list"></div>
              </div>
              <div id="collabInviteBox" class="collab-invite-box" style="display:none;">
                <div class="muted" style="font-size:10.5px;">复制带角色权限的房间邀请链接</div>
                <div id="collabInviteBtns" class="collab-invite-btns"></div>
              </div>
              <div style="display:flex;gap:6px;align-items:center;min-width:0;">
                <input id="collabNickInput" type="text" placeholder="我的协作昵称..." style="flex:1;min-width:0;height:24px;font-size:11px;padding:0 7px;background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:4px;" />
                <button id="collabDisconnectBtn" style="height:24px;font-size:11px;padding:0 8px;flex-shrink:0;white-space:nowrap;">断开</button>
              </div>
            </div>
            <div id="collabConnectForm" class="collab-connect-form">
              <input id="collabJoinUrlInput" type="text" placeholder="粘贴邀请链接（如 http://host:8790/r/paper?token=edt_...）" />
              <div style="display:flex;gap:5px;">
                <input id="collabJoinNickInput" type="text" placeholder="协作昵称（如 Ding）" style="flex:1;" />
                <button id="collabJoinBtn" class="tex-compile-btn" style="height:25px;font-size:11px;padding:0 10px;white-space:nowrap;">加入房间</button>
              </div>
            </div>
          </div>
        </div>
        <div class="git-menu-wrap">
          <button id="gitMenuBtn" title="本地 Git / GitHub 协作同步（拉取、Diff 预览、一键提交推送）">⎇ Git</button>
          <div id="gitPopover" class="git-popover">
            <div class="git-pop-head">
              <span id="gitBranchBadge" class="git-branch-badge">⎇ 检测仓库中...</span>
              <div style="display:flex;gap:4px;align-items:center;">
                <span id="gitAbPill" class="git-ab-pill" style="display:none;"></span>
                <button id="gitRefreshBtn" style="height:21px;font-size:10.5px;padding:0 6px;" title="刷新 Git 状态">↻</button>
              </div>
            </div>
            <div id="gitStatusNote" class="muted" style="font-size:10.5px;"></div>
            <div id="gitChangesList" class="git-changes-list"></div>
            <div class="git-actions-row">
              <button id="gitPullBtn" title="安全拉取远端更新 (git pull --rebase --autostash)">⬇ Pull 拉取</button>
              <button id="gitDiffBtn" title="预览当前工作区 Diff">📄 查看 Diff</button>
            </div>
            <pre id="gitDiffBox" class="git-diff-box"></pre>
            <div class="git-actions-row">
              <input id="gitCommitMsg" type="text" placeholder="提交说明 (Commit message)..." />
              <button id="gitPushBtn" class="tex-compile-btn" title="提交并推送到远端（自动忽略锁与中文对照文件）">⬆ 推送</button>
            </div>
            <div id="gitCommitsList" class="git-commits-list"></div>
          </div>
        </div>
        <div class="upd-menu-wrap" id="updMenuWrap">
          <button id="updMenuBtn" class="upd-btn" title="检查 Chengmen Paper Viewer Release 更新与自动升级设置">
            <span id="updBtnDot" class="upd-dot"></span>
            <span id="updBtnLabel">v--</span>
          </button>
          <div id="updPopover" class="upd-popover">
            <div class="upd-head">
              <span id="updVersionTitle" class="upd-ver-pill">Chengmen Paper Viewer</span>
              <span id="updInstallBadge" class="upd-mode-badge">Release</span>
            </div>
            <div id="updStatusLine" class="muted" style="font-size:11px;line-height:1.45;">正在读取版本状态...</div>
            <div id="updHostNoticeBox" class="upd-notice-banner">
              <div id="updHostNoticeText"></div>
              <div style="display:flex;justify-content:flex-end;">
                <button id="updDismissNoticeBtn" type="button" style="height:21px;font-size:10.5px;padding:0 7px;">知道了</button>
              </div>
            </div>
            <div id="updNotesBox" class="upd-notes-box"></div>
            <div class="upd-actions-row">
              <button id="updReloadUiBtn" type="button" class="tex-compile-btn" style="display:none;">🔄 刷新加载新版界面</button>
              <button id="updApplyBtn" type="button" class="tex-compile-btn" style="display:none;">⬇ 立即更新</button>
              <button id="updCheckBtn" type="button">↻ 检查更新</button>
              <button id="updSkipBtn" type="button" style="display:none;">跳过此版</button>
              <button id="updRollbackBtn" type="button" style="display:none;" title="一键回滚至更新前自动备份的上一版本">↩ 回滚上一版</button>
            </div>
            <div class="upd-settings-box">
              <div class="upd-setting-row">
                <label for="updPolicySelect">更新策略</label>
                <select id="updPolicySelect">
                  <option value="notify">检测到提示 + 一键热更新（推荐）</option>
                  <option value="auto">空闲时后台自动静默更新</option>
                  <option value="off">关闭自动联网检查（仅手动）</option>
                </select>
              </div>
              <div class="upd-setting-row">
                <label for="updChannelSelect">发布通道</label>
                <select id="updChannelSelect">
                  <option value="stable">稳定版 (stable)</option>
                  <option value="beta">抢先版 (beta)</option>
                </select>
              </div>
              <div class="upd-setting-row">
                <label for="updMirrorInput">国内镜像</label>
                <input id="updMirrorInput" type="text" placeholder="留空直连 GitHub（失败自动回退镜像）" />
                <button id="updSaveMirrorBtn" type="button" style="height:24px;font-size:10.5px;padding:0 7px;">保存</button>
              </div>
              <div class="upd-mirror-chips">
                <button type="button" data-mirror="">直连 GitHub</button>
                <button type="button" data-mirror="https://ghfast.top/">ghfast.top</button>
                <button type="button" data-mirror="https://gh-proxy.com/">gh-proxy.com</button>
              </div>
              <div id="updMetaFooter" class="muted" style="font-size:10px;line-height:1.4;"></div>
            </div>
          </div>
        </div>
        <div class="toolbar-more-wrap">
          <button id="toolbarMoreBtn" type="button" title="展开更多工具：英文 PDF 搜索、视图分栏、返回/抓手、PDF锁标、改动着色、会刊参考与刷新">⋯ 更多</button>
          <div id="toolbarMorePopover" class="toolbar-more-popover">
            <div class="toolbar-more-sec">
              <div class="toolbar-more-title"><span>🔍 英文 PDF 搜索</span></div>
              <div class="toolbar-more-search">
                <input id="searchInput" type="text" placeholder="搜英文 PDF..." />
                <button id="searchBtn">搜</button>
              </div>
            </div>
            <div class="toolbar-more-sec">
              <div class="toolbar-more-title"><span>📐 视图与分栏</span></div>
              <div class="toolbar-more-grid">
                <button id="zhToggleBtn" class="active" title="在右侧显示中文对照面板">中文对照</button>
                <button id="texToggleBtn" title="在右侧直接查看并改写 LaTeX (.tex) 英文源码">LaTeX 源码</button>
                <button id="splitDirBtn" title="切换左右分栏 / 上下分栏">左右分栏</button>
                <button id="openTexBtn" class="mcp-only mcp-cap-hidden" title="在 Antigravity 侧栏打开对应 .tex 源码">📄 源码</button>
              </div>
            </div>
            <div class="toolbar-more-sec">
              <div class="toolbar-more-title"><span>🛠 阅读与标注</span></div>
              <div class="toolbar-more-grid">
                <button id="backJumpBtn" disabled title="返回跳转前的位置 (Alt+←)">↩ 返回</button>
                <button id="panModeBtn" title="切换抓手平移模式（默认可直接划选复制英文；按住空格或拖空白处也可平移）">抓手</button>
                <button id="pdfLockMarkBtn" title="默认关闭以防干扰 PDF 排版判断；开启后仅在锁定段左侧显示细竖条">PDF锁标</button>
                <button id="authorColorBtn" class="active" title="按不同协作者 / Git 作者颜色在左侧 PDF、中文对照卡片与 LaTeX 源码中实时高亮改动区域">🎨 改动着色</button>
                <button id="venueRefsBtn" title="设置目标期刊/会议并检索下载 ≥12 篇顶配标杆论文 (Best/Spotlight → Oral) (Alt+V)">🎯 会刊/参考</button>
              </div>
            </div>
            <div class="toolbar-more-sec">
              <div class="toolbar-more-footer">
                <span class="live-badge" title="自动检测 PDF 与中文对照更新">
                  <span id="liveDot" class="dot"></span>
                  <span id="updatedAt">--:--:--</span>
                </span>
                <button id="reloadBtn" title="手动刷新">↻ 刷新</button>
              </div>
            </div>
          </div>
        </div>
      </div>
    </div>

    <div id="authorLegendBar" class="author-legend-bar" aria-label="多人改动分色图例">
      <div class="author-legend-left">
        <span id="authorLegendTitle" class="author-legend-title">🎨 改动分色</span>
        <div id="authorLegendChips" class="author-legend-chips"></div>
      </div>
      <div class="author-legend-actions">
        <button id="authorModeCollabBtn" type="button" class="active" title="显示实时协同 / 合并草稿记录的多人改动分色">⚡ 协同实时</button>
        <button id="authorModeGitBtn" type="button" title="调用 git blame 按 Git 提交作者对整篇论文分色（单人/Git 团队也可用）">⎇ 按Git作者</button>
        <button id="authorDiffPdfBtn" type="button" title="生成按不同作者颜色标注的 Track-Changes 修订对比 PDF">🎨 分色PDF</button>
        <button id="authorClearBtn" type="button" title="清空当前协同分色记录，开启新一轮审阅">🧹 清空本轮</button>
        <button id="authorLegendHideBtn" type="button" title="暂时关闭改动分色显示">✕</button>
      </div>
    </div>

    <div class="body-wrap">
      <div id="emptyGuide" class="empty-guide">
        <div class="empty-guide-card">
          <div class="empty-guide-head">
            <div class="empty-guide-title">📁 按项目切换论文 — Chengmen Paper Viewer</div>
            <button id="guideCloseBtn" type="button" style="display:none;height:25px;font-size:11.5px;padding:0 10px;">✕ 返回当前论文</button>
          </div>
          <div id="emptyGuideSub" class="empty-guide-sub">按项目自动发现主稿 PDF，切换 Antigravity 项目窗口时自动记住各自上次阅读的论文。</div>
          <div class="proj-picker-controls">
            <input id="projectSearchInput" type="text" placeholder="搜索项目名、PDF 文件名或中文标题..." />
            <label class="proj-chk-label" title="开启后，在 Antigravity 中切换不同项目工作区时自动切换至该项目的论文">
              <input id="autoSwitchWorkspaceChk" type="checkbox" checked />
              <span>随工作区自动切换</span>
            </label>
            <label class="proj-chk-label" title="默认仅显示主稿与有源码/中文对照的论文 PDF，勾选后显示项目内全部 PDF">
              <input id="projectShowAllPdfsChk" type="checkbox" />
              <span>显示全部 PDF</span>
            </label>
            <button id="projectRefreshBtn" type="button" style="height:28px;font-size:11.5px;padding:0 9px;" title="重新扫描项目目录">↻ 刷新</button>
          </div>
          <div id="projectPickerWrap" class="proj-picker-grid">
            <div id="projectSidebarList" class="proj-sidebar-list" aria-label="科研项目列表"></div>
            <div id="projectPapersList" class="proj-papers-list" aria-label="当前项目论文列表"></div>
          </div>
          <div id="projectRootsBar" class="proj-roots-bar">
            <span class="muted">扫描根目录:</span>
            <div id="projectRootsChips" style="display:flex;align-items:center;flex-wrap:wrap;gap:4px;"></div>
            <div style="display:flex;align-items:center;gap:4px;margin-left:auto;">
              <input id="projectAddRootInput" type="text" placeholder="添加其他项目根目录（如 D:\Papers）..." style="height:23px;font-size:11px;width:185px;padding:0 7px;" />
              <button id="projectAddRootBtn" type="button" style="height:23px;font-size:11px;padding:0 8px;">+ 添加</button>
            </div>
          </div>
          <details id="manualPathDetails" class="proj-manual-details">
            <summary>手动指定本地 PDF / 中文对照路径（或从最近列表恢复）</summary>
            <div class="empty-guide-form">
              <input id="guidePdfInput" type="text" placeholder="本地 PDF 路径或目录（例如 paper/main.pdf）" />
              <input id="guideZhInput" type="text" placeholder="可选：中文对照 JSON 路径（留空自动查找 *_zh.json）" />
              <div class="empty-guide-actions">
                <button id="guideOpenBtn" type="button" class="primary">打开论文</button>
              </div>
            </div>
            <div id="recentSection" style="display:none;margin-top:8px;">
              <div class="muted" style="margin-bottom:5px;">最近打开的论文</div>
              <div id="recentList" class="recent-list"></div>
            </div>
          </details>
        </div>
      </div>
      <aside id="searchDrawer" class="search-drawer"></aside>
      <div id="splitContainer" class="split-container dir-row">
        <section id="texPaneHost" class="tex-pane-host hidden">
          <div id="texPaneHeader" class="tex-solo-header">
            <div class="zh-header-top">
              <div class="zh-title">
                <span>LaTeX 源码</span>
                <span id="texTriDirtyPill" class="pill dirty-pill" style="display:none;">未保存</span>
              </div>
              <div style="display:flex;align-items:center;gap:6px;">
                <span id="texTriUpdatedAt" class="muted" style="font-size:11px;">源码就绪</span>
                <button id="exitTriColBtn" style="height:21px;font-size:10.5px;padding:0 7px;" title="退出三栏并列，返回双栏视图">双栏</button>
              </div>
            </div>
          </div>
        </section>
        <div id="splitterTex" class="splitter hidden" title="拖动调整中文对照与 LaTeX 源码宽度"></div>
        <main id="viewer" class="viewer">
          <div id="diffPdfBanner" class="diff-pdf-banner">
            <span id="diffPdfBannerText">📑 正在审阅修订对比 PDF</span>
            <div class="diff-pdf-banner-actions">
              <button id="publishSharedPdfBtn" type="button" style="display:none;" title="将你当前验证通过的个人独立编译 PDF 原子发布到公共主稿">📤 发布为公共 PDF</button>
              <button id="cleanCacheRecompileBtn" type="button" style="display:none;" title="清空你个人独立构建目录的 .aux/.bbl 缓存并重新全量编译">🧹 清缓存重编</button>
              <button id="exitDiffPdfBtn" type="button">✕ 返回原论文 PDF</button>
            </div>
          </div>
          <div id="viewerInner" class="viewer-inner"></div>
        </main>
        <div id="splitter" class="splitter" title="拖动调整分栏比例"></div>
        <section id="zhPane" class="zh-pane">
          <div id="zhPaneHeader" class="zh-header">
            <div class="zh-header-top">
              <div class="pane-tabs">
                <button id="paneTabZhBtn" class="pane-tab active" title="切换至中文逐句对照卡片">
                  <span>中文对照</span>
                  <span id="zhCountPill" class="pill">0 段</span>
                </button>
                <button id="paneTabTexBtn" class="pane-tab" title="切换至 LaTeX (.tex) 源码直接改写英文">
                  <span>LaTeX 源码</span>
                  <span id="texDirtyPill" class="pill dirty-pill" style="display:none;">未保存</span>
                </button>
                <button id="paneTabBothBtn" class="pane-tab" title="三栏并列：论文 PDF | 中文对照 | LaTeX 源码 (Alt+3)">
                  <span>三栏</span>
                </button>
                <button id="paneTabCommentsBtn" class="pane-tab" title="段落与行级审稿批注（支持回复、解决状态与一键交 AI 修改）">
                  <span>💬 批注</span>
                  <span id="commentsCountPill" class="pill" style="display:none;">0</span>
                </button>
                <button id="paneTabHistoryBtn" class="pane-tab" title="Git 版本历史时间线、单章回滚与 Track-Changes Diff PDF">
                  <span>🕒 历史</span>
                </button>
              </div>
              <div style="display:flex;align-items:center;gap:6px;">
                <div class="lock-menu-wrap">
                  <button id="lockMenuBtn" style="height:22px;font-size:11px;padding:0 7px;" title="按整节一键锁定/解锁，或切换拦截模式">🔒 锁定管理 (0) ▾</button>
                  <div id="lockPopover" class="lock-popover">
                    <div class="lock-pop-title">
                      <span>Agent 拦截模式</span>
                      <span id="lockModeStatus" class="lock-mode-status">硬锁禁改</span>
                    </div>
                    <div class="lock-mode-row">
                      <button id="lockModeDenyBtn" class="active" title="严格禁止 Agent 改动任何已锁定段落，必须先在此解锁">🔒 硬锁禁改</button>
                      <button id="lockModeAskBtn" title="Agent 碰触锁定段时强制弹窗向你申请批准">✋ 弹窗确认</button>
                    </div>
                    <div class="lock-pop-title"><span>按整节一键锁定 / 解锁</span></div>
                    <div id="lockSecList" class="lock-sec-list"></div>
                  </div>
                </div>
                <span id="zhUpdatedAt" class="muted" style="font-size:11px;">同步 --:--:--</span>
              </div>
            </div>
            <div id="zhControlsRow" class="zh-controls">
              <button id="filterAllBtn" class="active" data-filter="all">全部</button>
              <button id="filterPageBtn" data-filter="page">仅当前页 (P1)</button>
              <button id="filterLockedBtn" data-filter="locked">仅已锁 (0)</button>
              <button id="filterTodoBtn" data-filter="todo">仅待写</button>
              <button id="autoSyncBtn" class="active" title="滚动 PDF 时自动高亮并滚动到对应中文段落">跟随</button>
              <input id="zhFilterInput" class="zh-filter-input" type="text" placeholder="筛编号/中文..." />
            </div>
            <div id="texControlsRow" class="tex-controls">
              <button id="texTreeToggleBtn" class="active" title="展开/收起左侧项目文件树（TeX / Bib / 样式 / 图表）">📁 文件</button>
              <select id="texFileSelect" class="tex-file-select" style="display:none;" title="切换主文件或 \input 子文件直接编辑"></select>
              <select id="texJumpSelect" class="tex-jump-select" title="按章节或图表一键跳转至对应 LaTeX 源码行（自动切换所属子文件）">
                <option value="">跳至段落...</option>
              </select>
              <select id="texEngineSelect" class="tex-engine-select" title="选择 LaTeX 编译引擎（默认自动识别 pdfLaTeX / XeLaTeX）">
                <option value="auto">Auto</option>
                <option value="pdflatex">pdfLaTeX</option>
                <option value="xelatex">XeLaTeX</option>
                <option value="lualatex">LuaLaTeX</option>
              </select>
              <button id="texWrapBtn" class="active" title="切换自动换行（开启便于直接改写英文段落，关闭便于查看宽表格）">换行</button>
              <button id="texSyntaxBtn" class="active" title="开关 LaTeX 语法高亮">🎨</button>
              <button id="texFindBtn" title="打开查找与替换栏 (Ctrl+H)">🔍 替换</button>
              <input id="texSearchInput" class="tex-search-input" type="text" placeholder="搜源码 / :行号" title="输入英文/命令回车搜下一处，或输入 :180 跳至第 180 行" />
              <button id="texReloadDiskBtn" title="从磁盘重新加载最新文件">重读</button>
              <button id="texSaveBtn" class="tex-save-btn" title="保存修改到磁盘 (Ctrl+S)">💾 保存</button>
              <button id="texCompileBtn" class="tex-compile-btn" title="保存并运行主文件编译 + SyncTeX + 自动 BibTeX (Ctrl+Enter)">⚡ 保存并编译</button>
            </div>
          </div>
          <div id="batchReviewBar" class="batch-review-bar">
            <span id="batchCountPill" class="batch-count-pill">已选 0 段</span>
            <span id="batchIdsPreview" class="batch-ids-preview"></span>
            <button id="batchPickSecBtn" title="一键勾选当前所在整节的全部段落">整节全选</button>
            <button id="batchPickPageBtn" title="一键勾选当前页的全部段落">本页全选</button>
            <button id="batchChatBtn" title="就已选多个段落输入自定义问题发给左侧对话 (Alt+C)">📎 联合提问</button>
            <button id="batchReviewBtn" class="primary" title="将已选多个段落合并发给 Agent 联合审校 (Alt+R)">✨ 联合审校</button>
            <button id="batchClearBtn" title="清空已勾选段落 (Esc)">清空</button>
          </div>
          <div id="zhList" class="zh-list"></div>
          <div id="zhTipBar" class="zh-tip">快捷键：<b>Alt+3</b> 三栏并列 · <b>J/K</b> 切段 · <b>X</b> 多选 · <b>Alt+C</b> 提问 · <b>Alt+R</b> 审校 · <b>Alt+E</b> 源码 · <b>Alt+L</b> 锁段 · <b>[/]</b> 翻页</div>
          <div id="texViewWrap" class="tex-view-wrap">
            <div id="texWorkspace" class="tex-workspace">
              <aside id="texFileTree" class="tex-file-tree">
                <div class="tex-tree-head">
                  <span>项目文件</span>
                  <div class="tex-tree-actions">
                    <button id="texNewFileBtn" title="新建 .tex / .bib 文件">+ 新建</button>
                    <button id="texUploadAssetBtn" title="上传图表文件到 figures/（也可直接拖入）">⬆ 传图</button>
                    <button id="texTreeRefreshBtn" title="刷新项目文件树与补全符号">↻</button>
                  </div>
                </div>
                <div id="texTreePromptRow" style="display:none;padding:5px 6px;border-bottom:1px solid var(--border-subtle);background:var(--bg);gap:4px;flex-direction:column;">
                  <input id="texTreePromptInput" type="text" style="width:100%;height:22px;font-size:11px;padding:0 6px;" placeholder="例如 sections/new.tex" />
                  <div style="display:flex;gap:4px;justify-content:flex-end;">
                    <button id="texTreePromptOk" style="height:20px;font-size:10px;padding:0 7px;" class="tex-compile-btn">确定</button>
                    <button id="texTreePromptCancel" style="height:20px;font-size:10px;padding:0 6px;">取消</button>
                  </div>
                </div>
                <input id="texUploadInput" type="file" accept=".pdf,.png,.jpg,.jpeg,.svg,.webp" style="display:none;" />
                <div id="texTreeList" class="tex-tree-list"></div>
              </aside>
              <div id="texEditorMain" class="tex-editor-main">
                <div id="texSpanBar" class="tex-span-bar">
                  <div id="texSpanInfo" class="span-info">LaTeX 源码就绪 · 双击左侧 PDF 任意位置可 SyncTeX 精准反跳至源码行</div>
                  <div style="display:flex;gap:4px;align-items:center;">
                    <button id="texDiagToggleBtn" style="display:none;" title="展开/收起编译诊断与日志面板">📋 日志</button>
                    <button id="texAttachBtn" class="mcp-only mcp-ctx-btn mcp-cap-hidden" title="将当前光标所在的段落/选区附加到下一条 Agent 对话">📎 对话</button>
                    <button id="texReviewBtn" class="mcp-only mcp-msg-btn mcp-cap-hidden" title="将当前光标所在的段落/选区发给 Agent 审校润色">✨ 审校</button>
                    <button id="texJumpPdfBtn" title="SyncTeX 正向跳转至左侧 PDF 对应位置 (Ctrl+J)">↖ 定位 PDF</button>
                  </div>
                </div>
                <div id="texCollabStrip" class="tex-collab-strip"></div>
                <div id="texDraftBanner" class="collab-draft-banner">
                  <span id="texDraftBannerText">📝 异步个人草稿模式 · 修改仅对自己可见</span>
                  <div style="display:flex;gap:5px;flex-shrink:0;">
                    <button id="texDraftQuickPreviewBtn" style="height:21px;font-size:10.5px;padding:0 7px;">👁 个人预览</button>
                    <button id="texDraftQuickMergeBtn" class="tex-compile-btn" style="height:21px;font-size:10.5px;padding:0 8px;">🔀 合并提交</button>
                  </div>
                </div>
                <div id="texFindBar" class="tex-find-bar">
                  <input id="texFindInput" type="text" placeholder="查找..." />
                  <span id="texFindCount" class="tex-find-count">0/0</span>
                  <button id="texFindPrevBtn" title="上一处 (Shift+Enter)">↑</button>
                  <button id="texFindNextBtn" title="下一处 (Enter)">↓</button>
                  <button id="texFindCaseBtn" title="区分大小写">Aa</button>
                  <input id="texReplaceInput" type="text" placeholder="替换为..." />
                  <button id="texReplaceOneBtn" title="替换当前选中项">替换</button>
                  <button id="texReplaceAllBtn" title="替换当前文件全部匹配项">全部替换</button>
                  <button id="texFindCloseBtn" title="关闭查找替换栏 (Esc)">✕</button>
                </div>
                <div id="texAssetPreview" class="tex-asset-preview">
                  <div class="tex-asset-head">
                    <span id="texAssetTitle" style="font-weight:600;"></span>
                    <div style="display:flex;gap:4px;">
                      <button id="texAssetCopyBtn" title="复制 \includegraphics 代码">📋 复制代码</button>
                      <button id="texAssetInsertBtn" title="在当前编辑器光标处插入 \includegraphics">➕ 插入光标</button>
                      <button id="texAssetCloseBtn" title="关闭资源预览">✕</button>
                    </div>
                  </div>
                  <div class="tex-asset-body">
                    <img id="texAssetImg" class="tex-asset-img" alt="Asset preview" />
                    <div style="display:flex;flex-direction:column;gap:5px;min-width:0;flex:1;">
                      <div id="texAssetMeta" class="muted" style="font-size:11px;"></div>
                      <div id="texAssetCode" class="tex-asset-code"></div>
                    </div>
                  </div>
                </div>
                <div id="texDiagBar" class="tex-diag-bar"></div>
                <div id="texEditorBox" class="tex-editor-box">
                  <div id="texGutter" class="tex-gutter"></div>
                  <div id="texEditorStage" class="tex-editor-stage">
                    <pre id="texHighlight" class="tex-highlight" aria-hidden="true"></pre>
                    <textarea id="texTextarea" class="tex-textarea" spellcheck="false" placeholder="正在加载 .tex 源码..."></textarea>
                  </div>
                  <div id="texAcPopup" class="tex-ac-popup"></div>
                  <div id="texMirror" class="tex-mirror" aria-hidden="true"></div>
                </div>
                <div id="texTipBar" class="zh-tip">快捷键：<b>Ctrl+S</b> 保存 · <b>Ctrl+Enter</b> 编译(SyncTeX+BibTeX) · <b>Ctrl+J</b> 正向跳 PDF · <b>双击 PDF</b> 反向跳源码 · <b>Ctrl+H</b> 替换 · <b>Ctrl+Space</b> 补全</div>
              </div>
            </div>
          </div>
          <div id="commentsViewWrap" class="side-subview">
            <div class="subview-bar">
              <div style="display:flex;gap:4px;align-items:center;">
                <button id="commentsFilterOpenBtn" class="active" type="button">未解决</button>
                <button id="commentsFilterAllBtn" type="button">全部</button>
                <button id="commentsExportMdBtn" type="button" title="复制 Markdown 批注清单">📋 导出</button>
                <button id="commentsRefreshBtn" type="button" title="刷新批注">↻</button>
              </div>
              <div style="display:flex;gap:4px;align-items:center;">
                <span class="muted">署名:</span>
                <input id="commentAuthorInput" type="text" style="width:82px;" placeholder="Author" />
              </div>
            </div>
            <div class="subview-scroll">
              <div id="commentComposer" class="comment-composer">
                <div style="display:flex;align-items:center;justify-content:space-between;gap:6px;">
                  <span id="commentTargetLabel" class="muted">新建全稿批注（点击 PDF 句子/段落将自动绑定位置）</span>
                  <div style="display:flex;align-items:center;gap:4px;flex-shrink:0;">
                    <button id="commentBindActiveBtn" type="button" style="display:none;height:19px;font-size:10px;padding:0 5px;">📍 绑定当前句</button>
                    <button id="commentClearTargetBtn" type="button" style="display:none;height:19px;font-size:10px;padding:0 5px;">✕ 清除定位</button>
                  </div>
                </div>
                <div id="commentTargetQuote" class="comment-quote" style="display:none;"></div>
                <textarea id="commentNewText" rows="3" style="width:100%;padding:6px 7px;background:var(--bg);color:var(--text);border:1px solid var(--border);border-radius:5px;font-size:11.5px;resize:vertical;" placeholder="输入审稿批注、导师意见或修改建议（批注不直接改源码；直接改稿请切到「LaTeX」页）(Ctrl+Enter 发表)..."></textarea>
                <div style="display:flex;justify-content:flex-end;gap:6px;">
                  <button id="commentCreateBtn" type="button" class="tex-compile-btn" style="height:24px;padding:0 10px;">➕ 发表批注</button>
                </div>
              </div>
              <div id="commentsList" style="display:flex;flex-direction:column;gap:8px;"></div>
            </div>
          </div>
          <div id="historyViewWrap" class="side-subview">
            <div class="subview-bar">
              <span id="histBranchLabel" style="font-weight:600;color:var(--accent);">🕒 Git 版本历史 &amp; 修订对比</span>
              <button id="histRefreshBtn" type="button" title="刷新提交时间线">↻ 刷新</button>
            </div>
            <div class="subview-scroll">
              <div id="historyCompareBox" class="hist-compare-box">
                <div style="font-weight:600;font-size:11.5px;">Track Changes 修订对比（代码 Diff / 审阅 Diff PDF）</div>
                <div class="hist-compare-row">
                  <select id="histRevASelect" title="旧版本 (Base)"></select>
                  <span class="muted">→</span>
                  <select id="histRevBSelect" title="新版本 (Target)"></select>
                </div>
                <div class="hist-compare-row">
                  <button id="histCompareBtn" type="button" style="height:24px;padding:0 9px;">🔍 代码红绿 Diff</button>
                  <button id="histDiffPdfBtn" type="button" class="tex-compile-btn" style="height:24px;padding:0 9px;">📑 生成审阅 Diff PDF</button>
                  <button id="histMultiAuthorDiffBtn" type="button" style="height:24px;padding:0 9px;border-color:rgba(167,139,250,0.55);color:#c4b5fd;" title="按不同协作者 / Git 作者分配不同颜色并附带颜色图例生成修订对比 PDF">🎨 多人分色 PDF</button>
                </div>
                <div id="histDiffSummary" class="muted" style="font-size:10.5px;"></div>
                <div id="histCompareFiles" style="display:flex;flex-direction:column;gap:3px;"></div>
                <pre id="histDiffBox" class="hist-diff-box"></pre>
              </div>
              <div id="histTimelineList" style="display:flex;flex-direction:column;gap:7px;"></div>
            </div>
          </div>
        </section>
      </div>
    </div>
  </div>
  <div id="selActionBar" class="sel-action-bar">
    <button id="selEditTexBtn" title="在右侧直接打开 LaTeX 源码并定位到所选语句改写英文">📝 源码改写</button>
    <button id="selCommentBtn" title="针对当前选中文本发表一条审稿批注">💬 批注</button>
    <button id="selAttachBtn" title="打开自定义提问浮层并带入当前选区，直发左侧对话 (Alt+C)">📎 提问对话</button>
    <button id="selReviewBtn" title="打开审校浮层并带入当前选区（Shift+点击直接秒发）(Alt+R)">✨ 审校选区</button>
  </div>
  <div id="reviewModalBackdrop" class="review-modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="reviewModalTitle">
    <div class="review-modal">
      <div class="review-modal-head">
        <div id="reviewModalTitle" class="review-modal-title">✨ 审校 / 对话提问</div>
        <div style="display:flex;align-items:center;gap:8px;">
          <span class="review-modal-kbd">Ctrl+Enter 发送 · Esc 关闭</span>
          <button id="reviewCloseBtn" style="height:22px;padding:0 7px;" title="关闭 (Esc)">✕</button>
        </div>
      </div>
      <div id="reviewTargetsList" class="review-targets"></div>
      <div id="reviewExcerptBox" class="review-excerpt-box"></div>
      <div id="reviewPresetsRow" class="review-presets"></div>
      <textarea id="reviewPromptInput" class="review-prompt-input" placeholder="输入你想问的问题或具体审校要求（例如：检查这一段的数字与表 1 是否一致 / 按 ICML 审稿人视角挑逻辑漏洞 / 压缩 2 行版面）..."></textarea>
      <div class="review-modal-foot">
        <div class="review-venue-row">
          <label class="review-lock-hint">
            <input id="reviewRespectLockChk" type="checkbox" checked />
            <span>已锁段落仅给建议不改源码</span>
          </label>
          <label class="review-lock-hint" title="在审校/提问 Prompt 中附带当前目标期刊/会议与勾选的顶配参考论文基准">
            <input id="reviewIncludeVenueChk" type="checkbox" checked />
            <span>🎯 带入会刊参考标杆</span>
          </label>
          <button id="reviewVenuePill" type="button" class="review-venue-pill" title="点击打开目标会刊与参考论文库">未设会刊</button>
        </div>
        <div class="review-modal-actions">
          <button id="reviewCopyBtn" title="复制完整提问与段落上下文到剪贴板（适合粘贴到 /btw 支线对话）">📋 仅复制</button>
          <button id="reviewCancelBtn">取消</button>
          <button id="reviewSendBtn" class="primary">🚀 发送到左侧对话</button>
        </div>
      </div>
    </div>
  </div>
  <div id="venueRefsModal" class="vr-modal-backdrop" role="dialog" aria-modal="true" aria-labelledby="vrModalTitle">
    <div class="vr-modal">
      <div class="vr-modal-head">
        <div id="vrModalTitle" class="vr-modal-title">
          <span>🎯 目标期刊/会议 &amp; 顶配参考论文库</span>
          <span id="vrQuotaPill" class="vr-quota-pill">0/12 篇</span>
        </div>
        <div style="display:flex;align-items:center;gap:8px;">
          <span class="review-modal-kbd">优先 Best Paper / Spotlight → Oral · Alt+V</span>
          <button id="vrCloseBtn" type="button" style="height:22px;padding:0 7px;" title="关闭 (Esc)">✕</button>
        </div>
      </div>
      <div class="vr-modal-body">
        <div class="vr-form-grid">
          <div class="vr-field">
            <label for="vrVenueInput">目标期刊 / 会议（每篇论文必设）</label>
            <input id="vrVenueInput" type="text" placeholder="例如：ICML 2027 / NeurIPS 2026 / ICLR 2027 / IEEE TPAMI" />
          </div>
          <div class="vr-field">
            <label for="vrVenueTypeSelect">类型与顶配选文优先级</label>
            <select id="vrVenueTypeSelect">
              <option value="conference">顶会（Best Paper / Spotlight → Oral）</option>
              <option value="journal">期刊（Best / Featured → 高引标杆）</option>
            </select>
          </div>
          <div class="vr-field">
            <label for="vrMinPapersInput">至少下载参考数</label>
            <input id="vrMinPapersInput" type="number" min="1" max="50" value="12" />
          </div>
        </div>
        <div class="vr-field">
          <label for="vrKeywordsInput">相关领域检索关键词（逗号分隔，用于检索同会刊同领域顶配工作）</label>
          <input id="vrKeywordsInput" type="text" placeholder="例如：KV cache, latent reasoning, LLM communication, activation steering, cache compression" />
        </div>
        <div class="vr-actions-bar">
          <button id="vrSaveBtn" type="button">💾 保存配置</button>
          <button id="vrSearchBtn" type="button" class="primary">🔎 检索顶配标杆 (Best/Spotlight → Oral)</button>
          <button id="vrAgentCurateBtn" type="button" title="发指令到左侧对话，让 Agent 自动检索补齐 ≥12 篇顶配论文并提炼会刊风格基准报告">✨ 让 Agent 深度补齐并提炼基准</button>
          <button id="vrRefreshBtn" type="button" title="重新扫描 ref_papers/ 与本地参考目录">↻ 刷新本地库</button>
        </div>
        <div id="vrStatusLine" class="vr-status-line"></div>

        <div id="vrSearchSection" class="vr-section-box" style="display:none;">
          <div class="vr-section-head">
            <span id="vrSearchSummary">检索候选（按 Best Paper / Spotlight → Oral 排序）</span>
            <div style="display:flex;gap:6px;align-items:center;">
              <button id="vrSelectTopBtn" type="button" style="height:22px;font-size:11px;padding:0 8px;">全选前 12 篇</button>
              <button id="vrDownloadSelectedBtn" type="button" class="primary" style="height:22px;font-size:11px;padding:0 10px;">⬇ 下载选中 PDF 到 ref_papers/</button>
            </div>
          </div>
          <div id="vrSearchList" class="vr-list"></div>
        </div>

        <div class="vr-section-box">
          <div class="vr-section-head">
            <span id="vrLibraryTitle">📚 当前项目参考论文库（勾选的条目将自动注入审校 Prompt）</span>
            <div style="display:flex;gap:6px;align-items:center;">
              <button id="vrImportLocalBtn" type="button" style="display:none;height:22px;font-size:11px;padding:0 8px;">➕ 导入未登记本地 PDF</button>
              <span id="vrRefDirHint" class="muted" style="font-size:10.5px;"></span>
            </div>
          </div>
          <div id="vrLibraryList" class="vr-list"></div>
          <div id="vrLocalDossiersRow" class="muted" style="font-size:11px;display:none;"></div>
        </div>

        <div class="vr-field">
          <label for="vrStyleSummaryInput">目标会刊写作与审稿风格基准摘要（自动读取 VENUE_STYLE_BENCHMARK.md，审校时随 Prompt 注入）</label>
          <textarea id="vrStyleSummaryInput" rows="4" placeholder="提炼该期刊/会议 Best Paper / Spotlight / Oral 的结构范式、实验标准、图表风格与审稿人高频关注点..."></textarea>
        </div>
      </div>
    </div>
  </div>
  <div id="hoverPill" class="hover-pill"></div>
  <div id="toast" class="toast"></div>

__MCP_BRIDGE_BLOCK__  <script__SCRIPT_NONCE_ATTR__>
    const VIEWER_MODE = __VIEWER_MODE__;
    const VIEWER_TOKEN = __VIEWER_SESSION_TOKEN__;
    const VIEWER_UI_VERSION = __VIEWER_UI_VERSION__;
    const VIEWER_UI_HASH = __VIEWER_UI_HASH__;
    const IS_MCP_APP = (VIEWER_MODE === 'mcp-app') || (window.__CHENGMEN_MODE__ === 'mcp-app');
    const MCP_BRIDGE = IS_MCP_APP ? (window.__CHENGMEN_MCP_BRIDGE__ || null) : null;
    if (IS_MCP_APP && document.body) {
      document.body.classList.add('is-mcp-app');
    }

    function safeStorageGet(key, fallback = null) {
      try {
        const v = window.localStorage.getItem(key);
        return v === null ? fallback : v;
      } catch (_) {
        return fallback;
      }
    }
    function safeStorageSet(key, val) {
      try {
        window.localStorage.setItem(key, String(val));
      } catch (_) {}
    }

    let currentFile = '';
    try {
      currentFile = new URLSearchParams(location.search).get('file') || '';
    } catch (_) {
      currentFile = '';
    }
    let currentPdfPath = '';
    let currentPaperDir = '';
    let currentZhPath = '';
    let currentTexPath = '';
    let currentTexUri = '';
    let recentPapers = [];
    let mcpCapabilities = { serverTools: false, message: false, updateModelContext: false, openLinks: false };
    let auxPaneUnsupported = false;
    let lastSelectionPayload = null;
    let saveStateTimer = null;
    const activeBlobUrls = new Set();
    const mcpLoadedTextPages = new Map(); // page_idx -> { w, h, runs }
    let mcpPageObserver = null;
    let currentMeta = null;
    let currentZh = null;
    let currentPage = 1;
    let selectedZhId = null;
    let flashingItemId = null;
    let flashTimer = null;
    let activeSent = null;     // { itemId, zhIndices: [], enIndices: [] }
    let hoverSent = null;      // { itemId, zhIndices: [], enIndices: [] }
    let hoveredItemId = null;
    let hoveredPage = null;
    let isMouseDownInZh = false;
    let justDraggedZhSelection = false;
    let zoomMode = 'fit';
    let zoomScale = 1.0;
    let lastValidViewerWidth = 0;
    let lastAppliedPageWidth = 0;
    let lastKnownViewportAnchor = null;
    let pendingViewportRestore = null; // { anchor, epoch, lockSeq, preserveScroll }
    let hasHydratedUiState = false;

    let regionsByPage = {};
    let regionsById = {};
    let itemById = {};
    let enSentRectsByPage = {}; // page -> [{ itemId, enIdx, zhIndices, rect }]
    let pdfLinksByPage = {};    // page -> [{ r:[x0,y0,x1,y1], t:'goto'|'uri', p?, x?, y?, d?, u? }]
    let hoveredPdfLink = null;  // { page, link }
    let jumpHistory = [];       // [{ scrollRatioY, scrollRatioX, page, zhScroll, selectedZhId, activeSent }]

    let zhVisible = safeStorageGet('paper_zh_visible') !== '0';
    let splitDir = safeStorageGet('paper_split_dir') || (window.innerWidth < 760 ? 'col' : 'row');
    let zhFilterMode = safeStorageGet('paper_zh_filter') || 'all';
    let autoFollow = safeStorageGet('paper_zh_follow') !== '0';
    let showPdfLockMarks = safeStorageGet('paper_pdf_lock_marks') === '1';
    const authorEditsState = {
      enabled: safeStorageGet('paper_author_colors') !== '0',
      pinned: false,
      source: 'collab',
      updatedAt: '',
      authors: [],
      files: {},
      jumpCursors: {},
      loading: false,
    };
    let suppressNextAutoFollow = false;
    let suppressAutoFollowTimer = null;
    let lastRenderedFilterPage = null;
    let fileSwitchEpoch = 0;
    let viewerScrollLockSeq = 0;
    let openPayloadSeq = 0;
    let metaInFlight = false;
    let zhInFlight = false;
    let metaAbortCtrl = null;
    let zhAbortCtrl = null;
    let textAbortCtrl = null;
    let pollTimer = null;
    let lockedSet = new Set();
    let lockMode = 'deny';

    function revokeAllBlobUrls() {
      activeBlobUrls.forEach(u => {
        try { URL.revokeObjectURL(u); } catch (_) {}
      });
      activeBlobUrls.clear();
      if (mcpPageObserver) {
        try { mcpPageObserver.disconnect(); } catch (_) {}
        mcpPageObserver = null;
      }
      mcpLoadedTextPages.clear();
    }
    window.addEventListener('beforeunload', revokeAllBlobUrls);

    function scheduleSaveUiState() {
      if (!IS_MCP_APP || !MCP_BRIDGE) return;
      if (saveStateTimer) clearTimeout(saveStateTimer);
      saveStateTimer = setTimeout(() => {
        saveStateTimer = null;
        MCP_BRIDGE.callTool('app_save_state', {
          ui_state: {
            zhVisible,
            rightPaneMode,
            texWrap,
            texSyntaxOn,
            texTreeVisible,
            texEngine,
            splitDir,
            zhFilterMode,
            autoFollow,
            showPdfLockMarks,
            zoomMode,
            zoomScale,
          },
        }, 1).catch(() => {});
      }, 300);
    }

    function hydrateUiState(uiState) {
      if (!uiState || typeof uiState !== 'object') return;
      hasHydratedUiState = true;
      if (typeof uiState.zhVisible === 'boolean') zhVisible = uiState.zhVisible;
      if (uiState.rightPaneMode === 'zh' || uiState.rightPaneMode === 'tex' || uiState.rightPaneMode === 'both') rightPaneMode = uiState.rightPaneMode;
      if (typeof uiState.texWrap === 'boolean') texWrap = uiState.texWrap;
      if (typeof uiState.texSyntaxOn === 'boolean') texSyntaxOn = uiState.texSyntaxOn;
      if (typeof uiState.texTreeVisible === 'boolean') texTreeVisible = uiState.texTreeVisible;
      if (['auto', 'pdflatex', 'xelatex', 'lualatex'].includes(uiState.texEngine)) texEngine = uiState.texEngine;
      if (uiState.splitDir === 'row' || uiState.splitDir === 'col') splitDir = uiState.splitDir;
      if (['all', 'page', 'locked', 'todo'].includes(uiState.zhFilterMode)) zhFilterMode = uiState.zhFilterMode;
      if (typeof uiState.autoFollow === 'boolean') autoFollow = uiState.autoFollow;
      if (typeof uiState.showPdfLockMarks === 'boolean') showPdfLockMarks = uiState.showPdfLockMarks;
      if (uiState.zoomMode === 'fit' || uiState.zoomMode === 'manual') zoomMode = uiState.zoomMode;
      if (typeof uiState.zoomScale === 'number' && uiState.zoomScale >= 0.45 && uiState.zoomScale <= 5.0) {
        zoomScale = uiState.zoomScale;
      }
      applyLayoutState(false);
      applyZoom({ preserveScroll: true, skipIfHidden: true });
    }

    function suppressAutoFollowBriefly(ms = 750) {
      suppressNextAutoFollow = true;
      if (suppressAutoFollowTimer) clearTimeout(suppressAutoFollowTimer);
      suppressAutoFollowTimer = setTimeout(() => {
        suppressNextAutoFollow = false;
        suppressAutoFollowTimer = null;
      }, ms);
    }

    function itemMatchesPage(item, pageNum) {
      if (!item) return false;
      if (Number(item.page) === pageNum) return true;
      const regs = regionsById[item.id];
      if (Array.isArray(regs) && regs.some(r => Number(r.page) === pageNum)) return true;
      return false;
    }

    const fileSelect = document.getElementById('fileSelect');
    const openPaperPickerBtn = document.getElementById('openPaperPickerBtn');
    const projectSearchInput = document.getElementById('projectSearchInput');
    const autoSwitchWorkspaceChk = document.getElementById('autoSwitchWorkspaceChk');
    const projectShowAllPdfsChk = document.getElementById('projectShowAllPdfsChk');
    const projectRefreshBtn = document.getElementById('projectRefreshBtn');
    const projectSidebarList = document.getElementById('projectSidebarList');
    const projectPapersList = document.getElementById('projectPapersList');
    const projectRootsChips = document.getElementById('projectRootsChips');
    const projectAddRootInput = document.getElementById('projectAddRootInput');
    const projectAddRootBtn = document.getElementById('projectAddRootBtn');
    const manualPathDetails = document.getElementById('manualPathDetails');
    const openTexBtn = document.getElementById('openTexBtn');
    const emptyGuide = document.getElementById('emptyGuide');
    const emptyGuideSub = document.getElementById('emptyGuideSub');
    const guidePdfInput = document.getElementById('guidePdfInput');
    const guideZhInput = document.getElementById('guideZhInput');
    const guideOpenBtn = document.getElementById('guideOpenBtn');
    const guideCloseBtn = document.getElementById('guideCloseBtn');
    const recentSection = document.getElementById('recentSection');
    const recentList = document.getElementById('recentList');
    const selActionBar = document.getElementById('selActionBar');
    const selEditTexBtn = document.getElementById('selEditTexBtn');
    const selAttachBtn = document.getElementById('selAttachBtn');
    const selReviewBtn = document.getElementById('selReviewBtn');
    const viewer = document.getElementById('viewer');
    const viewerInner = document.getElementById('viewerInner');
    const pageInput = document.getElementById('pageInput');
    const pageCountEl = document.getElementById('pageCount');
    const backJumpBtn = document.getElementById('backJumpBtn');
    const zoomLabel = document.getElementById('zoomLabel');
    const fitBtn = document.getElementById('fitBtn');
    const updatedAt = document.getElementById('updatedAt');
    const liveDot = document.getElementById('liveDot');
    const searchInput = document.getElementById('searchInput');
    const searchDrawer = document.getElementById('searchDrawer');
    const toast = document.getElementById('toast');
    const hoverPill = document.getElementById('hoverPill');

    const splitContainer = document.getElementById('splitContainer');
    const splitter = document.getElementById('splitter');
    const zhPane = document.getElementById('zhPane');
    const zhToggleBtn = document.getElementById('zhToggleBtn');
    const texToggleBtn = document.getElementById('texToggleBtn');
    const triColBtn = document.getElementById('triColBtn');
    const toolbarMoreBtn = document.getElementById('toolbarMoreBtn');
    const toolbarMorePopover = document.getElementById('toolbarMorePopover');
    function closeToolbarMorePopover() {
      if (toolbarMorePopover) toolbarMorePopover.classList.remove('open');
      if (toolbarMoreBtn) toolbarMoreBtn.classList.remove('active');
    }
    const paneTabZhBtn = document.getElementById('paneTabZhBtn');
    const paneTabTexBtn = document.getElementById('paneTabTexBtn');
    const paneTabBothBtn = document.getElementById('paneTabBothBtn');
    const texPaneHost = document.getElementById('texPaneHost');
    const texPaneHeader = document.getElementById('texPaneHeader');
    const texTriDirtyPill = document.getElementById('texTriDirtyPill');
    const texTriUpdatedAt = document.getElementById('texTriUpdatedAt');
    const exitTriColBtn = document.getElementById('exitTriColBtn');
    const splitterTex = document.getElementById('splitterTex');
    const zhPaneHeader = document.getElementById('zhPaneHeader');
    const texDirtyPill = document.getElementById('texDirtyPill');
    const zhControlsRow = document.getElementById('zhControlsRow');
    const texControlsRow = document.getElementById('texControlsRow');
    const texTreeToggleBtn = document.getElementById('texTreeToggleBtn');
    const texFileSelect = document.getElementById('texFileSelect');
    const texJumpSelect = document.getElementById('texJumpSelect');
    const texEngineSelect = document.getElementById('texEngineSelect');
    const texWrapBtn = document.getElementById('texWrapBtn');
    const texSyntaxBtn = document.getElementById('texSyntaxBtn');
    const texFindBtn = document.getElementById('texFindBtn');
    const texSearchInput = document.getElementById('texSearchInput');
    const texReloadDiskBtn = document.getElementById('texReloadDiskBtn');
    const texSaveBtn = document.getElementById('texSaveBtn');
    const texCompileBtn = document.getElementById('texCompileBtn');
    const zhTipBar = document.getElementById('zhTipBar');
    const texViewWrap = document.getElementById('texViewWrap');
    const texFileTree = document.getElementById('texFileTree');
    const texTreeList = document.getElementById('texTreeList');
    const texNewFileBtn = document.getElementById('texNewFileBtn');
    const texUploadAssetBtn = document.getElementById('texUploadAssetBtn');
    const texUploadInput = document.getElementById('texUploadInput');
    const texTreeRefreshBtn = document.getElementById('texTreeRefreshBtn');
    const texTreePromptRow = document.getElementById('texTreePromptRow');
    const texTreePromptInput = document.getElementById('texTreePromptInput');
    const texTreePromptOk = document.getElementById('texTreePromptOk');
    const texTreePromptCancel = document.getElementById('texTreePromptCancel');
    const texSpanInfo = document.getElementById('texSpanInfo');
    const texDiagToggleBtn = document.getElementById('texDiagToggleBtn');
    const texAttachBtn = document.getElementById('texAttachBtn');
    const texReviewBtn = document.getElementById('texReviewBtn');
    const texJumpPdfBtn = document.getElementById('texJumpPdfBtn');
    const texFindBar = document.getElementById('texFindBar');
    const texFindInput = document.getElementById('texFindInput');
    const texFindCount = document.getElementById('texFindCount');
    const texFindPrevBtn = document.getElementById('texFindPrevBtn');
    const texFindNextBtn = document.getElementById('texFindNextBtn');
    const texFindCaseBtn = document.getElementById('texFindCaseBtn');
    const texReplaceInput = document.getElementById('texReplaceInput');
    const texReplaceOneBtn = document.getElementById('texReplaceOneBtn');
    const texReplaceAllBtn = document.getElementById('texReplaceAllBtn');
    const texFindCloseBtn = document.getElementById('texFindCloseBtn');
    const texAssetPreview = document.getElementById('texAssetPreview');
    const texAssetTitle = document.getElementById('texAssetTitle');
    const texAssetImg = document.getElementById('texAssetImg');
    const texAssetMeta = document.getElementById('texAssetMeta');
    const texAssetCode = document.getElementById('texAssetCode');
    const texAssetCopyBtn = document.getElementById('texAssetCopyBtn');
    const texAssetInsertBtn = document.getElementById('texAssetInsertBtn');
    const texAssetCloseBtn = document.getElementById('texAssetCloseBtn');
    const texDiagBar = document.getElementById('texDiagBar');
    const texGutter = document.getElementById('texGutter');
    const texEditorStage = document.getElementById('texEditorStage');
    const texHighlight = document.getElementById('texHighlight');
    const texTextarea = document.getElementById('texTextarea');
    const texAcPopup = document.getElementById('texAcPopup');
    const texMirror = document.getElementById('texMirror');
    const gitMenuBtn = document.getElementById('gitMenuBtn');
    const gitPopover = document.getElementById('gitPopover');
    const gitBranchBadge = document.getElementById('gitBranchBadge');
    const gitAbPill = document.getElementById('gitAbPill');
    const gitRefreshBtn = document.getElementById('gitRefreshBtn');
    const gitStatusNote = document.getElementById('gitStatusNote');
    const gitChangesList = document.getElementById('gitChangesList');
    const gitPullBtn = document.getElementById('gitPullBtn');
    const gitDiffBtn = document.getElementById('gitDiffBtn');
    const gitDiffBox = document.getElementById('gitDiffBox');
    const gitCommitMsg = document.getElementById('gitCommitMsg');
    const gitPushBtn = document.getElementById('gitPushBtn');
    const gitCommitsList = document.getElementById('gitCommitsList');
    const splitDirBtn = document.getElementById('splitDirBtn');
    const pdfLockMarkBtn = document.getElementById('pdfLockMarkBtn');
    const authorColorBtn = document.getElementById('authorColorBtn');
    const authorLegendBar = document.getElementById('authorLegendBar');
    const authorLegendTitle = document.getElementById('authorLegendTitle');
    const authorLegendChips = document.getElementById('authorLegendChips');
    const authorModeCollabBtn = document.getElementById('authorModeCollabBtn');
    const authorModeGitBtn = document.getElementById('authorModeGitBtn');
    const authorDiffPdfBtn = document.getElementById('authorDiffPdfBtn');
    const authorClearBtn = document.getElementById('authorClearBtn');
    const authorLegendHideBtn = document.getElementById('authorLegendHideBtn');
    const zhList = document.getElementById('zhList');
    const zhCountPill = document.getElementById('zhCountPill');
    const zhUpdatedAt = document.getElementById('zhUpdatedAt');
    const filterAllBtn = document.getElementById('filterAllBtn');
    const filterPageBtn = document.getElementById('filterPageBtn');
    const filterLockedBtn = document.getElementById('filterLockedBtn');
    const filterTodoBtn = document.getElementById('filterTodoBtn');
    const autoSyncBtn = document.getElementById('autoSyncBtn');
    const zhFilterInput = document.getElementById('zhFilterInput');
    const lockMenuBtn = document.getElementById('lockMenuBtn');
    const lockPopover = document.getElementById('lockPopover');
    const lockModeStatus = document.getElementById('lockModeStatus');
    const lockModeDenyBtn = document.getElementById('lockModeDenyBtn');
    const lockModeAskBtn = document.getElementById('lockModeAskBtn');
    const lockSecList = document.getElementById('lockSecList');
    const diffPdfBanner = document.getElementById('diffPdfBanner');
    const diffPdfBannerText = document.getElementById('diffPdfBannerText');
    const exitDiffPdfBtn = document.getElementById('exitDiffPdfBtn');
    const publishSharedPdfBtn = document.getElementById('publishSharedPdfBtn');
    const cleanCacheRecompileBtn = document.getElementById('cleanCacheRecompileBtn');
    const paneTabCommentsBtn = document.getElementById('paneTabCommentsBtn');
    const commentsCountPill = document.getElementById('commentsCountPill');
    const paneTabHistoryBtn = document.getElementById('paneTabHistoryBtn');
    const commentsViewWrap = document.getElementById('commentsViewWrap');
    const commentsFilterOpenBtn = document.getElementById('commentsFilterOpenBtn');
    const commentsFilterAllBtn = document.getElementById('commentsFilterAllBtn');
    const commentsExportMdBtn = document.getElementById('commentsExportMdBtn');
    const commentsRefreshBtn = document.getElementById('commentsRefreshBtn');
    const commentAuthorInput = document.getElementById('commentAuthorInput');
    const commentTargetLabel = document.getElementById('commentTargetLabel');
    const commentBindActiveBtn = document.getElementById('commentBindActiveBtn');
    const commentClearTargetBtn = document.getElementById('commentClearTargetBtn');
    const commentTargetQuote = document.getElementById('commentTargetQuote');
    const commentNewText = document.getElementById('commentNewText');
    const commentCreateBtn = document.getElementById('commentCreateBtn');
    const commentsList = document.getElementById('commentsList');
    const historyViewWrap = document.getElementById('historyViewWrap');
    const histBranchLabel = document.getElementById('histBranchLabel');
    const histRefreshBtn = document.getElementById('histRefreshBtn');
    const histRevASelect = document.getElementById('histRevASelect');
    const histRevBSelect = document.getElementById('histRevBSelect');
    const histCompareBtn = document.getElementById('histCompareBtn');
    const histDiffPdfBtn = document.getElementById('histDiffPdfBtn');
    const histMultiAuthorDiffBtn = document.getElementById('histMultiAuthorDiffBtn');
    const histDiffSummary = document.getElementById('histDiffSummary');
    const histCompareFiles = document.getElementById('histCompareFiles');
    const histDiffBox = document.getElementById('histDiffBox');
    const histTimelineList = document.getElementById('histTimelineList');
    const selCommentBtn = document.getElementById('selCommentBtn');

    const savedRightMode = safeStorageGet('paper_right_mode');
    let rightPaneMode = ['tex', 'both', 'comments', 'history'].includes(savedRightMode) ? savedRightMode : 'zh';
    let lastTwoColMode = rightPaneMode === 'tex' ? 'tex' : 'zh';
    let triWidths = [34, 28, 38];
    try {
      const savedTri = JSON.parse(safeStorageGet('paper_tri_widths') || 'null');
      if (Array.isArray(savedTri) && savedTri.length === 3 && savedTri.every(v => Number.isFinite(v) && v >= 15)) {
        const sumTri = savedTri[0] + savedTri[1] + savedTri[2];
        if (Math.abs(sumTri - 100) < 2) triWidths = savedTri;
      }
    } catch (_) {}
    function isTexPaneVisible() {
      return zhVisible && (rightPaneMode === 'tex' || rightPaneMode === 'both');
    }
    function isZhPaneVisible() {
      return zhVisible && (rightPaneMode === 'zh' || rightPaneMode === 'both');
    }
    let texWrap = safeStorageGet('paper_tex_wrap') !== '0';
    let texSyntaxOn = safeStorageGet('paper_tex_syntax') !== '0';
    let texTreeVisible = safeStorageGet('paper_tex_tree') !== '0';
    let texEngine = safeStorageGet('paper_tex_engine') || 'auto';
    let currentTex = null;
    let projectFilesData = null;
    let projectSymbols = { citations: [], labels: [], macros: [], figures: [] };
    let texTreePromptState = null; // { mode: 'create'|'rename', oldRel: '' }
    let currentAssetSnippet = '';
    let texInFlight = false;
    let texDirty = false;
    let texSaving = false;
    let texCompiling = false;
    let texConflictPending = false;
    let activeTexItemId = null;
    let activeTexRange = null;
    let activeTexCursorLine = 1;
    let texGutterTimer = null;
    let texHighlightTimer = null;
    let lastTexSearchQuery = '';
    let lastTexSearchPos = -1;
    let texFindCaseSensitive = false;
    let texFindMatches = [];
    let texFindCurIdx = -1;
    let texAcState = null; // { items, activeIdx, startOffset, endOffset, kind }
    let lastCompileDiag = { diagnostics: [], logTail: '', tab: 'all', open: false };
    let currentTexErrorLines = new Set();
    let gitStateData = null;
    let gitBusy = false;
    let synctexFlashTimer = null;
    let inlineCardEdit = null; // In-card inline LaTeX editor state inside Chinese companion panel
    let commentsData = null;
    let commentsFilterMode = 'open'; // 'open' | 'all'
    let commentDraftTarget = null; // { item_id, tex_rel, line_start, line_end, quote, autoBound }
    let commentDraftExplicitGeneral = false;
    let historyData = null;
    let historyExpandedRev = null;
    let historyRestoreConfirmKey = '';
    let diffPdfState = null; // { active, rev_a, rev_b, pages, page_count, added_words, deleted_words, diff_engine, mtime, prevPage }
    if (commentAuthorInput) {
      commentAuthorInput.value = safeStorageGet('paper_comment_author') || 'Author';
    }

    let toastTimer = null;
    function showToast(msg) {
      toast.textContent = msg;
      toast.classList.add('show');
      if (toastTimer) clearTimeout(toastTimer);
      toastTimer = setTimeout(() => toast.classList.remove('show'), 1900);
    }

    function _execCommandCopySync(text) {
      let ta = null;
      try {
        ta = document.createElement('textarea');
        ta.value = String(text ?? '');
        ta.setAttribute('readonly', '');
        ta.style.cssText = 'position:fixed;left:-9999px;top:0;opacity:0;pointer-events:none;';
        document.body.appendChild(ta);
        ta.focus({ preventScroll: true });
        ta.select();
        ta.setSelectionRange(0, ta.value.length);
        return Boolean(document.execCommand('copy'));
      } catch (_) {
        return false;
      } finally {
        if (ta && ta.parentNode) ta.parentNode.removeChild(ta);
      }
    }

    async function copyTextToClipboard(text) {
      const str = String(text ?? '');
      // 1. Inside local Antigravity Sidecar iframe, browser clipboard APIs are often blocked
      //    by iframe Permissions Policy, so write via the local-only app_copy_clipboard RPC first.
      if (IS_MCP_APP && !_IS_REMOTE_GUEST_PAGE && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        try {
          const res = await MCP_BRIDGE.callTool('app_copy_clipboard', { text: str });
          if (res && res.ok) return true;
        } catch (_) {}
      }
      // 2. Standard Async Clipboard API (top-level localhost / HTTPS browser)
      if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
        try {
          await navigator.clipboard.writeText(str);
          return true;
        } catch (_) {}
      }
      // 3. Synchronous DOM textarea + execCommand fallback
      if (_execCommandCopySync(str)) return true;
      // 4. Standalone HTTP backend OS clipboard fallback
      if (!IS_MCP_APP) {
        try {
          const r = await fetch('/api/clipboard', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN || '',
            },
            body: JSON.stringify({ text: str }),
          });
          if (r.ok) {
            const j = await r.json();
            if (j && j.ok) return true;
          }
        } catch (_) {}
      }
      return false;
    }

    function updateOpenTexButton() {
      if (!openTexBtn) return;
      const show = IS_MCP_APP && !auxPaneUnsupported && Boolean(currentTexUri);
      openTexBtn.classList.toggle('mcp-cap-hidden', !show);
      if (currentTexPath) {
        openTexBtn.title = `在侧栏打开源码：${currentTexPath}`;
      }
    }

    function applyCapabilityVisibility() {
      if (!IS_MCP_APP) return;
      if (MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
      }
      const canCtx = Boolean(IS_MCP_APP && mcpCapabilities.updateModelContext);
      const canMsg = Boolean(IS_MCP_APP && mcpCapabilities.message);
      document.querySelectorAll('.mcp-ctx-btn').forEach(btn => btn.classList.toggle('mcp-cap-hidden', !canCtx));
      document.querySelectorAll('.mcp-msg-btn').forEach(btn => btn.classList.toggle('mcp-cap-hidden', !canMsg));
      if (selAttachBtn) selAttachBtn.classList.toggle('mcp-cap-hidden', !canCtx);
      if (selReviewBtn) selReviewBtn.classList.toggle('mcp-cap-hidden', !canMsg);
      if (texAttachBtn) texAttachBtn.classList.toggle('mcp-cap-hidden', !canCtx);
      if (texReviewBtn) texReviewBtn.classList.toggle('mcp-cap-hidden', !canMsg);
      updateOpenTexButton();
    }

    function hideSelectionActionBar() {
      if (selActionBar) selActionBar.classList.remove('open');
      lastSelectionPayload = null;
    }

    function showSelectionActionBar(range, payload) {
      if (!selActionBar) return;
      const canCtx = Boolean(IS_MCP_APP && mcpCapabilities.updateModelContext);
      const canMsg = Boolean(IS_MCP_APP && mcpCapabilities.message);
      if (selAttachBtn) selAttachBtn.classList.toggle('mcp-cap-hidden', !canCtx);
      if (selReviewBtn) selReviewBtn.classList.toggle('mcp-cap-hidden', !canMsg);
      lastSelectionPayload = payload;
      selActionBar.style.visibility = 'hidden';
      selActionBar.classList.add('open');
      const barW = Math.max(140, selActionBar.offsetWidth || 320);
      const barH = Math.max(30, selActionBar.offsetHeight || 34);
      const rect = range.getBoundingClientRect();
      const vw = window.innerWidth || document.documentElement.clientWidth || 800;
      const vh = window.innerHeight || document.documentElement.clientHeight || 600;
      const tb = document.querySelector('.toolbar');
      const tbBottom = tb ? tb.getBoundingClientRect().bottom : 44;
      const lgBottom = (authorLegendBar && authorLegendBar.classList.contains('open'))
        ? authorLegendBar.getBoundingClientRect().bottom
        : tbBottom;
      const minTop = Math.max(48, Math.ceil(Math.max(tbBottom, lgBottom)) + 4);
      const left = Math.max(8, Math.min(vw - barW - 8, rect.left + rect.width / 2 - barW / 2));
      const top = (rect.top - barH - 6) >= minTop
        ? (rect.top - barH - 6)
        : Math.max(minTop, Math.min(vh - barH - 8, rect.bottom + 8));
      selActionBar.style.left = `${Math.round(left)}px`;
      selActionBar.style.top = `${Math.round(top)}px`;
      selActionBar.style.visibility = '';
    }

    async function jumpToTexSelection(payload) {
      if (!payload) return;
      const itemId = payload.item ? payload.item.id : selectedZhId;
      const snippet = (payload.snippet || '').trim();
      hideSelectionActionBar();
      await setRightPaneMode('tex', itemId || null, true);
      if (!texTextarea || !currentTex || !currentTex.available || !snippet) return;
      const words = (snippet.match(/[A-Za-z0-9]{2,}/g) || []).slice(0, 6);
      if (words.length < 2) return;
      const esc = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const pat = new RegExp(words.map(esc).join('[\\s~\\\\{}a-zA-Z0-9_^$.,:;()\\[\\]\\-]{1,40}'), 'i');
      const fullText = texTextarea.value || '';
      let searchStart = 0;
      let searchSlice = fullText;
      if (activeTexRange) {
        const { charStart, charEnd } = getLineCharOffsets(fullText, activeTexRange[0], activeTexRange[1]);
        searchStart = charStart;
        searchSlice = fullText.slice(charStart, charEnd);
      }
      let m = pat.exec(searchSlice);
      if (!m && searchStart > 0) {
        searchStart = 0;
        m = pat.exec(fullText);
      }
      if (m) {
        const hitStart = searchStart + m.index;
        const hitEnd = hitStart + m[0].length;
        const hitLine = fullText.slice(0, hitStart).split('\n').length;
        jumpToTexLine(hitLine, activeTexRange ? activeTexRange[1] : hitLine, activeTexItemId, false);
        texTextarea.focus({ preventScroll: true });
        texTextarea.setSelectionRange(hitStart, hitEnd);
        syncCursorToTexSpan();
      }
    }

    const batchReviewBar = document.getElementById('batchReviewBar');
    const batchCountPill = document.getElementById('batchCountPill');
    const batchIdsPreview = document.getElementById('batchIdsPreview');
    const batchPickSecBtn = document.getElementById('batchPickSecBtn');
    const batchPickPageBtn = document.getElementById('batchPickPageBtn');
    const batchChatBtn = document.getElementById('batchChatBtn');
    const batchReviewBtn = document.getElementById('batchReviewBtn');
    const batchClearBtn = document.getElementById('batchClearBtn');
    const reviewModalBackdrop = document.getElementById('reviewModalBackdrop');
    const reviewModalTitle = document.getElementById('reviewModalTitle');
    const reviewTargetsList = document.getElementById('reviewTargetsList');
    const reviewExcerptBox = document.getElementById('reviewExcerptBox');
    const reviewPresetsRow = document.getElementById('reviewPresetsRow');
    const reviewPromptInput = document.getElementById('reviewPromptInput');
    const reviewRespectLockChk = document.getElementById('reviewRespectLockChk');
    const reviewIncludeVenueChk = document.getElementById('reviewIncludeVenueChk');
    const reviewVenuePill = document.getElementById('reviewVenuePill');
    const reviewCloseBtn = document.getElementById('reviewCloseBtn');
    const reviewCopyBtn = document.getElementById('reviewCopyBtn');
    const reviewCancelBtn = document.getElementById('reviewCancelBtn');
    const reviewSendBtn = document.getElementById('reviewSendBtn');

    const venueRefsBtn = document.getElementById('venueRefsBtn');
    const venueRefsModal = document.getElementById('venueRefsModal');
    const vrQuotaPill = document.getElementById('vrQuotaPill');
    const vrCloseBtn = document.getElementById('vrCloseBtn');
    const vrVenueInput = document.getElementById('vrVenueInput');
    const vrVenueTypeSelect = document.getElementById('vrVenueTypeSelect');
    const vrMinPapersInput = document.getElementById('vrMinPapersInput');
    const vrKeywordsInput = document.getElementById('vrKeywordsInput');
    const vrSaveBtn = document.getElementById('vrSaveBtn');
    const vrSearchBtn = document.getElementById('vrSearchBtn');
    const vrAgentCurateBtn = document.getElementById('vrAgentCurateBtn');
    const vrRefreshBtn = document.getElementById('vrRefreshBtn');
    const vrStatusLine = document.getElementById('vrStatusLine');
    const vrSearchSection = document.getElementById('vrSearchSection');
    const vrSearchSummary = document.getElementById('vrSearchSummary');
    const vrSelectTopBtn = document.getElementById('vrSelectTopBtn');
    const vrDownloadSelectedBtn = document.getElementById('vrDownloadSelectedBtn');
    const vrSearchList = document.getElementById('vrSearchList');
    const vrLibraryTitle = document.getElementById('vrLibraryTitle');
    const vrImportLocalBtn = document.getElementById('vrImportLocalBtn');
    const vrRefDirHint = document.getElementById('vrRefDirHint');
    const vrLibraryList = document.getElementById('vrLibraryList');
    const vrLocalDossiersRow = document.getElementById('vrLocalDossiersRow');
    const vrStyleSummaryInput = document.getElementById('vrStyleSummaryInput');

    let venueRefsData = null;
    let vrSearchResults = [];
    let vrSearchSelectedIds = new Set();
    let vrBusy = false;

    const pickedIds = new Set();
    let lastPickedId = null;
    let lastFilteredIds = [];
    let reviewDraftItems = [];
    let reviewDraftExcerpt = '';
    let reviewActivePreset = '';

    const REVIEW_PRESETS = [
      {
        key: 'reviewer',
        label: '🔍 审稿人挑刺',
        text: '请从顶会审稿人视角审校以下内容，指出论证漏洞、过度宣称（overclaiming）或证据缺口，并给出具体修改建议。',
      },
      {
        key: 'numbers',
        label: '🔢 核对数字/引用',
        text: '请核对以下内容中的所有实验数字、百分比、表格/图表与章节交叉引用是否与正文及实验汇总严格一致，标记任何偏差。',
      },
      {
        key: 'polish',
        label: '✍️ 学术英文润色',
        text: '请对以下英文表述进行顶会学术润色：提升精炼度与流畅度、消除重复和中式表达，同时保持核心科学含义和 LaTeX 宏不变。',
      },
      {
        key: 'compress',
        label: '✂️ 压缩篇幅',
        text: '请在不丢失任何关键定量结果与技术细节的前提下，将以下内容压缩精简约 15%–25% 以节省版面。',
      },
      {
        key: 'coherence',
        label: '🔗 跨段逻辑衔接',
        text: '请联合审校以下多个段落的整体叙事结构、跨段逻辑递进、术语符号统一性与前后呼应，指出冗余或断层并给出重构建议。',
      },
      {
        key: 'bilingual',
        label: '🌐 中英对照校准',
        text: '请核对以下段落的英文源码与中文伴随翻译是否逐句准确对应，检查是否有漏译、误译或过时数字。',
      },
    ];

    function getOrderedPickedItems() {
      if (!currentZh || !Array.isArray(currentZh.items)) return [];
      return currentZh.items.filter(it => pickedIds.has(it.id));
    }

    function updateBatchReviewUi() {
      const ordered = getOrderedPickedItems();
      const validIds = new Set(ordered.map(it => it.id));
      for (const pid of Array.from(pickedIds)) {
        if (!validIds.has(pid)) pickedIds.delete(pid);
      }
      if (batchReviewBar) {
        batchReviewBar.classList.toggle('open', ordered.length > 0 && isZhPaneVisible());
      }
      if (batchCountPill) {
        batchCountPill.textContent = `已选 ${ordered.length} 段`;
      }
      if (batchIdsPreview) {
        const previewIds = ordered.slice(0, 4).map(it => it.id).join(', ');
        batchIdsPreview.textContent = ordered.length > 4 ? `${previewIds} 等` : previewIds;
        batchIdsPreview.title = ordered.map(it => it.id).join(', ');
      }
      if (zhList) {
        zhList.querySelectorAll('.zh-card').forEach(card => {
          const cid = card.dataset.id;
          const isP = pickedIds.has(cid);
          card.classList.toggle('is-picked', isP);
          const pb = card.querySelector('.card-pick-btn');
          if (pb) {
            pb.classList.toggle('is-picked', isP);
            pb.textContent = isP ? '✓' : '';
            pb.setAttribute('aria-pressed', isP ? 'true' : 'false');
          }
        });
      }
    }

    function togglePickItem(itemId, shiftKey = false) {
      if (!itemId || !itemById[itemId]) return;
      if (shiftKey && lastPickedId && lastFilteredIds.length) {
        const a = lastFilteredIds.indexOf(lastPickedId);
        const b = lastFilteredIds.indexOf(itemId);
        if (a !== -1 && b !== -1) {
          const lo = Math.min(a, b);
          const hi = Math.max(a, b);
          for (let i = lo; i <= hi; i += 1) {
            pickedIds.add(lastFilteredIds[i]);
          }
          lastPickedId = itemId;
          updateBatchReviewUi();
          showToast(`已连续勾选 ${hi - lo + 1} 个段落（共 ${pickedIds.size} 段）`);
          return;
        }
      }
      if (pickedIds.has(itemId)) {
        pickedIds.delete(itemId);
      } else {
        pickedIds.add(itemId);
        lastPickedId = itemId;
      }
      updateBatchReviewUi();
    }

    function pickCurrentSection() {
      if (!currentZh || !Array.isArray(currentZh.items)) return;
      const anchorItem = (selectedZhId && itemById[selectedZhId])
        || getOrderedPickedItems()[0]
        || currentZh.items.find(it => itemMatchesPage(it, currentPage))
        || currentZh.items[0];
      if (!anchorItem) return;
      const grp = anchorItem.section_group || '其他';
      let added = 0;
      currentZh.items.forEach(it => {
        if ((it.section_group || '其他') === grp) {
          if (!pickedIds.has(it.id)) added += 1;
          pickedIds.add(it.id);
        }
      });
      lastPickedId = anchorItem.id;
      updateBatchReviewUi();
      showToast(`已勾选「${grp}」整节共 ${pickedIds.size} 段（新增 ${added} 段）`);
    }

    function pickCurrentPage() {
      if (!currentZh || !Array.isArray(currentZh.items)) return;
      let added = 0;
      currentZh.items.forEach(it => {
        if (itemMatchesPage(it, currentPage)) {
          if (!pickedIds.has(it.id)) added += 1;
          pickedIds.add(it.id);
        }
      });
      updateBatchReviewUi();
      showToast(`已勾选第 ${currentPage} 页全部段落（共 ${pickedIds.size} 段，新增 ${added} 段）`);
    }

    function clearPickedItems(silent = false) {
      if (pickedIds.size === 0) return;
      pickedIds.clear();
      lastPickedId = null;
      updateBatchReviewUi();
      if (!silent) showToast('已清空多选段落');
    }

    function formatItemContextMarkdown(item, extraSnippet = '') {
      const fInfo = (item && currentTex && currentTex.item_files) ? currentTex.item_files[item.id] : null;
      const subfileTag = fInfo && fInfo.rel ? `${fInfo.rel}:L${fInfo.span[0]}–${fInfo.span[1]}` : (item?.lines || '');
      const lines = [
        `Paper: ${currentFile || '(unknown)'}`,
        currentTexPath ? `TeX: ${currentTexPath}` : '',
        item ? `Paragraph ID: ${item.id} | Page: P${item.page}${subfileTag ? ' | Source: ' + subfileTag : ''}${item.section ? ' | Section: ' + item.section : ''}` : `Page: P${currentPage}`,
        item ? `Lock status: ${lockedSet.has(item.id) ? 'LOCKED (do not edit without unlocking)' : 'unlocked'}` : '',
      ].filter(Boolean);
      if (extraSnippet) {
        lines.push('', 'Selected excerpt:', extraSnippet);
      }
      if (item && item.en_preview) {
        lines.push('', 'English preview:', item.en_preview);
      }
      if (item && item.zh) {
        lines.push('', 'Chinese companion:', item.zh);
      }
      return lines.join('\n');
    }

    function formatMultiItemContextMarkdown(itemsArr, extraSnippet = '') {
      const valid = (itemsArr || []).filter(Boolean);
      if (valid.length <= 1) {
        return formatItemContextMarkdown(valid[0] || null, extraSnippet);
      }
      const lines = [
        `Paper: ${currentFile || '(unknown)'}`,
        currentTexPath ? `TeX: ${currentTexPath}` : '',
        `Selected paragraphs (${valid.length}): ${valid.map(it => it.id).join(', ')}`,
      ].filter(Boolean);
      if (extraSnippet) {
        lines.push('', 'Selected excerpt:', extraSnippet);
      }
      valid.forEach((it, idx) => {
        const fInfo = (currentTex && currentTex.item_files) ? currentTex.item_files[it.id] : null;
        const subfileTag = fInfo && fInfo.rel ? `${fInfo.rel}:L${fInfo.span[0]}–${fInfo.span[1]}` : (it.lines || '');
        const lockTag = lockedSet.has(it.id) ? 'LOCKED (do not edit without unlocking)' : 'unlocked';
        lines.push(
          '',
          `### [${idx + 1}/${valid.length}] ${it.id} | Page: P${it.page}${subfileTag ? ' | Source: ' + subfileTag : ''}${it.section ? ' | Section: ' + it.section : ''}`,
          `Lock status: ${lockTag}`,
        );
        if (it.en_preview) lines.push(`English preview: ${it.en_preview}`);
        if (it.zh) lines.push(`Chinese companion: ${it.zh}`);
      });
      return lines.join('\n');
    }

    function resolveTargetItems(singleItem) {
      const picked = getOrderedPickedItems();
      if (picked.length > 0 && (!singleItem || pickedIds.has(singleItem.id))) {
        return picked;
      }
      return singleItem ? [singleItem] : [];
    }

    function isReviewComposerOpen() {
      return Boolean(reviewModalBackdrop && reviewModalBackdrop.classList.contains('open'));
    }

    function renderReviewComposerTargets() {
      if (!reviewTargetsList) return;
      reviewTargetsList.textContent = '';
      if (!reviewDraftItems.length) {
        const span = document.createElement('span');
        span.className = 'review-target-chip';
        span.textContent = `P${currentPage} 当前选区`;
        reviewTargetsList.appendChild(span);
        return;
      }
      reviewDraftItems.forEach(it => {
        const chip = document.createElement('span');
        const isLocked = lockedSet.has(it.id);
        chip.className = 'review-target-chip' + (isLocked ? ' is-locked' : '');
        const fInfo = (currentTex && currentTex.item_files) ? currentTex.item_files[it.id] : null;
        const subTag = fInfo && fInfo.rel ? `${fInfo.rel}:L${fInfo.span[0]}–${fInfo.span[1]}` : (it.lines || `P${it.page}`);
        const lbl = document.createElement('span');
        lbl.textContent = `${isLocked ? '🔒 ' : ''}${it.id} (${subTag})`;
        chip.appendChild(lbl);
        if (reviewDraftItems.length > 1) {
          const rm = document.createElement('button');
          rm.type = 'button';
          rm.textContent = '×';
          rm.title = `从本次对话中移除 ${it.id}`;
          rm.onclick = () => {
            reviewDraftItems = reviewDraftItems.filter(x => x.id !== it.id);
            renderReviewComposerTargets();
          };
          chip.appendChild(rm);
        }
        reviewTargetsList.appendChild(chip);
      });
    }

    function renderReviewPresets() {
      if (!reviewPresetsRow) return;
      reviewPresetsRow.textContent = '';
      REVIEW_PRESETS.forEach(pr => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'review-preset-btn' + (reviewActivePreset === pr.key ? ' active' : '');
        btn.textContent = pr.label;
        btn.onclick = () => {
          reviewActivePreset = pr.key;
          if (reviewPromptInput) {
            reviewPromptInput.value = pr.text;
            reviewPromptInput.focus();
            const end = reviewPromptInput.value.length;
            reviewPromptInput.setSelectionRange(end, end);
          }
          renderReviewPresets();
        };
        reviewPresetsRow.appendChild(btn);
      });
    }

    function isVenueRefsModalOpen() {
      return Boolean(venueRefsModal && venueRefsModal.classList.contains('open'));
    }

    function vrTierMeta(tier) {
      const t = String(tier || 'Other');
      const low = t.toLowerCase();
      if (low.includes('best') || low.includes('outstanding')) return { cls: 'vr-tier-best', text: '🏆 ' + t };
      if (low.includes('spotlight') || low.includes('featured')) return { cls: 'vr-tier-spotlight', text: '⭐ ' + t };
      if (low.includes('oral')) return { cls: 'vr-tier-oral', text: '🎤 ' + t };
      if (low.includes('high') || low.includes('dossier')) return { cls: 'vr-tier-high', text: '🔥 ' + t };
      return { cls: 'vr-tier-other', text: t };
    }

    async function callVenueRefsApi(kind, payload = {}) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) throw new Error('MCP 桥接未就绪');
        const toolMap = {
          get: 'app_get_venue_refs',
          save: 'app_save_venue_refs',
          search: 'app_search_venue_refs',
          download: 'app_download_venue_ref',
        };
        const toolName = toolMap[kind] || 'app_get_venue_refs';
        return await MCP_BRIDGE.callTool(
          toolName,
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          7,
        );
      }
      if (kind === 'get') {
        const url = `/api/venue_refs${currentFile ? '?file=' + encodeURIComponent(currentFile) : ''}`;
        const res = await fetch(url, { cache: 'no-store' });
        const data = await res.json();
        if (!res.ok) throw new Error(data?.error || ('HTTP ' + res.status));
        return data;
      }
      const epMap = {
        save: '/api/venue_refs',
        search: '/api/venue_refs/search',
        download: '/api/venue_refs/download',
      };
      const res = await fetch(epMap[kind] || '/api/venue_refs', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, ...payload }),
      });
      const data = await res.json();
      if (!res.ok) throw new Error(data?.error || ('HTTP ' + res.status));
      return data;
    }

    function updateVenueRefsToolbarBtn() {
      const d = venueRefsData;
      const tv = (d && d.target_venue) ? d.target_venue.trim() : '';
      const st = (d && d.stats) ? d.stats : {};
      const minReq = Number(st.min_ref_papers || d?.min_ref_papers || 12);
      const localPdfs = Number(st.total_local_pdf_count || 0);
      const selectedCnt = Number(st.selected_count || 0);
      const quotaMet = Boolean(st.quota_met);

      if (venueRefsBtn) {
        venueRefsBtn.classList.remove('vr-ok', 'vr-warn');
        if (tv) {
          const shortTv = tv.length > 14 ? tv.slice(0, 14) + '…' : tv;
          venueRefsBtn.textContent = `🎯 ${shortTv} · ${localPdfs}/${minReq}`;
          venueRefsBtn.classList.add(quotaMet ? 'vr-ok' : 'vr-warn');
          venueRefsBtn.title = `目标会刊：${tv}｜本地参考 PDF：${localPdfs}/${minReq} 篇（已选 ${selectedCnt} 篇注入审校）· Alt+V`;
        } else {
          venueRefsBtn.textContent = `🎯 设会刊 (${localPdfs}/${minReq})`;
          venueRefsBtn.classList.add('vr-warn');
          venueRefsBtn.title = '尚未设置目标期刊/会议！点击设置并检索下载 ≥12 篇顶配参考论文 (Alt+V)';
        }
      }
      if (reviewVenuePill) {
        if (tv) {
          reviewVenuePill.textContent = `${tv} · ${selectedCnt || localPdfs} 篇标杆`;
        } else {
          reviewVenuePill.textContent = '未设会刊（点击设置）';
        }
      }
      if (vrQuotaPill) {
        vrQuotaPill.classList.toggle('ok', quotaMet);
        vrQuotaPill.textContent = tv
          ? `${tv} · ${localPdfs}/${minReq} PDF${quotaMet ? ' ✓达标' : ' · 需补齐'}`
          : `未设会刊 · ${localPdfs}/${minReq} PDF`;
      }
    }

    function buildVenueBenchmarkPromptBlock() {
      if (!venueRefsData) return '';
      const tv = (venueRefsData.target_venue || '').trim();
      const papers = Array.isArray(venueRefsData.papers) ? venueRefsData.papers : [];
      const selected = papers.filter(p => p && p.selected);
      const summary = (venueRefsData.style_summary || venueRefsData.style_guide_excerpt || '').trim();
      if (!tv && !selected.length && !summary) return '';

      const lines = ['### 🎯 目标会刊与顶配参考标杆'];
      if (tv) {
        const vtLabel = venueRefsData.venue_type === 'journal'
          ? '期刊（优先 Best / Featured / 高引标杆）'
          : '顶会（优先 Best Paper / Spotlight，不足再补 Oral）';
        lines.push(`- **目标会刊**: ${tv} · ${vtLabel}`);
      }
      const kws = Array.isArray(venueRefsData.domain_keywords) ? venueRefsData.domain_keywords : [];
      if (kws.length) {
        lines.push(`- **对标领域**: ${kws.join(', ')}`);
      }
      if (venueRefsData.style_guide_exists && venueRefsData.style_guide_path) {
        lines.push(`- **风格基准文档**: \`${venueRefsData.style_guide_path}\``);
      }
      if (summary) {
        lines.push(`- **会刊写作与审稿基准要点**: ${summary.slice(0, 650)}`);
      }
      if (selected.length) {
        lines.push(`- **当前对标的同会刊顶配参考论文（共 ${selected.length} 篇，展示前 ${Math.min(12, selected.length)} 篇）**:`);
        selected.slice(0, 12).forEach(p => {
          const vPart = [p.venue, p.year && !String(p.venue || '').includes(String(p.year)) ? String(p.year) : ''].filter(Boolean).join(' ');
          const locPart = p.local_path ? ` · \`${p.local_path}\`` : '';
          const tkPart = p.takeaway ? ` — ${p.takeaway}` : '';
          lines.push(`  - [${p.tier || 'Ref'}] **${p.title}**${vPart ? ' (' + vPart + ')' : ''}${locPart}${tkPart}`);
        });
      }
      return lines.join('\n');
    }

    async function loadVenueRefs(silent = true) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return null;
      try {
        const res = await callVenueRefsApi('get');
        if (res && res.ok) {
          venueRefsData = res;
          updateVenueRefsToolbarBtn();
          if (isVenueRefsModalOpen()) renderVenueRefsModal(false);
          return res;
        }
      } catch (e) {
        if (!silent) showToast('读取会刊配置失败: ' + (e?.message || e));
      }
      return null;
    }

    function setVrStatus(msg) {
      if (vrStatusLine) vrStatusLine.textContent = msg || '';
    }

    function renderVrSearchResults() {
      if (!vrSearchSection || !vrSearchList) return;
      if (!Array.isArray(vrSearchResults) || !vrSearchResults.length) {
        vrSearchSection.style.display = 'none';
        return;
      }
      vrSearchSection.style.display = 'flex';
      vrSearchList.textContent = '';
      const frag = document.createDocumentFragment();
      vrSearchResults.forEach(p => {
        const row = document.createElement('div');
        row.className = 'vr-paper-row';

        const chk = document.createElement('input');
        chk.type = 'checkbox';
        chk.checked = vrSearchSelectedIds.has(p.id);
        chk.disabled = Boolean(p.already_downloaded);
        chk.onchange = () => {
          if (chk.checked) vrSearchSelectedIds.add(p.id);
          else vrSearchSelectedIds.delete(p.id);
        };
        row.appendChild(chk);

        const main = document.createElement('div');
        main.className = 'vr-paper-main';
        const ttl = document.createElement('div');
        ttl.className = 'vr-paper-title';
        ttl.textContent = p.title || '(无标题)';
        main.appendChild(ttl);

        const meta = document.createElement('div');
        meta.className = 'vr-paper-meta';
        const tm = vrTierMeta(p.tier);
        const tb = document.createElement('span');
        tb.className = 'vr-tier-badge ' + tm.cls;
        tb.textContent = tm.text;
        meta.appendChild(tb);

        const infoParts = [];
        if (p.venue) infoParts.push(p.venue);
        else if (p.year) infoParts.push(String(p.year));
        if (typeof p.citations === 'number') infoParts.push(`引用 ${p.citations}`);
        if (typeof p.relevance_score === 'number') infoParts.push(`相关度 ${p.relevance_score}`);
        if (Array.isArray(p.authors) && p.authors.length) {
          infoParts.push(p.authors.slice(0, 3).join(', ') + (p.authors.length > 3 ? ' et al.' : ''));
        }
        if (p.already_downloaded) infoParts.push('✅ 已在本地库');
        const infoSpan = document.createElement('span');
        infoSpan.textContent = infoParts.join(' · ');
        meta.appendChild(infoSpan);
        main.appendChild(meta);
        row.appendChild(main);

        const btns = document.createElement('div');
        btns.className = 'vr-paper-btns';
        const dlBtn = document.createElement('button');
        dlBtn.type = 'button';
        dlBtn.textContent = p.already_downloaded ? '✅ 已下载' : '⬇ 下载';
        dlBtn.disabled = vrBusy || Boolean(p.already_downloaded);
        dlBtn.onclick = () => downloadSingleRef(p);
        btns.appendChild(dlBtn);
        if (p.url) {
          const linkBtn = document.createElement('button');
          linkBtn.type = 'button';
          linkBtn.textContent = '🔗 主页';
          linkBtn.onclick = () => {
            if (IS_MCP_APP && MCP_BRIDGE && MCP_BRIDGE.openLink) MCP_BRIDGE.openLink(p.url);
            else window.open(p.url, '_blank', 'noopener,noreferrer');
          };
          btns.appendChild(linkBtn);
        }
        row.appendChild(btns);
        frag.appendChild(row);
      });
      vrSearchList.appendChild(frag);
    }

    async function openLocalRefPdf(absPath) {
      if (!absPath) return;
      if (IS_MCP_APP && MCP_BRIDGE) {
        closeVenueRefsModal();
        await selectPaperViaMcp({ pdf_path: absPath });
        showToast('已在阅读器中打开参考论文（点「📂 换论文」可一键切回主论文）');
      } else {
        showToast('本地路径：' + absPath);
      }
    }

    function renderVenueRefsModal(syncInputs = true) {
      const d = venueRefsData || {};
      updateVenueRefsToolbarBtn();
      if (syncInputs) {
        if (vrVenueInput) vrVenueInput.value = d.target_venue || '';
        if (vrVenueTypeSelect) vrVenueTypeSelect.value = d.venue_type === 'journal' ? 'journal' : 'conference';
        if (vrMinPapersInput) vrMinPapersInput.value = String(d.min_ref_papers || 12);
        if (vrKeywordsInput) vrKeywordsInput.value = Array.isArray(d.domain_keywords) ? d.domain_keywords.join(', ') : '';
        if (vrStyleSummaryInput) vrStyleSummaryInput.value = d.style_summary || d.style_guide_excerpt || '';
      }
      if (vrRefDirHint) {
        vrRefDirHint.textContent = d.ref_papers_dir ? `保存目录: ${d.ref_papers_dir}` : '';
      }
      const unreg = Array.isArray(d.unregistered_pdfs) ? d.unregistered_pdfs : [];
      if (vrImportLocalBtn) {
        vrImportLocalBtn.style.display = unreg.length > 0 ? 'inline-flex' : 'none';
        vrImportLocalBtn.textContent = `➕ 导入 ${unreg.length} 篇本地 PDF`;
      }

      if (vrLibraryList) {
        vrLibraryList.textContent = '';
        const papers = Array.isArray(d.papers) ? d.papers : [];
        const st = d.stats || {};
        if (vrLibraryTitle) {
          vrLibraryTitle.textContent = `📚 当前项目参考论文库（已登记 ${papers.length} 篇 · 本地 PDF ${st.total_local_pdf_count || 0}/${st.min_ref_papers || 12} · 已选注入 ${st.selected_count || 0} 篇）`;
        }
        if (!papers.length) {
          const emp = document.createElement('div');
          emp.className = 'muted';
          emp.style.padding = '8px';
          emp.textContent = '暂未登记顶配参考论文。填写上方目标会刊与领域关键词后，点击「🔎 检索顶配标杆」即可一键批量下载 ≥12 篇 Best Paper / Spotlight / Oral PDF 到 ref_papers/。';
          vrLibraryList.appendChild(emp);
        } else {
          const frag = document.createDocumentFragment();
          papers.forEach((p, idx) => {
            const row = document.createElement('div');
            row.className = 'vr-paper-row';

            const chk = document.createElement('input');
            chk.type = 'checkbox';
            chk.checked = Boolean(p.selected);
            chk.title = '勾选后在审校/提问 Prompt 中自动带入此标杆论文';
            chk.onchange = async () => {
              p.selected = chk.checked;
              await persistVenuePapersMutation(papers);
            };
            row.appendChild(chk);

            const main = document.createElement('div');
            main.className = 'vr-paper-main';
            const ttl = document.createElement('div');
            ttl.className = 'vr-paper-title';
            ttl.textContent = p.title || '(无标题)';
            main.appendChild(ttl);

            const meta = document.createElement('div');
            meta.className = 'vr-paper-meta';
            const tm = vrTierMeta(p.tier);
            const tb = document.createElement('span');
            tb.className = 'vr-tier-badge ' + tm.cls;
            tb.textContent = tm.text;
            meta.appendChild(tb);

            const parts = [];
            if (p.venue) parts.push(p.venue);
            else if (p.year) parts.push(String(p.year));
            if (typeof p.citations === 'number') parts.push(`引用 ${p.citations}`);
            parts.push(p.local_exists ? `📄 ${p.local_path}` : '☁ 仅元数据');
            const mSpan = document.createElement('span');
            mSpan.textContent = parts.join(' · ');
            meta.appendChild(mSpan);
            main.appendChild(meta);

            if (p.takeaway) {
              const tk = document.createElement('div');
              tk.className = 'muted';
              tk.style.fontSize = '10.5px';
              tk.textContent = '💡 ' + p.takeaway;
              main.appendChild(tk);
            }
            row.appendChild(main);

            const btns = document.createElement('div');
            btns.className = 'vr-paper-btns';
            if (p.local_exists && p.local_abs_path && p.local_abs_path.toLowerCase().endsWith('.pdf')) {
              const openBtn = document.createElement('button');
              openBtn.type = 'button';
              openBtn.textContent = '📄 阅读 PDF';
              openBtn.onclick = () => openLocalRefPdf(p.local_abs_path);
              btns.appendChild(openBtn);
            } else if (!p.local_exists) {
              const dlBtn = document.createElement('button');
              dlBtn.type = 'button';
              dlBtn.textContent = '⬇ 下载 PDF';
              dlBtn.disabled = vrBusy;
              dlBtn.onclick = () => downloadSingleRef(p);
              btns.appendChild(dlBtn);
            }
            const rmBtn = document.createElement('button');
            rmBtn.type = 'button';
            rmBtn.textContent = '✕ 移除';
            rmBtn.onclick = async () => {
              const next = papers.filter((_, j) => j !== idx);
              await persistVenuePapersMutation(next);
            };
            btns.appendChild(rmBtn);
            row.appendChild(btns);
            frag.appendChild(row);
          });
          vrLibraryList.appendChild(frag);
        }
      }

      if (vrLocalDossiersRow) {
        const notes = (d.local_scan && Array.isArray(d.local_scan.notes)) ? d.local_scan.notes : [];
        const dirs = (d.local_scan && Array.isArray(d.local_scan.dirs)) ? d.local_scan.dirs : [];
        if (notes.length || dirs.length > 1) {
          vrLocalDossiersRow.style.display = 'block';
          vrLocalDossiersRow.textContent = `📁 已自动发现本地参考目录：${dirs.join('、') || 'ref_papers'}（含 ${notes.length} 份 Markdown 拆解笔记 / 风格基准）`;
        } else {
          vrLocalDossiersRow.style.display = 'none';
        }
      }
      renderVrSearchResults();
    }

    async function persistVenuePapersMutation(nextPapers) {
      try {
        const res = await callVenueRefsApi('save', { papers: nextPapers });
        if (res && res.ok) {
          venueRefsData = res;
          renderVenueRefsModal(false);
        }
      } catch (e) {
        showToast('更新参考库失败: ' + (e?.message || e));
      }
    }

    async function saveVenueRefsFromModal(silent = false) {
      const payload = {
        target_venue: (vrVenueInput ? vrVenueInput.value : '').trim(),
        venue_type: vrVenueTypeSelect ? vrVenueTypeSelect.value : 'conference',
        min_ref_papers: Math.max(1, Math.min(50, Number(vrMinPapersInput ? vrMinPapersInput.value : 12) || 12)),
        domain_keywords: (vrKeywordsInput ? vrKeywordsInput.value : '').trim(),
        style_summary: (vrStyleSummaryInput ? vrStyleSummaryInput.value : '').trim(),
      };
      try {
        const res = await callVenueRefsApi('save', payload);
        if (res && res.ok) {
          venueRefsData = res;
          renderVenueRefsModal(false);
          if (!silent) {
            setVrStatus(`✅ 已保存目标会刊配置：${res.target_venue || '(未填)'}（最低要求 ${res.min_ref_papers} 篇）`);
            showToast('已保存目标会刊与参考库配置');
          }
          return res;
        }
      } catch (e) {
        setVrStatus('❌ 保存失败: ' + (e?.message || e));
        if (!silent) showToast('保存会刊配置失败: ' + (e?.message || e));
      }
      return null;
    }

    async function searchVenueRefsFromModal() {
      if (vrBusy) return;
      const tv = (vrVenueInput ? vrVenueInput.value : '').trim();
      if (!tv) {
        showToast('请先填写目标期刊或会议（例如 ICML 2027）');
        if (vrVenueInput) vrVenueInput.focus();
        return;
      }
      vrBusy = true;
      if (vrSearchBtn) vrSearchBtn.disabled = true;
      setVrStatus(`🔎 正在检索 ${tv} 顶配标杆论文（Best Paper / Spotlight → Oral）...`);
      try {
        await saveVenueRefsFromModal(true);
        const res = await callVenueRefsApi('search', {
          target_venue: tv,
          venue_type: vrVenueTypeSelect ? vrVenueTypeSelect.value : 'conference',
          domain_keywords: (vrKeywordsInput ? vrKeywordsInput.value : '').trim(),
          limit: 24,
        });
        vrSearchResults = Array.isArray(res?.results) ? res.results : [];
        vrSearchSelectedIds.clear();
        const quota = Number(vrMinPapersInput ? vrMinPapersInput.value : 12) || 12;
        let picked = 0;
        for (const r of vrSearchResults) {
          if (!r.already_downloaded && picked < quota) {
            vrSearchSelectedIds.add(r.id);
            picked += 1;
          }
        }
        const tb = res?.tier_breakdown || {};
        const tbText = Object.entries(tb).map(([k, v]) => `${k}: ${v}`).join(' · ');
        if (vrSearchSummary) {
          vrSearchSummary.textContent = `检索到 ${vrSearchResults.length} 篇候选（${tbText || '按顶配排序'}）`;
        }
        setVrStatus(`✅ 检索完成：扫描 ${res?.total_candidates_scanned || 0} 篇，精选 ${vrSearchResults.length} 篇顶配候选（来源：${(res?.sources_used || []).join(', ') || 'online'}）`);
        renderVrSearchResults();
      } catch (e) {
        setVrStatus('❌ 检索失败: ' + (e?.message || e));
        showToast('检索顶配参考论文失败: ' + (e?.message || e));
      } finally {
        vrBusy = false;
        if (vrSearchBtn) vrSearchBtn.disabled = false;
      }
    }

    async function downloadSingleRef(paper) {
      if (vrBusy || !paper) return;
      vrBusy = true;
      setVrStatus(`⬇ 正在下载：${paper.title}...`);
      try {
        const res = await callVenueRefsApi('download', { paper });
        if (res && res.ok) {
          if (res.venue_refs) venueRefsData = res.venue_refs;
          paper.already_downloaded = true;
          vrSearchSelectedIds.delete(paper.id);
          setVrStatus(`✅ 已下载 ${res.downloaded?.local_path || ''} (${res.downloaded?.size_kb || 0} KB)`);
          renderVenueRefsModal(false);
          showToast(`✅ 已下载参考论文 (${res.downloaded?.size_kb || 0} KB)`);
        }
      } catch (e) {
        setVrStatus('❌ 下载失败: ' + (e?.message || e));
        showToast('下载 PDF 失败: ' + (e?.message || e));
      } finally {
        vrBusy = false;
        renderVenueRefsModal(false);
      }
    }

    async function downloadSelectedSearchRefs() {
      if (vrBusy) return;
      const queue = vrSearchResults.filter(p => vrSearchSelectedIds.has(p.id) && !p.already_downloaded);
      if (!queue.length) {
        showToast('请先勾选至少一篇未下载的候选论文');
        return;
      }
      vrBusy = true;
      if (vrDownloadSelectedBtn) vrDownloadSelectedBtn.disabled = true;
      let okCnt = 0;
      let failCnt = 0;
      for (let i = 0; i < queue.length; i += 1) {
        const p = queue[i];
        setVrStatus(`⬇ 批量下载中 (${i + 1}/${queue.length})：[${p.tier}] ${p.title.slice(0, 60)}...`);
        try {
          const res = await callVenueRefsApi('download', { paper: p });
          if (res && res.ok) {
            if (res.venue_refs) venueRefsData = res.venue_refs;
            p.already_downloaded = true;
            vrSearchSelectedIds.delete(p.id);
            okCnt += 1;
            renderVenueRefsModal(false);
          } else {
            failCnt += 1;
          }
        } catch (_) {
          failCnt += 1;
        }
      }
      vrBusy = false;
      if (vrDownloadSelectedBtn) vrDownloadSelectedBtn.disabled = false;
      setVrStatus(`✅ 批量下载完成：成功 ${okCnt} 篇${failCnt ? '，跳过/失败 ' + failCnt + ' 篇（无开放 PDF 或受限）' : ''}`);
      showToast(`已下载 ${okCnt} 篇参考 PDF 到 ref_papers/`);
      renderVenueRefsModal(false);
    }

    async function importUnregisteredLocalPdfs() {
      if (!venueRefsData || !Array.isArray(venueRefsData.unregistered_pdfs) || !venueRefsData.unregistered_pdfs.length) return;
      const cur = Array.isArray(venueRefsData.papers) ? venueRefsData.papers.slice() : [];
      venueRefsData.unregistered_pdfs.forEach(item => {
        cur.push({
          title: item.name.replace(/\.pdf$/i, '').replace(/[_]+/g, ' '),
          venue: venueRefsData.target_venue || '',
          tier: item.name.toLowerCase().includes('best') ? 'Best Paper'
            : (item.name.toLowerCase().includes('spotlight') ? 'Spotlight'
              : (item.name.toLowerCase().includes('oral') ? 'Oral' : 'High-Impact')),
          local_path: item.rel_path,
          selected: true,
          source: 'local_scan',
        });
      });
      await persistVenuePapersMutation(cur);
      showToast(`已导入 ${venueRefsData.unregistered_pdfs.length} 篇本地 PDF`);
    }

    async function askAgentCurateVenueRefs() {
      const saved = await saveVenueRefsFromModal(true);
      const d = saved || venueRefsData || {};
      const tv = (d.target_venue || (vrVenueInput ? vrVenueInput.value : '') || '').trim() || '(请先确认目标会刊)';
      const kws = (vrKeywordsInput ? vrKeywordsInput.value : '').trim() || '(请根据当前论文主题提炼领域关键词)';
      const minReq = Number(d.min_ref_papers || 12);
      const prompt = [
        `请为论文 ${currentFile || '(当前论文)'} 建立并补齐目标会刊顶配参考论文库：`,
        `- **目标期刊/会议**: ${tv}`,
        `- **相关领域关键词**: ${kws}`,
        `- **选文梯度硬性要求**: 至少下载 **${minReq} 篇**同会刊相关领域真实 PDF 至 \`ref_papers/\`；**优先选 Best Paper / Outstanding / Spotlight**，若同领域数量不足再选正常 **Oral**（期刊优先 Featured / 高引标杆）。`,
        `- **产出要求**: 下载 PDF 后，通读摘要/引言/实验结构，生成或更新 \`ref_papers/VENUE_STYLE_BENCHMARK.md\`（总结该会刊顶配论文的叙事范式、图表设计、实验/消融标准与审稿人常见挑刺点），并同步写入 \`paper/.paper_viewer/venue_refs.json\`。`,
      ].join('\n');
      if (IS_MCP_APP && MCP_BRIDGE && MCP_BRIDGE.getCapabilities()?.message) {
        const res = await MCP_BRIDGE.sendMessage(prompt);
        if (res && res.ok) {
          showToast('已发送会刊标杆补齐任务到左侧对话');
          closeVenueRefsModal();
          return;
        }
      }
      if (await copyTextToClipboard(prompt)) {
        showToast('已复制会刊标杆补齐指令到剪贴板');
      } else {
        showToast('复制失败');
      }
    }

    async function openVenueRefsModal() {
      if (!venueRefsModal) return;
      venueRefsModal.classList.add('open');
      setVrStatus('正在读取当前论文的目标会刊与本地参考库...');
      await loadVenueRefs(true);
      renderVenueRefsModal(true);
      setVrStatus('');
      if (vrVenueInput && !vrVenueInput.value) vrVenueInput.focus();
    }

    function closeVenueRefsModal() {
      if (venueRefsModal) venueRefsModal.classList.remove('open');
    }

    function buildReviewComposerPrompt() {
      const customText = (reviewPromptInput ? reviewPromptInput.value : '').trim();
      const targets = reviewDraftItems;
      const label = targets.length > 1
        ? `${targets.length} 个段落（${targets.map(it => it.id).join(', ')}）`
        : (targets.length === 1
          ? `${targets[0].id}${targets[0].lines ? ' (' + targets[0].lines + ')' : ''}`
          : `第 ${currentPage} 页选中片段`);
      const lockClause = (reviewRespectLockChk && reviewRespectLockChk.checked)
        ? '（如包含已锁定段落，请仅给修改建议不要直接改源码）'
        : '';
      const head = customText
        ? `关于论文 ${currentFile || '(当前论文)'} 的 ${label}${lockClause}：\n${customText}`
        : `请审校论文 ${currentFile || '(当前论文)'} 的 ${label}${lockClause}：`;
      const md = formatMultiItemContextMarkdown(targets, reviewDraftExcerpt);
      const venueBlock = (reviewIncludeVenueChk && reviewIncludeVenueChk.checked)
        ? buildVenueBenchmarkPromptBlock()
        : '';
      const body = venueBlock ? `${head}\n\n${venueBlock}\n\n${md}` : `${head}\n\n${md}`;
      return { prompt: body, label };
    }

    function closeReviewComposer() {
      if (reviewModalBackdrop) reviewModalBackdrop.classList.remove('open');
    }

    function openReviewComposer({ items = [], extraSnippet = '', mode = 'chat', presetKey = '' } = {}) {
      if (!reviewModalBackdrop) return;
      reviewDraftItems = (items || []).filter(Boolean);
      reviewDraftExcerpt = (extraSnippet || '').trim();
      const n = reviewDraftItems.length;
      if (reviewModalTitle) {
        if (mode === 'review') {
          reviewModalTitle.textContent = n > 1 ? `✨ 联合审校（已选 ${n} 段）` : '✨ 审校当前片段';
        } else {
          reviewModalTitle.textContent = n > 1 ? `📎 联合提问对话（已选 ${n} 段）` : '📎 发起自定义对话';
        }
      }
      renderReviewComposerTargets();
      if (reviewExcerptBox) {
        reviewExcerptBox.textContent = reviewDraftExcerpt;
        reviewExcerptBox.classList.toggle('open', Boolean(reviewDraftExcerpt));
      }
      if (presetKey) {
        reviewActivePreset = presetKey;
      } else if (mode === 'review') {
        reviewActivePreset = n > 1 ? 'coherence' : 'reviewer';
      } else {
        reviewActivePreset = '';
      }
      renderReviewPresets();
      if (reviewPromptInput) {
        if (reviewActivePreset) {
          const found = REVIEW_PRESETS.find(p => p.key === reviewActivePreset);
          reviewPromptInput.value = found ? found.text : '';
        } else {
          reviewPromptInput.value = '';
        }
      }
      const canSendDirect = Boolean(IS_MCP_APP && MCP_BRIDGE && (MCP_BRIDGE.getCapabilities()?.message));
      if (reviewSendBtn) {
        reviewSendBtn.textContent = canSendDirect ? '🚀 发送到左侧对话' : '📋 复制 Prompt';
      }
      updateVenueRefsToolbarBtn();
      if (reviewIncludeVenueChk && venueRefsData) {
        reviewIncludeVenueChk.checked = Boolean(venueRefsData.target_venue || (venueRefsData.papers && venueRefsData.papers.some(p => p.selected)));
      }
      hideSelectionActionBar();
      reviewModalBackdrop.classList.add('open');
      requestAnimationFrame(() => {
        if (reviewPromptInput) {
          reviewPromptInput.focus();
          const end = reviewPromptInput.value.length;
          reviewPromptInput.setSelectionRange(end, end);
        }
      });
    }

    async function copyReviewComposerPrompt() {
      const { prompt, label } = buildReviewComposerPrompt();
      if (await copyTextToClipboard(prompt)) {
        showToast(`已复制 ${label} 的完整提问到剪贴板`);
        return true;
      }
      showToast('剪贴板不可用，请手动复制输入框内容');
      return false;
    }

    async function submitReviewComposer() {
      const { prompt, label } = buildReviewComposerPrompt();
      if (IS_MCP_APP && MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
        if (mcpCapabilities.message) {
          try {
            const res = await MCP_BRIDGE.sendMessage(prompt);
            if (res && res.ok) {
              showToast(`已发送 ${label} 到左侧对话`);
              closeReviewComposer();
              return;
            }
            showToast('发送消息被宿主拒绝，可点「仅复制」手动粘贴');
            return;
          } catch (e) {
            console.error(e);
            showToast('发送消息失败，可点「仅复制」手动粘贴');
            return;
          }
        }
      }
      const ok = await copyReviewComposerPrompt();
      if (ok) closeReviewComposer();
    }

    async function attachContextToAgent(item, extraSnippet = '', opts = {}) {
      const targets = Array.isArray(opts.items) ? opts.items : resolveTargetItems(item);
      if (opts.directContext && IS_MCP_APP && MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
        if (mcpCapabilities.updateModelContext) {
          try {
            const md = formatMultiItemContextMarkdown(targets, extraSnippet);
            const first = targets[0] || item || null;
            const label = targets.length > 1
              ? `${targets.length} 个段落`
              : (first ? `${first.id}${first.lines ? ' (' + first.lines + ')' : ''}` : `P${currentPage} 选区`);
            await MCP_BRIDGE.updateModelContext(
              [{ type: 'text', text: md }],
              {
                uri: currentTexUri || currentPdfPath || '',
                itemId: first ? first.id : '',
                title: label,
                selection: extraSnippet || (first ? (first.en_preview || first.zh || label) : label),
                pageTitle: `${currentFile || 'Paper'} · ${label}`,
              },
            );
          } catch (e) {
            console.error(e);
          }
        }
      }
      openReviewComposer({ items: targets, extraSnippet, mode: 'chat' });
    }

    async function sendReviewToAgent(item, extraSnippet = '', opts = {}) {
      const targets = Array.isArray(opts.items) ? opts.items : resolveTargetItems(item);
      if (opts.instant && IS_MCP_APP && MCP_BRIDGE) {
        mcpCapabilities = MCP_BRIDGE.getCapabilities();
        if (!mcpCapabilities.message) return;
        try {
          const md = formatMultiItemContextMarkdown(targets, extraSnippet);
          const label = targets.length > 1
            ? `${targets.length} 个段落（${targets.map(it => it.id).join(', ')}）`
            : (targets[0] ? `${targets[0].id}${targets[0].lines ? ' (' + targets[0].lines + ')' : ''}` : `第 ${currentPage} 页选中片段`);
          const venueBlock = buildVenueBenchmarkPromptBlock();
          const prompt = venueBlock
            ? `请审校论文 ${currentFile} 的 ${label}（如已锁定请仅给修改建议不要直接改源码）：\n\n${venueBlock}\n\n${md}`
            : `请审校论文 ${currentFile} 的 ${label}（如已锁定请仅给修改建议不要直接改源码）：\n\n${md}`;
          const res = await MCP_BRIDGE.sendMessage(prompt);
          if (res && res.ok) {
            showToast(`已秒发 ${label} 给 Agent 审校`);
          } else {
            showToast('发送消息被宿主拒绝');
          }
          hideSelectionActionBar();
        } catch (e) {
          console.error(e);
          showToast('发送审校消息失败');
        }
        return;
      }
      openReviewComposer({ items: targets, extraSnippet, mode: 'review', presetKey: opts.presetKey || '' });
    }

    const projectPickerState = {
      activeProjectName: '',
      activeProjectRoot: '',
      workspaceUris: [],
      autoSwitchByWorkspace: safeStorageGet('paper_auto_ws_switch') !== '0',
      includeAllPdfs: false,
      catalog: null,
      selectedProjectId: '',
      loading: false,
      lastAutoSwitchedWsKey: '',
    };

    function updateProjectSwitchBtnLabel() {
      if (!openPaperPickerBtn) return;
      const pname = String(projectPickerState.activeProjectName || '').trim();
      if (pname) {
        const shortName = pname.length > 13 ? pname.slice(0, 12) + '…' : pname;
        openPaperPickerBtn.textContent = `📁 ${shortName} ▾`;
        openPaperPickerBtn.title = `按项目切换论文（当前项目：${pname}）`;
      } else {
        openPaperPickerBtn.textContent = '📂 换论文';
        openPaperPickerBtn.title = '按项目切换论文或打开本地 PDF';
      }
    }

    function canonicalizeCollabWsUri(raw) {
      let s = String(raw || '').trim();
      if (!s) return '';
      if (/^file:\/\//i.test(s)) {
        s = s.replace(/^file:\/\//i, '');
        try { s = decodeURIComponent(s); } catch (_) {}
        s = s.replace(/\\/g, '/').replace(/\/+$/, '');
        if (/^\/[a-zA-Z]:(?:\/|$)/.test(s)) s = s.slice(1);
        return 'file:///' + s.replace(/^\/+/, '').toLowerCase();
      }
      try { s = decodeURIComponent(s); } catch (_) {}
      return s.replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
    }

    function normalizeCollabWsKey(uris) {
      const list = Array.isArray(uris)
        ? uris
        : (typeof uris === 'string' && uris.trim() && uris.trim().toLowerCase() !== 'default' ? uris.split('|') : []);
      const clean = list.map(u => canonicalizeCollabWsUri(u)).filter(Boolean).sort();
      return clean.length ? clean.join('|') : 'default';
    }

    async function ensureWorkspaceUrisSeeded(timeoutMs = 350) {
      if (projectPickerState.workspaceUris.length) {
        return projectPickerState.workspaceUris;
      }
      if (MCP_BRIDGE && typeof MCP_BRIDGE.getWorkspaceUris === 'function') {
        const cached = MCP_BRIDGE.getWorkspaceUris();
        if (Array.isArray(cached) && cached.length) {
          const clean = cached.filter(u => typeof u === 'string' && u.trim());
          if (clean.length) {
            projectPickerState.workspaceUris = clean;
            return clean;
          }
        }
      }
      if (typeof window !== 'undefined' && window.sidecar && typeof window.sidecar.getWorkspaceUris === 'function') {
        try {
          const wsList = await Promise.race([
            window.sidecar.getWorkspaceUris(),
            new Promise((resolve) => setTimeout(() => resolve(null), timeoutMs)),
          ]);
          if (Array.isArray(wsList) && wsList.length) {
            const clean = wsList.filter(u => typeof u === 'string' && u.trim());
            if (clean.length && !projectPickerState.workspaceUris.length) {
              projectPickerState.workspaceUris = clean;
              return clean;
            }
          }
        } catch (_) {}
      }
      return projectPickerState.workspaceUris;
    }

    function renderProjectRootsBar() {
      if (!projectRootsChips) return;
      projectRootsChips.textContent = '';
      const roots = Array.isArray(projectPickerState.catalog?.scan_roots) ? projectPickerState.catalog.scan_roots : [];
      if (!roots.length) {
        const hint = document.createElement('span');
        hint.className = 'muted';
        hint.textContent = '未设置（可添加项目总目录）';
        projectRootsChips.appendChild(hint);
        return;
      }
      roots.forEach(r => {
        const chip = document.createElement('span');
        chip.className = 'proj-root-chip';
        const txt = document.createElement('span');
        txt.textContent = r.auto ? `${r.path} (自动)` : r.path;
        chip.appendChild(txt);
        if (!r.auto) {
          const rmBtn = document.createElement('button');
          rmBtn.type = 'button';
          rmBtn.textContent = '×';
          rmBtn.title = `移除扫描目录 ${r.path}`;
          rmBtn.addEventListener('click', () => loadProjectCatalog({ removeRoot: r.path }));
          chip.appendChild(rmBtn);
        }
        projectRootsChips.appendChild(chip);
      });
    }

    function renderProjectPickerLists() {
      if (!projectSidebarList || !projectPapersList) return;
      const q = String(projectSearchInput?.value || '').trim().toLowerCase();
      const allProjects = Array.isArray(projectPickerState.catalog?.projects) ? projectPickerState.catalog.projects : [];
      const filteredProjects = allProjects.filter(p => {
        if (!q) return true;
        if (String(p.name || '').toLowerCase().includes(q) || String(p.root || '').toLowerCase().includes(q)) return true;
        return (p.papers || []).some(f =>
          String(f.file || '').toLowerCase().includes(q)
          || String(f.rel_path || '').toLowerCase().includes(q)
          || String(f.title_zh || '').toLowerCase().includes(q)
        );
      });

      projectSidebarList.textContent = '';
      projectPapersList.textContent = '';
      renderProjectRootsBar();

      if (!filteredProjects.length) {
        const emptyP = document.createElement('div');
        emptyP.className = 'zh-empty';
        emptyP.textContent = projectPickerState.loading ? '正在扫描项目目录…' : '未匹配到项目（可添加扫描根目录或在下方手动指定路径）';
        projectSidebarList.appendChild(emptyP);
        if (manualPathDetails && !allProjects.length && !projectPickerState.loading) {
          manualPathDetails.open = true;
        }
        return;
      }

      let selected = filteredProjects.find(p => p.id === projectPickerState.selectedProjectId)
        || filteredProjects.find(p => p.is_current_workspace && (p.paper_count || 0) > 0)
        || filteredProjects.find(p => p.is_active && (p.paper_count || 0) > 0)
        || filteredProjects.find(p => (p.paper_count || 0) > 0)
        || filteredProjects[0];
      projectPickerState.selectedProjectId = selected ? selected.id : '';

      filteredProjects.forEach(p => {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'proj-item-btn' + (selected && p.id === selected.id ? ' active' : '');
        btn.title = p.root;
        const nm = document.createElement('span');
        nm.className = 'proj-item-name';
        const prefix = p.is_current_workspace ? '📍 ' : (p.is_active ? '● ' : '📁 ');
        nm.textContent = prefix + p.name;
        const cnt = document.createElement('span');
        cnt.className = 'proj-item-cnt';
        cnt.textContent = String(p.paper_count || 0);
        btn.appendChild(nm);
        btn.appendChild(cnt);
        btn.addEventListener('click', () => {
          projectPickerState.selectedProjectId = p.id;
          renderProjectPickerLists();
        });
        projectSidebarList.appendChild(btn);
      });

      if (!selected) return;
      const papers = (selected.papers || []).filter(f => {
        if (!q || String(selected.name || '').toLowerCase().includes(q)) return true;
        return String(f.file || '').toLowerCase().includes(q)
          || String(f.rel_path || '').toLowerCase().includes(q)
          || String(f.title_zh || '').toLowerCase().includes(q);
      });
      if (!papers.length) {
        const emptyF = document.createElement('div');
        emptyF.className = 'zh-empty';
        emptyF.textContent = '该项目下暂未发现编译好的论文 PDF（可勾选「显示全部 PDF」或先编译 .tex）';
        projectPapersList.appendChild(emptyF);
        return;
      }

      papers.forEach(f => {
        const card = document.createElement('button');
        card.type = 'button';
        card.className = 'proj-paper-card' + (f.is_active ? ' is-active' : '');
        const top = document.createElement('div');
        top.className = 'proj-paper-top';
        const fn = document.createElement('span');
        fn.className = 'proj-paper-file';
        fn.textContent = f.file || f.pdf_path;
        top.appendChild(fn);

        if (f.is_active) {
          const t = document.createElement('span');
          t.className = 'proj-tag active';
          t.textContent = '正在阅读';
          top.appendChild(t);
        } else if (f.is_last) {
          const t = document.createElement('span');
          t.className = 'proj-tag last';
          t.textContent = '上次阅读';
          top.appendChild(t);
        }
        if (f.is_primary) {
          const t = document.createElement('span');
          t.className = 'proj-tag primary';
          t.textContent = '主稿';
          top.appendChild(t);
        }
        if (f.has_tex) {
          const t = document.createElement('span');
          t.className = 'proj-tag';
          t.textContent = '.tex';
          top.appendChild(t);
        }
        if (f.has_zh) {
          const t = document.createElement('span');
          t.className = 'proj-tag';
          t.textContent = '中文对照';
          top.appendChild(t);
        }
        card.appendChild(top);

        if (f.title_zh) {
          const tz = document.createElement('div');
          tz.className = 'proj-paper-title';
          tz.textContent = f.title_zh;
          card.appendChild(tz);
        }
        const rel = document.createElement('div');
        rel.className = 'proj-paper-rel';
        rel.textContent = `${f.rel_path || f.file}${f.mtime_str ? ' · ' + f.mtime_str : ''}`;
        card.appendChild(rel);

        card.addEventListener('click', () => {
          if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
            if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
              leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true });
            } else {
              if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
              if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
              if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
            }
          }
          projectPickerState.activeProjectName = selected.name;
          projectPickerState.activeProjectRoot = selected.root;
          updateProjectSwitchBtnLabel();
          selectPaperViaMcp({
            pdf_path: f.pdf_path,
            paper_dir: f.paper_dir || undefined,
            zh_path: f.zh_path || undefined,
            workspace_uris: projectPickerState.workspaceUris.length ? projectPickerState.workspaceUris : undefined,
          });
        });
        projectPapersList.appendChild(card);
      });
    }

    async function loadProjectCatalog({ addRoot = '', removeRoot = '', silent = false } = {}) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return null;
      projectPickerState.loading = true;
      if (!silent) renderProjectPickerLists();
      try {
        const inRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
        const res = await MCP_BRIDGE.callTool(
          'app_list_projects',
          {
            workspace_uris: projectPickerState.workspaceUris.length ? projectPickerState.workspaceUris : undefined,
            add_root: addRoot || undefined,
            remove_root: removeRoot || undefined,
            include_all_pdfs: Boolean(projectPickerState.includeAllPdfs),
            current_pdf: inRemote ? undefined : (currentPdfPath || undefined),
          },
          9,
        );
        if (res && res.ok) {
          projectPickerState.catalog = res;
          const stillRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
          if (res.active_project_name && !stillRemote) {
            projectPickerState.activeProjectName = res.active_project_name;
            projectPickerState.activeProjectRoot = res.active_project_root || '';
            updateProjectSwitchBtnLabel();
          }
        }
        return res;
      } catch (e) {
        if (!silent) showToast('扫描项目目录失败: ' + (e?.message || e));
        return null;
      } finally {
        projectPickerState.loading = false;
        if (!silent) renderProjectPickerLists();
      }
    }

    let wsSwitchSeq = 0;

    async function handleWorkspaceUrisChanged(uris, isInitial = false) {
      const clean = Array.isArray(uris) ? uris.filter(u => typeof u === 'string' && u.trim()) : [];
      const prevWsKey = normalizeCollabWsKey(projectPickerState.workspaceUris);
      projectPickerState.workspaceUris = clean;
      if (!clean.length || !IS_MCP_APP || !MCP_BRIDGE) return;
      const wsKey = clean.join('|');
      const nextCollabWsKey = normalizeCollabWsKey(clean);
      const seq = ++wsSwitchSeq;

      const inRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
      if (inRemote) {
        const joinedKey = normalizeCollabWsKey(collabState.joinedWsKey || prevWsKey || 'default');
        const isDifferentWs = Boolean(
          nextCollabWsKey !== 'default'
          && nextCollabWsKey !== joinedKey
          && (joinedKey !== 'default' || !isInitial)
        );
        if (!isDifferentWs) {
          if ((!collabState.joinedWsKey || collabState.joinedWsKey === 'default') && nextCollabWsKey !== 'default') {
            collabState.joinedWsKey = nextCollabWsKey;
          }
          return;
        }
        if (!projectPickerState.autoSwitchByWorkspace) return;
        if (texDirty) {
          showToast('当前协同源码有未保存修改，请先保存或断开协同再切换工作区');
          return;
        }
        if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
          leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true, oldWsKey: joinedKey });
        }
        const catalog = await loadProjectCatalog({ silent: true });
        if (seq !== wsSwitchSeq) return;
        if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) return;
        const wsProj = catalog && catalog.ok
          ? (catalog.projects || []).find(p => p.is_current_workspace)
          : null;
        const rec = catalog && catalog.ok ? catalog.recommended_paper : null;
        if (wsProj) {
          projectPickerState.activeProjectName = wsProj.name || '';
          projectPickerState.activeProjectRoot = wsProj.root || '';
          updateProjectSwitchBtnLabel();
        }
        if (rec && rec.pdf_path) {
          projectPickerState.lastAutoSwitchedWsKey = wsKey;
          await selectPaperViaMcp({
            pdf_path: rec.pdf_path,
            paper_dir: rec.paper_dir || undefined,
            zh_path: rec.zh_path || undefined,
            workspace_uris: clean,
          });
          if (seq !== wsSwitchSeq) return;
          showToast(`📁 已切换工作区至「${wsProj ? wsProj.name : '新项目'}」，已退出原协同房间并加载 ${rec.file}`);
        } else {
          // Clear #viewerInner (NEVER #viewer, which owns #diffPdfBanner and #viewerInner!)
          if (typeof viewerInner !== 'undefined' && viewerInner) viewerInner.textContent = '';
          if (typeof zhList !== 'undefined' && zhList) zhList.textContent = '';
          if (typeof fileSelect !== 'undefined' && fileSelect) fileSelect.textContent = '';
          if (typeof pageCountEl !== 'undefined' && pageCountEl) pageCountEl.textContent = '0';
          if (typeof pageInput !== 'undefined' && pageInput) { pageInput.value = '1'; pageInput.max = 1; }
          if (typeof texTextarea !== 'undefined' && texTextarea) texTextarea.value = '';
          if (typeof guidePdfInput !== 'undefined' && guidePdfInput) guidePdfInput.value = '';
          if (typeof guideZhInput !== 'undefined' && guideZhInput) guideZhInput.value = '';
          projectPickerState.lastAutoSwitchedWsKey = wsKey;
          const projLabel = wsProj && wsProj.name ? `「${wsProj.name}」` : '新工作区';
          showEmptyGuide(`已切换至${projLabel}并退出原协同房间；该目录暂未发现已编译 PDF，请在下方选择论文或编译后刷新。`);
          showToast(`📁 已切换工作区至${projLabel}，已退出原协同房间`);
        }
        return;
      }

      const catalog = await loadProjectCatalog({ silent: true });
      if (seq !== wsSwitchSeq) return;
      if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) return;
      if (!catalog || !catalog.ok) return;
      const wsProj = (catalog.projects || []).find(p => p.is_current_workspace);
      const rec = catalog.recommended_paper;
      if (!projectPickerState.autoSwitchByWorkspace) return;
      const pickerOpen = Boolean(emptyGuide && emptyGuide.classList.contains('open'));
      if (pickerOpen && currentMeta) return;
      if (texDirty) return;
      if (!rec || !rec.pdf_path) {
        if (pickerOpen && !currentMeta) {
          projectPickerState.lastAutoSwitchedWsKey = wsKey;
          if (wsProj) {
            projectPickerState.activeProjectName = wsProj.name || '';
            projectPickerState.activeProjectRoot = wsProj.root || '';
            updateProjectSwitchBtnLabel();
          }
          if (typeof renderProjectPickerLists === 'function') renderProjectPickerLists();
        }
        return;
      }
      if (wsProj && wsProj.is_active) {
        projectPickerState.lastAutoSwitchedWsKey = wsKey;
        return;
      }
      if (isInitial && projectPickerState.lastAutoSwitchedWsKey === wsKey) return;
      if (currentPdfPath && currentPdfPath.toLowerCase() === String(rec.pdf_path).toLowerCase()) {
        projectPickerState.lastAutoSwitchedWsKey = wsKey;
        return;
      }
      if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) return;
      projectPickerState.lastAutoSwitchedWsKey = wsKey;
      await selectPaperViaMcp({
        pdf_path: rec.pdf_path,
        paper_dir: rec.paper_dir || undefined,
        zh_path: rec.zh_path || undefined,
        workspace_uris: clean,
      });
      if (seq !== wsSwitchSeq) return;
      if (wsProj) {
        showToast(`📁 已随工作区自动切换至「${wsProj.name}」的 ${rec.file}`);
      }
    }

    function renderRecentPapers() {
      if (!recentSection || !recentList) return;
      recentList.textContent = '';
      if (!Array.isArray(recentPapers) || recentPapers.length === 0) {
        recentSection.style.display = 'none';
        return;
      }
      recentSection.style.display = 'block';
      recentPapers.forEach(rp => {
        const btn = document.createElement('button');
        btn.className = 'recent-item';
        const nm = document.createElement('div');
        nm.className = 'recent-item-name';
        nm.textContent = rp.title_zh ? `${rp.file || rp.pdf_path} — ${rp.title_zh}` : (rp.file || rp.pdf_path || '未命名 PDF');
        const pth = document.createElement('div');
        pth.className = 'recent-item-path';
        pth.textContent = rp.pdf_path || rp.paper_dir || '';
        btn.appendChild(nm);
        btn.appendChild(pth);
        btn.onclick = () => {
          if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
            if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
              leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true });
            } else {
              if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
              if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
              if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
            }
          }
          selectPaperViaMcp({
            pdf_path: rp.pdf_path || undefined,
            paper_dir: rp.paper_dir || undefined,
            zh_path: rp.zh_path || undefined,
          });
        };
        recentList.appendChild(btn);
      });
    }

    function showEmptyGuide(note = '') {
      if (!emptyGuide) return;
      if (emptyGuideSub) {
        emptyGuideSub.textContent = note || '按项目自动发现主稿 PDF，切换 Antigravity 项目窗口时自动记住各自上次阅读的论文。';
      }
      if (guidePdfInput && !guidePdfInput.value && (currentPdfPath || currentPaperDir)) {
        guidePdfInput.value = currentPdfPath || currentPaperDir;
      }
      if (guideZhInput && !guideZhInput.value && currentZhPath) {
        guideZhInput.value = currentZhPath;
      }
      if (guideCloseBtn) {
        guideCloseBtn.style.display = currentMeta ? 'inline-flex' : 'none';
      }
      if (autoSwitchWorkspaceChk) {
        autoSwitchWorkspaceChk.checked = Boolean(projectPickerState.autoSwitchByWorkspace);
      }
      if (projectShowAllPdfsChk) {
        projectShowAllPdfsChk.checked = Boolean(projectPickerState.includeAllPdfs);
      }
      renderRecentPapers();
      emptyGuide.classList.add('open');
      loadProjectCatalog({ silent: false });
    }

    function hideEmptyGuide() {
      if (emptyGuide) emptyGuide.classList.remove('open');
    }

    async function selectPaperViaMcp(args) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return;
      try {
        liveDot.classList.add('updating');
        const payload = await MCP_BRIDGE.callTool('app_select_paper', args || {}, 10);
        await applyOpenPaperPayload(payload);
      } catch (e) {
        console.error(e);
        showToast('打开论文失败: ' + (e?.message || e));
      } finally {
        setTimeout(() => liveDot.classList.remove('updating'), 300);
      }
    }

    async function applyOpenPaperPayload(sc) {
      if (!sc || typeof sc !== 'object') return;
      const payloadSeq = ++openPayloadSeq;
      let exitedRemoteCollab = false;
      if (sc._explicitLocalOpen && typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
        if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
          exitedRemoteCollab = leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: false });
        } else {
          if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
          if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
          if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
          exitedRemoteCollab = true;
        }
        if (exitedRemoteCollab) {
          showToast('📄 已切换至本地论文，已退出原协同房间');
        }
      }
      if (Array.isArray(sc.recent_papers)) {
        recentPapers = sc.recent_papers;
      }
      if (typeof sc.active_project_name === 'string' && sc.active_project_name) {
        projectPickerState.activeProjectName = sc.active_project_name;
        projectPickerState.activeProjectRoot = sc.active_project_root || '';
        updateProjectSwitchBtnLabel();
      }
      const incomingPdfPath = sc.pdf_path || sc.meta?.pdf_path || '';
      const incomingFile = sc.file || sc.meta?.file || '';
      const switchedPdf = exitedRemoteCollab
        || !currentMeta
        || (Boolean(incomingPdfPath) && incomingPdfPath !== currentPdfPath)
        || (Boolean(incomingFile) && incomingFile !== currentFile);
      if (sc.ui_state && !hasHydratedUiState) {
        hydrateUiState(sc.ui_state);
      }
      if (sc.has_paper === false) {
        showEmptyGuide(sc.note || '');
        return;
      }
      // Never slam the project picker closed on a background poll while browsing with an active paper!
      const pickerOpen = Boolean(emptyGuide && emptyGuide.classList.contains('open'));
      if (!(sc._fromBackgroundSync && pickerOpen && currentMeta && !sc._explicitLocalOpen) && !(pickerOpen && !switchedPdf && currentMeta)) {
        hideEmptyGuide();
      }
      const nextZhPath = typeof sc.zh_path === 'string'
        ? sc.zh_path
        : (switchedPdf ? '' : currentZhPath);
      const zhPathChanged = nextZhPath !== currentZhPath;

      if (switchedPdf) {
        fileSwitchEpoch += 1;
        if (metaAbortCtrl) metaAbortCtrl.abort();
        if (zhAbortCtrl) zhAbortCtrl.abort();
        if (textAbortCtrl) textAbortCtrl.abort();
      } else if (zhPathChanged) {
        if (zhAbortCtrl) zhAbortCtrl.abort();
        currentZh = null;
      }
      const epoch = fileSwitchEpoch;

      currentPdfPath = incomingPdfPath || currentPdfPath;
      currentPaperDir = sc.paper_dir || sc.meta?.paper_dir || currentPaperDir;
      currentZhPath = nextZhPath;
      currentFile = incomingFile || currentFile;
      if (switchedPdf) {
        currentMeta = null;
        currentZh = null;
        currentTex = null;
        projectFilesData = null;
        projectSymbols = { citations: [], labels: [], macros: [], figures: [] };
        currentTexErrorLines = new Set();
        lastCompileDiag = { diagnostics: [], logTail: '', tab: 'all', open: false };
        closeAssetPreview();
        closeTexAutocomplete();
        inlineCardEdit = null;
        commentsData = null;
        historyData = null;
        venueRefsData = null;
        vrSearchResults = [];
        vrSearchSelectedIds.clear();
        closeVenueRefsModal();
        if (diffPdfState && diffPdfState.active) {
          diffPdfState = null;
          if (diffPdfBanner) diffPdfBanner.classList.remove('open');
          if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
          if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
          if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
        }
        if (typeof resetAuthorEditsForPaperSwitch === 'function') resetAuthorEditsForPaperSwitch();
        texDirty = false;
        texConflictPending = false;
        activeTexItemId = null;
        activeTexRange = null;
        currentPage = 1;
        lastKnownViewportAnchor = null;
        pendingViewportRestore = null;
        selectedZhId = null;
        clearPickedItems(true);
        closeReviewComposer();
        activeSent = null;
        hoverSent = null;
        hoveredPdfLink = null;
        hoveredItemId = null;
        hoveredPage = null;
        jumpHistory = [];
        updateBackJumpBtn();
        hoverPill.style.display = 'none';
        hideSelectionActionBar();
      }

      if (sc.meta && !sc.meta_deferred) {
        applyLoadedMeta(sc.meta, !switchedPdf, false, epoch);
      } else {
        await loadMeta(!switchedPdf, false);
      }
      if (epoch !== fileSwitchEpoch || payloadSeq !== openPayloadSeq) return;
      if (switchedPdf) {
        // Defer via macrotask so synchronous onToolResult replay during Sidecar boot
        // waits until Phase 3 collabState / lanRoomState initialization completes.
        setTimeout(() => {
          if (epoch !== fileSwitchEpoch) return;
          if (typeof _collabAutoRestoreDone !== 'undefined' && !_collabAutoRestoreDone && typeof autoRestoreCollabSession === 'function') {
            autoRestoreCollabSession();
          } else if (typeof syncCollabForCurrentPaper === 'function') {
            syncCollabForCurrentPaper();
          }
        }, 0);
      }

      if (sc.zh && !sc.zh_deferred) {
        applyLoadedZh(sc.zh, false);
      } else {
        await loadZh(false);
      }
      if (epoch !== fileSwitchEpoch || payloadSeq !== openPayloadSeq) return;

      if (isTexPaneVisible()) {
        await loadTex(false, false);
      }

      if (sc.jump_id && itemById[sc.jump_id]) {
        jumpToZhItem(sc.jump_id, true);
        if (isTexPaneVisible()) {
          jumpToTexItem(sc.jump_id, false);
        }
        jumpToPdfItem(sc.jump_id, sc.page || itemById[sc.jump_id].page || 1);
        flashPdfBlock(sc.jump_id);
      } else if (sc.page && Number(sc.page) >= 1) {
        jumpToPage(Number(sc.page));
      }
    }

    function indexZhData(zh) {
      regionsByPage = {};
      regionsById = {};
      itemById = {};
      enSentRectsByPage = {};
      lockedSet = new Set(Array.isArray(zh?.locked_ids) ? zh.locked_ids : []);
      lockMode = zh?.lock_mode === 'force_ask' ? 'force_ask' : 'deny';
      if (!zh || !zh.available) return;
      (zh.items || []).forEach(it => {
        itemById[it.id] = it;
        const sm = it.sent_map;
        if (sm && Array.isArray(sm.en_sents)) {
          sm.en_sents.forEach((es, eIdx) => {
            (es.rects || []).forEach(rp => {
              if (!enSentRectsByPage[rp.page]) enSentRectsByPage[rp.page] = [];
              enSentRectsByPage[rp.page].push({
                itemId: it.id,
                enIdx: eIdx,
                zhIndices: es.zh || [],
                rect: rp.rect,
              });
            });
          });
        }
      });
      (zh.regions || []).forEach(r => {
        if (!regionsByPage[r.page]) regionsByPage[r.page] = [];
        regionsByPage[r.page].push(r);
        if (!regionsById[r.id]) regionsById[r.id] = [];
        regionsById[r.id].push(r);
      });
    }

    function hitTestSentence(page, nx, ny) {
      const list = enSentRectsByPage[page] || [];
      if (!list.length) return null;
      let best = null;
      let bestDist = 0.006;
      for (const s of list) {
        const [x0, y0, x1, y1] = s.rect;
        if (nx >= x0 - 0.004 && nx <= x1 + 0.004 && ny >= y0 - 0.002 && ny <= y1 + 0.002) {
          return s;
        }
        if (nx >= x0 - 0.01 && nx <= x1 + 0.01) {
          const dy = ny < y0 ? (y0 - ny) : (ny > y1 ? (ny - y1) : 0);
          if (dy < bestDist) {
            bestDist = dy;
            best = s;
          }
        }
      }
      return best;
    }

    function getEnRectsFor(itemId, enIndices) {
      const it = itemById[itemId];
      if (!it || !it.sent_map || !Array.isArray(it.sent_map.en_sents)) return [];
      const out = [];
      enIndices.forEach(eIdx => {
        const es = it.sent_map.en_sents[eIdx];
        if (es && Array.isArray(es.rects)) {
          es.rects.forEach(rp => out.push(rp));
        }
      });
      return out;
    }

    function hitTestRegion(page, nx, ny) {
      const list = regionsByPage[page] || [];
      if (!list.length) return null;
      let exact = null;
      let exactArea = Infinity;
      for (const r of list) {
        const [x0, y0, x1, y1] = r.rect;
        if (nx >= x0 && nx <= x1 && ny >= y0 && ny <= y1) {
          const area = (x1 - x0) * (y1 - y0);
          if (area < exactArea) {
            exact = r;
            exactArea = area;
          }
        }
      }
      if (exact) return exact;

      let nearest = null;
      let bestDist = 0.045;
      for (const r of list) {
        const [x0, y0, x1, y1] = r.rect;
        const dx = nx < x0 ? (x0 - nx) : (nx > x1 ? (nx - x1) : 0);
        const dy = ny < y0 ? (y0 - ny) : (ny > y1 ? (ny - y1) : 0);
        const dist = Math.hypot(dx * 1.4, dy);
        if (dist < bestDist) {
          bestDist = dist;
          nearest = r;
        }
      }
      return nearest;
    }

    function indexMetaLinks(meta) {
      pdfLinksByPage = {};
      if (!meta || !Array.isArray(meta.links)) return;
      meta.links.forEach((arr, idx) => {
        if (Array.isArray(arr) && arr.length) {
          pdfLinksByPage[idx + 1] = arr;
        }
      });
    }

    function hitTestPdfLink(page, nx, ny) {
      const list = pdfLinksByPage[page];
      if (!list || !list.length) return null;
      const padX = 0.0025;
      const padY = 0.0018;
      let best = null;
      let bestArea = Infinity;
      for (const lnk of list) {
        const [x0, y0, x1, y1] = lnk.r;
        if (nx >= x0 - padX && nx <= x1 + padX && ny >= y0 - padY && ny <= y1 + padY) {
          const area = (x1 - x0) * (y1 - y0);
          if (area < bestArea) {
            best = lnk;
            bestArea = area;
          }
        }
      }
      return best;
    }

    function formatPdfLinkLabel(lnk) {
      if (!lnk) return '';
      if (lnk.t === 'uri') {
        return `🔗 打开链接 ${lnk.u}`;
      }
      const d = lnk.d || '';
      const pg = `P${lnk.p}`;
      if (d.startsWith('appendix.')) return `🔗 跳至 Appendix ${d.slice(9)} (${pg})`;
      if (d.startsWith('section.')) return `🔗 跳至 Section ${d.slice(8)} (${pg})`;
      if (d.startsWith('subsection.')) return `🔗 跳至 Section ${d.slice(11)} (${pg})`;
      if (d.startsWith('subsubsection.')) return `🔗 跳至 Section ${d.slice(14)} (${pg})`;
      if (d.startsWith('equation.')) return `🔗 跳至 Equation (${d.slice(9)}) (${pg})`;
      if (d.startsWith('proposition.')) return `🔗 跳至 Proposition ${d.slice(12)} (${pg})`;
      if (d.startsWith('theorem.')) return `🔗 跳至 Theorem ${d.slice(8)} (${pg})`;
      if (d.startsWith('lemma.')) return `🔗 跳至 Lemma ${d.slice(6)} (${pg})`;
      if (d.startsWith('table.')) return `🔗 跳至 Table (${pg})`;
      if (d.startsWith('figure.')) return `🔗 跳至 Figure (${pg})`;
      if (d.startsWith('cite.')) return `🔗 跳至参考文献 ${d.slice(5)} (${pg})`;
      return `🔗 跳至第 ${lnk.p} 页`;
    }

    function updateBackJumpBtn() {
      if (!backJumpBtn) return;
      if (jumpHistory.length > 0) {
        const last = jumpHistory[jumpHistory.length - 1];
        backJumpBtn.disabled = false;
        backJumpBtn.classList.add('active');
        backJumpBtn.textContent = `↩ 返回 P${last.page}`;
        backJumpBtn.title = `返回第 ${last.page} 页原位置 (Alt+←，共 ${jumpHistory.length} 步历史)`;
      } else {
        backJumpBtn.disabled = true;
        backJumpBtn.classList.remove('active');
        backJumpBtn.textContent = '↩ 返回';
        backJumpBtn.title = '返回跳转前的位置 (Alt+←)';
      }
    }

    function pushJumpHistory() {
      jumpHistory.push({
        scrollRatioY: viewer.scrollHeight > 0 ? viewer.scrollTop / viewer.scrollHeight : 0,
        scrollRatioX: viewer.scrollWidth > 0 ? viewer.scrollLeft / viewer.scrollWidth : 0,
        page: currentPage,
        zhScroll: zhList ? zhList.scrollTop : 0,
        selectedZhId,
        activeSent: activeSent ? {
          itemId: activeSent.itemId,
          zhIndices: [...activeSent.zhIndices],
          enIndices: [...activeSent.enIndices],
        } : null,
      });
      if (jumpHistory.length > 30) jumpHistory.shift();
      updateBackJumpBtn();
    }

    function flashLinkTarget(pageNum, nx, ny) {
      const pageCard = viewer.querySelector(`.page-card[data-page="${pageNum}"]`);
      if (!pageCard) return;
      const ov = pageCard.querySelector('.page-overlay');
      if (!ov) return;
      const { flashLayer } = ensureOverlayLayers(ov);
      const ring = document.createElement('div');
      ring.className = 'pdf-link-target-ring';
      ring.style.left = (Math.max(0.03, Math.min(0.97, nx || 0.12)) * 100).toFixed(3) + '%';
      ring.style.top = (Math.max(0.03, Math.min(0.97, ny || 0.08)) * 100).toFixed(3) + '%';
      flashLayer.appendChild(ring);
      setTimeout(() => { ring.remove(); }, 1350);
    }

    function jumpToPdfLink(lnk) {
      if (!lnk) return;
      if (lnk.t === 'uri' && lnk.u) {
        if (IS_MCP_APP) {
          if (MCP_BRIDGE && /^https?:\/\//i.test(lnk.u)) {
            MCP_BRIDGE.openLink({ url: lnk.u }).then(res => {
              if (!res || !res.ok) showToast(`链接地址：${lnk.u}`);
            }).catch(() => showToast(`链接地址：${lnk.u}`));
          } else {
            showToast(`外部链接：${lnk.u}`);
          }
          return;
        }
        if (/^https?:\/\//i.test(lnk.u)) {
          window.open(lnk.u, '_blank', 'noopener,noreferrer');
        } else {
          showToast(`已拦截非 HTTP(S) 外部链接：${lnk.u}`);
        }
        return;
      }
      if (lnk.t !== 'goto' || !lnk.p) return;
      pushJumpHistory();
      const targetPage = Math.max(1, Math.min(currentMeta ? currentMeta.page_count : lnk.p, Number(lnk.p)));
      const pageCard = viewer.querySelector(`.page-card[data-page="${targetPage}"]`);
      suppressAutoFollowBriefly(750);
      viewerScrollLockSeq += 1;
      currentPage = targetPage;
      pageInput.value = targetPage;
      if (pageCard) {
        ensureMcpPageLoaded(targetPage, 8);
        const cardRect = pageCard.getBoundingClientRect();
        const vRect = viewer.getBoundingClientRect();
        const cardTopInViewer = cardRect.top - vRect.top + viewer.scrollTop;
        const cardLeftInViewer = cardRect.left - vRect.left + viewer.scrollLeft;
        const destY = cardTopInViewer + (lnk.y || 0) * pageCard.clientHeight - Math.max(36, viewer.clientHeight * 0.12);
        const destX = viewer.scrollWidth > viewer.clientWidth + 4
          ? Math.max(0, cardLeftInViewer + (lnk.x || 0) * pageCard.clientWidth - viewer.clientWidth * 0.18)
          : 0;
        viewer.scrollTo({ left: destX, top: Math.max(0, destY), behavior: 'smooth' });
        flashLinkTarget(targetPage, lnk.x, lnk.y);
      } else {
        jumpToPage(targetPage);
      }
      highlightZhCards(true);
      showToast(formatPdfLinkLabel(lnk) + '（点「↩ 返回」或按 Alt+← 可回到原处）');
    }

    function goBackJump() {
      if (!jumpHistory.length) return;
      const prev = jumpHistory.pop();
      updateBackJumpBtn();
      suppressAutoFollowBriefly(750);
      viewerScrollLockSeq += 1;
      const maxPage = currentMeta ? currentMeta.page_count : prev.page;
      const safePage = Math.max(1, Math.min(maxPage || 1, Number(prev.page) || 1));
      currentPage = safePage;
      pageInput.value = safePage;
      ensureMcpPageLoaded(safePage, 8);
      selectedZhId = prev.selectedZhId;
      activeSent = prev.activeSent;
      const targetTop = Math.round((prev.scrollRatioY || 0) * viewer.scrollHeight);
      const targetLeft = Math.round((prev.scrollRatioX || 0) * viewer.scrollWidth);
      viewer.scrollTo({ left: targetLeft, top: targetTop, behavior: 'smooth' });
      renderPdfOverlays();
      highlightZhCards(false);
      updateZhSentenceClasses();
      if (zhList && typeof prev.zhScroll === 'number') {
        zhList.scrollTo({ top: prev.zhScroll, behavior: 'smooth' });
      }
      showToast(`已返回第 ${safePage} 页原位置`);
    }

    function renderPdfLinkHoverOverlay() {
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { linkLayer } = ensureOverlayLayers(ov);
        linkLayer.innerHTML = '';
        if (hoveredPdfLink && hoveredPdfLink.page === pg && hoveredPdfLink.link) {
          const [x0, y0, x1, y1] = hoveredPdfLink.link.r;
          const box = document.createElement('div');
          box.className = 'pdf-link-hover-box';
          box.style.left = (Math.max(0, x0 - 0.0015) * 100).toFixed(3) + '%';
          box.style.top = (Math.max(0, y0 - 0.001) * 100).toFixed(3) + '%';
          box.style.width = (Math.min(1, x1 - x0 + 0.003) * 100).toFixed(3) + '%';
          box.style.height = (Math.min(1, y1 - y0 + 0.002) * 100).toFixed(3) + '%';
          linkLayer.appendChild(box);
        }
      });
    }

    function hexToRgba(hex, alpha = 0.14) {
      const s = String(hex || '').trim().replace(/^#/, '');
      let r = 106, g = 161, b = 255;
      if (/^[0-9a-fA-F]{6}$/.test(s)) {
        r = parseInt(s.slice(0, 2), 16);
        g = parseInt(s.slice(2, 4), 16);
        b = parseInt(s.slice(4, 6), 16);
      } else if (/^[0-9a-fA-F]{3}$/.test(s)) {
        r = parseInt(s[0] + s[0], 16);
        g = parseInt(s[1] + s[1], 16);
        b = parseInt(s[2] + s[2], 16);
      }
      return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }

    function parseItemLineRange(linesVal) {
      if (Array.isArray(linesVal) && linesVal.length >= 2) {
        const s = Number(linesVal[0]) || 0;
        const e = Number(linesVal[1]) || s;
        return s > 0 ? { file: null, start: Math.min(s, e), end: Math.max(s, e) } : null;
      }
      const raw = String(linesVal || '').trim();
      if (!raw) return null;
      let file = null;
      let rest = raw;
      const colonIdx = raw.indexOf(':');
      if (colonIdx > 0 && /\.tex$/i.test(raw.slice(0, colonIdx).trim())) {
        file = raw.slice(0, colonIdx).trim().replace(/\\/g, '/');
        rest = raw.slice(colonIdx + 1).trim();
      }
      const m = rest.match(/L?(\d+)(?:\s*[-–—~]\s*L?(\d+))?/i);
      if (!m) return null;
      const s = Number(m[1]) || 0;
      const e = Number(m[2] || m[1]) || s;
      return s > 0 ? { file, start: Math.min(s, e), end: Math.max(s, e) } : null;
    }

    function getAuthorLineMapForFile(fileHint) {
      const files = authorEditsState.files || {};
      const keys = Object.keys(files);
      if (!keys.length) return { rel: '', map: null };
      const norm = String(fileHint || '').trim().replace(/\\/g, '/').replace(/^\.\//, '');
      if (norm && files[norm]) return { rel: norm, map: files[norm] };
      const base = norm ? norm.split('/').pop() : '';
      if (base) {
        if (files[base]) return { rel: base, map: files[base] };
        const matched = keys.find(k => k.split('/').pop() === base);
        if (matched) return { rel: matched, map: files[matched] };
      }
      if (!norm && keys.length === 1) return { rel: keys[0], map: files[keys[0]] };
      return { rel: norm, map: null };
    }

    function getAuthorAttributionForItem(item) {
      if (!authorEditsState.enabled || !item) return [];
      const parsed = parseItemLineRange(item.lines);
      const activeRel = (currentTex && (currentTex.tex_rel || currentTex.tex)) || '';
      const fileHint = item.tex_rel || item.tex_file || (parsed && parsed.file) || (currentZh && currentZh.tex) || activeRel || '';
      let s = 0, e = 0;
      const sp = currentTex && currentTex.spans && currentTex.spans[item.id];
      const sameAsActive = !item.tex_rel || !activeRel || item.tex_rel === activeRel || item.tex_rel.split('/').pop() === activeRel.split('/').pop();
      if (sameAsActive && Array.isArray(sp) && sp.length >= 2) {
        s = Number(sp[0]) || 0;
        e = Number(sp[1]) || s;
      } else if (parsed) {
        s = parsed.start;
        e = parsed.end;
      }
      if (s <= 0 || e < s) return [];
      const { rel, map } = getAuthorLineMapForFile(fileHint);
      if (!map) return [];
      const byUser = new Map();
      for (let ln = s; ln <= e; ln++) {
        const ent = map[String(ln)];
        if (!ent || !ent.user) continue;
        const u = String(ent.user);
        let rec = byUser.get(u);
        if (!rec) {
          rec = { user: u, color: ent.color || '#6aa1ff', count: 0, firstLine: ln, file: rel || fileHint };
          byUser.set(u, rec);
        }
        rec.count += 1;
      }
      return Array.from(byUser.values()).sort((a, b) => (b.count - a.count) || a.user.localeCompare(b.user));
    }

    function applyAuthorEditsPayload(data) {
      if (!data || typeof data !== 'object') return;
      if (data.source) authorEditsState.source = String(data.source);
      if (typeof data.updatedAt === 'string') authorEditsState.updatedAt = data.updatedAt;
      authorEditsState.authors = Array.isArray(data.authors) ? data.authors : [];
      authorEditsState.files = (data.files && typeof data.files === 'object') ? data.files : {};
      refreshAuthorAttributionViews();
    }

    function resetAuthorEditsForPaperSwitch() {
      authorEditsState.authors = [];
      authorEditsState.files = {};
      authorEditsState.jumpCursors = {};
      authorEditsState.source = 'collab';
      authorEditsState.updatedAt = '';
      refreshAuthorAttributionViews();
    }

    function refreshAuthorAttributionViews() {
      if (authorColorBtn) authorColorBtn.classList.toggle('active', Boolean(authorEditsState.enabled));
      renderAuthorLegendBar();
      renderPdfAuthorOverlays();
      const typingInCard = Boolean(
        inlineCardEdit
        && document.activeElement
        && document.activeElement.closest
        && document.activeElement.closest('.inline-tex-editor')
      );
      if (!typingInCard) {
        renderZhPane(true);
      }
      scheduleRenderTexGutter(30);
      scheduleRenderTexHighlight(25);
    }

    async function loadAuthorEdits(action = 'get', silent = false) {
      if (authorEditsState.loading && silent) return null;
      const act = String(action || 'get').trim().toLowerCase();
      authorEditsState.loading = true;
      try {
        let data = null;
        if (typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase && (act === 'get' || act === 'clear')) {
          if (act === 'get') {
            data = await collabProxyRequest(collabState.apiBase + '/edits', { method: 'GET', timeout: 8 });
          } else {
            data = await collabProxyRequest(collabState.apiBase + '/edits', { method: 'POST', payload: { action: 'clear' }, timeout: 8 });
          }
        } else if (IS_MCP_APP) {
          if (!MCP_BRIDGE || (!currentPdfPath && !currentFile)) return null;
          data = await MCP_BRIDGE.callTool(
            'app_edits',
            {
              action: act,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            act === 'git_blame' ? 9 : 4,
          );
        } else {
          if (act === 'clear') {
            const resp = await fetch('/api/edits', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
              body: JSON.stringify({ file: currentFile, action: 'clear' }),
            });
            data = await resp.json();
          } else {
            const qs = `?action=${encodeURIComponent(act)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
            const resp = await fetch('/api/edits' + qs, { cache: 'no-store' });
            if (resp.ok) data = await resp.json();
          }
        }
        if (data && data.ok !== false) {
          applyAuthorEditsPayload(data);
          if (!silent) {
            if (act === 'git_blame') {
              const cnt = (data.authors || []).length;
              showToast(cnt > 0 ? `🎨 已按 Git 作者分色（共 ${cnt} 位作者）` : '未检测到已提交的 .tex 作者记录');
            } else if (act === 'clear') {
              showToast('🧹 已清空本轮多人改动分色记录');
            }
          }
        } else if (!silent && data && data.error) {
          showToast('改动着色提示: ' + data.error);
        }
        return data;
      } catch (e) {
        if (!silent) showToast('加载多人改动分色失败: ' + (e?.message || e));
        return null;
      } finally {
        authorEditsState.loading = false;
      }
    }

    function collectAuthorEditHunks(userName) {
      const hunks = [];
      const files = authorEditsState.files || {};
      const fileKeys = Object.keys(files).sort();
      for (const rel of fileKeys) {
        const lmap = files[rel] || {};
        const lines = [];
        for (const [k, ent] of Object.entries(lmap)) {
          if (ent && ent.user === userName) {
            const ln = Number(k);
            if (ln > 0) lines.push(ln);
          }
        }
        lines.sort((a, b) => a - b);
        for (const ln of lines) {
          const prev = hunks[hunks.length - 1];
          if (prev && prev.file === rel && ln <= prev.end + 1) {
            prev.end = ln;
          } else {
            hunks.push({ file: rel, start: ln, end: ln });
          }
        }
      }
      return hunks;
    }

    async function jumpToAuthorLocation(userName, file, startLine, endLine = startLine, openTexIfHidden = false) {
      let hitItem = null;
      if (currentZh && Array.isArray(currentZh.items)) {
        const fileBase = String(file || '').split('/').pop();
        for (const it of currentZh.items) {
          const itFile = String(it.tex_rel || it.tex_file || currentZh.tex || '').split('/').pop();
          if (fileBase && itFile && itFile !== fileBase) continue;
          const rng = parseItemLineRange(it.lines);
          const sp = currentTex && currentTex.spans && currentTex.spans[it.id];
          const s = (Array.isArray(sp) && sp.length >= 2) ? Number(sp[0]) : (rng ? rng.start : 0);
          const e = (Array.isArray(sp) && sp.length >= 2) ? Number(sp[1]) : (rng ? rng.end : 0);
          if (s > 0 && e >= startLine && s <= endLine) {
            hitItem = it;
            break;
          }
        }
      }
      if (hitItem) {
        selectedZhId = hitItem.id;
        highlightZhCards(true);
        jumpToPdfItem(hitItem.id, hitItem.page);
      }
      const needTex = openTexIfHidden || isTexPaneVisible() || !hitItem;
      if (needTex) {
        if (!isTexPaneVisible()) {
          await setRightPaneMode('tex', hitItem ? hitItem.id : null, false);
        }
        const curRel = (currentTex && (currentTex.tex_rel || currentTex.tex)) || '';
        if (file && curRel !== file && curRel.split('/').pop() !== file.split('/').pop()) {
          await loadTex(false, false, file);
        }
        jumpToTexLine(startLine, endLine, hitItem ? hitItem.id : null, false);
      }
    }

    async function jumpToNextAuthorEdit(userName) {
      const hunks = collectAuthorEditHunks(userName);
      if (!hunks.length) {
        showToast(`未找到 ${userName} 的改动行`);
        return;
      }
      const cur = Number(authorEditsState.jumpCursors[userName] ?? -1);
      const nextIdx = (cur + 1) % hunks.length;
      authorEditsState.jumpCursors[userName] = nextIdx;
      const target = hunks[nextIdx];
      await jumpToAuthorLocation(userName, target.file, target.start, target.end, false);
      const lnTxt = target.end > target.start ? `L${target.start}-L${target.end}` : `L${target.start}`;
      showToast(`🎨 ${userName} · ${target.file}:${lnTxt}（第 ${nextIdx + 1}/${hunks.length} 处改动）`);
    }

    function renderAuthorLegendBar() {
      if (!authorLegendBar || !authorLegendChips) return;
      const authors = authorEditsState.authors || [];
      const shouldShow = Boolean(authorEditsState.enabled && (authors.length > 0 || authorEditsState.pinned));
      authorLegendBar.classList.toggle('open', shouldShow);
      if (authorModeCollabBtn) authorModeCollabBtn.classList.toggle('active', authorEditsState.source !== 'git_blame');
      if (authorModeGitBtn) authorModeGitBtn.classList.toggle('active', authorEditsState.source === 'git_blame');
      if (authorClearBtn) authorClearBtn.style.display = authorEditsState.source === 'git_blame' ? 'none' : '';
      if (authorLegendTitle) {
        authorLegendTitle.textContent = authorEditsState.source === 'git_blame'
          ? '🎨 Git 作者分色'
          : '🎨 多人改动分色';
      }
      authorLegendChips.textContent = '';
      if (!authors.length) {
        const empty = document.createElement('span');
        empty.className = 'muted';
        empty.style.fontSize = '10.5px';
        empty.textContent = authorEditsState.source === 'git_blame'
          ? '未检测到 Git 提交记录'
          : '暂无协同改动记录（协同编辑/合并草稿将自动按人着色，或点击右侧「⎇ 按Git作者」）';
        authorLegendChips.appendChild(empty);
        return;
      }
      for (const a of authors) {
        const btn = document.createElement('button');
        btn.type = 'button';
        btn.className = 'author-chip';
        btn.style.borderColor = hexToRgba(a.color, 0.55);
        btn.style.background = hexToRgba(a.color, 0.13);
        btn.title = `点击循环跳转到 ${a.user} 修改过的 ${a.lineCount} 行位置`;
        const dot = document.createElement('span');
        dot.className = 'author-dot';
        dot.style.background = a.color || '#6aa1ff';
        const lbl = document.createElement('span');
        lbl.textContent = `${a.user} (${a.lineCount}行)`;
        btn.appendChild(dot);
        btn.appendChild(lbl);
        btn.addEventListener('click', () => jumpToNextAuthorEdit(a.user));
        authorLegendChips.appendChild(btn);
      }
    }

    function ensureOverlayLayers(ov) {
      let flashLayer = ov.querySelector('.ov-flash');
      if (!flashLayer) {
        const authorLayer = document.createElement('div');
        authorLayer.className = 'ov-author';
        const lockLayer = document.createElement('div');
        lockLayer.className = 'ov-lock';
        flashLayer = document.createElement('div');
        flashLayer.className = 'ov-flash';
        const hoverLayer = document.createElement('div');
        hoverLayer.className = 'ov-hover';
        const activeLayer = document.createElement('div');
        activeLayer.className = 'ov-active';
        const commentLayer = document.createElement('div');
        commentLayer.className = 'ov-comment';
        const linkLayer = document.createElement('div');
        linkLayer.className = 'ov-link';
        ov.appendChild(authorLayer);
        ov.appendChild(lockLayer);
        ov.appendChild(flashLayer);
        ov.appendChild(hoverLayer);
        ov.appendChild(activeLayer);
        ov.appendChild(commentLayer);
        ov.appendChild(linkLayer);
      }
      return {
        authorLayer: ov.querySelector('.ov-author'),
        lockLayer: ov.querySelector('.ov-lock'),
        flashLayer: ov.querySelector('.ov-flash'),
        hoverLayer: ov.querySelector('.ov-hover'),
        activeLayer: ov.querySelector('.ov-active'),
        commentLayer: ov.querySelector('.ov-comment'),
        linkLayer: ov.querySelector('.ov-link'),
      };
    }

    function renderPdfAuthorOverlays() {
      const hasAny = Boolean(authorEditsState.enabled && (authorEditsState.authors || []).length > 0);
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { authorLayer } = ensureOverlayLayers(ov);
        if (!authorLayer) return;
        authorLayer.textContent = '';
        if (!hasAny) return;
        const regs = regionsByPage[pg] || [];
        regs.forEach(r => {
          const item = itemById[r.id];
          if (!item) return;
          const attrs = getAuthorAttributionForItem(item);
          if (!attrs.length) return;
          const primary = attrs[0];
          const wash = document.createElement('div');
          wash.className = 'pdf-author-wash';
          wash.style.left = (r.rect[0] * 100) + '%';
          wash.style.top = (r.rect[1] * 100) + '%';
          wash.style.width = ((r.rect[2] - r.rect[0]) * 100) + '%';
          wash.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
          wash.style.background = hexToRgba(primary.color, 0.11);
          authorLayer.appendChild(wash);

          const bar = document.createElement('div');
          bar.className = 'pdf-author-bar';
          bar.style.left = `max(2px, calc(${(r.rect[0] * 100).toFixed(3)}% - 8px))`;
          bar.style.top = (r.rect[1] * 100) + '%';
          bar.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
          if (attrs.length === 1) {
            bar.style.background = primary.color;
          } else {
            const stops = attrs.slice(0, 4).map((a, idx, arr) => {
              const p0 = Math.round((idx / arr.length) * 100);
              const p1 = Math.round(((idx + 1) / arr.length) * 100);
              return `${a.color} ${p0}% ${p1}%`;
            });
            bar.style.background = `linear-gradient(to bottom, ${stops.join(', ')})`;
          }
          const summary = attrs.map(a => `● ${a.user} (${a.count}行)`).join(' · ');
          bar.title = `${summary} · 点击跳源码定位`;
          bar.addEventListener('click', (ev) => {
            ev.stopPropagation();
            jumpToAuthorLocation(primary.user, primary.file, primary.firstLine, primary.firstLine, true);
          });
          authorLayer.appendChild(bar);
        });
      });
    }

    function renderPdfLockOverlays() {
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { lockLayer } = ensureOverlayLayers(ov);
        lockLayer.innerHTML = '';
        if (!showPdfLockMarks || lockedSet.size === 0) return;
        const regs = regionsByPage[pg] || [];
        regs.forEach(r => {
          if (!lockedSet.has(r.id)) return;
          const rail = document.createElement('div');
          rail.className = 'pdf-lock-rail';
          rail.style.left = `max(0px, calc(${(r.rect[0] * 100).toFixed(3)}% - 3px))`;
          rail.style.top = (r.rect[1] * 100) + '%';
          rail.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
          lockLayer.appendChild(rail);
        });
      });
    }

    function flashPdfBlock(itemId) {
      if (flashTimer) clearTimeout(flashTimer);
      flashingItemId = itemId;
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { flashLayer } = ensureOverlayLayers(ov);
        flashLayer.innerHTML = '';
        if (itemId && regionsById[itemId]) {
          regionsById[itemId].forEach(r => {
            if (r.page !== pg) return;
            const box = document.createElement('div');
            box.className = 'pdf-flash-box';
            box.style.left = (r.rect[0] * 100) + '%';
            box.style.top = (r.rect[1] * 100) + '%';
            box.style.width = ((r.rect[2] - r.rect[0]) * 100) + '%';
            box.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
            flashLayer.appendChild(box);
          });
        }
      });
      flashTimer = setTimeout(() => {
        flashingItemId = null;
        viewer.querySelectorAll('.page-overlay .ov-flash').forEach(el => { el.innerHTML = ''; });
      }, 1150);
    }

    function renderPdfHoverOverlays() {
      const hoverRects = (hoverSent && hoverSent.enIndices.length) ? getEnRectsFor(hoverSent.itemId, hoverSent.enIndices) : [];
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { hoverLayer } = ensureOverlayLayers(ov);
        hoverLayer.innerHTML = '';
        hoverRects.forEach(rp => {
          if (rp.page !== pg) return;
          const sbox = document.createElement('div');
          sbox.className = 'pdf-sent-hover-box';
          sbox.style.left = (rp.rect[0] * 100) + '%';
          sbox.style.top = (rp.rect[1] * 100) + '%';
          sbox.style.width = ((rp.rect[2] - rp.rect[0]) * 100) + '%';
          sbox.style.height = ((rp.rect[3] - rp.rect[1]) * 100) + '%';
          hoverLayer.appendChild(sbox);
        });
      });
    }

    function renderPdfActiveOverlays() {
      const hasActiveSent = !!(activeSent && activeSent.itemId === selectedZhId && activeSent.enIndices.length);
      const activeRects = hasActiveSent ? getEnRectsFor(activeSent.itemId, activeSent.enIndices) : [];
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { activeLayer } = ensureOverlayLayers(ov);
        activeLayer.innerHTML = '';
        activeRects.forEach(rp => {
          if (rp.page !== pg) return;
          const sbox = document.createElement('div');
          sbox.className = 'pdf-sent-hl-box';
          sbox.style.left = (rp.rect[0] * 100) + '%';
          sbox.style.top = (rp.rect[1] * 100) + '%';
          sbox.style.width = ((rp.rect[2] - rp.rect[0]) * 100) + '%';
          sbox.style.height = ((rp.rect[3] - rp.rect[1]) * 100) + '%';
          activeLayer.appendChild(sbox);
        });
      });
    }

    function findMatchingEnSentIndices(item, quoteText) {
      if (!item || !quoteText || !item.sent_map || !Array.isArray(item.sent_map.en_sents)) return [];
      const norm = (s) => String(s || '').toLowerCase().replace(/[^a-z0-9\u4e00-\u9fff]+/g, ' ').trim();
      const qNorm = norm(quoteText);
      if (qNorm.length < 10) return [];
      const sents = item.sent_map.en_sents;
      const hits = [];
      for (let i = 0; i < sents.length; i++) {
        const sNorm = norm(sents[i] && sents[i].text);
        if (!sNorm) continue;
        if (sNorm.includes(qNorm) || (sNorm.length >= 16 && qNorm.includes(sNorm))) {
          hits.push(i);
        }
      }
      if (hits.length) return hits;
      const qWords = new Set(qNorm.split(' ').filter(w => w.length >= 3));
      if (qWords.size < 3) return [];
      let bestIdx = -1;
      let bestScore = 0;
      for (let i = 0; i < sents.length; i++) {
        const sWords = norm(sents[i] && sents[i].text).split(' ').filter(w => w.length >= 3);
        if (!sWords.length) continue;
        let overlap = 0;
        for (const w of sWords) {
          if (qWords.has(w)) overlap += 1;
        }
        const score = overlap / Math.min(qWords.size, sWords.length);
        if (score > bestScore) {
          bestScore = score;
          bestIdx = i;
        }
      }
      return (bestIdx >= 0 && bestScore >= 0.55) ? [bestIdx] : [];
    }

    function renderPdfCommentOverlays() {
      const threads = (commentsData && Array.isArray(commentsData.threads)) ? commentsData.threads : [];
      const openByItem = new Map();
      for (const t of threads) {
        if (!t || t.status === 'resolved' || !t.item_id) continue;
        if (!openByItem.has(t.item_id)) openByItem.set(t.item_id, []);
        openByItem.get(t.item_id).push(t);
      }
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pg = Number(card.dataset.page);
        const ov = card.querySelector('.page-overlay');
        if (!ov) return;
        const { commentLayer } = ensureOverlayLayers(ov);
        if (!commentLayer) return;
        commentLayer.textContent = '';
        if (!openByItem.size) return;

        const regs = regionsByPage[pg] || [];
        const pinnedItems = new Set();
        regs.forEach(r => {
          const list = openByItem.get(r.id);
          if (!list || !list.length) return;
          const it = itemById[r.id];
          const sentIdxSet = new Set();
          if (it) {
            for (const th of list) {
              if (th.quote) {
                for (const idx of findMatchingEnSentIndices(it, th.quote)) sentIdxSet.add(idx);
              }
            }
          }
          if (sentIdxSet.size && !pinnedItems.has(r.id)) {
            const rects = getEnRectsFor(r.id, Array.from(sentIdxSet));
            rects.forEach(rp => {
              if (rp.page !== pg) return;
              const hl = document.createElement('div');
              hl.className = 'pdf-comment-sent-hl';
              hl.style.left = (rp.rect[0] * 100) + '%';
              hl.style.top = (rp.rect[1] * 100) + '%';
              hl.style.width = ((rp.rect[2] - rp.rect[0]) * 100) + '%';
              hl.style.height = ((rp.rect[3] - rp.rect[1]) * 100) + '%';
              commentLayer.appendChild(hl);
            });
          } else if (!sentIdxSet.size) {
            const wash = document.createElement('div');
            wash.className = 'pdf-comment-wash';
            wash.style.left = (r.rect[0] * 100) + '%';
            wash.style.top = (r.rect[1] * 100) + '%';
            wash.style.width = ((r.rect[2] - r.rect[0]) * 100) + '%';
            wash.style.height = ((r.rect[3] - r.rect[1]) * 100) + '%';
            commentLayer.appendChild(wash);
          }

          if (!pinnedItems.has(r.id)) {
            pinnedItems.add(r.id);
            const pin = document.createElement('button');
            pin.type = 'button';
            pin.className = 'pdf-comment-pin';
            pin.textContent = list.length > 1 ? `💬${list.length}` : '💬';
            // Route left-column pins to the outer left margin so they never occlude right-column text or rails
            const isLeftCol = (r.rect[2] < 0.54 && r.rect[0] < 0.35);
            const pinLeftPct = isLeftCol
              ? Math.max(2.0, r.rect[0] * 100 - 2.6)
              : Math.min(97.8, r.rect[2] * 100 + 2.0);
            pin.style.left = pinLeftPct.toFixed(2) + '%';
            pin.style.top = (r.rect[1] * 100) + '%';
            const firstMsg = (list[0].messages && list[0].messages[0]) ? list[0].messages[0] : null;
            const preview = firstMsg ? `${firstMsg.author || 'Author'}: ${String(firstMsg.text || '').slice(0, 72)}` : '';
            pin.title = `${list.length} 条未解决批注 (${r.id})${preview ? '\n' + preview : ''}\n点击查看右侧批注`;
            pin.addEventListener('click', (ev) => {
              ev.stopPropagation();
              focusCommentThreadFromPdf(list[0].id, r.id);
            });
            commentLayer.appendChild(pin);
          }
        });
      });
    }

    function renderPdfOverlays() {
      renderPdfLockOverlays();
      renderPdfAuthorOverlays();
      renderPdfHoverOverlays();
      renderPdfActiveOverlays();
      renderPdfCommentOverlays();
    }

    async function postLockAction(action, ids = [], mode = null) {
      try {
        let data;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) {
            showToast('MCP 桥接未就绪，暂无法更新锁定');
            return;
          }
          const toolArgs = {
            action,
            ids,
            file: currentFile || undefined,
            pdf_path: currentPdfPath || undefined,
            zh_path: currentZhPath || undefined,
          };
          if (mode) toolArgs.mode = mode;
          data = await MCP_BRIDGE.callTool('app_update_locks', toolArgs, 10);
          if (!data || data.error) {
            showToast('锁定更新失败: ' + (data?.error || 'unknown error'));
            return;
          }
        } else {
          const payload = { file: currentFile, action, ids };
          if (mode) payload.mode = mode;
          const res = await fetch('/api/locks', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: JSON.stringify(payload),
          });
          data = await res.json();
          if (!res.ok || data.error) {
            showToast('锁定更新失败: ' + (data.error || res.status));
            return;
          }
        }
        lockedSet = new Set(data.locked_ids || []);
        lockMode = data.mode === 'force_ask' ? 'force_ask' : 'deny';
        if (currentZh) {
          currentZh.locked_ids = data.locked_ids || [];
          currentZh.lock_mode = lockMode;
          currentZh.mode = lockMode;
          currentZh.locks_mtime = data.locks_mtime || Date.now() / 1000;
          (currentZh.items || []).forEach(it => { it.locked = lockedSet.has(it.id); });
        }
        renderLockControls();
        renderZhPane(true);
        renderPdfLockOverlays();
        const unmatched = Array.isArray(data.unmatched) ? data.unmatched : [];
        const warnings = Array.isArray(data.warnings) ? data.warnings : [];
        if (action === 'set_mode') {
          showToast(lockMode === 'deny' ? '已切换为：硬锁禁改模式（Agent 绝对无法修改锁定段）' : '已切换为：强询问模式（Agent 碰触锁定段时强制弹窗确认）');
        } else if (warnings.length > 0) {
          showToast(warnings[0]);
        } else if (unmatched.length > 0) {
          showToast(`未能在 .tex 中定位 ${unmatched.join(', ')}（未写入空锁，当前共锁定 ${lockedSet.size} 处）`);
        } else {
          const n = lockedSet.size;
          showToast(`已更新锁定状态（当前共锁定 ${n} 处）`);
        }
      } catch (e) {
        console.error(e);
        showToast('锁定请求异常: ' + (e?.message || ''));
      }
    }

    function renderLockControls() {
      const nLocked = lockedSet.size;
      if (lockMenuBtn) {
        lockMenuBtn.textContent = `🔒 锁定管理 (${nLocked}) ▾`;
        lockMenuBtn.classList.toggle('active', nLocked > 0);
      }
      if (filterLockedBtn) {
        filterLockedBtn.textContent = `仅已锁 (${nLocked})`;
      }
      if (lockModeStatus) {
        lockModeStatus.textContent = lockMode === 'deny' ? '硬锁禁改' : '弹窗确认';
      }
      if (lockModeDenyBtn) lockModeDenyBtn.classList.toggle('active', lockMode === 'deny');
      if (lockModeAskBtn) lockModeAskBtn.classList.toggle('active', lockMode === 'force_ask');
      if (pdfLockMarkBtn) pdfLockMarkBtn.classList.toggle('active', showPdfLockMarks);

      if (!lockSecList) return;
      if (!currentZh || !currentZh.available) {
        lockSecList.textContent = '';
        return;
      }
      const groups = [];
      const gMap = {};
      (currentZh.items || []).forEach(it => {
        const g = it.section_group || '其他';
        if (!gMap[g]) {
          gMap[g] = [];
          groups.push(g);
        }
        gMap[g].push(it.id);
      });
      lockSecList.innerHTML = '';
      groups.forEach(g => {
        const ids = gMap[g];
        const cnt = ids.filter(id => lockedSet.has(id)).length;
        const allLocked = cnt === ids.length && ids.length > 0;
        const row = document.createElement('div');
        row.className = 'lock-sec-row';
        const left = document.createElement('div');
        left.innerHTML = `<span class="sec-name"></span><span class="sec-cnt">${cnt}/${ids.length}</span>`;
        left.querySelector('.sec-name').textContent = g;
        const btn = document.createElement('button');
        btn.className = allLocked ? 'all-locked' : '';
        btn.textContent = allLocked ? '🔓 解锁整节' : '🔒 锁整节';
        btn.onclick = (e) => {
          e.stopPropagation();
          postLockAction(allLocked ? 'unlock' : 'lock', ids);
        };
        row.appendChild(left);
        row.appendChild(btn);
        lockSecList.appendChild(row);
      });
    }

    function updateZhSentenceClasses() {
      zhList.querySelectorAll('.zh-card').forEach(card => {
        const cid = card.dataset.id;
        const it = itemById[cid];
        const prevEl = card.querySelector('.zh-en-preview');
        const isActCard = activeSent && activeSent.itemId === cid && activeSent.enIndices.length > 0;
        const isHovCard = hoverSent && hoverSent.itemId === cid && hoverSent.enIndices.length > 0;

        if (prevEl && it) {
          if (isActCard && it.sent_map && Array.isArray(it.sent_map.en_sents)) {
            const enTxt = activeSent.enIndices
              .map(i => it.sent_map.en_sents[i]?.text || '')
              .filter(Boolean)
              .join(' ');
            if (enTxt && prevEl.textContent !== enTxt) {
              prevEl.textContent = enTxt;
            }
            prevEl.classList.add('is-sent-preview');
          } else {
            const defTxt = it.en_preview || '';
            if (prevEl.textContent !== defTxt) {
              prevEl.textContent = defTxt;
            }
            prevEl.classList.remove('is-sent-preview');
          }
        }

        card.querySelectorAll('.zh-sent').forEach(sp => {
          const sIdx = Number(sp.dataset.sidx);
          const isAct = isActCard && activeSent.zhIndices.includes(sIdx);
          const isHov = !isAct && isHovCard && hoverSent.zhIndices.includes(sIdx);
          sp.classList.toggle('is-active', !!isAct);
          sp.classList.toggle('is-hover', !!isHov);
        });
      });
    }

    function jumpToPdfRects(rects, fallbackItemId, fallbackPage) {
      if (!rects || !rects.length) {
        jumpToPdfItem(fallbackItemId, fallbackPage);
        return;
      }
      const primary = rects[0];
      const pageCard = viewer.querySelector(`.page-card[data-page="${primary.page}"]`);
      if (!pageCard) {
        jumpToPage(primary.page);
        renderPdfOverlays();
        return;
      }
      suppressAutoFollowBriefly(750);
      viewerScrollLockSeq += 1;
      currentPage = primary.page;
      pageInput.value = primary.page;
      ensureMcpPageLoaded(primary.page, 8);
      const cardRect = pageCard.getBoundingClientRect();
      const vRect = viewer.getBoundingClientRect();
      const cardTopInViewer = cardRect.top - vRect.top + viewer.scrollTop;
      const cardLeftInViewer = cardRect.left - vRect.left + viewer.scrollLeft;

      const sentTopPx = cardTopInViewer + primary.rect[1] * pageCard.clientHeight;
      const sentBotPx = cardTopInViewer + primary.rect[3] * pageCard.clientHeight;
      const visTop = viewer.scrollTop + 48;
      const visBot = viewer.scrollTop + viewer.clientHeight - 48;

      let targetY = viewer.scrollTop;
      if (sentTopPx < visTop || sentBotPx > visBot) {
        targetY = Math.max(0, sentTopPx - viewer.clientHeight * 0.30);
      }

      const midX = cardLeftInViewer + ((primary.rect[0] + primary.rect[2]) / 2) * pageCard.clientWidth;
      const targetX = viewer.scrollWidth > viewer.clientWidth + 4 ? Math.max(0, midX - viewer.clientWidth / 2) : 0;
      viewer.scrollTo({ left: targetX, top: targetY, behavior: 'smooth' });
      renderPdfOverlays();
    }

    function jumpToZhItem(itemId, flash = true) {
      const item = itemById[itemId];
      if (!item) return;
      selectedZhId = itemId;

      if (!zhVisible) {
        zhVisible = true;
        applyLayoutState();
      }

      let needRerender = false;
      if (zhFilterInput.value.trim()) {
        zhFilterInput.value = '';
        needRerender = true;
      }
      if (zhFilterMode === 'todo' && !item.is_todo) {
        zhFilterMode = 'all';
        safeStorageSet('paper_zh_filter', 'all');
        scheduleSaveUiState();
        needRerender = true;
      } else if (zhFilterMode === 'locked' && !lockedSet.has(item.id)) {
        zhFilterMode = 'all';
        safeStorageSet('paper_zh_filter', 'all');
        scheduleSaveUiState();
        needRerender = true;
      } else if (zhFilterMode === 'page' && !itemMatchesPage(item, currentPage)) {
        zhFilterMode = 'all';
        safeStorageSet('paper_zh_filter', 'all');
        scheduleSaveUiState();
        needRerender = true;
      }

      if (needRerender) {
        renderZhPane(false);
      } else {
        highlightZhCards(false);
      }

      renderPdfOverlays();

      requestAnimationFrame(() => {
        const card = zhList.querySelector(`.zh-card[data-id="${CSS.escape(itemId)}"]`);
        if (card) {
          scrollChildIntoContainer(zhList, card, 'center', 'smooth');
          if (flash) {
            card.classList.remove('flash-ring');
            void card.offsetWidth;
            card.classList.add('flash-ring');
          }
        }
      });
    }

    function jumpToPdfItem(itemId, fallbackPage) {
      const regs = regionsById[itemId];
      if (!regs || !regs.length) {
        jumpToPage(fallbackPage);
        renderPdfOverlays();
        return;
      }
      const primary = regs[0];
      const pageCard = viewer.querySelector(`.page-card[data-page="${primary.page}"]`);
      if (!pageCard) {
        jumpToPage(primary.page);
        renderPdfOverlays();
        return;
      }
      suppressAutoFollowBriefly(750);
      viewerScrollLockSeq += 1;
      currentPage = primary.page;
      pageInput.value = primary.page;
      ensureMcpPageLoaded(primary.page, 8);
      const cardRect = pageCard.getBoundingClientRect();
      const vRect = viewer.getBoundingClientRect();
      const cardTopInViewer = cardRect.top - vRect.top + viewer.scrollTop;
      const cardLeftInViewer = cardRect.left - vRect.left + viewer.scrollLeft;
      const targetY = cardTopInViewer + primary.rect[1] * pageCard.clientHeight - Math.max(40, viewer.clientHeight * 0.18);
      const midX = cardLeftInViewer + ((primary.rect[0] + primary.rect[2]) / 2) * pageCard.clientWidth;
      const targetX = viewer.scrollWidth > viewer.clientWidth + 4 ? Math.max(0, midX - viewer.clientWidth / 2) : 0;
      viewer.scrollTo({ left: targetX, top: Math.max(0, targetY), behavior: 'smooth' });
      renderPdfOverlays();
    }

    function updateTexStatusHeader() {
      if (texDirtyPill) {
        texDirtyPill.style.display = texDirty ? 'inline-block' : 'none';
      }
      if (texTriDirtyPill) {
        texTriDirtyPill.style.display = texDirty ? 'inline-block' : 'none';
      }
      const collabReadOnly = Boolean(typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit());
      if (texSaveBtn) {
        texSaveBtn.classList.toggle('is-dirty', texDirty);
        texSaveBtn.textContent = texSaving ? '保存中...' : (texConflictPending ? '⚠ 确认覆盖' : (texDirty ? '💾 保存*' : '💾 保存'));
        texSaveBtn.disabled = collabReadOnly || texSaving;
      }
      if (texCompileBtn) {
        texCompileBtn.textContent = texCompiling ? '⏳ 编译中...' : '⚡ 保存并编译';
        texCompileBtn.disabled = collabReadOnly || texCompiling;
      }
      const texStatusText = !currentTex
        ? (texInFlight ? '读取源码中...' : '源码未加载')
        : (!currentTex.available
          ? '未找到 .tex'
          : `${currentTex.tex_rel || currentTex.tex || '.tex'} · ${texDirty ? '未保存' : ('已存 ' + (currentTex.mtime_str || '--:--:--'))}`);
      if (texTriUpdatedAt) {
        texTriUpdatedAt.textContent = texStatusText;
      }
      if (rightPaneMode === 'tex' && zhUpdatedAt) {
        zhUpdatedAt.textContent = texStatusText;
      } else if (isZhPaneVisible() && zhUpdatedAt && currentZh) {
        zhUpdatedAt.textContent = currentZh.available ? `同步 ${currentZh.mtime_str}` : (currentZh.error ? 'JSON 异常' : '未挂载对照');
      }
    }

    function applyLayoutState(persist = true) {
      const isBoth = (rightPaneMode === 'both');
      const isTexSolo = (rightPaneMode === 'tex');
      const isComments = (rightPaneMode === 'comments');
      const isHistory = (rightPaneMode === 'history');
      const showTex = zhVisible && (isTexSolo || isBoth);
      const showZh = zhVisible && (rightPaneMode === 'zh' || isBoth);
      const showComments = zhVisible && isComments;
      const showHistory = zhVisible && isHistory;
      const wasTri = splitContainer.classList.contains('tri-col');

      if (isBoth && zhVisible) {
        if (texControlsRow && texPaneHeader && texControlsRow.parentElement !== texPaneHeader) {
          texPaneHeader.appendChild(texControlsRow);
        }
        if (texViewWrap && texPaneHost && texViewWrap.parentElement !== texPaneHost) {
          texPaneHost.appendChild(texViewWrap);
        }
        if (texPaneHost) texPaneHost.classList.remove('hidden');
        if (splitterTex) splitterTex.classList.remove('hidden');
        splitContainer.classList.add('tri-col');
        if (texPaneHost) texPaneHost.style.flex = `0 0 ${triWidths[0].toFixed(1)}%`;
        zhPane.style.flex = `0 0 ${triWidths[1].toFixed(1)}%`;
        viewer.style.flex = `1 1 ${triWidths[2].toFixed(1)}%`;
      } else {
        if (texControlsRow && zhPaneHeader && texControlsRow.parentElement !== zhPaneHeader) {
          zhPaneHeader.appendChild(texControlsRow);
        }
        if (texViewWrap && texViewWrap.parentElement !== zhPane) {
          zhPane.appendChild(texViewWrap);
        }
        if (texPaneHost) texPaneHost.classList.add('hidden');
        if (splitterTex) splitterTex.classList.add('hidden');
        splitContainer.classList.remove('tri-col');
        if (wasTri) {
          zhPane.style.flex = '0 0 42%';
          viewer.style.flex = '1 1 58%';
        }
      }

      zhPane.classList.toggle('hidden', !zhVisible);
      splitter.classList.toggle('hidden', !zhVisible);
      zhToggleBtn.classList.toggle('active', zhVisible && rightPaneMode === 'zh');
      if (texToggleBtn) texToggleBtn.classList.toggle('active', zhVisible && isTexSolo);
      if (triColBtn) triColBtn.classList.toggle('active', zhVisible && isBoth);
      if (paneTabZhBtn) paneTabZhBtn.classList.toggle('active', rightPaneMode === 'zh');
      if (paneTabTexBtn) paneTabTexBtn.classList.toggle('active', isTexSolo);
      if (paneTabBothBtn) paneTabBothBtn.classList.toggle('active', isBoth);
      if (paneTabCommentsBtn) paneTabCommentsBtn.classList.toggle('active', isComments);
      if (paneTabHistoryBtn) paneTabHistoryBtn.classList.toggle('active', isHistory);
      if (zhControlsRow) zhControlsRow.classList.toggle('hidden', !showZh);
      if (texControlsRow) texControlsRow.classList.toggle('open', showTex);
      if (zhList) zhList.classList.toggle('hidden', !showZh);
      if (zhTipBar) zhTipBar.classList.toggle('hidden', !showZh);
      if (texViewWrap) texViewWrap.classList.toggle('open', showTex);
      if (commentsViewWrap) commentsViewWrap.classList.toggle('open', showComments);
      if (historyViewWrap) historyViewWrap.classList.toggle('open', showHistory);
      if (texWrapBtn) texWrapBtn.classList.toggle('active', texWrap);
      if (texSyntaxBtn) texSyntaxBtn.classList.toggle('active', texSyntaxOn);
      if (texTreeToggleBtn) texTreeToggleBtn.classList.toggle('active', texTreeVisible);
      if (texFileTree) texFileTree.classList.toggle('collapsed', !texTreeVisible);
      if (texEngineSelect && ['auto', 'pdflatex', 'xelatex', 'lualatex'].includes(texEngine)) {
        texEngineSelect.value = texEngine;
      }
      if (texTextarea) texTextarea.classList.toggle('nowrap', !texWrap);
      if (texHighlight) texHighlight.classList.toggle('nowrap', !texWrap);
      updateTexStatusHeader();

      splitContainer.classList.toggle('dir-row', isBoth || splitDir === 'row');
      splitContainer.classList.toggle('dir-col', !isBoth && splitDir === 'col');
      splitDirBtn.textContent = splitDir === 'row' ? '左右分栏' : '上下分栏';
      splitDirBtn.style.display = (zhVisible && !isBoth) ? 'inline-flex' : 'none';
      if (typeof updateBatchReviewUi === 'function') updateBatchReviewUi();

      if (persist) {
        safeStorageSet('paper_zh_visible', zhVisible ? '1' : '0');
        safeStorageSet('paper_right_mode', rightPaneMode);
        safeStorageSet('paper_tex_wrap', texWrap ? '1' : '0');
        safeStorageSet('paper_tex_syntax', texSyntaxOn ? '1' : '0');
        safeStorageSet('paper_tex_tree', texTreeVisible ? '1' : '0');
        safeStorageSet('paper_tex_engine', texEngine);
        safeStorageSet('paper_split_dir', splitDir);
        scheduleSaveUiState();
      }
      requestAnimationFrame(() => {
        if (!flushPendingViewportRestore() && zoomMode === 'fit') {
          applyZoom({ preserveScroll: true, skipIfHidden: true });
        }
        if (showTex) {
          if (!currentTex && !texInFlight && (currentPdfPath || currentFile || !IS_MCP_APP)) {
            loadTex(false, false);
          } else {
            scheduleRenderTexGutter(0);
            scheduleRenderTexHighlight(0);
          }
          if (!projectFilesData && (currentPdfPath || currentFile || !IS_MCP_APP)) {
            loadProjectFiles(false);
          }
        }
        if (showComments && (currentPdfPath || currentFile || !IS_MCP_APP)) {
          loadComments(false);
        }
        if (showHistory && (currentPdfPath || currentFile || !IS_MCP_APP)) {
          loadHistoryTimeline(false);
        }
      });
    }

    async function setRightPaneMode(mode, targetItemId = null, focusEditor = false) {
      let nextMode = ['both', 'tex', 'comments', 'history'].includes(mode) ? mode : 'zh';
      if (nextMode === 'tex' && rightPaneMode === 'both' && targetItemId) {
        nextMode = 'both';
      }
      if (nextMode === 'zh' || nextMode === 'tex') {
        lastTwoColMode = nextMode;
      } else if (nextMode === 'both' && rightPaneMode !== 'both') {
        if (window.innerWidth < 1480 && texTreeVisible) {
          texTreeVisible = false;
        }
      }
      rightPaneMode = nextMode;
      zhVisible = true;
      applyLayoutState(true);
      if (nextMode === 'tex' || nextMode === 'both') {
        if (!currentTex || !currentTex.available) {
          await loadTex(false, false);
        }
        if (!projectFilesData) {
          loadProjectFiles(false);
        }
        const jumpId = targetItemId || selectedZhId;
        if (jumpId) {
          if (nextMode === 'both' && itemById[jumpId]) {
            jumpToZhItem(jumpId, true);
          }
          await jumpToTexItem(jumpId, focusEditor);
        } else {
          renderTexGutter();
          renderTexHighlight();
          if (focusEditor && texTextarea) texTextarea.focus();
        }
      } else if (nextMode === 'comments') {
        if (typeof syncCommentDraftTargetFromActive === 'function') syncCommentDraftTargetFromActive(false);
        await loadComments(false);
      } else if (nextMode === 'history') {
        await loadHistoryTimeline(false);
      } else if (targetItemId && itemById[targetItemId]) {
        jumpToZhItem(targetItemId, true);
      }
    }

    function parseLineRangeFallback(linesStr) {
      if (!linesStr || typeof linesStr !== 'string') return null;
      const tail = linesStr.includes(':') ? linesStr.split(':').pop() : linesStr;
      const m = tail.match(/L?(\d+)(?:\s*[-–—]\s*L?(\d+))?/i);
      if (!m) return null;
      const s = Number(m[1]);
      const e = m[2] ? Number(m[2]) : s;
      if (!Number.isFinite(s) || s < 1) return null;
      return [s, Math.max(s, e)];
    }

    function getSpanForItem(itemId, onlyCurrentFile = true) {
      if (!itemId) return null;
      if (currentTex && currentTex.spans && Array.isArray(currentTex.spans[itemId])) {
        const [s, e] = currentTex.spans[itemId];
        if (s >= 1) return [s, Math.max(s, e || s)];
      }
      if (!onlyCurrentFile && currentTex && currentTex.item_files && currentTex.item_files[itemId]) {
        const sp = currentTex.item_files[itemId].span;
        if (Array.isArray(sp) && sp[0] >= 1) return [sp[0], Math.max(sp[0], sp[1] || sp[0])];
      }
      if (currentTex && Array.isArray(currentTex.tex_files) && currentTex.tex_files.length > 1) {
        return null;
      }
      const it = itemById[itemId];
      if (it && it.lines) {
        return parseLineRangeFallback(it.lines);
      }
      return null;
    }

    function rebuildTexFileDropdown() {
      if (!texFileSelect) return;
      const files = (currentTex && Array.isArray(currentTex.tex_files)) ? currentTex.tex_files : [];
      if (files.length <= 1) {
        texFileSelect.style.display = 'none';
        texFileSelect.innerHTML = '';
        return;
      }
      texFileSelect.style.display = 'inline-block';
      texFileSelect.innerHTML = '';
      const activeRel = currentTex.tex_rel || currentTex.tex || '';
      files.forEach(tf => {
        const opt = document.createElement('option');
        opt.value = tf.rel;
        const lockMark = tf.locked_count > 0 ? '🔒 ' : '';
        const roleTag = tf.is_root ? '主入口' : `${tf.lines}行`;
        opt.textContent = `${lockMark}${tf.rel} (${roleTag})`;
        if (tf.rel === activeRel) opt.selected = true;
        texFileSelect.appendChild(opt);
      });
    }

    function rebuildTexJumpDropdown() {
      if (!texJumpSelect) return;
      const prevVal = texJumpSelect.value;
      texJumpSelect.innerHTML = '';
      const defOpt = document.createElement('option');
      defOpt.value = '';
      defOpt.textContent = '跳至段落...';
      texJumpSelect.appendChild(defOpt);
      const isMulti = Boolean(currentTex && Array.isArray(currentTex.tex_files) && currentTex.tex_files.length > 1);
      const items = (currentZh && Array.isArray(currentZh.items)) ? currentZh.items : [];
      items.forEach(it => {
        const fInfo = currentTex && currentTex.item_files ? currentTex.item_files[it.id] : null;
        const sp = fInfo ? fInfo.span : getSpanForItem(it.id, false);
        const opt = document.createElement('option');
        opt.value = it.id;
        const relShort = (isMulti && fInfo && fInfo.rel) ? `${fInfo.rel.replace(/\.tex$/i, '')}:` : '';
        const lnTag = sp ? `${relShort}L${sp[0]}-${sp[1]}` : (`P${it.page}`);
        const ttl = (it.title || it.section || '').slice(0, 20);
        opt.textContent = `${it.id} (${lnTag})${ttl ? ' · ' + ttl : ''}`;
        texJumpSelect.appendChild(opt);
      });
      if (activeTexItemId && items.some(x => x.id === activeTexItemId)) {
        texJumpSelect.value = activeTexItemId;
      } else if (prevVal && items.some(x => x.id === prevVal)) {
        texJumpSelect.value = prevVal;
      }
    }

    function findMatchingBracketInfo(text, pos) {
      if (!text || pos < 0 || pos > text.length) return null;
      const openMap = { '{': '}', '[': ']', '(': ')' };
      const closeMap = { '}': '{', ']': '[', ')': '(' };
      let idx = -1;
      if (pos > 0 && (openMap[text[pos - 1]] || closeMap[text[pos - 1]])) {
        idx = pos - 1;
      } else if (pos < text.length && (openMap[text[pos]] || closeMap[text[pos]])) {
        idx = pos;
      }
      if (idx === -1) return null;
      // Ignore escaped brackets like \{ or \}
      let bs = 0;
      for (let k = idx - 1; k >= 0 && text[k] === '\\'; k--) bs++;
      if (bs % 2 === 1) return null;

      const ch = text[idx];
      const maxScan = 5000;
      if (openMap[ch]) {
        const target = openMap[ch];
        let depth = 0;
        const limit = Math.min(text.length, idx + maxScan);
        for (let i = idx; i < limit; i++) {
          if (text[i] === '\\') { i++; continue; }
          if (text[i] === ch) depth++;
          else if (text[i] === target) {
            depth--;
            if (depth === 0) {
              const ln = text.slice(0, i).split('\n').length;
              return { matched: true, ch, target, line: ln };
            }
          }
        }
        return { matched: false, ch, target };
      }
      const target = closeMap[ch];
      let depth = 0;
      const limit = Math.max(0, idx - maxScan);
      for (let i = idx; i >= limit; i--) {
        let b2 = 0;
        for (let k = i - 1; k >= 0 && text[k] === '\\'; k--) b2++;
        if (b2 % 2 === 1) continue;
        if (text[i] === ch) depth++;
        else if (text[i] === target) {
          depth--;
          if (depth === 0) {
            const ln = text.slice(0, i).split('\n').length;
            return { matched: true, ch, target, line: ln };
          }
        }
      }
      return { matched: false, ch, target };
    }

    function updateTexSpanBanner(cursorLine = null) {
      if (!texSpanInfo) return;
      if (!currentTex || !currentTex.available) {
        texSpanInfo.textContent = currentTex?.error || '未找到对应的 .tex 源码文件';
        return;
      }
      const id = activeTexItemId;
      const it = id ? itemById[id] : null;
      const rng = activeTexRange;
      const fileTag = currentTex.tex_rel || currentTex.tex || '.tex';
      const effLine = cursorLine || activeTexCursorLine || 1;
      const lnPart = `${fileTag} · L${effLine} · `;
      let bracketNote = '';
      if (texTextarea) {
        const bInfo = findMatchingBracketInfo(texTextarea.value || '', texTextarea.selectionStart || 0);
        if (bInfo) {
          bracketNote = bInfo.matched ? ` · 匹配 ${bInfo.target} (L${bInfo.line})` : ` · ⚠ 未闭合 ${bInfo.ch}`;
        }
      }
      if (it && rng) {
        texSpanInfo.textContent = `${lnPart}${it.id} (L${rng[0]}–${rng[1]}) · ${it.section || ''} ${it.title || ''}${bracketNote}`;
        if (lockedSet.has(it.id)) {
          const tag = document.createElement('span');
          tag.className = 'span-lock-tag';
          tag.textContent = '🔒 Agent已锁（人工可直接改，保存自动同步锁行号）';
          texSpanInfo.appendChild(tag);
        }
      } else if (rng) {
        texSpanInfo.textContent = `${lnPart}定位范围 L${rng[0]}–${rng[1]}（共 ${currentTex.line_count || 0} 行）${bracketNote}`;
      } else {
        texSpanInfo.textContent = `${lnPart}共 ${(texTextarea?.value || '').split('\n').length} 行${bracketNote || ' · 双击左侧 PDF 可 SyncTeX 反跳'}`;
      }
    }

    function scheduleRenderTexGutter(delayMs = 90) {
      if (texGutterTimer) clearTimeout(texGutterTimer);
      if (delayMs <= 0) {
        renderTexGutter();
        return;
      }
      texGutterTimer = setTimeout(() => {
        texGutterTimer = null;
        renderTexGutter();
      }, delayMs);
    }

    function appendHlSpan(parent, cls, text) {
      if (!text) return;
      if (!cls) {
        parent.appendChild(document.createTextNode(text));
        return;
      }
      const sp = document.createElement('span');
      sp.className = cls;
      sp.textContent = text;
      parent.appendChild(sp);
    }

    function tokenizeBibLineInto(row, line) {
      const mEntry = line.match(/^(\s*@[a-zA-Z]+)(\{)([^,\s}]*)(.*)$/);
      if (mEntry) {
        appendHlSpan(row, 'hl-sec', mEntry[1]);
        appendHlSpan(row, 'hl-brace', mEntry[2]);
        appendHlSpan(row, 'hl-ref', mEntry[3]);
        appendHlSpan(row, '', mEntry[4]);
        return;
      }
      const mField = line.match(/^(\s*)([a-zA-Z_][a-zA-Z0-9_-]*)(\s*=\s*)(.*)$/);
      if (mField) {
        appendHlSpan(row, '', mField[1]);
        appendHlSpan(row, 'hl-cmd', mField[2]);
        appendHlSpan(row, '', mField[3]);
        appendHlSpan(row, '', mField[4]);
        return;
      }
      if (line.trimStart().startsWith('%')) {
        appendHlSpan(row, 'hl-comment', line);
        return;
      }
      appendHlSpan(row, '', line || ' ');
    }

    const _TEX_SEC_CMDS = new Set([
      'part', 'chapter', 'section', 'subsection', 'subsubsection', 'paragraph', 'subparagraph',
      'title', 'author', 'maketitle', 'appendix', 'documentclass', 'usepackage',
    ]);
    const _TEX_REF_CMDS = new Set([
      'cite', 'citep', 'citet', 'citealt', 'citealp', 'citeauthor', 'citeyear', 'nocite',
      'ref', 'cref', 'Cref', 'eqref', 'autoref', 'pageref', 'label', 'input', 'include',
      'includegraphics', 'bibliography', 'bibliographystyle', 'url', 'href',
    ]);

    function tokenizeTexLineInto(row, line, isBib) {
      if (!line) {
        row.appendChild(document.createTextNode('\u200b'));
        return;
      }
      if (isBib) {
        tokenizeBibLineInto(row, line);
        return;
      }
      const n = line.length;
      let i = 0;
      let plainStart = 0;
      const flushPlain = (end) => {
        if (end > plainStart) {
          row.appendChild(document.createTextNode(line.slice(plainStart, end)));
        }
      };
      while (i < n) {
        const ch = line[i];
        if (ch === '%') {
          flushPlain(i);
          appendHlSpan(row, 'hl-comment', line.slice(i));
          plainStart = n;
          break;
        }
        if (ch === '$') {
          flushPlain(i);
          const isDbl = (i + 1 < n && line[i + 1] === '$');
          const delimLen = isDbl ? 2 : 1;
          let j = i + delimLen;
          while (j < n) {
            if (line[j] === '\\') { j += 2; continue; }
            if (isDbl && line[j] === '$' && j + 1 < n && line[j + 1] === '$') { j += 2; break; }
            if (!isDbl && line[j] === '$') { j += 1; break; }
            j++;
          }
          appendHlSpan(row, 'hl-math', line.slice(i, j));
          i = j;
          plainStart = i;
          continue;
        }
        if (ch === '\\') {
          flushPlain(i);
          if (i + 1 < n && /[a-zA-Z@]/.test(line[i + 1])) {
            let j = i + 1;
            while (j < n && /[a-zA-Z@]/.test(line[j])) j++;
            if (j < n && line[j] === '*') j++;
            const cmdRaw = line.slice(i, j);
            const cmdBase = cmdRaw.slice(1).replace(/\*$/, '');
            if (cmdBase === 'begin' || cmdBase === 'end') {
              let endEnv = j;
              if (j < n && line[j] === '{') {
                const closeIdx = line.indexOf('}', j + 1);
                if (closeIdx !== -1) endEnv = closeIdx + 1;
              }
              appendHlSpan(row, 'hl-env', line.slice(i, endEnv));
              i = endEnv;
            } else if (_TEX_SEC_CMDS.has(cmdBase)) {
              appendHlSpan(row, 'hl-sec', cmdRaw);
              i = j;
            } else if (_TEX_REF_CMDS.has(cmdBase)) {
              appendHlSpan(row, 'hl-ref', cmdRaw);
              i = j;
            } else {
              appendHlSpan(row, 'hl-cmd', cmdRaw);
              i = j;
            }
          } else {
            const step = Math.min(n, i + 2);
            appendHlSpan(row, 'hl-cmd', line.slice(i, step));
            i = step;
          }
          plainStart = i;
          continue;
        }
        if (ch === '{' || ch === '}' || ch === '[' || ch === ']') {
          flushPlain(i);
          appendHlSpan(row, 'hl-brace', ch);
          i++;
          plainStart = i;
          continue;
        }
        i++;
      }
      flushPlain(n);
    }

    function syncTexHighlightScroll() {
      if (!texHighlight || !texTextarea) return;
      texHighlight.scrollTop = texTextarea.scrollTop;
      texHighlight.scrollLeft = texTextarea.scrollLeft;
    }

    function updateActiveHighlightLine(curLine) {
      activeTexCursorLine = Math.max(1, curLine || 1);
      if (!texHighlight) return;
      const children = texHighlight.children;
      for (let i = 0; i < children.length; i++) {
        children[i].classList.toggle('is-active-line', (i + 1) === activeTexCursorLine);
      }
    }

    function renderTexHighlight() {
      if (!texHighlight || !texEditorStage || !texTextarea) return;
      if (!isTexPaneVisible()) return;
      const val = texTextarea.value || '';
      const plainFallback = !texSyntaxOn || !currentTex || !currentTex.available || val.length > 140000;
      texEditorStage.classList.toggle('plain-mode', plainFallback);
      if (plainFallback) {
        texHighlight.textContent = '';
        return;
      }
      const cw = Math.max(40, texTextarea.clientWidth || 0);
      const ch = Math.max(40, texTextarea.clientHeight || 0);
      const sbH = Math.max(0, (texTextarea.offsetHeight || 0) - ch);
      texHighlight.style.width = `${cw}px`;
      texHighlight.style.height = `${ch}px`;
      texHighlight.style.minWidth = '';
      texHighlight.style.paddingBottom = `${28 + sbH}px`;
      if (texGutter) texGutter.style.paddingBottom = `${28 + sbH}px`;
      const relLower = String(currentTex.tex_rel || currentTex.tex || '').toLowerCase();
      const isBib = relLower.endsWith('.bib');
      const authorLineMap = authorEditsState.enabled ? getAuthorLineMapForFile(currentTex.tex_rel || currentTex.tex || '').map : null;
      const lines = val.split('\n');
      const frag = document.createDocumentFragment();
      for (let idx = 0; idx < lines.length; idx++) {
        const lnNo = idx + 1;
        const row = document.createElement('div');
        let cls = 'tex-hl-line';
        if (lnNo === activeTexCursorLine) cls += ' is-active-line';
        if (currentTexErrorLines.has(lnNo)) cls += ' is-err-line';
        const aEnt = authorLineMap && authorLineMap[String(lnNo)];
        if (aEnt && aEnt.color) {
          cls += ' has-author';
          row.style.setProperty('--author-bg', hexToRgba(aEnt.color, 0.12));
        }
        row.className = cls;
        tokenizeTexLineInto(row, lines[idx], isBib);
        frag.appendChild(row);
      }
      texHighlight.textContent = '';
      texHighlight.appendChild(frag);
      syncTexHighlightScroll();
    }

    function scheduleRenderTexHighlight(delayMs = 25) {
      if (texHighlightTimer) clearTimeout(texHighlightTimer);
      if (delayMs <= 0) {
        renderTexHighlight();
        return;
      }
      texHighlightTimer = setTimeout(() => {
        texHighlightTimer = null;
        renderTexHighlight();
      }, delayMs);
    }

    function renderTexGutter() {
      if (!texGutter || !texTextarea) return;
      if (!isTexPaneVisible()) return;
      const val = texTextarea.value || '';
      const lines = val.split('\n');
      const nLines = Math.max(1, lines.length);

      const lockedLines = new Set();
      if (currentTex && currentTex.spans && lockedSet.size > 0) {
        lockedSet.forEach(cid => {
          const sp = currentTex.spans[cid];
          if (Array.isArray(sp) && sp.length >= 2) {
            for (let k = sp[0]; k <= sp[1]; k++) lockedLines.add(k);
          }
        });
      }
      const spanS = activeTexRange ? activeTexRange[0] : -1;
      const spanE = activeTexRange ? activeTexRange[1] : -1;

      let heights = null;
      if (texWrap && texMirror && texTextarea.clientWidth > 40) {
        texMirror.style.width = `${texTextarea.clientWidth}px`;
        const mFrag = document.createDocumentFragment();
        for (let i = 0; i < nLines; i++) {
          const row = document.createElement('div');
          row.className = 'tex-mirror-ln';
          row.textContent = lines[i] || ' ';
          mFrag.appendChild(row);
        }
        texMirror.textContent = '';
        texMirror.appendChild(mFrag);
        const mChildren = texMirror.children;
        heights = new Array(nLines);
        for (let i = 0; i < nLines; i++) {
          heights[i] = mChildren[i] ? Math.max(20, mChildren[i].offsetHeight) : 20;
        }
      }

      const authorLineMap = authorEditsState.enabled ? getAuthorLineMapForFile((currentTex && (currentTex.tex_rel || currentTex.tex)) || '').map : null;
      const gFrag = document.createDocumentFragment();
      for (let i = 1; i <= nLines; i++) {
        const div = document.createElement('div');
        let cls = 'tex-gutter-ln';
        if (currentTexErrorLines.has(i)) cls += ' is-err-line';
        else if (i >= spanS && i <= spanE) cls += ' is-span-line';
        else if (lockedLines.has(i)) cls += ' is-locked-line';
        const aEnt = authorLineMap && authorLineMap[String(i)];
        if (aEnt && aEnt.color) {
          cls += ' has-author';
          div.style.setProperty('--author-col', aEnt.color);
          div.style.setProperty('--author-bg', hexToRgba(aEnt.color, 0.14));
        }
        div.className = cls;
        div.dataset.line = String(i);
        div.title = aEnt && aEnt.user
          ? `● ${aEnt.user} 修改了第 ${i} 行（双击 SyncTeX 正向跳转 PDF）`
          : `双击第 ${i} 行 SyncTeX 正向跳转 PDF`;
        if (heights) {
          div.style.height = `${heights[i - 1]}px`;
        }
        div.textContent = String(i);
        gFrag.appendChild(div);
      }
      const sbH = Math.max(0, (texTextarea.offsetHeight || 0) - (texTextarea.clientHeight || 0));
      texGutter.style.paddingBottom = `${28 + sbH}px`;
      texGutter.textContent = '';
      texGutter.appendChild(gFrag);
      texGutter.scrollTop = texTextarea.scrollTop;
    }

    function getLineCharOffsets(text, startLine, endLine) {
      const lines = text.split('\n');
      const total = lines.length;
      const sLn = Math.max(1, Math.min(total, Number(startLine) || 1));
      const eLn = Math.max(sLn, Math.min(total, Number(endLine) || sLn));
      let charStart = 0;
      for (let i = 0; i < sLn - 1; i++) {
        charStart += lines[i].length + 1;
      }
      let charEnd = charStart;
      for (let i = sLn - 1; i < eLn; i++) {
        charEnd += lines[i].length + (i < eLn - 1 ? 1 : 0);
      }
      return { sLn, eLn, charStart, charEnd };
    }

    function jumpToTexLine(startLine, endLine = startLine, itemId = null, focusEditor = false) {
      if (!texTextarea || !currentTex || !currentTex.available) return;
      const val = texTextarea.value || '';
      const { sLn, eLn, charStart } = getLineCharOffsets(val, startLine, endLine);
      activeTexItemId = itemId;
      activeTexRange = [sLn, eLn];
      activeTexCursorLine = sLn;
      if (texJumpSelect) {
        texJumpSelect.value = (itemId && itemById[itemId]) ? itemId : '';
      }
      renderTexGutter();
      updateActiveHighlightLine(sLn);
      updateTexSpanBanner(sLn);

      const gRow = texGutter.children[sLn - 1];
      const topPx = gRow ? (gRow.offsetTop - 10) : ((sLn - 1) * 20);
      const targetScroll = Math.max(0, topPx - Math.round(texTextarea.clientHeight * 0.22));
      texTextarea.scrollTop = targetScroll;
      texGutter.scrollTop = texTextarea.scrollTop;
      syncTexHighlightScroll();

      if (focusEditor) {
        texTextarea.focus({ preventScroll: true });
        texTextarea.setSelectionRange(charStart, charStart);
      }
    }

    async function jumpToTexItem(itemId, focusEditor = false) {
      if (!itemId) return;
      selectedZhId = itemId;
      const targetInfo = currentTex && currentTex.item_files ? currentTex.item_files[itemId] : null;
      const activeRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
      if (targetInfo && targetInfo.rel && targetInfo.rel !== activeRel) {
        if (texDirty) {
          showToast(`当前 ${activeRel} 有未保存修改，请先按 Ctrl+S 保存后再跨文件跳至 ${targetInfo.rel}`);
          return;
        }
        await loadTex(false, false, targetInfo.rel);
      }
      const sp = getSpanForItem(itemId, true);
      if (sp) {
        jumpToTexLine(sp[0], sp[1], itemId, focusEditor);
      } else {
        activeTexItemId = itemId;
        activeTexRange = null;
        updateTexSpanBanner();
        showToast(`未在当前 .tex 中定位到 ${itemId} 的精确行号，可直接在上方搜索框查找`);
      }
    }

    function syncCursorToTexSpan() {
      if (!texTextarea || !currentTex || !currentTex.available) return;
      const pos = texTextarea.selectionStart || 0;
      const curLine = texTextarea.value.slice(0, pos).split('\n').length;
      let hitId = null;
      let hitRange = null;
      if (currentTex.spans) {
        for (const [cid, rng] of Object.entries(currentTex.spans)) {
          if (Array.isArray(rng) && curLine >= rng[0] && curLine <= rng[1]) {
            if (!hitRange || (rng[1] - rng[0]) < (hitRange[1] - hitRange[0])) {
              hitId = cid;
              hitRange = [rng[0], rng[1]];
            }
          }
        }
      }
      const changedSpan = hitId !== activeTexItemId;
      activeTexItemId = hitId;
      activeTexRange = hitRange;
      if (texJumpSelect && hitId && itemById[hitId]) {
        texJumpSelect.value = hitId;
      }
      updateActiveHighlightLine(curLine);
      updateTexSpanBanner(curLine);
      if (changedSpan && texGutter) {
        const s = hitRange ? hitRange[0] : -1;
        const e = hitRange ? hitRange[1] : -1;
        for (let i = 0; i < texGutter.children.length; i++) {
          const ln = i + 1;
          texGutter.children[i].classList.toggle('is-span-line', ln >= s && ln <= e);
        }
      }
    }

    function refreshCurrentTexErrorLines() {
      currentTexErrorLines = new Set();
      const curRel = String(currentTex?.tex_rel || currentTex?.tex || '').replace(/\\/g, '/').toLowerCase();
      (lastCompileDiag.diagnostics || []).forEach(d => {
        if (!d || d.severity !== 'error' || !Number.isInteger(d.line)) return;
        const df = String(d.file || '').replace(/\\/g, '/').toLowerCase();
        if (!df || !curRel || df === curRel || curRel.endsWith('/' + df) || df.endsWith('/' + curRel)) {
          currentTexErrorLines.add(d.line);
        }
      });
    }

    function renderTexDiagnostics(errors = [], warnings = [], richDiagnostics = null, logTail = null, forceOpen = null) {
      if (!texDiagBar) return;
      let items = Array.isArray(richDiagnostics) ? richDiagnostics : null;
      if (!items) {
        items = [];
        if (Array.isArray(errors)) {
          errors.forEach(e => {
            if (typeof e === 'string') {
              items.push({ severity: 'error', category: 'latex', file: '', line: null, message: e });
            } else if (e) {
              items.push({ severity: 'error', category: 'latex', file: e.file || '', line: e.line ?? null, message: e.message || String(e) });
            }
          });
        }
        if (Array.isArray(warnings)) {
          warnings.forEach(w => {
            if (typeof w === 'string') {
              items.push({ severity: 'warning', category: 'warning', file: '', line: null, message: w });
            } else if (w) {
              items.push({ severity: 'warning', category: w.category || 'warning', file: w.file || '', line: w.line ?? null, message: w.message || String(w) });
            }
          });
        }
      }
      lastCompileDiag.diagnostics = items;
      if (typeof logTail === 'string') lastCompileDiag.logTail = logTail;
      const nErr = items.filter(d => d.severity === 'error').length;
      const nWarn = items.filter(d => d.severity !== 'error').length;
      if (forceOpen === true) lastCompileDiag.open = true;
      else if (forceOpen === false) lastCompileDiag.open = false;
      else lastCompileDiag.open = nErr > 0;
      if (nErr > 0 && lastCompileDiag.tab === 'warn') lastCompileDiag.tab = 'error';

      refreshCurrentTexErrorLines();
      if (texDiagToggleBtn) {
        const hasAny = items.length > 0 || Boolean(lastCompileDiag.logTail);
        texDiagToggleBtn.style.display = hasAny ? 'inline-flex' : 'none';
        if (nErr > 0) texDiagToggleBtn.textContent = `❌ ${nErr} 错 · ⚠ ${nWarn}`;
        else if (nWarn > 0) texDiagToggleBtn.textContent = `⚠ ${nWarn} 警告`;
        else texDiagToggleBtn.textContent = '📄 日志';
      }

      texDiagBar.textContent = '';
      texDiagBar.classList.toggle('has-errors', nErr > 0);
      if (!lastCompileDiag.open) {
        texDiagBar.classList.remove('open');
        return;
      }

      const head = document.createElement('div');
      head.className = 'tex-diag-head';
      const tabs = document.createElement('div');
      tabs.className = 'tex-diag-tabs';
      const tabDefs = [
        ['all', `全部 (${items.length})`],
        ['error', `❌ 错误 (${nErr})`],
        ['warn', `⚠ 警告 (${nWarn})`],
        ['log', '📄 原始日志'],
      ];
      tabDefs.forEach(([tid, label]) => {
        const b = document.createElement('button');
        b.className = 'tex-diag-tab' + (lastCompileDiag.tab === tid ? ' active' : '');
        b.textContent = label;
        b.onclick = () => {
          lastCompileDiag.tab = tid;
          renderTexDiagnostics(errors, warnings, lastCompileDiag.diagnostics, lastCompileDiag.logTail, true);
        };
        tabs.appendChild(b);
      });
      const closeBtn = document.createElement('button');
      closeBtn.className = 'tex-diag-tab';
      closeBtn.textContent = '✕';
      closeBtn.title = '收起编译诊断面板';
      closeBtn.onclick = () => {
        lastCompileDiag.open = false;
        texDiagBar.classList.remove('open');
      };
      head.appendChild(tabs);
      head.appendChild(closeBtn);
      texDiagBar.appendChild(head);

      const body = document.createElement('div');
      body.className = 'tex-diag-body';
      if (lastCompileDiag.tab === 'log') {
        const pre = document.createElement('pre');
        pre.className = 'tex-diag-log';
        pre.textContent = lastCompileDiag.logTail || '（暂无编译日志输出）';
        body.appendChild(pre);
      } else {
        const filtered = items.filter(d => {
          if (lastCompileDiag.tab === 'error') return d.severity === 'error';
          if (lastCompileDiag.tab === 'warn') return d.severity !== 'error';
          return true;
        });
        if (!filtered.length) {
          const okDiv = document.createElement('div');
          okDiv.className = 'muted';
          okDiv.style.padding = '4px 6px';
          okDiv.textContent = lastCompileDiag.tab === 'error' ? '✅ 无编译错误' : '✅ 当前分类无警告或错误';
          body.appendChild(okDiv);
        } else {
          filtered.forEach(diag => {
            const row = document.createElement('div');
            row.className = 'tex-diag-item' + (diag.severity === 'error' ? '' : ' is-warn');
            const ico = document.createElement('span');
            ico.textContent = diag.severity === 'error' ? '❌' : '⚠';
            row.appendChild(ico);
            const df = diag.file || '';
            const ln = Number.isInteger(diag.line) ? diag.line : null;
            if (df || ln) {
              const loc = document.createElement('span');
              loc.className = 'tex-diag-loc';
              loc.textContent = df ? (ln ? `${df}:L${ln}` : df) : `L${ln}`;
              row.appendChild(loc);
            }
            const msgEl = document.createElement('span');
            msgEl.textContent = diag.message || '';
            row.appendChild(msgEl);
            if (df || ln) {
              row.title = `点击跳至 ${df || '当前文件'}${ln ? ' 第 ' + ln + ' 行' : ''}`;
              row.onclick = async () => {
                const curRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
                if (df && df !== curRel) {
                  if (texDirty) {
                    showToast(`当前 ${curRel} 有未保存修改，请先按 Ctrl+S 保存后再跳至 ${df}`);
                    return;
                  }
                  await loadTex(false, false, df);
                }
                if (ln) jumpToTexLine(ln, ln, null, true);
              };
            }
            body.appendChild(row);
          });
        }
      }
      texDiagBar.appendChild(body);
      texDiagBar.classList.add('open');
    }

    async function loadTex(forceDisk = false, isAuto = false, targetRel = null) {
      if (texInFlight) return;
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      const epoch = fileSwitchEpoch;
      const reqRel = targetRel !== null ? (targetRel || '') : (currentTex?.tex_rel || '');
      texInFlight = true;
      updateTexStatusHeader();
      try {
        let data;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          data = await MCP_BRIDGE.callTool(
            'app_get_tex',
            {
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
              tex_rel: reqRel || undefined,
            },
            isAuto ? 1 : 9,
          );
          if (data && data.encoding === 'json+gzip' && typeof data.tex_gz_b64 === 'string' && data.tex_gz_b64) {
            data = JSON.parse(await decodeGzipBase64ToText(data.tex_gz_b64));
          }
        } else {
          const qsParts = [];
          if (currentFile) qsParts.push('file=' + encodeURIComponent(currentFile));
          if (reqRel) qsParts.push('tex_rel=' + encodeURIComponent(reqRel));
          const url = `/api/tex${qsParts.length ? '?' + qsParts.join('&') : ''}`;
          const res = await fetch(url, { cache: 'no-store' });
          if (!res.ok) return;
          data = await res.json();
        }
        if (epoch !== fileSwitchEpoch || !data) return;
        if (data.tex_path) currentTexPath = data.tex_path;
        if (data.tex_uri) currentTexUri = data.tex_uri;
        updateOpenTexButton();

        if (texDirty && !forceDisk && targetRel === null && currentTex && currentTex.available) {
          currentTex.spans = data.spans || currentTex.spans;
          if (data.item_files) currentTex.item_files = data.item_files;
          if (data.tex_files) currentTex.tex_files = data.tex_files;
          if (data.mtime && data.mtime !== currentTex.mtime) {
            showToast('检测到磁盘 .tex 有外部修改（当前编辑器有未保存内容，未自动覆盖）');
          }
          return;
        }

        let draftOverlay = null;
        if (data.available && !forceDisk && typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
          const dRel = data.tex_rel || data.tex || '';
          if (dRel) {
            try {
              const d = await collabDraftApi({ action: 'get', rel_path: dRel });
              if (epoch !== fileSwitchEpoch) return;
              if (d && d.ok && d.hasDraft && typeof d.content === 'string' && collabIsDraftMode()) {
                draftOverlay = d;
              }
            } catch (_) {}
          }
        }
        if (texDirty && !forceDisk && targetRel === null && currentTex && currentTex.available) {
          currentTex.spans = data.spans || currentTex.spans;
          if (data.item_files) currentTex.item_files = data.item_files;
          if (data.tex_files) currentTex.tex_files = data.tex_files;
          return;
        }

        const prevScroll = texTextarea ? texTextarea.scrollTop : 0;
        const switchedSubfile = Boolean(currentTex && data.tex_rel && data.tex_rel !== currentTex.tex_rel);
        currentTex = data;
        if (switchedSubfile) {
          activeTexItemId = null;
          activeTexRange = null;
        }
        if (texTextarea) {
          if (data.available) {
            texTextarea.disabled = false;
            texTextarea.readOnly = Boolean(
              typeof collabState !== 'undefined'
              && collabState.connected
              && typeof collabCanEdit === 'function'
              && !collabCanEdit()
            );
            texTextarea.value = draftOverlay ? draftOverlay.content : (data.content || '');
          } else {
            texTextarea.disabled = true;
            texTextarea.readOnly = false;
            texTextarea.value = data.error || '未找到对应的 .tex 源码文件。';
          }
        }
        if (typeof collabState !== 'undefined') {
          collabState.draftBehindBy = draftOverlay ? (draftOverlay.behindBy || 0) : 0;
          collabState.draftConflictRev = null;
        }
        texDirty = false;
        texConflictPending = false;
        closeTexAutocomplete();
        refreshCurrentTexErrorLines();
        rebuildTexFileDropdown();
        rebuildTexJumpDropdown();
        renderProjectFileTree();
        updateTexStatusHeader();
        renderTexGutter();
        renderTexHighlight();
        updateTexSpanBanner();
        if (typeof collabJoinActiveFile === 'function') collabJoinActiveFile();
        if (texFindBar && texFindBar.classList.contains('open')) recomputeTexFindMatches(false);
        if (!switchedSubfile && preserveScrollNeeded(isAuto, forceDisk) && texTextarea) {
          texTextarea.scrollTop = prevScroll;
          if (texGutter) texGutter.scrollTop = prevScroll;
          syncTexHighlightScroll();
        } else if (switchedSubfile && texTextarea) {
          texTextarea.scrollTop = 0;
          if (texGutter) texGutter.scrollTop = 0;
          syncTexHighlightScroll();
        }
        if (forceDisk && !isAuto) {
          showToast(`已从磁盘重读 ${data.tex_rel || data.tex || '.tex'}`);
        }
      } catch (e) {
        console.error(e);
        if (!isAuto) showToast('加载 .tex 源码失败: ' + (e?.message || e));
      } finally {
        texInFlight = false;
        updateTexStatusHeader();
      }
    }

    function preserveScrollNeeded(isAuto, forceDisk) {
      return Boolean(isAuto || forceDisk);
    }

    async function saveTexContent(forceOverride = false) {
      if (!currentTex || !currentTex.available || !texTextarea || texSaving) return false;
      if (typeof collabState !== 'undefined' && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit()) {
        showToast(`当前角色 (${collabState.role}) 无编辑权限`);
        return false;
      }
      if (typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
        return await collabSaveDraft();
      }
      const inLiveCollab = Boolean(
        typeof collabState !== 'undefined'
        && collabState
        && collabState.connected
        && collabState.mode === 'live'
      );
      const useHostRoomRpc = Boolean(
        inLiveCollab
        && collabState.apiBase
        && !collabState.remoteRpcUrl
        && !(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)
        && typeof collabProxyRequest === 'function'
      );
      const viaRoomRpc = Boolean(useHostRoomRpc || (inLiveCollab && (collabState.remoteRpcUrl || (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl))));
      // When routing through room /rpc, server synchronously calls engine.flushAll() and preserves
      // mtime / external-AI 3-way merge protection; only issue WS flush in standalone non-room fallback.
      if (!viaRoomRpc && typeof collabFlushNow === 'function') collabFlushNow();
      const content = texTextarea.value;
      // NEVER auto-set force=true on OT-synced docs: preserve mtime conflict checks so external/AI disk edits are never silently overwritten!
      const force = Boolean(forceOverride || texConflictPending);
      const activeRel = currentTex.tex_rel || undefined;
      texSaving = true;
      updateTexStatusHeader();
      try {
        let res;
        if (useHostRoomRpc) {
          const roomRpcUrl = String(collabState.apiBase).replace(/\/api\/?$/, '/rpc');
          const rpcWrap = await collabProxyRequest(roomRpcUrl, {
            method: 'POST',
            payload: {
              name: 'app_save_tex',
              user: collabState.user || undefined,
              client_id: collabState.clientId || undefined,
              arguments: {
                content,
                tex_rel: activeRel,
                expected_mtime: force ? undefined : (currentTex.mtime || undefined),
                force,
              },
            },
            timeout: 25,
          });
          if (!rpcWrap || typeof rpcWrap !== 'object') {
            res = { ok: false, error: '协同房间无响应' };
          } else if (rpcWrap.error) {
            const emsg = typeof rpcWrap.error === 'string' ? rpcWrap.error : (rpcWrap.error.message || JSON.stringify(rpcWrap.error));
            res = { ok: false, error: emsg };
          } else if (rpcWrap.ok === false && !rpcWrap.result && rpcWrap.structuredContent === undefined) {
            const rawErr = rpcWrap.error || (rpcWrap.data && rpcWrap.data.error) || '协同保存失败';
            res = { ok: false, error: typeof rawErr === 'string' ? rawErr : (rawErr.message || JSON.stringify(rawErr)) };
          } else {
            const inner = (rpcWrap.result && typeof rpcWrap.result === 'object') ? rpcWrap.result : rpcWrap;
            if (inner && inner.isError) {
              const txt = Array.isArray(inner.content) ? inner.content.map((b) => (b && b.text) || '').join('\n').trim() : '协同保存返回错误';
              res = { ok: false, error: txt || '协同保存返回错误' };
            } else {
              res = (inner && inner.structuredContent !== undefined) ? inner.structuredContent : inner;
            }
          }
        } else if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_save_tex',
            {
              content,
              tex_rel: activeRel,
              expected_mtime: force ? undefined : (currentTex.mtime || undefined),
              force,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            10,
          );
        } else {
          const httpRes = await fetch('/api/tex', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: JSON.stringify({
              file: currentFile,
              tex_rel: activeRel || null,
              content,
              expected_mtime: force ? null : (currentTex.mtime || null),
              force,
            }),
          });
          res = await httpRes.json();
        }
        if (res && res.conflict) {
          texConflictPending = true;
          updateTexStatusHeader();
          showToast(res.error || '磁盘文件已变动，再次点击「⚠ 确认覆盖」将强制写入');
          return false;
        }
        if (!res || !res.ok) {
          showToast('保存失败: ' + (res?.error || 'unknown error'));
          return false;
        }
        currentTex.mtime = res.mtime;
        currentTex.mtime_str = res.mtime_str;
        currentTex.line_count = res.line_count;
        if (res.spans) currentTex.spans = res.spans;
        if (res.item_files) currentTex.item_files = res.item_files;
        if (res.tex_files) currentTex.tex_files = res.tex_files;
        if (currentMeta) currentMeta.tex_mtime = res.mtime;
        if (
          inLiveCollab
          && collabState.file === (currentTex.tex_rel || currentTex.tex || '')
          && res.collab_rev !== undefined
          && Number.isInteger(Number(res.collab_rev))
        ) {
          collabState.rev = Number(res.collab_rev);
          collabState.syncedText = content.replace(/\r\n/g, '\n');
          collabState.inFlight = null;
        }
        texDirty = false;
        texConflictPending = false;
        rebuildTexFileDropdown();
        rebuildTexJumpDropdown();
        renderTexGutter();
        renderTexHighlight();
        updateTexStatusHeader();
        loadProjectFiles(false);
        showToast(`已保存 ${res.tex_rel || res.tex || '.tex'} (${res.mtime_str})`);
        return true;
      } catch (e) {
        console.error(e);
        showToast('保存异常: ' + (e?.message || e));
        return false;
      } finally {
        texSaving = false;
        updateTexStatusHeader();
      }
    }

    async function saveAndCompileTex() {
      if (!currentTex || !currentTex.available || !texTextarea || texCompiling) return;
      if (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit()) {
        showToast(`当前角色 (${collabState.role || 'viewer'}) 无编译与编辑权限`);
        return;
      }
      if (typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
        await collabCompileDraftPreview();
        return;
      }
      if (typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase) {
        await collabIsolatedCompile({ cleanCache: false });
        return;
      }
      if (typeof collabFlushNow === 'function') collabFlushNow();
      const force = Boolean(texConflictPending);
      const activeRel = currentTex.tex_rel || undefined;
      const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');
      texCompiling = true;
      liveDot.classList.add('updating');
      updateTexStatusHeader();
      showToast(`正在保存并运行 ${chosenEngine === 'auto' ? 'LaTeX' : chosenEngine} 编译（含 SyncTeX）...`);
      try {
        const content = texTextarea.value;
        let res;
        if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_compile_tex',
            {
              content,
              tex_rel: activeRel,
              expected_mtime: currentTex.mtime || undefined,
              force,
              engine: chosenEngine,
              run_bibtex: 'auto',
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            10,
          );
        } else {
          const httpRes = await fetch('/api/compile', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: JSON.stringify({
              file: currentFile,
              tex_rel: activeRel || null,
              content,
              expected_mtime: currentTex.mtime || null,
              force,
              engine: chosenEngine,
              run_bibtex: 'auto',
            }),
          });
          res = await httpRes.json();
        }
        if (res && res.conflict) {
          texConflictPending = true;
          updateTexStatusHeader();
          showToast(res.error || '磁盘文件已变动，请先点「⚠ 确认覆盖」或「重读」');
          return;
        }
        if (res && res.saved) {
          currentTex.mtime = res.tex_mtime || currentTex.mtime;
          currentTex.mtime_str = res.tex_mtime_str || currentTex.mtime_str;
          if (res.spans) currentTex.spans = res.spans;
          if (res.item_files) currentTex.item_files = res.item_files;
          if (res.tex_files) currentTex.tex_files = res.tex_files;
          if (currentMeta && res.tex_mtime) currentMeta.tex_mtime = res.tex_mtime;
          texDirty = false;
          texConflictPending = false;
          rebuildTexFileDropdown();
          rebuildTexJumpDropdown();
          renderTexGutter();
          renderTexHighlight();
        }
        if (!res || !res.ok) {
          renderTexDiagnostics(
            res?.errors || [{ line: null, message: res?.error || '编译失败' }],
            res?.warnings || [],
            res?.diagnostics || null,
            res?.log_tail || '',
            true,
          );
          renderTexGutter();
          renderTexHighlight();
          showToast(`编译存在错误：${res?.error || '请查看上方诊断面板'}`);
          return;
        }
        renderTexDiagnostics([], res.warnings || [], res.diagnostics || [], res.log_tail || '', false);
        renderTexGutter();
        renderTexHighlight();
        await Promise.all([loadMeta(true, false), loadZh(false)]);
        loadProjectFiles(false);
        const bibNote = res.bibtex_ran ? ' + BibTeX' : '';
        const stxNote = res.synctex_available ? ' · SyncTeX 就绪' : '';
        const warnNote = (Array.isArray(res.warnings) && res.warnings.length > 0) ? `（含 ${res.warnings.length} 处警告）` : '';
        showToast(`✅ ${res.engine || 'LaTeX'}${bibNote} 编译成功 (${res.elapsed_sec}s)${stxNote}${warnNote}`);
      } catch (e) {
        console.error(e);
        showToast('编译请求失败: ' + (e?.message || e));
      } finally {
        texCompiling = false;
        setTimeout(() => liveDot.classList.remove('updating'), 350);
        updateTexStatusHeader();
      }
    }

    function runTexSearch(reverse = false) {
      if (!texTextarea || !texSearchInput || !currentTex || !currentTex.available) return;
      const raw = texSearchInput.value.trim();
      if (!raw) return;
      const lineMatch = raw.match(/^:(\d+)$/);
      if (lineMatch) {
        const ln = Number(lineMatch[1]);
        jumpToTexLine(ln, ln, null, true);
        showToast(`已跳至第 ${ln} 行`);
        return;
      }
      const hay = texTextarea.value.toLowerCase();
      const needle = raw.toLowerCase();
      if (lastTexSearchQuery !== needle) {
        lastTexSearchQuery = needle;
        lastTexSearchPos = -1;
      }
      let idx = -1;
      if (reverse) {
        const from = lastTexSearchPos > 0 ? (lastTexSearchPos - 1) : (hay.length - 1);
        idx = hay.lastIndexOf(needle, from);
        if (idx === -1) idx = hay.lastIndexOf(needle);
      } else {
        const from = Math.max(0, (lastTexSearchPos >= 0 ? lastTexSearchPos + 1 : (texTextarea.selectionStart || 0)));
        idx = hay.indexOf(needle, from);
        if (idx === -1) idx = hay.indexOf(needle, 0);
      }
      if (idx === -1) {
        showToast(`源码中未找到 "${raw}"`);
        return;
      }
      lastTexSearchPos = idx;
      const hitLine = texTextarea.value.slice(0, idx).split('\n').length;
      jumpToTexLine(hitLine, hitLine, activeTexItemId, false);
      texTextarea.focus({ preventScroll: true });
      texTextarea.setSelectionRange(idx, idx + raw.length);
      syncCursorToTexSpan();
    }

    // ---- Phase 1: LaTeX Autocomplete Popup ----
    const _COMMON_TEX_ENVS = [
      'figure', 'figure*', 'table', 'table*', 'tabular', 'equation', 'align', 'align*',
      'itemize', 'enumerate', 'description', 'theorem', 'lemma', 'proposition', 'corollary',
      'definition', 'remark', 'proof', 'algorithm', 'algorithmic', 'minipage', 'center', 'abstract',
    ];
    const _COMMON_TEX_CMDS = [
      { label: '\\section{}', insert: '\\section{}', cursorBack: 1, detail: '章节标题' },
      { label: '\\subsection{}', insert: '\\subsection{}', cursorBack: 1, detail: '二级标题' },
      { label: '\\subsubsection{}', insert: '\\subsubsection{}', cursorBack: 1, detail: '三级标题' },
      { label: '\\paragraph{}', insert: '\\paragraph{}', cursorBack: 1, detail: '段落标题' },
      { label: '\\textbf{}', insert: '\\textbf{}', cursorBack: 1, detail: '粗体' },
      { label: '\\emph{}', insert: '\\emph{}', cursorBack: 1, detail: '斜体强调' },
      { label: '\\texttt{}', insert: '\\texttt{}', cursorBack: 1, detail: '等宽代码体' },
      { label: '\\cref{}', insert: '\\cref{}', cursorBack: 1, detail: '智能交叉引用' },
      { label: '\\Cref{}', insert: '\\Cref{}', cursorBack: 1, detail: '句首智能引用' },
      { label: '\\ref{}', insert: '\\ref{}', cursorBack: 1, detail: '交叉引用' },
      { label: '\\eqref{}', insert: '\\eqref{}', cursorBack: 1, detail: '公式引用' },
      { label: '\\label{}', insert: '\\label{}', cursorBack: 1, detail: '定义标签' },
      { label: '\\cite{}', insert: '\\cite{}', cursorBack: 1, detail: '引用文献' },
      { label: '\\citep{}', insert: '\\citep{}', cursorBack: 1, detail: '括号引用 (natbib)' },
      { label: '\\citet{}', insert: '\\citet{}', cursorBack: 1, detail: '正文引用 (natbib)' },
      { label: '\\caption{}', insert: '\\caption{}', cursorBack: 1, detail: '图表标题' },
      { label: '\\includegraphics[width=\\linewidth]{}', insert: '\\includegraphics[width=\\linewidth]{}', cursorBack: 1, detail: '插入图片' },
      { label: '\\input{}', insert: '\\input{}', cursorBack: 1, detail: '引入子文件' },
      { label: '\\begin{}', insert: '\\begin{}', cursorBack: 1, detail: '环境起始' },
      { label: '\\frac{}{}', insert: '\\frac{}{}', cursorBack: 3, detail: '分式' },
      { label: '\\mathbb{}', insert: '\\mathbb{}', cursorBack: 1, detail: '黑板粗体数学符号' },
      { label: '\\mathcal{}', insert: '\\mathcal{}', cursorBack: 1, detail: '花体数学符号' },
      { label: '\\mathrm{}', insert: '\\mathrm{}', cursorBack: 1, detail: '正体数学符号' },
      { label: '\\toprule', insert: '\\toprule', cursorBack: 0, detail: '三线表顶线' },
      { label: '\\midrule', insert: '\\midrule', cursorBack: 0, detail: '三线表中线' },
      { label: '\\bottomrule', insert: '\\bottomrule', cursorBack: 0, detail: '三线表底线' },
    ];

    function closeTexAutocomplete() {
      texAcState = null;
      if (texAcPopup) {
        texAcPopup.classList.remove('open');
        texAcPopup.textContent = '';
      }
    }

    function renderTexAcPopup() {
      if (!texAcPopup || !texTextarea || !texAcState || !texAcState.items.length) {
        closeTexAutocomplete();
        return;
      }
      const pos = texTextarea.selectionStart || 0;
      const before = texTextarea.value.slice(0, pos);
      const lines = before.split('\n');
      const curLine = lines.length;
      const curLinePrefix = lines[lines.length - 1] || '';
      const gutterW = texGutter ? (texGutter.offsetWidth || 56) : 56;
      const gRow = texGutter && texGutter.children[curLine - 1];
      let caretTop = (gRow ? (gRow.offsetTop + 20) : (curLine * 20 + 10)) - texTextarea.scrollTop;
      let caretLeft = gutterW + 10 + curLinePrefix.length * 7.5 - texTextarea.scrollLeft;
      if (texWrap && texMirror && texTextarea.clientWidth > 40) {
        try {
          texMirror.style.width = `${texTextarea.clientWidth}px`;
          const mRow = document.createElement('div');
          mRow.className = 'tex-mirror-ln';
          mRow.appendChild(document.createTextNode(curLinePrefix));
          const marker = document.createElement('span');
          marker.textContent = '\u200b';
          mRow.appendChild(marker);
          texMirror.textContent = '';
          texMirror.appendChild(mRow);
          const baseTop = gRow ? gRow.offsetTop : ((curLine - 1) * 20 + 10);
          caretTop = baseTop + Math.max(0, marker.offsetTop - mRow.offsetTop) + 20 - texTextarea.scrollTop;
          caretLeft = gutterW + marker.offsetLeft - texTextarea.scrollLeft;
        } catch (_) {}
      }
      const editorBox = texEditorStage ? texEditorStage.parentElement : null;
      const boxH = editorBox ? editorBox.clientHeight : (texEditorStage ? texEditorStage.clientHeight : 320);
      const boxW = editorBox ? editorBox.clientWidth : (texEditorStage ? texEditorStage.clientWidth + gutterW : 420);
      const popW = Math.min(260, Math.max(160, boxW - 16));
      const popTop = caretTop + 200 > boxH ? Math.max(8, caretTop - 224) : Math.max(24, caretTop + 2);
      const popLeft = Math.max(8, Math.min(Math.max(8, boxW - popW - 8), caretLeft));
      texAcPopup.style.top = `${Math.round(popTop)}px`;
      texAcPopup.style.left = `${Math.round(popLeft)}px`;

      const frag = document.createDocumentFragment();
      texAcState.items.forEach((it, idx) => {
        const row = document.createElement('div');
        row.className = 'tex-ac-item' + (idx === texAcState.activeIdx ? ' active' : '');
        const lbl = document.createElement('div');
        lbl.className = 'tex-ac-label';
        lbl.textContent = it.label;
        row.appendChild(lbl);
        if (it.detail) {
          const det = document.createElement('div');
          det.className = 'tex-ac-detail';
          det.textContent = it.detail;
          row.appendChild(det);
        }
        row.addEventListener('mousedown', (e) => {
          e.preventDefault();
          texAcState.activeIdx = idx;
          acceptTexAutocomplete();
        });
        frag.appendChild(row);
      });
      texAcPopup.textContent = '';
      texAcPopup.appendChild(frag);
      texAcPopup.classList.add('open');
      const actEl = texAcPopup.children[texAcState.activeIdx];
      if (actEl) scrollChildIntoContainer(texAcPopup, actEl, 'center', 'auto');
    }

    function acceptTexAutocomplete() {
      if (!texAcState || !texTextarea) return false;
      if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
        closeTexAutocomplete();
        return false;
      }
      const item = texAcState.items[texAcState.activeIdx];
      if (!item) {
        closeTexAutocomplete();
        return false;
      }
      const start = texAcState.startOffset;
      const end = texAcState.endOffset;
      const insertStr = item.insert;
      const back = item.cursorBack || 0;
      closeTexAutocomplete();
      texTextarea.focus({ preventScroll: true });
      texTextarea.setRangeText(insertStr, start, end, 'end');
      if (back > 0) {
        const nextCaret = start + insertStr.length - back;
        texTextarea.setSelectionRange(nextCaret, nextCaret);
      }
      texDirty = true;
      texConflictPending = false;
      updateTexStatusHeader();
      scheduleRenderTexGutter(100);
      scheduleRenderTexHighlight(15);
      syncCursorToTexSpan();
      if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      return true;
    }

    function updateTexAutocomplete(manualTrigger = false) {
      if (!texTextarea || !currentTex || !currentTex.available) {
        closeTexAutocomplete();
        return;
      }
      const pos = texTextarea.selectionStart || 0;
      if (pos !== (texTextarea.selectionEnd || 0)) {
        closeTexAutocomplete();
        return;
      }
      const val = texTextarea.value || '';
      const lineStart = val.lastIndexOf('\n', pos - 1) + 1;
      const lineBefore = val.slice(lineStart, pos);

      // 1. \cite{...}
      const mCite = lineBefore.match(/\\cite[a-zA-Z]*\*?(?:\[[^\]]*\])*\{([^}]*)$/);
      if (mCite) {
        const rawArg = mCite[1];
        const commaIdx = rawArg.lastIndexOf(',');
        const q = (commaIdx >= 0 ? rawArg.slice(commaIdx + 1) : rawArg).trim().toLowerCase();
        const startOff = pos - (commaIdx >= 0 ? rawArg.slice(commaIdx + 1).trimStart().length : rawArg.length);
        const list = (projectSymbols.citations || [])
          .filter(c => !q || c.key.toLowerCase().includes(q) || (c.title || '').toLowerCase().includes(q) || (c.author || '').toLowerCase().includes(q))
          .slice(0, 14)
          .map(c => ({
            label: c.key,
            insert: c.key,
            cursorBack: 0,
            detail: [c.year, c.author ? c.author.split(' and ')[0] : '', c.title].filter(Boolean).join(' · '),
          }));
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'cite' };
          renderTexAcPopup();
          return;
        }
      }

      // 2. \cref{...} / \ref{...} / \eqref{...}
      const mRef = lineBefore.match(/\\(?:c|C|eq|auto|page|name)?ref\*?\{([^}]*)$/);
      if (mRef) {
        const rawArg = mRef[1];
        const commaIdx = rawArg.lastIndexOf(',');
        const q = (commaIdx >= 0 ? rawArg.slice(commaIdx + 1) : rawArg).trim().toLowerCase();
        const startOff = pos - (commaIdx >= 0 ? rawArg.slice(commaIdx + 1).trimStart().length : rawArg.length);
        const list = (projectSymbols.labels || [])
          .filter(l => !q || l.label.toLowerCase().includes(q))
          .slice(0, 14)
          .map(l => ({
            label: l.label,
            insert: l.label,
            cursorBack: 0,
            detail: `${l.file}:L${l.line}`,
          }));
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'ref' };
          renderTexAcPopup();
          return;
        }
      }

      // 3. \begin{...}
      const mEnv = lineBefore.match(/\\begin\{([a-zA-Z*]*)$/);
      if (mEnv) {
        const q = mEnv[1].toLowerCase();
        const startOff = pos - mEnv[1].length;
        const alreadyClosed = val[pos] === '}';
        const list = _COMMON_TEX_ENVS
          .filter(e => !q || e.toLowerCase().startsWith(q))
          .slice(0, 12)
          .map(e => {
            const tail = `\n  \n\\end{${e}}`;
            return {
              label: e,
              insert: alreadyClosed ? e : `${e}}${tail}`,
              cursorBack: alreadyClosed ? 0 : (`\n\\end{${e}}`).length,
              detail: alreadyClosed ? `环境 ${e}` : `自动补全 \\end{${e}}`,
            };
          });
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'env' };
          renderTexAcPopup();
          return;
        }
      }

      // 4. \includegraphics[...]{...}
      const mFig = lineBefore.match(/\\includegraphics(?:\[[^\]]*\])*\{([^}]*)$/);
      if (mFig) {
        const q = mFig[1].toLowerCase();
        const startOff = pos - mFig[1].length;
        const list = (projectSymbols.figures || [])
          .filter(f => !q || f.toLowerCase().includes(q))
          .slice(0, 14)
          .map(f => ({ label: f, insert: f, cursorBack: 0, detail: '项目图表资源' }));
        if (list.length) {
          texAcState = { items: list, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'fig' };
          renderTexAcPopup();
          return;
        }
      }

      // 5. \macro or common LaTeX commands
      const mCmd = manualTrigger ? lineBefore.match(/\\([a-zA-Z]*)$/) : lineBefore.match(/\\([a-zA-Z]{2,})$/);
      if (mCmd) {
        const q = ('\\' + mCmd[1]).toLowerCase();
        const startOff = pos - mCmd[0].length;
        const macroItems = (projectSymbols.macros || []).map(m => ({
          label: m,
          insert: m,
          cursorBack: 0,
          detail: '项目自定义宏',
        }));
        const merged = [];
        const seen = new Set();
        for (const c of [...macroItems, ..._COMMON_TEX_CMDS]) {
          if (seen.has(c.label)) continue;
          if (!q || c.label.toLowerCase().startsWith(q)) {
            seen.add(c.label);
            merged.push(c);
          }
          if (merged.length >= 14) break;
        }
        if (merged.length && !(merged.length === 1 && merged[0].insert === mCmd[0])) {
          texAcState = { items: merged, activeIdx: 0, startOffset: startOff, endOffset: pos, kind: 'cmd' };
          renderTexAcPopup();
          return;
        }
      }
      closeTexAutocomplete();
    }

    // ---- Phase 1: Inline Find & Replace ----
    function recomputeTexFindMatches(jumpNearest = false) {
      if (!texFindInput || !texTextarea) return;
      const needleRaw = texFindInput.value || '';
      texFindMatches = [];
      texFindCurIdx = -1;
      if (!needleRaw) {
        if (texFindCount) texFindCount.textContent = '0/0';
        return;
      }
      const hay = texFindCaseSensitive ? (texTextarea.value || '') : (texTextarea.value || '').toLowerCase();
      const needle = texFindCaseSensitive ? needleRaw : needleRaw.toLowerCase();
      let idx = hay.indexOf(needle, 0);
      while (idx !== -1 && texFindMatches.length < 2000) {
        texFindMatches.push(idx);
        idx = hay.indexOf(needle, idx + Math.max(1, needle.length));
      }
      if (!texFindMatches.length) {
        if (texFindCount) texFindCount.textContent = '0/0';
        return;
      }
      if (jumpNearest) {
        const caret = texTextarea.selectionStart || 0;
        let found = texFindMatches.findIndex(p => p >= caret);
        if (found === -1) found = 0;
        jumpTexFindMatch(found, false);
      } else if (texFindCount) {
        texFindCount.textContent = `0/${texFindMatches.length}`;
      }
    }

    function jumpTexFindMatch(index, focusEditor = false) {
      if (!texFindMatches.length || !texTextarea || !texFindInput) {
        if (texFindCount) texFindCount.textContent = '0/0';
        return;
      }
      const n = texFindMatches.length;
      texFindCurIdx = ((index % n) + n) % n;
      const start = texFindMatches[texFindCurIdx];
      const len = (texFindInput.value || '').length;
      if (texFindCount) texFindCount.textContent = `${texFindCurIdx + 1}/${n}`;
      const hitLine = (texTextarea.value || '').slice(0, start).split('\n').length;
      jumpToTexLine(hitLine, hitLine, activeTexItemId, false);
      if (focusEditor) texTextarea.focus({ preventScroll: true });
      texTextarea.setSelectionRange(start, start + len);
      syncCursorToTexSpan();
    }

    function openTexFindBar(focusReplace = false) {
      if (!texFindBar) return;
      texFindBar.classList.add('open');
      if (texFindBtn) texFindBtn.classList.add('active');
      if (texTextarea && texFindInput) {
        const sel = (texTextarea.value || '').slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0);
        if (sel && !sel.includes('\n') && sel.length <= 80) {
          texFindInput.value = sel;
        }
      }
      recomputeTexFindMatches(true);
      if (focusReplace && texReplaceInput) {
        texReplaceInput.focus();
        texReplaceInput.select();
      } else if (texFindInput) {
        texFindInput.focus();
        texFindInput.select();
      }
    }

    function closeTexFindBar() {
      if (!texFindBar) return;
      texFindBar.classList.remove('open');
      if (texFindBtn) texFindBtn.classList.remove('active');
      if (texTextarea) texTextarea.focus({ preventScroll: true });
    }

    function replaceTexCurrent() {
      if (!texTextarea || !texFindInput || !texReplaceInput || !texFindMatches.length) return;
      if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
        showToast('当前为只读权限，无法替换源码');
        return;
      }
      const needle = texFindInput.value || '';
      const repl = texReplaceInput.value || '';
      if (!needle) return;
      if (texFindCurIdx < 0 || texFindCurIdx >= texFindMatches.length) {
        jumpTexFindMatch(0, false);
      }
      const start = texFindMatches[texFindCurIdx];
      const curSlice = (texTextarea.value || '').slice(start, start + needle.length);
      const eq = texFindCaseSensitive ? (curSlice === needle) : (curSlice.toLowerCase() === needle.toLowerCase());
      if (!eq) {
        recomputeTexFindMatches(true);
        return;
      }
      texTextarea.setRangeText(repl, start, start + needle.length, 'end');
      texDirty = true;
      texConflictPending = false;
      updateTexStatusHeader();
      scheduleRenderTexGutter(100);
      scheduleRenderTexHighlight(15);
      if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      recomputeTexFindMatches(true);
    }

    function replaceTexAll() {
      if (!texTextarea || !texFindInput || !texReplaceInput) return;
      if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
        showToast('当前为只读权限，无法替换源码');
        return;
      }
      const needle = texFindInput.value || '';
      if (!needle) return;
      const repl = texReplaceInput.value || '';
      recomputeTexFindMatches(false);
      if (!texFindMatches.length) {
        showToast(`未找到 "${needle}"`);
        return;
      }
      const esc = needle.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
      const re = new RegExp(esc, texFindCaseSensitive ? 'g' : 'gi');
      const count = texFindMatches.length;
      const nextVal = (texTextarea.value || '').replace(re, () => repl);
      texTextarea.setRangeText(nextVal, 0, texTextarea.value.length, 'start');
      texDirty = true;
      texConflictPending = false;
      updateTexStatusHeader();
      scheduleRenderTexGutter(100);
      scheduleRenderTexHighlight(15);
      if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      recomputeTexFindMatches(false);
      showToast(`已替换全部 ${count} 处匹配`);
    }

    // ---- Phase 1: Modular Project File Tree & Asset Management ----
    async function loadProjectFiles(showToastOnDone = false) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        let data;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          data = await MCP_BRIDGE.callTool(
            'app_list_files',
            {
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            4,
          );
        } else {
          const url = `/api/files${currentFile ? '?file=' + encodeURIComponent(currentFile) : ''}`;
          const res = await fetch(url, { cache: 'no-store' });
          if (!res.ok) return;
          data = await res.json();
        }
        if (!data || !data.ok) return;
        projectFilesData = data;
        projectSymbols = data.symbols || { citations: [], labels: [], macros: [], figures: [] };
        renderProjectFileTree();
        if (showToastOnDone) {
          showToast(`已刷新项目文件树（${(data.files || []).length} 个文件，${(projectSymbols.citations || []).length} 条文献，${(projectSymbols.labels || []).length} 个标签）`);
        }
      } catch (e) {
        console.error('[chengmen] loadProjectFiles error:', e);
      }
    }

    function openTreePrompt(mode, initVal = '', oldRel = '') {
      if (!texTreePromptRow || !texTreePromptInput) return;
      texTreePromptState = { mode, oldRel };
      texTreePromptInput.value = initVal;
      texTreePromptInput.placeholder = mode === 'rename' ? '输入新路径，例如 sections/intro.tex' : '新建路径，例如 sections/new.tex';
      texTreePromptRow.style.display = 'flex';
      texTreePromptInput.focus();
      texTreePromptInput.select();
    }

    function closeTreePrompt() {
      texTreePromptState = null;
      if (texTreePromptRow) texTreePromptRow.style.display = 'none';
    }

    async function callProjectFileAction(payload) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_manage_file',
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          9,
        );
      }
      const res = await fetch('/api/files', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, ...payload }),
      });
      const out = await res.json();
      if (!res.ok || out.error) throw new Error(out.error || `HTTP ${res.status}`);
      return out;
    }

    async function submitTreePrompt() {
      if (!texTreePromptState || !texTreePromptInput) return;
      const val = texTreePromptInput.value.trim().replace(/\\/g, '/');
      if (!val) {
        showToast('请输入有效的相对文件路径');
        return;
      }
      const { mode, oldRel } = texTreePromptState;
      closeTreePrompt();
      try {
        if (mode === 'create') {
          const out = await callProjectFileAction({ action: 'create_file', rel_path: val });
          await loadProjectFiles(false);
          if (!texDirty) {
            await loadTex(false, false, out.rel || val);
          }
          showToast(`✅ 已新建文件：${out.rel || val}`);
        } else if (mode === 'rename') {
          if (val === oldRel) return;
          const out = await callProjectFileAction({ action: 'rename_file', rel_path: oldRel, new_rel_path: val });
          await loadProjectFiles(false);
          const curRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
          if (curRel === oldRel && !texDirty) {
            await loadTex(false, false, out.rel || val);
          }
          showToast(`✅ 已重命名：${oldRel} → ${out.rel || val}`);
        }
      } catch (e) {
        showToast('文件操作失败: ' + (e?.message || e));
      }
    }

    async function uploadProjectAssetFile(fileObj) {
      if (!fileObj) return;
      if (fileObj.size > 6 * 1024 * 1024) {
        showToast('单张资源文件不能超过 6 MiB');
        return;
      }
      const safeName = (fileObj.name || 'figure.png').replace(/[^a-zA-Z0-9._\-]/g, '_');
      const relPath = `figures/${safeName}`;
      try {
        const b64 = await new Promise((resolve, reject) => {
          const reader = new FileReader();
          reader.onload = () => resolve(String(reader.result || ''));
          reader.onerror = () => reject(new Error('读取本地文件失败'));
          reader.readAsDataURL(fileObj);
        });
        const out = await callProjectFileAction({
          action: 'upload_asset',
          rel_path: relPath,
          content_b64: b64,
          overwrite: true,
        });
        await loadProjectFiles(false);
        showToast(`✅ 已上传图表至 ${out.rel || relPath}`);
        openAssetPreview(out.rel || relPath);
      } catch (e) {
        showToast('上传图表失败: ' + (e?.message || e));
      }
    }

    function closeAssetPreview() {
      if (texAssetPreview) texAssetPreview.classList.remove('open');
      currentAssetSnippet = '';
    }

    async function openAssetPreview(relPath) {
      if (!texAssetPreview || !relPath) return;
      try {
        let data;
        if (IS_MCP_APP) {
          data = await MCP_BRIDGE.callTool(
            'app_manage_file',
            {
              action: 'preview_asset',
              rel_path: relPath,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            8,
          );
        } else {
          const qs = `rel=${encodeURIComponent(relPath)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
          const res = await fetch(`/api/asset?${qs}`, { cache: 'no-store' });
          data = await res.json();
          if (!res.ok || data.error) throw new Error(data.error || `HTTP ${res.status}`);
        }
        currentAssetSnippet = data.include_snippet || `\\includegraphics[width=\\linewidth]{${relPath}}`;
        if (texAssetTitle) texAssetTitle.textContent = `🖼 ${data.rel || relPath}`;
        if (texAssetImg) {
          if (data.data_uri) {
            texAssetImg.src = data.data_uri;
            texAssetImg.style.display = 'block';
          } else {
            texAssetImg.style.display = 'none';
          }
        }
        if (texAssetMeta) {
          const kb = data.size ? `${(data.size / 1024).toFixed(1)} KiB` : '';
          const dim = (data.width && data.height) ? `${data.width}×${data.height}px` : '';
          texAssetMeta.textContent = [data.mime || '', kb, dim].filter(Boolean).join(' · ');
        }
        if (texAssetCode) texAssetCode.textContent = currentAssetSnippet;
        texAssetPreview.classList.add('open');
      } catch (e) {
        showToast('预览资源失败: ' + (e?.message || e));
      }
    }

    function renderProjectFileTree() {
      if (!texTreeList) return;
      const files = (projectFilesData && Array.isArray(projectFilesData.files)) ? projectFilesData.files : [];
      texTreeList.textContent = '';
      if (!files.length) {
        const empty = document.createElement('div');
        empty.className = 'muted';
        empty.style.padding = '8px 6px';
        empty.style.fontSize = '11px';
        empty.textContent = '暂无项目文件';
        texTreeList.appendChild(empty);
        return;
      }
      const activeRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
      const groups = [
        ['tex', '📄 TeX 源码'],
        ['bib', '📚 参考文献'],
        ['style', '🎨 样式与宏'],
        ['asset', '🖼 图表资源'],
        ['other', '📝 其他'],
      ];
      const frag = document.createDocumentFragment();
      groups.forEach(([gk, gtitle]) => {
        const list = files.filter(f => f.kind === gk);
        if (!list.length) return;
        const gh = document.createElement('div');
        gh.className = 'tex-tree-group';
        gh.textContent = `${gtitle} (${list.length})`;
        frag.appendChild(gh);
        list.forEach(f => {
          const row = document.createElement('div');
          row.className = 'tex-tree-item' + (f.rel === activeRel ? ' active' : '');
          row.title = f.rel;

          const main = document.createElement('div');
          main.className = 'tex-tree-item-main';
          const ico = document.createElement('span');
          ico.textContent = f.is_root ? '★' : (gk === 'tex' ? '📄' : (gk === 'bib' ? '📚' : (gk === 'asset' ? '🖼' : '⚙')));
          const nm = document.createElement('span');
          nm.className = 'tex-tree-name';
          nm.textContent = f.rel;
          main.appendChild(ico);
          main.appendChild(nm);
          row.appendChild(main);

          const meta = document.createElement('div');
          meta.className = 'tex-tree-meta';
          if (f.locked_count > 0) {
            const lk = document.createElement('span');
            lk.textContent = `🔒${f.locked_count}`;
            lk.style.color = '#38bdf8';
            meta.appendChild(lk);
          }
          if (!f.is_root && f.locked_count === 0) {
            const renBtn = document.createElement('button');
            renBtn.className = 'tex-tree-rename';
            renBtn.textContent = '✎';
            renBtn.title = `重命名 ${f.rel}`;
            renBtn.onclick = (e) => {
              e.stopPropagation();
              openTreePrompt('rename', f.rel, f.rel);
            };
            meta.appendChild(renBtn);
          }
          row.appendChild(meta);

          row.onclick = async () => {
            if (f.editable) {
              closeAssetPreview();
              if (f.rel === activeRel) return;
              if (texDirty) {
                showToast(`当前 ${activeRel} 有未保存修改，请先按 Ctrl+S 保存或点「重读」后再切换`);
                return;
              }
              await loadTex(false, false, f.rel);
              showToast(`已打开 ${f.rel}`);
            } else {
              openAssetPreview(f.rel);
            }
          };
          frag.appendChild(row);
        });
      });
      texTreeList.appendChild(frag);
    }

    // ---- Phase 1: Bidirectional SyncTeX Jump ----
    function flashSynctexPdfRect(pageNum, rect) {
      if (!Array.isArray(rect) || rect.length < 4) return;
      const pageCard = viewer.querySelector(`.page-card[data-page="${pageNum}"]`);
      if (!pageCard) {
        jumpToPage(pageNum);
        return;
      }
      suppressAutoFollowBriefly(750);
      viewerScrollLockSeq += 1;
      currentPage = pageNum;
      pageInput.value = pageNum;
      ensureMcpPageLoaded(pageNum, 8);
      const cardRect = pageCard.getBoundingClientRect();
      const vRect = viewer.getBoundingClientRect();
      const cardTopInViewer = cardRect.top - vRect.top + viewer.scrollTop;
      const cardLeftInViewer = cardRect.left - vRect.left + viewer.scrollLeft;
      const targetY = cardTopInViewer + rect[1] * pageCard.clientHeight - Math.max(48, viewer.clientHeight * 0.28);
      const midX = cardLeftInViewer + ((rect[0] + rect[2]) / 2) * pageCard.clientWidth;
      const targetX = viewer.scrollWidth > viewer.clientWidth + 4 ? Math.max(0, midX - viewer.clientWidth / 2) : 0;
      viewer.scrollTo({ left: targetX, top: Math.max(0, targetY), behavior: 'smooth' });

      viewer.querySelectorAll('.synctex-flash-box').forEach(el => el.remove());
      const ov = pageCard.querySelector('.page-overlay');
      if (ov) {
        const box = document.createElement('div');
        box.className = 'synctex-flash-box';
        box.style.left = `${(rect[0] * 100).toFixed(3)}%`;
        box.style.top = `${(rect[1] * 100).toFixed(3)}%`;
        box.style.width = `${Math.max(4, (rect[2] - rect[0]) * 100).toFixed(3)}%`;
        box.style.height = `${Math.max(1.4, (rect[3] - rect[1]) * 100).toFixed(3)}%`;
        ov.appendChild(box);
        if (synctexFlashTimer) clearTimeout(synctexFlashTimer);
        synctexFlashTimer = setTimeout(() => {
          box.remove();
          synctexFlashTimer = null;
        }, 1900);
      }
    }

    function syncPdfHitToZh(pageNum, nx, ny, fallbackItemId = null) {
      const sentHit = (typeof nx === 'number' && typeof ny === 'number')
        ? hitTestSentence(pageNum, nx, ny)
        : null;
      const regHit = sentHit
        ? { id: sentHit.itemId }
        : ((typeof nx === 'number' && typeof ny === 'number') ? hitTestRegion(pageNum, nx, ny) : null);
      const zhId = (regHit && itemById[regHit.id])
        ? regHit.id
        : (fallbackItemId && itemById[fallbackItemId] ? fallbackItemId : null);
      if (!zhId) return { sentHit: null, zhId: null };
      currentPage = pageNum;
      if (pageInput) pageInput.value = pageNum;
      if (sentHit && sentHit.itemId === zhId) {
        activeSent = {
          itemId: sentHit.itemId,
          zhIndices: sentHit.zhIndices || [],
          enIndices: [sentHit.enIdx],
        };
      } else {
        activeSent = null;
      }
      jumpToZhItem(zhId, true);
      renderPdfHoverOverlays();
      requestAnimationFrame(() => {
        updateZhSentenceClasses();
        if (sentHit && sentHit.itemId === zhId && sentHit.zhIndices && sentHit.zhIndices.length) {
          const targetSpan = zhList.querySelector(
            `.zh-card[data-id="${CSS.escape(zhId)}"] .zh-sent[data-sidx="${sentHit.zhIndices[0]}"]`
          );
          if (targetSpan) scrollChildIntoContainer(zhList, targetSpan, 'center', 'smooth');
        }
      });
      return { sentHit: (sentHit && sentHit.itemId === zhId) ? sentHit : null, zhId };
    }

    async function runSynctexForward(explicitLine = null) {
      if (!texTextarea || !currentTex || !currentTex.available) return;
      syncCursorToTexSpan();
      const pos = texTextarea.selectionStart || 0;
      const lineNo = explicitLine || (texTextarea.value.slice(0, pos).split('\n').length);
      const activeRel = currentTex.tex_rel || currentTex.tex || '';
      try {
        let res;
        if (diffPdfState && diffPdfState.active && diffPdfState.isUserBuild && typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase) {
          res = await collabProxyRequest(collabState.apiBase + '/user_synctex', {
            method: 'POST',
            payload: { user: collabState.user, direction: 'forward', tex_rel: activeRel || undefined, line: lineNo, col: 1 },
            timeout: 15,
          });
        } else if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_synctex',
            {
              direction: 'forward',
              tex_rel: activeRel || undefined,
              line: lineNo,
              col: 1,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            9,
          );
        } else {
          const qs = `dir=forward&line=${encodeURIComponent(lineNo)}&tex_rel=${encodeURIComponent(activeRel)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
          const httpRes = await fetch(`/api/synctex?${qs}`, { cache: 'no-store' });
          res = await httpRes.json();
        }
        if (res && res.ok && res.page && Array.isArray(res.rect)) {
          flashSynctexPdfRect(res.page, res.rect);
          const cx = (res.rect[0] + res.rect[2]) * 0.5;
          const cy = (res.rect[1] + res.rect[3]) * 0.5;
          syncPdfHitToZh(res.page, cx, cy, activeTexItemId);
          showToast(`SyncTeX → 第 ${res.page} 页 (${activeRel}:L${lineNo})`);
          return;
        }
      } catch (_) {}
      // Seamless fallback to companion paragraph jump when .synctex.gz is unavailable
      const cid = activeTexItemId || selectedZhId;
      if (cid && itemById[cid]) {
        selectedZhId = cid;
        jumpToZhItem(cid, true);
        jumpToPdfItem(cid, itemById[cid].page || currentPage);
        flashPdfBlock(cid);
        showToast(`已按段落定位至 ${cid}（提示：点击「保存并编译」一次即可启用 SyncTeX 精准行级跳转）`);
      } else {
        showToast('未生成 .synctex.gz 或当前行无 PDF 对应框，请先点击「保存并编译」');
      }
    }

    async function runSynctexInverse(pageNum, xPt, yPt, nx, ny) {
      // Immediately align Chinese companion card & matched sentence on PDF double-click
      const { sentHit, zhId } = syncPdfHitToZh(pageNum, nx, ny);
      try {
        let res;
        if (diffPdfState && diffPdfState.active && diffPdfState.isUserBuild && typeof collabState !== 'undefined' && collabState.connected && collabState.apiBase) {
          res = await collabProxyRequest(collabState.apiBase + '/user_synctex', {
            method: 'POST',
            payload: { user: collabState.user, direction: 'inverse', page: pageNum, x: xPt, y: yPt },
            timeout: 15,
          });
        } else if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_synctex',
            {
              direction: 'inverse',
              page: pageNum,
              x: xPt,
              y: yPt,
              pdf_path: currentPdfPath || undefined,
              file: currentFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            9,
          );
        } else {
          const qs = `dir=inverse&page=${encodeURIComponent(pageNum)}&x=${encodeURIComponent(xPt.toFixed(2))}&y=${encodeURIComponent(yPt.toFixed(2))}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
          const httpRes = await fetch(`/api/synctex?${qs}`, { cache: 'no-store' });
          res = await httpRes.json();
        }
        if (res && res.ok && res.tex_rel && res.line) {
          if (rightPaneMode !== 'both') rightPaneMode = 'tex';
          zhVisible = true;
          applyLayoutState(true);
          if (!currentTex || !currentTex.available) {
            await loadTex(false, false, res.tex_rel);
          } else {
            const curRel = currentTex.tex_rel || currentTex.tex || '';
            if (curRel !== res.tex_rel) {
              if (texDirty) {
                showToast(`SyncTeX 命中 ${res.tex_rel}:L${res.line}，但当前 ${curRel} 有未保存修改，请先保存`);
                return;
              }
              await loadTex(false, false, res.tex_rel);
            }
          }
          jumpToTexLine(res.line, res.line, zhId, true);
          syncCursorToTexSpan();
          if (!zhId && activeTexItemId && itemById[activeTexItemId]) {
            jumpToZhItem(activeTexItemId, true);
          }
          const finalId = zhId || activeTexItemId;
          const sentNote = sentHit ? ` · 第 ${sentHit.enIdx + 1} 句` : '';
          showToast(`SyncTeX ← ${res.tex_rel}:L${res.line}${finalId ? ` (${finalId}${sentNote})` : ''}`);
          return;
        }
      } catch (_) {}
      // Fallback to companion paragraph/sentence anchor on double-click when .synctex.gz is not yet built
      if (zhId && itemById[zhId]) {
        await setRightPaneMode('tex', zhId, true);
        if (sentHit) {
          activeSent = {
            itemId: sentHit.itemId,
            zhIndices: sentHit.zhIndices || [],
            enIndices: [sentHit.enIdx],
          };
          renderPdfHoverOverlays();
          requestAnimationFrame(() => updateZhSentenceClasses());
        }
        showToast(`已对齐 ${zhId}${sentHit ? ` 第 ${sentHit.enIdx + 1} 句` : ''}（编译一次后可启用 SyncTeX 精确行反跳）`);
      } else {
        showToast('尚未生成 .synctex.gz，请点击右侧「保存并编译」以开启双击 PDF 精确反跳源码');
      }
    }

    // ---- Phase 1: Built-In Git / GitHub Sync Panel ----
    async function callGitApi(action, message = null) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_git_sync',
          {
            action,
            message: message || undefined,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          8,
        );
      }
      if (action === 'status' || action === 'diff') {
        const qs = `action=${encodeURIComponent(action)}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
        const res = await fetch(`/api/git?${qs}`, { cache: 'no-store' });
        return await res.json();
      }
      const res = await fetch('/api/git', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, action, message }),
      });
      return await res.json();
    }

    function renderGitPopover(st) {
      gitStateData = st;
      if (gitMenuBtn) {
        if (st && st.is_repo && st.branch) {
          const chCnt = Array.isArray(st.changes) ? st.changes.length : 0;
          const badge = chCnt > 0 ? ` •${chCnt}` : '';
          const shortBr = st.branch.length > 13 ? st.branch.slice(0, 12) + '…' : st.branch;
          gitMenuBtn.textContent = `⎇ ${shortBr}${badge}`;
          gitMenuBtn.title = `本地 Git / GitHub 协作同步（分支：${st.branch}${chCnt > 0 ? `，${chCnt} 项待提交改动` : ''}）`;
          gitMenuBtn.classList.toggle('active', chCnt > 0 || (st.ahead || 0) > 0 || (st.behind || 0) > 0);
        } else {
          gitMenuBtn.textContent = '⎇ Git';
          gitMenuBtn.title = '本地 Git / GitHub 协作同步（拉取、Diff 预览、一键提交推送）';
          gitMenuBtn.classList.remove('active');
        }
      }
      if (!gitBranchBadge || !gitChangesList || !gitCommitsList) return;
      if (!st || !st.is_repo) {
        gitBranchBadge.textContent = '⎇ 未初始化 Git 仓库';
        if (gitAbPill) gitAbPill.style.display = 'none';
        if (gitStatusNote) gitStatusNote.textContent = st?.error || '当前论文目录尚未关联 Git 仓库。';
        gitChangesList.textContent = '';
        gitCommitsList.textContent = '';
        if (gitPullBtn) gitPullBtn.disabled = true;
        if (gitDiffBtn) gitDiffBtn.disabled = true;
        if (gitPushBtn) gitPushBtn.disabled = true;
        return;
      }
      if (gitPullBtn) gitPullBtn.disabled = gitBusy;
      if (gitDiffBtn) gitDiffBtn.disabled = gitBusy;
      if (gitPushBtn) gitPushBtn.disabled = gitBusy;
      gitBranchBadge.textContent = `⎇ ${st.branch || 'HEAD'}`;
      if (gitAbPill) {
        const ab = [];
        if (st.ahead > 0) ab.push(`↑${st.ahead}`);
        if (st.behind > 0) ab.push(`↓${st.behind}`);
        gitAbPill.textContent = ab.join(' ');
        gitAbPill.style.display = ab.length ? 'inline-block' : 'none';
      }
      if (gitStatusNote) {
        gitStatusNote.textContent = st.remote_url ? `远端：${st.remote_url}` : '本地仓库（未配置远端 origin）';
      }

      gitChangesList.textContent = '';
      const changes = Array.isArray(st.changes) ? st.changes : [];
      if (!changes.length) {
        const cleanEl = document.createElement('div');
        cleanEl.className = 'muted';
        cleanEl.textContent = '✅ 工作区干净，无待提交改动';
        gitChangesList.appendChild(cleanEl);
      } else {
        changes.forEach(ch => {
          const row = document.createElement('div');
          row.className = 'git-change-row';
          const tag = document.createElement('span');
          tag.className = 'git-st-tag';
          tag.textContent = ch.status || 'M';
          const pEl = document.createElement('span');
          pEl.textContent = ch.path || '';
          pEl.style.overflow = 'hidden';
          pEl.style.textOverflow = 'ellipsis';
          pEl.style.whiteSpace = 'nowrap';
          row.appendChild(tag);
          row.appendChild(pEl);
          gitChangesList.appendChild(row);
        });
      }

      gitCommitsList.textContent = '';
      const commits = Array.isArray(st.commits) ? st.commits : (Array.isArray(st.recent_commits) ? st.recent_commits : []);
      if (commits.length) {
        const title = document.createElement('div');
        title.className = 'muted';
        title.style.fontSize = '10px';
        title.textContent = '最近提交';
        gitCommitsList.appendChild(title);
        commits.slice(0, 6).forEach(c => {
          const row = document.createElement('div');
          row.className = 'git-commit-row';
          const sha = document.createElement('span');
          sha.className = 'git-commit-sha';
          sha.textContent = c.hash || '';
          const sub = document.createElement('span');
          sub.className = 'git-commit-sub';
          sub.textContent = c.subject || '';
          const dt = c.date || c.when || '';
          sub.title = `${c.hash} ${c.subject} (${dt})`;
          const wh = document.createElement('span');
          wh.textContent = dt;
          wh.style.flexShrink = '0';
          row.appendChild(sha);
          row.appendChild(sub);
          row.appendChild(wh);
          gitCommitsList.appendChild(row);
        });
      }
    }

    async function loadGitStatus(silent = false) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        const res = await callGitApi('status');
        renderGitPopover(res);
      } catch (e) {
        if (!silent) showToast('读取 Git 状态失败: ' + (e?.message || e));
      }
    }

    async function runGitDiff() {
      if (!gitDiffBox || gitBusy) return;
      if (gitDiffBox.classList.contains('open')) {
        gitDiffBox.classList.remove('open');
        return;
      }
      gitBusy = true;
      try {
        const res = await callGitApi('diff');
        const txt = (res && res.diff) ? res.diff : '（当前工作区无已跟踪文件改动 Diff）';
        gitDiffBox.textContent = '';
        const frag = document.createDocumentFragment();
        txt.split('\n').forEach((ln, idx, arr) => {
          const sp = document.createElement('span');
          if (ln.startsWith('+') && !ln.startsWith('+++')) sp.className = 'git-diff-add';
          else if (ln.startsWith('-') && !ln.startsWith('---')) sp.className = 'git-diff-del';
          else if (ln.startsWith('@@') || ln.startsWith('diff --git')) sp.className = 'git-diff-hunk';
          sp.textContent = ln + (idx < arr.length - 1 ? '\n' : '');
          frag.appendChild(sp);
        });
        gitDiffBox.appendChild(frag);
        gitDiffBox.classList.add('open');
      } catch (e) {
        showToast('获取 Diff 失败: ' + (e?.message || e));
      } finally {
        gitBusy = false;
      }
    }

    async function runGitPull() {
      if (gitBusy) return;
      gitBusy = true;
      if (gitPullBtn) gitPullBtn.textContent = '⏳ 拉取中...';
      try {
        const res = await callGitApi('pull');
        renderGitPopover(res);
        if (res && res.ok) {
          showToast('✅ Git Pull 完成，正在同步本地文件...');
          await Promise.all([loadMeta(true, false), loadZh(false), loadProjectFiles(false)]);
          if (isTexPaneVisible() && !texDirty) await loadTex(true, false);
        } else {
          showToast('Git Pull 失败: ' + (res?.error || '请检查冲突或网络'));
        }
      } catch (e) {
        showToast('Git Pull 异常: ' + (e?.message || e));
      } finally {
        gitBusy = false;
        if (gitPullBtn) gitPullBtn.textContent = '⬇ Pull 拉取';
        if (gitStateData) renderGitPopover(gitStateData);
      }
    }

    async function runGitPush() {
      if (gitBusy) return;
      if (texDirty) {
        const savedOk = await saveTexContent(false);
        if (!savedOk) return;
      }
      const msg = (gitCommitMsg?.value || '').trim() || 'Update manuscript via Chengmen Paper Viewer';
      gitBusy = true;
      if (gitPushBtn) gitPushBtn.textContent = '⏳ 推送中...';
      try {
        const res = await callGitApi('push', msg);
        renderGitPopover(res);
        if (res && res.ok) {
          if (gitCommitMsg) gitCommitMsg.value = '';
          if (gitDiffBox) gitDiffBox.classList.remove('open');
          showToast(res.committed ? `✅ 已提交并推送至 ${res.branch || '远端'}` : `✅ 已推送至 ${res.branch || '远端'}`);
        } else {
          showToast('Git 推送失败: ' + (res?.error || '请检查远端权限或先 Pull'));
        }
      } catch (e) {
        showToast('Git 推送异常: ' + (e?.message || e));
      } finally {
        gitBusy = false;
        if (gitPushBtn) gitPushBtn.textContent = '⬆ 推送';
        if (gitStateData) renderGitPopover(gitStateData);
      }
    }

    // ---- Phase 2: Threaded Review Comments, Version History & Diff PDF Mode ----
    function renderColorizedDiffInto(preEl, diffText) {
      if (!preEl) return;
      preEl.textContent = '';
      const frag = document.createDocumentFragment();
      const txt = diffText || '（无文本改动 Diff）';
      txt.split('\n').forEach((ln, idx, arr) => {
        const sp = document.createElement('span');
        if (ln.startsWith('+') && !ln.startsWith('+++')) sp.className = 'git-diff-add';
        else if (ln.startsWith('-') && !ln.startsWith('---')) sp.className = 'git-diff-del';
        else if (ln.startsWith('@@') || ln.startsWith('diff --git')) sp.className = 'git-diff-hunk';
        sp.textContent = ln + (idx < arr.length - 1 ? '\n' : '');
        frag.appendChild(sp);
      });
      preEl.appendChild(frag);
      preEl.classList.add('open');
    }

    function buildCommentTargetFromActiveContext() {
      const id = selectedZhId || (activeSent && activeSent.itemId) || '';
      if (!id || !itemById[id]) return null;
      const it = itemById[id];
      const fInfo = (currentTex && currentTex.item_files) ? currentTex.item_files[id] : null;
      const span = (fInfo && Array.isArray(fInfo.span)) ? fInfo.span : getSpanForItem(id, false);
      let quote = '';
      if (activeSent && activeSent.itemId === id && Array.isArray(activeSent.enIndices) && activeSent.enIndices.length && it.sent_map && Array.isArray(it.sent_map.en_sents)) {
        quote = activeSent.enIndices
          .map(idx => (it.sent_map.en_sents[idx] && it.sent_map.en_sents[idx].text) || '')
          .filter(Boolean)
          .join(' ')
          .trim()
          .slice(0, 240);
      }
      if (!quote && it.en_preview) {
        quote = String(it.en_preview).trim().slice(0, 200);
      }
      return {
        item_id: id,
        tex_rel: (fInfo && fInfo.rel) ? fInfo.rel : (currentTex && currentTex.tex_rel ? currentTex.tex_rel : ''),
        line_start: span && span[0] ? Number(span[0]) : null,
        line_end: span && span[1] ? Number(span[1]) : (span && span[0] ? Number(span[0]) : null),
        quote,
        autoBound: true,
      };
    }

    function syncCommentDraftTargetFromActive(force = false) {
      if (!force && commentDraftExplicitGeneral) {
        updateCommentComposerTarget();
        return;
      }
      if (!force && commentDraftTarget && !commentDraftTarget.autoBound) {
        updateCommentComposerTarget();
        return;
      }
      commentDraftTarget = buildCommentTargetFromActiveContext();
      updateCommentComposerTarget();
    }

    async function focusCommentThreadFromPdf(threadId, itemId = '') {
      if (itemId && itemById[itemId]) {
        selectedZhId = itemId;
        flashPdfBlock(itemId);
      }
      const allThreads = (commentsData && Array.isArray(commentsData.threads)) ? commentsData.threads : [];
      const found = allThreads.find(t => t.id === threadId);
      if (found && found.status === 'resolved' && commentsFilterMode !== 'all') {
        commentsFilterMode = 'all';
      }
      await setRightPaneMode('comments');
      requestAnimationFrame(() => {
        if (!commentsList) return;
        const card = commentsList.querySelector(`.comment-thread[data-thread-id="${CSS.escape(threadId)}"]`);
        if (!card) return;
        const scrollWrap = commentsList.closest('.subview-scroll');
        if (scrollWrap) scrollChildIntoContainer(scrollWrap, card, 'center', 'smooth');
        card.classList.add('is-flash');
        setTimeout(() => card.classList.remove('is-flash'), 1600);
      });
    }

    function updateCommentComposerTarget() {
      if (!commentTargetLabel) return;
      if (!commentDraftTarget) {
        commentTargetLabel.textContent = '新建全稿批注（点击 PDF 句子/段落或点「📍 绑定当前句」可绑定位置）';
        if (commentClearTargetBtn) commentClearTargetBtn.style.display = 'none';
        if (commentBindActiveBtn) {
          commentBindActiveBtn.style.display = (selectedZhId && itemById[selectedZhId]) ? 'inline-flex' : 'none';
        }
        if (commentTargetQuote) { commentTargetQuote.style.display = 'none'; commentTargetQuote.textContent = ''; }
        return;
      }
      const parts = [];
      if (commentDraftTarget.item_id) parts.push(commentDraftTarget.item_id);
      if (commentDraftTarget.tex_rel) {
        const lnS = commentDraftTarget.line_start ? `:L${commentDraftTarget.line_start}` : '';
        parts.push(`${commentDraftTarget.tex_rel}${lnS}`);
      }
      const prefix = commentDraftTarget.autoBound ? '自动定位：' : '定位批注：';
      commentTargetLabel.textContent = `${prefix}${parts.join(' · ') || '当前选区'}`;
      if (commentClearTargetBtn) commentClearTargetBtn.style.display = 'inline-flex';
      if (commentBindActiveBtn) commentBindActiveBtn.style.display = 'none';
      if (commentTargetQuote) {
        if (commentDraftTarget.quote) {
          commentTargetQuote.textContent = commentDraftTarget.quote.slice(0, 220);
          commentTargetQuote.style.display = 'block';
        } else {
          commentTargetQuote.style.display = 'none';
        }
      }
    }

    async function openCommentForTarget(target) {
      commentDraftExplicitGeneral = false;
      commentDraftTarget = target ? { ...target, autoBound: false } : buildCommentTargetFromActiveContext();
      updateCommentComposerTarget();
      await setRightPaneMode('comments');
      if (commentNewText) commentNewText.focus();
    }

    async function callCommentsApi(payload) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_comments',
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          7,
        );
      }
      if (payload.action === 'list' || payload.action === 'export_markdown') {
        const qs = `action=${encodeURIComponent(payload.action)}${payload.include_resolved ? '&include_resolved=1' : ''}${currentFile ? '&file=' + encodeURIComponent(currentFile) : ''}`;
        const res = await fetch(`/api/comments?${qs}`, { cache: 'no-store' });
        return await res.json();
      }
      const res = await fetch('/api/comments', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
        body: JSON.stringify({ file: currentFile, ...payload }),
      });
      return await res.json();
    }

    function sendCommentThreadToAgent(thread) {
      if (!thread) return;
      const item = thread.item_id ? itemById[thread.item_id] : null;
      const msgsText = (thread.messages || [])
        .map(m => `- ${m.author || 'Reviewer'} (${m.created_at || ''}): ${m.text || ''}`)
        .join('\n');
      const locTag = [thread.item_id, thread.tex_rel ? `${thread.tex_rel}${thread.line_start ? ':L' + thread.line_start : ''}` : ''].filter(Boolean).join(' · ');
      const prompt = [
        `请根据以下合作者审稿批注修改论文 ${currentFile || ''}（若对应段落已锁定，请先给出修改方案不要直接改源码）：`,
        locTag ? `目标位置：${locTag}` : '',
        thread.quote ? `引用片段：${thread.quote}` : '',
        '',
        '批注记录：',
        msgsText,
        item ? `\n段落上下文：\n${formatItemContextMarkdown(item, thread.quote || '')}` : '',
      ].filter(Boolean).join('\n');

      if (IS_MCP_APP && MCP_BRIDGE) {
        MCP_BRIDGE.sendMessage(prompt).then(r => {
          showToast(r && r.ok ? `已将批注 ${thread.id} 发给 Agent 修改` : '发送给 Agent 失败');
        }).catch(() => showToast('发送给 Agent 失败'));
      } else {
        copyTextToClipboard(prompt).then(ok => showToast(ok ? '已复制批注修改指令到剪贴板' : '复制失败'));
      }
    }

    function renderCommentsList() {
      if (!commentsList) return;
      const openCnt = commentsData ? (commentsData.open_count || 0) : 0;
      if (commentsCountPill) {
        commentsCountPill.textContent = String(openCnt);
        commentsCountPill.style.display = openCnt > 0 ? 'inline-block' : 'none';
      }
      if (commentsFilterOpenBtn) commentsFilterOpenBtn.classList.toggle('active', commentsFilterMode === 'open');
      if (commentsFilterAllBtn) commentsFilterAllBtn.classList.toggle('active', commentsFilterMode === 'all');

      commentsList.textContent = '';
      const allThreads = (commentsData && Array.isArray(commentsData.threads)) ? commentsData.threads : [];
      const shown = allThreads.filter(t => commentsFilterMode === 'all' || t.status !== 'resolved');
      if (!shown.length) {
        const empty = document.createElement('div');
        empty.className = 'zh-empty';
        empty.textContent = commentsFilterMode === 'open' ? '当前没有未解决的审稿批注。' : '暂无审稿批注。';
        commentsList.appendChild(empty);
        renderPdfCommentOverlays();
        return;
      }

      const frag = document.createDocumentFragment();
      shown.forEach(t => {
        const isRes = t.status === 'resolved';
        const card = document.createElement('div');
        card.className = 'comment-thread' + (isRes ? ' is-resolved' : '');
        card.dataset.threadId = t.id || '';

        const head = document.createElement('div');
        head.className = 'comment-thread-head';
        const left = document.createElement('div');
        left.style.display = 'flex';
        left.style.alignItems = 'center';
        left.style.gap = '5px';

        const stBadge = document.createElement('span');
        stBadge.className = 'badge';
        stBadge.textContent = isRes ? '✅ 已解决' : '💬 待处理';
        left.appendChild(stBadge);

        const locParts = [];
        if (t.item_id) locParts.push(t.item_id);
        if (t.tex_rel) locParts.push(`${t.tex_rel}${t.line_start ? ':L' + t.line_start : ''}`);
        if (locParts.length) {
          const locBtn = document.createElement('button');
          locBtn.type = 'button';
          locBtn.className = 'comment-loc-btn';
          locBtn.textContent = locParts.join(' · ');
          locBtn.title = '点击定位到 PDF 对应句子与源码行';
          locBtn.onclick = async () => {
            if (t.item_id && itemById[t.item_id]) {
              const it = itemById[t.item_id];
              selectedZhId = t.item_id;
              const matchedEn = t.quote ? findMatchingEnSentIndices(it, t.quote) : [];
              if (matchedEn.length) {
                const zhSet = new Set();
                matchedEn.forEach(ei => {
                  const es = it.sent_map && it.sent_map.en_sents && it.sent_map.en_sents[ei];
                  if (es && Array.isArray(es.zh)) es.zh.forEach(zi => zhSet.add(zi));
                });
                activeSent = { itemId: t.item_id, zhIndices: Array.from(zhSet), enIndices: matchedEn };
                const rects = getEnRectsFor(t.item_id, matchedEn);
                jumpToPdfRects(rects, t.item_id, it.page || currentPage);
                renderPdfOverlays();
              } else {
                activeSent = null;
                jumpToPdfItem(t.item_id, it.page || currentPage);
              }
              flashPdfBlock(t.item_id);
            } else if (t.tex_rel && t.line_start) {
              await setRightPaneMode('tex');
              if (!texDirty && currentTex && (currentTex.tex_rel || currentTex.tex) !== t.tex_rel) {
                await loadTex(false, false, t.tex_rel);
              }
              jumpToTexLine(t.line_start, t.line_end || t.line_start, null, true);
            }
          };
          left.appendChild(locBtn);
        }
        head.appendChild(left);

        const timeEl = document.createElement('span');
        timeEl.className = 'muted';
        timeEl.style.fontSize = '10px';
        timeEl.textContent = t.updated_at || t.created_at || '';
        head.appendChild(timeEl);
        card.appendChild(head);

        if (t.quote) {
          const qEl = document.createElement('div');
          qEl.className = 'comment-quote';
          qEl.textContent = t.quote;
          card.appendChild(qEl);
        }

        (t.messages || []).forEach(m => {
          const mBox = document.createElement('div');
          mBox.className = 'comment-msg';
          const mMeta = document.createElement('div');
          mMeta.className = 'comment-msg-meta';
          const auth = document.createElement('span');
          auth.className = 'comment-msg-author';
          auth.textContent = m.author || 'Author';
          const dt = document.createElement('span');
          dt.textContent = m.created_at || '';
          mMeta.appendChild(auth);
          mMeta.appendChild(dt);
          const mBody = document.createElement('div');
          mBody.className = 'comment-msg-body';
          mBody.textContent = m.text || '';
          mBox.appendChild(mMeta);
          mBox.appendChild(mBody);
          card.appendChild(mBox);
        });

        const repRow = document.createElement('div');
        repRow.className = 'comment-reply-row';
        const repInput = document.createElement('input');
        repInput.type = 'text';
        repInput.placeholder = '输入回复...';
        const repBtn = document.createElement('button');
        repBtn.type = 'button';
        repBtn.textContent = '回复';
        const doReply = async () => {
          const txt = repInput.value.trim();
          if (!txt) return;
          const author = (commentAuthorInput?.value || 'Author').trim() || 'Author';
          const res = await callCommentsApi({ action: 'reply', thread_id: t.id, author, text: txt });
          if (res && res.ok) {
            commentsData = res;
            renderCommentsList();
            if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          }
        };
        repBtn.onclick = doReply;
        repInput.onkeydown = (e) => { if (e.key === 'Enter') { e.preventDefault(); doReply(); } };
        repRow.appendChild(repInput);
        repRow.appendChild(repBtn);
        card.appendChild(repRow);

        const acts = document.createElement('div');
        acts.className = 'comment-actions-row';

        const aiBtn = document.createElement('button');
        aiBtn.type = 'button';
        aiBtn.className = 'tex-compile-btn';
        aiBtn.textContent = IS_MCP_APP ? '✨ 交 AI 按批注修改' : '📋 复制 AI 修改指令';
        aiBtn.onclick = () => sendCommentThreadToAgent(t);
        acts.appendChild(aiBtn);

        const resBtn = document.createElement('button');
        resBtn.type = 'button';
        resBtn.textContent = isRes ? '↺ 重新打开' : '✅ 标记已解决';
        resBtn.onclick = async () => {
          const res = await callCommentsApi({ action: isRes ? 'reopen' : 'resolve', thread_id: t.id });
          if (res && res.ok) {
            commentsData = res;
            renderCommentsList();
            if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          }
        };
        acts.appendChild(resBtn);

        const hasAnchor = Boolean(t.item_id || t.tex_rel);
        const bindBtn = document.createElement('button');
        bindBtn.type = 'button';
        bindBtn.textContent = hasAnchor ? '🔗 改绑当前句' : '🔗 绑定当前句';
        bindBtn.title = hasAnchor
          ? '将这条批注重新绑定到左侧当前选中的 PDF 句子/段落'
          : '将这条全稿批注绑定到左侧当前选中的 PDF 句子/段落';
        bindBtn.onclick = async () => {
          const ctx = buildCommentTargetFromActiveContext();
          if (!ctx || !ctx.item_id) {
            showToast('请先在左侧 PDF 点击要对应的句子或段落');
            return;
          }
          try {
            const res = await callCommentsApi({
              action: 'reanchor_thread',
              thread_id: t.id,
              item_id: ctx.item_id,
              tex_rel: ctx.tex_rel || '',
              line_start: ctx.line_start || null,
              line_end: ctx.line_end || null,
              quote: ctx.quote || '',
            });
            if (res && res.ok) {
              commentsData = res;
              renderCommentsList();
              renderZhPane(true);
              if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
              showToast(hasAnchor ? `🔗 已改绑批注至 ${ctx.item_id}` : `🔗 已绑定批注至 ${ctx.item_id}`);
            }
          } catch (e) {
            showToast('绑定批注失败: ' + (e?.message || e));
          }
        };
        acts.appendChild(bindBtn);

        if (hasAnchor) {
          const unbindBtn = document.createElement('button');
          unbindBtn.type = 'button';
          unbindBtn.textContent = '✕ 取消绑定';
          unbindBtn.title = '取消当前位置绑定，恢复为全稿批注并移除 PDF 标点';
          unbindBtn.onclick = async () => {
            try {
              const res = await callCommentsApi({
                action: 'reanchor_thread',
                thread_id: t.id,
                item_id: '',
                tex_rel: '',
                line_start: null,
                line_end: null,
                quote: '',
              });
              if (res && res.ok) {
                commentsData = res;
                renderCommentsList();
                renderZhPane(true);
                if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
                showToast('已取消批注位置绑定');
              }
            } catch (e) {
              showToast('取消绑定失败: ' + (e?.message || e));
            }
          };
          acts.appendChild(unbindBtn);
        }

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.textContent = '🗑 删除';
        delBtn.onclick = async () => {
          const res = await callCommentsApi({ action: 'delete_thread', thread_id: t.id });
          if (res && res.ok) {
            commentsData = res;
            renderCommentsList();
            if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          }
        };
        acts.appendChild(delBtn);

        card.appendChild(acts);
        frag.appendChild(card);
      });
      commentsList.appendChild(frag);
      renderPdfCommentOverlays();
    }

    async function loadComments(silent = true) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        const res = await callCommentsApi({ action: 'list' });
        if (res && res.ok) {
          commentsData = res;
          renderCommentsList();
        }
      } catch (e) {
        if (!silent) showToast('读取批注失败: ' + (e?.message || e));
      }
    }

    async function callHistoryApi(payload) {
      if (IS_MCP_APP) {
        return await MCP_BRIDGE.callTool(
          'app_git_history',
          {
            ...payload,
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
          },
          7,
        );
      }
      if (payload.action === 'restore_file') {
        const res = await fetch('/api/history', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
          body: JSON.stringify({ file: currentFile, ...payload }),
        });
        return await res.json();
      }
      const qs = new URLSearchParams({ action: payload.action || 'timeline' });
      if (currentFile) qs.set('file', currentFile);
      if (payload.rev) qs.set('rev', payload.rev);
      if (payload.rev_a) qs.set('rev_a', payload.rev_a);
      if (payload.rev_b) qs.set('rev_b', payload.rev_b);
      if (payload.rel_path) qs.set('rel', payload.rel_path);
      if (payload.limit) qs.set('limit', String(payload.limit));
      const res = await fetch(`/api/history?${qs.toString()}`, { cache: 'no-store' });
      return await res.json();
    }

    function populateHistoryRevDropdowns(data) {
      if (!histRevASelect || !histRevBSelect) return;
      const prevA = histRevASelect.value;
      const prevB = histRevBSelect.value;
      const commits = Array.isArray(data?.commits) ? data.commits : [];
      const branches = Array.isArray(data?.branches) ? data.branches : [];
      const tags = Array.isArray(data?.tags) ? data.tags : [];

      const fillSel = (sel, includeWorktree) => {
        sel.textContent = '';
        if (includeWorktree) {
          const opt = document.createElement('option');
          opt.value = 'WORKTREE';
          opt.textContent = '当前工作区 (WORKTREE)';
          sel.appendChild(opt);
        }
        commits.forEach((c, idx) => {
          const opt = document.createElement('option');
          opt.value = c.short_hash;
          opt.textContent = `${c.short_hash}${idx === 0 ? ' (HEAD)' : ''} · ${c.date} · ${(c.subject || '').slice(0, 28)}`;
          sel.appendChild(opt);
        });
        branches.forEach(b => {
          const opt = document.createElement('option');
          opt.value = b;
          opt.textContent = `分支: ${b}`;
          sel.appendChild(opt);
        });
        tags.forEach(t => {
          const opt = document.createElement('option');
          opt.value = t;
          opt.textContent = `标签: ${t}`;
          sel.appendChild(opt);
        });
      };

      fillSel(histRevASelect, false);
      fillSel(histRevBSelect, true);
      if (prevA && Array.from(histRevASelect.options).some(o => o.value === prevA)) {
        histRevASelect.value = prevA;
      } else if (commits.length >= 2) {
        histRevASelect.value = commits[1].short_hash;
      } else if (commits.length === 1) {
        histRevASelect.value = commits[0].short_hash;
      }
      if (prevB && Array.from(histRevBSelect.options).some(o => o.value === prevB)) {
        histRevBSelect.value = prevB;
      } else {
        histRevBSelect.value = 'WORKTREE';
      }
    }

    async function runHistoryCompare() {
      const ra = histRevASelect?.value;
      const rb = histRevBSelect?.value || 'WORKTREE';
      if (!ra) { showToast('请先选择旧版本 (Base)'); return; }
      try {
        const res = await callHistoryApi({ action: 'compare_revs', rev_a: ra, rev_b: rb });
        if (!res || !res.ok) {
          showToast('对比失败: ' + (res?.error || 'unknown error'));
          return;
        }
        const files = Array.isArray(res.files) ? res.files : [];
        if (histDiffSummary) {
          histDiffSummary.textContent = `${ra} → ${rb}：共 ${files.length} 个文件变动${res.truncated ? '（Diff 已截断）' : ''}`;
        }
        if (histCompareFiles) {
          histCompareFiles.textContent = '';
          files.forEach(f => {
            const row = document.createElement('div');
            row.className = 'hist-file-row';
            const lbl = document.createElement('span');
            lbl.textContent = `[${f.status}] ${f.path}`;
            row.appendChild(lbl);
            histCompareFiles.appendChild(row);
          });
        }
        renderColorizedDiffInto(histDiffBox, res.diff || '（两个版本之间无文本差异）');
      } catch (e) {
        showToast('版本对比失败: ' + (e?.message || e));
      }
    }

    async function loadMcpDiffPageSvg(card, pageIdx, mtime, epoch) {
      if (!IS_MCP_APP || !MCP_BRIDGE || !diffPdfState || !diffPdfState.active) return;
      if (card.dataset.diffLoaded === '1' || card.dataset.diffLoading === '1') return;
      card.dataset.diffLoading = '1';
      const img = card.querySelector('img');
      try {
        const svgRes = await MCP_BRIDGE.callTool(
          'app_get_diff_page_svg',
          { page_idx: pageIdx, pdf_path: currentPdfPath || undefined, file: currentFile || undefined },
          5,
        );
        if (!diffPdfState || !diffPdfState.active || epoch !== fileSwitchEpoch) return;
        let src = '';
        if (svgRes && typeof svgRes.svg === 'string' && svgRes.svg) {
          src = URL.createObjectURL(new Blob([svgRes.svg], { type: 'image/svg+xml;charset=utf-8' }));
          activeBlobUrls.add(src);
        } else if (svgRes && typeof svgRes.svg_gz_b64 === 'string' && svgRes.svg_gz_b64) {
          src = await decodeGzipBase64ToBlobUrl(svgRes.svg_gz_b64, 'image/svg+xml;charset=utf-8');
        } else if (svgRes && svgRes.encoding === 'svg+gzip+chunked' && svgRes.svg_gz_chunk) {
          const parts = new Array(svgRes.total_chunks);
          parts[0] = svgRes.svg_gz_chunk;
          for (let ci = 1; ci < svgRes.total_chunks; ci++) {
            const nxt = await MCP_BRIDGE.callTool(
              'app_get_diff_page_svg',
              { page_idx: pageIdx, chunk_idx: ci, chunk_id: svgRes.chunk_id, pdf_path: currentPdfPath || undefined, file: currentFile || undefined },
              5,
            );
            if (!nxt || !nxt.svg_gz_chunk || (svgRes.chunk_id && nxt.chunk_id && nxt.chunk_id !== svgRes.chunk_id)) {
              throw new Error('Diff SVG chunk missing or stale');
            }
            parts[ci] = nxt.svg_gz_chunk;
          }
          src = await decodeGzipBase64ToBlobUrl(parts.join(''), 'image/svg+xml;charset=utf-8');
        } else if (svgRes && svgRes.png_b64) {
          src = `data:${svgRes.mime_type || 'image/png'};base64,${svgRes.png_b64}`;
        }
        if (src && img) {
          await setImageSrcAndWait(img, src);
          card.dataset.diffLoaded = '1';
        }
      } catch (e) {
        console.error('[chengmen] Diff PDF page render error:', e);
      } finally {
        delete card.dataset.diffLoading;
      }
    }

    function enterDiffPdfMode(info) {
      if (!info || !info.ok || !Array.isArray(info.pages) || !info.pages.length) return;
      const anchor = captureViewerScrollAnchor();
      const prevPg = Math.max(1, Math.min(info.page_count || info.pages.length, anchor.page || currentPage || 1));
      const lockSeq = ++viewerScrollLockSeq;
      diffPdfState = { ...info, active: true, prevPage: prevPg };
      suppressAutoFollowBriefly(900);
      if (diffPdfBanner && diffPdfBannerText) {
        const wordsTag = `+${info.added_words || 0} / -${info.deleted_words || 0} 词`;
        const authorList = (info.multi_author && Array.isArray(info.authors) && info.authors.length)
          ? ` · 作者: ${info.authors.map(a => a.user).join(', ')}`
          : '';
        const iconLabel = info.multi_author ? '🎨 多人分色修订 PDF' : '📑 修订对比 PDF';
        diffPdfBannerText.textContent = `${iconLabel} (${info.rev_a} → ${info.rev_b}${authorList} · ${wordsTag} · ${info.page_count} 页 · ${info.diff_engine || 'diff'})`;
        diffPdfBanner.classList.add('open');
      }
      if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
      if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
      if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
      const w = computePageWidth(anchor ? anchor.pageWidth : 0);
      fileSwitchEpoch += 1;
      if (textAbortCtrl) {
        try { textAbortCtrl.abort(); } catch (_) {}
        textAbortCtrl = null;
      }
      const epoch = fileSwitchEpoch;
      revokeAllBlobUrls();
      pageCountEl.textContent = info.page_count;
      pageInput.max = info.page_count;
      const cards = [];
      const frag = document.createDocumentFragment();
      for (let i = 0; i < info.page_count; i++) {
        const p = info.pages[i] || { w: 612, h: 792 };
        const pw = (Number(p.w) > 0) ? Number(p.w) : 612;
        const ph = (Number(p.h) > 0) ? Number(p.h) : 792;
        const card = document.createElement('div');
        card.className = 'page-card';
        card.dataset.page = String(i + 1);
        card.dataset.pw = String(pw);
        card.dataset.ph = String(ph);
        card.style.width = w + 'px';
        card.style.setProperty('--page-scale', (w / pw).toFixed(5));
        card.style.aspectRatio = `${pw} / ${ph}`;
        const img = document.createElement('img');
        img.loading = IS_MCP_APP ? 'eager' : (Math.abs((i + 1) - prevPg) <= 1 ? 'eager' : 'lazy');
        img.draggable = false;
        img.alt = `Diff Page ${i + 1}`;
        if (!IS_MCP_APP) {
          img.src = `/api/diff_pdf/page/${i}.svg?file=${encodeURIComponent(currentFile)}&v=${encodeURIComponent(info.mtime || Date.now())}`;
        }
        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `DIFF ${i + 1} / ${info.page_count}`;
        card.appendChild(img);
        card.appendChild(badge);
        frag.appendChild(card);
        cards.push(card);
      }
      lastAppliedPageWidth = w;
      syncZoomToolbarUi();
      if (typeof viewerInner.replaceChildren === 'function') {
        viewerInner.replaceChildren(frag);
      } else {
        viewerInner.textContent = '';
        viewerInner.appendChild(frag);
      }
      if (isViewerLayoutVisible() && cardsNeedZoomSync()) {
        applyZoom({ preserveScroll: false, skipIfHidden: true });
      }
      const restoredPg = restoreViewerScrollAnchor(anchor);
      if (IS_MCP_APP && MCP_BRIDGE) {
        if (mcpPageObserver) {
          try { mcpPageObserver.disconnect(); } catch (_) {}
        }
        if (typeof IntersectionObserver !== 'undefined') {
          mcpPageObserver = new IntersectionObserver((entries) => {
            entries.forEach(entry => {
              if (!entry.isIntersecting) return;
              const idx = Number(entry.target.dataset.page) - 1;
              if (idx >= 0) loadMcpDiffPageSvg(entry.target, idx, info.mtime, epoch);
            });
          }, { root: viewer, rootMargin: '420px 0px' });
          cards.forEach(c => mcpPageObserver.observe(c));
        }
        const focusIdx = Math.max(0, Math.min(cards.length - 1, restoredPg - 1));
        for (const idx of [focusIdx, focusIdx + 1, focusIdx - 1]) {
          if (idx >= 0 && idx < cards.length) {
            loadMcpDiffPageSvg(cards[idx], idx, info.mtime, epoch);
          }
        }
      }
      if (!isViewerLayoutVisible()) {
        pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
      } else {
        pendingViewportRestore = null;
        requestAnimationFrame(() => {
          if (epoch === fileSwitchEpoch && lockSeq === viewerScrollLockSeq) {
            if (!isViewerLayoutVisible()) {
              pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
              return;
            }
            if (cardsNeedZoomSync()) {
              applyZoom({ preserveScroll: false, skipIfHidden: true });
            }
            restoreViewerScrollAnchor(anchor);
            lastKnownViewportAnchor = captureViewerScrollAnchor();
          }
        });
      }
    }

    function exitDiffPdfMode() {
      if (!diffPdfState || !diffPdfState.active) return;
      const anchor = captureViewerScrollAnchor();
      viewerScrollLockSeq += 1;
      const wasUserBuild = Boolean(diffPdfState.isUserBuild);
      diffPdfState = null;
      fileSwitchEpoch += 1;
      if (textAbortCtrl) {
        try { textAbortCtrl.abort(); } catch (_) {}
        textAbortCtrl = null;
      }
      if (diffPdfBanner) diffPdfBanner.classList.remove('open');
      if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
      if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
      if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
      if (currentMeta) {
        pageCountEl.textContent = currentMeta.page_count;
        pageInput.max = currentMeta.page_count;
        buildPages(currentMeta, true, fileSwitchEpoch, anchor);
        if (wasUserBuild) {
          loadMeta(true, true);
          loadZh(true);
        }
      }
      showToast(wasUserBuild ? '已切回公共论文 PDF 视图' : '已返回原论文 PDF 视图');
    }

    async function runBuildDiffPdf(multiAuthor = false) {
      const ra = (histRevASelect && histRevASelect.value) ? histRevASelect.value : 'HEAD~1';
      const rb = (histRevBSelect && histRevBSelect.value) ? histRevBSelect.value : 'WORKTREE';
      const isMulti = Boolean(multiAuthor);
      const activeBtn = isMulti ? (histMultiAuthorDiffBtn || authorDiffPdfBtn) : histDiffPdfBtn;
      const origLabel = activeBtn ? activeBtn.textContent : '';
      if (histDiffPdfBtn) histDiffPdfBtn.disabled = true;
      if (histMultiAuthorDiffBtn) histMultiAuthorDiffBtn.disabled = true;
      if (authorDiffPdfBtn) authorDiffPdfBtn.disabled = true;
      if (activeBtn) activeBtn.textContent = isMulti ? '⏳ 生成分色 PDF...' : '⏳ 生成 Diff PDF 中...';
      liveDot.classList.add('updating');
      showToast(`正在对比 ${ra} → ${rb} 并编译${isMulti ? '多人分色' : '审阅'} Diff PDF（约 10–30 秒）...`);
      try {
        const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');
        let res;
        if (IS_MCP_APP) {
          res = await MCP_BRIDGE.callTool(
            'app_build_diff_pdf',
            { rev_a: ra, rev_b: rb, engine: chosenEngine, multi_author: isMulti, pdf_path: currentPdfPath || undefined, file: currentFile || undefined, zh_path: currentZhPath || undefined },
            10,
          );
        } else {
          const httpRes = await fetch('/api/diff_pdf', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
            body: JSON.stringify({ file: currentFile, rev_a: ra, rev_b: rb, engine: chosenEngine, multi_author: isMulti }),
          });
          res = await httpRes.json();
        }
        if (!res || !res.ok) {
          showToast('Diff PDF 生成失败: ' + (res?.error || 'unknown error'));
          if (histDiffSummary) histDiffSummary.textContent = `❌ ${res?.error || '生成失败'}`;
          return;
        }
        const aTag = (isMulti && Array.isArray(res.authors) && res.authors.length)
          ? `，作者：${res.authors.map(a => a.user).join(' / ')}`
          : '';
        if (histDiffSummary) {
          histDiffSummary.textContent = `✅ ${isMulti ? '多人分色' : ''}Diff PDF 已生成（+${res.added_words || 0} / -${res.deleted_words || 0} 词${aTag}，${res.page_count} 页，耗时 ${res.elapsed_sec}s，引擎 ${res.diff_engine}）`;
        }
        enterDiffPdfMode(res);
        showToast(`✅ ${isMulti ? '多人分色' : ''}Diff PDF 已就绪（${res.page_count} 页${aTag}，+${res.added_words}/-${res.deleted_words} 词）`);
      } catch (e) {
        showToast('生成 Diff PDF 异常: ' + (e?.message || e));
      } finally {
        if (histDiffPdfBtn) {
          histDiffPdfBtn.disabled = false;
          histDiffPdfBtn.textContent = '📑 生成审阅 Diff PDF';
        }
        if (histMultiAuthorDiffBtn) {
          histMultiAuthorDiffBtn.disabled = false;
          histMultiAuthorDiffBtn.textContent = '🎨 多人分色 PDF';
        }
        if (authorDiffPdfBtn) {
          authorDiffPdfBtn.disabled = false;
          authorDiffPdfBtn.textContent = '🎨 分色PDF';
        }
        if (activeBtn && origLabel && activeBtn !== histDiffPdfBtn && activeBtn !== histMultiAuthorDiffBtn && activeBtn !== authorDiffPdfBtn) {
          activeBtn.textContent = origLabel;
        }
        setTimeout(() => liveDot.classList.remove('updating'), 350);
      }
    }

    function renderHistoryTimeline() {
      if (!histTimelineList) return;
      histTimelineList.textContent = '';
      if (!historyData || !historyData.is_repo) {
        if (histBranchLabel) histBranchLabel.textContent = '🕒 未初始化 Git 仓库';
        const empty = document.createElement('div');
        empty.className = 'zh-empty';
        empty.textContent = historyData?.error || '当前论文目录未初始化 Git 仓库。';
        histTimelineList.appendChild(empty);
        return;
      }
      if (histBranchLabel) {
        histBranchLabel.textContent = `🕒 版本时间线 · ${historyData.branch || 'HEAD'} (${(historyData.commits || []).length} 条)`;
      }
      const commits = Array.isArray(historyData.commits) ? historyData.commits : [];
      if (!commits.length) {
        const empty = document.createElement('div');
        empty.className = 'zh-empty';
        empty.textContent = '暂无 Git 提交记录。';
        histTimelineList.appendChild(empty);
        return;
      }
      const frag = document.createDocumentFragment();
      commits.forEach(c => {
        const card = document.createElement('div');
        card.className = 'hist-card';
        const top = document.createElement('div');
        top.style.display = 'flex';
        top.style.alignItems = 'center';
        top.style.justifyContent = 'space-between';
        top.style.gap = '6px';

        const meta = document.createElement('div');
        meta.style.display = 'flex';
        meta.style.alignItems = 'center';
        meta.style.gap = '6px';
        const sha = document.createElement('span');
        sha.className = 'git-commit-sha';
        sha.textContent = c.short_hash;
        const dt = document.createElement('span');
        dt.className = 'muted';
        dt.style.fontSize = '10.5px';
        dt.textContent = `${c.date} (${c.relative}) · ${c.author}`;
        meta.appendChild(sha);
        meta.appendChild(dt);

        const inspectBtn = document.createElement('button');
        inspectBtn.type = 'button';
        inspectBtn.style.height = '21px';
        inspectBtn.style.fontSize = '10.5px';
        inspectBtn.style.padding = '0 7px';
        inspectBtn.textContent = historyExpandedRev === c.short_hash ? '收起改动' : '📄 查看改动';
        const detailBox = document.createElement('div');
        detailBox.style.display = historyExpandedRev === c.short_hash ? 'flex' : 'none';
        detailBox.style.flexDirection = 'column';
        detailBox.style.gap = '4px';

        inspectBtn.onclick = async () => {
          if (historyExpandedRev === c.short_hash) {
            historyExpandedRev = null;
            renderHistoryTimeline();
            return;
          }
          historyExpandedRev = c.short_hash;
          inspectBtn.textContent = '加载中...';
          try {
            const det = await callHistoryApi({ action: 'show_commit', rev: c.short_hash });
            detailBox.textContent = '';
            detailBox.style.display = 'flex';
            inspectBtn.textContent = '收起改动';
            const files = Array.isArray(det?.files) ? det.files : [];
            files.forEach(f => {
              const frow = document.createElement('div');
              frow.className = 'hist-file-row';
              const fnm = document.createElement('span');
              fnm.textContent = `[${f.status}] ${f.path}`;
              const fbtns = document.createElement('div');
              fbtns.style.display = 'flex';
              fbtns.style.gap = '4px';

              const diffB = document.createElement('button');
              diffB.type = 'button';
              diffB.textContent = '🔍 Diff';
              diffB.onclick = async () => {
                const fd = await callHistoryApi({ action: 'show_commit', rev: c.short_hash, rel_path: f.path });
                renderColorizedDiffInto(histDiffBox, fd?.diff || '');
                if (histDiffSummary) histDiffSummary.textContent = `提交 ${c.short_hash} · ${f.path}`;
              };
              fbtns.appendChild(diffB);

              if (/\.(tex|bib|sty|cls|txt|md)$/i.test(f.path)) {
                const restKey = `${c.short_hash}:${f.path}`;
                const restB = document.createElement('button');
                restB.type = 'button';
                restB.textContent = historyRestoreConfirmKey === restKey ? '⚠ 确认回滚' : '↩ 回滚此章';
                restB.onclick = async () => {
                  if (historyRestoreConfirmKey !== restKey) {
                    historyRestoreConfirmKey = restKey;
                    restB.textContent = '⚠ 确认回滚';
                    showToast(`再次点击「⚠ 确认回滚」将把 ${f.path} 恢复到 ${c.short_hash} 版本`);
                    return;
                  }
                  historyRestoreConfirmKey = '';
                  const rr = await callHistoryApi({ action: 'restore_file', rev: c.short_hash, rel_path: f.path, force: false });
                  if (rr && rr.locked_conflict) {
                    showToast(rr.error || '该文件含已锁定段落，请先解锁后再回滚');
                    return;
                  }
                  if (rr && rr.ok) {
                    showToast(`✅ 已将 ${f.path} 回滚至 ${c.short_hash}（可按 Ctrl+Enter 重编译刷新 PDF）`);
                    if (currentTex && (currentTex.tex_rel || currentTex.tex) === f.path) {
                      await loadTex(true, false, f.path);
                    }
                    loadGitStatus(true);
                  } else {
                    showToast('回滚失败: ' + (rr?.error || 'unknown error'));
                  }
                };
                fbtns.appendChild(restB);
              }
              frow.appendChild(fnm);
              frow.appendChild(fbtns);
              detailBox.appendChild(frow);
            });
            if (det && det.diff) {
              renderColorizedDiffInto(histDiffBox, det.diff);
              if (histDiffSummary) histDiffSummary.textContent = `提交 ${c.short_hash}：${c.subject}`;
            }
          } catch (e) {
            showToast('加载提交详情失败: ' + (e?.message || e));
          }
        };

        top.appendChild(meta);
        top.appendChild(inspectBtn);
        card.appendChild(top);

        const sub = document.createElement('div');
        sub.style.fontWeight = '600';
        sub.textContent = c.subject || '';
        card.appendChild(sub);
        card.appendChild(detailBox);
        frag.appendChild(card);
      });
      histTimelineList.appendChild(frag);
    }

    async function loadHistoryTimeline(silent = true) {
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      try {
        const res = await callHistoryApi({ action: 'timeline', limit: 30 });
        if (res) {
          historyData = res;
          populateHistoryRevDropdowns(res);
          renderHistoryTimeline();
        }
      } catch (e) {
        if (!silent) showToast('读取 Git 历史失败: ' + (e?.message || e));
      }
    }

    function isViewerLayoutVisible() {
      if (!viewer) return false;
      const vw = viewer.clientWidth || 0;
      const vh = viewer.clientHeight || 0;
      if (vw < 120 || vh <= 0) return false;
      const vRect = typeof viewer.getBoundingClientRect === 'function' ? viewer.getBoundingClientRect() : null;
      return Boolean(vRect && vRect.width >= 120 && vRect.height > 0);
    }

    function getEffectiveViewerWidth(fallbackPageWidth = 0) {
      const vw = viewer ? (viewer.clientWidth || 0) : 0;
      if (vw >= 120) {
        lastValidViewerWidth = vw;
        return vw;
      }
      if (viewer && typeof viewer.getBoundingClientRect === 'function') {
        const rectW = Math.round(viewer.getBoundingClientRect().width || 0);
        if (rectW >= 120) {
          lastValidViewerWidth = rectW;
          return rectW;
        }
      }
      if (lastValidViewerWidth >= 120) {
        return lastValidViewerWidth;
      }
      if (Number.isFinite(fallbackPageWidth) && fallbackPageWidth >= 240) {
        return Math.round(fallbackPageWidth) + 36;
      }
      if (viewer && typeof viewer.querySelector === 'function') {
        const existingCard = viewer.querySelector('.page-card');
        if (existingCard) {
          const cardW = parseFloat(existingCard.style.width) || existingCard.offsetWidth || 0;
          if (cardW >= 240) return Math.round(cardW) + 36;
        }
      }
      return 0;
    }

    function computePageWidth(fallbackPageWidth = 0) {
      if (zoomMode === 'fit') {
        const effVw = getEffectiveViewerWidth(fallbackPageWidth);
        if (effVw > 0) {
          return Math.min(Math.max(240, effVw - 36), 960);
        }
        if (Number.isFinite(fallbackPageWidth) && fallbackPageWidth >= 240) {
          return Math.min(Math.round(fallbackPageWidth), 960);
        }
        return 240;
      }
      const safeScale = (Number.isFinite(zoomScale) && zoomScale >= 0.45 && zoomScale <= 5.0) ? zoomScale : 1.0;
      return Math.round(760 * safeScale);
    }

    function syncZoomToolbarUi() {
      if (zoomLabel) {
        zoomLabel.textContent = zoomMode === 'fit' ? '适应' : Math.round(zoomScale * 100) + '%';
      }
      if (fitBtn) {
        fitBtn.classList.toggle('active', zoomMode === 'fit');
      }
    }

    function cardsNeedZoomSync() {
      if (!viewer || typeof viewer.querySelector !== 'function') return false;
      const firstCard = viewer.querySelector('.page-card');
      if (!firstCard) return false;
      const targetW = computePageWidth();
      const curW = parseFloat(firstCard.style.width) || firstCard.offsetWidth || 0;
      return Math.abs(curW - targetW) >= 0.5;
    }

    function applyZoom(opts = {}) {
      const preserveAnchor = Boolean(opts && opts.preserveScroll === true);
      const explicitAnchor = (opts && opts.anchor) || null;
      const fallbackW = (opts && Number.isFinite(opts.fallbackWidth)) ? opts.fallbackWidth : 0;
      const skipIfHidden = Boolean(opts && opts.skipIfHidden === true);
      if (skipIfHidden && zoomMode === 'fit' && (!viewer || (viewer.clientWidth || 0) < 120)) {
        syncZoomToolbarUi();
        return false;
      }
      const cards = document.querySelectorAll('.page-card');
      const w = computePageWidth(fallbackW);
      let anyWidthChanged = false;
      cards.forEach(card => {
        const curW = parseFloat(card.style.width) || 0;
        if (Math.abs(curW - w) >= 0.5) anyWidthChanged = true;
      });
      const anchor = (preserveAnchor && anyWidthChanged && cards.length)
        ? (explicitAnchor || captureViewerScrollAnchor())
        : null;
      cards.forEach(card => {
        card.style.width = w + 'px';
        const pw = Number(card.dataset.pw) || 612;
        card.style.setProperty('--page-scale', (w / pw).toFixed(5));
      });
      lastAppliedPageWidth = w;
      syncZoomToolbarUi();
      if (anchor) {
        restoreViewerScrollAnchor(anchor);
      }
      return anyWidthChanged;
    }

    function flushPendingViewportRestore() {
      if (!pendingViewportRestore) return false;
      const pending = pendingViewportRestore;
      if (pending.epoch !== fileSwitchEpoch || pending.lockSeq !== viewerScrollLockSeq) {
        pendingViewportRestore = null;
        return false;
      }
      if (!isViewerLayoutVisible()) return false;
      pendingViewportRestore = null;
      const prevW = lastAppliedPageWidth;
      applyZoom({ preserveScroll: false, skipIfHidden: true });
      if (pending.preserveScroll && pending.anchor) {
        restoreViewerScrollAnchor(pending.anchor);
        requestAnimationFrame(() => {
          if (pending.epoch !== fileSwitchEpoch || pending.lockSeq !== viewerScrollLockSeq) return;
          if (!isViewerLayoutVisible()) return;
          if (cardsNeedZoomSync()) {
            applyZoom({ preserveScroll: false, skipIfHidden: true });
          }
          restoreViewerScrollAnchor(pending.anchor);
          lastKnownViewportAnchor = captureViewerScrollAnchor();
        });
      } else if (prevW !== lastAppliedPageWidth) {
        requestAnimationFrame(() => {
          if (pending.epoch !== fileSwitchEpoch || pending.lockSeq !== viewerScrollLockSeq) return;
          if (!isViewerLayoutVisible()) return;
          if (cardsNeedZoomSync()) {
            applyZoom({ preserveScroll: false, skipIfHidden: true });
          }
        });
      }
      return true;
    }

    function syncViewportAfterLayoutChange() {
      if (!isViewerLayoutVisible()) return;
      const vw = viewer.clientWidth || 0;
      if (vw >= 120) lastValidViewerWidth = vw;
      if (flushPendingViewportRestore()) return;
      if (zoomMode === 'fit' && cardsNeedZoomSync()) {
        applyZoom({ preserveScroll: true, skipIfHidden: true });
      }
    }

    function setZoomAround(newScale, clientX, clientY) {
      viewerScrollLockSeq += 1;
      pendingViewportRestore = null;
      const clamped = Math.max(0.45, Math.min(5.0, newScale));
      const rect = viewer.getBoundingClientRect();
      const relX = (clientX !== undefined ? clientX - rect.left : viewer.clientWidth / 2);
      const relY = (clientY !== undefined ? clientY - rect.top : viewer.clientHeight / 2);
      const oldW = Math.max(1, viewer.scrollWidth);
      const oldH = Math.max(1, viewer.scrollHeight);
      const ratioX = (viewer.scrollLeft + relX) / oldW;
      const ratioY = (viewer.scrollTop + relY) / oldH;

      zoomScale = clamped;
      zoomMode = 'manual';
      applyZoom();
      scheduleSaveUiState();

      viewer.scrollLeft = Math.max(0, ratioX * viewer.scrollWidth - relX);
      viewer.scrollTop = Math.max(0, ratioY * viewer.scrollHeight - relY);
      if (isViewerLayoutVisible()) {
        captureViewerScrollAnchor();
      }
    }

    let panState = null;
    let suppressNextPdfClick = false;

    function attachPageInteraction(card, pageNum) {
      card.addEventListener('mousemove', (e) => {
        if (panState && panState.moved) return;
        const rect = card.getBoundingClientRect();
        const nx = (e.clientX - rect.left) / rect.width;
        const ny = (e.clientY - rect.top) / rect.height;

        const linkHit = (!panMode && !spaceHeld) ? hitTestPdfLink(pageNum, nx, ny) : null;
        if (linkHit) {
          card.classList.add('has-link-hover');
          card.classList.add('has-hover');
          const changedLink = !hoveredPdfLink || hoveredPdfLink.page !== pageNum || hoveredPdfLink.link !== linkHit;
          if (changedLink) {
            hoveredPdfLink = { page: pageNum, link: linkHit };
            renderPdfLinkHoverOverlay();
          }
          hoverPill.textContent = formatPdfLinkLabel(linkHit);
          hoverPill.style.display = 'block';
          const px = Math.min(window.innerWidth - 290, e.clientX + 14);
          const py = Math.min(window.innerHeight - 32, e.clientY + 14);
          hoverPill.style.left = px + 'px';
          hoverPill.style.top = py + 'px';
          return;
        }
        if (hoveredPdfLink !== null) {
          card.classList.remove('has-link-hover');
          hoveredPdfLink = null;
          renderPdfLinkHoverOverlay();
        } else {
          card.classList.remove('has-link-hover');
        }

        const sentHit = hitTestSentence(pageNum, nx, ny);
        const hit = sentHit ? { id: sentHit.itemId } : hitTestRegion(pageNum, nx, ny);
        if (hit && itemById[hit.id]) {
          const it = itemById[hit.id];
          card.classList.add('has-hover');
          let needOverlay = false;
          if (hoveredItemId !== hit.id || hoveredPage !== pageNum) {
            hoveredItemId = hit.id;
            hoveredPage = pageNum;
          }
          if (sentHit) {
            if (!hoverSent || hoverSent.itemId !== sentHit.itemId || hoverSent.enIndices[0] !== sentHit.enIdx) {
              hoverSent = { itemId: sentHit.itemId, zhIndices: sentHit.zhIndices || [], enIndices: [sentHit.enIdx] };
              needOverlay = true;
              updateZhSentenceClasses();
            }
            hoverPill.textContent = `${it.id} · 第 ${sentHit.enIdx + 1} 句`;
          } else {
            if (hoverSent !== null) {
              hoverSent = null;
              needOverlay = true;
              updateZhSentenceClasses();
            }
            hoverPill.textContent = `${it.id} · ${it.title}`;
          }
          if (needOverlay) renderPdfHoverOverlays();
          hoverPill.style.display = 'block';
          const px = Math.min(window.innerWidth - 290, e.clientX + 14);
          const py = Math.min(window.innerHeight - 32, e.clientY + 14);
          hoverPill.style.left = px + 'px';
          hoverPill.style.top = py + 'px';
        } else {
          card.classList.remove('has-hover');
          hoverPill.style.display = 'none';
          hoveredItemId = null;
          hoveredPage = null;
          if (hoverSent !== null) {
            hoverSent = null;
            renderPdfHoverOverlays();
            updateZhSentenceClasses();
          }
        }
      });

      card.addEventListener('mouseleave', () => {
        card.classList.remove('has-hover');
        card.classList.remove('has-link-hover');
        hoverPill.style.display = 'none';
        hoveredItemId = null;
        hoveredPage = null;
        if (hoveredPdfLink !== null) {
          hoveredPdfLink = null;
          renderPdfLinkHoverOverlay();
        }
        if (hoverSent !== null) {
          hoverSent = null;
          renderPdfHoverOverlays();
          updateZhSentenceClasses();
        }
      });

      card.addEventListener('click', (e) => {
        if (suppressNextPdfClick) return;
        const sel = window.getSelection();
        if (sel && !sel.isCollapsed && sel.toString().trim().length > 0) return;
        const rect = card.getBoundingClientRect();
        const nx = (e.clientX - rect.left) / rect.width;
        const ny = (e.clientY - rect.top) / rect.height;

        if (!panMode && !spaceHeld) {
          const linkHit = hitTestPdfLink(pageNum, nx, ny);
          if (linkHit) {
            e.preventDefault();
            e.stopPropagation();
            hoveredPdfLink = null;
            renderPdfLinkHoverOverlay();
            hoverPill.style.display = 'none';
            jumpToPdfLink(linkHit);
            return;
          }
        }

        const sentHit = hitTestSentence(pageNum, nx, ny);
        const hit = sentHit ? { id: sentHit.itemId } : hitTestRegion(pageNum, nx, ny);
        if (hit && itemById[hit.id]) {
          currentPage = pageNum;
          pageInput.value = pageNum;
          if (sentHit) {
            activeSent = {
              itemId: sentHit.itemId,
              zhIndices: sentHit.zhIndices || [],
              enIndices: [sentHit.enIdx],
            };
          } else {
            activeSent = null;
            flashPdfBlock(hit.id);
          }
          jumpToZhItem(hit.id, true);
          if (rightPaneMode === 'comments' && typeof syncCommentDraftTargetFromActive === 'function') {
            syncCommentDraftTargetFromActive(false);
          }
          if (isTexPaneVisible()) {
            jumpToTexItem(hit.id, false);
          }
          requestAnimationFrame(() => {
            updateZhSentenceClasses();
            if (sentHit && sentHit.zhIndices && sentHit.zhIndices.length) {
              const targetSpan = zhList.querySelector(
                `.zh-card[data-id="${CSS.escape(hit.id)}"] .zh-sent[data-sidx="${sentHit.zhIndices[0]}"]`
              );
              if (targetSpan) scrollChildIntoContainer(zhList, targetSpan, 'center', 'smooth');
            }
          });
        }
      });

      card.addEventListener('dblclick', (e) => {
        if (panMode || spaceHeld) return;
        const rect = card.getBoundingClientRect();
        if (!rect.width || !rect.height) return;
        const nx = Math.max(0, Math.min(1, (e.clientX - rect.left) / rect.width));
        const ny = Math.max(0, Math.min(1, (e.clientY - rect.top) / rect.height));
        const pw = Number(card.dataset.pw) || 612;
        const ph = Number(card.dataset.ph) || 792;
        e.preventDefault();
        runSynctexInverse(pageNum, nx * pw, ny * ph, nx, ny);
      });
    }

    const _measureCanvas = document.createElement('canvas');
    const _measureCtx = _measureCanvas.getContext('2d');

    function populateSinglePageTextLayer(card, pInfo) {
      if (!card || !pInfo) return;
      const tl = card.querySelector('.page-text-layer');
      if (!tl) return;
      tl.textContent = '';
      const pw = pInfo.w || Number(card.dataset.pw) || 612;
      const ph = pInfo.h || Number(card.dataset.ph) || 792;
      const frag = document.createDocumentFragment();
      (pInfo.runs || []).forEach(run => {
        const [x0, y0, rw, rh, txt, sep] = run;
        if (!txt) return;
        // Defensive skip for degenerate vertical/rotated bounding boxes
        if (rh > rw * 1.8 && rh > 20) return;
        // Render at a fixed 16px font size and scale via transform so Chromium's 12px zh-CN
        // minimum font-size floor can NEVER inflate or misalign selection boxes!
        const baseFs = 16;
        const safeRh = Math.max(4.5, Math.min(48, rh || 10));
        _measureCtx.font = `${baseFs}px "Times New Roman", Times, Georgia, serif`;
        const natW = Math.max(1.0, _measureCtx.measureText(txt).width);
        const syUnit = safeRh / baseFs;
        const aspectFactor = Math.max(0.55, Math.min(1.65, (rw / safeRh) / (natW / baseFs)));
        const sxUnit = syUnit * aspectFactor;

        const sp = document.createElement('span');
        sp.className = 'pdf-tl-span';
        sp.dataset.x0 = (x0 / pw).toFixed(4);
        sp.dataset.x1 = ((x0 + rw) / pw).toFixed(4);
        sp.dataset.nx = ((x0 + rw * 0.5) / pw).toFixed(4);
        sp.dataset.ny = ((y0 + rh * 0.5) / ph).toFixed(4);
        sp.style.left = ((x0 / pw) * 100).toFixed(3) + '%';
        sp.style.top = ((y0 / ph) * 100).toFixed(3) + '%';
        sp.style.fontSize = `${baseFs}px`;
        sp.style.transform = `scale(calc(var(--page-scale) * ${sxUnit.toFixed(5)}), calc(var(--page-scale) * ${syUnit.toFixed(5)}))`;
        sp.textContent = txt;
        frag.appendChild(sp);
        if (sep) frag.appendChild(document.createTextNode(sep));
      });
      tl.appendChild(frag);
    }

    function populateTextLayers(textData) {
      if (!textData || !Array.isArray(textData.pages)) return;
      if (currentMeta && textData.file && textData.file !== currentMeta.file) return;
      viewer.querySelectorAll('.page-card').forEach(card => {
        const pIdx = Number(card.dataset.page) - 1;
        const pInfo = textData.pages[pIdx];
        if (pInfo) {
          mcpLoadedTextPages.set(pIdx, pInfo);
          populateSinglePageTextLayer(card, pInfo);
        }
      });
    }

    function scrollChildIntoContainer(container, child, block = 'start', behavior = 'smooth') {
      if (!container || !child) return;
      const cRect = container.getBoundingClientRect();
      const tRect = child.getBoundingClientRect();
      const relTop = tRect.top - cRect.top + container.scrollTop;
      let nextTop = relTop;
      if (block === 'center') {
        nextTop = relTop - (container.clientHeight - tRect.height) / 2;
      } else if (block === 'end') {
        nextTop = relTop - (container.clientHeight - tRect.height);
      } else {
        const bannerPad = (container === viewer && diffPdfBanner && diffPdfBanner.classList.contains('open'))
          ? ((diffPdfBanner.offsetHeight || 36) + 8)
          : 8;
        nextTop = relTop - bannerPad;
      }
      container.scrollTo({ top: Math.max(0, Math.round(nextTop)), behavior });
    }

    async function decodeGzipBase64ToArrayBuffer(b64) {
      if (typeof DecompressionStream === 'undefined') {
        throw new Error('DecompressionStream unavailable');
      }
      const bin = atob(b64);
      const bytes = new Uint8Array(bin.length);
      for (let i = 0; i < bin.length; i++) {
        bytes[i] = bin.charCodeAt(i);
      }
      const ds = new DecompressionStream('gzip');
      const stream = new Blob([bytes]).stream().pipeThrough(ds);
      return await new Response(stream).arrayBuffer();
    }

    async function decodeGzipBase64ToText(b64) {
      const ab = await decodeGzipBase64ToArrayBuffer(b64);
      return new TextDecoder('utf-8').decode(ab);
    }

    async function decodeGzipBase64ToBlobUrl(b64, mimeType = 'image/svg+xml;charset=utf-8') {
      const ab = await decodeGzipBase64ToArrayBuffer(b64);
      const blobUrl = URL.createObjectURL(new Blob([ab], { type: mimeType }));
      activeBlobUrls.add(blobUrl);
      return blobUrl;
    }

    function setImageSrcAndWait(img, src) {
      if (!img || !src) {
        return Promise.reject(new Error('Missing image element or src'));
      }
      // In mock/headless DOMs without HTMLImageElement.prototype.decode, set src synchronously and resolve.
      if (typeof img.decode !== 'function') {
        img.src = src;
        return Promise.resolve();
      }
      img.loading = 'eager';
      return new Promise((resolve, reject) => {
        let settled = false;
        const finish = (ok, err) => {
          if (settled) return;
          settled = true;
          clearTimeout(timer);
          img.removeEventListener('load', onLoad);
          img.removeEventListener('error', onError);
          if (ok) resolve();
          else reject(err);
        };
        const onLoad = () => finish(true);
        const onError = () => finish(false, new Error('Image failed to decode'));
        const timer = setTimeout(() => finish(true), 4000);
        img.addEventListener('load', onLoad, { once: true });
        img.addEventListener('error', onError, { once: true });
        img.src = src;
        if (img.complete && img.naturalWidth > 0) {
          finish(true);
        }
      });
    }

    async function loadMcpPageAssets(card, pageIdx, meta, epoch, priority = 2, signal = null) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return;
      if (diffPdfState && diffPdfState.active) return;
      if (epoch !== fileSwitchEpoch) return;
      if (card.dataset.mcpLoaded === '1' || card.dataset.mcpLoading === '1') return;
      card.dataset.mcpLoading = '1';
      const img = card.querySelector('img');
      try {
        const svgRes = await MCP_BRIDGE.callTool(
          'app_get_page_svg',
          { page_idx: pageIdx, pdf_path: currentPdfPath || undefined, file: meta.file },
          { priority, signal },
        );
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        let resolvedSrc = '';
        if (svgRes && typeof svgRes.svg === 'string' && svgRes.svg) {
          const blobUrl = URL.createObjectURL(new Blob([svgRes.svg], { type: 'image/svg+xml;charset=utf-8' }));
          activeBlobUrls.add(blobUrl);
          resolvedSrc = blobUrl;
        } else if (svgRes && typeof svgRes.svg_gz_b64 === 'string' && svgRes.svg_gz_b64) {
          resolvedSrc = await decodeGzipBase64ToBlobUrl(svgRes.svg_gz_b64, 'image/svg+xml;charset=utf-8');
        } else if (
          svgRes &&
          svgRes.encoding === 'svg+gzip+chunked' &&
          typeof svgRes.svg_gz_chunk === 'string' &&
          svgRes.svg_gz_chunk &&
          Number.isInteger(svgRes.total_chunks) &&
          svgRes.total_chunks >= 1
        ) {
          const totalChunks = svgRes.total_chunks;
          const chunkParts = new Array(totalChunks);
          chunkParts[0] = svgRes.svg_gz_chunk;
          const chunkId = typeof svgRes.chunk_id === 'string' && svgRes.chunk_id ? svgRes.chunk_id : undefined;
          for (let ci = 1; ci < totalChunks; ci++) {
            if (epoch !== fileSwitchEpoch) return;
            const nextRes = await MCP_BRIDGE.callTool(
              'app_get_page_svg',
              {
                page_idx: pageIdx,
                chunk_idx: ci,
                chunk_id: chunkId,
                pdf_path: currentPdfPath || undefined,
                file: meta.file,
              },
              { priority, signal },
            );
            if (epoch !== fileSwitchEpoch) return;
            if (
              !nextRes
              || typeof nextRes.svg_gz_chunk !== 'string'
              || !nextRes.svg_gz_chunk
              || (chunkId && nextRes.chunk_id && nextRes.chunk_id !== chunkId)
            ) {
              throw new Error(`Missing or stale SVG chunk ${ci + 1}/${totalChunks} for page ${pageIdx + 1}`);
            }
            chunkParts[ci] = nextRes.svg_gz_chunk;
          }
          const fullGzB64 = chunkParts.join('');
          if (Number.isInteger(svgRes.total_b64_len) && fullGzB64.length !== svgRes.total_b64_len) {
            throw new Error(`Chunked SVG length mismatch: got ${fullGzB64.length}, expected ${svgRes.total_b64_len}`);
          }
          resolvedSrc = await decodeGzipBase64ToBlobUrl(fullGzB64, 'image/svg+xml;charset=utf-8');
        } else if (svgRes && typeof svgRes.png_b64 === 'string' && svgRes.png_b64) {
          resolvedSrc = `data:${svgRes.mime_type || 'image/png'};base64,${svgRes.png_b64}`;
        }
        if (!resolvedSrc || !img) {
          throw new Error('Empty or truncated page payload from app_get_page_svg');
        }
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        await setImageSrcAndWait(img, resolvedSrc);
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        card.dataset.mcpLoaded = '1';
      } catch (err) {
        if (err?.name === 'AbortError' || epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        // Graceful fallback to PNG data URI if SVG fails or exceeds host payload budget
        for (const fallbackZoom of [2.0, 1.5]) {
          try {
            const pngRes = await MCP_BRIDGE.callTool(
              'app_get_page_png',
              { page_idx: pageIdx, zoom: fallbackZoom, pdf_path: currentPdfPath || undefined, file: meta.file },
              { priority, signal },
            );
            if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
            if (pngRes && typeof pngRes.png_b64 === 'string' && pngRes.png_b64 && img) {
              const dataUrl = `data:${pngRes.mime_type || 'image/png'};base64,${pngRes.png_b64}`;
              await setImageSrcAndWait(img, dataUrl);
              if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
              card.dataset.mcpLoaded = '1';
              break;
            }
          } catch (err2) {
            if (err2?.name === 'AbortError' || epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
            console.error('[chengmen] PNG fallback error:', err2);
          }
        }
      } finally {
        delete card.dataset.mcpLoading;
      }

      if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active) || card.dataset.tlLoaded === '1') return;
      try {
        const tlRes = await MCP_BRIDGE.callTool(
          'app_get_text_layer',
          { page_idx: pageIdx, pdf_path: currentPdfPath || undefined, file: meta.file },
          { priority: Math.max(0, priority - 1), signal },
        );
        if (epoch !== fileSwitchEpoch || (diffPdfState && diffPdfState.active)) return;
        if (tlRes && Array.isArray(tlRes.runs)) {
          const pInfo = {
            w: tlRes.w || Number(card.dataset.pw) || 612,
            h: tlRes.h || Number(card.dataset.ph) || 792,
            runs: tlRes.runs,
          };
          mcpLoadedTextPages.set(pageIdx, pInfo);
          populateSinglePageTextLayer(card, pInfo);
          card.dataset.tlLoaded = '1';
        }
      } catch (err) {
        if (err?.name !== 'AbortError') console.error(err);
      }
    }

    function ensureMcpPageLoaded(pageNum, priority = 8) {
      if (!IS_MCP_APP || !MCP_BRIDGE || !currentMeta || (diffPdfState && diffPdfState.active)) return;
      const total = currentMeta.page_count || 1;
      const center = Math.max(1, Math.min(total, Number(pageNum) || 1));
      const signal = textAbortCtrl && !textAbortCtrl.signal.aborted ? textAbortCtrl.signal : null;
      const targets = [
        [center, priority],
        [center + 1, Math.max(2, priority - 2)],
        [center - 1, Math.max(2, priority - 2)],
      ];
      targets.forEach(([pg, prio]) => {
        if (pg < 1 || pg > total) return;
        const card = viewer.querySelector(`.page-card[data-page="${pg}"]`);
        if (!card) return;
        if (card.dataset.mcpLoaded === '1' && card.dataset.tlLoaded === '1') return;
        loadMcpPageAssets(card, pg - 1, currentMeta, fileSwitchEpoch, prio, signal);
      });
    }

    async function loadTextLayer(expectedFile = currentFile, epoch = fileSwitchEpoch) {
      if (IS_MCP_APP) return; // MCP App mode loads text layer on demand per page
      if (textAbortCtrl) textAbortCtrl.abort();
      textAbortCtrl = new AbortController();
      const signal = textAbortCtrl.signal;
      try {
        const url = `/api/text${expectedFile ? '?file=' + encodeURIComponent(expectedFile) : ''}`;
        const res = await fetch(url, { cache: 'no-store', signal });
        if (!res.ok) return;
        const data = await res.json();
        if (epoch !== fileSwitchEpoch) return;
        if (currentMeta && data.file && data.file !== currentMeta.file) return;
        populateTextLayers(data);
      } catch (e) {
        if (e?.name !== 'AbortError') console.error(e);
      }
    }

    function captureViewerScrollAnchor() {
      const prevTop = (viewer && viewer.scrollTop) || 0;
      const prevLeft = (viewer && viewer.scrollLeft) || 0;
      const cards = viewer ? viewer.querySelectorAll('.page-card') : [];
      const firstCardW = (cards && cards.length)
        ? (parseFloat(cards[0].style.width) || cards[0].offsetWidth || 0)
        : 0;
      const fallbackPageW = firstCardW >= 240 ? firstCardW : (lastAppliedPageWidth || 0);
      const fallbackAnchor = () => {
        if (lastKnownViewportAnchor) {
          return {
            ...lastKnownViewportAnchor,
            zoomMode,
            zoomScale,
            pageWidth: lastKnownViewportAnchor.pageWidth || fallbackPageW,
            viewerWidth: lastValidViewerWidth || lastKnownViewportAnchor.viewerWidth || 0,
          };
        }
        return {
          page: currentPage || 1,
          relY: 0,
          relX: 0,
          scrollTop: prevTop,
          scrollLeft: prevLeft,
          zoomMode,
          zoomScale,
          pageWidth: fallbackPageW,
          viewerWidth: lastValidViewerWidth || 0,
        };
      };
      if (!cards || !cards.length) {
        return fallbackAnchor();
      }
      const vRect = typeof viewer.getBoundingClientRect === 'function' ? viewer.getBoundingClientRect() : null;
      const vw = (viewer && viewer.clientWidth) || (vRect ? Math.round(vRect.width || 0) : 0);
      if (!vRect || !vRect.height || vw < 120) {
        return fallbackAnchor();
      }
      lastValidViewerWidth = vw;
      const probeY = vRect.top + Math.min(80, vRect.height * 0.15);
      let anchorCard = null;
      for (const c of cards) {
        const r = c.getBoundingClientRect();
        if (r.bottom >= probeY) {
          anchorCard = c;
          break;
        }
      }
      if (!anchorCard) anchorCard = cards[cards.length - 1];
      const cRect = anchorCard.getBoundingClientRect();
      const cardH = cRect.height || anchorCard.offsetHeight || 0;
      if (cardH <= 0) {
        return fallbackAnchor();
      }
      const pg = Number(anchorCard.dataset.page) || currentPage || 1;
      const cardTopInViewer = (cRect.top - vRect.top) + prevTop;
      const rawRel = (prevTop - cardTopInViewer) / cardH;
      const relY = Number.isFinite(rawRel) ? Math.max(-0.25, Math.min(1.05, rawRel)) : 0;
      const maxScrollX = Math.max(0, (viewer.scrollWidth || 0) - (viewer.clientWidth || 0));
      const relX = maxScrollX > 0 ? Math.max(0, Math.min(1, prevLeft / maxScrollX)) : 0;
      const snap = {
        page: pg,
        relY,
        relX,
        scrollTop: prevTop,
        scrollLeft: prevLeft,
        zoomMode,
        zoomScale,
        pageWidth: parseFloat(anchorCard.style.width) || cRect.width || fallbackPageW,
        viewerWidth: vw,
      };
      lastKnownViewportAnchor = snap;
      return snap;
    }

    function restoreViewerScrollAnchor(anchor) {
      if (!viewer || !anchor) return currentPage || 1;
      const cards = viewer.querySelectorAll('.page-card');
      if (!cards || !cards.length) return currentPage || 1;
      const clampedPg = Math.max(1, Math.min(cards.length, Number(anchor.page) || 1));
      const targetCard = viewer.querySelector(`.page-card[data-page="${clampedPg}"]`) || cards[clampedPg - 1];
      if (!targetCard) return clampedPg;
      const vRect = typeof viewer.getBoundingClientRect === 'function' ? viewer.getBoundingClientRect() : null;
      const cRect = typeof targetCard.getBoundingClientRect === 'function' ? targetCard.getBoundingClientRect() : null;
      if (vRect && vRect.height > 0 && cRect && (cRect.height || targetCard.offsetHeight)) {
        const cardTopInViewer = (cRect.top - vRect.top) + (viewer.scrollTop || 0);
        const cardH = Math.max(1, cRect.height || targetCard.offsetHeight || 1);
        const desiredTop = (clampedPg === 1 && Number.isFinite(anchor.scrollTop) && anchor.scrollTop <= 1 && (anchor.relY || 0) <= 0)
          ? 0
          : Math.max(0, Math.round(cardTopInViewer + (anchor.relY || 0) * cardH));
        viewer.scrollTop = desiredTop;
      } else if (Number.isFinite(anchor.scrollTop)) {
        viewer.scrollTop = Math.max(0, anchor.scrollTop);
      }
      if (zoomMode === 'fit') {
        viewer.scrollLeft = 0;
      } else {
        const maxScrollX = Math.max(0, (viewer.scrollWidth || 0) - (viewer.clientWidth || 0));
        if (maxScrollX > 0 && Number.isFinite(anchor.relX)) {
          viewer.scrollLeft = Math.max(0, Math.min(maxScrollX, Math.round(anchor.relX * maxScrollX)));
        } else {
          viewer.scrollLeft = Math.max(0, anchor.scrollLeft || 0);
        }
      }
      currentPage = clampedPg;
      if (pageInput && document.activeElement !== pageInput) {
        pageInput.value = clampedPg;
      }
      return clampedPg;
    }

    function buildPages(meta, preserveScroll = false, epoch = fileSwitchEpoch, explicitAnchor = null) {
      const anchor = preserveScroll ? (explicitAnchor || captureViewerScrollAnchor()) : null;
      const lockSeq = ++viewerScrollLockSeq;
      if (preserveScroll) {
        suppressAutoFollowBriefly(900);
      } else {
        lastKnownViewportAnchor = null;
        pendingViewportRestore = null;
      }
      const w = computePageWidth(anchor ? anchor.pageWidth : 0);

      if (IS_MCP_APP) {
        revokeAllBlobUrls();
        if (textAbortCtrl) textAbortCtrl.abort();
        textAbortCtrl = new AbortController();
      }
      const pageSignal = textAbortCtrl ? textAbortCtrl.signal : null;

      const pagesArr = meta.pages || meta.sizes || [];
      const cards = [];
      const frag = document.createDocumentFragment();
      const hintPg = anchor ? Math.max(1, Math.min(meta.page_count || 1, Number(anchor.page) || 1)) : 1;
      for (let i = 0; i < meta.page_count; i++) {
        const p = pagesArr[i] || { w: 612, h: 792 };
        const pw = (Number(p.w) > 0) ? Number(p.w) : 612;
        const ph = (Number(p.h) > 0) ? Number(p.h) : 792;
        const card = document.createElement('div');
        card.className = 'page-card';
        card.dataset.page = String(i + 1);
        card.dataset.pw = String(pw);
        card.dataset.ph = String(ph);
        card.style.width = w + 'px';
        card.style.setProperty('--page-scale', (w / pw).toFixed(5));
        card.style.aspectRatio = `${pw} / ${ph}`;

        const img = document.createElement('img');
        img.loading = IS_MCP_APP ? 'eager' : (Math.abs((i + 1) - hintPg) <= 1 ? 'eager' : 'lazy');
        img.draggable = false;
        img.alt = `Page ${i + 1}`;
        if (!IS_MCP_APP) {
          img.src = `/api/page/${i}.svg?file=${encodeURIComponent(meta.file)}&v=${encodeURIComponent(meta.mtime)}`;
        }

        const overlay = document.createElement('div');
        overlay.className = 'page-overlay';

        const textLayer = document.createElement('div');
        textLayer.className = 'page-text-layer';

        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `${i + 1} / ${meta.page_count}`;

        card.appendChild(img);
        card.appendChild(overlay);
        card.appendChild(textLayer);
        card.appendChild(badge);
        attachPageInteraction(card, i + 1);
        frag.appendChild(card);
        cards.push(card);
      }

      lastAppliedPageWidth = w;
      syncZoomToolbarUi();
      if (typeof viewerInner.replaceChildren === 'function') {
        viewerInner.replaceChildren(frag);
      } else {
        viewerInner.textContent = '';
        viewerInner.appendChild(frag);
      }

      if (isViewerLayoutVisible() && cardsNeedZoomSync()) {
        applyZoom({ preserveScroll: false, skipIfHidden: true });
      }

      let restoredPg = 1;
      if (preserveScroll && anchor) {
        restoredPg = restoreViewerScrollAnchor(anchor);
      } else {
        // Explicit reset when switching papers (preserveScroll=false) because atomic replaceChildren does not collapse scrollTop
        if (viewer) {
          viewer.scrollTop = 0;
          viewer.scrollLeft = 0;
        }
        currentPage = 1;
        if (pageInput && document.activeElement !== pageInput) {
          pageInput.value = 1;
        }
      }

      renderPdfOverlays();
      if (IS_MCP_APP) {
        if (MCP_BRIDGE) {
          if (mcpPageObserver) {
            try { mcpPageObserver.disconnect(); } catch (_) {}
          }
          if (typeof IntersectionObserver !== 'undefined') {
            mcpPageObserver = new IntersectionObserver((entries) => {
              entries.forEach(entry => {
                if (!entry.isIntersecting) return;
                const card = entry.target;
                const idx = Number(card.dataset.page) - 1;
                if (idx >= 0) {
                  loadMcpPageAssets(card, idx, meta, epoch, 3, pageSignal);
                }
              });
            }, { root: viewer, rootMargin: '420px 0px' });
            cards.forEach(card => mcpPageObserver.observe(card));
          }
          // Eagerly kick off pages around the current scroll anchor (not hardcoded page 1!)
          const focusIdx = Math.max(0, Math.min(cards.length - 1, (preserveScroll ? restoredPg : 1) - 1));
          const eagerSet = [];
          for (const idx of [focusIdx, focusIdx + 1, focusIdx - 1]) {
            if (idx >= 0 && idx < cards.length && !eagerSet.includes(idx)) eagerSet.push(idx);
          }
          eagerSet.forEach((idx, rank) => {
            loadMcpPageAssets(cards[idx], idx, meta, epoch, rank === 0 ? 7 : 5, pageSignal);
          });
        }
      } else {
        loadTextLayer(meta.file, epoch);
      }

      if (!isViewerLayoutVisible()) {
        pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: Boolean(preserveScroll && anchor) };
      } else {
        pendingViewportRestore = null;
        requestAnimationFrame(() => {
          if (epoch === fileSwitchEpoch && lockSeq === viewerScrollLockSeq) {
            if (!isViewerLayoutVisible()) {
              pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: Boolean(preserveScroll && anchor) };
              return;
            }
            if (cardsNeedZoomSync()) {
              applyZoom({ preserveScroll: false, skipIfHidden: true });
            }
            if (preserveScroll && anchor) {
              restoreViewerScrollAnchor(anchor);
              lastKnownViewportAnchor = captureViewerScrollAnchor();
            }
          }
        });
      }
    }

    function syncFileDropdown(meta) {
      fileSelect.innerHTML = '';
      meta.files.forEach(f => {
        const opt = document.createElement('option');
        opt.value = f;
        opt.textContent = f;
        if (f === meta.file) opt.selected = true;
        fileSelect.appendChild(opt);
      });
      currentFile = meta.file;
      document.title = `${meta.file} — 中英对照矢量预览`;
    }

    // ---- In-Card Inline LaTeX Editor (edit heading & prose right inside Chinese card) ----
    function parseLatexHeadingLine(line) {
      if (typeof line !== 'string') return null;
      const m = line.match(/^(\s*\\(?:icmltitle|title|chapter|section|subsection|subsubsection|paragraph)\*?)/);
      if (!m) return null;
      const cmdRaw = m[1];
      const cmdName = cmdRaw.trim();
      let i = m[0].length;
      const n = line.length;
      while (i < n && (line[i] === ' ' || line[i] === '\t')) i++;
      // Optional balanced [short title]
      if (i < n && line[i] === '[') {
        let bDepth = 0;
        let cDepth = 0;
        while (i < n) {
          if (line[i] === '\\') { i += 2; continue; }
          if (line[i] === '{') cDepth++;
          else if (line[i] === '}') cDepth = Math.max(0, cDepth - 1);
          else if (line[i] === '[' && cDepth === 0) bDepth++;
          else if (line[i] === ']' && cDepth === 0) {
            bDepth--;
            if (bDepth === 0) { i++; break; }
          }
          i++;
        }
        while (i < n && (line[i] === ' ' || line[i] === '\t')) i++;
      }
      if (i >= n || line[i] !== '{') return null;
      const titleStart = i + 1;
      let depth = 0;
      let titleEnd = -1;
      for (let j = i; j < n; j++) {
        if (line[j] === '\\') { j++; continue; }
        if (line[j] === '{') depth++;
        else if (line[j] === '}') {
          depth--;
          if (depth === 0) {
            titleEnd = j;
            break;
          }
        }
      }
      if (titleEnd === -1) return null;
      return {
        cmdName,
        prefix: line.slice(0, titleStart),
        titleText: line.slice(titleStart, titleEnd),
        suffix: line.slice(titleEnd),
      };
    }

    function expandStartToAdjacentHeading(allLines, startLine, item) {
      if (!Array.isArray(allLines) || startLine < 2) return startLine;
      if (item && (item.kind === 'table' || item.kind === 'figure')) return startLine;
      if (parseLatexHeadingLine(allLines[startLine - 1] || '')) return startLine;
      const limit = Math.max(1, startLine - 5);
      for (let ln = startLine - 1; ln >= limit; ln--) {
        const s = (allLines[ln - 1] || '').trim();
        if (!s || s.startsWith('%') || s.startsWith('\\label')) continue;
        const hInfo = parseLatexHeadingLine(allLines[ln - 1] || '');
        if (hInfo) {
          return ln;
        }
        break;
      }
      return startLine;
    }

    function computeProseClipEndLine(allLines, startLine, endLine, item) {
      if (!Array.isArray(allLines) || endLine <= startLine) return endLine;
      if (item && (item.kind === 'table' || item.kind === 'figure')) return endLine;
      let seenContent = false;
      for (let ln = startLine; ln <= endLine; ln++) {
        const s = (allLines[ln - 1] || '').trim();
        if (seenContent && /^\\begin\{(?:table|figure|algorithm)\*?\}/.test(s)) {
          let clip = ln - 1;
          while (clip > startLine && !(allLines[clip - 1] || '').trim()) clip--;
          return clip >= startLine ? clip : endLine;
        }
        if (s && !s.startsWith('%')) seenContent = true;
      }
      return endLine;
    }

    function splitInlineSliceFields(allLines, startLine, endLine) {
      const slice = allLines.slice(startLine - 1, endLine);
      const leadingBlanks = [];
      let headingIdx = -1;
      let headingInfo = null;
      for (let i = 0; i < slice.length; i++) {
        if (!slice[i].trim()) {
          leadingBlanks.push(slice[i]);
          continue;
        }
        const parsed = parseLatexHeadingLine(slice[i]);
        if (parsed) {
          headingIdx = i;
          headingInfo = parsed;
        }
        break;
      }
      if (headingInfo) {
        const restLines = slice.slice(headingIdx + 1);
        const hasBody = restLines.some(l => l.trim().length > 0);
        return {
          leadingBlanks,
          headingInfo,
          headingVal: headingInfo.titleText,
          hasBody,
          bodyVal: restLines.join('\n'),
        };
      }
      return {
        leadingBlanks: [],
        headingInfo: null,
        headingVal: '',
        hasBody: true,
        bodyVal: slice.join('\n'),
      };
    }

    function reconstructInlineFullContent(state) {
      const lines = state.fullLines.slice();
      let sliceLines;
      if (state.headingInfo) {
        const cleanTitle = (state.headingVal || '').replace(/[\r\n]+/g, ' ');
        const rebuiltHeading = state.headingInfo.prefix + cleanTitle + state.headingInfo.suffix;
        if (state.hasBody || (state.bodyVal && state.bodyVal.length > 0)) {
          sliceLines = [...state.leadingBlanks, rebuiltHeading, ...(state.bodyVal || '').split('\n')];
        } else {
          sliceLines = [...state.leadingBlanks, rebuiltHeading];
        }
      } else {
        sliceLines = (state.bodyVal || '').split('\n');
      }
      lines.splice(state.startLine - 1, state.endLine - state.startLine + 1, ...sliceLines);
      return { fullContent: lines.join('\n'), newLines: lines, newEndLine: state.startLine + sliceLines.length - 1 };
    }

    async function fetchTexDataOnly(targetRel = null) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) return null;
        let data = await MCP_BRIDGE.callTool(
          'app_get_tex',
          {
            pdf_path: currentPdfPath || undefined,
            file: currentFile || undefined,
            zh_path: currentZhPath || undefined,
            tex_rel: targetRel || undefined,
          },
          9,
        );
        if (data && data.encoding === 'json+gzip' && typeof data.tex_gz_b64 === 'string' && data.tex_gz_b64) {
          data = JSON.parse(await decodeGzipBase64ToText(data.tex_gz_b64));
        }
        return data;
      }
      const qsParts = [];
      if (currentFile) qsParts.push('file=' + encodeURIComponent(currentFile));
      if (targetRel) qsParts.push('tex_rel=' + encodeURIComponent(targetRel));
      const url = `/api/tex${qsParts.length ? '?' + qsParts.join('&') : ''}`;
      const res = await fetch(url, { cache: 'no-store' });
      if (!res.ok) return null;
      return await res.json();
    }

    function closeInlineCardEditor(force = false) {
      if (!inlineCardEdit) return;
      if (inlineCardEdit.dirty && !force && !inlineCardEdit.discardPending) {
        inlineCardEdit.discardPending = true;
        renderZhPane(true);
        showToast('卡片内有未保存修改，再次点击「✕ 放弃修改」关闭或按 Ctrl+S 保存');
        return;
      }
      inlineCardEdit = null;
      renderZhPane(true);
    }

    async function toggleInlineCardEditor(itemId) {
      if (!itemId) return;
      if (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit()) {
        showToast(`当前协同角色（${collabState.role || 'viewer'}）为只读权限，无法编辑源码`);
        return;
      }
      if (inlineCardEdit && inlineCardEdit.itemId === itemId) {
        closeInlineCardEditor(false);
        return;
      }
      if (inlineCardEdit && inlineCardEdit.dirty) {
        showToast(`卡片 ${inlineCardEdit.itemId} 有未保存修改，请先保存或收起后再切换`);
        return;
      }
      const item = itemById[itemId];
      if (!item) return;

      // Determine target .tex subfile quickly
      let hintRel = currentTex && currentTex.item_files && currentTex.item_files[itemId]
        ? currentTex.item_files[itemId].rel
        : null;
      if (!hintRel && typeof item.lines === 'string' && item.lines.includes(':')) {
        const maybeFile = item.lines.split(':')[0].trim();
        if (/\.tex$/i.test(maybeFile)) hintRel = maybeFile;
      }

      if (texDirty && currentTex && hintRel && (currentTex.tex_rel || currentTex.tex) === hintRel) {
        showToast(`「LaTeX 源码」标签页对 ${hintRel} 有未保存修改，请先保存后再在卡片内就地编辑`);
        return;
      }

      try {
        let data = await fetchTexDataOnly(hintRel);
        if (!data || !data.available) {
          showToast(data?.error || '未找到对应的 .tex 源码文件');
          return;
        }
        const mappedRel = data.item_files && data.item_files[itemId] ? data.item_files[itemId].rel : null;
        if (mappedRel && mappedRel !== (data.tex_rel || data.tex)) {
          if (texDirty && currentTex && (currentTex.tex_rel || currentTex.tex) === mappedRel) {
            showToast(`「LaTeX 源码」标签页对 ${mappedRel} 有未保存修改，请先保存`);
            return;
          }
          data = await fetchTexDataOnly(mappedRel);
          if (!data || !data.available) {
            showToast(`无法读取子文件 ${mappedRel}`);
            return;
          }
        }
        if (texDirty && currentTex && (currentTex.tex_rel || currentTex.tex) === (data.tex_rel || data.tex)) {
          showToast(`「LaTeX 源码」标签页对 ${data.tex_rel || data.tex} 有未保存修改，请先保存`);
          return;
        }

        // Draft mode protection: never open inline card editor against shared disk text if
        // this file already has a saved personal draft (would overwrite earlier draft edits).
        const resolvedRel = data.tex_rel || data.tex || '';
        if (typeof collabIsDraftMode === 'function' && collabIsDraftMode() && resolvedRel) {
          try {
            const dCheck = await collabDraftApi({ action: 'get', rel_path: resolvedRel });
            if (dCheck && dCheck.ok && dCheck.hasDraft) {
              showToast(`当前文件 (${resolvedRel}) 已有未提交个人草稿，已为你切至「LaTeX 源码」标签页继续编辑草稿`);
              await setRightPaneMode('tex', itemId, true);
              if (
                texTextarea &&
                currentTex &&
                (currentTex.tex_rel || currentTex.tex) === resolvedRel &&
                !texDirty &&
                typeof dCheck.content === 'string' &&
                texTextarea.value !== dCheck.content
              ) {
                texTextarea.value = dCheck.content;
                texDirty = false;
                if (typeof collabState !== 'undefined') collabState.draftBehindBy = dCheck.behindBy || 0;
                scheduleRenderTexGutter(60);
                scheduleRenderTexHighlight(20);
                if (typeof collabUpdateUi === 'function') collabUpdateUi();
              }
              return;
            }
          } catch (_) {}
        }

        const fullLines = (data.content || '').split('\n');
        const total = Math.max(1, fullLines.length);
        let sp = data.spans && Array.isArray(data.spans[itemId]) ? data.spans[itemId] : null;
        if (!sp && item.lines) sp = parseLineRangeFallback(item.lines);
        if (!sp) {
          showToast(`未能在 ${data.tex_rel || data.tex} 中定位 ${itemId}，已为你切至全屏源码`);
          setRightPaneMode('tex', itemId, true);
          return;
        }
        let startLine = Math.max(1, Math.min(total, Number(sp[0]) || 1));
        const fullEndLine = Math.max(startLine, Math.min(total, Number(sp[1]) || startLine));
        startLine = expandStartToAdjacentHeading(fullLines, startLine, item);
        const clipEndLine = computeProseClipEndLine(fullLines, startLine, fullEndLine, item);
        const fields = splitInlineSliceFields(fullLines, startLine, clipEndLine);

        inlineCardEdit = {
          itemId,
          texRel: data.tex_rel || data.tex || '',
          origMtime: data.mtime || null,
          fullLines,
          startLine,
          endLine: clipEndLine,
          fullEndLine,
          expandedFull: clipEndLine === fullEndLine,
          leadingBlanks: fields.leadingBlanks,
          headingInfo: fields.headingInfo,
          headingVal: fields.headingVal,
          hasBody: fields.hasBody,
          bodyVal: fields.bodyVal,
          dirty: false,
          saving: false,
          compiling: false,
          conflictPending: false,
          discardPending: false,
          errorMsg: '',
        };
        selectedZhId = itemId;
        renderZhPane(true);
        requestAnimationFrame(() => {
          const ed = zhList.querySelector('.inline-tex-editor');
          if (ed) {
            scrollChildIntoContainer(zhList, ed, 'center', 'smooth');
            const firstInput = ed.querySelector('.inline-tex-title-input') || ed.querySelector('.inline-tex-area');
            if (firstInput) firstInput.focus({ preventScroll: true });
          }
        });
      } catch (e) {
        console.error(e);
        showToast('读取卡片对应源码失败: ' + (e?.message || e));
      }
    }

    function toggleInlineExpandFull() {
      const st = inlineCardEdit;
      if (!st || st.fullEndLine <= st.endLine && st.expandedFull) return;
      if (st.dirty) {
        showToast('请先保存当前改动后再切换展开范围');
        return;
      }
      const nextEnd = st.expandedFull
        ? computeProseClipEndLine(st.fullLines, st.startLine, st.fullEndLine, itemById[st.itemId])
        : st.fullEndLine;
      const fields = splitInlineSliceFields(st.fullLines, st.startLine, nextEnd);
      st.endLine = nextEnd;
      st.expandedFull = (nextEnd === st.fullEndLine);
      st.leadingBlanks = fields.leadingBlanks;
      st.headingInfo = fields.headingInfo;
      st.headingVal = fields.headingVal;
      st.hasBody = fields.hasBody;
      st.bodyVal = fields.bodyVal;
      renderZhPane(true);
    }

    async function saveInlineCardEditor(compileAfter = false, forceOverride = false) {
      const st = inlineCardEdit;
      if (!st || st.saving || st.compiling) return;
      const force = Boolean(forceOverride || st.conflictPending);
      const { fullContent, newLines, newEndLine } = reconstructInlineFullContent(st);
      const lineDelta = newEndLine - st.endLine;
      const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');

      st.saving = !compileAfter;
      st.compiling = compileAfter;
      st.errorMsg = '';
      st.discardPending = false;
      renderZhPane(true);
      if (compileAfter) {
        liveDot.classList.add('updating');
        showToast(`正在保存 ${st.texRel} 并编译刷新左侧 PDF...`);
      }

      try {
        // Async Personal Draft isolation: save inline card edits to personal draft overlay instead of mutating shared disk .tex
        if (typeof collabIsDraftMode === 'function' && collabIsDraftMode()) {
          const dRes = await collabDraftApi({
            action: 'save',
            rel_path: st.texRel || undefined,
            content: fullContent,
          });
          if (!dRes || !dRes.ok) {
            st.errorMsg = dRes?.error || '保存个人草稿失败';
            showToast('保存个人草稿失败: ' + st.errorMsg);
            return;
          }
          st.fullLines = newLines;
          st.endLine = newEndLine;
          st.fullEndLine = Math.max(newEndLine, st.fullEndLine + lineDelta);
          st.dirty = false;
          st.conflictPending = false;
          collabState.draftBehindBy = dRes.behindBy || 0;
          if (currentTex && (currentTex.tex_rel || currentTex.tex) === st.texRel && texTextarea) {
            texTextarea.value = fullContent;
            texDirty = false;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          }
          collabUpdateUi();
          if (compileAfter) {
            const pEngine = chosenEngine || 'auto';
            const prevRes = await collabDraftApi({
              action: 'compile_preview',
              rel_path: st.texRel || undefined,
              content: fullContent,
              engine: pEngine,
            });
            if (!prevRes || !prevRes.ok) {
              st.errorMsg = (prevRes && prevRes.errors && prevRes.errors[0] && prevRes.errors[0].message) || prevRes?.error || '个人草稿预览编译失败';
              renderTexDiagnostics(prevRes?.errors || [{ line: null, message: st.errorMsg }], [], null, prevRes?.log_tail || '', true);
              showToast('个人草稿预览编译失败: ' + st.errorMsg);
              return;
            }
            if (Array.isArray(prevRes.pages) && prevRes.pages.length) {
              enterDraftPreviewPdfMode(prevRes);
            }
            showToast(`👁 个人草稿已保存并预览编译成功 (${((prevRes.elapsed_ms || 0) / 1000).toFixed(1)}s · 公共稿不受影响)`);
          } else {
            showToast(`💾 个人草稿已保存 (${dRes.relPath || st.texRel} · 仅自己可见)`);
          }
          return;
        }

        const useHostRoomRpc = Boolean(
          typeof collabState !== 'undefined'
          && collabState.connected
          && collabState.apiBase
          && !collabState.remoteRpcUrl
          && !(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)
          && typeof collabProxyRequest === 'function'
        );

        let res;
        if (useHostRoomRpc) {
          const roomRpcUrl = String(collabState.apiBase).replace(/\/api\/?$/, '/rpc');
          const toolName = compileAfter ? 'app_compile_tex' : 'app_save_tex';
          const toolArgs = {
            content: fullContent,
            tex_rel: st.texRel || undefined,
            expected_mtime: st.origMtime || undefined,
            force,
            ...(compileAfter ? { engine: chosenEngine, run_bibtex: 'auto' } : {}),
          };
          const rpcWrap = await collabProxyRequest(roomRpcUrl, {
            method: 'POST',
            payload: {
              name: toolName,
              user: collabState.user || undefined,
              client_id: collabState.clientId || undefined,
              arguments: toolArgs,
            },
            timeout: compileAfter ? 115 : 25,
          });
          if (!rpcWrap || typeof rpcWrap !== 'object') {
            res = { ok: false, error: '协同房间无响应' };
          } else if (rpcWrap.error) {
            const emsg = typeof rpcWrap.error === 'string'
              ? rpcWrap.error
              : (rpcWrap.error.message || JSON.stringify(rpcWrap.error));
            res = { ok: false, error: emsg };
          } else if (rpcWrap.ok === false && !rpcWrap.result && rpcWrap.structuredContent === undefined) {
            const rawErr = rpcWrap.error || (rpcWrap.data && rpcWrap.data.error) || '协同请求失败';
            res = { ok: false, error: typeof rawErr === 'string' ? rawErr : (rawErr.message || JSON.stringify(rawErr)) };
          } else {
            const inner = (rpcWrap.result && typeof rpcWrap.result === 'object') ? rpcWrap.result : rpcWrap;
            if (inner && inner.isError) {
              const txt = Array.isArray(inner.content)
                ? inner.content.map((b) => (b && b.text) || '').join('\n').trim()
                : '协同工具返回错误';
              res = { ok: false, error: txt || '协同工具返回错误' };
            } else {
              res = (inner && inner.structuredContent !== undefined) ? inner.structuredContent : inner;
            }
          }
        } else if (compileAfter) {
          if (IS_MCP_APP) {
            res = await MCP_BRIDGE.callTool(
              'app_compile_tex',
              {
                content: fullContent,
                tex_rel: st.texRel || undefined,
                expected_mtime: st.origMtime || undefined,
                force,
                engine: chosenEngine,
                run_bibtex: 'auto',
                pdf_path: currentPdfPath || undefined,
                file: currentFile || undefined,
                zh_path: currentZhPath || undefined,
              },
              10,
            );
          } else {
            const httpRes = await fetch('/api/compile', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
              body: JSON.stringify({
                file: currentFile,
                tex_rel: st.texRel || null,
                content: fullContent,
                expected_mtime: st.origMtime || null,
                force,
                engine: chosenEngine,
                run_bibtex: 'auto',
              }),
            });
            res = await httpRes.json();
          }
        } else {
          if (IS_MCP_APP) {
            res = await MCP_BRIDGE.callTool(
              'app_save_tex',
              {
                content: fullContent,
                tex_rel: st.texRel || undefined,
                expected_mtime: st.origMtime || undefined,
                force,
                pdf_path: currentPdfPath || undefined,
                file: currentFile || undefined,
                zh_path: currentZhPath || undefined,
              },
              10,
            );
          } else {
            const httpRes = await fetch('/api/tex', {
              method: 'POST',
              headers: { 'Content-Type': 'application/json', 'X-Viewer-Token': VIEWER_TOKEN },
              body: JSON.stringify({
                file: currentFile,
                tex_rel: st.texRel || null,
                content: fullContent,
                expected_mtime: st.origMtime || null,
                force,
              }),
            });
            res = await httpRes.json();
          }
        }

        if (res && res.conflict) {
          st.conflictPending = true;
          st.errorMsg = res.error || '磁盘文件已变动，再次点击「⚠ 确认覆盖」将强制写入';
          showToast(st.errorMsg);
          return;
        }

        const savedOk = compileAfter ? Boolean(res && (res.saved || res.ok)) : Boolean(res && res.ok);
        if (savedOk) {
          st.origMtime = (compileAfter ? res.tex_mtime : res.mtime) || st.origMtime;
          st.fullLines = newLines;
          st.endLine = newEndLine;
          st.fullEndLine = Math.max(newEndLine, st.fullEndLine + lineDelta);
          st.dirty = false;
          st.conflictPending = false;
          // Keep full LaTeX tab synchronized if it holds the same file cleanly; only update
          // OT syncedText together with the exact server rev to preserve syncedText === doc@rev.
          if (currentTex && (currentTex.tex_rel || currentTex.tex) === st.texRel && !texDirty) {
            currentTex.content = fullContent;
            currentTex.mtime = st.origMtime;
            if (res.spans) currentTex.spans = res.spans;
            if (res.item_files) currentTex.item_files = res.item_files;
            if (res.tex_files) currentTex.tex_files = res.tex_files;
            if (texTextarea) texTextarea.value = fullContent;
            if (
              typeof collabState !== 'undefined'
              && collabState.connected
              && collabState.file === st.texRel
              && res.collab_rev !== undefined
              && Number.isInteger(Number(res.collab_rev))
            ) {
              collabState.rev = Number(res.collab_rev);
              collabState.syncedText = fullContent.replace(/\r\n/g, '\n');
              collabState.inFlight = null;
            }
          }
          if (currentMeta && st.origMtime) currentMeta.tex_mtime = st.origMtime;
          loadGitStatus(true);
        }

        if (compileAfter) {
          if (!res || !res.ok) {
            const firstErr = (res && Array.isArray(res.errors) && res.errors[0]) ? res.errors[0] : null;
            st.errorMsg = firstErr
              ? `${firstErr.file ? firstErr.file + ':' : ''}${firstErr.line ? 'L' + firstErr.line + ' ' : ''}${firstErr.message}`
              : (res?.error || '编译失败');
            renderTexDiagnostics(res?.errors || [], res?.warnings || [], res?.diagnostics || null, res?.log_tail || '', true);
            showToast(`编译存在错误：${st.errorMsg}`);
            return;
          }
          renderTexDiagnostics([], res.warnings || [], res.diagnostics || [], res.log_tail || '', false);
          if (res.isolated && Array.isArray(res.pages) && res.pages.length && typeof enterUserBuildPdfMode === 'function') {
            enterUserBuildPdfMode(res);
            showToast(
              res.published_shared
                ? `👤 已独立编译并同步公共 PDF (${res.elapsed_sec || 0}s)`
                : `👤 已独立编译 (${res.elapsed_sec || 0}s，不影响其他协作者)`
            );
          } else {
            await Promise.all([loadMeta(true, false), loadZh(false)]);
            showToast(`✅ 已保存并编译 (${res.elapsed_sec}s)，左侧 PDF 已实时刷新`);
          }
        } else if (savedOk) {
          showToast(`✅ 已保存 ${st.texRel}（按 Ctrl+Enter 可立即编译刷新 PDF）`);
        } else {
          st.errorMsg = res?.error || '保存失败';
          showToast('保存失败: ' + st.errorMsg);
        }
      } catch (e) {
        console.error(e);
        st.errorMsg = String(e?.message || e);
        showToast('请求失败: ' + st.errorMsg);
      } finally {
        if (inlineCardEdit === st) {
          st.saving = false;
          st.compiling = false;
          renderZhPane(true);
        }
        if (compileAfter) setTimeout(() => liveDot.classList.remove('updating'), 350);
      }
    }

    function buildInlineCardEditorDom(st) {
      const box = document.createElement('div');
      box.className = 'inline-tex-editor';
      box.onclick = (e) => e.stopPropagation();
      box.onmousedown = (e) => e.stopPropagation();

      const head = document.createElement('div');
      head.className = 'inline-tex-head';
      const loc = document.createElement('span');
      loc.className = 'inline-tex-loc';
      const lkTag = lockedSet.has(st.itemId) ? ' · 🔒 已锁(人工改自动更新锁)' : '';
      loc.textContent = `${st.texRel} · L${st.startLine}–${st.endLine}${lkTag}`;
      head.appendChild(loc);

      const hBtns = document.createElement('div');
      hBtns.className = 'inline-tex-head-btns';
      if (st.fullEndLine > st.endLine || (st.expandedFull && computeProseClipEndLine(st.fullLines, st.startLine, st.fullEndLine, itemById[st.itemId]) < st.fullEndLine)) {
        const expBtn = document.createElement('button');
        expBtn.type = 'button';
        expBtn.textContent = st.expandedFull ? '仅看正文' : `展开全段 (L${st.startLine}–${st.fullEndLine})`;
        expBtn.title = '切换是否包含紧随其后的表格/图表 LaTeX 代码';
        expBtn.onclick = (e) => { e.stopPropagation(); toggleInlineExpandFull(); };
        hBtns.appendChild(expBtn);
      }
      const fullBtn = document.createElement('button');
      fullBtn.type = 'button';
      fullBtn.textContent = '↗ 全屏源码';
      fullBtn.title = '切换到右侧「LaTeX 源码」完整 IDE 标签页';
      fullBtn.onclick = (e) => {
        e.stopPropagation();
        if (st.dirty) {
          showToast('当前卡片内有未保存修改，请先点保存后再切去全屏源码');
          return;
        }
        const targetId = st.itemId;
        inlineCardEdit = null;
        setRightPaneMode('tex', targetId, true);
      };
      hBtns.appendChild(fullBtn);
      head.appendChild(hBtns);
      box.appendChild(head);

      const handleShortcutKey = (e) => {
        if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
          e.preventDefault();
          saveInlineCardEditor(false);
        } else if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          saveInlineCardEditor(true);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeInlineCardEditor(false);
        }
      };

      if (st.headingInfo) {
        const hField = document.createElement('div');
        hField.className = 'inline-tex-field';
        const hLbl = document.createElement('div');
        hLbl.className = 'inline-tex-label';
        hLbl.textContent = `标题 (${st.headingInfo.cmdName}) — 直接改文字，无需手写花括号`;
        const hInput = document.createElement('input');
        hInput.type = 'text';
        hInput.className = 'inline-tex-title-input';
        hInput.value = st.headingVal;
        hInput.spellcheck = false;
        hInput.oninput = () => {
          st.headingVal = hInput.value;
          st.dirty = true;
          st.discardPending = false;
          st.conflictPending = false;
          const saveB = box.querySelector('.inline-save-btn');
          if (saveB) { saveB.textContent = '💾 保存*'; saveB.classList.add('is-dirty'); }
        };
        hInput.onkeydown = handleShortcutKey;
        hField.appendChild(hLbl);
        hField.appendChild(hInput);
        box.appendChild(hField);
      }

      if (st.hasBody || !st.headingInfo) {
        const bField = document.createElement('div');
        bField.className = 'inline-tex-field';
        const bLbl = document.createElement('div');
        bLbl.className = 'inline-tex-label';
        bLbl.textContent = st.headingInfo ? '正文 LaTeX' : '对应 LaTeX 源码';
        const area = document.createElement('textarea');
        area.className = 'inline-tex-area';
        area.value = st.bodyVal;
        area.spellcheck = false;
        const lineCnt = (st.bodyVal || '').split('\n').length;
        area.rows = Math.max(4, Math.min(11, lineCnt + 1));
        area.oninput = () => {
          st.bodyVal = area.value;
          st.dirty = true;
          st.discardPending = false;
          st.conflictPending = false;
          const saveB = box.querySelector('.inline-save-btn');
          if (saveB) { saveB.textContent = '💾 保存*'; saveB.classList.add('is-dirty'); }
        };
        area.onkeydown = handleShortcutKey;
        bField.appendChild(bLbl);
        bField.appendChild(area);
        box.appendChild(bField);
      }

      if (st.errorMsg) {
        const errBox = document.createElement('div');
        errBox.className = 'inline-tex-err';
        const errTxt = document.createElement('span');
        errTxt.textContent = `❌ ${st.errorMsg}`;
        errBox.appendChild(errTxt);
        const goBtn = document.createElement('button');
        goBtn.type = 'button';
        goBtn.style.height = '20px';
        goBtn.style.fontSize = '10px';
        goBtn.textContent = '去排错';
        goBtn.onclick = (e) => {
          e.stopPropagation();
          const targetId = st.itemId;
          inlineCardEdit = null;
          setRightPaneMode('tex', targetId, true);
        };
        errBox.appendChild(goBtn);
        box.appendChild(errBox);
      }

      const actRow = document.createElement('div');
      actRow.className = 'inline-tex-actions';
      const leftAct = document.createElement('div');
      leftAct.className = 'inline-tex-actions-left';

      const saveBtn = document.createElement('button');
      saveBtn.type = 'button';
      saveBtn.className = 'tex-save-btn inline-save-btn' + (st.dirty ? ' is-dirty' : '');
      saveBtn.disabled = st.saving || st.compiling;
      saveBtn.textContent = st.saving ? '保存中...' : (st.conflictPending ? '⚠ 确认覆盖' : (st.dirty ? '💾 保存*' : '💾 保存'));
      saveBtn.title = '仅写入 .tex 文件，不重新编译 (Ctrl+S)';
      saveBtn.onclick = (e) => { e.stopPropagation(); saveInlineCardEditor(false); };
      leftAct.appendChild(saveBtn);

      const compBtn = document.createElement('button');
      compBtn.type = 'button';
      compBtn.className = 'tex-compile-btn';
      compBtn.disabled = st.saving || st.compiling;
      compBtn.textContent = st.compiling ? '⏳ 编译中...' : '⚡ 保存并编译';
      compBtn.title = '保存并立即编译刷新左侧 PDF，保持当前中文对照不动 (Ctrl+Enter)';
      compBtn.onclick = (e) => { e.stopPropagation(); saveInlineCardEditor(true); };
      leftAct.appendChild(compBtn);

      const rightAct = document.createElement('div');
      rightAct.className = 'inline-tex-actions-right';
      const closeBtn = document.createElement('button');
      closeBtn.type = 'button';
      closeBtn.textContent = st.discardPending ? '✕ 放弃修改' : '✕ 收起';
      closeBtn.onclick = (e) => { e.stopPropagation(); closeInlineCardEditor(Boolean(st.discardPending)); };
      rightAct.appendChild(closeBtn);

      actRow.appendChild(leftAct);
      actRow.appendChild(rightAct);
      box.appendChild(actRow);
      return box;
    }

    function renderZhPane(preserveScroll = true) {
      const prevScroll = zhList.scrollTop;
      filterAllBtn.classList.toggle('active', zhFilterMode === 'all');
      filterPageBtn.classList.toggle('active', zhFilterMode === 'page');
      if (filterLockedBtn) filterLockedBtn.classList.toggle('active', zhFilterMode === 'locked');
      filterTodoBtn.classList.toggle('active', zhFilterMode === 'todo');
      filterPageBtn.textContent = `仅当前页 (P${currentPage})`;
      autoSyncBtn.classList.toggle('active', autoFollow);
      lastRenderedFilterPage = zhFilterMode === 'page' ? currentPage : null;
      renderLockControls();

      const zhTitleEl = zhPane.querySelector('.zh-title');
      if (zhTitleEl) {
        zhTitleEl.title = (currentZh && currentZh.available && currentZh.title_zh) ? currentZh.title_zh : '';
      }

      if (!currentZh || !currentZh.available) {
        zhCountPill.textContent = '无';
        zhUpdatedAt.textContent = currentZh?.error ? 'JSON 异常' : '未挂载对照';
        zhList.textContent = '';
        const emptyDiv = document.createElement('div');
        emptyDiv.className = 'zh-empty';
        if (currentZh?.error) {
          emptyDiv.textContent = `中文对照 JSON 解析失败：${currentZh.error}`;
        } else {
          emptyDiv.textContent = currentZh?.note || '当前 PDF 暂无中文对照 JSON。';
        }
        zhList.appendChild(emptyDiv);
        return;
      }

      zhUpdatedAt.textContent = `同步 ${currentZh.mtime_str}`;
      const q = zhFilterInput.value.trim().toLowerCase();
      const allItems = currentZh.items || [];
      const filtered = allItems.filter(item => {
        if (zhFilterMode === 'page' && !itemMatchesPage(item, currentPage)) return false;
        if (zhFilterMode === 'locked' && !lockedSet.has(item.id)) return false;
        if (zhFilterMode === 'todo' && !item.is_todo) return false;
        if (q) {
          const hay = `${item.id} ${item.section} ${item.title} ${item.en_preview} ${item.zh} p${item.page}`.toLowerCase();
          if (!hay.includes(q)) return false;
        }
        return true;
      });

      lastFilteredIds = filtered.map(it => it.id);
      zhCountPill.textContent = `${filtered.length}/${allItems.length} 段`;
      if (!filtered.length) {
        zhList.textContent = '';
        const emptyDiv = document.createElement('div');
        emptyDiv.className = 'zh-empty';
        emptyDiv.textContent = '当前筛选条件下无匹配段落。';
        zhList.appendChild(emptyDiv);
        updateBatchReviewUi();
        return;
      }

      const frag = document.createDocumentFragment();
      filtered.forEach(item => {
        const isLocked = lockedSet.has(item.id);
        const isPicked = pickedIds.has(item.id);
        const card = document.createElement('article');
        card.className = 'zh-card';
        card.dataset.id = item.id;
        card.dataset.page = String(item.page);
        if (itemMatchesPage(item, currentPage)) card.classList.add('is-current-page');
        if (item.id === selectedZhId) card.classList.add('is-selected');
        if (item.is_todo) card.classList.add('is-todo');
        if (isLocked) card.classList.add('is-locked');
        if (isPicked) card.classList.add('is-picked');
        const itemAuthors = getAuthorAttributionForItem(item);
        if (itemAuthors.length > 0) {
          card.classList.add('has-author');
          card.style.setProperty('--card-author-col', itemAuthors[0].color);
        }

        const metaRow = document.createElement('div');
        metaRow.className = 'zh-card-meta';

        const pickBtn = document.createElement('button');
        pickBtn.type = 'button';
        pickBtn.className = 'card-pick-btn' + (isPicked ? ' is-picked' : '');
        pickBtn.textContent = isPicked ? '✓' : '';
        pickBtn.title = '勾选加入多段联合审校（支持 Shift 连续多选，快捷键 X）';
        pickBtn.setAttribute('aria-label', `勾选 ${item.id}`);
        pickBtn.setAttribute('aria-pressed', isPicked ? 'true' : 'false');
        pickBtn.onclick = (e) => {
          e.stopPropagation();
          togglePickItem(item.id, e.shiftKey);
        };
        metaRow.appendChild(pickBtn);

        const idBadge = document.createElement('span');
        idBadge.className = 'badge badge-id';
        idBadge.textContent = item.id;
        metaRow.appendChild(idBadge);

        const pgBadge = document.createElement('span');
        pgBadge.className = 'badge badge-page';
        pgBadge.textContent = `P${item.page}`;
        metaRow.appendChild(pgBadge);

        if (item.lines) {
          const lnBadge = document.createElement('span');
          lnBadge.className = 'badge badge-lines';
          lnBadge.textContent = item.lines;
          metaRow.appendChild(lnBadge);
        }

        if (item.is_todo) {
          const todoBadge = document.createElement('span');
          todoBadge.className = 'badge badge-todo';
          todoBadge.textContent = 'TODO';
          metaRow.appendChild(todoBadge);
        }

        if (itemAuthors.length > 0) {
          const primaryA = itemAuthors[0];
          const aPill = document.createElement('span');
          aPill.className = 'zh-card-author-pill';
          aPill.style.setProperty('--card-author-border', hexToRgba(primaryA.color, 0.55));
          aPill.style.setProperty('--card-author-bg', hexToRgba(primaryA.color, 0.14));
          itemAuthors.slice(0, 3).forEach(a => {
            const dot = document.createElement('span');
            dot.className = 'author-dot';
            dot.style.background = a.color;
            aPill.appendChild(dot);
          });
          const aTxt = document.createElement('span');
          aTxt.textContent = itemAuthors.length === 1
            ? `${primaryA.user} 改了 ${primaryA.count} 行`
            : itemAuthors.slice(0, 2).map(a => `${a.user}(${a.count})`).join(' · ') + (itemAuthors.length > 2 ? '…' : '');
          aPill.appendChild(aTxt);
          aPill.title = itemAuthors.map(a => `● ${a.user} 修改了 ${a.count} 行`).join('\n') + '\n点击跳源码定位';
          aPill.addEventListener('click', (ev) => {
            ev.stopPropagation();
            jumpToAuthorLocation(primaryA.user, primaryA.file, primaryA.firstLine, primaryA.firstLine, true);
          });
          metaRow.appendChild(aPill);
        }

        const copyBtn = document.createElement('button');
        copyBtn.className = 'copy-id-btn';
        copyBtn.textContent = '复制编号';
        copyBtn.title = `复制 ${item.id} (${item.lines || 'P' + item.page})`;
        copyBtn.onclick = async (e) => {
          e.stopPropagation();
          const tag = `${item.id} (${item.lines || 'P' + item.page})`;
          const ok = await copyTextToClipboard(tag);
          showToast(ok ? `已复制 ${tag}` : `复制失败：${tag}`);
        };
        metaRow.appendChild(copyBtn);

        const isInlineEditing = Boolean(inlineCardEdit && inlineCardEdit.itemId === item.id);
        const editTexBtn = document.createElement('button');
        editTexBtn.className = 'edit-tex-card-btn' + (isInlineEditing ? ' active' : '');
        editTexBtn.textContent = isInlineEditing ? '📝 收起编辑' : '📝 改英文';
        editTexBtn.title = `在当前中文卡片内直接展开标题/正文 LaTeX 编辑框，边看中文和 PDF 边改并一键编译（Shift+点击跳全屏源码）`;
        editTexBtn.onclick = (e) => {
          e.stopPropagation();
          if (e.shiftKey) {
            setRightPaneMode('tex', item.id, true);
          } else {
            toggleInlineCardEditor(item.id);
          }
        };
        metaRow.appendChild(editTexBtn);

        const cmtBtn = document.createElement('button');
        cmtBtn.type = 'button';
        cmtBtn.className = 'edit-tex-card-btn';
        const openForCard = (commentsData && Array.isArray(commentsData.threads))
          ? commentsData.threads.filter(t => t.item_id === item.id && t.status !== 'resolved').length
          : 0;
        cmtBtn.textContent = openForCard > 0 ? `💬 ${openForCard}` : '💬';
        cmtBtn.title = `对 ${item.id} 发表或查看审稿批注`;
        cmtBtn.onclick = (e) => {
          e.stopPropagation();
          const fInfo = currentTex && currentTex.item_files ? currentTex.item_files[item.id] : null;
          let rel = fInfo ? fInfo.rel : '';
          let ls = fInfo && Array.isArray(fInfo.span) ? fInfo.span[0] : null;
          let le = fInfo && Array.isArray(fInfo.span) ? fInfo.span[1] : null;
          if (!rel && typeof item.lines === 'string' && item.lines.includes(':')) {
            rel = item.lines.split(':')[0].trim();
          }
          if (!ls && item.lines) {
            const rng = parseLineRangeFallback(item.lines);
            if (rng) { ls = rng[0]; le = rng[1]; }
          }
          openCommentForTarget({
            item_id: item.id,
            tex_rel: rel,
            line_start: ls,
            line_end: le,
            quote: (item.en_preview || item.title || '').slice(0, 180),
          });
        };
        metaRow.appendChild(cmtBtn);

        const lockBtn = document.createElement('button');
        lockBtn.className = 'lock-card-btn' + (isLocked ? ' is-locked' : '');
        lockBtn.textContent = isLocked ? '🔒 已锁定' : '🔓 锁定';
        lockBtn.title = isLocked ? '点击解锁：解锁后 Agent 才允许修改该段对应的 .tex 源码' : '点击锁定：锁定后 Agent 将被 Hook 拦截，无法擅自修改该段';
        lockBtn.onclick = (e) => {
          e.stopPropagation();
          postLockAction('toggle', [item.id]);
        };
        metaRow.appendChild(lockBtn);

        if (IS_MCP_APP) {
          if (MCP_BRIDGE) {
            mcpCapabilities = MCP_BRIDGE.getCapabilities();
          }
          const ctxBtn = document.createElement('button');
          ctxBtn.className = 'mcp-action-btn mcp-ctx-btn' + (mcpCapabilities.updateModelContext ? '' : ' mcp-cap-hidden');
          ctxBtn.textContent = '📎 对话';
          ctxBtn.title = '打开自定义提问浮层并直发左侧对话（已勾选多段时自动联合带入，快捷键 Alt+C）';
          ctxBtn.onclick = (e) => {
            e.stopPropagation();
            attachContextToAgent(item);
          };
          metaRow.appendChild(ctxBtn);

          const msgBtn = document.createElement('button');
          msgBtn.className = 'mcp-action-btn mcp-msg-btn' + (mcpCapabilities.message ? '' : ' mcp-cap-hidden');
          msgBtn.textContent = '✨ 审校';
          msgBtn.title = '打开审校提问浮层（支持选模板/自定义问题；Shift+点击跳过浮层直接秒发，快捷键 Alt+R）';
          msgBtn.onclick = (e) => {
            e.stopPropagation();
            sendReviewToAgent(item, '', { instant: e.shiftKey });
          };
          metaRow.appendChild(msgBtn);
        }

        const heading = document.createElement('div');
        heading.className = 'zh-card-heading';
        heading.innerHTML = `<span class="sec"></span> · <span class="ttl"></span>`;
        heading.querySelector('.sec').textContent = item.section || '';
        heading.querySelector('.ttl').textContent = item.title || '';

        const enPrev = document.createElement('div');
        enPrev.className = 'zh-en-preview';
        enPrev.textContent = item.en_preview || '';

        const body = document.createElement('div');
        body.className = 'zh-body';
        const sm = item.sent_map;
        if (sm && Array.isArray(sm.zh_tokens) && Array.isArray(sm.en_sents) && sm.en_sents.length > 0) {
          sm.zh_tokens.forEach(tok => {
            if (tok.s === null || tok.s === undefined) {
              body.appendChild(document.createTextNode(tok.t));
            } else {
              const sp = document.createElement('span');
              sp.className = 'zh-sent';
              sp.dataset.itemId = item.id;
              sp.dataset.sidx = String(tok.s);
              sp.textContent = tok.t;
              const mappedEn = (sm.zh_to_en && sm.zh_to_en[tok.s]) ? sm.zh_to_en[tok.s] : [];

              sp.addEventListener('mouseenter', () => {
                if (isMouseDownInZh) return;
                hoverSent = { itemId: item.id, zhIndices: [tok.s], enIndices: mappedEn };
                renderPdfHoverOverlays();
              });
              sp.addEventListener('mouseleave', () => {
                if (isMouseDownInZh) return;
                if (hoverSent && hoverSent.itemId === item.id && hoverSent.zhIndices[0] === tok.s) {
                  hoverSent = null;
                  renderPdfHoverOverlays();
                }
              });
              sp.addEventListener('click', (e) => {
                const sel = window.getSelection();
                if (justDraggedZhSelection || (sel && !sel.isCollapsed && sel.toString().trim().length > 0)) {
                  return;
                }
                e.stopPropagation();
                selectedZhId = item.id;
                suppressAutoFollowBriefly(700);
                const isSameSingle = activeSent
                  && activeSent.itemId === item.id
                  && activeSent.zhIndices.length === 1
                  && activeSent.zhIndices[0] === tok.s;
                if (isSameSingle) {
                  activeSent = null;
                  renderPdfOverlays();
                } else {
                  activeSent = { itemId: item.id, zhIndices: [tok.s], enIndices: mappedEn };
                  const rects = getEnRectsFor(item.id, mappedEn);
                  jumpToPdfRects(rects, item.id, item.page);
                }
                highlightZhCards(false);
                updateZhSentenceClasses();
              });
              body.appendChild(sp);
            }
          });
        } else {
          body.textContent = item.zh || '';
        }

        card.appendChild(metaRow);
        card.appendChild(heading);
        if (item.en_preview || (sm && sm.en_sents && sm.en_sents.length)) card.appendChild(enPrev);
        card.appendChild(body);
        if (isInlineEditing) {
          card.appendChild(buildInlineCardEditorDom(inlineCardEdit));
        }

        card.onclick = () => {
          const sel = window.getSelection();
          if (justDraggedZhSelection || (sel && !sel.isCollapsed && sel.toString().trim().length > 0)) {
            return;
          }
          selectedZhId = item.id;
          activeSent = null;
          suppressAutoFollowBriefly(700);
          jumpToPdfItem(item.id, item.page);
          flashPdfBlock(item.id);
          if (isTexPaneVisible()) {
            jumpToTexItem(item.id, false);
          }
          highlightZhCards(false);
          updateZhSentenceClasses();
        };

        frag.appendChild(card);
      });

      zhList.innerHTML = '';
      zhList.appendChild(frag);
      updateZhSentenceClasses();
      updateBatchReviewUi();
      zhList.scrollTop = preserveScroll ? prevScroll : 0;
    }

    function applyZhTextSelection(commitDomAndScroll = false) {
      const sel = window.getSelection();
      if (!sel || sel.isCollapsed || sel.rangeCount === 0) return false;
      const rawTxt = sel.toString().trim();
      if (!rawTxt) return false;
      const range = sel.getRangeAt(0);
      if (!zhList.contains(range.commonAncestorContainer)) return false;

      const hitSpans = [];
      zhList.querySelectorAll('.zh-sent').forEach(sp => {
        try {
          if (range.intersectsNode(sp)) hitSpans.push(sp);
        } catch (_) {}
      });
      if (!hitSpans.length) return false;

      const targetItemId = hitSpans[0].dataset.itemId;
      const it = itemById[targetItemId];
      if (!it || !it.sent_map) return false;

      const zhSet = new Set();
      const enSet = new Set();
      hitSpans.forEach(sp => {
        if (sp.dataset.itemId !== targetItemId) return;
        const zIdx = Number(sp.dataset.sidx);
        zhSet.add(zIdx);
        const mapped = (it.sent_map.zh_to_en && it.sent_map.zh_to_en[zIdx]) || [];
        mapped.forEach(eIdx => enSet.add(eIdx));
      });
      const zhIndices = Array.from(zhSet).sort((a, b) => a - b);
      const enIndices = Array.from(enSet).sort((a, b) => a - b);
      if (!enIndices.length) return false;

      selectedZhId = targetItemId;
      activeSent = { itemId: targetItemId, zhIndices, enIndices };
      hoverSent = null;
      renderPdfHoverOverlays();
      renderPdfActiveOverlays();

      if (commitDomAndScroll) {
        suppressAutoFollowBriefly(700);
        highlightZhCards(false);
        updateZhSentenceClasses();
        const rects = getEnRectsFor(targetItemId, enIndices);
        jumpToPdfRects(rects, targetItemId, it.page);
      }
      return true;
    }

    zhList.addEventListener('mousedown', (e) => {
      if (e.target && e.target.closest && e.target.closest('.inline-tex-editor')) return;
      if (e.button === 0) isMouseDownInZh = true;
    });
    window.addEventListener('mouseup', () => {
      if (!isMouseDownInZh) return;
      isMouseDownInZh = false;
      if (applyZhTextSelection(true)) {
        justDraggedZhSelection = true;
        setTimeout(() => { justDraggedZhSelection = false; }, 180);
      }
    });
    document.addEventListener('selectionchange', () => {
      if (isMouseDownInZh) {
        applyZhTextSelection(false);
      }
    });

    function highlightZhCards(scrollToActive = false, ignoreSuppress = false) {
      filterPageBtn.textContent = `仅当前页 (P${currentPage})`;
      const rerenderedPageFilter = (zhFilterMode === 'page' && lastRenderedFilterPage !== currentPage);
      if (rerenderedPageFilter) {
        renderZhPane(false);
      }
      let firstForPage = null;
      zhList.querySelectorAll('.zh-card').forEach(card => {
        const it = itemById[card.dataset.id];
        const isPg = it ? itemMatchesPage(it, currentPage) : (Number(card.dataset.page) === currentPage);
        card.classList.toggle('is-current-page', isPg);
        card.classList.toggle('is-selected', card.dataset.id === selectedZhId);
        if (isPg && !firstForPage) firstForPage = card;
      });
      if (scrollToActive && autoFollow && (ignoreSuppress || !suppressNextAutoFollow) && firstForPage) {
        if (isZhPaneVisible() && !rerenderedPageFilter) {
          const listRect = zhList.getBoundingClientRect();
          const cardRect = firstForPage.getBoundingClientRect();
          if (cardRect.top < listRect.top || cardRect.top > listRect.top + listRect.height * 0.45) {
            scrollChildIntoContainer(zhList, firstForPage, 'start', 'smooth');
          }
        }
        if (isTexPaneVisible()) {
          if (document.activeElement !== texTextarea && currentTex && currentTex.available) {
            jumpToTexItem(firstForPage.dataset.id, false);
          }
        }
      }
    }

    function applyLoadedMeta(meta, preserveScroll = false, isAuto = false, epoch = fileSwitchEpoch, forceRebuild = false) {
      if (!meta || epoch !== fileSwitchEpoch) return;
      const prevTexMtime = currentMeta ? currentMeta.tex_mtime : 0;
      if (meta.pdf_path) currentPdfPath = meta.pdf_path;
      if (meta.paper_dir) currentPaperDir = meta.paper_dir;
      if (meta.tex_path) currentTexPath = meta.tex_path;
      if (meta.tex_uri) {
        currentTexUri = meta.tex_uri;
      } else if (!currentZh?.tex_uri) {
        currentTexUri = '';
      }
      updateOpenTexButton();
      const filesChanged = !currentMeta || JSON.stringify(currentMeta.files || []) !== JSON.stringify(meta.files || []);
      const changed = forceRebuild || !currentMeta || currentMeta.file !== meta.file || currentMeta.mtime !== meta.mtime;
      if (changed) {
        liveDot.classList.add('updating');
        currentMeta = meta;
        indexMetaLinks(meta);
        syncFileDropdown(meta);
        if (!(diffPdfState && diffPdfState.active && isAuto)) {
          const preAnchor = preserveScroll ? captureViewerScrollAnchor() : null;
          if (diffPdfState && diffPdfState.active) {
            diffPdfState = null;
            if (diffPdfBanner) diffPdfBanner.classList.remove('open');
            if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
            if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
            if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
          }
          pageCountEl.textContent = meta.page_count;
          pageInput.max = meta.page_count;
          updatedAt.textContent = meta.mtime_str;
          buildPages(meta, preserveScroll, epoch, preAnchor);
        }
        if (isAuto) showToast(`已自动刷新 ${meta.file} (${meta.mtime_str})`);
        if (!isAuto) {
          loadGitStatus(true);
          loadComments(true);
          loadVenueRefs(true);
          if (isTexPaneVisible()) loadProjectFiles(false);
        }
        setTimeout(() => liveDot.classList.remove('updating'), 400);
      } else {
        if (currentMeta && meta.tex_mtime) currentMeta.tex_mtime = meta.tex_mtime;
        if (filesChanged && currentMeta) {
          currentMeta.files = meta.files;
          syncFileDropdown(meta);
        }
      }
      if (
        isAuto
        && meta.tex_mtime
        && prevTexMtime
        && meta.tex_mtime !== prevTexMtime
        && currentTex
        && !texDirty
        && !texSaving
        && !texCompiling
        && !(typeof collabState !== 'undefined' && collabState.connected)
      ) {
        loadTex(false, true);
      }
    }

    function applyLoadedZh(zh, isAuto = false) {
      if (!zh) return;
      if (zh.tex_path) currentTexPath = zh.tex_path;
      if (zh.tex_uri) {
        currentTexUri = zh.tex_uri;
      }
      updateOpenTexButton();
      const changed = !currentZh
        || currentZh.mtime !== zh.mtime
        || currentZh.pdf_mtime !== zh.pdf_mtime
        || currentZh.locks_mtime !== zh.locks_mtime
        || currentZh.available !== zh.available
        || currentZh.file !== zh.file
        || currentZh.error !== zh.error
        || currentZh.note !== zh.note;
      if (changed) {
        const textUpdated = currentZh && currentZh.mtime !== zh.mtime;
        currentZh = zh;
        indexZhData(zh);
        const typingInCard = Boolean(
          inlineCardEdit
          && document.activeElement
          && document.activeElement.closest
          && document.activeElement.closest('.inline-tex-editor')
        );
        if (!(isAuto && typingInCard)) {
          renderZhPane(true);
        }
        rebuildTexJumpDropdown();
        scheduleRenderTexGutter(60);
        renderPdfOverlays();
        if (!isAuto) loadAuthorEdits('get', true);
        if (isAuto && textUpdated && zh.available) showToast(`已同步更新中文对照 (${zh.mtime_str})`);
      }
    }

    async function loadMeta(preserveScroll = false, isAuto = false, forceRebuild = false) {
      if (isAuto && (metaInFlight || document.hidden)) return;
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      const epoch = fileSwitchEpoch;
      const reqFile = currentFile;
      if (!isAuto && metaAbortCtrl) metaAbortCtrl.abort();
      const ctrl = new AbortController();
      metaAbortCtrl = ctrl;
      metaInFlight = true;
      try {
        let meta;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          meta = await MCP_BRIDGE.callTool(
            'app_get_meta',
            {
              pdf_path: currentPdfPath || undefined,
              paper_dir: currentPaperDir || undefined,
              file: reqFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            { priority: isAuto ? 1 : 9, signal: ctrl.signal },
          );
        } else {
          const url = `/api/meta${reqFile ? '?file=' + encodeURIComponent(reqFile) : ''}`;
          const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
          if (!res.ok) return;
          meta = await res.json();
        }
        if (epoch !== fileSwitchEpoch || !meta) return;
        if (reqFile && meta.file !== reqFile && currentFile === reqFile) {
          currentFile = meta.file;
        }
        applyLoadedMeta(meta, preserveScroll, isAuto, epoch, forceRebuild);
      } catch (e) {
        if (e?.name !== 'AbortError') console.error(e);
      } finally {
        if (metaAbortCtrl === ctrl) metaInFlight = false;
      }
    }

    async function loadZh(isAuto = false) {
      if (isAuto && (zhInFlight || document.hidden)) return;
      if (IS_MCP_APP && !currentPdfPath && !currentFile) return;
      const epoch = fileSwitchEpoch;
      const reqFile = currentFile;
      if (!isAuto && zhAbortCtrl) zhAbortCtrl.abort();
      const ctrl = new AbortController();
      zhAbortCtrl = ctrl;
      zhInFlight = true;
      try {
        let zh;
        if (IS_MCP_APP) {
          if (!MCP_BRIDGE) return;
          zh = await MCP_BRIDGE.callTool(
            'app_get_zh',
            {
              pdf_path: currentPdfPath || undefined,
              file: reqFile || undefined,
              zh_path: currentZhPath || undefined,
            },
            { priority: isAuto ? 1 : 9, signal: ctrl.signal },
          );
          if (zh && zh.encoding === 'json+gzip' && typeof zh.zh_gz_b64 === 'string' && zh.zh_gz_b64) {
            zh = JSON.parse(await decodeGzipBase64ToText(zh.zh_gz_b64));
          }
        } else {
          const url = `/api/zh${reqFile ? '?file=' + encodeURIComponent(reqFile) : ''}`;
          const res = await fetch(url, { cache: 'no-store', signal: ctrl.signal });
          if (!res.ok) return;
          zh = await res.json();
        }
        if (epoch !== fileSwitchEpoch || !zh) return;
        applyLoadedZh(zh, isAuto);
      } catch (e) {
        if (e?.name !== 'AbortError') console.error(e);
      } finally {
        if (zhAbortCtrl === ctrl) zhInFlight = false;
      }
    }

    function jumpToPage(n) {
      const maxPages = (diffPdfState && diffPdfState.active && Array.isArray(diffPdfState.pages) && diffPdfState.pages.length)
        ? diffPdfState.pages.length
        : (currentMeta ? currentMeta.page_count : 0);
      if (!maxPages) return;
      const target = Math.max(1, Math.min(maxPages, Number(n) || 1));
      suppressAutoFollowBriefly(750);
      viewerScrollLockSeq += 1;
      currentPage = target;
      ensureMcpPageLoaded(target, 8);
      const el = viewer.querySelector(`.page-card[data-page="${target}"]`);
      if (el) {
        scrollChildIntoContainer(viewer, el, 'start', 'smooth');
        pageInput.value = target;
      }
      highlightZhCards(true, true);
    }

    function updateCurrentPageOnScroll() {
      const cards = viewer.querySelectorAll('.page-card');
      if (!cards.length) return;
      if (!isViewerLayoutVisible()) return;
      const vRect = viewer.getBoundingClientRect();
      const vTop = vRect.top;
      const vBot = vRect.bottom;
      let best = Number(cards[0].dataset.page) || 1;
      if (viewer.scrollHeight > viewer.clientHeight + 8 && viewer.scrollTop + viewer.clientHeight >= viewer.scrollHeight - 4) {
        best = Number(cards[cards.length - 1].dataset.page) || best;
      } else {
        let bestVisible = -1;
        for (const c of cards) {
          const cr = c.getBoundingClientRect();
          const vis = Math.max(0, Math.min(vBot, cr.bottom) - Math.max(vTop, cr.top));
          if (vis > bestVisible) {
            bestVisible = vis;
            best = Number(c.dataset.page) || best;
          }
        }
      }
      if (document.activeElement !== pageInput) {
        pageInput.value = best;
      }
      if (best !== currentPage) {
        currentPage = best;
        ensureMcpPageLoaded(best, 5);
        if (!suppressNextAutoFollow) {
          highlightZhCards(true);
        }
      }
      if (!pendingViewportRestore) {
        captureViewerScrollAnchor();
      }
    }

    async function runSearch() {
      const q = searchInput.value.trim();
      if (!q) {
        searchDrawer.classList.remove('open');
        searchDrawer.textContent = '';
        return;
      }
      let data = { matches: [] };
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) return;
        const qLow = q.toLowerCase();
        try {
          if (currentMeta && mcpLoadedTextPages.size < currentMeta.page_count) {
            const fullTl = await MCP_BRIDGE.callTool(
              'app_get_text_layer',
              { pdf_path: currentPdfPath || undefined, file: currentFile || undefined },
              8,
            );
            if (fullTl && Array.isArray(fullTl.pages)) {
              fullTl.pages.forEach((pg, idx) => mcpLoadedTextPages.set(idx, pg));
            }
          }
        } catch (_) {}
        const matches = [];
        const totalPages = currentMeta ? currentMeta.page_count : mcpLoadedTextPages.size;
        for (let idx = 0; idx < totalPages; idx++) {
          const pg = mcpLoadedTextPages.get(idx);
          if (!pg || !Array.isArray(pg.runs)) continue;
          const fullTxt = pg.runs.map(r => r[4] || '').join(' ');
          const low = fullTxt.toLowerCase();
          const pos = low.indexOf(qLow);
          if (pos !== -1) {
            let count = 0;
            let curPos = pos;
            while (curPos !== -1) {
              count += 1;
              curPos = low.indexOf(qLow, curPos + qLow.length);
            }
            const start = Math.max(0, pos - 40);
            const end = Math.min(fullTxt.length, pos + q.length + 60);
            matches.push({ page: idx + 1, count, snippet: fullTxt.slice(start, end).replace(/\s+/g, ' ').trim() });
          }
        }
        data = { matches };
      } else {
        const res = await fetch(`/api/search?file=${encodeURIComponent(currentFile)}&q=${encodeURIComponent(q)}`);
        if (!res.ok) return;
        data = await res.json();
      }
      searchDrawer.classList.add('open');
      searchDrawer.textContent = '';
      if (!data.matches || !data.matches.length) {
        const empty = document.createElement('div');
        empty.className = 'muted';
        empty.style.padding = '8px';
        empty.textContent = `未找到 "${q}"`;
        searchDrawer.appendChild(empty);
        return;
      }
      const hdr = document.createElement('div');
      hdr.className = 'muted';
      hdr.style.marginBottom = '6px';
      hdr.textContent = `共 ${data.matches.length} 页匹配`;
      searchDrawer.appendChild(hdr);
      data.matches.forEach(m => {
        const div = document.createElement('div');
        div.className = 'search-item';
        const pgEl = document.createElement('div');
        pgEl.className = 'pg';
        pgEl.textContent = `第 ${m.page} 页 (${m.count} 处)`;
        const snipEl = document.createElement('div');
        snipEl.className = 'snip';
        snipEl.textContent = m.snippet;
        div.appendChild(pgEl);
        div.appendChild(snipEl);
        div.onclick = () => jumpToPage(m.page);
        searchDrawer.appendChild(div);
      });
      jumpToPage(data.matches[0].page);
    }

    let isDragging = false;
    let dragSplitterKind = null;
    splitter.addEventListener('mousedown', (e) => {
      e.preventDefault();
      isDragging = true;
      dragSplitterKind = 'main';
      splitter.classList.add('dragging');
      document.body.style.userSelect = 'none';
    });
    if (splitterTex) {
      splitterTex.addEventListener('mousedown', (e) => {
        e.preventDefault();
        isDragging = true;
        dragSplitterKind = 'tex';
        splitterTex.classList.add('dragging');
        document.body.style.userSelect = 'none';
      });
    }
    function computeTriColWidths(kind, clientX, rectLeft, rectRight, containerWidth, currentWidths) {
      const w = Math.max(1, containerWidth - 10); // subtract 2 x 5px splitters
      const minPct = Math.min(28, Math.max(18, (160 / w) * 100));
      const curTex = Number(currentWidths && currentWidths[0]) || 34;
      const curPdf = Number(currentWidths && currentWidths[2]) || 38;
      if (kind === 'tex') {
        // Visual order: #viewer (PDF) | #splitter (main) | #zhPane (中文对照) | #splitterTex (tex) | #texPaneHost (LaTeX 源码)
        const fixedPdf = Math.max(minPct, Math.min(curPdf, 100 - 2 * minPct));
        const maxTex = Math.max(minPct, 100 - fixedPdf - minPct);
        const texPct = Math.max(minPct, Math.min(maxTex, ((rectRight - clientX) / w) * 100));
        const zhPct = Math.max(minPct, 100 - fixedPdf - texPct);
        return [texPct, zhPct, fixedPdf];
      }
      // kind === 'main': dragging #splitter between left #viewer (PDF) and middle #zhPane
      const fixedTex = Math.max(minPct, Math.min(curTex, 100 - 2 * minPct));
      const maxPdf = Math.max(minPct, 100 - fixedTex - minPct);
      const pdfPct = Math.max(minPct, Math.min(maxPdf, ((clientX - rectLeft) / w) * 100));
      const zhPct = Math.max(minPct, 100 - fixedTex - pdfPct);
      return [fixedTex, zhPct, pdfPct];
    }
    window.addEventListener('mousemove', (e) => {
      if (!isDragging) return;
      const rect = splitContainer.getBoundingClientRect();
      if (rightPaneMode === 'both' && zhVisible) {
        triWidths = computeTriColWidths(dragSplitterKind, e.clientX, rect.left, rect.right, rect.width, triWidths);
        if (texPaneHost) texPaneHost.style.flex = `0 0 ${triWidths[0].toFixed(1)}%`;
        zhPane.style.flex = `0 0 ${triWidths[1].toFixed(1)}%`;
        viewer.style.flex = `1 1 ${triWidths[2].toFixed(1)}%`;
        if (texPaneHost && texTreeVisible && texPaneHost.clientWidth > 0 && texPaneHost.clientWidth < 340) {
          texTreeVisible = false;
          if (texFileTree) texFileTree.classList.add('collapsed');
          if (texTreeToggleBtn) texTreeToggleBtn.classList.remove('active');
        }
      } else if (splitDir === 'row') {
        const rightPx = Math.max(250, Math.min(rect.width - 260, rect.right - e.clientX));
        const pct = (rightPx / rect.width) * 100;
        zhPane.style.flex = `0 0 ${pct.toFixed(1)}%`;
        viewer.style.flex = `1 1 ${(100 - pct).toFixed(1)}%`;
      } else {
        const bottomPx = Math.max(170, Math.min(rect.height - 200, rect.bottom - e.clientY));
        const pct = (bottomPx / rect.height) * 100;
        zhPane.style.flex = `0 0 ${pct.toFixed(1)}%`;
        viewer.style.flex = `1 1 ${(100 - pct).toFixed(1)}%`;
      }
      if (zoomMode === 'fit') applyZoom({ preserveScroll: true, skipIfHidden: true });
      if (isTexPaneVisible()) {
        if (texWrap) scheduleRenderTexGutter(80);
        scheduleRenderTexHighlight(60);
      }
    });
    window.addEventListener('mouseup', () => {
      if (!isDragging) return;
      isDragging = false;
      dragSplitterKind = null;
      splitter.classList.remove('dragging');
      if (splitterTex) splitterTex.classList.remove('dragging');
      document.body.style.userSelect = '';
      if (rightPaneMode === 'both') {
        safeStorageSet('paper_tri_widths', JSON.stringify(triWidths.map(v => Number(v.toFixed(1)))));
      }
    });

    fileSelect.addEventListener('change', () => {
      const nextFile = fileSelect.value;
      if (IS_MCP_APP) {
        if (MCP_BRIDGE) {
          selectPaperViaMcp({ paper_dir: currentPaperDir || undefined, file: nextFile });
        }
        return;
      }
      fileSwitchEpoch += 1;
      if (metaAbortCtrl) metaAbortCtrl.abort();
      if (zhAbortCtrl) zhAbortCtrl.abort();
      if (textAbortCtrl) textAbortCtrl.abort();
      currentFile = nextFile;
      currentMeta = null;
      currentZh = null;
      currentTex = null;
      projectFilesData = null;
      projectSymbols = { citations: [], labels: [], macros: [], figures: [] };
      currentTexErrorLines = new Set();
      lastCompileDiag = { diagnostics: [], logTail: '', tab: 'all', open: false };
      closeAssetPreview();
      closeTexAutocomplete();
      texDirty = false;
      texConflictPending = false;
      activeTexItemId = null;
      activeTexRange = null;
      currentPage = 1;
      selectedZhId = null;
      activeSent = null;
      hoverSent = null;
      hoveredPdfLink = null;
      hoveredItemId = null;
      hoveredPage = null;
      jumpHistory = [];
      updateBackJumpBtn();
      hoverPill.style.display = 'none';
      if (typeof resetAuthorEditsForPaperSwitch === 'function') resetAuthorEditsForPaperSwitch();
      loadMeta(false, false).then(() => {
        if (typeof syncCollabForCurrentPaper === 'function') syncCollabForCurrentPaper();
      });
      loadZh(false);
      if (isTexPaneVisible()) {
        loadTex(false, false);
        loadProjectFiles(false);
      }
    });
    if (openPaperPickerBtn) {
      openPaperPickerBtn.onclick = () => showEmptyGuide();
    }
    if (projectSearchInput) {
      projectSearchInput.addEventListener('input', () => renderProjectPickerLists());
    }
    if (autoSwitchWorkspaceChk) {
      autoSwitchWorkspaceChk.checked = Boolean(projectPickerState.autoSwitchByWorkspace);
      autoSwitchWorkspaceChk.addEventListener('change', () => {
        projectPickerState.autoSwitchByWorkspace = Boolean(autoSwitchWorkspaceChk.checked);
        safeStorageSet('paper_auto_ws_switch', projectPickerState.autoSwitchByWorkspace ? '1' : '0');
        showToast(projectPickerState.autoSwitchByWorkspace ? '📁 已开启随工作区自动切换论文' : '已关闭随工作区自动切换论文');
      });
    }
    if (projectShowAllPdfsChk) {
      projectShowAllPdfsChk.addEventListener('change', () => {
        projectPickerState.includeAllPdfs = Boolean(projectShowAllPdfsChk.checked);
        loadProjectCatalog({ silent: false });
      });
    }
    if (projectRefreshBtn) {
      projectRefreshBtn.onclick = () => loadProjectCatalog({ silent: false });
    }
    if (projectAddRootBtn && projectAddRootInput) {
      const doAddRoot = async () => {
        const raw = projectAddRootInput.value.trim();
        if (!raw) return;
        const res = await loadProjectCatalog({ addRoot: raw, silent: false });
        if (res && res.ok) {
          projectAddRootInput.value = '';
          showToast(`✅ 已添加项目根目录：${raw}`);
        }
      };
      projectAddRootBtn.onclick = doAddRoot;
      projectAddRootInput.addEventListener('keydown', (ev) => {
        if (ev.key === 'Enter') { ev.preventDefault(); doAddRoot(); }
      });
    }
    if (IS_MCP_APP && MCP_BRIDGE && typeof MCP_BRIDGE.onWorkspaceChange === 'function') {
      MCP_BRIDGE.onWorkspaceChange((uris, isInitial) => {
        handleWorkspaceUrisChanged(uris, Boolean(isInitial));
      });
    } else if (typeof window !== 'undefined' && window.sidecar && typeof window.sidecar.onWorkspaceChange === 'function') {
      let firstWs = true;
      window.sidecar.onWorkspaceChange((uris) => {
        handleWorkspaceUrisChanged(uris, firstWs);
        firstWs = false;
      });
    }
    if (IS_MCP_APP) {
      ensureWorkspaceUrisSeeded(350);
    }
    if (guideCloseBtn) {
      guideCloseBtn.onclick = () => hideEmptyGuide();
    }
    if (guideOpenBtn) {
      guideOpenBtn.onclick = () => {
        const raw = (guidePdfInput?.value || '').trim();
        const zhRaw = (guideZhInput?.value || '').trim();
        if (!raw) {
          showToast('请输入本地 PDF 路径或论文目录');
          return;
        }
        const args = {};
        if (/\.pdf$/i.test(raw)) {
          args.pdf_path = raw;
        } else {
          args.paper_dir = raw;
        }
        if (zhRaw) args.zh_path = zhRaw;
        if (typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl) {
          if (typeof leaveRemoteCollabForLocalSwitch === 'function') {
            leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: true });
          } else {
            if (typeof uninstallRemoteRoomRpcProxy === 'function') uninstallRemoteRoomRpcProxy();
            if (typeof disconnectCollabRoom === 'function') disconnectCollabRoom(true, { reloadIfDraft: false });
            if (typeof clearCollabSessionMeta === 'function') clearCollabSessionMeta({ isHost: false });
          }
        }
        selectPaperViaMcp(args);
      };
    }
    if (guidePdfInput) {
      guidePdfInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter' && guideOpenBtn) guideOpenBtn.click();
      });
    }
    if (openTexBtn) {
      openTexBtn.onclick = async () => {
        closeToolbarMorePopover();
        if (!IS_MCP_APP || !MCP_BRIDGE || !currentTexUri) return;
        const res = await MCP_BRIDGE.openFileInAuxPane(currentTexUri);
        if (res && res.ok) {
          showToast('已在侧栏打开 .tex 源码');
        } else if (res && res.unsupported) {
          auxPaneUnsupported = true;
          updateOpenTexButton();
        } else {
          showToast('当前视图无法在侧栏打开源码');
        }
      };
    }
    if (selEditTexBtn) {
      selEditTexBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        jumpToTexSelection(lastSelectionPayload);
      };
    }
    if (selCommentBtn) {
      selCommentBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        const p = lastSelectionPayload;
        hideSelectionActionBar();
        const it = p.item || null;
        const fInfo = (it && currentTex && currentTex.item_files) ? currentTex.item_files[it.id] : null;
        openCommentForTarget({
          item_id: it ? it.id : '',
          tex_rel: fInfo ? fInfo.rel : '',
          line_start: fInfo && fInfo.span ? fInfo.span[0] : null,
          line_end: fInfo && fInfo.span ? fInfo.span[1] : null,
          quote: (p.snippet || '').slice(0, 240),
        });
      };
    }
    if (selAttachBtn) {
      selAttachBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        attachContextToAgent(lastSelectionPayload.item, lastSelectionPayload.snippet);
      };
    }
    if (selReviewBtn) {
      selReviewBtn.onclick = (e) => {
        e.stopPropagation();
        if (!lastSelectionPayload) return;
        sendReviewToAgent(lastSelectionPayload.item, lastSelectionPayload.snippet, { instant: e.shiftKey });
      };
    }
    if (batchPickSecBtn) batchPickSecBtn.onclick = () => pickCurrentSection();
    if (batchPickPageBtn) batchPickPageBtn.onclick = () => pickCurrentPage();
    if (batchChatBtn) {
      batchChatBtn.onclick = () => {
        const picked = getOrderedPickedItems();
        if (!picked.length) return;
        attachContextToAgent(null, '', { items: picked });
      };
    }
    if (batchReviewBtn) {
      batchReviewBtn.onclick = (e) => {
        const picked = getOrderedPickedItems();
        if (!picked.length) return;
        sendReviewToAgent(null, '', { items: picked, instant: e.shiftKey });
      };
    }
    if (batchClearBtn) batchClearBtn.onclick = () => clearPickedItems(false);
    if (reviewCloseBtn) reviewCloseBtn.onclick = closeReviewComposer;
    if (reviewCancelBtn) reviewCancelBtn.onclick = closeReviewComposer;
    if (reviewCopyBtn) reviewCopyBtn.onclick = () => copyReviewComposerPrompt();
    if (reviewSendBtn) reviewSendBtn.onclick = () => submitReviewComposer();
    if (reviewModalBackdrop) {
      reviewModalBackdrop.addEventListener('mousedown', (e) => {
        if (e.target === reviewModalBackdrop) closeReviewComposer();
      });
    }
    document.addEventListener('mousedown', (e) => {
      if (selActionBar && selActionBar.classList.contains('open') && !selActionBar.contains(e.target)) {
        hideSelectionActionBar();
      }
    });
    document.getElementById('prevBtn').onclick = () => jumpToPage(Number(pageInput.value) - 1);
    document.getElementById('nextBtn').onclick = () => jumpToPage(Number(pageInput.value) + 1);
    if (backJumpBtn) backJumpBtn.onclick = goBackJump;
    pageInput.addEventListener('change', () => jumpToPage(pageInput.value));
    document.getElementById('zoomInBtn').onclick = () => {
      const base = zoomMode === 'fit' ? (computePageWidth() / 760) : zoomScale;
      setZoomAround(base + 0.2);
    };
    document.getElementById('zoomOutBtn').onclick = () => {
      const base = zoomMode === 'fit' ? (computePageWidth() / 760) : zoomScale;
      setZoomAround(base - 0.2);
    };
    fitBtn.onclick = () => {
      viewerScrollLockSeq += 1;
      pendingViewportRestore = null;
      zoomMode = 'fit';
      applyZoom({ preserveScroll: true });
      viewer.scrollLeft = 0;
      scheduleSaveUiState();
    };

    viewer.addEventListener('wheel', (e) => {
      if (!e.ctrlKey && !e.metaKey) return;
      e.preventDefault();
      const base = zoomMode === 'fit' ? (computePageWidth() / 760) : zoomScale;
      const factor = e.deltaY < 0 ? 1.12 : (1 / 1.12);
      setZoomAround(base * factor, e.clientX, e.clientY);
    }, { passive: false });

    let panMode = false;
    let spaceHeld = false;
    const panModeBtn = document.getElementById('panModeBtn');
    function updatePanCursorMode() {
      const active = panMode || spaceHeld;
      viewer.classList.toggle('force-pan', active);
      if (panModeBtn) panModeBtn.classList.toggle('active', panMode);
    }
    function isTextInputTarget(el) {
      if (!el) return false;
      const tag = el.tagName;
      return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || !!el.isContentEditable;
    }
    function isInteractiveTarget(el) {
      if (!el) return false;
      const tag = el.tagName;
      return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || tag === 'BUTTON' || tag === 'A' || !!el.isContentEditable;
    }
    function closeUpdPopoverIfOpen() {
      const up = document.getElementById('updPopover');
      if (up && up.classList.contains('open')) {
        if (typeof clearUpdaterConfirmState === 'function') clearUpdaterConfirmState();
        up.classList.remove('open');
        return true;
      }
      return false;
    }
    function dismissOpenPopoverOnEscape(activeEl) {
      if (isTextInputTarget(activeEl)) return false;
      const cp = document.getElementById('collabPopover');
      if (selActionBar && selActionBar.classList.contains('open')) {
        hideSelectionActionBar();
        return true;
      }
      if (lockPopover && lockPopover.classList.contains('open')) {
        lockPopover.classList.remove('open');
        return true;
      }
      if (cp && cp.classList.contains('open')) {
        cp.classList.remove('open');
        return true;
      }
      if (gitPopover && gitPopover.classList.contains('open')) {
        gitPopover.classList.remove('open');
        return true;
      }
      if (closeUpdPopoverIfOpen()) {
        return true;
      }
      if (toolbarMorePopover && toolbarMorePopover.classList.contains('open')) {
        closeToolbarMorePopover();
        return true;
      }
      return false;
    }
    function stepZhCard(delta) {
      if (!lastFilteredIds.length) return;
      let idx = selectedZhId ? lastFilteredIds.indexOf(selectedZhId) : -1;
      if (idx === -1) {
        idx = delta > 0 ? 0 : lastFilteredIds.length - 1;
      } else {
        idx = Math.max(0, Math.min(lastFilteredIds.length - 1, idx + delta));
      }
      const nextId = lastFilteredIds[idx];
      const it = itemById[nextId];
      if (!it) return;
      jumpToZhItem(nextId, true);
      jumpToPdfItem(nextId, it.page || currentPage);
      flashPdfBlock(nextId);
      if (isTexPaneVisible()) {
        jumpToTexItem(nextId, false);
      }
    }
    function resolveActiveComposerContext() {
      if (isTexPaneVisible() && texTextarea && (document.activeElement === texTextarea || rightPaneMode === 'tex')) {
        syncCursorToTexSpan();
        const cid = activeTexItemId || selectedZhId;
        const it = cid ? itemById[cid] : null;
        const selText = texTextarea.value.slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0).trim();
        return { item: it || null, snippet: selText };
      }
      if (lastSelectionPayload && selActionBar && selActionBar.classList.contains('open')) {
        return { item: lastSelectionPayload.item || null, snippet: lastSelectionPayload.snippet || '' };
      }
      const fallbackId = selectedZhId
        || (currentZh && Array.isArray(currentZh.items) && (currentZh.items.find(it => itemMatchesPage(it, currentPage))?.id || currentZh.items[0]?.id))
        || null;
      return { item: fallbackId ? itemById[fallbackId] : null, snippet: '' };
    }
    if (panModeBtn) {
      panModeBtn.onclick = () => {
        panMode = !panMode;
        updatePanCursorMode();
        showToast(panMode ? '已切换为抓手平移模式' : '已切换为英文划词复制模式');
      };
    }
    if (venueRefsBtn) {
      venueRefsBtn.onclick = () => {
        closeToolbarMorePopover();
        openVenueRefsModal();
      };
    }
    if (reviewVenuePill) {
      reviewVenuePill.onclick = () => {
        closeReviewComposer();
        openVenueRefsModal();
      };
    }
    if (vrCloseBtn) vrCloseBtn.onclick = () => closeVenueRefsModal();
    if (venueRefsModal) {
      venueRefsModal.addEventListener('click', (e) => {
        if (e.target === venueRefsModal) closeVenueRefsModal();
      });
    }
    if (vrSaveBtn) vrSaveBtn.onclick = () => saveVenueRefsFromModal(false);
    if (vrSearchBtn) vrSearchBtn.onclick = () => searchVenueRefsFromModal();
    if (vrAgentCurateBtn) vrAgentCurateBtn.onclick = () => askAgentCurateVenueRefs();
    if (vrRefreshBtn) {
      vrRefreshBtn.onclick = async () => {
        setVrStatus('正在刷新本地参考库...');
        await loadVenueRefs(false);
        renderVenueRefsModal(true);
        setVrStatus('✅ 本地参考库已刷新');
      };
    }
    if (vrSelectTopBtn) {
      vrSelectTopBtn.onclick = () => {
        const quota = Number(vrMinPapersInput ? vrMinPapersInput.value : 12) || 12;
        vrSearchSelectedIds.clear();
        let cnt = 0;
        for (const r of vrSearchResults) {
          if (!r.already_downloaded && cnt < quota) {
            vrSearchSelectedIds.add(r.id);
            cnt += 1;
          }
        }
        renderVrSearchResults();
        showToast(`已勾选前 ${cnt} 篇顶配候选`);
      };
    }
    if (vrDownloadSelectedBtn) vrDownloadSelectedBtn.onclick = () => downloadSelectedSearchRefs();
    if (vrImportLocalBtn) vrImportLocalBtn.onclick = () => importUnregisteredLocalPdfs();
    if (vrKeywordsInput) {
      vrKeywordsInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          searchVenueRefsFromModal();
        }
      });
    }

    window.addEventListener('keydown', (e) => {
      if (isVenueRefsModalOpen()) {
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          closeVenueRefsModal();
          return;
        }
        return;
      }
      if (isReviewComposerOpen()) {
        if (e.key === 'Escape') {
          e.preventDefault();
          e.stopPropagation();
          closeReviewComposer();
          return;
        }
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          e.stopPropagation();
          submitReviewComposer();
          return;
        }
        return;
      }

      const keyLower = (typeof e.key === 'string') ? e.key.toLowerCase() : '';
      if (e.altKey && !e.ctrlKey && !e.metaKey) {
        if (e.key === 'ArrowLeft') {
          e.preventDefault();
          goBackJump();
          return;
        }
        if (keyLower === 'c') {
          e.preventDefault();
          const ctx = resolveActiveComposerContext();
          attachContextToAgent(ctx.item, ctx.snippet);
          return;
        }
        if (keyLower === 'r') {
          e.preventDefault();
          const ctx = resolveActiveComposerContext();
          sendReviewToAgent(ctx.item, ctx.snippet);
          return;
        }
        if (keyLower === 'e') {
          e.preventDefault();
          const targetId = activeTexItemId || selectedZhId;
          if (rightPaneMode === 'both') {
            if (texTextarea) texTextarea.focus();
            if (targetId) jumpToTexItem(targetId, true);
          } else {
            setRightPaneMode(rightPaneMode === 'tex' ? 'zh' : 'tex', targetId, rightPaneMode !== 'tex');
          }
          return;
        }
        if (keyLower === '3') {
          e.preventDefault();
          const targetId = activeTexItemId || selectedZhId;
          if (zhVisible && rightPaneMode === 'both') {
            setRightPaneMode(lastTwoColMode || 'zh', targetId, false);
          } else {
            setRightPaneMode('both', targetId, false);
          }
          return;
        }
        if (keyLower === 'v') {
          e.preventDefault();
          if (isVenueRefsModalOpen()) closeVenueRefsModal();
          else openVenueRefsModal();
          return;
        }
        if (keyLower === 'l') {
          e.preventDefault();
          const picked = getOrderedPickedItems();
          if (picked.length > 0) {
            const ids = picked.map(it => it.id);
            const allLocked = ids.every(id => lockedSet.has(id));
            postLockAction(allLocked ? 'unlock' : 'lock', ids);
          } else {
            const cid = activeTexItemId || selectedZhId;
            if (cid && itemById[cid]) {
              postLockAction('toggle', [cid]);
            } else {
              showToast('请先选中一个段落再按 Alt+L 锁定/解锁');
            }
          }
          return;
        }
      }

      if (e.key === 'Escape' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        if (dismissOpenPopoverOnEscape(document.activeElement)) {
          e.preventDefault();
          return;
        }
      }

      if (isInteractiveTarget(document.activeElement)) {
        return;
      }

      if (e.code === 'Space' && !e.ctrlKey && !e.metaKey && !e.altKey) {
        e.preventDefault();
        if (!spaceHeld) {
          spaceHeld = true;
          updatePanCursorMode();
        }
        return;
      }

      if (!e.ctrlKey && !e.metaKey && !e.altKey) {
        if (keyLower === 'j') {
          e.preventDefault();
          stepZhCard(1);
          return;
        }
        if (keyLower === 'k') {
          e.preventDefault();
          stepZhCard(-1);
          return;
        }
        if (keyLower === 'x') {
          e.preventDefault();
          const cid = selectedZhId || (lastFilteredIds.length ? lastFilteredIds[0] : null);
          if (cid && itemById[cid]) {
            togglePickItem(cid, e.shiftKey);
          }
          return;
        }
        if (e.key === '[') {
          e.preventDefault();
          jumpToPage(Number(pageInput.value) - 1);
          return;
        }
        if (e.key === ']') {
          e.preventDefault();
          jumpToPage(Number(pageInput.value) + 1);
          return;
        }
        if (e.key === '/' && zhFilterInput) {
          e.preventDefault();
          if (!isZhPaneVisible()) setRightPaneMode('zh');
          zhFilterInput.focus();
          zhFilterInput.select();
          return;
        }
        if (e.key === 'Escape') {
          if (pickedIds.size > 0) {
            clearPickedItems(false);
          }
        }
      }
    }, true);
    window.addEventListener('keyup', (e) => {
      if (e.code === 'Space') {
        spaceHeld = false;
        updatePanCursorMode();
      }
    });
    window.addEventListener('blur', () => {
      spaceHeld = false;
      isMouseDownInZh = false;
      isDragging = false;
      dragSplitterKind = null;
      panState = null;
      viewer.classList.remove('panning');
      splitter.classList.remove('dragging');
      if (splitterTex) splitterTex.classList.remove('dragging');
      document.body.style.userSelect = '';
      updatePanCursorMode();
    });

    viewer.addEventListener('mousedown', (e) => {
      const isMiddle = e.button === 1;
      if (e.button !== 0 && !isMiddle) return;
      // Let native browser text selection work when dragging on PDF text (unless in panMode / Space / middle click)
      if (!isMiddle && !panMode && !spaceHeld && e.target && e.target.classList && e.target.classList.contains('pdf-tl-span')) {
        return;
      }
      if (isMiddle) e.preventDefault();
      panState = {
        startX: e.clientX,
        startY: e.clientY,
        scrollLeft: viewer.scrollLeft,
        scrollTop: viewer.scrollTop,
        moved: false,
      };
    });
    window.addEventListener('mousemove', (e) => {
      if (!panState) return;
      const dx = e.clientX - panState.startX;
      const dy = e.clientY - panState.startY;
      if (!panState.moved && Math.hypot(dx, dy) > 4) {
        panState.moved = true;
        viewer.classList.add('panning');
        hoverPill.style.display = 'none';
      }
      if (panState.moved) {
        e.preventDefault();
        viewer.scrollLeft = panState.scrollLeft - dx;
        viewer.scrollTop = panState.scrollTop - dy;
      }
    });
    window.addEventListener('mouseup', () => {
      if (panState) {
        if (panState.moved) {
          suppressNextPdfClick = true;
          setTimeout(() => { suppressNextPdfClick = false; }, 120);
        }
        viewer.classList.remove('panning');
        panState = null;
        return;
      }
      // If user drag-selected English text on the PDF, keep selection intact for Ctrl+C AND sync matching Chinese sentence!
      const sel = window.getSelection();
      if (sel && !sel.isCollapsed && sel.rangeCount > 0 && sel.toString().trim().length > 0) {
        const selText = sel.toString().trim();
        const range = sel.getRangeAt(0);
        if (zhList && zhList.contains(range.commonAncestorContainer)) {
          const ancEl = range.commonAncestorContainer.nodeType === 1
            ? range.commonAncestorContainer
            : range.commonAncestorContainer.parentElement;
          if (ancEl && ancEl.closest && ancEl.closest('.inline-tex-editor')) {
            return;
          }
          if (document.activeElement && document.activeElement.closest && document.activeElement.closest('.inline-tex-editor')) {
            return;
          }
          const cardEl = ancEl ? ancEl.closest?.('.zh-card') : null;
          const matchedItem = cardEl ? itemById[cardEl.dataset.id] : (selectedZhId ? itemById[selectedZhId] : null);
          showSelectionActionBar(range, { item: matchedItem || null, snippet: selText });
          return;
        }
        if (viewer.contains(range.commonAncestorContainer)) {
          suppressNextPdfClick = true;
          setTimeout(() => { suppressNextPdfClick = false; }, 180);
          const hitSpans = [];
          viewer.querySelectorAll('.pdf-tl-span').forEach(sp => {
            try {
              if (range.intersectsNode(sp)) {
                hitSpans.push(sp);
              }
            } catch (_) {}
          });
          let matchedItemObj = null;
          if (hitSpans.length) {
            const zhSet = new Set();
            const enSet = new Set();
            let targetItem = null;
            hitSpans.forEach(sp => {
              const spCard = sp.closest('.page-card');
              const pg = spCard ? Number(spCard.dataset.page) : currentPage;
              const x0 = Number(sp.dataset.x0);
              const x1 = Number(sp.dataset.x1);
              let nx = Number(sp.dataset.nx);
              const ny = Number(sp.dataset.ny);
              const txtLen = (sp.textContent || '').length;
              if (Number.isFinite(x0) && Number.isFinite(x1) && x1 > x0 && txtLen > 0) {
                let sOff = 0;
                let eOff = txtLen;
                const tn = sp.firstChild;
                if (tn && range.startContainer === tn) sOff = Math.max(0, Math.min(txtLen, range.startOffset));
                if (tn && range.endContainer === tn) eOff = Math.max(sOff, Math.min(txtLen, range.endOffset));
                nx = x0 + (((sOff + eOff) / 2) / txtLen) * (x1 - x0);
              }
              const sh = hitTestSentence(pg, nx, ny);
              if (sh) {
                if (!targetItem) targetItem = sh.itemId;
                if (sh.itemId === targetItem) {
                  enSet.add(sh.enIdx);
                  (sh.zhIndices || []).forEach(z => zhSet.add(z));
                }
              }
            });
            if (targetItem && enSet.size > 0) {
              selectedZhId = targetItem;
              activeSent = {
                itemId: targetItem,
                zhIndices: Array.from(zhSet).sort((a, b) => a - b),
                enIndices: Array.from(enSet).sort((a, b) => a - b),
              };
              const targetObj = itemById[targetItem];
              matchedItemObj = targetObj || null;
              if (!zhVisible) {
                zhVisible = true;
                applyLayoutState();
              }
              let needRerender = false;
              if (zhFilterInput.value.trim()) {
                zhFilterInput.value = '';
                needRerender = true;
              }
              if (targetObj && zhFilterMode === 'todo' && !targetObj.is_todo) {
                zhFilterMode = 'all';
                safeStorageSet('paper_zh_filter', 'all');
                scheduleSaveUiState();
                needRerender = true;
              } else if (targetObj && zhFilterMode === 'locked' && !lockedSet.has(targetObj.id)) {
                zhFilterMode = 'all';
                safeStorageSet('paper_zh_filter', 'all');
                scheduleSaveUiState();
                needRerender = true;
              } else if (targetObj && zhFilterMode === 'page' && !itemMatchesPage(targetObj, currentPage)) {
                zhFilterMode = 'all';
                safeStorageSet('paper_zh_filter', 'all');
                scheduleSaveUiState();
                needRerender = true;
              }
              if (needRerender) {
                renderZhPane(false);
              } else {
                highlightZhCards(false);
              }
              renderPdfActiveOverlays();
              updateZhSentenceClasses();
              if (activeSent.zhIndices.length > 0 && isZhPaneVisible()) {
                const targetSpan = zhList.querySelector(
                  `.zh-card[data-id="${CSS.escape(targetItem)}"] .zh-sent[data-sidx="${activeSent.zhIndices[0]}"]`
                );
                if (targetSpan) scrollChildIntoContainer(zhList, targetSpan, 'center', 'smooth');
              }
              if (isTexPaneVisible()) {
                jumpToTexItem(targetItem, false);
              }
            }
          }
          showSelectionActionBar(range, { item: matchedItemObj, snippet: selText });
        }
      }
    });

    zhToggleBtn.onclick = () => {
      if (!zhVisible) {
        setRightPaneMode('zh');
      } else if (rightPaneMode !== 'zh') {
        setRightPaneMode('zh');
      } else {
        zhVisible = false;
        applyLayoutState();
      }
    };
    if (texToggleBtn) {
      texToggleBtn.onclick = () => {
        if (!zhVisible || rightPaneMode !== 'tex') {
          setRightPaneMode('tex', selectedZhId || null, true);
        } else {
          zhVisible = false;
          applyLayoutState();
        }
      };
    }
    if (triColBtn) {
      triColBtn.onclick = () => {
        if (!zhVisible || rightPaneMode !== 'both') {
          setRightPaneMode('both', selectedZhId || activeTexItemId || null, false);
        } else {
          setRightPaneMode(lastTwoColMode || 'zh', activeTexItemId || selectedZhId || null, false);
        }
      };
    }
    if (exitTriColBtn) {
      exitTriColBtn.onclick = () => {
        setRightPaneMode(lastTwoColMode || 'zh', activeTexItemId || selectedZhId || null, false);
      };
    }
    if (paneTabZhBtn) {
      paneTabZhBtn.onclick = () => setRightPaneMode('zh', activeTexItemId || selectedZhId || null, false);
    }
    if (paneTabTexBtn) {
      paneTabTexBtn.onclick = () => setRightPaneMode('tex', selectedZhId || activeTexItemId || null, true);
    }
    if (paneTabBothBtn) {
      paneTabBothBtn.onclick = () => setRightPaneMode('both', selectedZhId || activeTexItemId || null, false);
    }
    if (paneTabCommentsBtn) {
      paneTabCommentsBtn.onclick = () => setRightPaneMode('comments');
    }
    if (paneTabHistoryBtn) {
      paneTabHistoryBtn.onclick = () => setRightPaneMode('history');
    }
    if (exitDiffPdfBtn) {
      exitDiffPdfBtn.onclick = () => exitDiffPdfMode();
    }
    if (commentsFilterOpenBtn) {
      commentsFilterOpenBtn.onclick = () => { commentsFilterMode = 'open'; renderCommentsList(); };
    }
    if (commentsFilterAllBtn) {
      commentsFilterAllBtn.onclick = () => { commentsFilterMode = 'all'; renderCommentsList(); };
    }
    if (commentsRefreshBtn) {
      commentsRefreshBtn.onclick = () => loadComments(false);
    }
    if (commentsExportMdBtn) {
      commentsExportMdBtn.onclick = async () => {
        try {
          const res = await callCommentsApi({ action: 'export_markdown', include_resolved: commentsFilterMode === 'all' });
          if (res && res.markdown && await copyTextToClipboard(res.markdown)) {
            showToast('已复制批注 Markdown 清单到剪贴板');
          } else {
            showToast('导出完成（当前环境不支持剪贴板）');
          }
        } catch (e) {
          showToast('导出批注失败: ' + (e?.message || e));
        }
      };
    }
    if (commentAuthorInput) {
      commentAuthorInput.addEventListener('change', () => {
        const v = commentAuthorInput.value.trim() || 'Author';
        commentAuthorInput.value = v;
        safeStorageSet('paper_comment_author', v);
      });
    }
    if (commentClearTargetBtn) {
      commentClearTargetBtn.onclick = () => {
        commentDraftTarget = null;
        commentDraftExplicitGeneral = true;
        updateCommentComposerTarget();
      };
    }
    if (commentBindActiveBtn) {
      commentBindActiveBtn.onclick = () => {
        commentDraftExplicitGeneral = false;
        syncCommentDraftTargetFromActive(true);
      };
    }
    const submitNewComment = async () => {
      if (!commentNewText) return;
      const txt = commentNewText.value.trim();
      if (!txt) { showToast('请输入批注内容'); return; }
      const author = (commentAuthorInput?.value || 'Author').trim() || 'Author';
      safeStorageSet('paper_comment_author', author);
      if (!commentDraftTarget && !commentDraftExplicitGeneral) {
        commentDraftTarget = buildCommentTargetFromActiveContext();
      }
      const t = commentDraftTarget || {};
      try {
        const res = await callCommentsApi({
          action: 'create_thread',
          item_id: t.item_id || '',
          tex_rel: t.tex_rel || '',
          line_start: t.line_start || null,
          line_end: t.line_end || null,
          quote: t.quote || '',
          author,
          text: txt,
        });
        if (res && res.ok) {
          commentsData = res;
          commentNewText.value = '';
          commentDraftExplicitGeneral = false;
          commentDraftTarget = buildCommentTargetFromActiveContext();
          updateCommentComposerTarget();
          renderCommentsList();
          renderZhPane(true);
          if (typeof broadcastCollabEvent === 'function') broadcastCollabEvent('comments_updated');
          showToast(t.item_id ? `✅ 批注已绑定至 ${t.item_id}` : '✅ 全稿批注已保存');
        }
      } catch (e) {
        showToast('发表批注失败: ' + (e?.message || e));
      }
    };
    if (commentCreateBtn) commentCreateBtn.onclick = submitNewComment;
    if (commentNewText) {
      commentNewText.addEventListener('keydown', (e) => {
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') { e.preventDefault(); submitNewComment(); }
      });
    }
    if (histRefreshBtn) histRefreshBtn.onclick = () => loadHistoryTimeline(false);
    if (histCompareBtn) histCompareBtn.onclick = () => runHistoryCompare();
    if (histDiffPdfBtn) histDiffPdfBtn.onclick = () => runBuildDiffPdf(false);
    if (histMultiAuthorDiffBtn) histMultiAuthorDiffBtn.onclick = () => runBuildDiffPdf(true);
    if (texTreeToggleBtn) {
      texTreeToggleBtn.onclick = () => {
        texTreeVisible = !texTreeVisible;
        applyLayoutState(true);
        requestAnimationFrame(() => {
          renderTexGutter();
          renderTexHighlight();
        });
      };
    }
    if (texSyntaxBtn) {
      texSyntaxBtn.onclick = () => {
        texSyntaxOn = !texSyntaxOn;
        applyLayoutState(true);
        renderTexHighlight();
        showToast(texSyntaxOn ? '已开启 LaTeX 语法高亮' : '已切换为纯文本模式');
      };
    }
    if (texEngineSelect) {
      texEngineSelect.onchange = () => {
        texEngine = texEngineSelect.value || 'auto';
        applyLayoutState(true);
        showToast(`已将编译引擎设为：${texEngine === 'auto' ? 'Auto（自动识别）' : texEngine}`);
      };
    }
    if (texWrapBtn) {
      texWrapBtn.onclick = () => {
        texWrap = !texWrap;
        applyLayoutState(true);
        renderTexGutter();
        renderTexHighlight();
        showToast(texWrap ? '已开启 LaTeX 自动换行' : '已切换为不换行模式');
      };
    }
    if (texFindBtn) {
      texFindBtn.onclick = () => {
        if (texFindBar && texFindBar.classList.contains('open')) closeTexFindBar();
        else openTexFindBar(false);
      };
    }
    if (texFindInput) {
      texFindInput.addEventListener('input', () => recomputeTexFindMatches(true));
      texFindInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          if (texFindMatches.length) jumpTexFindMatch(texFindCurIdx + (e.shiftKey ? -1 : 1), false);
          else recomputeTexFindMatches(true);
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeTexFindBar();
        }
      });
    }
    if (texReplaceInput) {
      texReplaceInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          replaceTexCurrent();
        } else if (e.key === 'Escape') {
          e.preventDefault();
          closeTexFindBar();
        }
      });
    }
    if (texFindPrevBtn) texFindPrevBtn.onclick = () => jumpTexFindMatch(texFindCurIdx - 1, false);
    if (texFindNextBtn) texFindNextBtn.onclick = () => jumpTexFindMatch(texFindCurIdx + 1, false);
    if (texFindCaseBtn) {
      texFindCaseBtn.onclick = () => {
        texFindCaseSensitive = !texFindCaseSensitive;
        texFindCaseBtn.classList.toggle('active', texFindCaseSensitive);
        recomputeTexFindMatches(true);
      };
    }
    if (texReplaceOneBtn) texReplaceOneBtn.onclick = () => replaceTexCurrent();
    if (texReplaceAllBtn) texReplaceAllBtn.onclick = () => replaceTexAll();
    if (texFindCloseBtn) texFindCloseBtn.onclick = () => closeTexFindBar();

    if (texNewFileBtn) texNewFileBtn.onclick = () => openTreePrompt('create', 'sections/new_section.tex', '');
    if (texTreeRefreshBtn) texTreeRefreshBtn.onclick = () => loadProjectFiles(true);
    if (texTreePromptOk) texTreePromptOk.onclick = () => submitTreePrompt();
    if (texTreePromptCancel) texTreePromptCancel.onclick = () => closeTreePrompt();
    if (texTreePromptInput) {
      texTreePromptInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); submitTreePrompt(); }
        else if (e.key === 'Escape') { e.preventDefault(); closeTreePrompt(); }
      });
    }
    if (texUploadAssetBtn && texUploadInput) {
      texUploadAssetBtn.onclick = () => {
        texUploadInput.value = '';
        texUploadInput.click();
      };
      texUploadInput.onchange = () => {
        const f = texUploadInput.files && texUploadInput.files[0];
        if (f) uploadProjectAssetFile(f);
      };
    }
    if (texFileTree) {
      texFileTree.addEventListener('dragover', (e) => {
        e.preventDefault();
        texFileTree.classList.add('drop-hover');
      });
      texFileTree.addEventListener('dragleave', () => texFileTree.classList.remove('drop-hover'));
      texFileTree.addEventListener('drop', (e) => {
        e.preventDefault();
        texFileTree.classList.remove('drop-hover');
        const files = e.dataTransfer && e.dataTransfer.files;
        if (files && files.length) {
          Array.from(files).slice(0, 5).forEach(f => uploadProjectAssetFile(f));
        }
      });
    }
    if (texAssetCloseBtn) texAssetCloseBtn.onclick = () => closeAssetPreview();
    if (texAssetCopyBtn) {
      texAssetCopyBtn.onclick = () => {
        if (!currentAssetSnippet) return;
        copyTextToClipboard(currentAssetSnippet).then(ok => showToast(ok ? '已复制 \\includegraphics 代码' : currentAssetSnippet));
      };
    }
    if (texAssetInsertBtn) {
      texAssetInsertBtn.onclick = () => {
        if (!currentAssetSnippet || !texTextarea || !currentTex || !currentTex.available) return;
        if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
          showToast('当前为只读权限，无法插入代码');
          return;
        }
        const start = texTextarea.selectionStart || 0;
        const end = texTextarea.selectionEnd || 0;
        texTextarea.focus({ preventScroll: true });
        texTextarea.setRangeText(currentAssetSnippet, start, end, 'end');
        texDirty = true;
        texConflictPending = false;
        updateTexStatusHeader();
        scheduleRenderTexGutter(100);
        scheduleRenderTexHighlight(20);
        if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
        showToast('已在光标处插入图片代码');
      };
    }
    if (texDiagToggleBtn) {
      texDiagToggleBtn.onclick = () => {
        const nextOpen = !lastCompileDiag.open;
        renderTexDiagnostics([], [], lastCompileDiag.diagnostics, lastCompileDiag.logTail, nextOpen);
      };
    }
    if (texGutter) {
      texGutter.addEventListener('dblclick', (e) => {
        const row = e.target && e.target.closest ? e.target.closest('.tex-gutter-ln') : null;
        if (!row) return;
        const ln = Number(row.dataset.line);
        if (Number.isInteger(ln) && ln >= 1) {
          runSynctexForward(ln);
        }
      });
    }
    if (texFileSelect) {
      texFileSelect.onchange = async () => {
        const nextRel = texFileSelect.value;
        const curRel = currentTex ? (currentTex.tex_rel || currentTex.tex || '') : '';
        if (!nextRel || nextRel === curRel) return;
        if (texDirty) {
          texFileSelect.value = curRel;
          showToast(`当前 ${curRel} 有未保存修改，请先按 Ctrl+S 保存或点「重读」放弃后再切换文件`);
          return;
        }
        await loadTex(false, false, nextRel);
        showToast(`已切换至 ${nextRel}`);
      };
    }
    if (texJumpSelect) {
      texJumpSelect.onchange = () => {
        const val = texJumpSelect.value;
        if (!val) return;
        jumpToTexItem(val, true);
        const it = itemById[val];
        if (it) jumpToPdfItem(val, it.page || currentPage);
      };
    }
    if (texAttachBtn) {
      texAttachBtn.onclick = () => {
        syncCursorToTexSpan();
        const cid = activeTexItemId || selectedZhId;
        const it = cid ? itemById[cid] : null;
        const selText = texTextarea ? texTextarea.value.slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0).trim() : '';
        attachContextToAgent(it || null, selText);
      };
    }
    if (texReviewBtn) {
      texReviewBtn.onclick = (e) => {
        syncCursorToTexSpan();
        const cid = activeTexItemId || selectedZhId;
        const it = cid ? itemById[cid] : null;
        const selText = texTextarea ? texTextarea.value.slice(texTextarea.selectionStart || 0, texTextarea.selectionEnd || 0).trim() : '';
        sendReviewToAgent(it || null, selText, { instant: e.shiftKey });
      };
    }
    if (texJumpPdfBtn) {
      texJumpPdfBtn.onclick = () => runSynctexForward();
    }
    if (texReloadDiskBtn) {
      texReloadDiskBtn.onclick = () => loadTex(true, false);
    }
    if (texSaveBtn) {
      texSaveBtn.onclick = () => saveTexContent(false);
    }
    if (texCompileBtn) {
      texCompileBtn.onclick = () => saveAndCompileTex();
    }
    if (texSearchInput) {
      texSearchInput.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') {
          e.preventDefault();
          runTexSearch(e.shiftKey);
        } else if (e.key === 'Escape') {
          texSearchInput.value = '';
          if (texTextarea) texTextarea.focus();
        }
      });
    }
    if (texTextarea) {
      texTextarea.addEventListener('scroll', () => {
        if (texGutter) texGutter.scrollTop = texTextarea.scrollTop;
        syncTexHighlightScroll();
        if (texAcState) closeTexAutocomplete();
      }, { passive: true });
      texTextarea.addEventListener('input', () => {
        texDirty = true;
        texConflictPending = false;
        updateTexStatusHeader();
        scheduleRenderTexGutter(120);
        scheduleRenderTexHighlight(25);
        syncCursorToTexSpan();
        updateTexAutocomplete(false);
        if (texFindBar && texFindBar.classList.contains('open')) recomputeTexFindMatches(false);
        if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
      });
      texTextarea.addEventListener('click', () => {
        closeTexAutocomplete();
        syncCursorToTexSpan();
        if (typeof collabScheduleCursorBroadcast === 'function') collabScheduleCursorBroadcast();
      });
      texTextarea.addEventListener('blur', () => {
        setTimeout(() => closeTexAutocomplete(), 160);
      });
      texTextarea.addEventListener('keyup', (e) => {
        if (e.key.startsWith('Arrow') || e.key === 'Home' || e.key === 'End' || e.key === 'PageUp' || e.key === 'PageDown' || e.key === 'Enter') {
          syncCursorToTexSpan();
          if (typeof collabScheduleCursorBroadcast === 'function') collabScheduleCursorBroadcast();
          if (e.key === 'ArrowLeft' || e.key === 'ArrowRight' || e.key === 'Home' || e.key === 'End') {
            closeTexAutocomplete();
          }
        }
      });
      texTextarea.addEventListener('keydown', (e) => {
        if (texAcState && texAcState.items.length) {
          if (e.key === 'ArrowDown') {
            e.preventDefault();
            texAcState.activeIdx = (texAcState.activeIdx + 1) % texAcState.items.length;
            renderTexAcPopup();
            return;
          }
          if (e.key === 'ArrowUp') {
            e.preventDefault();
            texAcState.activeIdx = (texAcState.activeIdx - 1 + texAcState.items.length) % texAcState.items.length;
            renderTexAcPopup();
            return;
          }
          if (e.key === 'Enter' || e.key === 'Tab') {
            e.preventDefault();
            acceptTexAutocomplete();
            return;
          }
          if (e.key === 'Escape') {
            e.preventDefault();
            closeTexAutocomplete();
            return;
          }
        }
        if (e.ctrlKey && e.code === 'Space') {
          e.preventDefault();
          updateTexAutocomplete(true);
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 's' || e.key === 'S')) {
          e.preventDefault();
          saveTexContent(false);
          return;
        }
        if ((e.ctrlKey || e.metaKey) && e.key === 'Enter') {
          e.preventDefault();
          saveAndCompileTex();
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 'j' || e.key === 'J')) {
          e.preventDefault();
          runSynctexForward();
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 'f' || e.key === 'F')) {
          e.preventDefault();
          openTexFindBar(false);
          return;
        }
        if ((e.ctrlKey || e.metaKey) && (e.key === 'h' || e.key === 'H')) {
          e.preventDefault();
          openTexFindBar(true);
          return;
        }
        if (e.key === 'Tab' && !e.ctrlKey && !e.metaKey && !e.altKey) {
          e.preventDefault();
          if (texTextarea.readOnly || (typeof collabState !== 'undefined' && collabState && collabState.connected && typeof collabCanEdit === 'function' && !collabCanEdit())) {
            return;
          }
          const start = texTextarea.selectionStart || 0;
          const end = texTextarea.selectionEnd || 0;
          texTextarea.setRangeText('  ', start, end, 'end');
          texDirty = true;
          texConflictPending = false;
          updateTexStatusHeader();
          scheduleRenderTexGutter(120);
          scheduleRenderTexHighlight(20);
          if (typeof collabOnLocalTexInput === 'function') collabOnLocalTexInput();
        }
      });
    }
    function positionPopoverBelow(btn, pop) {
      if (!btn || !pop) return;
      const rect = btn.getBoundingClientRect();
      const vw = window.innerWidth || document.documentElement.clientWidth || 800;
      const vh = window.innerHeight || document.documentElement.clientHeight || 600;
      const popW = Math.min(pop.offsetWidth || 356, vw - 16);
      let left = rect.left;
      if (left + popW > vw - 8) left = rect.right - popW;
      left = Math.max(8, Math.min(vw - popW - 8, left));
      const availBelow = Math.max(0, vh - rect.bottom - 14);
      const availAbove = Math.max(0, rect.top - 14);
      let top = rect.bottom + 6;
      let maxH = availBelow;
      if (availBelow < 240 && availAbove > availBelow) {
        maxH = availAbove;
        const estH = Math.min(pop.scrollHeight || 280, Math.max(140, availAbove));
        top = Math.max(8, rect.top - estH - 6);
      } else {
        top = Math.max(8, Math.min(vh - 90, rect.bottom + 6));
      }
      pop.style.left = `${Math.round(left)}px`;
      pop.style.top = `${Math.round(top)}px`;
      pop.style.maxHeight = `${Math.max(140, Math.floor(maxH))}px`;
      pop.style.overflowY = 'auto';
      pop.style.right = 'auto';
    }
    if (toolbarMoreBtn && toolbarMorePopover) {
      toolbarMoreBtn.onclick = (e) => {
        e.stopPropagation();
        if (gitPopover) gitPopover.classList.remove('open');
        if (lockPopover) lockPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        closeUpdPopoverIfOpen();
        const opening = !toolbarMorePopover.classList.contains('open');
        toolbarMorePopover.classList.toggle('open', opening);
        toolbarMoreBtn.classList.toggle('active', opening);
        if (opening) {
          positionPopoverBelow(toolbarMoreBtn, toolbarMorePopover);
        }
      };
      toolbarMorePopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => closeToolbarMorePopover());
    }
    if (gitMenuBtn && gitPopover) {
      gitMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (lockPopover) lockPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        closeUpdPopoverIfOpen();
        const opening = !gitPopover.classList.contains('open');
        gitPopover.classList.toggle('open', opening);
        if (opening) {
          positionPopoverBelow(gitMenuBtn, gitPopover);
          loadGitStatus(false);
        }
      };
      gitPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => gitPopover.classList.remove('open'));
    }
    if (gitRefreshBtn) gitRefreshBtn.onclick = () => loadGitStatus(false);
    if (gitPullBtn) gitPullBtn.onclick = () => runGitPull();
    if (gitDiffBtn) gitDiffBtn.onclick = () => runGitDiff();
    if (gitPushBtn) gitPushBtn.onclick = () => runGitPush();
    if (gitCommitMsg) {
      gitCommitMsg.addEventListener('keydown', (e) => {
        if (e.key === 'Enter') { e.preventDefault(); runGitPush(); }
      });
    }
    splitDirBtn.onclick = () => {
      splitDir = splitDir === 'row' ? 'col' : 'row';
      zhPane.style.flex = '0 0 42%';
      viewer.style.flex = '1 1 58%';
      applyLayoutState();
    };
    [filterAllBtn, filterPageBtn, filterLockedBtn, filterTodoBtn].forEach(btn => {
      if (!btn) return;
      btn.onclick = () => {
        zhFilterMode = btn.dataset.filter;
        safeStorageSet('paper_zh_filter', zhFilterMode);
        scheduleSaveUiState();
        renderZhPane(false);
      };
    });
    if (pdfLockMarkBtn) {
      pdfLockMarkBtn.classList.toggle('active', showPdfLockMarks);
      pdfLockMarkBtn.onclick = () => {
        showPdfLockMarks = !showPdfLockMarks;
        safeStorageSet('paper_pdf_lock_marks', showPdfLockMarks ? '1' : '0');
        scheduleSaveUiState();
        pdfLockMarkBtn.classList.toggle('active', showPdfLockMarks);
        renderPdfLockOverlays();
        showToast(showPdfLockMarks ? '已开启左侧 PDF 细锁边条' : '已隐藏左侧 PDF 锁标（保持纯净 PDF 排版视图）');
      };
    }
    if (authorColorBtn) {
      authorColorBtn.classList.toggle('active', authorEditsState.enabled);
      authorColorBtn.onclick = () => {
        const hasAuthors = (authorEditsState.authors || []).length > 0;
        if (authorEditsState.enabled && !hasAuthors && !authorEditsState.pinned) {
          authorEditsState.pinned = true;
          renderAuthorLegendBar();
          loadAuthorEdits('get', true);
          showToast('🎨 已展开多人改动着色栏：协同编辑自动分色，或点击「⎇ 按Git作者」查看 Git 作者分色');
          return;
        }
        authorEditsState.enabled = !authorEditsState.enabled;
        authorEditsState.pinned = authorEditsState.enabled;
        safeStorageSet('paper_author_colors', authorEditsState.enabled ? '1' : '0');
        refreshAuthorAttributionViews();
        if (authorEditsState.enabled && !hasAuthors) loadAuthorEdits('get', true);
        showToast(authorEditsState.enabled ? '🎨 已开启多人改动分色视图' : '已暂时隐藏多人改动分色（保持纯净排版视图）');
      };
    }
    if (authorModeCollabBtn) {
      authorModeCollabBtn.onclick = () => {
        authorEditsState.enabled = true;
        authorEditsState.pinned = true;
        loadAuthorEdits('get', false);
      };
    }
    if (authorModeGitBtn) {
      authorModeGitBtn.onclick = () => {
        authorEditsState.enabled = true;
        authorEditsState.pinned = true;
        loadAuthorEdits('git_blame', false);
      };
    }
    if (authorDiffPdfBtn) {
      authorDiffPdfBtn.onclick = () => runBuildDiffPdf(true);
    }
    if (authorClearBtn) {
      authorClearBtn.onclick = () => loadAuthorEdits('clear', false);
    }
    if (authorLegendHideBtn) {
      authorLegendHideBtn.onclick = () => {
        authorEditsState.enabled = false;
        authorEditsState.pinned = false;
        safeStorageSet('paper_author_colors', '0');
        refreshAuthorAttributionViews();
        showToast('已隐藏多人改动分色（可再次点工具栏「🎨 改动着色」开启）');
      };
    }
    if (lockMenuBtn && lockPopover) {
      lockMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (gitPopover) gitPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        closeUpdPopoverIfOpen();
        lockPopover.classList.toggle('open');
        if (lockPopover.classList.contains('open')) {
          renderLockControls();
          positionPopoverBelow(lockMenuBtn, lockPopover);
        }
      };
      lockPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => lockPopover.classList.remove('open'));
    }
    if (lockModeDenyBtn) {
      lockModeDenyBtn.onclick = () => postLockAction('set_mode', [], 'deny');
    }
    if (lockModeAskBtn) {
      lockModeAskBtn.onclick = () => postLockAction('set_mode', [], 'force_ask');
    }
    autoSyncBtn.onclick = () => {
      autoFollow = !autoFollow;
      safeStorageSet('paper_zh_follow', autoFollow ? '1' : '0');
      scheduleSaveUiState();
      autoSyncBtn.classList.toggle('active', autoFollow);
      showToast(autoFollow ? '已开启滚动跟随' : '已暂停滚动跟随');
    };
    zhFilterInput.addEventListener('input', () => renderZhPane(false));
    document.getElementById('reloadBtn').onclick = () => {
      closeToolbarMorePopover();
      fileSwitchEpoch += 1;
      if (metaAbortCtrl) metaAbortCtrl.abort();
      if (zhAbortCtrl) zhAbortCtrl.abort();
      if (textAbortCtrl) textAbortCtrl.abort();
      if (isViewerLayoutVisible()) {
        captureViewerScrollAnchor();
      }
      currentZh = null;
      loadMeta(true, false, true);
      loadZh(false);
      if (isTexPaneVisible() && !texDirty) {
        loadTex(false, false);
      }
      showToast('已刷新 PDF 与右侧面板');
    };
    document.getElementById('searchBtn').onclick = () => {
      runSearch();
      if (searchInput && searchInput.value.trim()) closeToolbarMorePopover();
    };
    searchInput.addEventListener('keydown', e => {
      if (e.key === 'Enter') {
        runSearch();
        if (searchInput.value.trim()) closeToolbarMorePopover();
      }
      if (e.key === 'Escape') {
        if (searchInput.value) {
          searchInput.value = '';
          runSearch();
        } else {
          closeToolbarMorePopover();
          searchInput.blur();
        }
      }
    });
    viewer.addEventListener('scroll', updateCurrentPageOnScroll, { passive: true });
    window.addEventListener('resize', () => {
      if (!flushPendingViewportRestore() && zoomMode === 'fit') {
        applyZoom({ preserveScroll: true, skipIfHidden: true });
      }
      if (isTexPaneVisible()) {
        scheduleRenderTexGutter(80);
        scheduleRenderTexHighlight(60);
      }
      if (gitPopover && gitPopover.classList.contains('open')) positionPopoverBelow(gitMenuBtn, gitPopover);
      if (lockPopover && lockPopover.classList.contains('open')) positionPopoverBelow(lockMenuBtn, lockPopover);
      if (toolbarMorePopover && toolbarMoreBtn && toolbarMorePopover.classList.contains('open')) positionPopoverBelow(toolbarMoreBtn, toolbarMorePopover);
      const cp = document.getElementById('collabPopover');
      const cb = document.getElementById('collabMenuBtn');
      if (cp && cb && cp.classList.contains('open')) positionPopoverBelow(cb, cp);
      const up = document.getElementById('updPopover');
      const ub = document.getElementById('updMenuBtn');
      if (up && ub && up.classList.contains('open')) positionPopoverBelow(ub, up);
    });
    if (typeof ResizeObserver !== 'undefined') {
      let _roTexLastW = 0;
      let _roTexLastH = 0;
      if (texTextarea) {
        const texRo = new ResizeObserver(() => {
          if (!isTexPaneVisible()) return;
          const cw = texTextarea.clientWidth || 0;
          const ch = texTextarea.clientHeight || 0;
          if (cw === _roTexLastW && ch === _roTexLastH) return;
          _roTexLastW = cw;
          _roTexLastH = ch;
          scheduleRenderTexGutter(50);
          scheduleRenderTexHighlight(40);
        });
        texRo.observe(texTextarea);
      }
      let _roViewerLastW = 0;
      if (viewer) {
        const viewerRo = new ResizeObserver(() => {
          const vw = viewer.clientWidth || 0;
          if (vw < 120) return; // Hidden/collapsed pane: never shrink pages to 240px or clobber scrollTop
          lastValidViewerWidth = vw;
          if (flushPendingViewportRestore()) {
            _roViewerLastW = vw;
            return;
          }
          const needsFitSync = zoomMode === 'fit' && cardsNeedZoomSync();
          if (vw === _roViewerLastW && !needsFitSync) return;
          _roViewerLastW = vw;
          if (zoomMode === 'fit') applyZoom({ preserveScroll: true, skipIfHidden: true });
        });
        viewerRo.observe(viewer);
      }
    }

    function scheduleNextPoll() {
      if (pollTimer) clearTimeout(pollTimer);
      const isRemote = Boolean(typeof collabState !== 'undefined' && collabState && collabState.remoteRpcUrl);
      const intervalMs = isRemote ? 12000 : (IS_MCP_APP ? 3000 : 1500);
      pollTimer = setTimeout(async () => {
        if (!document.hidden && (!IS_MCP_APP || currentPdfPath || currentFile)) {
          await Promise.all([loadMeta(true, true), loadZh(true)]);
        }
        scheduleNextPoll();
      }, intervalMs);
    }
    function forceTearDownStaleWs(staleWs, reason = 'stale socket') {
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (staleWs) {
        try {
          staleWs.onopen = null;
          staleWs.onmessage = null;
          staleWs.onerror = null;
          staleWs.onclose = null;
        } catch (_) {}
        try { staleWs.close(4000, reason); } catch (_) {}
        if (collabState.ws === staleWs) collabState.ws = null;
      }
      collabState.connected = false;
      collabState.inFlight = null;
      if (!collabState.manualDisconnect && typeof scheduleWsReconnect === 'function') {
        scheduleWsReconnect({ silent: true, immediate: true });
      }
    }

    function rescueCollabConnectionNow() {
      if (typeof collabState === 'undefined' || !collabState || collabState.manualDisconnect) return;
      if (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.busy) return;
      if (collabState.transport === 'relay') {
        if (collabState.connected && typeof collabState.relayWakePoll === 'function') {
          collabState.relayWakePoll();
        } else if (!collabState.connected && collabState.token && collabState.apiBase) {
          // Only intervene if waiting in backoff timer or previously paused; never clobber an in-flight handshake
          if (collabState.connecting && !collabState.reconnectTimer) return;
          if (collabState.reconnectTimer) {
            clearTimeout(collabState.reconnectTimer);
            collabState.reconnectTimer = null;
          }
          // Preserve offline visibility (never reset >=2 back to 0 so we don't flash a fake green badge while offline)
          const curAttempt = collabState.relayReconnectAttempt || 0;
          if (curAttempt >= 36) {
            collabState.relayReconnectAttempt = 33; // Grant 3 fresh attempts when resuming from paused
          } else if (curAttempt >= 2 || collabState.relayReconnectToastShown) {
            collabState.relayReconnectAttempt = Math.max(2, curAttempt);
          }
          collabState.relaySilentReconnect = false;
          collabState.connecting = true;
          collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
          connectCollabViaRelay(collabState.connectEpoch);
        }
        return;
      }
      if (collabState.transport === 'ws' && collabState.wsUrl && collabState.token) {
        if (collabState.connected && collabState.ws) {
          if (collabState.ws.readyState === WebSocket.OPEN) {
            const idleMs = Date.now() - (collabState.wsLastActivityAt || 0);
            if (collabState.wsLastActivityAt && idleMs > 90000) {
              forceTearDownStaleWs(collabState.ws, 'resume stale socket');
            } else {
              try { collabState.ws.send(JSON.stringify({ type: 'ping', ts: Date.now() })); } catch (_) {}
            }
          } else if (typeof scheduleWsReconnect === 'function') {
            scheduleWsReconnect({ silent: true, immediate: true });
          }
        } else if (!collabState.connected && typeof openCollabWebSocket === 'function') {
          if (collabState.connecting && !collabState.reconnectTimer) return;
          if (collabState.reconnectTimer) {
            clearTimeout(collabState.reconnectTimer);
            collabState.reconnectTimer = null;
          }
          const curAttempt = collabState.wsReconnectAttempt || 0;
          if (curAttempt >= 36) {
            collabState.wsReconnectAttempt = 33; // Grant 3 fresh attempts when resuming from paused
          } else if (curAttempt >= 2 || collabState.wsReconnectToastShown) {
            collabState.wsReconnectAttempt = Math.max(2, curAttempt);
          }
          collabState.wsSilentReconnect = false;
          collabState.connecting = true;
          collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
          openCollabWebSocket(collabState.connectEpoch, { isReconnect: true });
        }
      }
    }
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) {
        requestAnimationFrame(() => {
          syncViewportAfterLayoutChange();
        });
        if (!IS_MCP_APP || currentPdfPath || currentFile) {
          loadMeta(true, true);
          loadZh(true);
        }
        rescueCollabConnectionNow();
      } else if (
        typeof collabState !== 'undefined'
        && collabState
        && collabState.connected
        && collabState.transport === 'relay'
        && typeof collabState.relayWakePoll === 'function'
      ) {
        // Immediately notify server of hidden=true transition before entering 20s background keepalive
        collabState.relayWakePoll();
      }
    });
    window.addEventListener('online', () => {
      rescueCollabConnectionNow();
    });
    window.__CHENGMEN_SKIP_BG_SYNC__ = () => Boolean(
      (typeof texDirty !== 'undefined' && texDirty)
      || (typeof diffPdfState !== 'undefined' && diffPdfState && diffPdfState.active)
      || (typeof projectPickerState !== 'undefined' && projectPickerState && projectPickerState.autoSwitchByWorkspace === false)
    );

    applyLayoutState(false);
    if (IS_MCP_APP) {
      if (!MCP_BRIDGE) {
        showEmptyGuide('未检测到 MCP 桥接模块，请在 Antigravity 中通过 open_paper 打开。');
      } else {
        let receivedInitialToolInput = false;
        let receivedInitialToolResult = false;
        let lastInputArgs = null;
        let startupFallbackTimer = null;
        const cancelStartupFallback = () => {
          if (startupFallbackTimer) {
            clearTimeout(startupFallbackTimer);
            startupFallbackTimer = null;
          }
        };
        const runStartupStateFallback = async (overrideArgs = null) => {
          startupFallbackTimer = null;
          if (receivedInitialToolResult || currentMeta) return;
          try {
            const st = await MCP_BRIDGE.callTool('app_get_state', {}, 8);
            if (receivedInitialToolResult || currentMeta) return;
            if (st) {
              if (Array.isArray(st.recent_papers)) recentPapers = st.recent_papers;
              if (st.ui_state) hydrateUiState(st.ui_state);
            }
            const reqPdf = (overrideArgs && overrideArgs.pdf_path) || (st && st.last_pdf) || '';
            const reqDir = (overrideArgs && overrideArgs.paper_dir) || '';
            const reqZh = (overrideArgs && overrideArgs.zh_path) || (st && st.last_zh) || undefined;
            if (reqPdf || reqDir) {
              try {
                const payload = await MCP_BRIDGE.callTool(
                  'app_select_paper',
                  {
                    pdf_path: reqPdf || undefined,
                    paper_dir: reqDir || undefined,
                    file: (overrideArgs && overrideArgs.file) || undefined,
                    zh_path: reqZh,
                    jump_id: (overrideArgs && overrideArgs.jump_id) || undefined,
                    page: (overrideArgs && overrideArgs.page) || undefined,
                  },
                  8,
                );
                if (receivedInitialToolResult || currentMeta) return;
                if (payload && payload.has_paper !== false && !payload.error) {
                  await applyOpenPaperPayload(payload);
                } else {
                  showEmptyGuide();
                }
              } catch (_) {
                if (!receivedInitialToolResult && !currentMeta) showEmptyGuide();
              }
            } else {
              showEmptyGuide();
            }
          } catch (_) {
            if (!receivedInitialToolResult && !currentMeta) showEmptyGuide();
          }
        };
        applyCapabilityVisibility();
        MCP_BRIDGE.onToolInput((params) => {
          receivedInitialToolInput = true;
          cancelStartupFallback();
          const args = params?.arguments || {};
          lastInputArgs = args;
          if (args.pdf_path || args.paper_dir) {
            showToast('正在加载论文...');
          }
          // Safety fallback in case host omitted an oversized historical CallToolResult
          if (!receivedInitialToolResult) {
            startupFallbackTimer = setTimeout(() => runStartupStateFallback(lastInputArgs), 1200);
          }
        });
        MCP_BRIDGE.onToolResult((result) => {
          receivedInitialToolResult = true;
          cancelStartupFallback();
          const sc = result && result.structuredContent !== undefined ? result.structuredContent : result;
          applyOpenPaperPayload(sc);
        });
        MCP_BRIDGE.onHostContextChanged(() => {
          applyCapabilityVisibility();
        });
        MCP_BRIDGE.ready.then(() => {
          applyCapabilityVisibility();
          scheduleNextPoll();
          if (receivedInitialToolInput || receivedInitialToolResult || currentMeta) return;
          startupFallbackTimer = setTimeout(() => runStartupStateFallback(null), 350);
        }).catch((err) => {
          console.error('[chengmen] MCP bridge connect failed:', err);
          showEmptyGuide('未检测到 MCP 宿主连接，请在 Antigravity 中通过 open_paper 打开。');
        });
      }
    } else {
      Promise.all([loadMeta(false, false), loadZh(false)]).finally(scheduleNextPoll);
    }

    // =========================================================================
    // Phase 3: Multi-User Live OT, Presence & Async Personal Draft Controller
    // =========================================================================
    const collabMenuBtn = document.getElementById('collabMenuBtn');
    const collabPopover = document.getElementById('collabPopover');
    const collabStatusDot = document.getElementById('collabStatusDot');
    const collabStatusLabel = document.getElementById('collabStatusLabel');
    const collabRoleBadge = document.getElementById('collabRoleBadge');
    const collabRoomMeta = document.getElementById('collabRoomMeta');
    const collabOnlineSection = document.getElementById('collabOnlineSection');
    const collabModeLiveBtn = document.getElementById('collabModeLiveBtn');
    const collabModeDraftBtn = document.getElementById('collabModeDraftBtn');
    const collabDraftBox = document.getElementById('collabDraftBox');
    const collabDraftInfo = document.getElementById('collabDraftInfo');
    const collabDraftSaveBtn = document.getElementById('collabDraftSaveBtn');
    const collabDraftPreviewBtn = document.getElementById('collabDraftPreviewBtn');
    const collabDraftMergeBtn = document.getElementById('collabDraftMergeBtn');
    const collabDraftDiscardBtn = document.getElementById('collabDraftDiscardBtn');
    const collabMembersList = document.getElementById('collabMembersList');
    const collabInviteBox = document.getElementById('collabInviteBox');
    const collabInviteBtns = document.getElementById('collabInviteBtns');
    const collabNickInput = document.getElementById('collabNickInput');
    const collabDisconnectBtn = document.getElementById('collabDisconnectBtn');
    const collabConnectForm = document.getElementById('collabConnectForm');
    const collabJoinUrlInput = document.getElementById('collabJoinUrlInput');
    const collabJoinNickInput = document.getElementById('collabJoinNickInput');
    const collabJoinBtn = document.getElementById('collabJoinBtn');
    const texCollabStrip = document.getElementById('texCollabStrip');
    const texDraftBanner = document.getElementById('texDraftBanner');
    const texDraftBannerText = document.getElementById('texDraftBannerText');
    const texDraftQuickPreviewBtn = document.getElementById('texDraftQuickPreviewBtn');
    const texDraftQuickMergeBtn = document.getElementById('texDraftQuickMergeBtn');

    var collabState = {
      connected: false,
      connecting: false,
      ws: null,
      reconnectTimer: null,
      manualDisconnect: false,
      clientId: '',
      hostKey: '',
      roomId: '',
      roomTitle: '',
      role: 'viewer',
      token: '',
      wsUrl: '',
      apiBase: '',
      sandboxMode: 'local',
      user: safeStorageGet('chengmen_collab_nick', '') || 'Collaborator',
      color: '#6aa1ff',
      inviteLinks: {},
      members: [],
      mode: 'live', // 'live' | 'draft'
      file: '',
      rev: 0,
      syncedText: '',
      inFlight: null, // { seq, op, afterText }
      seq: 1,
      applyingRemote: false,
      cursorTimer: null,
      draftHasConflict: false,
      draftConflictRev: null,
      draftBehindBy: 0,
      relayReconnectAttempt: 0,
      relaySilentReconnect: false,
      relayReconnectToastShown: false,
      relayWakePoll: null,
      wsPingTimer: null,
      wsLastActivityAt: 0,
      wsReconnectAttempt: 0,
      wsSilentReconnect: false,
      wsReconnectToastShown: false,
      sessionHeartbeatTimer: null,
      connectEpoch: 0,
      roomSessionSeq: 0,
      joinedWsKey: '',
    };

    function getOrCreateCollabId(storageKind, key, prefix) {
      try {
        const store = storageKind === 'session' ? window.sessionStorage : null;
        const existing = store ? store.getItem(key) : safeStorageGet(key, '');
        if (existing && String(existing).trim()) return String(existing).trim().slice(0, 64);
      } catch (_) {}
      const fresh = `${prefix}_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
      try {
        if (storageKind === 'session') window.sessionStorage.setItem(key, fresh);
        else safeStorageSet(key, fresh);
      } catch (_) {}
      return fresh;
    }
    // Per-instance unique tab ID (never shared via sessionStorage across Sidecar/Sidebar
    // webviews or duplicated browser tabs, preventing mutual eviction reconnect loops).
    const COLLAB_TAB_ID = `tab_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 10)}`;
    const COLLAB_DEVICE_ID = getOrCreateCollabId('local', 'chengmen_collab_device_id', 'dev');

    function isGenericCollabNick(name) {
      const norm = String(name || '').trim().toLowerCase();
      return !norm || norm === 'collaborator' || norm === 'user' || /^user-[0-9a-f]{4}$/.test(norm);
    }

    function dedupeCollabMembers(rawMembers) {
      const members = Array.isArray(rawMembers) ? rawMembers : [];
      const myNormUser = String(collabState.user || '').trim().toLowerCase();
      const myHostKey = String(collabState.hostKey || '').trim();
      const myRole = String(collabState.role || '').trim().toLowerCase();
      const roleRank = (r) => ({ owner: 4, editor: 3, commenter: 2, viewer: 1 }[String(r || '').trim().toLowerCase()] || 0);

      // Identity-based clustering (Union-Find via alias map):
      // - Named users merge by username regardless of role/tabs.
      // - Generic nicknames on the host machine (role=owner OR hostKey=host-local) collapse into 1 local owner chip.
      // - Generic remote teammates merge whenever they share EITHER deviceId OR hostKey (handles WiFi/Tailscale/IPv6 switches and multi-role tabs without merging distinct LAN teammates).
      const groups = [];
      const aliasToGroup = new Map();
      let seqIdx = 0;

      const pickBetterCursor = (target, cand, candIsDirectMe, candSeq) => {
        const candAct = Number(cand._bestActivityAt !== undefined ? cand._bestActivityAt : cand.lastActivityAt) || 0;
        const curAct = Number(target._bestActivityAt) || 0;
        const candHasFile = Boolean(cand.file);
        const curHasFile = Boolean(target.file);
        const curIsDirectMe = Boolean(target._isDirectMe);

        // Always keep direct self's live metadata when it has a file (or target has none)
        if (candIsDirectMe && (candHasFile || !curHasFile)) {
          return true;
        }
        if (curIsDirectMe && curHasFile && !candIsDirectMe) {
          return false;
        }
        if (!curHasFile && candHasFile) return true;
        if (curHasFile && !candHasFile) return false;
        // Both have files (or neither): prefer the most recently active window!
        if (candAct !== curAct) return candAct > curAct;
        // Same timestamp (e.g. older server without lastActivityAt): prefer same-file or newer connection
        if (collabState.file && target.file !== collabState.file && cand.file === collabState.file) return true;
        if (collabState.file && target.file === collabState.file && cand.file !== collabState.file) return false;
        return candSeq >= (target._bestSeq || 0);
      };

      const mergeGroupInto = (dst, src) => {
        if (dst === src || src._merged) return dst;
        src._merged = true;
        dst.connections += src.connections;
        for (const f of src.files) {
          if (f && !dst.files.includes(f)) dst.files.push(f);
        }
        if (src.isMe) dst.isMe = true;
        if (roleRank(src.role) > roleRank(dst.role)) dst.role = src.role;
        const srcAct = Number(src._bestActivityAt !== undefined ? src._bestActivityAt : src.lastActivityAt) || 0;
        const srcSeq = src._bestSeq || 0;
        if (pickBetterCursor(dst, src, Boolean(src._isDirectMe), srcSeq)) {
          dst.clientId = src.clientId;
          dst.file = src.file || dst.file;
          dst.line = src.line || dst.line;
          dst.mode = src.mode || dst.mode;
          dst.color = src.color || dst.color;
          dst.lastActivityAt = srcAct;
          dst._bestActivityAt = srcAct;
          dst._bestSeq = srcSeq;
          dst._isDirectMe = Boolean(src._isDirectMe);
        }
        for (const [k, g] of aliasToGroup.entries()) {
          if (g === src) aliasToGroup.set(k, dst);
        }
        return dst;
      };

      for (const m of members) {
        if (!m || typeof m !== 'object') continue;
        seqIdx += 1;
        const userName = String(m.user || 'User').trim() || 'User';
        const normUser = userName.toLowerCase();
        const devId = String(m.deviceId || '').trim();
        const hostKey = String(m.hostKey || '').trim();
        const role = String(m.role || '').trim().toLowerCase();
        const generic = isGenericCollabNick(userName);

        const isDirectMe = Boolean(collabState.clientId && m.clientId === collabState.clientId);
        const isLocalHostEntry = Boolean(role === 'owner' || hostKey === 'host-local');
        const isSameOwnerMe = Boolean(
          generic && isLocalHostEntry && (myRole === 'owner' || myHostKey === 'host-local') && (!myNormUser || normUser === myNormUser)
        );
        const isSameHostMe = Boolean(
          hostKey && myHostKey && hostKey === myHostKey && (!myNormUser || normUser === myNormUser)
        );
        const isSameDeviceMe = Boolean(
          devId && devId === COLLAB_DEVICE_ID && (!myNormUser || normUser === myNormUser)
        );
        const isMe = isDirectMe || isSameOwnerMe || isSameHostMe || isSameDeviceMe;

        const keys = [];
        if (!generic) {
          keys.push(`u:${normUser}`);
        } else if (isLocalHostEntry || (isMe && myRole === 'owner')) {
          keys.push(`local-owner|u:${normUser}`);
        } else {
          if (hostKey) keys.push(`host:${hostKey}|u:${normUser}`);
          if (devId) keys.push(`dev:${devId}|u:${normUser}`);
          if (!keys.length) keys.push(`cid:${m.clientId || Math.random()}`);
        }

        let target = null;
        for (const k of keys) {
          const hit = aliasToGroup.get(k);
          if (hit && !hit._merged) {
            if (!target) target = hit;
            else if (target !== hit) target = mergeGroupInto(target, hit);
          }
        }

        if (!target) {
          target = {
            ...m,
            user: userName,
            role: role || m.role,
            isMe,
            connections: 1,
            files: m.file ? [m.file] : [],
            _bestActivityAt: Number(m.lastActivityAt) || 0,
            _bestSeq: seqIdx,
            _isDirectMe: isDirectMe,
            _merged: false,
          };
          groups.push(target);
        } else {
          target.connections += 1;
          if (m.file && !target.files.includes(m.file)) target.files.push(m.file);
          if (isMe) target.isMe = true;
          if (roleRank(role) > roleRank(target.role)) target.role = role || target.role;
          if (pickBetterCursor(target, m, isDirectMe, seqIdx)) {
            const mAct = Number(m.lastActivityAt) || 0;
            target.clientId = m.clientId;
            target.file = m.file || target.file;
            target.line = m.line || target.line;
            target.mode = m.mode || target.mode;
            target.color = m.color || target.color;
            target.lastActivityAt = mAct;
            target._bestActivityAt = mAct;
            target._bestSeq = seqIdx;
            target._isDirectMe = Boolean(isDirectMe);
          }
        }
        for (const k of keys) {
          aliasToGroup.set(k, target);
        }
      }

      const active = groups.filter((g) => !g._merged).map((g) => {
        const clean = { ...g };
        delete clean._bestActivityAt;
        delete clean._bestSeq;
        delete clean._isDirectMe;
        delete clean._merged;
        return clean;
      });
      // Put self first so UI order stays stable
      return active.sort((a, b) => (b.isMe ? 1 : 0) - (a.isMe ? 1 : 0));
    }

    const COLLAB_SESSION_STORAGE_KEY = 'paper_collab_session';
    const COLLAB_HOST_AUTO_RESTART_TTL_MS = 15 * 60 * 1000;
    let collabHostSessionsCache = {};
    let collabGuestSessionsCache = {};
    let collabGuestSessionsHydrated = false;
    let collabGuestSessionMutationSeq = 0;

    function normCollabPdfKey(p) {
      return String(p || '').trim().replace(/\\/g, '/').replace(/\/+$/, '').toLowerCase();
    }

    function currentCollabWsKey() {
      const uris = (projectPickerState && Array.isArray(projectPickerState.workspaceUris))
        ? projectPickerState.workspaceUris
        : [];
      return normalizeCollabWsKey(uris);
    }

    function isPersistentSidecarEnv() {
      return Boolean(typeof window !== 'undefined' && (window.__CHENGMEN_RPC_TOKEN__ || window.sidecar));
    }

    function saveCollabSessionMeta(meta) {
      if (!meta || typeof meta !== 'object' || !meta.token) return;
      const pdfP = String(meta.pdfPath || currentPdfPath || '');
      const wsKey = normalizeCollabWsKey(
        meta.wsKey
        || (typeof collabState !== 'undefined' && collabState && collabState.joinedWsKey)
        || currentCollabWsKey()
        || 'default'
      );
      const payload = {
        isHost: Boolean(meta.isHost),
        roomId: String(meta.roomId || ''),
        roomTitle: String(meta.roomTitle || meta.roomId || ''),
        token: String(meta.token || ''),
        wsUrl: String(meta.wsUrl || ''),
        apiBase: String(meta.apiBase || ''),
        rpcUrl: String(meta.rpcUrl || ''),
        port: Number(meta.port) || 8790,
        pdfPath: pdfP,
        wsKey,
        user: String(meta.user || collabState.user || 'Collaborator'),
        savedAt: Date.now(),
      };
      try {
        window.sessionStorage.setItem(COLLAB_SESSION_STORAGE_KEY, JSON.stringify(payload));
      } catch (_) {}
      if (!IS_MCP_APP) {
        safeStorageSet(COLLAB_SESSION_STORAGE_KEY, JSON.stringify(payload));
      }
      if (IS_MCP_APP && isPersistentSidecarEnv() && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        if (payload.isHost && pdfP) {
          const pk = normCollabPdfKey(pdfP);
          collabHostSessionsCache = { ...collabHostSessionsCache, [pk]: payload };
          MCP_BRIDGE.callTool('app_save_state', {
            ui_state: { collab_host_sessions: collabHostSessionsCache },
          }, 2).catch(() => {});
        } else if (!payload.isHost) {
          collabGuestSessionMutationSeq += 1;
          collabGuestSessionsCache = { ...collabGuestSessionsCache, [wsKey]: payload };
          MCP_BRIDGE.callTool('app_save_state', {
            ui_state: { collab_guest_sessions: collabGuestSessionsCache },
          }, 2).catch(() => {});
        }
      }
    }

    function loadCollabSessionMetaLocal() {
      try {
        const sraw = window.sessionStorage.getItem(COLLAB_SESSION_STORAGE_KEY);
        if (sraw) {
          const sobj = JSON.parse(sraw);
          if (sobj && typeof sobj === 'object' && sobj.token) return sobj;
        }
      } catch (_) {}
      if (!IS_MCP_APP) {
        try {
          const raw = safeStorageGet(COLLAB_SESSION_STORAGE_KEY, '');
          if (raw) {
            const obj = JSON.parse(raw);
            if (obj && typeof obj === 'object' && obj.token) return obj;
          }
        } catch (_) {}
      }
      return null;
    }

    async function loadCollabSessionMetaAsync(forPdfPath = '') {
      if (IS_MCP_APP && typeof ensureWorkspaceUrisSeeded === 'function') {
        await ensureWorkspaceUrisSeeded(350);
      }
      const localMeta = loadCollabSessionMetaLocal();
      const targetPdfKey = normCollabPdfKey(forPdfPath || currentPdfPath || '');
      const wsKey = currentCollabWsKey();
      let diskHost = null;
      let diskGuest = null;
      if (IS_MCP_APP && isPersistentSidecarEnv() && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        const loadMutSeq = collabGuestSessionMutationSeq;
        try {
          const st = await MCP_BRIDGE.callTool('app_get_state', {}, 4);
          const ui = (st && st.ui_state && typeof st.ui_state === 'object') ? st.ui_state : {};
          if (ui.collab_host_sessions && typeof ui.collab_host_sessions === 'object') {
            collabHostSessionsCache = { ...ui.collab_host_sessions };
            if (targetPdfKey && collabHostSessionsCache[targetPdfKey]) {
              diskHost = collabHostSessionsCache[targetPdfKey];
            }
          }
          if (loadMutSeq === collabGuestSessionMutationSeq) {
            if (ui.collab_guest_sessions && typeof ui.collab_guest_sessions === 'object') {
              collabGuestSessionsCache = { ...ui.collab_guest_sessions };
            }
            collabGuestSessionsHydrated = true;
          }
          if (collabGuestSessionsCache[wsKey]) {
            diskGuest = collabGuestSessionsCache[wsKey];
          } else {
            for (const [k, v] of Object.entries(collabGuestSessionsCache)) {
              if (v && v.token && normalizeCollabWsKey(k) === wsKey) {
                diskGuest = v;
                break;
              }
            }
          }
          // Backward compatibility: migrate legacy v0.8.2 single collab_session ONLY if its pdfPath matches this paper
          if (!diskHost && !diskGuest && ui.collab_session && typeof ui.collab_session === 'object' && ui.collab_session.token) {
            const leg = ui.collab_session;
            if (leg.isHost && targetPdfKey && normCollabPdfKey(leg.pdfPath) === targetPdfKey) {
              diskHost = leg;
            }
          }
        } catch (_) {}
      }
      // Prefer a matching guest session STRICTLY scoped to THIS window/workspace!
      const localGuestRawWs = (localMeta && !localMeta.isHost && typeof localMeta.wsKey === 'string')
        ? localMeta.wsKey.trim()
        : '';
      const localGuestWsKey = localGuestRawWs ? normalizeCollabWsKey(localGuestRawWs) : '';
      const localGuestMatchesWs = Boolean(
        localMeta
        && !localMeta.isHost
        && (
          !IS_MCP_APP
          || (localGuestWsKey ? (localGuestWsKey === wsKey) : (wsKey === 'default'))
        )
      );
      if (localGuestMatchesWs) return localMeta;
      if (diskGuest && diskGuest.token) return diskGuest;
      // Only return a host session if it matches THIS window's current paper!
      if (localMeta && localMeta.isHost && (!targetPdfKey || normCollabPdfKey(localMeta.pdfPath) === targetPdfKey)) {
        if (!diskHost || (Number(localMeta.savedAt) || 0) >= (Number(diskHost.savedAt) || 0)) {
          return localMeta;
        }
      }
      if (diskHost && diskHost.token) return diskHost;
      return null;
    }

    function clearCollabSessionMeta(opts = {}) {
      const clearHost = opts && opts.isHost !== undefined ? Boolean(opts.isHost) : null;
      const pdfKey = normCollabPdfKey((opts && opts.pdfPath) || currentPdfPath || '');
      const wsKey = currentCollabWsKey();
      const guestKeysToDelete = new Set();
      if (opts && opts.wsKey) {
        const k = normalizeCollabWsKey(opts.wsKey);
        if (k) guestKeysToDelete.add(k);
      }
      if (typeof collabState !== 'undefined' && collabState && collabState.joinedWsKey) {
        const k = normalizeCollabWsKey(collabState.joinedWsKey);
        if (k) guestKeysToDelete.add(k);
      }
      if (wsKey) guestKeysToDelete.add(wsKey);
      guestKeysToDelete.add('default');
      try {
        window.sessionStorage.removeItem(COLLAB_SESSION_STORAGE_KEY);
      } catch (_) {}
      try {
        window.localStorage.removeItem(COLLAB_SESSION_STORAGE_KEY);
      } catch (_) {
        safeStorageSet(COLLAB_SESSION_STORAGE_KEY, '');
      }
      if (IS_MCP_APP && isPersistentSidecarEnv() && MCP_BRIDGE && typeof MCP_BRIDGE.callTool === 'function') {
        const patch = { collab_session: null };
        if (clearHost === true || clearHost === null) {
          if (pdfKey && collabHostSessionsCache[pdfKey]) {
            const nextH = { ...collabHostSessionsCache };
            delete nextH[pdfKey];
            collabHostSessionsCache = nextH;
            patch.collab_host_sessions = nextH;
          }
        }
        if (clearHost === false || clearHost === null) {
          const mutSeq = ++collabGuestSessionMutationSeq;
          const nextG = { ...collabGuestSessionsCache };
          let removedAny = false;
          for (const existingKey of Object.keys(nextG)) {
            if (guestKeysToDelete.has(existingKey) || guestKeysToDelete.has(normalizeCollabWsKey(existingKey))) {
              delete nextG[existingKey];
              removedAny = true;
            }
          }
          if (removedAny) {
            collabGuestSessionsCache = nextG;
            patch.collab_guest_sessions = nextG;
          } else if (!collabGuestSessionsHydrated) {
            MCP_BRIDGE.callTool('app_get_state', {}, 2).then((st) => {
              if (mutSeq !== collabGuestSessionMutationSeq) return;
              const ui = (st && st.ui_state && typeof st.ui_state === 'object') ? st.ui_state : {};
              const diskMap = (ui.collab_guest_sessions && typeof ui.collab_guest_sessions === 'object')
                ? { ...ui.collab_guest_sessions }
                : {};
              let diskChanged = false;
              for (const existingKey of Object.keys(diskMap)) {
                if (guestKeysToDelete.has(existingKey) || guestKeysToDelete.has(normalizeCollabWsKey(existingKey))) {
                  delete diskMap[existingKey];
                  diskChanged = true;
                }
              }
              collabGuestSessionsCache = diskMap;
              collabGuestSessionsHydrated = true;
              if (diskChanged) {
                MCP_BRIDGE.callTool('app_save_state', {
                  ui_state: { collab_guest_sessions: diskMap },
                }, 2).catch(() => {});
              }
            }).catch(() => {});
          }
        }
        MCP_BRIDGE.callTool('app_save_state', { ui_state: patch }, 2).catch(() => {});
      }
    }

    function startCollabSessionHeartbeat(getMetaFn) {
      if (collabState.sessionHeartbeatTimer) {
        clearInterval(collabState.sessionHeartbeatTimer);
        collabState.sessionHeartbeatTimer = null;
      }
      collabState.sessionHeartbeatTimer = setInterval(() => {
        if (!collabState.connected || collabState.manualDisconnect) return;
        const meta = typeof getMetaFn === 'function' ? getMetaFn() : null;
        if (meta && meta.token) saveCollabSessionMeta(meta);
      }, 120000);
    }

    function scheduleRelayReconnect(reason = '', customDelayMs = 0, { silent = false } = {}) {
      if (collabState.manualDisconnect) return;
      if (!collabState.apiBase || !collabState.token) return;
      collabState.relayWakePoll = null;
      if (collabState.relayPollTimer) {
        clearTimeout(collabState.relayPollTimer);
        collabState.relayPollTimer = null;
      }
      if (collabState.reconnectTimer) {
        clearTimeout(collabState.reconnectTimer);
        collabState.reconnectTimer = null;
      }
      collabState.connected = false;
      collabState.connecting = true;
      collabState.inFlight = null;
      collabState.relaySecret = '';
      collabState.relayOutbox = [];
      collabState.relaySending = false;
      const attempt = (collabState.relayReconnectAttempt || 0) + 1;
      collabState.relayReconnectAttempt = attempt;
      const isSilent = Boolean(silent && attempt <= 2);
      collabState.relaySilentReconnect = isSilent;
      const MAX_RETRIES = 36;
      if (attempt > MAX_RETRIES) {
        collabState.connecting = false;
        collabState.relaySilentReconnect = false;
        collabState.relayReconnectToastShown = false;
        collabUpdateUi();
        showToast('⚠ 协同房间长时间无响应，已暂停自动重连（点击 🌐 协同 可随时重新接入）');
        return;
      }
      const backoffSteps = [800, 1500, 2500, 4000, 6000, 8000];
      const delay = customDelayMs > 0
        ? customDelayMs
        : backoffSteps[Math.min(attempt - 1, backoffSteps.length - 1)];
      collabUpdateUi();
      if (!isSilent && reason && !collabState.relayReconnectToastShown) {
        collabState.relayReconnectToastShown = true;
        showToast(`🔄 ${reason}`);
      }
      collabState.reconnectTimer = setTimeout(() => {
        collabState.reconnectTimer = null;
        if (collabState.manualDisconnect || collabState.connected) return;
        collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
        connectCollabViaRelay(collabState.connectEpoch);
      }, delay);
    }

    if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
    if (collabNickInput) collabNickInput.value = collabState.user;

    function collabNormalizeOp(ops) {
      const out = [];
      for (const c of ops || []) {
        if (typeof c === 'number') {
          if (!Number.isFinite(c) || c === 0) continue;
          const prev = out[out.length - 1];
          if (typeof prev === 'number' && ((prev > 0 && c > 0) || (prev < 0 && c < 0))) {
            out[out.length - 1] = prev + c;
          } else {
            out.push(c);
          }
        } else if (typeof c === 'string' && c.length) {
          if (typeof out[out.length - 1] === 'string') out[out.length - 1] += c;
          else out.push(c);
        }
      }
      return out;
    }

    function collabOpBaseLen(ops) {
      let n = 0;
      for (const c of ops || []) {
        if (typeof c === 'number') n += c > 0 ? c : -c;
      }
      return n;
    }

    function collabIsNoop(ops) {
      for (const c of ops || []) {
        if (typeof c === 'string' && c.length) return false;
        if (typeof c === 'number' && c < 0) return false;
      }
      return true;
    }

    function collabComputeMinimalOp(oldText, newText) {
      const a = String(oldText ?? '');
      const b = String(newText ?? '');
      if (a === b) return a.length ? [a.length] : [];
      const minLen = Math.min(a.length, b.length);
      let p = 0;
      while (p < minLen && a.charCodeAt(p) === b.charCodeAt(p)) p++;
      let s = 0;
      const maxS = minLen - p;
      while (s < maxS && a.charCodeAt(a.length - 1 - s) === b.charCodeAt(b.length - 1 - s)) s++;
      const del = a.length - p - s;
      const ins = b.slice(p, b.length - s);
      const raw = [];
      if (p > 0) raw.push(p);
      if (del > 0) raw.push(-del);
      if (ins.length > 0) raw.push(ins);
      if (s > 0) raw.push(s);
      return collabNormalizeOp(raw);
    }

    function collabApplyOp(text, ops) {
      const src = String(text ?? '');
      let idx = 0;
      const parts = [];
      for (const c of ops || []) {
        if (typeof c === 'number') {
          if (c > 0) {
            parts.push(src.slice(idx, idx + c));
            idx += c;
          } else if (c < 0) {
            idx += -c;
          }
        } else if (typeof c === 'string') {
          parts.push(c);
        }
      }
      return parts.join('');
    }

    function collabTransformOps(rawA, rawB) {
      const opsA = collabNormalizeOp(rawA);
      const opsB = collabNormalizeOp(rawB);
      const aPrime = [];
      const bPrime = [];
      let i1 = 0, i2 = 0;
      let op1 = opsA[i1++], op2 = opsB[i2++];
      while (op1 !== undefined || op2 !== undefined) {
        if (typeof op1 === 'string') {
          aPrime.push(op1);
          bPrime.push(op1.length);
          op1 = opsA[i1++];
          continue;
        }
        if (typeof op2 === 'string') {
          aPrime.push(op2.length);
          bPrime.push(op2);
          op2 = opsB[i2++];
          continue;
        }
        if (op1 === undefined || op2 === undefined) break;
        if (op1 > 0 && op2 > 0) {
          const m = Math.min(op1, op2);
          aPrime.push(m);
          bPrime.push(m);
          op1 = op1 === m ? opsA[i1++] : op1 - m;
          op2 = op2 === m ? opsB[i2++] : op2 - m;
        } else if (op1 < 0 && op2 < 0) {
          const d1 = -op1, d2 = -op2, m = Math.min(d1, d2);
          op1 = d1 === m ? opsA[i1++] : -(d1 - m);
          op2 = d2 === m ? opsB[i2++] : -(d2 - m);
        } else if (op1 < 0 && op2 > 0) {
          const d1 = -op1, m = Math.min(d1, op2);
          aPrime.push(-m);
          op1 = d1 === m ? opsA[i1++] : -(d1 - m);
          op2 = op2 === m ? opsB[i2++] : op2 - m;
        } else if (op1 > 0 && op2 < 0) {
          const d2 = -op2, m = Math.min(op1, d2);
          bPrime.push(-m);
          op1 = op1 === m ? opsA[i1++] : op1 - m;
          op2 = d2 === m ? opsB[i2++] : -(d2 - m);
        }
      }
      return [collabNormalizeOp(aPrime), collabNormalizeOp(bPrime)];
    }

    function collabTransformIndex(index, ops) {
      let oldPos = 0, newPos = 0;
      const target = Math.max(0, Number(index) || 0);
      for (const c of ops || []) {
        if (typeof c === 'string') {
          if (oldPos <= target) newPos += c.length;
        } else if (c > 0) {
          if (target <= oldPos + c) return newPos + (target - oldPos);
          oldPos += c;
          newPos += c;
        } else if (c < 0) {
          const del = -c;
          if (target <= oldPos + del) return newPos;
          oldPos += del;
        }
      }
      return newPos;
    }

    function collabCanEdit() {
      return collabState.role === 'owner' || collabState.role === 'editor';
    }

    function collabIsDraftMode() {
      const activeRoom = Boolean(collabState.connected || collabState.relaySilentReconnect || collabState.wsSilentReconnect);
      return Boolean(activeRoom && collabState.mode === 'draft' && collabCanEdit());
    }

    function collabNeedsHttpRelay(wsUrl) {
      if (!IS_MCP_APP || !MCP_BRIDGE) return false;
      const proto = (typeof window !== 'undefined' && window.location && window.location.protocol) || '';
      const isNonHttpPage = Boolean(proto && proto !== 'http:');
      return Boolean(isNonHttpPage && String(wsUrl || '').toLowerCase().startsWith('ws://'));
    }

    async function collabProxyRequest(url, { method = 'POST', payload = null, timeout = 25 } = {}) {
      const target = String(url || '');
      const isDirectGuestPage = Boolean(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl);
      const proto = (typeof window !== 'undefined' && window.location && window.location.protocol) || '';
      let isCrossOrigin = false;
      try {
        const curOrigin = (typeof window !== 'undefined' && window.location && window.location.origin) || '';
        if (curOrigin && /^https?:\/\//i.test(target)) {
          isCrossOrigin = new URL(target).origin !== curOrigin;
        }
      } catch (_) {}
      const useProxy = Boolean(
        !isDirectGuestPage
        && IS_MCP_APP
        && MCP_BRIDGE
        && (
          collabState.transport === 'relay'
          || Boolean(collabState.remoteRpcUrl)
          || isCrossOrigin
          || (Boolean(proto && proto !== 'http:') && target.startsWith('http://'))
        )
      );
      if (useProxy) {
        const res = await MCP_BRIDGE.callTool(
          'app_collab_proxy',
          {
            url: target,
            method,
            token: collabState.token || '',
            payload: payload || undefined,
            timeout,
          },
          8,
        );
        if (!res || typeof res !== 'object') return { ok: false, error: 'Relay failed' };
        if (res.ok === false) {
          const inner = res.data && typeof res.data === 'object' ? res.data : {};
          return { ...inner, ok: false, status: res.status || 0, error: res.error || inner.error || 'Relay failed' };
        }
        if (res.data && typeof res.data === 'object') return res.data;
        return res;
      }
      const opts = {
        method,
        headers: { 'X-Collab-Token': collabState.token || '' },
      };
      if (method === 'POST') {
        opts.headers['Content-Type'] = 'application/json';
        opts.body = JSON.stringify(payload || {});
      }
      const resp = await fetch(target, opts);
      const parsed = await resp.json().catch(() => ({ ok: false, error: 'Invalid response' }));
      if (!resp.ok && parsed && typeof parsed === 'object' && parsed.status === undefined) {
        parsed.status = resp.status;
      }
      return parsed;
    }

    function collabRelayFlushOutbox() {
      if (collabState.transport !== 'relay' || !collabState.connected || !collabState.clientId || !collabState.apiBase) return;
      if (collabState.relaySending || !collabState.relayOutbox || !collabState.relayOutbox.length) return;
      const epoch = collabState.connectEpoch;
      const batch = collabState.relayOutbox.splice(0, collabState.relayOutbox.length);
      const hadOp = batch.some((m) => m && m.type === 'op');
      collabState.relaySending = true;
      collabProxyRequest(collabState.apiBase + '/relay', {
        method: 'POST',
        payload: { action: 'send', clientId: collabState.clientId, relaySecret: collabState.relaySecret || '', messages: batch, hidden: Boolean(document.hidden) },
        timeout: 15,
      })
        .then((res) => {
          if (epoch !== collabState.connectEpoch) return;
          if (res && res.expired) {
            collabState.inFlight = null;
            scheduleRelayReconnect('协同会话已过期，正在自动重连…', 250, { silent: true });
            return;
          }
          if (res && res.status === 403) {
            handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
            return;
          }
          if (!res || (res.ok === false && !Array.isArray(res.messages))) {
            if (hadOp) collabState.inFlight = null;
            if (res && res.status === 404) {
              handleForcedCollabEjection('协同房间已关闭');
            } else if (collabState.connected) {
              scheduleRelayReconnect('协同中继发送失败，正在自动重连…');
            }
            return;
          }
          if (res && Array.isArray(res.messages)) {
            for (const m of res.messages) collabHandleServerMsg(m);
          }
        })
        .catch(() => {
          if (epoch !== collabState.connectEpoch) return;
          if (hadOp) collabState.inFlight = null;
          if (collabState.connected && !collabState.manualDisconnect) {
            scheduleRelayReconnect('协同中继网络异常，正在自动重连…');
          }
        })
        .finally(() => {
          if (epoch !== collabState.connectEpoch) return;
          collabState.relaySending = false;
          if (collabState.connected && collabState.relayOutbox && collabState.relayOutbox.length) {
            collabRelayFlushOutbox();
          }
        });
    }

    function broadcastCollabEvent(eventType, extra = {}) {
      if (!eventType || typeof collabState === 'undefined' || !collabState.connected) return false;
      return collabSendWs({ type: String(eventType), ...extra });
    }

    function collabSendWs(obj) {
      if (collabState.transport === 'relay') {
        if (!collabState.connected || !collabState.clientId) return false;
        if (!collabState.relayOutbox) collabState.relayOutbox = [];
        collabState.relayOutbox.push(obj);
        collabRelayFlushOutbox();
        return true;
      }
      if (!collabState.ws || collabState.ws.readyState !== WebSocket.OPEN) return false;
      try {
        collabState.ws.send(JSON.stringify(obj));
        return true;
      } catch (_) {
        return false;
      }
    }

    function collabFlushNow() {
      if (!collabState.connected || collabState.mode !== 'live' || !collabState.file) return;
      collabPumpLocalOps();
      collabSendWs({ type: 'flush', file: collabState.file });
    }

    function collabUpdateUi() {
      const online = collabState.connected;
      const visualOnline = Boolean(online || collabState.relaySilentReconnect || collabState.wsSilentReconnect);
      const isDraft = collabIsDraftMode();
      const uniqueMembers = dedupeCollabMembers(collabState.members);
      const memberCount = uniqueMembers.length;

      if (collabMenuBtn) {
        if (visualOnline) {
          collabMenuBtn.textContent = isDraft
            ? `📝 草稿 · ${Math.max(1, memberCount)}人`
            : `🟢 协同 · ${Math.max(1, memberCount)}人`;
          collabMenuBtn.classList.add('active');
        } else if (collabState.connecting && collabState.token) {
          collabMenuBtn.textContent = '🔄 协同重连中';
          collabMenuBtn.classList.add('active');
        } else {
          collabMenuBtn.textContent = '🌐 协同';
          collabMenuBtn.classList.remove('active');
        }
      }
      if (collabStatusDot) {
        collabStatusDot.classList.toggle('online', visualOnline && !isDraft);
        collabStatusDot.classList.toggle('draft', visualOnline && isDraft);
      }
      if (collabStatusLabel) {
        collabStatusLabel.textContent = visualOnline
          ? `已接入房间 ${collabState.roomId}（${memberCount} 人在线）`
          : (collabState.connecting ? '正在连接协同房间...' : '单机模式（未连接房间）');
      }
      if (collabRoleBadge) {
        collabRoleBadge.style.display = visualOnline ? 'inline-block' : 'none';
        collabRoleBadge.textContent = collabState.role || 'viewer';
      }
      if (collabRoomMeta) {
        const lanAlive = Boolean(typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running);
        collabRoomMeta.textContent = visualOnline
          ? `论文：${collabState.roomTitle || collabState.roomId} · 编译沙箱：${collabState.sandboxMode || 'local'} · 当前文件版本 rev ${collabState.rev}`
          : (lanAlive
            ? `本机局域网房间运行中（端口 ${lanRoomState.port}），点击下方「🔗 接入房间」即可实时同步在线成员与光标。`
            : '同实验室局域网可直接点下方「🏠 一键开房」，或粘贴他人分享的邀请链接加入。');
      }
      if (collabOnlineSection) collabOnlineSection.style.display = visualOnline ? 'flex' : 'none';
      if (collabConnectForm) collabConnectForm.style.display = visualOnline ? 'none' : 'flex';
      if (typeof collabLanAttachBtn !== 'undefined' && collabLanAttachBtn && typeof lanRoomState !== 'undefined' && lanRoomState) {
        const showAttach = Boolean(lanRoomState.running && !visualOnline && !collabState.connecting && !collabState.remoteRpcUrl);
        collabLanAttachBtn.style.display = showAttach ? 'inline-flex' : 'none';
      }

      if (collabModeLiveBtn) {
        collabModeLiveBtn.classList.toggle('active', !isDraft);
      }
      if (collabModeDraftBtn) {
        collabModeDraftBtn.classList.toggle('active', isDraft);
        collabModeDraftBtn.disabled = !collabCanEdit();
      }
      if (collabDraftBox) {
        collabDraftBox.classList.toggle('open', visualOnline && isDraft);
      }
      if (texDraftBanner) {
        texDraftBanner.classList.toggle('open', visualOnline && isDraft);
        texDraftBanner.classList.toggle('conflict', Boolean(collabState.draftHasConflict));
      }
      if (texDraftBannerText && visualOnline && isDraft) {
        if (collabState.draftHasConflict) {
          texDraftBannerText.textContent = '⚠ 三路合并检测到重叠行冲突：请先清理编辑器中的 <<<<<<< / ======= / >>>>>>> 标记后再点击合并提交';
        } else {
          const behind = collabState.draftBehindBy > 0 ? `（公共稿已前进 ${collabState.draftBehindBy} 个版本）` : '';
          texDraftBannerText.textContent = `📝 异步个人草稿模式${behind} · 修改仅对自己可见，可独立预览 PDF 后合并`;
        }
      }
      if (collabDraftInfo && visualOnline && isDraft) {
        collabDraftInfo.textContent = collabState.draftHasConflict
          ? '存在合并冲突标记，清理后再次点击「🔀 合并提交」'
          : (collabState.draftBehindBy > 0
            ? `个人草稿落后公共稿 ${collabState.draftBehindBy} 个版本，提交时将自动三路合并`
            : '个人草稿模式：可随时保存草稿或独立编译预览 PDF');
      }

      // Compute stable display labels once over all uniqueMembers so popover and editor strip keep identical #1/#2 numbering
      const totalUnnamedRemotes = uniqueMembers.filter((m) => !m.isMe && isGenericCollabNick(m.user)).length;
      const memberDisplayNames = new Map();
      const unnamedRemoteMembers = new Set();
      let globalUnnamedSeq = 0;
      for (const m of uniqueMembers) {
        let label = m.user || 'User';
        if (!m.isMe && isGenericCollabNick(label)) {
          unnamedRemoteMembers.add(m);
          globalUnnamedSeq += 1;
          if (totalUnnamedRemotes > 1) {
            label = `${label} #${globalUnnamedSeq}`;
          }
        }
        memberDisplayNames.set(m, label);
      }

      // Render deduplicated online collaborator chips in both popover and editor strip
      const renderChipsInto = (container, filterSameFile) => {
        if (!container) return;
        container.textContent = '';
        const list = uniqueMembers.filter((m) => {
          if (!filterSameFile) return true;
          if (m.isMe) return false;
          return !collabState.file || !m.file || m.file === collabState.file || (Array.isArray(m.files) && m.files.includes(collabState.file));
        });
        if (!list.length) {
          if (!filterSameFile) {
            const empty = document.createElement('span');
            empty.className = 'muted';
            empty.textContent = '暂无其他在线协作者';
            container.appendChild(empty);
          } else {
            container.classList.remove('open');
          }
          return;
        }
        if (filterSameFile) {
          container.classList.add('open');
          const lbl = document.createElement('span');
          lbl.textContent = '同屏协作者:';
          container.appendChild(lbl);
        }
        for (const m of list) {
          const chip = document.createElement('span');
          chip.className = 'collab-member-chip';
          const isMe = Boolean(m.isMe);
          const swatch = document.createElement('span');
          swatch.className = 'collab-member-swatch';
          swatch.style.background = m.color || '#6aa1ff';
          chip.appendChild(swatch);
          const displayName = memberDisplayNames.get(m) || m.user || 'User';
          const isUnnamedRemote = unnamedRemoteMembers.has(m);
          const loc = m.file ? ` · ${m.file.split('/').pop()}:L${m.line || 1}` : '';
          const modeTag = m.mode === 'draft' ? ' [草稿]' : '';
          const txt = document.createElement('span');
          txt.textContent = `${displayName}${isMe ? ' (我)' : ''}${loc}${modeTag}`;
          chip.appendChild(txt);
          const winHint = (m.connections && m.connections > 1) ? `（共 ${m.connections} 个窗口在线，已自动合并）` : '';
          const nickHint = isUnnamedRemote ? '（未设置昵称的远端协作者，可在面板底部修改昵称）' : '';
          if (isMe) {
            chip.title = winHint ? `你当前在 ${m.connections} 个窗口/面板中打开了本协同房间（已自动合并显示）` : '当前窗口';
          } else if (m.file) {
            chip.title = `点击跳转到 ${displayName} 正在编辑的 ${m.file} 第 ${m.line || 1} 行${winHint}${nickHint}`;
            chip.onclick = async () => {
              if (currentTex && currentTex.tex_rel !== m.file) {
                if (typeof collabIsDraftMode === 'function' && collabIsDraftMode() && texDirty) {
                  const okSave = await collabSaveDraft();
                  if (!okSave) return;
                } else {
                  collabFlushNow();
                }
                await loadTex(false, false, m.file);
              }
              if (typeof jumpToTexLine === 'function') {
                jumpToTexLine(m.line || 1, m.line || 1, null, true);
              }
              if (collabPopover) collabPopover.classList.remove('open');
            };
          } else if (winHint || nickHint) {
            chip.title = `${displayName}${winHint}${nickHint}`;
          }
          container.appendChild(chip);
        }
      };
      renderChipsInto(collabMembersList, false);
      if (texCollabStrip) {
        if (visualOnline) renderChipsInto(texCollabStrip, true);
        else { texCollabStrip.textContent = ''; texCollabStrip.classList.remove('open'); }
      }

      // Render role invite copy buttons
      if (collabInviteBox && collabInviteBtns) {
        const entries = Object.entries(collabState.inviteLinks || {});
        collabInviteBtns.textContent = '';
        if (visualOnline && entries.length) {
          collabInviteBox.style.display = 'flex';
          const labels = {
            owner: '🔑 Owner',
            editor: '✏ Editor (协作编辑)',
            commenter: '💬 Commenter (批注)',
            viewer: '👁 Viewer (只读)',
          };
          for (const [rk, link] of entries) {
            const btn = document.createElement('button');
            btn.textContent = labels[rk] || rk;
            btn.title = link;
            btn.onclick = async () => {
              if (await copyTextToClipboard(link)) {
                showToast(`已复制 ${rk} 权限邀请链接`);
                return;
              }
              showToast(`邀请链接: ${link}`);
            };
            collabInviteBtns.appendChild(btn);
          }
        } else {
          collabInviteBox.style.display = 'none';
        }
      }

      // Enforce UI read-only/role gates cleanly so viewer/commenter guests never diverge locally
      const inRoomGate = Boolean(
        visualOnline
        || collabState.remoteRpcUrl
        || (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)
      );
      const canEditNow = !inRoomGate || collabCanEdit();
      const canCommentNow = !inRoomGate || collabState.role !== 'viewer';
      const isOwnerNow = !inRoomGate || collabState.role === 'owner';
      if (texTextarea && currentTex && currentTex.available) {
        texTextarea.readOnly = !canEditNow;
      }
      if (texSaveBtn) texSaveBtn.disabled = !canEditNow || texSaving;
      if (texCompileBtn) texCompileBtn.disabled = !canEditNow || texCompiling;
      if (texNewFileBtn) texNewFileBtn.disabled = !canEditNow;
      if (texUploadAssetBtn) texUploadAssetBtn.disabled = !canEditNow;
      if (texReplaceOneBtn) texReplaceOneBtn.disabled = !canEditNow;
      if (texReplaceAllBtn) texReplaceAllBtn.disabled = !canEditNow;
      if (texAssetInsertBtn) texAssetInsertBtn.disabled = !canEditNow;
      if (authorClearBtn) authorClearBtn.disabled = !canEditNow;
      if (lockMenuBtn) lockMenuBtn.disabled = !isOwnerNow;
      if (gitPullBtn) gitPullBtn.disabled = !isOwnerNow;
      if (gitPushBtn) gitPushBtn.disabled = !isOwnerNow;
      if (commentCreateBtn) commentCreateBtn.disabled = !canCommentNow;
      if (commentNewText) commentNewText.disabled = !canCommentNow;
    }

    function collabJoinActiveFile() {
      if (!collabState.connected || !currentTex || !currentTex.available) return;
      const rel = currentTex.tex_rel || currentTex.tex || '';
      if (!rel) return;
      collabState.file = rel;
      collabState.fileReady = false;
      collabState.inFlight = null;
      collabState.draftHasConflict = false;
      collabState.draftConflictRev = null;
      collabSendWs({ type: 'join_file', file: rel });
      collabScheduleCursorBroadcast();
    }

    function collabPumpLocalOps() {
      if (!collabState.connected || collabState.mode !== 'live' || !collabCanEdit()) return;
      if (!texTextarea || !collabState.file || !collabState.fileReady || collabState.inFlight || collabState.applyingRemote) return;
      const cur = texTextarea.value.replace(/\r\n/g, '\n');
      if (cur === collabState.syncedText) return;
      const op = collabComputeMinimalOp(collabState.syncedText, cur);
      if (collabIsNoop(op)) {
        collabState.syncedText = cur;
        return;
      }
      const seq = collabState.seq++;
      collabState.inFlight = { seq, op, afterText: cur };
      collabSendWs({
        type: 'op',
        file: collabState.file,
        baseRev: collabState.rev,
        op,
        seq,
      });
    }

    function collabOnLocalTexInput() {
      if (!collabState.connected) return;
      if (collabState.mode === 'live' && collabCanEdit()) {
        collabPumpLocalOps();
      }
      collabScheduleCursorBroadcast();
    }

    function collabScheduleCursorBroadcast() {
      if (!collabState.connected) return;
      if (collabState.cursorTimer) clearTimeout(collabState.cursorTimer);
      collabState.cursorTimer = setTimeout(() => {
        collabState.cursorTimer = null;
        if (!collabState.connected) return;
        let line = 1, col = 1, selStart = 0, selEnd = 0;
        if (texTextarea) {
          selStart = texTextarea.selectionStart || 0;
          selEnd = texTextarea.selectionEnd || 0;
          const before = texTextarea.value.slice(0, selStart);
          const parts = before.split('\n');
          line = parts.length;
          col = parts[parts.length - 1].length + 1;
        }
        collabSendWs({
          type: 'cursor',
          user: collabState.user,
          file: collabState.file || (currentTex && currentTex.tex_rel) || '',
          line,
          col,
          selStart,
          selEnd,
          mode: collabState.mode,
        });
      }, 120);
    }

    function collabApplyRemoteOpToEditor(remoteOp) {
      if (!texTextarea) return;
      const prevSynced = collabState.syncedText;
      if (collabOpBaseLen(remoteOp) !== prevSynced.length) {
        // Length mismatch safety fallback: ask server to re-init
        if (collabState.file) collabSendWs({ type: 'join_file', file: collabState.file });
        return;
      }
      collabState.syncedText = collabApplyOp(prevSynced, remoteOp);
      if (collabState.mode !== 'live') return;

      const curVal = texTextarea.value.replace(/\r\n/g, '\n');
      if (!collabCanEdit()) {
        const oldScroll = texTextarea.scrollTop;
        collabState.applyingRemote = true;
        try {
          texTextarea.value = collabState.syncedText;
          texTextarea.scrollTop = oldScroll;
          if (texGutter) texGutter.scrollTop = oldScroll;
          syncTexHighlightScroll();
          texDirty = false;
          scheduleRenderTexGutter(100);
          scheduleRenderTexHighlight(20);
        } finally {
          collabState.applyingRemote = false;
        }
        return;
      }
      let applyToTextarea = remoteOp;

      if (collabState.inFlight) {
        const prevAfterInFlight = collabState.inFlight.afterText;
        const [msgAfterInFlight, inFlightPrime] = collabTransformOps(remoteOp, collabState.inFlight.op);
        collabState.inFlight.op = inFlightPrime;
        collabState.inFlight.afterText = collabApplyOp(collabState.syncedText, inFlightPrime);
        const bufferedOp = collabComputeMinimalOp(prevAfterInFlight, curVal);
        const [msgAfterAll] = collabTransformOps(msgAfterInFlight, bufferedOp);
        applyToTextarea = msgAfterAll;
      } else if (curVal !== prevSynced) {
        const localUnacked = collabComputeMinimalOp(prevSynced, curVal);
        const [msgPrime] = collabTransformOps(remoteOp, localUnacked);
        applyToTextarea = msgPrime;
      }

      const oldStart = texTextarea.selectionStart || 0;
      const oldEnd = texTextarea.selectionEnd || 0;
      const oldScroll = texTextarea.scrollTop;
      const nextVal = collabApplyOp(curVal, applyToTextarea);
      const newStart = collabTransformIndex(oldStart, applyToTextarea);
      const newEnd = collabTransformIndex(oldEnd, applyToTextarea);

      collabState.applyingRemote = true;
      try {
        texTextarea.value = nextVal;
        texTextarea.setSelectionRange(newStart, newEnd);
        texTextarea.scrollTop = oldScroll;
        if (texGutter) texGutter.scrollTop = oldScroll;
        syncTexHighlightScroll();
        scheduleRenderTexGutter(100);
        scheduleRenderTexHighlight(20);
      } finally {
        collabState.applyingRemote = false;
      }
    }

    async function collabDraftApi(payload) {
      if (!collabState.apiBase) throw new Error('当前未连接到协同服务端');
      const isBuild = payload && payload.action === 'compile_preview';
      return await collabProxyRequest(collabState.apiBase + '/draft', {
        method: 'POST',
        payload: {
          user: collabState.user,
          rel_path: collabState.file || (currentTex && currentTex.tex_rel) || '',
          client_id: collabState.clientId,
          ...payload,
        },
        timeout: isBuild ? 110 : 25,
      });
    }

    async function collabSetMode(nextMode, { skipDirtyPrompt = false } = {}) {
      if (!collabState.connected) return;
      if (nextMode === 'draft' && !collabCanEdit()) {
        showToast(`当前角色 (${collabState.role}) 无编辑权限`);
        return;
      }
      if (nextMode === collabState.mode) return;
      let autoSavedDraft = false;
      if (nextMode === 'live' && collabState.mode === 'draft' && texDirty && !skipDirtyPrompt) {
        // Auto-save private draft non-destructively (avoids window.confirm traps in sandboxed webviews)
        const savedOk = await collabSaveDraft();
        if (!savedOk) return;
        autoSavedDraft = true;
      }
      if (nextMode === 'draft') {
        // Flush pending live OT edits BEFORE flipping mode away from 'live'
        collabFlushNow();
      }
      collabState.mode = nextMode;
      collabState.draftHasConflict = false;
      collabState.draftConflictRev = null;
      collabScheduleCursorBroadcast();
      if (nextMode === 'draft') {
        try {
          const d = await collabDraftApi({ action: 'get' });
          if (d && d.ok && d.hasDraft && texTextarea) {
            collabState.draftBehindBy = d.behindBy || 0;
            texTextarea.value = d.content || '';
            texDirty = false;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
            showToast(`已切换至个人草稿模式并恢复未提交草稿 (${collabState.file})`);
          } else {
            collabState.draftBehindBy = 0;
            showToast('已切换至异步个人草稿模式：修改仅对自己可见');
          }
        } catch (e) {
          showToast('切换草稿模式失败: ' + (e?.message || e));
        }
      } else {
        if (texTextarea) {
          texTextarea.value = collabState.syncedText;
          texDirty = false;
          scheduleRenderTexGutter(60);
          scheduleRenderTexHighlight(20);
        }
        if (collabState.file) collabSendWs({ type: 'join_file', file: collabState.file });
        showToast(autoSavedDraft ? '💾 已自动保存个人草稿，并切回实时同屏协同模式' : '已切回实时同屏协同模式');
      }
      collabUpdateUi();
    }

    async function collabSaveDraft() {
      if (!texTextarea) return false;
      try {
        const res = await collabDraftApi({ action: 'save', content: texTextarea.value });
        if (!res || !res.ok) {
          showToast('保存个人草稿失败: ' + (res?.error || 'unknown'));
          return false;
        }
        collabState.draftBehindBy = res.behindBy || 0;
        texDirty = false;
        updateTexStatusHeader();
        collabUpdateUi();
        showToast(`💾 个人草稿已保存 (${res.relPath})`);
        return true;
      } catch (e) {
        showToast('保存个人草稿异常: ' + (e?.message || e));
        return false;
      }
    }

    async function collabIsolatedCompile({ cleanCache = false } = {}) {
      if (!texTextarea || texCompiling) return;
      if (!collabState.connected || !collabState.apiBase) return;
      const isDraft = typeof collabIsDraftMode === 'function' && collabIsDraftMode();
      if (isDraft) {
        const savedDraftOk = await collabSaveDraft();
        if (!savedDraftOk) return;
      } else if (typeof collabFlushNow === 'function') {
        collabFlushNow();
      }
      const activeRel = (currentTex && (currentTex.tex_rel || currentTex.tex)) || undefined;
      const chosenEngine = (texEngineSelect && texEngineSelect.value) ? texEngineSelect.value : (texEngine || 'auto');
      texCompiling = true;
      liveDot.classList.add('updating');
      updateTexStatusHeader();
      showToast(`👤 正在个人隔离沙箱中${cleanCache ? '清缓存重编' : '增量独立编译'}（不影响其他协作者）...`);
      try {
        const curNorm = texTextarea.value.replace(/\r\n/g, '\n');
        const startRev = collabState.rev;
        const startFile = activeRel || '';
        const otSyncedNow = Boolean(
          !isDraft
          && collabState.file === startFile
          && !collabState.inFlight
          && curNorm === collabState.syncedText
        );
        const sendInlineContent = Boolean(!isDraft && texDirty && !otSyncedNow);
        const res = await collabProxyRequest(collabState.apiBase + '/compile', {
          method: 'POST',
          payload: {
            action: 'compile',
            user: collabState.user,
            client_id: collabState.clientId || undefined,
            tex_rel: activeRel,
            content: sendInlineContent ? texTextarea.value : undefined,
            expected_mtime: (sendInlineContent && currentTex && !texConflictPending) ? (currentTex.mtime || undefined) : undefined,
            force: Boolean(texConflictPending),
            engine: chosenEngine,
            run_bibtex: 'auto',
            clean_cache: Boolean(cleanCache),
            use_draft_overlay: isDraft,
          },
          timeout: 115,
        });
        if (res && res.busy) {
          showToast(res.error || '⏳ 你的上一次独立编译仍在进行中，请稍候…');
          return;
        }
        if (res && res.conflict) {
          texConflictPending = true;
          updateTexStatusHeader();
          showToast(res.error || '磁盘文件已变动，请先确认覆盖或重读');
          return;
        }
        if (!res || !res.ok) {
          renderTexDiagnostics(res?.errors || [{ line: null, message: res?.error || '独立编译失败' }], [], null, res?.log_tail || '', true);
          showToast('个人独立编译失败: ' + (res?.error || '请查看日志（不影响其他协作者）'));
          return;
        }
        if (res.tex_mtime) {
          if (currentTex) currentTex.mtime = res.tex_mtime;
          if (currentMeta) currentMeta.tex_mtime = res.tex_mtime;
        }
        const stillSameEditor = Boolean(texTextarea && texTextarea.value.replace(/\r\n/g, '\n') === curNorm);
        const noNewOt = collabState.rev === startRev && collabState.file === startFile;
        if (res.collab_rev !== undefined && Number.isInteger(Number(res.collab_rev)) && stillSameEditor && noNewOt && !res.preserved_concurrent_ot) {
          collabState.rev = Number(res.collab_rev);
          collabState.syncedText = curNorm;
        }
        if (stillSameEditor && noNewOt && !res.preserved_concurrent_ot) {
          texDirty = false;
          texConflictPending = false;
        }
        renderTexDiagnostics([], [], [], res.log_tail || '', false);
        if (Array.isArray(res.pages) && res.pages.length) {
          enterUserBuildPdfMode(res);
        }
        const cacheTag = res.cache_hit ? '增量缓存' : '首次构建';
        const pubTag = res.published_shared ? '已同步公共稿' : '不影响他人';
        showToast(`✅ 个人独立编译完成 (${res.elapsed_sec || 0}s · ${cacheTag} · ${pubTag})`);
      } catch (e) {
        showToast('个人独立编译异常: ' + (e?.message || e));
      } finally {
        texCompiling = false;
        setTimeout(() => liveDot.classList.remove('updating'), 350);
        updateTexStatusHeader();
      }
    }

    async function loadCollabPreviewPageImage(baseUrl, imgEl, expectedEpoch = null) {
      if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
      try {
        const sc = await collabProxyRequest(baseUrl, { method: 'GET', timeout: 30 });
        if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
        if (!sc || typeof sc !== 'object') return;
        let svgText = sc.svg || '';
        const firstChunk = sc.svg_gz_chunk || sc.chunk_b64 || '';
        if (!svgText && sc.encoding === 'svg+gzip' && sc.svg_gz_b64) {
          svgText = await decodeGzipBase64ToText(sc.svg_gz_b64);
        } else if (!svgText && sc.encoding === 'svg+gzip+chunked' && firstChunk && Number(sc.total_chunks) > 0) {
          const total = Number(sc.total_chunks) || 1;
          const cid = String(sc.chunk_id || '');
          const parts = [String(firstChunk)];
          const sep = baseUrl.includes('?') ? '&' : '?';
          for (let ci = 1; ci < total; ci += 1) {
            if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
            const cUrl = `${baseUrl}${sep}chunk_idx=${ci}${cid ? '&chunk_id=' + encodeURIComponent(cid) : ''}`;
            const nxt = await collabProxyRequest(cUrl, { method: 'GET', timeout: 30 });
            const nxtChunk = nxt && (nxt.svg_gz_chunk || nxt.chunk_b64);
            if (!nxtChunk || (cid && nxt.chunk_id && nxt.chunk_id !== cid)) return;
            parts.push(String(nxtChunk));
          }
          svgText = await decodeGzipBase64ToText(parts.join(''));
        }
        if (expectedEpoch !== null && expectedEpoch !== fileSwitchEpoch) return;
        if (svgText) {
          const blob = new Blob([svgText], { type: 'image/svg+xml;charset=utf-8' });
          const u = URL.createObjectURL(blob);
          if (typeof activeBlobUrls !== 'undefined') activeBlobUrls.add(u);
          imgEl.src = u;
          return;
        }
        if (sc.encoding === 'png_fallback' && sc.png_b64) {
          imgEl.src = `data:${sc.mime_type || 'image/png'};base64,${sc.png_b64}`;
        }
      } catch (_) {}
    }

    function observeCollabPreviewCards(cards, epoch, focusPage = 1) {
      if (!Array.isArray(cards) || !cards.length) return;
      const loadCard = (card) => {
        if (!card || card.dataset.previewLoaded === '1' || card.dataset.previewLoading === '1') return;
        const url = card.dataset.previewUrl || '';
        const img = card.querySelector('img');
        if (!url || !img) return;
        card.dataset.previewLoading = '1';
        loadCollabPreviewPageImage(url, img, epoch).finally(() => {
          delete card.dataset.previewLoading;
          if (img.src) card.dataset.previewLoaded = '1';
        });
      };
      if (typeof IntersectionObserver !== 'undefined') {
        if (mcpPageObserver) {
          try { mcpPageObserver.disconnect(); } catch (_) {}
        }
        mcpPageObserver = new IntersectionObserver((entries) => {
          entries.forEach((entry) => {
            if (entry.isIntersecting) loadCard(entry.target);
          });
        }, { root: viewer, rootMargin: '420px 0px' });
        cards.forEach((c) => mcpPageObserver.observe(c));
      } else {
        cards.forEach((c) => loadCard(c));
        return;
      }
      const focusIdx = Math.max(0, Math.min(cards.length - 1, (Number(focusPage) || 1) - 1));
      const eagerIndices = [];
      for (const idx of [focusIdx, focusIdx + 1, focusIdx - 1]) {
        if (idx >= 0 && idx < cards.length && !eagerIndices.includes(idx)) eagerIndices.push(idx);
      }
      eagerIndices.forEach((idx) => loadCard(cards[idx]));
    }

    function enterUserBuildPdfMode(info) {
      if (!info || !Array.isArray(info.pages) || !info.pages.length) return;
      const anchor = captureViewerScrollAnchor();
      const keepPg = Math.max(1, Math.min(info.pages.length, anchor.page || currentPage || 1));
      const prevPg = (diffPdfState && diffPdfState.prevPage) ? diffPdfState.prevPage : keepPg;
      const lockSeq = ++viewerScrollLockSeq;
      diffPdfState = { ...info, active: true, isUserBuild: true, prevPage: prevPg };
      suppressAutoFollowBriefly(900);
      if (diffPdfBanner && diffPdfBannerText) {
        const modeTag = info.published_shared ? '已同步公共 PDF' : '独立视图（不影响他人）';
        const cacheTag = info.cache_hit ? '增量' : '全量';
        diffPdfBannerText.textContent = `👤 个人独立编译 (${info.user || collabState.user} · ${info.pages.length} 页 · ${info.elapsed_sec || 0}s · ${cacheTag} · ${modeTag})`;
        diffPdfBanner.classList.add('open');
      }
      if (publishSharedPdfBtn) {
        publishSharedPdfBtn.style.display = info.published_shared ? 'none' : 'inline-flex';
      }
      if (cleanCacheRecompileBtn) {
        cleanCacheRecompileBtn.style.display = 'inline-flex';
      }
      if (exitDiffPdfBtn) {
        exitDiffPdfBtn.textContent = '📄 切回公共 PDF';
      }

      const w = computePageWidth(anchor ? anchor.pageWidth : 0);
      fileSwitchEpoch += 1;
      if (textAbortCtrl) {
        try { textAbortCtrl.abort(); } catch (_) {}
        textAbortCtrl = null;
      }
      const epoch = fileSwitchEpoch;
      revokeAllBlobUrls();
      pageCountEl.textContent = info.pages.length;
      pageInput.max = info.pages.length;
      const uName = info.user || collabState.user || 'Collaborator';
      const cards = [];
      const frag = document.createDocumentFragment();
      info.pages.forEach((p, i) => {
        const pw = (Number(p.w) > 0) ? Number(p.w) : 612;
        const ph = (Number(p.h) > 0) ? Number(p.h) : 792;
        const card = document.createElement('div');
        card.className = 'page-card';
        card.dataset.page = String(i + 1);
        card.dataset.pw = String(pw);
        card.dataset.ph = String(ph);
        card.style.width = w + 'px';
        card.style.setProperty('--page-scale', (w / pw).toFixed(5));
        card.style.aspectRatio = `${pw} / ${ph}`;
        const img = document.createElement('img');
        img.draggable = false;
        img.alt = `User Build Page ${i + 1}`;
        const overlay = document.createElement('div');
        overlay.className = 'page-overlay';
        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `MY BUILD ${i + 1} / ${info.pages.length}`;
        card.appendChild(img);
        card.appendChild(overlay);
        card.appendChild(badge);
        card.addEventListener('dblclick', (ev) => {
          const rect = card.getBoundingClientRect();
          if (!rect.width || !rect.height) return;
          const nx = Math.max(0, Math.min(1, (ev.clientX - rect.left) / rect.width));
          const ny = Math.max(0, Math.min(1, (ev.clientY - rect.top) / rect.height));
          runSynctexInverse(i + 1, nx * pw, ny * ph, nx, ny);
        });
        card.dataset.previewUrl = `${collabState.apiBase}/user_pdf/page/${i}.svg?user=${encodeURIComponent(uName)}&v=${encodeURIComponent(info.pdf_mtime || Date.now())}`;
        frag.appendChild(card);
        cards.push(card);
      });
      lastAppliedPageWidth = w;
      syncZoomToolbarUi();
      if (typeof viewerInner.replaceChildren === 'function') {
        viewerInner.replaceChildren(frag);
      } else {
        viewerInner.textContent = '';
        viewerInner.appendChild(frag);
      }
      if (isViewerLayoutVisible() && cardsNeedZoomSync()) {
        applyZoom({ preserveScroll: false, skipIfHidden: true });
      }
      const restoredPg = restoreViewerScrollAnchor(anchor);
      observeCollabPreviewCards(cards, epoch, restoredPg);
      if (!isViewerLayoutVisible()) {
        pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
      } else {
        pendingViewportRestore = null;
        requestAnimationFrame(() => {
          if (epoch === fileSwitchEpoch && lockSeq === viewerScrollLockSeq) {
            if (!isViewerLayoutVisible()) {
              pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
              return;
            }
            if (cardsNeedZoomSync()) {
              applyZoom({ preserveScroll: false, skipIfHidden: true });
            }
            restoreViewerScrollAnchor(anchor);
            lastKnownViewportAnchor = captureViewerScrollAnchor();
          }
        });
      }
    }

    async function collabPublishSharedPdf() {
      if (!collabState.connected || !collabState.apiBase) return;
      try {
        const res = await collabProxyRequest(collabState.apiBase + '/compile', {
          method: 'POST',
          payload: { action: 'publish_shared', user: collabState.user, client_id: collabState.clientId || undefined },
          timeout: 15,
        });
        if (res && res.ok) {
          if (diffPdfState && diffPdfState.isUserBuild) diffPdfState.published_shared = true;
          if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
          showToast('📤 已将你的独立编译 PDF 发布为房间公共 PDF');
        } else {
          showToast('发布公共 PDF 失败: ' + (res?.error || 'unknown error'));
        }
      } catch (e) {
        showToast('发布公共 PDF 异常: ' + (e?.message || e));
      }
    }

    if (publishSharedPdfBtn) publishSharedPdfBtn.onclick = () => collabPublishSharedPdf();
    if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.onclick = () => collabIsolatedCompile({ cleanCache: true });

    async function collabCompileDraftPreview() {
      if (!texTextarea || texCompiling) return;
      texCompiling = true;
      liveDot.classList.add('updating');
      showToast('正在隔离沙箱中编译个人草稿预览 PDF（不影响公共版本）...');
      try {
        const chosenEngine = (texEngineSelect && texEngineSelect.value)
          ? texEngineSelect.value
          : (texEngine || 'auto');
        const res = await collabDraftApi({
          action: 'compile_preview',
          content: texTextarea.value,
          engine: chosenEngine,
        });
        if (!res || !res.ok) {
          renderTexDiagnostics(res?.errors || [{ line: null, message: res?.error || '个人预览编译失败' }], [], null, res?.log_tail || '', true);
          showToast('个人草稿预览编译失败: ' + (res?.error || '请查看日志'));
          return;
        }
        if (Array.isArray(res.pages) && res.pages.length) {
          enterDraftPreviewPdfMode(res);
        }
        showToast(`👁 个人草稿预览编译成功 (${((res.elapsed_ms || 0) / 1000).toFixed(1)}s · 公共 PDF 未受影响)`);
      } catch (e) {
        showToast('个人草稿预览异常: ' + (e?.message || e));
      } finally {
        texCompiling = false;
        setTimeout(() => liveDot.classList.remove('updating'), 350);
        updateTexStatusHeader();
      }
    }

    function enterDraftPreviewPdfMode(info) {
      if (!info || !Array.isArray(info.pages) || !info.pages.length) return;
      const anchor = captureViewerScrollAnchor();
      const prevPg = (diffPdfState && diffPdfState.prevPage) ? diffPdfState.prevPage : (anchor.page || currentPage || 1);
      const lockSeq = ++viewerScrollLockSeq;
      diffPdfState = { ...info, active: true, isDraftPreview: true, prevPage: prevPg };
      suppressAutoFollowBriefly(900);
      if (diffPdfBanner && diffPdfBannerText) {
        diffPdfBannerText.textContent = `📝 个人草稿预览 PDF (${info.page_count || info.pages.length} 页 · ${info.sandbox_mode || 'local'} 沙箱 · 不影响公共稿)`;
        diffPdfBanner.classList.add('open');
      }
      if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
      if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
      if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '📄 切回公共 PDF';
      const w = computePageWidth(anchor ? anchor.pageWidth : 0);
      fileSwitchEpoch += 1;
      if (textAbortCtrl) {
        try { textAbortCtrl.abort(); } catch (_) {}
        textAbortCtrl = null;
      }
      const epoch = fileSwitchEpoch;
      revokeAllBlobUrls();
      pageCountEl.textContent = info.pages.length;
      pageInput.max = info.pages.length;
      const cards = [];
      const frag = document.createDocumentFragment();
      info.pages.forEach((p, i) => {
        const pw = (Number(p.w) > 0) ? Number(p.w) : 612;
        const ph = (Number(p.h) > 0) ? Number(p.h) : 792;
        const card = document.createElement('div');
        card.className = 'page-card';
        card.dataset.page = String(i + 1);
        card.dataset.pw = String(pw);
        card.dataset.ph = String(ph);
        card.style.width = w + 'px';
        card.style.setProperty('--page-scale', (w / pw).toFixed(5));
        card.style.aspectRatio = `${pw} / ${ph}`;
        const img = document.createElement('img');
        img.draggable = false;
        img.alt = `Draft Preview Page ${i + 1}`;
        const overlay = document.createElement('div');
        overlay.className = 'page-overlay';
        const badge = document.createElement('div');
        badge.className = 'page-badge';
        badge.textContent = `DRAFT ${i + 1} / ${info.pages.length}`;
        card.appendChild(img);
        card.appendChild(overlay);
        card.appendChild(badge);
        card.dataset.previewUrl = `${collabState.apiBase}/draft_preview/page/${i}.svg?user=${encodeURIComponent(collabState.user)}&v=${encodeURIComponent(info.preview_mtime || Date.now())}`;
        frag.appendChild(card);
        cards.push(card);
      });
      lastAppliedPageWidth = w;
      syncZoomToolbarUi();
      if (typeof viewerInner.replaceChildren === 'function') {
        viewerInner.replaceChildren(frag);
      } else {
        viewerInner.textContent = '';
        viewerInner.appendChild(frag);
      }
      if (isViewerLayoutVisible() && cardsNeedZoomSync()) {
        applyZoom({ preserveScroll: false, skipIfHidden: true });
      }
      const restoredPg = restoreViewerScrollAnchor(anchor);
      observeCollabPreviewCards(cards, epoch, restoredPg);
      if (!isViewerLayoutVisible()) {
        pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
      } else {
        pendingViewportRestore = null;
        requestAnimationFrame(() => {
          if (epoch === fileSwitchEpoch && lockSeq === viewerScrollLockSeq) {
            if (!isViewerLayoutVisible()) {
              pendingViewportRestore = { anchor, epoch, lockSeq, preserveScroll: true };
              return;
            }
            if (cardsNeedZoomSync()) {
              applyZoom({ preserveScroll: false, skipIfHidden: true });
            }
            restoreViewerScrollAnchor(anchor);
            lastKnownViewportAnchor = captureViewerScrollAnchor();
          }
        });
      }
    }

    async function collabMergeCommitDraft() {
      if (!texTextarea) return;
      try {
        // Save latest draft text first unless user is submitting resolved conflict text
        if (!collabState.draftHasConflict) {
          await collabDraftApi({ action: 'save', content: texTextarea.value });
        }
        const payload = collabState.draftHasConflict
          ? {
              action: 'commit',
              merged_content: texTextarea.value,
              ...(Number.isInteger(collabState.draftConflictRev) ? { expected_rev: collabState.draftConflictRev } : {}),
            }
          : { action: 'commit' };
        const res = await collabDraftApi(payload);
        if (res && res.hasConflicts) {
          collabState.draftHasConflict = true;
          if (typeof res.merged === 'string') {
            if (res.sharedRev !== undefined && Number.isInteger(Number(res.sharedRev))) {
              collabState.draftConflictRev = Number(res.sharedRev);
            }
            texTextarea.value = res.merged;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          }
          collabUpdateUi();
          showToast(res.error || '存在三路合并冲突，请先清理冲突标记后再点击合并提交');
          return;
        }
        if (!res || !res.ok) {
          showToast('合并提交失败: ' + (res?.error || 'unknown'));
          return;
        }
        collabState.draftHasConflict = false;
        collabState.draftConflictRev = null;
        collabState.draftBehindBy = 0;
        collabState.rev = res.rev;
        collabState.syncedText = res.content || texTextarea.value;
        collabState.mode = 'live';
        texTextarea.value = collabState.syncedText;
        texDirty = false;
        scheduleRenderTexGutter(60);
        scheduleRenderTexHighlight(20);
        if (diffPdfState && diffPdfState.isDraftPreview) exitDiffPdfMode();
        collabScheduleCursorBroadcast();
        collabUpdateUi();
        showToast(`✅ 个人草稿已三路合并提交至公共稿 (rev ${res.rev})，全员已自动同步`);
      } catch (e) {
        showToast('合并提交异常: ' + (e?.message || e));
      }
    }

    async function collabDiscardDraft() {
      try {
        await collabDraftApi({ action: 'discard' });
        collabState.draftHasConflict = false;
        collabState.draftConflictRev = null;
        collabState.draftBehindBy = 0;
        texDirty = false;
        if (diffPdfState && diffPdfState.isDraftPreview) exitDiffPdfMode();
        await collabSetMode('live', { skipDirtyPrompt: true });
        showToast('已放弃当前文件的个人草稿');
      } catch (e) {
        showToast('放弃草稿失败: ' + (e?.message || e));
      }
    }

    function disconnectCollabRoom(manual = true, opts = {}) {
      const wasDraft = collabState.mode === 'draft';
      const wasRemote = Boolean(collabState.remoteRpcUrl);
      const reloadIfDraft = !opts || opts.reloadIfDraft !== false;
      const clearCreds = Boolean(manual || (opts && opts.clearCredentials));
      collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
      collabState.roomSessionSeq = (collabState.roomSessionSeq || 0) + 1;
      collabState.manualDisconnect = manual;
      collabState.relayWakePoll = null;
      collabState.relaySilentReconnect = false;
      collabState.wsSilentReconnect = false;
      if (clearCreds) {
        collabState.relayReconnectAttempt = 0;
        collabState.relayReconnectToastShown = false;
        collabState.wsReconnectAttempt = 0;
        collabState.wsReconnectToastShown = false;
        collabState.wsLastActivityAt = 0;
      }
      if (manual) {
        if (collabState.sessionHeartbeatTimer) {
          clearInterval(collabState.sessionHeartbeatTimer);
          collabState.sessionHeartbeatTimer = null;
        }
      }
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (collabState.reconnectTimer) {
        clearTimeout(collabState.reconnectTimer);
        collabState.reconnectTimer = null;
      }
      if (collabState.relayPollTimer) {
        clearTimeout(collabState.relayPollTimer);
        collabState.relayPollTimer = null;
      }
      if (collabState.transport === 'relay' && collabState.clientId && collabState.apiBase) {
        const oldCid = collabState.clientId;
        const oldSecret = collabState.relaySecret || '';
        const oldApi = collabState.apiBase;
        collabProxyRequest(oldApi + '/relay', {
          method: 'POST',
          payload: { action: 'disconnect', clientId: oldCid, relaySecret: oldSecret },
          timeout: 5,
        }).catch(() => {});
      }
      if (collabState.ws) {
        try { collabState.ws.close(1000, 'user disconnect'); } catch (_) {}
        collabState.ws = null;
      }
      collabState.clientId = '';
      collabState.relaySecret = '';
      collabState.hostKey = '';
      collabState.transport = 'ws';
      collabState.relayOutbox = [];
      collabState.relaySending = false;
      collabState.connected = false;
      collabState.connecting = false;
      collabState.members = [];
      collabState.inFlight = null;
      collabState.fileReady = false;
      collabState.file = '';
      collabState.rev = 0;
      collabState.syncedText = '';
      if (clearCreds) {
        collabState.token = '';
        collabState.wsUrl = '';
        collabState.apiBase = '';
        collabState.roomId = '';
        collabState.roomTitle = '';
        collabState.inviteLinks = {};
      }
      if (manual) {
        collabState.mode = 'live';
        collabState.draftHasConflict = false;
        collabState.draftConflictRev = null;
        collabState.draftBehindBy = 0;
      }
      collabUpdateUi();
      // Only reload shared live disk content on EXPLICIT manual local disconnect;
      // NEVER wipe unsaved Personal Draft edits during transient WS auto-reconnects (manual=false)
      // or when tearing down a remote guest proxy that is about to switch back to local workspace!
      if (manual && wasDraft && reloadIfDraft && !wasRemote && currentTex && currentTex.available) {
        texDirty = false;
        loadTex(true, false);
      }
    }

    function collabHandleServerMsg(msg) {
      const type = msg && msg.type;
      if (type === 'welcome') {
        collabState.clientId = msg.clientId || '';
        collabState.hostKey = msg.hostKey ? String(msg.hostKey) : '';
        collabState.roomId = msg.roomId || collabState.roomId;
        collabState.roomTitle = msg.roomTitle || collabState.roomTitle;
        collabState.role = msg.role || collabState.role;
        collabState.color = msg.color || collabState.color;
        collabState.sandboxMode = msg.sandboxMode || collabState.sandboxMode;
        collabState.members = Array.isArray(msg.members) ? msg.members : [];
        if (msg.inviteLinks && !(typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running && lanRoomState.links_by_ip)) {
          collabState.inviteLinks = msg.inviteLinks;
        }
        if (msg.edits) applyAuthorEditsPayload(msg.edits);
        if (commentAuthorInput && collabState.user && collabState.user !== 'Collaborator' && !safeStorageGet('paper_comment_author', '')) {
          commentAuthorInput.value = collabState.user;
        }
        collabUpdateUi();
        if (currentTex && currentTex.available) collabJoinActiveFile();
      } else if (type === 'presence') {
        collabState.members = Array.isArray(msg.members) ? msg.members : [];
        collabUpdateUi();
      } else if (type === 'doc_init') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || 0;
        collabState.syncedText = String(msg.content ?? '');
        collabState.fileReady = true;
        collabState.inFlight = null;
        if (msg.mtime && currentTex && (currentTex.tex_rel || currentTex.tex) === msg.file) {
          currentTex.mtime = Number(msg.mtime);
        }
        if (collabState.mode === 'live' && texTextarea && texTextarea.value.replace(/\r\n/g, '\n') !== collabState.syncedText) {
          collabState.applyingRemote = true;
          try {
            texTextarea.value = collabState.syncedText;
            texDirty = false;
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          } finally {
            collabState.applyingRemote = false;
          }
        }
        collabState.draftBehindBy = (msg.draft && msg.draft.hasDraft) ? (msg.draft.behindBy || 0) : 0;
        collabUpdateUi();
      } else if (type === 'ack') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || collabState.rev;
        if (collabState.inFlight && (msg.seq === null || msg.seq === collabState.inFlight.seq)) {
          collabState.syncedText = collabState.inFlight.afterText;
          collabState.inFlight = null;
          collabPumpLocalOps();
        }
        if (
          collabState.mode === 'live'
          && !collabState.inFlight
          && texTextarea
          && texTextarea.value.replace(/\r\n/g, '\n') === collabState.syncedText
        ) {
          texDirty = false;
          texConflictPending = false;
          updateTexStatusHeader();
        }
        collabUpdateUi();
      } else if (type === 'flushed') {
        if (msg.mtime && currentTex && (!msg.file || msg.file === '*' || (currentTex.tex_rel || currentTex.tex) === msg.file)) {
          currentTex.mtime = Number(msg.mtime);
          if (currentMeta) currentMeta.tex_mtime = Number(msg.mtime);
        }
      } else if (type === 'op') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || collabState.rev;
        if (Array.isArray(msg.op)) {
          collabApplyRemoteOpToEditor(msg.op);
        }
        if (collabState.mode === 'draft') {
          collabState.draftBehindBy += 1;
        }
        collabUpdateUi();
      } else if (type === 'doc_sync') {
        if (msg.file !== collabState.file) return;
        collabState.rev = Number(msg.rev) || collabState.rev;
        collabState.syncedText = String(msg.content ?? '');
        collabState.fileReady = true;
        collabState.inFlight = null;
        if (msg.mtime && currentTex && (currentTex.tex_rel || currentTex.tex) === msg.file) {
          currentTex.mtime = Number(msg.mtime);
          if (currentMeta) currentMeta.tex_mtime = Number(msg.mtime);
        }
        if (collabState.mode === 'live' && texTextarea) {
          const oldScroll = texTextarea.scrollTop;
          collabState.applyingRemote = true;
          try {
            texTextarea.value = collabState.syncedText;
            texTextarea.scrollTop = oldScroll;
            texDirty = false;
            texConflictPending = false;
            updateTexStatusHeader();
            scheduleRenderTexGutter(60);
            scheduleRenderTexHighlight(20);
          } finally {
            collabState.applyingRemote = false;
          }
          if (msg.reason) showToast(`🔄 ${msg.reason}（已同步 rev ${collabState.rev}）`);
        } else if (collabState.mode === 'draft') {
          collabState.draftBehindBy += 1;
        }
        collabUpdateUi();
      } else if (type === 'comments_updated') {
        if (typeof loadComments === 'function') loadComments(true);
      } else if (type === 'edits_updated') {
        if (msg.edits && authorEditsState.source !== 'git_blame') {
          applyAuthorEditsPayload(msg.edits);
        }
      } else if (type === 'pdf_updated') {
        if (msg.byClientId && collabState.clientId && msg.byClientId === collabState.clientId) {
          return;
        }
        if (diffPdfState && diffPdfState.active && diffPdfState.isUserBuild) {
          if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '🔔 切回公共 PDF（已更新）';
          showToast(`🔔 ${msg.by || '协作者'} 已发布最新公共 PDF（你当前在个人独立编译视图，不受打断）`);
        } else if (!diffPdfState || !diffPdfState.active) {
          loadMeta(true, true);
          loadZh(true);
          showToast(`📄 ${msg.by || '协作者'} 已更新公共 PDF，左侧画面已自动刷新`);
        }
      } else if (type === 'resync_required') {
        if (!msg.file || msg.file === collabState.file) {
          collabState.inFlight = null;
          if (currentTex && currentTex.available) collabJoinActiveFile();
          showToast('🔄 协同通道消息队列已重置，正在重新同步最新文档…');
        }
      } else if (type === 'error' && msg.message) {
        showToast('协同提示: ' + msg.message);
      }
    }

    async function handleForcedCollabEjection(toastMsg) {
      const wasRemote = Boolean(collabState.remoteRpcUrl);
      const prevPdf = (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.pdfPath) || currentPdfPath || '';
      if (wasRemote) {
        leaveRemoteCollabForLocalSwitch({
          clearSaved: true,
          resetPaperState: true,
          oldWsKey: collabState.joinedWsKey || currentCollabWsKey(),
        });
      } else {
        if (diffPdfState && diffPdfState.active && (diffPdfState.isUserBuild || diffPdfState.isDraftPreview)) {
          exitDiffPdfMode();
        }
        disconnectCollabRoom(true, { reloadIfDraft: true });
        clearCollabSessionMeta({ isHost: true, pdfPath: prevPdf });
      }
      if (toastMsg) showToast(toastMsg);
      if (wasRemote && IS_MCP_APP && MCP_BRIDGE) {
        try {
          const wsArgs = (projectPickerState && Array.isArray(projectPickerState.workspaceUris) && projectPickerState.workspaceUris.length)
            ? { workspace_uris: projectPickerState.workspaceUris }
            : {};
          const sc = await MCP_BRIDGE.callTool('open_paper', wsArgs, 10);
          if (sc) await applyOpenPaperPayload(sc);
          else showEmptyGuide('');
        } catch (_) {
          showEmptyGuide('');
        }
      }
    }

    async function connectCollabViaRelay(expectedEpoch) {
      const epoch = Number.isFinite(expectedEpoch) ? expectedEpoch : (++collabState.connectEpoch);
      if (!collabState.apiBase) {
        collabState.connecting = false;
        collabUpdateUi();
        showToast('缺少协同房间 API 地址');
        return;
      }
      const reqApiBase = collabState.apiBase;
      const wasReconnecting = (collabState.relayReconnectAttempt || 0) > 0;
      const initialConnectHidden = Boolean(document.hidden);
      collabState.transport = 'relay';
      collabState.relayOutbox = [];
      collabState.relaySending = false;
      try {
        const res = await collabProxyRequest(reqApiBase + '/relay', {
          method: 'POST',
          payload: {
            action: 'connect',
            user: collabState.user,
            tabId: COLLAB_TAB_ID,
            deviceId: COLLAB_DEVICE_ID,
            hidden: initialConnectHidden,
          },
          timeout: 12,
        });
        if (epoch !== collabState.connectEpoch || collabState.manualDisconnect) {
          if (res && res.ok && res.clientId && reqApiBase) {
            collabProxyRequest(reqApiBase + '/relay', {
              method: 'POST',
              payload: { action: 'disconnect', clientId: res.clientId, relaySecret: res.relaySecret || '' },
              timeout: 5,
            }).catch(() => {});
          }
          return;
        }
        if (!res || !res.ok || !res.clientId) {
          if (res && res.status === 403) {
            handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
            return;
          }
          if (res && res.status === 404) {
            handleForcedCollabEjection('该协同房间未开启或已被房主关闭（HTTP 404）');
            return;
          }
          if (!collabState.manualDisconnect) {
            scheduleRelayReconnect('协同通道暂时不可达，正在后台自动重连…');
            return;
          }
          collabState.connecting = false;
          collabState.connected = false;
          collabUpdateUi();
          showToast('安全中继接入失败: ' + (res?.error || '房间未响应'));
          return;
        }
        const shouldAnnounceReconnect = Boolean(collabState.relayReconnectToastShown);
        collabState.connecting = false;
        collabState.connected = true;
        collabState.relayReconnectAttempt = 0;
        collabState.relaySilentReconnect = false;
        collabState.relayReconnectToastShown = false;
        collabState.clientId = res.clientId;
        collabState.relaySecret = String(res.relaySecret || '');
        if (Array.isArray(res.messages)) {
          for (const m of res.messages) collabHandleServerMsg(m);
        }
        collabUpdateUi();
        if (currentTex && currentTex.available) collabJoinActiveFile();
        if (wasReconnecting) {
          if (shouldAnnounceReconnect) {
            showToast('✅ 已自动重连至协同房间');
          }
          if (IS_MCP_APP && MCP_BRIDGE && collabState.remoteRpcUrl && !currentPdfPath) {
            MCP_BRIDGE.callTool('open_paper', {}, 10).then((sc) => {
              if (sc) applyOpenPaperPayload(sc);
            }).catch(() => {});
          }
        }

        let consecutiveFails = 0;
        let lastRelayPollAt = Date.now();
        let lastReportedHidden = initialConnectHidden;
        const HIDDEN_KEEPALIVE_MS = 20000;
        const scheduleRelayPoll = (delayMs) => {
          if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
          if (collabState.relayPollTimer) {
            clearTimeout(collabState.relayPollTimer);
            collabState.relayPollTimer = null;
          }
          collabState.relayPollTimer = setTimeout(async () => {
            collabState.relayPollTimer = null;
            if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
            const nowMs = Date.now();
            const isHiddenNow = Boolean(document.hidden);
            if (isHiddenNow && lastReportedHidden && (nowMs - lastRelayPollAt) < HIDDEN_KEEPALIVE_MS) {
              scheduleRelayPoll(Math.min(5000, Math.max(1200, HIDDEN_KEEPALIVE_MS - (nowMs - lastRelayPollAt))));
              return;
            }
            const t0 = Date.now();
            lastRelayPollAt = t0;
            try {
              const p = await collabProxyRequest(collabState.apiBase + '/relay', {
                method: 'POST',
                payload: { action: 'poll', clientId: collabState.clientId, relaySecret: collabState.relaySecret || '', hidden: isHiddenNow },
                timeout: 12,
              });
              if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
              if (p && p.expired) {
                scheduleRelayReconnect('协同会话已过期，正在自动重连…', 250, { silent: true });
                return;
              }
              if (p && p.status === 403) {
                handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
                return;
              }
              if (p && p.status === 404 && !p.expired) {
                handleForcedCollabEjection('该协同房间已关闭（HTTP 404）');
                return;
              }
              if (p && p.ok === false && !Array.isArray(p.messages)) {
                consecutiveFails += 1;
              } else {
                consecutiveFails = 0;
                lastReportedHidden = isHiddenNow;
                if (p && Array.isArray(p.messages)) {
                  for (const m of p.messages) collabHandleServerMsg(m);
                }
              }
            } catch (_) {
              if (epoch !== collabState.connectEpoch) return;
              consecutiveFails += 1;
            }
            if (epoch !== collabState.connectEpoch) return;
            if (consecutiveFails >= 6) {
              scheduleRelayReconnect('与房主通道暂时超时，正在自动重连…');
              return;
            }
            const rtt = Date.now() - t0;
            const nextDelay = document.hidden
              ? 5000
              : (consecutiveFails > 0
                ? 1800
                : (rtt > 350 ? Math.min(2200, Math.max(1200, Math.round(rtt * 1.5))) : 500));
            scheduleRelayPoll(nextDelay);
          }, delayMs);
        };
        collabState.relayWakePoll = () => {
          if (epoch !== collabState.connectEpoch || !collabState.connected || collabState.transport !== 'relay') return;
          if (collabState.relayPollTimer) {
            scheduleRelayPoll(50);
          }
        };
        scheduleRelayPoll(500);
      } catch (err) {
        if (epoch !== collabState.connectEpoch) return;
        if (!collabState.manualDisconnect) {
          scheduleRelayReconnect('协同连接中断，正在自动重连…');
          return;
        }
        collabState.connecting = false;
        collabState.connected = false;
        collabUpdateUi();
        showToast('安全中继连接失败: ' + (err?.message || err));
      }
    }

    function scheduleWsReconnect({ silent = false, immediate = false } = {}) {
      if (collabState.manualDisconnect) return;
      if (!collabState.wsUrl || !collabState.token) return;
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (collabState.reconnectTimer) {
        clearTimeout(collabState.reconnectTimer);
        collabState.reconnectTimer = null;
      }
      collabState.connected = false;
      collabState.connecting = true;
      collabState.inFlight = null;
      const attempt = (collabState.wsReconnectAttempt || 0) + 1;
      collabState.wsReconnectAttempt = attempt;
      const isSilent = Boolean(attempt <= 2 || silent);
      collabState.wsSilentReconnect = isSilent;
      const MAX_WS_RETRIES = 36;
      if (attempt > MAX_WS_RETRIES) {
        collabState.connecting = false;
        collabState.wsSilentReconnect = false;
        collabState.wsReconnectToastShown = false;
        collabUpdateUi();
        showToast('⚠ 协同房间长时间无响应，已暂停自动重连（点击 🌐 协同 可随时重新接入）');
        return;
      }
      collabUpdateUi();
      if (!isSilent && !collabState.wsReconnectToastShown) {
        collabState.wsReconnectToastShown = true;
        showToast('🔄 协同连接短暂波动，正在后台自动重连…');
      }
      // On 2nd failure (and every 5th thereafter), probe /api/room to detect explicit 403/404 immediately.
      // Guard against roomSessionSeq + token/apiBase (not connectEpoch) so slow Tailscale probes (>1.5s) are never dropped by retry ticks.
      if ((attempt === 2 || attempt % 5 === 0) && collabState.apiBase) {
        const probeSessionSeq = collabState.roomSessionSeq;
        const probeToken = collabState.token;
        const probeApiBase = collabState.apiBase;
        collabProxyRequest(probeApiBase + '/room', { method: 'GET', timeout: 6 })
          .then((probe) => {
            if (
              probeSessionSeq !== collabState.roomSessionSeq
              || probeToken !== collabState.token
              || probeApiBase !== collabState.apiBase
              || collabState.manualDisconnect
              || collabState.connected
            ) return;
            if (probe && probe.status === 403) {
              handleForcedCollabEjection('协同房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
            } else if (probe && probe.status === 404) {
              handleForcedCollabEjection('房主已关闭该协同房间（HTTP 404）');
            }
          })
          .catch(() => {});
      }
      const backoffSteps = [800, 1500, 2500, 4000, 6000, 8000];
      const delay = immediate ? 150 : backoffSteps[Math.min(attempt - 1, backoffSteps.length - 1)];
      collabState.reconnectTimer = setTimeout(() => {
        collabState.reconnectTimer = null;
        if (collabState.manualDisconnect || collabState.connected) return;
        collabState.connectEpoch = (collabState.connectEpoch || 0) + 1;
        openCollabWebSocket(collabState.connectEpoch, { isReconnect: true });
      }, delay);
    }

    function openCollabWebSocket(expectedEpoch, { isReconnect = false } = {}) {
      const epoch = Number.isFinite(expectedEpoch) ? expectedEpoch : (++collabState.connectEpoch);
      if (!collabState.wsUrl || !collabState.token || collabState.manualDisconnect) return;
      if (collabState.wsPingTimer) {
        clearInterval(collabState.wsPingTimer);
        collabState.wsPingTimer = null;
      }
      if (collabState.ws) {
        const oldWs = collabState.ws;
        collabState.ws = null;
        try { oldWs.close(1000, 'reconnecting'); } catch (_) {}
      }
      const sep = collabState.wsUrl.includes('?') ? '&' : '?';
      const fullWs = `${collabState.wsUrl}${sep}token=${encodeURIComponent(collabState.token)}&user=${encodeURIComponent(collabState.user)}&tabId=${encodeURIComponent(COLLAB_TAB_ID)}&deviceId=${encodeURIComponent(COLLAB_DEVICE_ID)}`;
      let ws;
      try {
        ws = new WebSocket(fullWs);
      } catch (err) {
        if (!isReconnect && IS_MCP_APP && MCP_BRIDGE && collabState.apiBase) {
          connectCollabViaRelay(epoch);
          return;
        }
        scheduleWsReconnect();
        return;
      }
      collabState.transport = 'ws';
      collabState.ws = ws;
      let everOpened = false;

      ws.onopen = () => {
        if (collabState.ws !== ws || epoch !== collabState.connectEpoch) {
          try { ws.close(1000, 'superseded'); } catch (_) {}
          return;
        }
        everOpened = true;
        const shouldAnnounce = Boolean(isReconnect && collabState.wsReconnectToastShown);
        collabState.connecting = false;
        collabState.connected = true;
        collabState.wsReconnectAttempt = 0;
        collabState.wsSilentReconnect = false;
        collabState.wsReconnectToastShown = false;
        collabState.wsLastActivityAt = Date.now();
        collabUpdateUi();
        if (currentTex && currentTex.available) {
          collabJoinActiveFile();
        }
        if (shouldAnnounce) {
          showToast('✅ 已自动重连至协同房间');
        }
        const pingTimer = setInterval(() => {
          if (collabState.ws !== ws || epoch !== collabState.connectEpoch) {
            clearInterval(pingTimer);
            if (collabState.wsPingTimer === pingTimer) collabState.wsPingTimer = null;
            return;
          }
          if (ws.readyState !== WebSocket.OPEN) return;
          const idleMs = Date.now() - (collabState.wsLastActivityAt || 0);
          if (collabState.wsLastActivityAt && idleMs > 85000) {
            clearInterval(pingTimer);
            if (collabState.wsPingTimer === pingTimer) collabState.wsPingTimer = null;
            forceTearDownStaleWs(ws, 'ping timeout');
            return;
          }
          try {
            ws.send(JSON.stringify({ type: 'ping', ts: Date.now() }));
          } catch (_) {}
        }, 20000);
        collabState.wsPingTimer = pingTimer;
      };

      ws.onmessage = (ev) => {
        if (collabState.ws !== ws || epoch !== collabState.connectEpoch) return;
        collabState.wsLastActivityAt = Date.now();
        let msg;
        try { msg = JSON.parse(String(ev.data || '')); } catch (_) { return; }
        if (msg && msg.type === 'pong') return;
        collabHandleServerMsg(msg);
      };

      ws.onclose = (ev) => {
        if (collabState.ws !== ws) return;
        if (collabState.wsPingTimer) {
          clearInterval(collabState.wsPingTimer);
          collabState.wsPingTimer = null;
        }
        collabState.ws = null;
        collabState.connected = false;
        collabState.inFlight = null;
        const closeReason = String((ev && ev.reason) || '').toLowerCase();
        if (ev && ev.code === 1000 && closeReason.includes('room closed')) {
          handleForcedCollabEjection('房主已关闭该协同房间');
          return;
        }
        if (ev && ev.code === 1000 && closeReason.includes('token rotated')) {
          handleForcedCollabEjection('房主已重置协同链接，请向房主重新获取最新邀请链接');
          return;
        }
        if (ev && ev.code === 4000 && closeReason.includes('replaced')) {
          collabState.connecting = false;
          collabState.wsSilentReconnect = false;
          collabUpdateUi();
          return;
        }
        const isDirectGuestPage = Boolean(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl);
        if (!everOpened && !isReconnect && !collabState.manualDisconnect && !isDirectGuestPage && IS_MCP_APP && MCP_BRIDGE && collabState.apiBase) {
          collabState.connecting = true;
          collabUpdateUi();
          connectCollabViaRelay(epoch);
          return;
        }
        if (!collabState.manualDisconnect && collabState.wsUrl && collabState.token) {
          scheduleWsReconnect();
        } else {
          collabState.connecting = false;
          collabState.wsSilentReconnect = false;
          collabUpdateUi();
        }
      };
    }

    function connectCollabRoom(cfg) {
      if (!cfg || !cfg.wsUrl || !cfg.token) return;
      if (typeof collabUnloadSent !== 'undefined') collabUnloadSent = false;
      disconnectCollabRoom(false);
      const epoch = collabState.connectEpoch;
      collabState.manualDisconnect = false;
      collabState.relayReconnectAttempt = 0;
      collabState.relaySilentReconnect = false;
      collabState.relayReconnectToastShown = false;
      collabState.wsReconnectAttempt = 0;
      collabState.wsSilentReconnect = false;
      collabState.wsReconnectToastShown = false;
      collabState.wsLastActivityAt = 0;
      collabState.connecting = true;
      collabState.roomId = cfg.roomId || '';
      collabState.roomTitle = cfg.roomTitle || cfg.roomId || '';
      collabState.role = cfg.role || 'viewer';
      collabState.token = cfg.token;
      collabState.wsUrl = cfg.wsUrl;
      collabState.apiBase = cfg.apiBase || '';
      collabState.sandboxMode = cfg.sandboxMode || 'local';
      collabState.inviteLinks = cfg.inviteLinks || {};
      if (cfg.user) collabState.user = cfg.user;
      collabUpdateUi();

      // In HTTPS webviews (like Antigravity Sidecar), browsers block ws:// Mixed Content.
      // Automatically switch to the HTTPS-safe MCP HTTP relay channel with zero cert friction!
      if (collabNeedsHttpRelay(cfg.wsUrl) && collabState.apiBase) {
        connectCollabViaRelay(epoch);
        return;
      }
      openCollabWebSocket(epoch, { isReconnect: false });
    }

    if (collabMenuBtn && collabPopover) {
      collabMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (gitPopover) gitPopover.classList.remove('open');
        if (lockPopover) lockPopover.classList.remove('open');
        closeUpdPopoverIfOpen();
        const opening = !collabPopover.classList.contains('open');
        collabPopover.classList.toggle('open', opening);
        if (opening) {
          collabUpdateUi();
          if (typeof refreshLanRoomStatus === 'function') refreshLanRoomStatus();
          positionPopoverBelow(collabMenuBtn, collabPopover);
        }
      };
      collabPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => collabPopover.classList.remove('open'));
    }
    if (collabModeLiveBtn) collabModeLiveBtn.onclick = () => collabSetMode('live');
    if (collabModeDraftBtn) collabModeDraftBtn.onclick = () => collabSetMode('draft');
    if (collabDraftSaveBtn) collabDraftSaveBtn.onclick = () => collabSaveDraft();
    if (collabDraftPreviewBtn) collabDraftPreviewBtn.onclick = () => collabCompileDraftPreview();
    if (collabDraftMergeBtn) collabDraftMergeBtn.onclick = () => collabMergeCommitDraft();
    if (collabDraftDiscardBtn) collabDraftDiscardBtn.onclick = () => collabDiscardDraft();
    if (texDraftQuickPreviewBtn) texDraftQuickPreviewBtn.onclick = () => collabCompileDraftPreview();
    if (texDraftQuickMergeBtn) texDraftQuickMergeBtn.onclick = () => collabMergeCommitDraft();
    if (collabDisconnectBtn) {
      collabDisconnectBtn.onclick = async () => {
        const wasRemote = Boolean(collabState.remoteRpcUrl);
        const prevPdf = (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.pdfPath) || currentPdfPath || '';
        if (wasRemote) {
          leaveRemoteCollabForLocalSwitch({
            clearSaved: true,
            resetPaperState: true,
            oldWsKey: collabState.joinedWsKey || currentCollabWsKey(),
          });
        } else {
          if (diffPdfState && diffPdfState.active && (diffPdfState.isUserBuild || diffPdfState.isDraftPreview)) {
            exitDiffPdfMode();
          }
          uninstallRemoteRoomRpcProxy();
          disconnectCollabRoom(true, { reloadIfDraft: true });
          clearCollabSessionMeta({ isHost: true, pdfPath: prevPdf });
        }
        if (wasRemote && IS_MCP_APP && MCP_BRIDGE) {
          try {
            const wsArgs = (projectPickerState && Array.isArray(projectPickerState.workspaceUris) && projectPickerState.workspaceUris.length)
              ? { workspace_uris: projectPickerState.workspaceUris }
              : {};
            const sc = await MCP_BRIDGE.callTool('open_paper', wsArgs, 10);
            if (sc) await applyOpenPaperPayload(sc);
            else showEmptyGuide('');
          } catch (_) {
            showEmptyGuide('');
          }
          showToast('已断开多人协同房间，已切回本地工作区');
        } else {
          showToast('已断开多人协同房间');
        }
      };
    }
    if (collabNickInput) {
      collabNickInput.addEventListener('change', () => {
        const v = collabNickInput.value.trim();
        if (!v) return;
        if (typeof collabIsDraftMode === 'function' && collabIsDraftMode() && texDirty) {
          collabNickInput.value = collabState.user;
          showToast('当前有未保存个人草稿，请先保存或提交草稿后再修改协作昵称');
          return;
        }
        collabState.user = v.slice(0, 40);
        safeStorageSet('chengmen_collab_nick', collabState.user);
        if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
        collabScheduleCursorBroadcast();
      });
    }

    // Remote Room RPC Proxy: allows an Antigravity Sidecar joining a host's LAN room
    // to automatically load the host's PDF, Chinese companion, .tex tree & compile
    // directly inside the Sidecar with ZERO git clone!
    let _origLocalCallTool = null;
    const _LOCAL_ONLY_TOOLS = new Set(['app_lan_room', 'app_collab_proxy', 'app_get_state', 'app_save_state', 'app_list_projects', 'app_updater', 'app_copy_clipboard']);

    function uninstallRemoteRoomRpcProxy() {
      if (MCP_BRIDGE && _origLocalCallTool) {
        MCP_BRIDGE.callTool = _origLocalCallTool;
      }
      collabState.remoteRpcUrl = '';
      if (typeof window !== 'undefined') window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__ = false;
      if (MCP_BRIDGE && typeof MCP_BRIDGE.setRemoteCollabActive === 'function') {
        MCP_BRIDGE.setRemoteCollabActive(false);
      }
    }

    function leaveRemoteCollabForLocalSwitch({ clearSaved = true, resetPaperState = false, oldWsKey = '' } = {}) {
      if (typeof collabState === 'undefined' || !collabState) return false;
      if (!collabState.remoteRpcUrl) return false;
      const prevJoinedWs = normalizeCollabWsKey(oldWsKey || collabState.joinedWsKey || currentCollabWsKey() || 'default');
      // Uninstall remote RPC proxy FIRST so subsequent local MCP calls always target the local server.
      uninstallRemoteRoomRpcProxy();
      disconnectCollabRoom(true, { reloadIfDraft: false });
      collabState.joinedWsKey = '';
      _collabAutoRestoreDone = true;
      if (collabPopover) collabPopover.classList.remove('open');
      try {
        window.sessionStorage.removeItem(COLLAB_SESSION_STORAGE_KEY);
      } catch (_) {}
      if (clearSaved) {
        clearCollabSessionMeta({ isHost: false, wsKey: prevJoinedWs });
      }
      if (diffPdfState && diffPdfState.active) {
        diffPdfState = null;
        if (diffPdfBanner) diffPdfBanner.classList.remove('open');
        if (publishSharedPdfBtn) publishSharedPdfBtn.style.display = 'none';
        if (cleanCacheRecompileBtn) cleanCacheRecompileBtn.style.display = 'none';
        if (exitDiffPdfBtn) exitDiffPdfBtn.textContent = '✕ 返回原论文 PDF';
      }
      if (typeof resetAuthorEditsForPaperSwitch === 'function') {
        resetAuthorEditsForPaperSwitch();
      }
      if (resetPaperState) {
        fileSwitchEpoch += 1;
        if (metaAbortCtrl) metaAbortCtrl.abort();
        if (zhAbortCtrl) zhAbortCtrl.abort();
        if (textAbortCtrl) textAbortCtrl.abort();
        currentPdfPath = '';
        currentPaperDir = '';
        currentZhPath = '';
        currentTexPath = '';
        currentTexUri = '';
        currentFile = '';
        currentMeta = null;
        currentZh = null;
        currentTex = null;
        texDirty = false;
        texConflictPending = false;
        if (typeof viewerInner !== 'undefined' && viewerInner) viewerInner.textContent = '';
        if (typeof zhList !== 'undefined' && zhList) zhList.textContent = '';
        if (typeof fileSelect !== 'undefined' && fileSelect) fileSelect.textContent = '';
        if (typeof pageCountEl !== 'undefined' && pageCountEl) pageCountEl.textContent = '0';
        if (typeof pageInput !== 'undefined' && pageInput) { pageInput.value = '1'; pageInput.max = 1; }
        if (typeof texTextarea !== 'undefined' && texTextarea) texTextarea.value = '';
        if (typeof guidePdfInput !== 'undefined' && guidePdfInput) guidePdfInput.value = '';
        if (typeof guideZhInput !== 'undefined' && guideZhInput) guideZhInput.value = '';
        projectPickerState.activeProjectName = '';
        projectPickerState.activeProjectRoot = '';
        updateProjectSwitchBtnLabel();
      }
      return true;
    }

    function installRemoteRoomRpcProxy(rpcUrl, token) {
      if (!IS_MCP_APP || !MCP_BRIDGE || typeof MCP_BRIDGE.callTool !== 'function') return false;
      if (!_origLocalCallTool) {
        _origLocalCallTool = MCP_BRIDGE.callTool.bind(MCP_BRIDGE);
      }
      collabState.remoteRpcUrl = rpcUrl;
      if (typeof window !== 'undefined') window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__ = true;
      if (MCP_BRIDGE && typeof MCP_BRIDGE.setRemoteCollabActive === 'function') {
        MCP_BRIDGE.setRemoteCollabActive(true);
      }
      MCP_BRIDGE.callTool = async (name, args = {}, priorityOrOpts = 0) => {
        const tname = String(name || '');
        if (_LOCAL_ONLY_TOOLS.has(tname)) {
          return await _origLocalCallTool(tname, args, priorityOrOpts);
        }
        const isLong = (
          tname === 'app_compile_tex'
          || tname === 'app_build_diff_pdf'
          || tname === 'app_git_sync'
          || tname === 'app_search_venue_refs'
          || tname === 'app_download_venue_ref'
        );
        const proxyRes = await _origLocalCallTool(
          'app_collab_proxy',
          {
            url: rpcUrl,
            method: 'POST',
            token,
            payload: {
              name: tname,
              user: collabState.user || undefined,
              arguments: args && typeof args === 'object' ? args : {},
            },
            timeout: isLong ? 115 : 30,
          },
          priorityOrOpts,
        );
        if (!proxyRes || typeof proxyRes !== 'object') {
          throw new Error('远端协同房间无响应');
        }
        if (proxyRes.ok === false) {
          const innerErr = proxyRes.data && typeof proxyRes.data === 'object' ? proxyRes.data.error : null;
          const emsg = proxyRes.error || innerErr || `远端协同请求失败 (HTTP ${proxyRes.status || 0})`;
          throw new Error(typeof emsg === 'string' ? emsg : (emsg.message || JSON.stringify(emsg)));
        }
        const rpcData = (proxyRes.data && typeof proxyRes.data === 'object' && Object.keys(proxyRes.data).length) ? proxyRes.data : proxyRes;
        if (!rpcData || typeof rpcData !== 'object') {
          throw new Error('远端协同房间无响应');
        }
        if (rpcData.error) {
          const emsg = typeof rpcData.error === 'string' ? rpcData.error : (rpcData.error.message || JSON.stringify(rpcData.error));
          throw new Error(emsg);
        }
        const result = rpcData.result || rpcData;
        if (result && result.isError) {
          const txt = Array.isArray(result.content)
            ? result.content.map((b) => (b && b.text) || '').join('\n').trim()
            : '远端工具返回错误';
          throw new Error(txt || '远端工具返回错误');
        }
        if (result && result.structuredContent !== undefined) return result.structuredContent;
        return result;
      };
      return true;
    }

    if (collabJoinBtn && collabJoinUrlInput) {
      collabJoinBtn.onclick = async () => {
        const rawUrl = collabJoinUrlInput.value.trim();
        if (!rawUrl) { showToast('请粘贴协作者邀请链接'); return; }
        let parsed;
        try { parsed = new URL(rawUrl); } catch (_) { showToast('链接格式不正确'); return; }
        if (parsed.protocol !== 'http:' && parsed.protocol !== 'https:') {
          showToast('仅支持 http:// 或 https:// 协同链接');
          return;
        }
        const m = parsed.pathname.match(/^\/r\/([^/]+)/);
        const tok = parsed.searchParams.get('token') || '';
        if (!m || !tok) {
          showToast('链接需包含 /r/<roomId>?token=<token>');
          return;
        }
        // In standalone browser HTTP mode, navigate straight to the full remote room page
        if (!IS_MCP_APP) {
          window.location.href = rawUrl;
          return;
        }
        const nick = (collabJoinNickInput && collabJoinNickInput.value.trim()) || collabState.user || 'Collaborator';
        collabState.user = nick.slice(0, 40);
        safeStorageSet('chengmen_collab_nick', collabState.user);
        if (collabNickInput) collabNickInput.value = collabState.user;
        const rid = decodeURIComponent(m[1]);
        const wsProto = parsed.protocol === 'https:' ? 'wss:' : 'ws:';
        const rpcUrl = `${parsed.origin}/r/${encodeURIComponent(rid)}/rpc`;
        const wsUrl = `${wsProto}//${parsed.host}/r/${encodeURIComponent(rid)}/ws`;
        const apiBase = `${parsed.origin}/r/${encodeURIComponent(rid)}/api`;

        await ensureWorkspaceUrisSeeded(350);
        const joinedWs = currentCollabWsKey();
        collabState.joinedWsKey = joinedWs;

        // Route all paper reading/editing/compile tools to the host's room so zero git clone is needed!
        installRemoteRoomRpcProxy(rpcUrl, tok);
        connectCollabRoom({
          roomId: rid,
          roomTitle: rid,
          token: tok,
          wsUrl,
          apiBase,
          user: collabState.user,
        });
        const joinSeq = collabState.roomSessionSeq;
        showToast('正在从房主加载论文 PDF 与中文对照...');
        try {
          const sc = await MCP_BRIDGE.callTool('open_paper', {}, 10);
          if (collabState.roomSessionSeq !== joinSeq || collabState.remoteRpcUrl !== rpcUrl) {
            return;
          }
          if (sc) {
            applyOpenPaperPayload(sc);
            const guestMeta = {
              isHost: false,
              roomId: rid,
              roomTitle: collabState.roomTitle || rid,
              token: tok,
              wsUrl,
              apiBase,
              rpcUrl,
              wsKey: joinedWs,
              user: collabState.user,
            };
            saveCollabSessionMeta(guestMeta);
            startCollabSessionHeartbeat(() => ({
              ...guestMeta,
              wsKey: collabState.joinedWsKey || joinedWs,
              roomTitle: collabState.roomTitle || guestMeta.roomTitle,
              user: collabState.user,
            }));
            if (collabPopover) collabPopover.classList.remove('open');
            showToast(`✅ 已接入房间 ${rid}，论文与中文对照已自动加载！`);
          }
        } catch (err) {
          if (collabState.roomSessionSeq !== joinSeq || collabState.remoteRpcUrl !== rpcUrl) {
            return;
          }
          uninstallRemoteRoomRpcProxy();
          disconnectCollabRoom(true, { reloadIfDraft: false });
          collabState.joinedWsKey = '';
          const rawMsg = String((err && err.message) || err || '');
          const low = rawMsg.toLowerCase();
          if (low.includes('403') || low.includes('forbidden') || low.includes('invalid or missing room token')) {
            showToast('房间令牌无效或已更新（HTTP 403），请向房主重新复制最新邀请链接');
          } else if (low.includes('404') || low.includes('not found')) {
            showToast('该协同房间未开启或已被房主关闭（HTTP 404）');
          } else {
            showToast('拉取房主论文失败: ' + rawMsg);
          }
        }
      };
    }

    // ---- One-Click Local LAN Collab Room Controller ----
    const collabLanBox = document.getElementById('collabLanBox');
    const collabLanStatus = document.getElementById('collabLanStatus');
    const collabLanPortInput = document.getElementById('collabLanPortInput');
    const collabLanStartBtn = document.getElementById('collabLanStartBtn');
    var collabLanAttachBtn = document.getElementById('collabLanAttachBtn');
    const collabLanStopBtn = document.getElementById('collabLanStopBtn');
    const collabLanActivePanel = document.getElementById('collabLanActivePanel');
    const collabLanIpSelect = document.getElementById('collabLanIpSelect');
    const collabLanEditorPreview = document.getElementById('collabLanEditorPreview');
    const collabLanOpenBrowserBtn = document.getElementById('collabLanOpenBrowserBtn');
    const collabLanRotateBtn = document.getElementById('collabLanRotateBtn');
    const collabLanFwBtn = document.getElementById('collabLanFwBtn');
    const collabLanOtherRoomsNote = document.getElementById('collabLanOtherRoomsNote');

    var lanRoomState = {
      running: false,
      serverRunning: false,
      busy: false,
      port: 8790,
      primaryIp: '',
      selectedIp: '',
      lanIps: [],
      links_by_ip: null,
      firewallCmd: '',
      roomId: '',
      pdfPath: '',
      sharedRooms: [],
      lastStatusPayload: null,
    };

    // Hide local LAN host panel when already browsing a remote collaborator room URL
    if (collabLanBox && window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) {
      collabLanBox.style.display = 'none';
    }

    async function callLanRoomApi(action, extra = {}) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) throw new Error('MCP bridge unavailable');
        return await MCP_BRIDGE.callTool(
          'app_lan_room',
          {
            action,
            port: extra.port !== undefined ? extra.port : undefined,
            host: extra.host || undefined,
            url: extra.url || undefined,
            pdf_path: extra.pdf_path || currentPdfPath || undefined,
            file: currentFile || undefined,
          },
          10,
        );
      }
      if (action === 'status') {
        const qs = currentFile ? ('?file=' + encodeURIComponent(currentFile)) : '';
        const resp = await fetch('/api/lan_room' + qs, { cache: 'no-store' });
        return await resp.json();
      }
      const resp = await fetch('/api/lan_room', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Viewer-Token': VIEWER_TOKEN,
        },
        body: JSON.stringify({
          action,
          file: currentFile || undefined,
          port: extra.port || 8790,
          host: extra.host || '0.0.0.0',
          url: extra.url || undefined,
        }),
      });
      return await resp.json();
    }

    function applyLanSelectedIpLinks() {
      if (!lanRoomState.running || !lanRoomState.links_by_ip) return;
      const ip = lanRoomState.selectedIp || lanRoomState.primaryIp || '127.0.0.1';
      const links = lanRoomState.links_by_ip[ip] || lanRoomState.links_by_ip[lanRoomState.primaryIp] || {};
      collabState.inviteLinks = links;
      if (collabLanEditorPreview) {
        collabLanEditorPreview.value = links.editor || links.viewer || '';
      }
      collabUpdateUi();
    }

    function renderLanRoomPanel() {
      if (!collabLanBox || (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl)) return;
      if (collabLanStatus) {
        collabLanStatus.textContent = lanRoomState.running
          ? `🟢 局域网房间已开 · 端口 ${lanRoomState.port}`
          : (lanRoomState.busy ? '⏳ 正在启动局域网房间...' : '🏠 局域网一键开房');
      }
      if (collabLanStartBtn) {
        collabLanStartBtn.style.display = lanRoomState.running ? 'none' : 'inline-flex';
        collabLanStartBtn.disabled = lanRoomState.busy;
      }
      if (collabLanAttachBtn) {
        const showAttach = Boolean(
          lanRoomState.running
          && !collabState.connected
          && !collabState.connecting
          && !collabState.remoteRpcUrl
        );
        collabLanAttachBtn.style.display = showAttach ? 'inline-flex' : 'none';
        collabLanAttachBtn.disabled = lanRoomState.busy;
      }
      if (collabLanStopBtn) {
        collabLanStopBtn.style.display = lanRoomState.running ? 'inline-flex' : 'none';
        collabLanStopBtn.disabled = lanRoomState.busy;
      }
      if (collabLanRotateBtn) {
        collabLanRotateBtn.disabled = lanRoomState.busy;
      }
      if (collabLanPortInput) {
        collabLanPortInput.style.display = lanRoomState.running ? 'none' : 'inline-block';
        collabLanPortInput.disabled = lanRoomState.busy;
      }
      if (collabLanActivePanel) {
        collabLanActivePanel.style.display = lanRoomState.running ? 'flex' : 'none';
      }
      if (collabLanOtherRoomsNote) {
        const curKey = normCollabPdfKey(currentPdfPath);
        const others = (Array.isArray(lanRoomState.sharedRooms) ? lanRoomState.sharedRooms : [])
          .filter(r => r && (!curKey || normCollabPdfKey(r.pdf_path) !== curKey));
        if (others.length > 0) {
          const names = others.map(r => r.pdf_name || r.room_id).join('、');
          collabLanOtherRoomsNote.textContent = `ℹ️ 后台另有 ${others.length} 篇论文共享中（端口 ${lanRoomState.port}）：${names}（各项目互不干扰）`;
          collabLanOtherRoomsNote.style.display = 'block';
        } else {
          collabLanOtherRoomsNote.textContent = '';
          collabLanOtherRoomsNote.style.display = 'none';
        }
      }
      if (lanRoomState.running && collabLanIpSelect) {
        collabLanIpSelect.textContent = '';
        const list = Array.isArray(lanRoomState.lanIps) && lanRoomState.lanIps.length
          ? lanRoomState.lanIps
          : [{ ip: lanRoomState.primaryIp || '127.0.0.1', label: '本机 (127.0.0.1)' }];
        for (const item of list) {
          const opt = document.createElement('option');
          opt.value = item.ip;
          opt.textContent = `${item.ip} · ${item.label || item.iface || 'LAN'}`;
          collabLanIpSelect.appendChild(opt);
        }
        if (lanRoomState.selectedIp && list.some((x) => x.ip === lanRoomState.selectedIp)) {
          collabLanIpSelect.value = lanRoomState.selectedIp;
        } else {
          lanRoomState.selectedIp = list[0].ip;
          collabLanIpSelect.value = lanRoomState.selectedIp;
        }
      }
      if (collabPopover && collabPopover.classList.contains('open') && collabMenuBtn) {
        positionPopoverBelow(collabMenuBtn, collabPopover);
      }
    }

    function applyLanStatusPayload(res) {
      lanRoomState.serverRunning = Boolean(res && (res.server_running || res.running));
      lanRoomState.sharedRooms = (res && Array.isArray(res.shared_rooms)) ? res.shared_rooms : [];
      if (res && res.port) lanRoomState.port = Number(res.port) || 8790;
      if (!res || !res.running) {
        lanRoomState.running = false;
        lanRoomState.links_by_ip = null;
        lanRoomState.roomId = '';
        lanRoomState.pdfPath = '';
        renderLanRoomPanel();
        return;
      }
      lanRoomState.running = true;
      lanRoomState.port = Number(res.port) || 8790;
      lanRoomState.primaryIp = res.primary_ip || '127.0.0.1';
      lanRoomState.lanIps = Array.isArray(res.lan_ips) ? res.lan_ips : [];
      lanRoomState.links_by_ip = res.links_by_ip || null;
      lanRoomState.firewallCmd = res.firewall_cmd || '';
      lanRoomState.roomId = res.room_id || '';
      lanRoomState.pdfPath = res.pdf_path || currentPdfPath || '';
      lanRoomState.lastStatusPayload = res;
      if (!lanRoomState.selectedIp || !(lanRoomState.links_by_ip && lanRoomState.links_by_ip[lanRoomState.selectedIp])) {
        lanRoomState.selectedIp = lanRoomState.primaryIp;
      }
      renderLanRoomPanel();
      applyLanSelectedIpLinks();
    }

    async function refreshLanRoomStatus({ autoAttach = true } = {}) {
      if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) return;
      try {
        const res = await callLanRoomApi('status');
        applyLanStatusPayload(res);
        if (
          autoAttach
          && res && res.running && res.current_pdf_shared && res.local_ws_url && res.owner_token
          && !collabState.connected && !collabState.connecting
          && !collabState.remoteRpcUrl && !collabState.manualDisconnect
        ) {
          attachHostToLanRoom(res);
        }
      } catch (_) {}
    }

    function attachHostToLanRoom(res, { userOverride = '' } = {}) {
      if (!res || !res.running) return false;
      applyLanStatusPayload(res);
      if (res.local_ws_url && res.owner_token) {
        const nick = userOverride || (collabJoinNickInput && collabJoinNickInput.value.trim()) || collabState.user || 'Owner';
        collabState.user = String(nick).slice(0, 40);
        safeStorageSet('chengmen_collab_nick', collabState.user);
        if (collabNickInput) collabNickInput.value = collabState.user;
        if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
        const ip = lanRoomState.selectedIp || lanRoomState.primaryIp;
        const lanLinks = (res.links_by_ip && res.links_by_ip[ip]) || res.invite_links || {};
        connectCollabRoom({
          roomId: res.room_id,
          roomTitle: res.room_title || res.room_id,
          role: 'owner',
          token: res.owner_token,
          wsUrl: res.local_ws_url,
          apiBase: res.local_api_base || '',
          sandboxMode: res.sandbox_mode || 'local',
          inviteLinks: lanLinks,
          user: collabState.user,
        });
        const hostMeta = {
          isHost: true,
          roomId: res.room_id,
          roomTitle: res.room_title || res.room_id,
          token: res.owner_token,
          wsUrl: res.local_ws_url,
          apiBase: res.local_api_base || '',
          port: Number(res.port) || lanRoomState.port || 8790,
          pdfPath: res.pdf_path || currentPdfPath || '',
          user: collabState.user,
        };
        saveCollabSessionMeta(hostMeta);
        startCollabSessionHeartbeat(() => ({
          ...hostMeta,
          port: lanRoomState.port || hostMeta.port,
          pdfPath: res.pdf_path || currentPdfPath || hostMeta.pdfPath,
          user: collabState.user,
        }));
      }
      return true;
    }

    if (collabLanStartBtn) {
      collabLanStartBtn.onclick = async () => {
        if (lanRoomState.busy) return;
        const portVal = parseInt(collabLanPortInput && collabLanPortInput.value ? collabLanPortInput.value : '8790', 10);
        const port = (Number.isFinite(portVal) && portVal >= 1024 && portVal <= 65535) ? portVal : 8790;
        lanRoomState.busy = true;
        renderLanRoomPanel();
        try {
          const res = await callLanRoomApi('start', { port, host: '0.0.0.0' });
          if (!res || !res.ok || !res.running) {
            showToast('一键开房失败: ' + (res?.error || 'unknown error'));
            return;
          }
          attachHostToLanRoom(res);
          showToast(`🏠 局域网房间已开启 (${res.primary_ip}:${res.port})，点击下方按钮复制编辑链接发给合作者！`);
        } catch (e) {
          showToast('一键开房异常: ' + (e?.message || e));
        } finally {
          lanRoomState.busy = false;
          renderLanRoomPanel();
        }
      };
    }

    if (collabLanAttachBtn) {
      collabLanAttachBtn.onclick = async () => {
        if (lanRoomState.busy) return;
        collabState.manualDisconnect = false;
        const cached = lanRoomState.lastStatusPayload;
        if (cached && cached.running && cached.current_pdf_shared && cached.local_ws_url && cached.owner_token) {
          attachHostToLanRoom(cached);
          showToast(`🔗 已接入当前论文协同房间 (端口 ${cached.port || lanRoomState.port})`);
          return;
        }
        try {
          const res = await callLanRoomApi('status');
          if (res && res.running && res.current_pdf_shared && res.local_ws_url && res.owner_token) {
            attachHostToLanRoom(res);
            showToast(`🔗 已接入当前论文协同房间 (端口 ${res.port || lanRoomState.port})`);
          } else {
            applyLanStatusPayload(res || { running: false, shared_rooms: [] });
            showToast('当前论文的局域网房间未在运行');
          }
        } catch (e) {
          showToast('接入房间失败: ' + (e?.message || e));
        }
      };
    }

    if (collabLanStopBtn) {
      collabLanStopBtn.onclick = async () => {
        if (lanRoomState.busy) return;
        lanRoomState.busy = true;
        renderLanRoomPanel();
        try {
          const stopPdf = lanRoomState.pdfPath || currentPdfPath || '';
          if (diffPdfState && diffPdfState.active && (diffPdfState.isUserBuild || diffPdfState.isDraftPreview)) {
            exitDiffPdfMode();
          }
          disconnectCollabRoom(true);
          clearCollabSessionMeta({ isHost: true, pdfPath: stopPdf });
          const stopRes = await callLanRoomApi('stop', { pdf_path: stopPdf || undefined });
          applyLanStatusPayload(stopRes || { running: false, shared_rooms: [] });
          collabState.inviteLinks = {};
          collabUpdateUi();
          if (stopRes && stopRes.server_running && Array.isArray(stopRes.shared_rooms) && stopRes.shared_rooms.length > 0) {
            showToast('⏹ 已关闭当前论文的协同房间（其他项目的共享房间保持运行）');
          } else {
            showToast('⏹ 已关闭局域网协同房间');
          }
        } catch (e) {
          showToast('关闭房间失败: ' + (e?.message || e));
        } finally {
          lanRoomState.busy = false;
          renderLanRoomPanel();
        }
      };
    }

    if (collabLanIpSelect) {
      collabLanIpSelect.addEventListener('change', () => {
        lanRoomState.selectedIp = collabLanIpSelect.value;
        applyLanSelectedIpLinks();
        showToast(`已切换邀请地址至 ${lanRoomState.selectedIp}`);
      });
    }

    if (collabLanEditorPreview) {
      collabLanEditorPreview.addEventListener('click', () => {
        collabLanEditorPreview.select();
      });
    }

    if (collabLanOpenBrowserBtn) {
      collabLanOpenBrowserBtn.onclick = async () => {
        const ip = lanRoomState.selectedIp || lanRoomState.primaryIp || '127.0.0.1';
        const links = (lanRoomState.links_by_ip && lanRoomState.links_by_ip[ip]) || collabState.inviteLinks || {};
        const url = links.owner || links.editor || '';
        if (!url) { showToast('房间尚未就绪'); return; }
        try {
          const r = await callLanRoomApi('open_browser', { url });
          if (r && r.ok) {
            showToast('🌐 已在系统默认浏览器中打开协同房间');
            return;
          }
        } catch (_) {}
        if (IS_MCP_APP && MCP_BRIDGE && typeof MCP_BRIDGE.openLink === 'function') {
          await MCP_BRIDGE.openLink(url);
        } else {
          window.open(url, '_blank', 'noopener,noreferrer');
        }
      };
    }

    if (collabLanRotateBtn) {
      collabLanRotateBtn.onclick = async () => {
        if (lanRoomState.busy || !lanRoomState.running) return;
        const targetPdf = lanRoomState.pdfPath || currentPdfPath || '';
        lanRoomState.busy = true;
        renderLanRoomPanel();
        let rotatedOk = false;
        try {
          // Detach local host socket & clear stale credentials BEFORE rotating so no event can reconnect with old tokens
          disconnectCollabRoom(false, { clearCredentials: true });
          const res = await callLanRoomApi('rotate_tokens', { pdf_path: targetPdf || undefined });
          if (!res || !res.ok || !res.running) {
            showToast('刷新协同链接失败: ' + (res?.error || 'unknown error'));
            return;
          }
          attachHostToLanRoom(res);
          rotatedOk = true;
          showToast('🔄 已刷新房间邀请链接，旧链接已全部吊销，请重新复制发给合作者');
        } catch (e) {
          showToast('刷新协同链接异常: ' + (e?.message || e));
        } finally {
          lanRoomState.busy = false;
          renderLanRoomPanel();
          if (!rotatedOk) {
            collabState.manualDisconnect = false;
            refreshLanRoomStatus({ autoAttach: true });
          }
        }
      };
    }

    if (collabLanFwBtn) {
      collabLanFwBtn.onclick = async () => {
        const cmd = lanRoomState.firewallCmd || `netsh advfirewall firewall add rule name="Chengmen Collab ${lanRoomState.port}" dir=in action=allow protocol=TCP localport=${lanRoomState.port}`;
        if (await copyTextToClipboard(cmd)) {
          showToast('已复制防火墙放行命令（在管理员 PowerShell 中粘贴运行即可）');
          return;
        }
        showToast(cmd);
      };
    }

    async function syncCollabForCurrentPaper() {
      if (typeof collabState === 'undefined' || !collabState) return;
      if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) return;
      if (collabState.remoteRpcUrl) return;
      const curKey = normCollabPdfKey(currentPdfPath);
      // If currently connected as local host to a DIFFERENT paper, detach local UI WS
      // WITHOUT stopping the previous paper's shared room in the background!
      if ((collabState.connected || collabState.connecting) && !collabState.remoteRpcUrl && lanRoomState.pdfPath) {
        if (curKey && normCollabPdfKey(lanRoomState.pdfPath) !== curKey) {
          disconnectCollabRoom(false, { clearCredentials: true });
          collabState.mode = 'live';
          collabState.draftHasConflict = false;
          collabState.draftConflictRev = null;
          collabState.draftBehindBy = 0;
          if (collabState.sessionHeartbeatTimer) {
            clearInterval(collabState.sessionHeartbeatTimer);
            collabState.sessionHeartbeatTimer = null;
          }
          lanRoomState.running = false;
          lanRoomState.links_by_ip = null;
          lanRoomState.roomId = '';
          lanRoomState.pdfPath = '';
          lanRoomState.lastStatusPayload = null;
          collabState.inviteLinks = {};
          collabUpdateUi();
          renderLanRoomPanel();
        }
      }
      if (!currentPdfPath) return;
      try {
        const st = await callLanRoomApi('status', { pdf_path: currentPdfPath });
        if (st && st.running && st.current_pdf_shared && st.local_ws_url && st.owner_token) {
          if (
            (!collabState.connected && !collabState.connecting && !collabState.manualDisconnect)
            || normCollabPdfKey(lanRoomState.pdfPath) !== curKey
          ) {
            attachHostToLanRoom(st);
          } else {
            applyLanStatusPayload(st);
          }
        } else {
          applyLanStatusPayload(st || { running: false, shared_rooms: [] });
        }
      } catch (_) {}
    }

    var _collabAutoRestoreDone = false;
    var _collabAutoRestoreInFlight = false;
    async function autoRestoreCollabSession() {
      if (typeof collabState === 'undefined' || !collabState) return;
      if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl) return;
      if (_collabAutoRestoreDone || _collabAutoRestoreInFlight) return;
      if (collabState.connected || collabState.connecting) {
        _collabAutoRestoreDone = true;
        return;
      }
      _collabAutoRestoreInFlight = true;
      try {
        const saved = await loadCollabSessionMetaAsync(currentPdfPath);
        if (collabState.connected || collabState.connecting || _collabAutoRestoreDone) {
          _collabAutoRestoreDone = true;
          return;
        }

        // 1. Guest mode (strictly scoped to THIS window/workspace)
        if (saved && !saved.isHost && IS_MCP_APP && MCP_BRIDGE && saved.rpcUrl && saved.token && saved.wsUrl && saved.apiBase) {
          _collabAutoRestoreDone = true;
          const joinedWs = normalizeCollabWsKey(saved.wsKey || currentCollabWsKey() || 'default');
          collabState.joinedWsKey = joinedWs;
          if (saved.user) {
            collabState.user = String(saved.user).slice(0, 40);
            safeStorageSet('chengmen_collab_nick', collabState.user);
            if (collabNickInput) collabNickInput.value = collabState.user;
            if (collabJoinNickInput) collabJoinNickInput.value = collabState.user;
          }
          const restoreRpcUrl = saved.rpcUrl;
          installRemoteRoomRpcProxy(restoreRpcUrl, saved.token);
          connectCollabRoom({
            roomId: saved.roomId || '',
            roomTitle: saved.roomTitle || saved.roomId || '',
            token: saved.token,
            wsUrl: saved.wsUrl,
            apiBase: saved.apiBase,
            user: collabState.user,
          });
          const restoreSeq = collabState.roomSessionSeq;
          startCollabSessionHeartbeat(() => ({
            ...saved,
            wsKey: collabState.joinedWsKey || joinedWs,
            roomTitle: collabState.roomTitle || saved.roomTitle,
            user: collabState.user,
          }));
          try {
            const sc = await MCP_BRIDGE.callTool('open_paper', {}, 10);
            if (collabState.roomSessionSeq !== restoreSeq || collabState.remoteRpcUrl !== restoreRpcUrl) {
              return;
            }
            if (sc) {
              applyOpenPaperPayload(sc);
              showToast(`🔄 已自动恢复协同房间 ${saved.roomId || ''}`);
            }
          } catch (err) {
            if (collabState.roomSessionSeq !== restoreSeq || collabState.remoteRpcUrl !== restoreRpcUrl) {
              return;
            }
            const emsg = String(err?.message || err || '');
            if (emsg.includes('403') || emsg.toLowerCase().includes('forbidden') || emsg.toLowerCase().includes('invalid or missing room token')) {
              leaveRemoteCollabForLocalSwitch({ clearSaved: true, resetPaperState: false, oldWsKey: joinedWs });
              showToast('协同房间令牌已失效，请重新粘贴邀请链接');
            } else {
              showToast('🔄 正在等待房主协同房间恢复并自动重连…');
            }
          }
          return;
        }

        // 2. Host mode — STRICTLY matched to THIS window's currentPdfPath!
        if (!currentPdfPath) return;
        _collabAutoRestoreDone = true;
        try {
          const st = await callLanRoomApi('status', { pdf_path: currentPdfPath });
          if (st && st.running && st.current_pdf_shared && st.local_ws_url && st.owner_token) {
            attachHostToLanRoom(st, { userOverride: saved && saved.user ? saved.user : '' });
            showToast(`🔄 已自动接管当前论文协同房间 (${st.primary_ip}:${st.port})`);
            return;
          }
          applyLanStatusPayload(st || { running: false, shared_rooms: [] });
          if (saved && saved.isHost && normCollabPdfKey(saved.pdfPath) === normCollabPdfKey(currentPdfPath)) {
            const ageMs = Date.now() - (Number(saved.savedAt) || 0);
            if (ageMs >= 0 && ageMs <= COLLAB_HOST_AUTO_RESTART_TTL_MS) {
              const restartRes = await callLanRoomApi('start', {
                port: Number(saved.port) || 8790,
                host: '0.0.0.0',
                pdf_path: currentPdfPath,
              });
              if (restartRes && restartRes.ok && restartRes.running) {
                attachHostToLanRoom(restartRes, { userOverride: saved.user || '' });
                showToast(`🔄 更新后已自动恢复协同房间 (${restartRes.primary_ip}:${restartRes.port})，合作者将自动重连`);
                return;
              }
            } else if (ageMs > COLLAB_HOST_AUTO_RESTART_TTL_MS) {
              clearCollabSessionMeta({ isHost: true, pdfPath: currentPdfPath });
            }
          }
        } catch (_) {}
      } finally {
        _collabAutoRestoreInFlight = false;
      }
    }

    // Best-effort clean disconnect on tab close / reload so relay presence disappears immediately
    var collabUnloadSent = false;
    function collabNotifyUnloadDisconnect() {
      if (collabUnloadSent) return;
      collabUnloadSent = true;
      if (collabState.ws) {
        try { collabState.ws.close(1000, 'page unload'); } catch (_) {}
      }
      if (collabState.transport === 'relay' && collabState.clientId && collabState.apiBase) {
        const cid = collabState.clientId;
        const rsec = collabState.relaySecret || '';
        const api = collabState.apiBase;
        const tok = collabState.token || '';
        const body = JSON.stringify({ action: 'disconnect', clientId: cid, relaySecret: rsec });
        if (!IS_MCP_APP && typeof fetch === 'function') {
          try {
            fetch(api + '/relay', {
              method: 'POST',
              keepalive: true,
              headers: {
                'Content-Type': 'application/json',
                ...(tok ? { 'X-Collab-Token': tok } : {}),
              },
              body,
            }).catch(() => {});
          } catch (_) {}
        } else {
          try {
            collabProxyRequest(api + '/relay', {
              method: 'POST',
              payload: { action: 'disconnect', clientId: cid, relaySecret: rsec },
              timeout: 3,
            }).catch(() => {});
          } catch (_) {}
        }
      }
    }
    window.addEventListener('pagehide', collabNotifyUnloadDisconnect);
    window.addEventListener('beforeunload', collabNotifyUnloadDisconnect);
    window.addEventListener('pageshow', () => { collabUnloadSent = false; });

    // Auto-connect immediately when served directly by collab_server/server.mjs,
    // otherwise seamlessly restore persisted host/guest collaboration sessions in Sidecar / MCP App / HTTP mode.
    if (window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl && window.__CHENGMEN_COLLAB__.token) {
      connectCollabRoom(window.__CHENGMEN_COLLAB__);
    } else {
      // Fallback for non-MCP standalone mode or empty startup; MCP App triggers immediately in applyOpenPaperPayload
      setTimeout(() => { autoRestoreCollabSession(); }, 1800);
    }

    // =================================================================
    // Release Update Checker, Idle Auto-Updater & Hot-Reload Controller
    // =================================================================
    const updMenuWrap = document.getElementById('updMenuWrap');
    const updMenuBtn = document.getElementById('updMenuBtn');
    const updBtnLabel = document.getElementById('updBtnLabel');
    const updPopover = document.getElementById('updPopover');
    const updVersionTitle = document.getElementById('updVersionTitle');
    const updInstallBadge = document.getElementById('updInstallBadge');
    const updStatusLine = document.getElementById('updStatusLine');
    const updHostNoticeBox = document.getElementById('updHostNoticeBox');
    const updHostNoticeText = document.getElementById('updHostNoticeText');
    const updDismissNoticeBtn = document.getElementById('updDismissNoticeBtn');
    const updNotesBox = document.getElementById('updNotesBox');
    const updReloadUiBtn = document.getElementById('updReloadUiBtn');
    const updApplyBtn = document.getElementById('updApplyBtn');
    const updCheckBtn = document.getElementById('updCheckBtn');
    const updSkipBtn = document.getElementById('updSkipBtn');
    const updRollbackBtn = document.getElementById('updRollbackBtn');
    const updPolicySelect = document.getElementById('updPolicySelect');
    const updChannelSelect = document.getElementById('updChannelSelect');
    const updMirrorInput = document.getElementById('updMirrorInput');
    const updSaveMirrorBtn = document.getElementById('updSaveMirrorBtn');
    const updMetaFooter = document.getElementById('updMetaFooter');

    if (updBtnLabel && VIEWER_UI_VERSION) {
      updBtnLabel.textContent = `v${VIEWER_UI_VERSION}`;
    }

    const updaterUiState = {
      data: null,
      busy: false,
      idleRetryTimer: null,
      idleRetryCount: 0,
      hostNoticeToasted: false,
      lastActionError: '',
      pendingApplyConfirm: false,
      pendingApplyConfirmTimer: null,
      pendingApplyWarnText: '',
      pendingRollbackConfirm: false,
      pendingRollbackConfirmTimer: null,
      pendingReloadConfirm: false,
      pendingReloadConfirmTimer: null,
      pendingReloadWarnText: '',
      lastLocalStatusPollAt: 0,
    };

    function hasPendingUpdaterConfirm() {
      return Boolean(
        updaterUiState.pendingApplyConfirm
        || updaterUiState.pendingRollbackConfirm
        || updaterUiState.pendingReloadConfirm
      );
    }

    function clearUpdaterConfirmState() {
      updaterUiState.pendingApplyConfirm = false;
      updaterUiState.pendingApplyWarnText = '';
      if (updaterUiState.pendingApplyConfirmTimer) {
        clearTimeout(updaterUiState.pendingApplyConfirmTimer);
        updaterUiState.pendingApplyConfirmTimer = null;
      }
      updaterUiState.pendingRollbackConfirm = false;
      if (updaterUiState.pendingRollbackConfirmTimer) {
        clearTimeout(updaterUiState.pendingRollbackConfirmTimer);
        updaterUiState.pendingRollbackConfirmTimer = null;
      }
      updaterUiState.pendingReloadConfirm = false;
      updaterUiState.pendingReloadWarnText = '';
      if (updaterUiState.pendingReloadConfirmTimer) {
        clearTimeout(updaterUiState.pendingReloadConfirmTimer);
        updaterUiState.pendingReloadConfirmTimer = null;
      }
    }

    const _IS_REMOTE_GUEST_PAGE = Boolean(window.__CHENGMEN_COLLAB__ && window.__CHENGMEN_COLLAB__.wsUrl);
    if (_IS_REMOTE_GUEST_PAGE) {
      if (updMenuWrap) updMenuWrap.style.display = 'none';
      if (openPaperPickerBtn) openPaperPickerBtn.style.display = 'none';
      if (fileSelect) fileSelect.disabled = true;
    }

    async function callUpdaterApi(action, opts = {}) {
      if (IS_MCP_APP) {
        if (!MCP_BRIDGE) throw new Error('MCP bridge unavailable');
        return await MCP_BRIDGE.callTool('app_updater', { action, ...opts }, 2);
      }
      if (action === 'status') {
        const qs = new URLSearchParams({ action });
        const resp = await fetch('/api/update?' + qs.toString(), { cache: 'no-store' });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok && !data.error) throw new Error('HTTP ' + resp.status);
        return data;
      }
      const resp = await fetch('/api/update', {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          'X-Viewer-Token': VIEWER_TOKEN,
        },
        body: JSON.stringify({ action, ...opts }),
      });
      const data = await resp.json().catch(() => ({}));
      if (!resp.ok && !data.error) throw new Error('HTTP ' + resp.status);
      return data;
    }

    function isEditorIdleForAutoUpdate() {
      if (document.hidden) return false;
      if (typeof texDirty !== 'undefined' && texDirty) return false;
      if (typeof texCompiling !== 'undefined' && texCompiling) return false;
      if (typeof collabState !== 'undefined' && collabState && (collabState.connected || collabState.connecting)) return false;
      if (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running) return false;
      return true;
    }

    async function waitForServerVersionReady(healthUrl, expectedVer, oldInstanceId = '', maxAttempts = 28) {
      for (let i = 0; i < maxAttempts; i += 1) {
        await new Promise((r) => setTimeout(r, 450));
        try {
          const resp = await fetch(healthUrl, { cache: 'no-store' });
          if (!resp.ok) continue;
          const info = await resp.json().catch(() => null);
          if (!info || !info.ok) continue;
          if (oldInstanceId && (!info.instanceId || info.instanceId === oldInstanceId)) continue;
          if (expectedVer && info.version && info.version !== expectedVer) continue;
          return true;
        } catch (_) {
          // Server is restarting; keep polling
        }
      }
      return false;
    }

    async function triggerPostUpdateReload(res) {
      const targetVer = String((res && res.new_version) || '').trim();
      const verb = targetVer ? `v${targetVer}` : '新版本';
      if (IS_MCP_APP) {
        if (!window.__CHENGMEN_RPC_TOKEN__) {
          // Pure SEP-1865 MCP App iframe (non-Sidecar): avoid blank reload; instruct host reopen
          if (res && res.status) renderUpdaterUi(res.status);
          showToast(`✅ 已更新至 ${verb}！请关闭并重新打开阅读器面板（或在插件页开关一次）以加载新版本。`);
          return;
        }
        const collabRestartHint = Boolean(
          res && res.collab_server_changed && typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running
        );
        if (res && res.server_mjs_changed) {
          showToast(`✅ 已切换至 ${verb}，正在平滑重启 Sidecar...`);
          let oldInstanceId = '';
          try {
            const rResp = await fetch('/_chengmen_restart', {
              method: 'POST',
              headers: {
                'Content-Type': 'application/json',
                'X-Chengmen-Token': window.__CHENGMEN_RPC_TOKEN__,
              },
              body: '{}',
            });
            const rData = await rResp.json().catch(() => null);
            if (rData && rData.instanceId) oldInstanceId = String(rData.instanceId);
          } catch (_) {}
          await waitForServerVersionReady('/healthz', targetVer, oldInstanceId, 30);
          window.location.reload();
          return;
        }
        showToast(
          collabRestartHint
            ? `✅ 已切换至 ${verb}，正在热重载界面（重开局域网房间即可启用新版协同服务）...`
            : `✅ 已切换至 ${verb}，正在热重载界面...`
        );
        if (targetVer) {
          await waitForServerVersionReady('/healthz', targetVer, '', 12);
        }
        setTimeout(() => { window.location.reload(); }, 200);
        return;
      }
      showToast(`✅ 已切换至 ${verb}，正在重启本地服务...`);
      let oldInstanceId = '';
      try {
        const rResp = await fetch('/api/restart', {
          method: 'POST',
          headers: {
            'Content-Type': 'application/json',
            'X-Viewer-Token': VIEWER_TOKEN,
          },
          body: '{}',
        });
        const rData = await rResp.json().catch(() => null);
        if (rData && rData.instanceId) oldInstanceId = String(rData.instanceId);
        await waitForServerVersionReady('/api/healthz', targetVer, oldInstanceId, 30);
      } catch (_) {}
      window.location.reload();
    }

    function computeUiStaleState(data) {
      const curVer = String((data && data.current_version) || '0.0.0').trim() || '0.0.0';
      const pageVer = String(VIEWER_UI_VERSION || '').trim();
      const pageHash = String(VIEWER_UI_HASH || '').trim();
      const diskUiHash = String((data && data.disk_ui_hash) || '').trim();
      const uiStaleVersion = Boolean(pageVer && curVer && curVer !== '0.0.0' && pageVer !== curVer);
      const uiStaleBuild = Boolean(!uiStaleVersion && pageHash && diskUiHash && pageHash !== diskUiHash);
      return {
        curVer,
        pageVer,
        displayVer: (curVer && curVer !== '0.0.0') ? curVer : (pageVer || '0.0.0'),
        uiStaleVersion,
        uiStaleBuild,
        uiNeedsReload: uiStaleVersion || uiStaleBuild,
      };
    }

    function renderUpdaterUi(data) {
      if (!data || typeof data !== 'object') return;
      updaterUiState.data = data;
      const stale = computeUiStaleState(data);
      const curVer = stale.curVer;
      const displayVer = stale.displayVer;
      const latVer = String(data.latest_version || '');
      const hasUpd = Boolean(data.update_available);
      const isSkipped = Boolean(data.is_skipped);
      const showAlert = hasUpd && !isSkipped;
      const isPureMcpApp = Boolean(IS_MCP_APP && !window.__CHENGMEN_RPC_TOKEN__);
      const reloadBtnLabel = stale.uiStaleVersion ? `🔄 刷新至 v${curVer}` : '🔄 刷新加载新版界面';
      const install = (data.install && typeof data.install === 'object') ? data.install : {};
      const manifest = (data.manifest && typeof data.manifest === 'object') ? data.manifest : null;
      const backups = Array.isArray(data.backups) ? data.backups : [];

      if (updMenuBtn) {
        updMenuBtn.classList.toggle('stale-ui', stale.uiNeedsReload);
        updMenuBtn.classList.toggle('has-update', !stale.uiNeedsReload && showAlert);
        if (stale.uiStaleVersion) {
          updMenuBtn.title = isPureMcpApp
            ? `当前旧版 MCP App 标签页仍在运行 v${stale.pageVer}（本机已安装 v${curVer}），请关闭此旧标签并改用原生侧栏「Chengmen 论文双语阅读器」`
            : `当前标签页仍在运行旧版 v${stale.pageVer}，本机已安装 v${curVer}，点击刷新以加载新版界面`;
        } else if (stale.uiStaleBuild) {
          updMenuBtn.title = isPureMcpApp
            ? `本机插件界面已更新（v${displayVer}），当前旧版 MCP App 标签页无法原地重载，请关闭此旧标签并改用原生侧栏「Chengmen 论文双语阅读器」`
            : `本机插件界面已更新（v${displayVer}），当前标签页仍为旧缓存，点击刷新以生效`;
        } else if (showAlert) {
          updMenuBtn.title = `发现新版本 v${latVer}（当前 v${displayVer}），点击查看更新并一键热升级`;
        } else {
          updMenuBtn.title = `Chengmen Paper Viewer v${displayVer}（点击检查更新与配置自动更新）`;
        }
      }
      if (updBtnLabel) {
        if (stale.uiStaleVersion) {
          updBtnLabel.textContent = isPureMcpApp ? `⚠ 旧版 v${stale.pageVer}` : `↻ 刷新 v${curVer}`;
        } else if (stale.uiStaleBuild) {
          updBtnLabel.textContent = isPureMcpApp ? '⚠ 界面已过期' : '↻ 刷新页面';
        } else {
          updBtnLabel.textContent = showAlert ? `⬆ v${latVer}` : `v${displayVer}`;
        }
      }
      if (updVersionTitle) {
        if (stale.uiStaleVersion) {
          updVersionTitle.textContent = `页面 v${stale.pageVer} → 已装 v${curVer}`;
        } else if (stale.uiStaleBuild) {
          updVersionTitle.textContent = `页面待刷新 (v${displayVer})`;
        } else {
          updVersionTitle.textContent = hasUpd ? `v${displayVer} → v${latVer}` : `当前版本 v${displayVer}`;
        }
      }
      if (updInstallBadge) {
        if (install.dev_protected) {
          updInstallBadge.textContent = '开发保护';
        } else if (install.mode === 'git') {
          updInstallBadge.textContent = 'Git 安装';
        } else {
          updInstallBadge.textContent = 'Release';
        }
      }

      if (updStatusLine) {
        if (updaterUiState.busy) {
          updStatusLine.textContent = '⏳ 正在执行更新/校验操作，请勿关闭窗口...';
          updStatusLine.style.color = '';
        } else if (updaterUiState.pendingReloadConfirm) {
          updStatusLine.textContent = updaterUiState.pendingReloadWarnText || '⚠ 刷新页面将重新加载界面，请在 8 秒内再次点击确认刷新。';
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (updaterUiState.pendingApplyConfirm) {
          updStatusLine.textContent = updaterUiState.pendingApplyWarnText || '⚠ 更新后将刷新页面，请在 8 秒内再次点击按钮确认立即更新。';
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (updaterUiState.pendingRollbackConfirm) {
          updStatusLine.textContent = '⚠ 确认回滚到更新前备份的上一版本吗？请在 8 秒内再次点击按钮确认回滚。';
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (updaterUiState.lastActionError) {
          updStatusLine.textContent = `❌ ${updaterUiState.lastActionError}`;
          updStatusLine.style.color = '#f87171';
        } else if (stale.uiNeedsReload) {
          const oldDesc = stale.uiStaleVersion ? `旧版前端 v${stale.pageVer}` : '旧版缓存页面';
          updStatusLine.textContent = isPureMcpApp
            ? `⚠ 当前旧版 MCP App 标签页仍停留在${oldDesc}（本机已安装 v${displayVer}），请关闭此旧标签并打开侧栏「Chengmen 论文双语阅读器」。`
            : `⚠ 当前标签页仍在运行${oldDesc}（本机已安装 v${displayVer}），点击下方「${reloadBtnLabel}」即可生效。`;
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (install.dev_protected && hasUpd) {
          updStatusLine.textContent = `🔒 发现新版本 v${latVer}（${install.reason || '当前目录处于开发保护状态，已禁止自动覆写'}）`;
          updStatusLine.style.color = 'var(--todo, #f6b73c)';
        } else if (data.error && !hasUpd) {
          updStatusLine.textContent = `检查更新失败：${data.error}`;
          updStatusLine.style.color = '#f87171';
        } else if (hasUpd) {
          const skipTag = isSkipped ? '（已跳过提醒）' : '';
          const brkTag = manifest && manifest.breaking ? ' · 含破坏性变更，请手动确认' : '';
          updStatusLine.textContent = `发现新版本 v${latVer}${skipTag}${brkTag}`;
          updStatusLine.style.color = '';
        } else if (data.last_checked_iso) {
          updStatusLine.textContent = `已是最新版本 v${displayVer}`;
          updStatusLine.style.color = '';
        } else {
          updStatusLine.textContent = `当前运行 v${displayVer}，点击「检查更新」获取最新 Release`;
          updStatusLine.style.color = '';
        }
      }

      const notice = String(data.pending_host_reload_notice || '').trim();
      if (updHostNoticeBox && updHostNoticeText) {
        updHostNoticeText.textContent = notice;
        updHostNoticeBox.classList.toggle('open', Boolean(notice));
        if (notice && !updaterUiState.hostNoticeToasted) {
          updaterUiState.hostNoticeToasted = true;
          showToast(notice);
        }
      }

      const notes = String((manifest && (manifest.notes_zh || manifest.notes_en)) || '').trim();
      if (updNotesBox) {
        if (hasUpd && notes) {
          updNotesBox.textContent = notes;
          updNotesBox.classList.add('open');
        } else {
          updNotesBox.textContent = '';
          updNotesBox.classList.remove('open');
        }
      }

      if (updReloadUiBtn) {
        updReloadUiBtn.style.display = (stale.uiNeedsReload && !isPureMcpApp) ? 'inline-flex' : 'none';
        updReloadUiBtn.disabled = updaterUiState.busy;
        updReloadUiBtn.textContent = updaterUiState.pendingReloadConfirm
          ? '⚠ 再次点击确认刷新'
          : reloadBtnLabel;
        updReloadUiBtn.title = stale.uiStaleVersion
          ? `重载当前标签页以从 v${stale.pageVer} 切换至已安装的 v${curVer}`
          : '重载当前标签页以加载最新同步的插件界面';
      }

      if (updApplyBtn) {
        updApplyBtn.style.display = hasUpd ? 'inline-flex' : 'none';
        updApplyBtn.disabled = updaterUiState.busy || Boolean(install.dev_protected);
        updApplyBtn.textContent = updaterUiState.busy
          ? '⏳ 更新中...'
          : (updaterUiState.pendingApplyConfirm ? '⚠ 再次点击确认更新' : `⬇ 立即更新到 v${latVer}`);
        updApplyBtn.title = install.dev_protected
          ? (install.reason || '当前目录处于开发保护状态')
          : '下载、校验 SHA-256、备份当前版本并原子热替换';
      }
      if (updCheckBtn) {
        updCheckBtn.disabled = updaterUiState.busy;
        updCheckBtn.textContent = updaterUiState.busy ? '检查中...' : '↻ 检查更新';
      }
      if (updSkipBtn) {
        updSkipBtn.style.display = (hasUpd && !isSkipped) ? 'inline-flex' : 'none';
        updSkipBtn.disabled = updaterUiState.busy;
      }
      if (updRollbackBtn) {
        const canRb = backups.length > 0 && install.mode !== 'git' && !install.dev_protected;
        updRollbackBtn.style.display = canRb ? 'inline-flex' : 'none';
        updRollbackBtn.disabled = updaterUiState.busy;
        if (canRb) {
          updRollbackBtn.textContent = updaterUiState.pendingRollbackConfirm
            ? '⚠ 再次点击确认回滚'
            : `↩ 回滚至 v${backups[0].from_version || '上版'}`;
        }
      }

      if (updPolicySelect && data.policy) updPolicySelect.value = data.policy;
      if (updChannelSelect && data.channel) updChannelSelect.value = data.channel;
      if (updMirrorInput && document.activeElement !== updMirrorInput) {
        updMirrorInput.value = String(data.mirror_url || '');
      }
      if (updMetaFooter) {
        const parts = [];
        if (data.last_checked_iso) parts.push(`上次检查: ${data.last_checked_iso}`);
        if (data.last_source_via_mirror) parts.push('通过镜像获取');
        if (install.dev_protected && install.reason) parts.push(install.reason);
        updMetaFooter.textContent = parts.join(' · ');
      }
    }

    async function runUpdaterApply({ fromAuto = false } = {}) {
      if (updaterUiState.busy) return;
      if (fromAuto && !isEditorIdleForAutoUpdate()) return;
      // Sandboxed Antigravity Sidecar / WebViews silently block window.confirm() (always returns false).
      // Use an in-popover two-step click confirmation instead when busy so updates work reliably everywhere!
      if (!fromAuto && !isEditorIdleForAutoUpdate()) {
        const busyWarn = [];
        if (typeof texDirty !== 'undefined' && texDirty) busyWarn.push('有未保存的 LaTeX 源码');
        if (typeof collabState !== 'undefined' && collabState && collabState.connected) busyWarn.push('当前正在多人协同房间中');
        if (typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running) busyWarn.push('本机局域网房间运行中');
        if (busyWarn.length && !updaterUiState.pendingApplyConfirm) {
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          updaterUiState.pendingApplyConfirm = true;
          updaterUiState.pendingApplyWarnText = `⚠ 检测到${busyWarn.join('、')}，更新后将刷新页面。请在 8 秒内再次点击「确认更新」继续。`;
          updaterUiState.pendingApplyConfirmTimer = setTimeout(() => {
            updaterUiState.pendingApplyConfirm = false;
            updaterUiState.pendingApplyWarnText = '';
            updaterUiState.pendingApplyConfirmTimer = null;
            if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          }, 8000);
          renderUpdaterUi(updaterUiState.data || {});
          showToast(updaterUiState.pendingApplyWarnText);
          return;
        }
      }
      clearUpdaterConfirmState();
      updaterUiState.lastActionError = '';
      updaterUiState.busy = true;
      renderUpdaterUi(updaterUiState.data || {});
      try {
        showToast(fromAuto ? '⬇ 正在后台自动下载并校验新版本...' : '⬇ 正在下载并校验新版本（如直连较慢将自动切换国内镜像）...');
        const res = await callUpdaterApi('apply', { auto_pip: false });
        if (!res || !res.ok) {
          const msg = String((res && res.error) || '更新失败');
          updaterUiState.lastActionError = `更新失败：${msg}`;
          showToast('❌ ' + updaterUiState.lastActionError);
          if (res && res.status) renderUpdaterUi(res.status);
          else renderUpdaterUi(updaterUiState.data || {});
          return;
        }
        if (res.already_latest) {
          showToast(res.message || '当前已是最新版本');
          if (res.status) renderUpdaterUi(res.status);
          return;
        }
        if (res.pip_required) {
          showToast('⚠ 新版本更新了 Python 依赖，请在终端执行 pip install -r requirements.txt');
        }
        await triggerPostUpdateReload(res);
      } catch (err) {
        const emsg = String((err && err.message) || err);
        updaterUiState.lastActionError = `更新异常：${emsg}`;
        showToast('❌ ' + updaterUiState.lastActionError);
      } finally {
        updaterUiState.busy = false;
        renderUpdaterUi(updaterUiState.data || {});
      }
    }

    function scheduleIdleAutoUpdate(stData) {
      if (!stData || !stData.should_auto_apply) return;
      if (updaterUiState.idleRetryTimer) {
        clearTimeout(updaterUiState.idleRetryTimer);
        updaterUiState.idleRetryTimer = null;
      }
      if (isEditorIdleForAutoUpdate()) {
        runUpdaterApply({ fromAuto: true });
        return;
      }
      if (updaterUiState.idleRetryCount >= 12) return;
      updaterUiState.idleRetryCount += 1;
      updaterUiState.idleRetryTimer = setTimeout(() => {
        updaterUiState.idleRetryTimer = null;
        scheduleIdleAutoUpdate(updaterUiState.data);
      }, 30000);
    }

    async function refreshUpdaterStatus(doCheck = false, forceCheck = false) {
      if (_IS_REMOTE_GUEST_PAGE) return;
      if (!forceCheck && (updaterUiState.busy || hasPendingUpdaterConfirm())) return;
      updaterUiState.lastLocalStatusPollAt = Date.now();
      try {
        const res = await callUpdaterApi(doCheck ? 'check' : 'status', { force: forceCheck });
        if (!forceCheck && (updaterUiState.busy || hasPendingUpdaterConfirm())) return;
        if (res) {
          renderUpdaterUi(res);
          if (doCheck && res.should_auto_apply) {
            scheduleIdleAutoUpdate(res);
          }
        }
      } catch (err) {
        if (forceCheck) {
          showToast('检查更新失败：' + String((err && err.message) || err));
        }
      }
    }

    if (updMenuBtn && updPopover) {
      updMenuBtn.onclick = (e) => {
        e.stopPropagation();
        closeToolbarMorePopover();
        if (gitPopover) gitPopover.classList.remove('open');
        if (lockPopover) lockPopover.classList.remove('open');
        const cp = document.getElementById('collabPopover');
        if (cp) cp.classList.remove('open');
        const opening = !updPopover.classList.contains('open');
        updPopover.classList.toggle('open', opening);
        if (opening) {
          positionPopoverBelow(updMenuBtn, updPopover);
          refreshUpdaterStatus(false, false);
        } else {
          clearUpdaterConfirmState();
        }
      };
      updPopover.onclick = (e) => e.stopPropagation();
      document.addEventListener('click', () => {
        if (updPopover.classList.contains('open')) {
          updPopover.classList.remove('open');
          clearUpdaterConfirmState();
        }
      });
    }

    if (updCheckBtn) {
      updCheckBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        updaterUiState.lastLocalStatusPollAt = Date.now();
        updaterUiState.busy = true;
        renderUpdaterUi(updaterUiState.data || {});
        try {
          const res = await callUpdaterApi('check', { force: true });
          updaterUiState.busy = false;
          if (res && !res.ok && res.error) {
            updaterUiState.lastActionError = `检查更新失败：${res.error}`;
          }
          if (res) renderUpdaterUi(res);
          if (res && res.update_available) {
            showToast(`发现新版本 v${res.latest_version}！`);
          } else if (res && res.ok) {
            const staleNow = computeUiStaleState(res);
            const isPureMcpNow = Boolean(IS_MCP_APP && !window.__CHENGMEN_RPC_TOKEN__);
            const btnTxt = staleNow.uiStaleVersion ? `🔄 刷新至 v${staleNow.curVer}` : '🔄 刷新加载新版界面';
            showToast(
              staleNow.uiNeedsReload
                ? (isPureMcpNow
                  ? `本机已安装最新 v${res.current_version}，请关闭此旧标签页并改用侧栏「Chengmen 论文双语阅读器」`
                  : `本机已安装最新 v${res.current_version}，当前标签页仍在运行旧界面，请点击「${btnTxt}」生效`)
                : `当前已是最新版本 v${res.current_version}`
            );
          } else {
            showToast('检查更新失败：' + String((res && res.error) || '请检查网络或配置国内镜像'));
          }
        } catch (err) {
          updaterUiState.busy = false;
          updaterUiState.lastActionError = '检查更新异常：' + String((err && err.message) || err);
          if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          showToast(updaterUiState.lastActionError);
        }
      };
    }

    if (updReloadUiBtn) {
      updReloadUiBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        const isPureMcpApp = Boolean(IS_MCP_APP && !window.__CHENGMEN_RPC_TOKEN__);
        if (isPureMcpApp) {
          const cur = (updaterUiState.data && updaterUiState.data.current_version) || '';
          showToast(`请关闭此旧标签页，并改用原生侧栏「Chengmen 论文双语阅读器」以加载最新${cur ? ' v' + cur : '界面'}。`);
          return;
        }
        const reloadWarn = [];
        if (typeof texDirty !== 'undefined' && texDirty) reloadWarn.push('有未保存的 LaTeX 修改（刷新将丢弃）');
        if (typeof texCompiling !== 'undefined' && texCompiling) reloadWarn.push('正在编译 LaTeX');
        if (!IS_MCP_APP && typeof lanRoomState !== 'undefined' && lanRoomState && lanRoomState.running) {
          reloadWarn.push('局域网协同房间正在运行（重启服务会断开）');
        } else if (typeof collabState !== 'undefined' && collabState && collabState.connected) {
          reloadWarn.push('当前正在多人协同房间中');
        }
        if (reloadWarn.length && !updaterUiState.pendingReloadConfirm) {
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          updaterUiState.pendingReloadConfirm = true;
          updaterUiState.pendingReloadWarnText = `⚠ 检测到${reloadWarn.join('、')}，请在 8 秒内再次点击确认刷新。`;
          updaterUiState.pendingReloadConfirmTimer = setTimeout(() => {
            updaterUiState.pendingReloadConfirm = false;
            updaterUiState.pendingReloadWarnText = '';
            updaterUiState.pendingReloadConfirmTimer = null;
            if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          }, 8000);
          renderUpdaterUi(updaterUiState.data || {});
          showToast(updaterUiState.pendingReloadWarnText);
          return;
        }
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        updaterUiState.busy = true;
        renderUpdaterUi(updaterUiState.data || {});
        if (IS_MCP_APP) {
          showToast('🔄 正在刷新加载新版界面...');
          setTimeout(() => { window.location.reload(); }, 120);
          return;
        }
        // Standalone HTTP mode: restart local Python server so the refreshed page serves updated disk code
        const rawVer = String((updaterUiState.data && updaterUiState.data.current_version) || '').trim();
        const targetVer = (rawVer && rawVer !== '0.0.0') ? rawVer : '';
        showToast(`🔄 正在重启本地服务并加载新版界面${targetVer ? ' (v' + targetVer + ')' : ''}...`);
        let oldInstanceId = '';
        try {
          const rResp = await fetch('/api/restart', {
            method: 'POST',
            headers: {
              'Content-Type': 'application/json',
              'X-Viewer-Token': VIEWER_TOKEN,
            },
            body: '{}',
          });
          const rData = await rResp.json().catch(() => null);
          if (!rResp.ok && rResp.status === 400) {
            updaterUiState.busy = false;
            updaterUiState.lastActionError = (rData && rData.error) || '当前为嵌入式服务，请由宿主程序重启以加载新版界面';
            renderUpdaterUi(updaterUiState.data || {});
            showToast('❌ ' + updaterUiState.lastActionError);
            return;
          }
          if (rData && rData.instanceId) oldInstanceId = String(rData.instanceId);
          await waitForServerVersionReady('/api/healthz', targetVer, oldInstanceId, 24);
        } catch (_) {}
        window.location.reload();
      };
    }

    if (updApplyBtn) {
      updApplyBtn.onclick = () => runUpdaterApply({ fromAuto: false });
    }

    if (updSkipBtn) {
      updSkipBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        const lat = updaterUiState.data && updaterUiState.data.latest_version;
        if (!lat) return;
        try {
          const res = await callUpdaterApi('set_config', { skipped_version: lat });
          if (res) renderUpdaterUi(res);
          showToast(`已跳过 v${lat} 的更新提醒`);
        } catch (err) {
          showToast('设置失败：' + String((err && err.message) || err));
        }
      };
    }

    if (updRollbackBtn) {
      updRollbackBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        if (!updaterUiState.pendingRollbackConfirm) {
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          updaterUiState.pendingRollbackConfirm = true;
          updaterUiState.pendingRollbackConfirmTimer = setTimeout(() => {
            updaterUiState.pendingRollbackConfirm = false;
            updaterUiState.pendingRollbackConfirmTimer = null;
            if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          }, 8000);
          renderUpdaterUi(updaterUiState.data || {});
          showToast('⚠ 确认回滚到上一版本吗？请在 8 秒内再次点击「确认回滚」');
          return;
        }
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        updaterUiState.busy = true;
        renderUpdaterUi(updaterUiState.data || {});
        try {
          const res = await callUpdaterApi('rollback', {});
          if (!res || !res.ok) {
            const msg = String((res && res.error) || 'unknown error');
            updaterUiState.lastActionError = `回滚失败：${msg}`;
            showToast('❌ ' + updaterUiState.lastActionError);
            return;
          }
          await triggerPostUpdateReload(res);
        } catch (err) {
          updaterUiState.lastActionError = `回滚异常：${String((err && err.message) || err)}`;
          showToast('❌ ' + updaterUiState.lastActionError);
        } finally {
          updaterUiState.busy = false;
          renderUpdaterUi(updaterUiState.data || {});
        }
      };
    }

    if (updPolicySelect) {
      updPolicySelect.addEventListener('change', async () => {
        if (updaterUiState.busy) {
          if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          return;
        }
        try {
          const res = await callUpdaterApi('set_config', { policy: updPolicySelect.value });
          if (res) {
            renderUpdaterUi(res);
            if (res.should_auto_apply) scheduleIdleAutoUpdate(res);
          }
          showToast('已保存更新策略');
        } catch (err) {
          showToast('保存策略失败：' + String((err && err.message) || err));
        }
      });
    }

    if (updChannelSelect) {
      updChannelSelect.addEventListener('change', async () => {
        if (updaterUiState.busy) {
          if (updaterUiState.data) renderUpdaterUi(updaterUiState.data);
          return;
        }
        try {
          const res = await callUpdaterApi('set_config', { channel: updChannelSelect.value });
          if (res) renderUpdaterUi(res);
          showToast(`已切换至 ${updChannelSelect.value} 通道`);
        } catch (err) {
          showToast('切换通道失败：' + String((err && err.message) || err));
        }
      });
    }

    if (updSaveMirrorBtn && updMirrorInput) {
      updSaveMirrorBtn.onclick = async () => {
        if (updaterUiState.busy) return;
        clearUpdaterConfirmState();
        updaterUiState.lastActionError = '';
        try {
          const res = await callUpdaterApi('set_config', { mirror_url: updMirrorInput.value.trim() });
          if (res) renderUpdaterUi(res);
          showToast(updMirrorInput.value.trim() ? '已保存自定义镜像加速地址' : '已恢复默认直连 GitHub');
        } catch (err) {
          showToast('镜像地址无效：' + String((err && err.message) || err));
        }
      };
    }

    if (updPopover) {
      const chips = updPopover.querySelectorAll('.upd-mirror-chips button[data-mirror]');
      chips.forEach((btn) => {
        btn.onclick = async () => {
          if (updaterUiState.busy) return;
          const val = btn.getAttribute('data-mirror') || '';
          if (updMirrorInput) updMirrorInput.value = val;
          clearUpdaterConfirmState();
          updaterUiState.lastActionError = '';
          try {
            const res = await callUpdaterApi('set_config', { mirror_url: val });
            if (res) renderUpdaterUi(res);
            showToast(val ? `已启用镜像 ${val}` : '已切换为直连 GitHub');
          } catch (err) {
            showToast('镜像设置失败：' + String((err && err.message) || err));
          }
        };
      });
    }

    if (updDismissNoticeBtn) {
      updDismissNoticeBtn.onclick = async () => {
        try {
          const res = await callUpdaterApi('set_config', { clear_host_reload_notice: true });
          if (res) renderUpdaterUi(res);
        } catch (_) {}
      };
    }

    // Delayed, non-blocking startup check (respects 6h cache & policy='off')
    if (!_IS_REMOTE_GUEST_PAGE) {
      setTimeout(async () => {
        await refreshUpdaterStatus(false, false);
        if (updaterUiState.data && updaterUiState.data.policy !== 'off') {
          await refreshUpdaterStatus(true, false);
        }
      }, 4500);
      // Lightweight local-only status re-check on tab focus (0 network calls) so stale tabs
      // immediately switch their badge to "↻ 刷新" after an upgrade in another tab / CLI.
      document.addEventListener('visibilitychange', () => {
        if (document.visibilityState !== 'visible' || _IS_REMOTE_GUEST_PAGE) return;
        if (updaterUiState.busy || hasPendingUpdaterConfirm()) return;
        const now = Date.now();
        if (now - (updaterUiState.lastLocalStatusPollAt || 0) < 15000) return;
        refreshUpdaterStatus(false, false);
      });
    }
  </script>
</body>
</html>
"""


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
