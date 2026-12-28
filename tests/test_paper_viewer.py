"""Automated tests for paper_viewer.py, requirements.txt, and zh_template.json."""

from __future__ import annotations

import ast
import base64
import concurrent.futures
import http.client
import http.server
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

import pymupdf
import paper_lock
import paper_viewer


def make_test_pdf(path: Path, *, with_margin_lineno: bool = True) -> None:
    """Create a synthetic two-page academic PDF covering layout, links, digits, and rotated text."""
    doc = pymupdf.open()
    p1 = doc.new_page(width=612, height=792)

    if with_margin_lineno:
        for idx, y in enumerate(range(170, 350, 14)):
            p1.insert_text((32, y), f"{idx:03d}", fontsize=8)

    # Non-anonymous title (16pt) + smaller author/affiliation lines (10-11pt)
    p1.insert_text((120, 60), "A Novel Method for Paper Auditing", fontsize=16)
    p1.insert_text((180, 88), "Alice Smith, Bob Jones", fontsize=11)
    p1.insert_text((170, 104), "Department of Computer Science, MIT", fontsize=10)

    # Abstract & section prose starting with "References ..."
    p1.insert_text((54, 170), "Abstract", fontsize=12)
    p1.insert_text((54, 190), "This paper studies automated auditing. It finds real bugs.", fontsize=10)
    p1.insert_text((54, 230), "1 Introduction", fontsize=12)
    p1.insert_text((54, 250), "References to prior work show that many viewers have subtle bugs.", fontsize=10)
    p1.insert_text((54, 266), "We evaluate ten properties in detail. First sentence. Second sentence.", fontsize=10)

    # Left-column body digits at ICML x=54pt (must NOT be stripped as margin line numbers)
    p1.insert_text((54, 310), "1", fontsize=9)
    p1.insert_text((72, 310), "Baseline model score 80.5", fontsize=9)
    p1.insert_text((54, 324), "12", fontsize=9)
    p1.insert_text((72, 324), "Improved model score 91.2", fontsize=9)

    # Vertical 90-degree rotated figure y-axis label
    p1.insert_text((100, 500), "Accuracy (%)", fontsize=10, rotate=90)

    # Page 2
    p2 = doc.new_page(width=612, height=792)
    p2.insert_text((54, 100), "2 Method", fontsize=12)
    p2.insert_text(
        (54, 120),
        "Sentence one. Sentence two. Sentence three. Sentence four. Sentence five.",
        fontsize=10,
    )
    p2.insert_text((72, 600), "Target section near bottom of page 2.", fontsize=10)

    # Links on page 1 (reload page 0 after new_page)
    p1 = doc[0]
    p1.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(54, 520, 150, 535), "uri": "HTTPS://EXAMPLE.COM/UPPER"})
    p1.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(160, 520, 260, 535), "uri": "https://example.com/lower"})
    p1.insert_link({"kind": pymupdf.LINK_URI, "from": pymupdf.Rect(270, 520, 350, 535), "uri": "javascript:alert(1)"})
    p1.insert_link({"kind": pymupdf.LINK_GOTO, "from": pymupdf.Rect(54, 540, 150, 555), "page": 1, "to": pymupdf.Point(72, 600)})

    doc.save(path)
    doc.close()


class _ServerTestMixin:
    """Helper mixin spinning up a local ThreadingHTTPServer against a temp directory."""

    def start_test_server(self, work_dir: Path, default_file: str, explicit_zh: Path | None = None):
        self._orig_state = (
            paper_viewer.PAPER_DIR,
            paper_viewer.DEFAULT_FILE,
            paper_viewer.EXPLICIT_ZH_PATH,
            paper_viewer.SESSION_TOKEN,
        )
        paper_viewer.PAPER_DIR = work_dir.resolve()
        paper_viewer.DEFAULT_FILE = default_file
        paper_viewer.EXPLICIT_ZH_PATH = explicit_zh.resolve() if explicit_zh else None
        paper_viewer.SESSION_TOKEN = "test-session-token-xyz-123456"
        paper_viewer._page_cache.clear()
        paper_viewer._meta_cache.clear()
        paper_viewer._text_cache.clear()
        paper_viewer._region_cache.clear()

        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), paper_viewer.ViewerHandler)
        self.port = self.server.server_address[1]
        self.server_thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.server_thread.start()

    def stop_test_server(self):
        if hasattr(self, "server") and self.server is not None:
            self.server.shutdown()
            self.server.server_close()
            self.server_thread.join(timeout=3)
        if hasattr(self, "_orig_state"):
            (
                paper_viewer.PAPER_DIR,
                paper_viewer.DEFAULT_FILE,
                paper_viewer.EXPLICIT_ZH_PATH,
                paper_viewer.SESSION_TOKEN,
            ) = self._orig_state

    def request(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = dict(headers or {})
        if body is not None and "Content-Length" not in hdrs:
            hdrs["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read()
        resp_headers = {k.lower(): v for k, v in resp.getheaders()}
        conn.close()
        return resp.status, resp_headers, raw

    def authed_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        h = {
            "Content-Type": "application/json",
            "X-Viewer-Token": paper_viewer.SESSION_TOKEN,
            "Origin": f"http://127.0.0.1:{self.port}",
        }
        if extra:
            h.update(extra)
        return h


class TestSecurityAndHeaders(unittest.TestCase, _ServerTestMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_sec_"))
        self.pdf = self.tmp / "paper.pdf"
        make_test_pdf(self.pdf)
        (self.tmp / "paper.tex").write_text(
            "\\begin{document}\n\\section{Introduction}\nHello world.\n\\end{document}\n",
            encoding="utf-8",
        )
        (self.tmp / "paper_zh.json").write_text(
            json.dumps({
                "file": "paper.pdf",
                "items": [{"id": "1-P1", "page": 1, "section": "§1", "title": "Intro", "anchor": "Introduction", "zh": "你好。"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        self.start_test_server(self.tmp, "paper.pdf")

    def tearDown(self):
        self.stop_test_server()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_index_security_headers_and_csp_nonce(self):
        status, headers, raw = self.request("GET", "/")
        self.assertEqual(status, 200)
        self.assertEqual(headers.get("x-content-type-options"), "nosniff")
        self.assertEqual(headers.get("x-frame-options"), "SAMEORIGIN")
        self.assertEqual(headers.get("referrer-policy"), "no-referrer")
        csp = headers.get("content-security-policy", "")
        m = re.search(r"script-src 'nonce-([^']+)'", csp)
        self.assertIsNotNone(m, f"Missing script-src nonce in CSP: {csp}")
        html = raw.decode("utf-8")
        self.assertIn(f'<script nonce="{m.group(1)}">', html)
        self.assertIn(json.dumps(paper_viewer.SESSION_TOKEN), html)
        self.assertNotIn("__CSP_NONCE__", html)
        self.assertNotIn("__VIEWER_SESSION_TOKEN__", html)
        # Ensure HTML body contains no inline event attributes that CSP would block
        body_html = html.split("<script", 1)[0]
        self.assertIsNone(re.search(r"\son[a-z]+\s*=", body_html, re.IGNORECASE))

    def test_invalid_host_rejected_for_get_and_post(self):
        st_get, _, _ = self.request("GET", "/api/meta", headers={"Host": f"evil.example:{self.port}"})
        self.assertEqual(st_get, 403)
        body = json.dumps({"file": "paper.pdf", "action": "lock", "ids": ["1-P1"]}).encode("utf-8")
        st_post, _, _ = self.request(
            "POST",
            "/api/locks",
            body=body,
            headers=self.authed_headers({"Host": f"evil.example:{self.port}"}),
        )
        self.assertEqual(st_post, 403)

    def test_post_locks_csrf_origin_content_type_token_and_size_checks(self):
        body = json.dumps({"file": "paper.pdf", "action": "lock", "ids": ["1-P1"]}).encode("utf-8")

        # Cross-origin Origin rejected
        st, _, _ = self.request("POST", "/api/locks", body=body, headers=self.authed_headers({"Origin": "https://untrusted.example"}))
        self.assertEqual(st, 403)

        # Cross-origin Referer (when Origin absent) rejected
        hdr_ref = {"Content-Type": "application/json", "X-Viewer-Token": paper_viewer.SESSION_TOKEN, "Referer": "https://untrusted.example/x"}
        st, _, _ = self.request("POST", "/api/locks", body=body, headers=hdr_ref)
        self.assertEqual(st, 403)

        # Simple CORS Content-Type text/plain rejected with 415
        st, _, _ = self.request("POST", "/api/locks", body=body, headers=self.authed_headers({"Content-Type": "text/plain"}))
        self.assertEqual(st, 415)

        # Missing or wrong X-Viewer-Token rejected with 403
        st, _, _ = self.request("POST", "/api/locks", body=body, headers={"Content-Type": "application/json", "Origin": f"http://127.0.0.1:{self.port}"})
        self.assertEqual(st, 403)
        st, _, _ = self.request("POST", "/api/locks", body=body, headers=self.authed_headers({"X-Viewer-Token": "wrong-token"}))
        self.assertEqual(st, 403)

        # Oversized Content-Length rejected with 413 without reading huge payload
        st, _, _ = self.request(
            "POST",
            "/api/locks",
            body=b"",
            headers=self.authed_headers({"Content-Length": str(paper_viewer.MAX_POST_BODY_BYTES + 1)}),
        )
        self.assertEqual(st, 413)

        # Negative / non-int Content-Length rejected with 400
        for bad_len in ("-5", "not-a-number"):
            st, _, _ = self.request("POST", "/api/locks", body=b"", headers=self.authed_headers({"Content-Length": bad_len}))
            self.assertEqual(st, 400)

    def test_path_traversal_query_param_rejected(self):
        for bad in ("../../etc/passwd", "..\\secret.pdf", "sub/paper.pdf"):
            st, _, _ = self.request("GET", f"/api/meta?file={bad}")
            self.assertEqual(st, 400)


class TestLocksApiAndConcurrency(unittest.TestCase, _ServerTestMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_lock_"))
        self.pdf_a = self.tmp / "paperA.pdf"
        self.pdf_b = self.tmp / "paperB.pdf"
        make_test_pdf(self.pdf_a)
        make_test_pdf(self.pdf_b)

        # Place custom .tex ONLY in a subdirectory (no sibling paperA.tex) and reference it via zh.json "tex"
        src_dir = self.tmp / "src"
        src_dir.mkdir()
        self.custom_tex = src_dir / "custom_main.tex"
        self.custom_tex.write_text(
            "\\begin{document}\n"
            + "\n".join(f"\\section{{Sec {i}}}\nParagraph {i} body content for testing.\n" for i in range(1, 16))
            + "\n\\end{document}\n",
            encoding="utf-8",
        )

        items = [
            {"id": f"P{i}", "page": 1, "section": f"§{i}", "title": f"Sec {i}", "anchor": f"Sec {i}", "zh": f"第 {i} 段。"}
            for i in range(1, 16)
        ]
        items.append({"id": "GhostItem", "page": 2, "section": "§99", "title": "Missing", "anchor": "Nonexistent Heading XYZ", "zh": "不存在。"})
        self.zh_a = self.tmp / "paperA_zh.json"
        self.zh_a.write_text(
            json.dumps({"file": "paperA.pdf", "tex": "src/custom_main.tex", "items": items}, ensure_ascii=False),
            encoding="utf-8",
        )
        self.start_test_server(self.tmp, "paperA.pdf", explicit_zh=self.zh_a)

    def tearDown(self):
        self.stop_test_server()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_concurrent_post_locks_no_500_no_lost_updates(self):
        def lock_one(pid: str):
            body = json.dumps({"file": "paperA.pdf", "action": "lock", "ids": [pid]}).encode("utf-8")
            return self.request("POST", "/api/locks", body=body, headers=self.authed_headers())

        with concurrent.futures.ThreadPoolExecutor(max_workers=15) as ex:
            results = list(ex.map(lock_one, [f"P{i}" for i in range(1, 16)]))

        for st, _, raw in results:
            self.assertEqual(st, 200, f"Unexpected status {st}: {raw}")

        st, _, raw = self.request("GET", "/api/locks?file=paperA.pdf")
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(len(data["locked_ids"]), 15)

    def test_unknown_action_and_invalid_payloads_return_400_and_preserve_locks(self):
        # Lock P2 first
        st, _, _ = self.request(
            "POST",
            "/api/locks",
            body=json.dumps({"file": "paperA.pdf", "action": "lock", "ids": ["P2"]}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st, 200)

        # Unknown action must return 400 and NEVER silently unlock P2
        st, _, _ = self.request(
            "POST",
            "/api/locks",
            body=json.dumps({"file": "paperA.pdf", "action": "unknown_noop", "ids": ["P2"]}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st, 400)

        # Verify P2 is still locked
        st, _, raw = self.request("GET", "/api/locks?file=paperA.pdf")
        self.assertIn("P2", json.loads(raw.decode("utf-8"))["locked_ids"])

        # Bare string ids, invalid mode, list root, invalid JSON -> all 400
        bad_bodies = [
            json.dumps({"file": "paperA.pdf", "action": "lock", "ids": "P2"}).encode("utf-8"),
            json.dumps({"file": "paperA.pdf", "action": "set_mode", "mode": "bogus"}).encode("utf-8"),
            b"[]",
            b"{invalid",
        ]
        for b in bad_bodies:
            st, _, _ = self.request("POST", "/api/locks", body=b, headers=self.authed_headers())
            self.assertEqual(st, 400)

    def test_explicit_zh_does_not_hijack_other_pdf_or_cross_write_locks(self):
        # paperB has no companion JSON; EXPLICIT_ZH_PATH belongs to paperA.pdf
        st, _, raw = self.request("GET", "/api/zh?file=paperB.pdf")
        self.assertEqual(st, 200)
        zh_b = json.loads(raw.decode("utf-8"))
        self.assertFalse(zh_b["available"])

        # If paperB_zh.json IS present, resolve_zh_path should pick it instead of paperA_zh.json
        (self.tmp / "paperB_zh.json").write_text(
            json.dumps({"file": "paperB.pdf", "items": [{"id": "B1", "page": 1, "section": "§1", "title": "B", "anchor": "Abstract", "zh": "乙。"}]}),
            encoding="utf-8",
        )
        st, _, raw = self.request("GET", "/api/zh?file=paperB.pdf")
        self.assertEqual(st, 200)
        zh_b2 = json.loads(raw.decode("utf-8"))
        self.assertTrue(zh_b2["available"])
        self.assertEqual([it["id"] for it in zh_b2["items"]], ["B1"])

    def test_resolve_zh_path_multi_pdf_no_default_and_omitted_file_field(self):
        # External companion JSONs outside PAPER_DIR
        ext_dir = self.tmp / "ext"
        ext_dir.mkdir()
        ext_a_with_file = ext_dir / "ext_A_zh.json"
        ext_a_with_file.write_text(
            json.dumps({"file": "paperA.pdf", "items": [{"id": "P1", "page": 1, "anchor": "Sec 1", "zh": "甲。"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        ext_a_nofile = ext_dir / "ext_A_nofile_zh.json"
        ext_a_nofile.write_text(
            json.dumps({"items": [{"id": "P1", "page": 1, "anchor": "Sec 1", "zh": "甲无file。"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        zh_b = self.tmp / "paperB_zh.json"
        zh_b.write_text(
            json.dumps({"file": "paperB.pdf", "items": [{"id": "B1", "page": 1, "anchor": "Abstract", "zh": "乙。"}]}, ensure_ascii=False),
            encoding="utf-8",
        )

        # Case (i): --paper-dir <dir> --zh ext_A_zh.json (DEFAULT_FILE == "")
        paper_viewer.DEFAULT_FILE = ""
        paper_viewer.EXPLICIT_ZH_PATH = ext_a_with_file.resolve()
        self.assertEqual(paper_viewer.resolve_zh_path(self.pdf_a), ext_a_with_file.resolve())
        self.assertEqual(paper_viewer.resolve_zh_path(self.pdf_b), zh_b.resolve())
        zh_b.unlink()
        self.assertIsNone(paper_viewer.resolve_zh_path(self.pdf_b))

        # Case (ii): --pdf paperA.pdf --zh ext_A_nofile_zh.json (omits "file" field)
        zh_b.write_text(
            json.dumps({"file": "paperB.pdf", "items": [{"id": "B1", "page": 1, "anchor": "Abstract", "zh": "乙。"}]}, ensure_ascii=False),
            encoding="utf-8",
        )
        paper_viewer.DEFAULT_FILE = "paperA.pdf"
        paper_viewer.EXPLICIT_ZH_PATH = ext_a_nofile.resolve()
        self.assertEqual(paper_viewer.resolve_zh_path(self.pdf_a), ext_a_nofile.resolve())
        self.assertEqual(paper_viewer.resolve_zh_path(self.pdf_b), zh_b.resolve())
        zh_b.unlink()
        self.assertIsNone(paper_viewer.resolve_zh_path(self.pdf_b))
        # Ensure POST /api/locks on paperB.pdf does not cross-lock paperA's P1 from ext_A_nofile_zh.json
        st, _, raw = self.request(
            "POST",
            "/api/locks",
            body=json.dumps({"file": "paperB.pdf", "action": "lock", "ids": ["P1"]}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["locked_ids"], [])

        # Case (iii): single-PDF dir with DEFAULT_FILE == "" and omitted "file" -> unambiguous, uses EXPLICIT_ZH_PATH
        single_dir = Path(tempfile.mkdtemp(prefix="pv_single_"))
        try:
            only_pdf = single_dir / "only.pdf"
            make_test_pdf(only_pdf)
            paper_viewer.PAPER_DIR = single_dir.resolve()
            paper_viewer.DEFAULT_FILE = ""
            paper_viewer.EXPLICIT_ZH_PATH = ext_a_nofile.resolve()
            self.assertEqual(paper_viewer.resolve_zh_path(only_pdf), ext_a_nofile.resolve())
        finally:
            shutil.rmtree(single_dir, ignore_errors=True)

    def test_custom_tex_hint_honored_in_zh_companion_and_locks(self):
        st, _, raw = self.request("GET", "/api/zh?file=paperA.pdf")
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertEqual(data["tex"], "custom_main.tex")

        # Response includes unmatched & warnings arrays per shared contract, and locks P1 from src/custom_main.tex
        st, _, raw = self.request(
            "POST",
            "/api/locks",
            body=json.dumps({"file": "paperA.pdf", "action": "lock", "ids": ["P1", "GhostItem"]}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st, 200)
        ldata = json.loads(raw.decode("utf-8"))
        self.assertEqual(ldata["tex"], "custom_main.tex")
        self.assertIn("P1", ldata["locked_ids"])
        self.assertNotIn("GhostItem", ldata["locked_ids"])
        self.assertIn("GhostItem", ldata["unmatched"])
        self.assertTrue(ldata["warnings"])

    def test_set_mode_survives_broken_zh_json(self):
        self.zh_a.write_text("{broken json", encoding="utf-8")
        st, _, raw = self.request(
            "POST",
            "/api/locks",
            body=json.dumps({"file": "paperA.pdf", "action": "set_mode", "mode": "force_ask"}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(raw.decode("utf-8"))["mode"], "force_ask")


class TestMalformedJsonAndBom(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_json_"))
        self.pdf = self.tmp / "paper.pdf"
        make_test_pdf(self.pdf)
        self.zh = self.tmp / "paper_zh.json"
        self._orig = (paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE, paper_viewer.EXPLICIT_ZH_PATH)
        paper_viewer.PAPER_DIR = self.tmp.resolve()
        paper_viewer.DEFAULT_FILE = "paper.pdf"
        paper_viewer.EXPLICIT_ZH_PATH = None
        paper_viewer._region_cache.clear()

    def tearDown(self):
        paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE, paper_viewer.EXPLICIT_ZH_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_utf8_bom_json_loads_successfully(self):
        payload = {"file": "paper.pdf", "title_zh": "中文标题", "items": [{"id": "Abstract", "page": 1, "anchor": "Abstract", "zh": "摘要。"}]}
        self.zh.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload, ensure_ascii=False).encode("utf-8"))
        res = paper_viewer.get_zh_companion("paper.pdf")
        self.assertTrue(res["available"])
        self.assertEqual(res["title_zh"], "中文标题")
        self.assertEqual(len(res["items"]), 1)

    def test_malformed_json_structures_never_crash(self):
        # Syntax error & wrong top-level types return structured available=False + error
        for raw_bytes in (b'{"file": "paper.pdf", "items": [}', b"[]", b'{"file": "paper.pdf", "items": null}'):
            self.zh.write_bytes(raw_bytes)
            paper_viewer._region_cache.clear()
            res = paper_viewer.get_zh_companion("paper.pdf")
            self.assertFalse(res["available"])
            self.assertTrue(res.get("error"))

        # Malformed items / non-string anchor / bad sent_align safely sanitized without raising
        tricky = {
            "file": "paper.pdf",
            "items": [
                {"page": 1, "zh": "missing id"},
                "not-a-dict",
                {"id": "Abstract", "page": "bad", "anchor": 123, "zh": "摘要第一句。摘要第二句。", "sent_align": [0, 1]},
            ],
        }
        self.zh.write_text(json.dumps(tricky, ensure_ascii=False), encoding="utf-8")
        paper_viewer._region_cache.clear()
        res = paper_viewer.get_zh_companion("paper.pdf")
        self.assertTrue(res["available"])
        self.assertEqual([it["id"] for it in res["items"]], ["Abstract"])
        self.assertEqual(res["items"][0]["page"], 1)
        self.assertTrue(res.get("warnings"))


class TestParsingTextLayerAndAlignment(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_parse_"))
        self.pdf = self.tmp / "syn.pdf"
        make_test_pdf(self.pdf, with_margin_lineno=True)
        self._orig = (paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE, paper_viewer.EXPLICIT_ZH_PATH)
        paper_viewer.PAPER_DIR = self.tmp.resolve()
        paper_viewer.DEFAULT_FILE = "syn.pdf"
        paper_viewer.EXPLICIT_ZH_PATH = None
        paper_viewer._meta_cache.clear()
        paper_viewer._text_cache.clear()
        paper_viewer._region_cache.clear()

    def tearDown(self):
        paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE, paper_viewer.EXPLICIT_ZH_PATH = self._orig
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_uri_links_case_insensitive_and_javascript_blocked(self):
        meta = paper_viewer.get_meta("syn.pdf")
        uris = [lnk["u"] for lnk in meta["links"][0] if lnk["t"] == "uri"]
        self.assertIn("HTTPS://EXAMPLE.COM/UPPER", uris)
        self.assertIn("https://example.com/lower", uris)
        self.assertFalse(any(u.lower().startswith("javascript:") for u in uris))

    def test_text_layer_preserves_body_digits_strips_margin_lineno_and_skips_rotated_text(self):
        tl = paper_viewer.get_text_layer("syn.pdf")
        runs = tl["pages"][0]["runs"]
        texts = [r[4] for r in runs]
        joined = " | ".join(texts)

        # Left-margin digits at x=54pt preserved
        self.assertTrue(any("1 Introduction" in t or t == "1" for t in texts), f"Missing section '1': {texts}")
        self.assertTrue(any("12" in t for t in texts), f"Missing table row '12': {texts}")
        # Margin line numbers (000, 001, ...) at x=32pt stripped
        self.assertNotIn("000", joined)
        self.assertNotIn("001", joined)
        # Rotated 90-deg y-axis label excluded (no huge horizontal box)
        self.assertNotIn("Accuracy (%)", joined)
        for r in runs:
            self.assertFalse(r[3] > r[2] * 1.8 and r[3] > 20, f"Degenerate tall run leaked: {r}")

    def test_snapshot_waits_for_recompile(self):
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "writing.pdf"
            pdf.write_bytes(b"")
            with mock.patch.object(paper_viewer.time, "sleep", side_effect=lambda _: pdf.write_bytes(b"%PDF-1.7\n%%EOF")):
                data, *_, stable = paper_viewer._read_pdf_snapshot(pdf)
            self.assertTrue(stable)
            self.assertTrue(data.endswith(b"%%EOF"))
            pdf.write_bytes(b"")
            with self.assertRaisesRegex(ValueError, "PDF 正在"):
                paper_viewer._read_pdf_snapshot(pdf)

    def test_non_anonymous_title_and_references_prose_not_truncated(self):
        items = [
            {"id": "Title", "page": 1, "section": "标题", "title": "Title", "anchor": "A Novel Method for Paper Auditing", "zh": "论文标题。"},
            {"id": "Abstract", "page": 1, "section": "摘要", "title": "Abstract", "anchor": "Abstract", "zh": "摘要第一句。摘要第二句。"},
            {"id": "1-P1", "page": 1, "section": "§1", "title": "Intro", "anchor": "1 Introduction", "zh": "前人工作。十个属性。第一句。第二句。"},
        ]
        _, smap = paper_viewer.build_regions(self.pdf, self.pdf.stat().st_mtime, 1.0, items)
        title_text = " ".join(s["text"] for s in smap["Title"]["en_sents"])
        self.assertIn("Novel Method", title_text)
        self.assertNotIn("Alice Smith", title_text)
        self.assertNotIn("MIT", title_text)

        intro_text = " ".join(s["text"] for s in smap["1-P1"]["en_sents"])
        self.assertIn("References to prior work", intro_text)
        self.assertIn("evaluate ten properties", intro_text)

    def test_align_zh_en_ratio_gt_3_covers_all_english_sentences(self):
        zh2 = ["第一句总结前半部分。", "第二句总结后半部分。"]
        en10 = [f"Sentence {i} describes detail {i}." for i in range(10)]
        mapping = paper_viewer._align_zh_en(zh2, en10)
        covered = sorted(set(sum(mapping, [])))
        self.assertEqual(covered, list(range(10)))

    def test_zh_en_hints_generic_and_deduplicated(self):
        self.assertEqual(len(paper_viewer.ZH_EN_HINTS), len(set(paper_viewer.ZH_EN_HINTS)))
        zh_terms = {zh for zh, _ in paper_viewer.ZH_EN_HINTS}
        for private_term in ("融合器", "直读", "盲答", "轮转"):
            self.assertNotIn(private_term, zh_terms)


class TestCacheConcurrencyAndStatusCodes(unittest.TestCase, _ServerTestMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_cache_"))
        self.pdf = self.tmp / "paper.pdf"
        make_test_pdf(self.pdf)
        self.start_test_server(self.tmp, "paper.pdf")

    def tearDown(self):
        self.stop_test_server()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_stale_mtime_eviction_and_lru_bounds(self):
        for i in range(3):
            t_val = time.time() + (i + 1) * 10
            os.utime(self.pdf, (t_val, t_val))
            paper_viewer.render_page_svg("paper.pdf", 0)
            paper_viewer.render_page_png("paper.pdf", 0)
            paper_viewer.get_text_layer("paper.pdf")
        self.assertEqual(len(paper_viewer._page_cache), 2)
        self.assertEqual(len(paper_viewer._text_cache), 1)

        lru = paper_viewer._LRUCache(max_items=2, max_bytes=10, size_fn=len)
        lru["a"] = b"123456"
        lru["b"] = b"123456"  # exceeds 10 bytes -> evicts "a"
        self.assertNotIn("a", lru)
        self.assertIn("b", lru)

    def test_concurrent_mixed_http_reads_and_status_codes(self):
        endpoints = ["/api/meta", "/api/text", "/api/zh", "/api/page/0.svg", "/api/page/0.png", "/api/search?q=auditing"]
        def hit(idx: int):
            return self.request("GET", endpoints[idx % len(endpoints)])[0]

        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
            codes = list(ex.map(hit, range(24)))
        self.assertTrue(all(c == 200 for c in codes), f"Non-200 codes: {codes}")

        self.assertEqual(self.request("GET", "/api/page/abc.svg")[0], 400)
        self.assertEqual(self.request("GET", "/api/page/999.svg")[0], 404)
        self.assertEqual(self.request("GET", "/api/page/-1.svg")[0], 404)
        self.assertEqual(self.request("GET", "/api/does_not_exist")[0], 404)


class TestCliPackagingAndFrontend(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_cli_"))
        self.pdf = self.tmp / "PaperUpper.PDF"
        make_test_pdf(self.pdf)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_cli_validation_rejects_bad_paths_and_ports(self):
        viewer_py = str(ROOT_DIR / "paper_viewer.py")
        bad_cases = [
            ["--paper-dir", str(self.tmp / "missing")],
            ["--pdf", str(self.tmp)],
            ["--pdf", str(self.pdf), "--zh", str(self.tmp / "missing_zh.json")],
            ["--paper-dir", str(self.tmp), "--port", "99999"],
            ["--paper-dir", str(self.tmp), "--port", "-1"],
            ["--paper-dir", str(self.tmp), "--default", "../escape.pdf"],
        ]
        for args in bad_cases:
            res = subprocess.run([sys.executable, "-B", viewer_py, *args], capture_output=True, text=True, timeout=10)
            self.assertNotEqual(res.returncode, 0, f"Expected non-zero exit for args={args}")

    def test_cli_port_zero_prints_real_ephemeral_port(self):
        viewer_py = str(ROOT_DIR / "paper_viewer.py")
        proc = subprocess.Popen(
            [sys.executable, "-B", viewer_py, "--pdf", str(self.pdf), "--port", "0"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        try:
            line = proc.stdout.readline().strip() if proc.stdout else ""
            m = re.search(r"http://127\.0\.0\.1:(\d+)", line)
            self.assertIsNotNone(m, f"Unexpected startup stdout: {line!r}")
            self.assertGreater(int(m.group(1)), 0)
        finally:
            proc.terminate()
            proc.communicate(timeout=5)

    def test_case_insensitive_pdf_listing_and_empty_dir_error(self):
        orig = (paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE)
        try:
            paper_viewer.PAPER_DIR = self.tmp.resolve()
            paper_viewer.DEFAULT_FILE = ""
            self.assertIn("PaperUpper.PDF", paper_viewer.list_pdfs())

            empty = self.tmp / "empty"
            empty.mkdir()
            paper_viewer.PAPER_DIR = empty.resolve()
            with self.assertRaises(FileNotFoundError) as ctx:
                paper_viewer.resolve_pdf(None)
            self.assertIn("No PDF files found", str(ctx.exception))
        finally:
            paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE = orig

    def test_packaging_requirements_template_and_future_annotations(self):
        req_text = (ROOT_DIR / "requirements.txt").read_text(encoding="utf-8")
        self.assertIn("pymupdf>=1.24.0,<2.0", req_text)

        tmpl = json.loads((ROOT_DIR / "zh_template.json").read_text(encoding="utf-8"))
        self.assertIsInstance(tmpl, dict)
        self.assertIn("file", tmpl)
        self.assertIn("tex", tmpl)
        self.assertIn("title_zh", tmpl)
        self.assertIsInstance(tmpl.get("items"), list)
        self.assertTrue(any("sent_align" in it for it in tmpl["items"]))

        tree = ast.parse((ROOT_DIR / "paper_viewer.py").read_text(encoding="utf-8"))
        has_future = any(
            isinstance(n, ast.ImportFrom) and n.module == "__future__" and any(a.name == "annotations" for a in n.names)
            for n in tree.body
        )
        self.assertTrue(has_future, "Missing `from __future__ import annotations`")

    def test_frontend_xss_and_js_syntax_contracts(self):
        html = paper_viewer.render_viewer_html(mode="http", viewer_token="tok", csp_nonce="nonce123")
        # No dynamic template interpolation inside .innerHTML = `...${...}...`
        for m in re.finditer(r"\.innerHTML\s*=\s*`([^`]*)`", html):
            tpl = m.group(1)
            # Only numeric count interpolations like `${cnt}/${ids.length}` are allowed if any
            for expr in re.findall(r"\$\{([^}]+)\}", tpl):
                self.assertIn(expr.strip(), {"cnt", "ids.length"}, f"Unsafe innerHTML interpolation: {expr!r}")

        # Required frontend fix & MCP App dual-mode markers
        for marker in (
            "X-Viewer-Token",
            "AbortController",
            "fileSwitchEpoch",
            "document.hidden",
            "zhFilterMode === 'locked'",
            "scrollRatioY",
            "itemMatchesPage",
            "window.addEventListener('blur'",
            "suppressAutoFollowBriefly",
            "lockSecList.textContent = ''",
            "__CHENGMEN_MCP_BRIDGE__",
            "app_get_page_svg",
            "app_get_page_png",
            "app_get_text_layer",
            "app_update_locks",
            "app_select_paper",
            "app_get_state",
            "app_save_state",
            "openFileInAuxPane",
            "updateModelContext",
            "sendMessage",
            "openLink",
            "URL.createObjectURL",
            "revokeObjectURL",
            "--color-background-primary",
            "--color-text-primary",
            "--color-border-primary",
            "--font-sans",
        ):
            self.assertIn(marker, html)

        # If node is installed, verify extracted JS compiles cleanly with `node --check`
        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
            self.assertGreaterEqual(len(scripts), 1)
            for idx, js_src in enumerate(scripts):
                js_file = self.tmp / f"viewer_check_{idx}.js"
                js_file.write_text(js_src, encoding="utf-8")
                chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                self.assertEqual(chk.returncode, 0, f"JS syntax check failed (script {idx}):\n{chk.stderr}")


class TestStatelessExportsAndMcpApp(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_mcp_"))
        self.dir_a = self.tmp / "projA"
        self.dir_b = self.tmp / "projB"
        self.dir_a.mkdir()
        self.dir_b.mkdir()
        self.pdf_a = self.dir_a / "main.pdf"
        self.pdf_b = self.dir_b / "main.pdf"
        self.pdf_upper = self.dir_a / "Extra.PDF"
        make_test_pdf(self.pdf_a)
        make_test_pdf(self.pdf_b)
        make_test_pdf(self.pdf_upper)

        (self.dir_a / "main.tex").write_text(
            "\\begin{document}\n\\begin{abstract}\nThis paper studies automated auditing.\n\\end{abstract}\n\\end{document}\n",
            encoding="utf-8",
        )
        self.zh_a = self.dir_a / "main_zh.json"
        self.zh_a.write_text(
            json.dumps({
                "file": "main.pdf",
                "tex": "main.tex",
                "title_zh": "论文 A 中文标题",
                "items": [{"id": "Abstract", "page": 1, "section": "摘要", "title": "Abstract", "anchor": "Abstract", "zh": "摘要第一句。摘要第二句。"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        # Ensure projB has a distinct companion JSON with same PDF filename "main.pdf"
        self.zh_b = self.dir_b / "main_zh.json"
        self.zh_b.write_text(
            json.dumps({
                "file": "main.pdf",
                "title_zh": "论文 B 中文标题",
                "items": [{"id": "Abstract", "page": 1, "section": "摘要", "title": "Abstract", "anchor": "Abstract", "zh": "乙论文摘要。"}],
            }, ensure_ascii=False),
            encoding="utf-8",
        )

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_list_pdfs_in_and_resolve_zh_path_for_are_stateless(self):
        orig_dir = paper_viewer.PAPER_DIR
        pdfs = paper_viewer.list_pdfs_in(self.dir_a)
        self.assertEqual([p.name for p in pdfs], ["Extra.PDF", "main.pdf"])
        self.assertEqual(paper_viewer.PAPER_DIR, orig_dir)

        self.assertEqual(paper_viewer.resolve_zh_path_for(self.pdf_a), self.zh_a.resolve())
        self.assertEqual(paper_viewer.resolve_zh_path_for(self.pdf_b), self.zh_b.resolve())
        self.assertIsNone(paper_viewer.resolve_zh_path_for(self.pdf_upper, explicit_zh=self.zh_a))

    def test_get_meta_for_and_get_zh_for_contract_and_cross_dir_cache_isolation(self):
        meta_a = paper_viewer.get_meta_for(self.pdf_a)
        for key in ("file", "pdf_path", "paper_dir", "pages", "sizes", "links", "files", "mtime", "tex_path", "tex_uri"):
            self.assertIn(key, meta_a, f"Missing key {key!r} in get_meta_for")
        self.assertEqual(meta_a["file"], "main.pdf")
        self.assertEqual(Path(meta_a["pdf_path"]), self.pdf_a.resolve())
        self.assertEqual(Path(meta_a["paper_dir"]), self.dir_a.resolve())
        self.assertEqual(meta_a["pages"], meta_a["sizes"])
        self.assertTrue(meta_a["tex_uri"].startswith("file://"))
        self.assertIn("Extra.PDF", meta_a["files"])

        meta_b = paper_viewer.get_meta_for(self.pdf_b)
        self.assertEqual(Path(meta_b["pdf_path"]), self.pdf_b.resolve())
        self.assertEqual(meta_b["tex_uri"], "")

        zh_a = paper_viewer.get_zh_for(self.pdf_a)
        for key in ("available", "items", "regions", "sentences", "locks", "mode", "tex", "tex_path", "tex_uri", "title_zh", "error", "note", "warnings"):
            self.assertIn(key, zh_a, f"Missing key {key!r} in get_zh_for")
        self.assertTrue(zh_a["available"])
        self.assertEqual(zh_a["title_zh"], "论文 A 中文标题")
        self.assertTrue(zh_a["tex_uri"].startswith("file://"))
        self.assertIn("Abstract", zh_a["sentences"])

        zh_b = paper_viewer.get_zh_for(self.pdf_b)
        self.assertTrue(zh_b["available"])
        self.assertEqual(zh_b["title_zh"], "论文 B 中文标题")

        # Missing companion JSON still satisfies contract keys
        zh_missing = paper_viewer.get_zh_for(self.pdf_upper)
        self.assertFalse(zh_missing["available"])
        for key in ("items", "regions", "sentences", "locks", "mode", "tex", "tex_path", "tex_uri", "title_zh", "error", "note", "warnings"):
            self.assertIn(key, zh_missing)

    def test_render_page_svg_png_and_text_layer_for(self):
        svg = paper_viewer.render_page_svg_for(self.pdf_a, 0)
        self.assertIsInstance(svg, str)
        self.assertIn("<svg", svg)
        with self.assertRaises(IndexError):
            paper_viewer.render_page_svg_for(self.pdf_a, 99)

        png_b64 = paper_viewer.render_page_png_b64_for(self.pdf_a, 0, zoom=1.5)
        png_bytes = base64.b64decode(png_b64)
        self.assertTrue(png_bytes.startswith(b"\x89PNG\r\n\x1a\n"))

        tl_single = paper_viewer.get_text_layer_for(self.pdf_a, page_idx=0)
        self.assertEqual(tl_single["page"], 0)
        self.assertIn("runs", tl_single)
        self.assertIn("mtime", tl_single)
        self.assertNotIn("pages", tl_single)

        tl_all = paper_viewer.get_text_layer_for(self.pdf_a, page_idx=None)
        self.assertEqual(len(tl_all["pages"]), 2)

        with self.assertRaises(IndexError):
            paper_viewer.get_text_layer_for(self.pdf_a, page_idx=5)

    def test_render_viewer_html_mcp_app_mode_csp_and_script_escaping(self):
        bridge_path = ROOT_DIR / "sidecars" / "paper_viewer" / "sidecar_bridge.js"
        self.assertTrue(bridge_path.is_file(), "Missing sidecars/paper_viewer/sidecar_bridge.js")
        bridge_js = bridge_path.read_text(encoding="utf-8")

        html_mcp = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js=bridge_js)
        self.assertLess(len(html_mcp.encode("utf-8")), 10 * 1024 * 1024)
        self.assertIn('window.__CHENGMEN_MODE__ = "mcp-app";', html_mcp)
        self.assertNotIn("nonce=", html_mcp)
        self.assertIsNone(re.search(r"<script[^>]+src=", html_mcp, re.IGNORECASE))
        self.assertIsNone(re.search(r"<link[^>]+href=", html_mcp, re.IGNORECASE))
        self.assertNotIn("__MCP_BRIDGE_BLOCK__", html_mcp)
        self.assertNotIn("__SCRIPT_NONCE_ATTR__", html_mcp)
        self.assertNotIn("__VIEWER_MODE__", html_mcp)
        self.assertNotIn("__VIEWER_SESSION_TOKEN__", html_mcp)

        # Ensure closing </script> inside bridge JS is safely escaped
        escaped_html = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js='const s = "</script><SCRIPT>";')
        self.assertIn(r"<\/script>", escaped_html)
        self.assertIn('const s = "<\\/script><SCRIPT>";', escaped_html)

        with self.assertRaises(ValueError):
            paper_viewer.render_viewer_html(mode="invalid")

        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html_mcp, re.DOTALL)
            self.assertEqual(len(scripts), 3)
            for idx, js_src in enumerate(scripts):
                js_file = self.tmp / f"mcp_html_script_{idx}.js"
                js_file.write_text(js_src, encoding="utf-8")
                chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                self.assertEqual(chk.returncode, 0, f"MCP App HTML script {idx} failed node --check:\n{chk.stderr}")

    def test_mcp_app_frontend_same_pdf_jump_startup_race_and_no_fetch(self):
        node_bin = shutil.which("node")
        if not node_bin:
            self.skipTest("node is not installed")

        bridge_js = """
(function () {
  let nextId = 1;
  const pending = new Map();
  const inListeners = new Set();
  const resListeners = new Set();
  const cancelListeners = new Set();
  const ctxListeners = new Set();
  let lastIn = null, lastRes = null, lastCtx = { theme: 'dark' };
  let connected = false;
  window.addEventListener('message', (ev) => {
    const msg = ev && ev.data;
    if (!msg || typeof msg !== 'object') return;
    if (msg.id !== undefined && pending.has(msg.id)) {
      const p = pending.get(msg.id);
      pending.delete(msg.id);
      if (msg.error) p.reject(new Error(msg.error.message || 'RPC error'));
      else p.resolve(msg.result);
      return;
    }
    if (msg.method === 'ui/notifications/tool-input') {
      lastIn = msg.params || {};
      inListeners.forEach((fn) => fn(lastIn));
    } else if (msg.method === 'ui/notifications/tool-result') {
      lastRes = msg.params || {};
      resListeners.forEach((fn) => fn(lastRes));
    }
  });
  function rpc(method, params) {
    return new Promise((resolve, reject) => {
      const id = nextId++;
      pending.set(id, { resolve, reject });
      window.parent.postMessage({ jsonrpc: '2.0', id, method, params });
    });
  }
  const ready = rpc('ui/initialize', { protocolVersion: '2025-03-26' }).then((r) => {
    connected = true;
    if (r && r.hostContext) lastCtx = r.hostContext;
    window.parent.postMessage({ jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {} });
    return bridge;
  });
  const bridge = {
    ready,
    isConnected: () => connected,
    getConnectError: () => null,
    getCapabilities: () => ({ serverTools: true, message: true, updateModelContext: true, openLinks: false }),
    getHostContext: () => lastCtx,
    callTool: (name, args) => ready.then(() => rpc('tools/call', { name, arguments: args || {} })).then((r) => {
      if (r && r.isError) {
        const err = new Error((r.content && r.content[0] && r.content[0].text) || 'Tool error');
        err.isToolError = true;
        throw err;
      }
      return r && r.structuredContent !== undefined ? r.structuredContent : r;
    }),
    onToolInput: (fn) => { inListeners.add(fn); if (lastIn) fn(lastIn); return () => inListeners.delete(fn); },
    onToolResult: (fn) => { resListeners.add(fn); if (lastRes) fn(lastRes); return () => resListeners.delete(fn); },
    onToolCancelled: (fn) => { cancelListeners.add(fn); return () => cancelListeners.delete(fn); },
    onHostContextChanged: (fn) => { ctxListeners.add(fn); return () => ctxListeners.delete(fn); },
    sendMessage: async () => ({ ok: true }),
    updateModelContext: async () => ({ ok: true }),
    openLink: async () => ({ ok: true }),
    openFileInAuxPane: async () => ({ ok: false, unsupported: true }),
  };
  window.__CHENGMEN_MCP_BRIDGE__ = bridge;
})();
"""
        html_mcp = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js=bridge_js)
        scripts = re.findall(r"<script[^>]*>(.*?)</script>", html_mcp, re.DOTALL)
        self.assertEqual(len(scripts), 3)

        html_no_bridge = paper_viewer.render_viewer_html(mode="mcp-app", mcp_bridge_js="")
        scripts_no_bridge = re.findall(r"<script[^>]*>(.*?)</script>", html_no_bridge, re.DOTALL)
        self.assertEqual(len(scripts_no_bridge), 3)
        self.assertEqual(scripts_no_bridge[1].strip(), "")

        script_bundle_path = self.tmp / "mcp_scripts.json"
        script_bundle_path.write_text(
            json.dumps({"full": scripts, "no_bridge": scripts_no_bridge}),
            encoding="utf-8",
        )

        harness = self.tmp / "frontend_mcp_harness.mjs"
        harness.write_text(
            f"""
import fs from 'node:fs';
import vm from 'node:vm';

const bundles = JSON.parse(fs.readFileSync({json.dumps(str(script_bundle_path))}, 'utf8'));

function createMockEnv(opts = {{}}) {{
  const idMap = new Map();
  const winListeners = new Map();
  const docListeners = new Map();
  const ioInstances = [];
  let fetchCalls = 0;

  class ClassList {{
    constructor(el) {{ this.el = el; this.set = new Set(); }}
    add(...cls) {{ cls.forEach(c => c && this.set.add(c)); }}
    remove(...cls) {{ cls.forEach(c => this.set.delete(c)); }}
    toggle(c, force) {{
      if (force === undefined) {{
        if (this.set.has(c)) {{ this.set.delete(c); return false; }}
        this.set.add(c); return true;
      }}
      if (force) this.set.add(c); else this.set.delete(c);
      return Boolean(force);
    }}
    contains(c) {{ return this.set.has(c); }}
  }}

  class El {{
    constructor(tag = 'div', id = '') {{
      this.tagName = String(tag).toUpperCase();
      this.id = id;
      this.dataset = {{}};
      this.children = [];
      this.parentNode = null;
      this.classList = new ClassList(this);
      this.style = {{
        _props: new Map(),
        setProperty(k, v) {{ this._props.set(k, v); }},
        colorScheme: '',
        height: '',
        display: '',
        width: '',
        flex: '',
        left: '',
        top: '',
        userSelect: '',
      }};
      this._text = '';
      this._className = '';
      this.value = '';
      this.title = '';
      this.src = '';
      this.scrollTop = 0;
      this.scrollLeft = 0;
      this.scrollHeight = 2000;
      this.scrollWidth = 800;
      this.clientHeight = 700;
      this.clientWidth = 800;
      this.offsetWidth = 100;
      this._listeners = new Map();
    }}
    get className() {{ return this._className; }}
    set className(v) {{
      this._className = String(v || '');
      this.classList.set = new Set(this._className.split(/\\s+/).filter(Boolean));
    }}
    get textContent() {{ return this._text; }}
    set textContent(v) {{
      this._text = String(v ?? '');
      if (this._text === '') this.children = [];
    }}
    get innerHTML() {{ return this._innerHTML || ''; }}
    set innerHTML(v) {{
      this._innerHTML = String(v ?? '');
      this.children = [];
      const re = /<([a-z0-9]+)[^>]*class="([^"]+)"[^>]*>/gi;
      let m;
      while ((m = re.exec(this._innerHTML)) !== null) {{
        const child = new El(m[1]);
        child.className = m[2];
        this.appendChild(child);
      }}
    }}
    appendChild(child) {{
      if (!child) return child;
      if (child.tagName === '#FRAGMENT') {{
        for (const c of child.children) this.appendChild(c);
        child.children = [];
        return child;
      }}
      child.parentNode = this;
      this.children.push(child);
      return child;
    }}
    remove() {{
      if (!this.parentNode) return;
      const i = this.parentNode.children.indexOf(this);
      if (i !== -1) this.parentNode.children.splice(i, 1);
      this.parentNode = null;
    }}
    setAttribute(k, v) {{ this['_attr_' + k] = v; }}
    getAttribute(k) {{ return this['_attr_' + k] ?? null; }}
    addEventListener(ev, fn) {{
      if (!this._listeners.has(ev)) this._listeners.set(ev, []);
      this._listeners.get(ev).push(fn);
    }}
    removeEventListener(ev, fn) {{
      const arr = this._listeners.get(ev) || [];
      const i = arr.indexOf(fn);
      if (i !== -1) arr.splice(i, 1);
    }}
    getBoundingClientRect() {{ return {{ top: 0, left: 0, right: 800, bottom: 700, width: 800, height: 700 }}; }}
    getContext() {{ return {{ font: '', measureText: (s) => ({{ width: String(s || '').length * 7 }}) }}; }}
    focus() {{}}
    blur() {{}}
    select() {{}}
    removeAttribute(k) {{ delete this['_attr_' + k]; }}
    closest(sel) {{
      let cur = this;
      while (cur) {{
        if (cur._matches && cur._matches(sel)) return cur;
        cur = cur.parentNode;
      }}
      return null;
    }}
    scrollIntoView() {{}}
    scrollTo() {{}}
    contains(node) {{
      if (node === this) return true;
      for (const c of this.children) if (c.contains && c.contains(node)) return true;
      return false;
    }}
    _matches(sel) {{
      const pageAttr = sel.match(/^\\.page-card\\[data-page="([^"]+)"\\]$/);
      if (pageAttr) return this.classList.contains('page-card') && String(this.dataset.page) === pageAttr[1];
      const idAttr = sel.match(/^\\.zh-card\\[data-id="([^"]+)"\\]$/);
      if (idAttr) return this.classList.contains('zh-card') && String(this.dataset.id) === idAttr[1];
      if (sel.includes(' ')) {{
        const parts = sel.trim().split(/\\s+/);
        return this._matches(parts[parts.length - 1]);
      }}
      if (sel.startsWith('.')) return this.classList.contains(sel.slice(1));
      return this.tagName === sel.toUpperCase();
    }}
    querySelectorAll(sel) {{
      const out = [];
      const walk = (n) => {{
        for (const c of n.children || []) {{
          if (c._matches && c._matches(sel)) out.push(c);
          walk(c);
        }}
      }};
      walk(this);
      return out;
    }}
    querySelector(sel) {{ return this.querySelectorAll(sel)[0] || null; }}
  }}

  const ensureId = (id) => {{
    if (!idMap.has(id)) idMap.set(id, new El('div', id));
    return idMap.get(id);
  }};
  const viewerEl = ensureId('viewer');
  const viewerInnerEl = ensureId('viewerInner');
  viewerEl.appendChild(viewerInnerEl);
  const zhPaneEl = ensureId('zhPane');
  const zhTitleEl = new El('div');
  zhTitleEl.className = 'zh-title';
  zhPaneEl.appendChild(zhTitleEl);

  const docEl = new El('html');
  const bodyEl = new El('body');
  const document = {{
    documentElement: docEl,
    head: new El('head'),
    body: bodyEl,
    hidden: false,
    title: '',
    activeElement: null,
    getElementById: (id) => ensureId(id),
    createElement: (tag) => new El(tag),
    createDocumentFragment: () => new El('#FRAGMENT'),
    createTextNode: (t) => ({{ nodeType: 3, textContent: String(t) }}),
    querySelectorAll: () => [],
    querySelector: () => null,
    addEventListener: (ev, fn) => {{
      if (!docListeners.has(ev)) docListeners.set(ev, []);
      docListeners.get(ev).push(fn);
    }},
  }};

  const windowObj = {{
    innerWidth: 1200,
    innerHeight: 800,
    document,
    location: {{ search: '' }},
    localStorage: {{
      getItem: () => {{ throw new Error('SecurityError'); }},
      setItem: () => {{ throw new Error('SecurityError'); }},
    }},
    getSelection: () => ({{ isCollapsed: true, rangeCount: 0, toString: () => '' }}),
    addEventListener: (ev, fn) => {{
      if (!winListeners.has(ev)) winListeners.set(ev, []);
      winListeners.get(ev).push(fn);
    }},
    removeEventListener: (ev, fn) => {{
      const arr = winListeners.get(ev) || [];
      const i = arr.indexOf(fn);
      if (i !== -1) arr.splice(i, 1);
    }},
    parent: null,
  }};

  const dispatchFromHost = (msg) => {{
    for (const fn of [...(winListeners.get('message') || [])]) {{
      fn({{ data: msg, source: windowObj.parent, origin: 'null' }});
    }}
  }};

  windowObj.parent = {{
    postMessage: (msg) => {{
      if (opts.onPostMessage) opts.onPostMessage(msg, dispatchFromHost);
    }},
  }};

  class MockIntersectionObserver {{
    constructor(cb) {{
      this.cb = cb;
      this.observed = [];
      this.disconnected = false;
      ioInstances.push(this);
    }}
    observe(el) {{ this.observed.push(el); }}
    disconnect() {{ this.disconnected = true; }}
    trigger(el) {{
      if (this.disconnected) return;
      this.cb([{{ isIntersecting: true, target: el }}]);
    }}
  }}

  const timers = new Set();
  const safeSetTimeout = (fn, ms) => {{
    const id = setTimeout(() => {{ timers.delete(id); fn(); }}, ms);
    timers.add(id);
    return id;
  }};
  const safeClearTimeout = (id) => {{ timers.delete(id); clearTimeout(id); }};
  const cleanup = () => {{ for (const id of timers) clearTimeout(id); timers.clear(); }};

  const blobCounter = {{ n: 0 }};
  const createdBlobs = new Map();
  const MockURL = {{
    createObjectURL: (blob) => {{
      const u = `blob:mock-${{++blobCounter.n}}`;
      createdBlobs.set(u, blob);
      return u;
    }},
    revokeObjectURL: () => {{}},
  }};

  const ctx = vm.createContext({{
    window: windowObj,
    self: windowObj,
    globalThis: windowObj,
    document,
    location: windowObj.location,
    navigator: {{}},
    CSS: {{ escape: (s) => String(s) }},
    console,
    setTimeout: safeSetTimeout,
    clearTimeout: safeClearTimeout,
    queueMicrotask,
    URL: MockURL,
    URLSearchParams,
    Blob,
    Response,
    DecompressionStream,
    atob,
    DOMException,
    AbortController,
    IntersectionObserver: MockIntersectionObserver,
    ResizeObserver: class {{ observe() {{}} disconnect() {{}} }},
    requestAnimationFrame: (cb) => safeSetTimeout(cb, 0),
    fetch: async () => {{
      fetchCalls += 1;
      throw new Error('CSP_FETCH_BLOCKED');
    }},
  }});
  windowObj.window = windowObj;

  return {{
    ctx,
    idMap,
    ioInstances,
    createdBlobs,
    dispatchFromHost,
    cleanup,
    getFetchCalls: () => fetchCalls,
  }};
}}

// --- Scenario A: delayed open_paper tool-input/result + same-PDF jump to page 4 + observer scroll to page 3 ---
{{
  const toolCalls = [];
  const metaPayload = {{
    file: 'paper.pdf',
    pdf_path: '/proj/paper.pdf',
    paper_dir: '/proj',
    mtime: 1000,
    mtime_str: '12:00:00',
    page_count: 4,
    pages: [{{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}],
    sizes: [{{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}],
    links: [[], [], [], []],
    files: ['paper.pdf'],
    tex_path: '',
    tex_uri: '',
  }};
  const zhPayload = {{
    available: true,
    file: 'paper.pdf',
    mtime: 1000,
    mtime_str: '12:00:00',
    pdf_mtime: 1000,
    locks_mtime: 0,
    title_zh: '测试论文',
    items: [
      {{ id: 'Sec1', page: 1, section: '§1', title: 'Intro', zh: '引言。', en_preview: 'Intro' }},
      {{ id: 'Sec3', page: 4, section: '§3', title: 'Method', zh: '方法。', en_preview: 'Method' }},
    ],
    regions: [
      {{ id: 'Sec3', page: 4, rect: [0.1, 0.2, 0.9, 0.4] }},
    ],
    sentences: {{}},
    locked_ids: [],
    lock_mode: 'deny',
  }};

  const env = createMockEnv({{
    onPostMessage: (msg, reply) => {{
      if (msg.method === 'ui/initialize') {{
        queueMicrotask(() => reply({{
          jsonrpc: '2.0',
          id: msg.id,
          result: {{
            protocolVersion: msg.params.protocolVersion,
            hostInfo: {{ name: 'MockHost', version: '1.0' }},
            hostCapabilities: {{ serverTools: {{}}, message: {{ text: {{}} }}, updateModelContext: {{ text: {{}} }} }},
            hostContext: {{ theme: 'dark' }},
          }},
        }}));
      }} else if (msg.method === 'ui/notifications/initialized') {{
        // Simulate host sending tool-input at 30ms and tool-result at 60ms (after ui/initialize)
        setTimeout(() => reply({{
          jsonrpc: '2.0',
          method: 'ui/notifications/tool-input',
          params: {{ arguments: {{ pdf_path: '/proj/paper.pdf' }} }},
        }}), 30);
        setTimeout(() => reply({{
          jsonrpc: '2.0',
          method: 'ui/notifications/tool-result',
          params: {{
            content: [{{ type: 'text', text: 'opened' }}],
            structuredContent: {{
              has_paper: true,
              file: 'paper.pdf',
              pdf_path: '/proj/paper.pdf',
              paper_dir: '/proj',
              zh_path: '/proj/paper_zh.json',
              meta: metaPayload,
              zh: zhPayload,
            }},
          }},
        }}), 60);
      }} else if (msg.method === 'tools/call') {{
        toolCalls.push({{ name: msg.params.name, args: msg.params.arguments }});
        let sc = {{ ok: true }};
        if (msg.params.name === 'app_get_page_svg') {{
          sc = {{ page_idx: msg.params.arguments.page_idx, svg: '<svg xmlns="http://www.w3.org/2000/svg"></svg>' }};
        }} else if (msg.params.name === 'app_get_text_layer') {{
          sc = {{ page: msg.params.arguments.page_idx, w: 612, h: 792, runs: [] }};
        }}
        queueMicrotask(() => reply({{
          jsonrpc: '2.0',
          id: msg.id,
          result: {{ content: [{{ type: 'text', text: 'ok' }}], structuredContent: sc }},
        }}));
      }}
    }},
  }});

  try {{
    for (const s of bundles.full) vm.runInContext(s, env.ctx);
    await new Promise(r => setTimeout(r, 450));

    if (toolCalls.some(c => c.name === 'app_get_state')) {{
      throw new Error('Startup race: app_get_state called despite delayed open_paper tool-input/result');
    }}
    const initialSvgPages = toolCalls.filter(c => c.name === 'app_get_page_svg').map(c => c.args.page_idx);
    if (!initialSvgPages.includes(0) || !initialSvgPages.includes(1)) {{
      throw new Error('Initial pages 0..1 did not eagerly load: ' + JSON.stringify(initialSvgPages));
    }}
    if (initialSvgPages.includes(2) || initialSvgPages.includes(3)) {{
      throw new Error('Pages 2..3 should still be unloaded before jump/scroll: ' + JSON.stringify(initialSvgPages));
    }}

    // Second open_paper on the SAME PDF with jump_id='Sec3', page=4
    env.dispatchFromHost({{
      jsonrpc: '2.0',
      method: 'ui/notifications/tool-result',
      params: {{
        content: [{{ type: 'text', text: 'jumped' }}],
        structuredContent: {{
          has_paper: true,
          file: 'paper.pdf',
          pdf_path: '/proj/paper.pdf',
          paper_dir: '/proj',
          zh_path: '/proj/paper_zh.json',
          jump_id: 'Sec3',
          page: 4,
          meta: metaPayload,
          zh: zhPayload,
        }},
      }},
    }});
    await new Promise(r => setTimeout(r, 60));

    const card4 = env.idMap.get('viewer').querySelector('.page-card[data-page="4"]');
    if (!card4 || card4.dataset.mcpLoaded !== '1') {{
      throw new Error('Same-PDF jump to page 4 failed to load page 4 assets');
    }}

    // Now simulate scrolling to page 3 via the existing IntersectionObserver (must NOT be killed by epoch/abort!)
    const card3 = env.idMap.get('viewer').querySelector('.page-card[data-page="3"]');
    const activeIo = env.ioInstances[env.ioInstances.length - 1];
    if (!activeIo || activeIo.disconnected) {{
      throw new Error('IntersectionObserver missing or unexpectedly disconnected');
    }}
    activeIo.trigger(card3);
    await new Promise(r => setTimeout(r, 60));

    if (!card3 || card3.dataset.mcpLoaded !== '1') {{
      throw new Error('Same-PDF observer scroll to page 3 left page 3 blank (epoch/signal invalidated)');
    }}
    if (env.getFetchCalls() !== 0) {{
      throw new Error('Unexpected fetch() call in MCP App mode: ' + env.getFetchCalls());
    }}
  }} finally {{
    env.cleanup();
  }}
}}

// --- Scenario B: standalone startup with deleted last_pdf falls back silently without error toast ---
{{
  const toolCalls = [];
  const env = createMockEnv({{
    onPostMessage: (msg, reply) => {{
      if (msg.method === 'ui/initialize') {{
        queueMicrotask(() => reply({{
          jsonrpc: '2.0',
          id: msg.id,
          result: {{
            protocolVersion: msg.params.protocolVersion,
            hostInfo: {{ name: 'MockHost', version: '1.0' }},
            hostCapabilities: {{ serverTools: {{}} }},
            hostContext: {{ theme: 'dark' }},
          }},
        }}));
      }} else if (msg.method === 'tools/call') {{
        toolCalls.push(msg.params.name);
        if (msg.params.name === 'app_get_state') {{
          queueMicrotask(() => reply({{
            jsonrpc: '2.0',
            id: msg.id,
            result: {{
              content: [{{ type: 'text', text: 'state' }}],
              structuredContent: {{ last_pdf: '/deleted/missing.pdf', recent_papers: [] }},
            }},
          }}));
        }} else if (msg.params.name === 'app_select_paper') {{
          queueMicrotask(() => reply({{
            jsonrpc: '2.0',
            id: msg.id,
            result: {{
              isError: true,
              content: [{{ type: 'text', text: 'PDF not found: /deleted/missing.pdf' }}],
            }},
          }}));
        }}
      }}
    }},
  }});

  try {{
    for (const s of bundles.full) vm.runInContext(s, env.ctx);
    await new Promise(r => setTimeout(r, 460));

    if (!toolCalls.includes('app_get_state') || !toolCalls.includes('app_select_paper')) {{
      throw new Error('Expected delayed fallback recovery calls, got: ' + JSON.stringify(toolCalls));
    }}
    const guideEl = env.idMap.get('emptyGuide');
    if (!guideEl.classList.contains('open')) {{
      throw new Error('Expected emptyGuide to open after deleted last_pdf recovery failed');
    }}
    const toastTxt = env.idMap.get('toast').textContent || '';
    if (toastTxt.includes('打开论文失败')) {{
      throw new Error('Startup recovery popped error toast for deleted last_pdf: ' + toastTxt);
    }}
    if (env.getFetchCalls() !== 0) {{
      throw new Error('Unexpected fetch() call during startup recovery: ' + env.getFetchCalls());
    }}
  }} finally {{
    env.cleanup();
  }}
}}

// --- Scenario C: mcp-app mode without MCP_BRIDGE must NEVER fall back to fetch('/api/...') ---
{{
  const env = createMockEnv();
  try {{
    for (const s of bundles.no_bridge) vm.runInContext(s, env.ctx);
    await new Promise(r => setTimeout(r, 50));
    if (env.getFetchCalls() !== 0) {{
      throw new Error('mcp-app mode fell back to fetch() without bridge: ' + env.getFetchCalls());
    }}
    const guideEl = env.idMap.get('emptyGuide');
    if (!guideEl.classList.contains('open')) {{
      throw new Error('Expected emptyGuide to open when MCP_BRIDGE is missing');
    }}
  }} finally {{
    env.cleanup();
  }}
}}

// --- Scenario D: multi-chunk svg+gzip+chunked reassembly decodes exact SVG without PNG fallback ---
{{
  const zlib = await import('node:zlib');
  const expectedSvg = '<svg xmlns="http://www.w3.org/2000/svg"><text>CHUNKED_VECTOR_OK</text></svg>';
  const gzB64 = zlib.gzipSync(Buffer.from(expectedSvg, 'utf-8')).toString('base64');
  const cut1 = Math.floor(gzB64.length / 3);
  const cut2 = Math.floor((gzB64.length * 2) / 3);
  const chunks = [gzB64.slice(0, cut1), gzB64.slice(cut1, cut2), gzB64.slice(cut2)];
  const chunkCalls = [];
  let pngFallbackCalled = false;

  const metaPayload = {{
    file: 'chunked.pdf',
    pdf_path: '/proj/chunked.pdf',
    paper_dir: '/proj',
    mtime: 2000,
    mtime_str: '12:00:00',
    page_count: 1,
    pages: [{{ w: 612, h: 792 }}],
    sizes: [{{ w: 612, h: 792 }}],
    links: [[]],
    files: ['chunked.pdf'],
    tex_path: '',
    tex_uri: '',
  }};
  const zhPayload = {{ available: false, title_zh: '', items: [], mtime: 0 }};

  const env = createMockEnv({{
    onPostMessage: (msg, reply) => {{
      if (msg.method === 'ui/initialize') {{
        queueMicrotask(() => reply({{
          jsonrpc: '2.0',
          id: msg.id,
          result: {{
            protocolVersion: msg.params.protocolVersion,
            hostInfo: {{ name: 'TestHost', version: '1.0' }},
            hostCapabilities: {{ serverTools: {{}} }},
            hostContext: {{ theme: 'light' }},
          }},
        }}));
      }} else if (msg.method === 'ui/notifications/initialized') {{
        setTimeout(() => reply({{
          jsonrpc: '2.0',
          method: 'ui/notifications/tool-result',
          params: {{
            content: [{{ type: 'text', text: 'opened' }}],
            structuredContent: {{
              has_paper: true,
              file: 'chunked.pdf',
              pdf_path: '/proj/chunked.pdf',
              paper_dir: '/proj',
              zh_path: '',
              meta: metaPayload,
              zh: zhPayload,
            }},
          }},
        }}), 30);
      }} else if (msg.method === 'tools/call') {{
        let sc = {{ ok: true }};
        if (msg.params.name === 'app_get_page_svg') {{
          const ci = msg.params.arguments.chunk_idx || 0;
          chunkCalls.push({{ ci, chunk_id: msg.params.arguments.chunk_id || null }});
          sc = {{
            page_idx: 0,
            encoding: 'svg+gzip+chunked',
            svg_gz_chunk: chunks[ci],
            chunk_idx: ci,
            total_chunks: chunks.length,
            chunk_id: 'cid-abc123',
            total_b64_len: gzB64.length,
            file: 'chunked.pdf',
            mtime: 2000,
          }};
        }} else if (msg.params.name === 'app_get_page_png') {{
          pngFallbackCalled = true;
          sc = {{ page_idx: 0, png_b64: '', mime_type: 'image/png' }};
        }} else if (msg.params.name === 'app_get_text_layer') {{
          sc = {{ page: 0, w: 612, h: 792, runs: [] }};
        }}
        queueMicrotask(() => reply({{
          jsonrpc: '2.0',
          id: msg.id,
          result: {{ content: [{{ type: 'text', text: 'ok' }}], structuredContent: sc }},
        }}));
      }}
    }},
  }});

  try {{
    for (const s of bundles.full) vm.runInContext(s, env.ctx);
    await new Promise(r => setTimeout(r, 400));

    if (pngFallbackCalled) {{
      throw new Error('Chunked SVG unexpectedly fell back to app_get_page_png');
    }}
    if (chunkCalls.length !== 3 || chunkCalls[0].ci !== 0 || chunkCalls[1].ci !== 1 || chunkCalls[2].ci !== 2) {{
      throw new Error('Unexpected chunk call sequence: ' + JSON.stringify(chunkCalls));
    }}
    if (chunkCalls[1].chunk_id !== 'cid-abc123' || chunkCalls[2].chunk_id !== 'cid-abc123') {{
      throw new Error('Follow-up chunks did not forward chunk_id: ' + JSON.stringify(chunkCalls));
    }}
    const blobs = Array.from(env.createdBlobs.values());
    if (blobs.length !== 1) {{
      throw new Error('Expected exactly 1 decoded SVG blob, got ' + blobs.length);
    }}
    const decodedText = await blobs[0].text();
    if (decodedText !== expectedSvg) {{
      throw new Error('Decoded chunked SVG mismatch: ' + decodedText);
    }}
  }} finally {{
    env.cleanup();
  }}
}}

console.log('FRONTEND_MCP_HARNESS_OK');
""",
            encoding="utf-8",
        )
        res = subprocess.run([node_bin, str(harness)], capture_output=True, text=True, timeout=25)
        self.assertEqual(res.returncode, 0, f"Frontend MCP harness failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}")
        self.assertIn("FRONTEND_MCP_HARNESS_OK", res.stdout)


class TestTexEditorApiAndLockReanchoring(unittest.TestCase, _ServerTestMixin):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_tex_edit_"))
        self.pdf = self.tmp / "paper.pdf"
        make_test_pdf(self.pdf)
        self.tex = self.tmp / "paper.tex"
        self.tex_initial = (
            "\\documentclass{article}\r\n"
            "\\begin{document}\r\n"
            "\\begin{abstract}\r\n"
            "Abstract sentence one. Abstract sentence two.\r\n"
            "\\end{abstract}\r\n"
            "\\section{Introduction}\r\n"
            "Intro paragraph sentence one. Intro sentence two.\r\n"
            "\\end{document}\r\n"
        )
        self.tex.write_bytes(self.tex_initial.encode("utf-8"))
        self.zh = self.tmp / "paper_zh.json"
        self.zh.write_text(
            json.dumps(
                {
                    "file": "paper.pdf",
                    "items": [
                        {
                            "id": "Abstract",
                            "page": 1,
                            "lines": "L3-5",
                            "section": "Abstract",
                            "title": "Abstract",
                            "anchor": "Abstract",
                            "en_preview": "Abstract sentence one. Abstract sentence two.",
                            "zh": "摘要第一句。摘要第二句。",
                        },
                        {
                            "id": "1-P1",
                            "page": 1,
                            "lines": "L6-7",
                            "section": "§1",
                            "title": "Intro",
                            "anchor": "1 Introduction",
                            "en_preview": "Intro paragraph sentence one. Intro sentence two.",
                            "zh": "引言第一句。引言第二句。",
                        },
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.start_test_server(self.tmp, "paper.pdf")

    def tearDown(self):
        self.stop_test_server()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_get_and_save_tex_conflict_crlf_and_lock_reanchor(self):
        # 1. HTML includes right-pane LaTeX editor tabs & controls
        st_html, _, raw_html = self.request("GET", "/")
        self.assertEqual(st_html, 200)
        html_str = raw_html.decode("utf-8")
        self.assertIn('id="paneTabTexBtn"', html_str)
        self.assertIn('id="texTextarea"', html_str)
        self.assertIn('id="selEditTexBtn"', html_str)

        # 2. Lock 1-P1 first (initially on lines 6-7)
        st_lk, _, raw_lk = self.request(
            "POST",
            "/api/locks",
            body=json.dumps({"file": "paper.pdf", "action": "lock", "ids": ["1-P1"]}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_lk, 200)
        locks_before = paper_lock.load_locks(self.pdf)["locks"]["1-P1"]
        self.assertGreaterEqual(locks_before["tex_start_line"], 6)

        # 3. GET /api/tex returns content, spans, and crlf=True
        st_get, _, raw_get = self.request("GET", "/api/tex?file=paper.pdf")
        self.assertEqual(st_get, 200)
        tex_data = json.loads(raw_get.decode("utf-8"))
        self.assertTrue(tex_data["available"])
        self.assertTrue(tex_data["crlf"])
        self.assertIn("1-P1", tex_data["spans"])
        orig_mtime = tex_data["mtime"]

        # 4. Human author inserts two extra lines in Abstract via POST /api/tex
        edited_lf = tex_data["content"].replace(
            "Abstract sentence one.",
            "Abstract rewritten line A.\nAbstract extra line B.\nAbstract extra line C.",
        )
        st_save, _, raw_save = self.request(
            "POST",
            "/api/tex",
            body=json.dumps(
                {
                    "file": "paper.pdf",
                    "content": edited_lf,
                    "expected_mtime": orig_mtime,
                }
            ).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_save, 200)
        save_res = json.loads(raw_save.decode("utf-8"))
        self.assertTrue(save_res["ok"])
        # Preserved CRLF line endings on disk
        disk_bytes = self.tex.read_bytes()
        self.assertIn(b"\r\n", disk_bytes)
        self.assertIn(b"Abstract rewritten line A.\r\n", disk_bytes)

        # Locked 1-P1 start line automatically shifted down by +2 lines!
        locks_after = paper_lock.load_locks(self.pdf)["locks"]["1-P1"]
        self.assertEqual(locks_after["tex_start_line"], locks_before["tex_start_line"] + 2)

        # 5. Stale expected_mtime returns 409 conflict unless force=True
        os.utime(self.tex, (save_res["mtime"] + 20.0, save_res["mtime"] + 20.0))
        st_conf, _, raw_conf = self.request(
            "POST",
            "/api/tex",
            body=json.dumps(
                {
                    "file": "paper.pdf",
                    "content": edited_lf,
                    "expected_mtime": orig_mtime,
                }
            ).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_conf, 409)
        self.assertTrue(json.loads(raw_conf.decode("utf-8"))["conflict"])

        st_force, _, raw_force = self.request(
            "POST",
            "/api/tex",
            body=json.dumps(
                {
                    "file": "paper.pdf",
                    "content": edited_lf,
                    "expected_mtime": orig_mtime,
                    "force": True,
                }
            ).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_force, 200)
        self.assertTrue(json.loads(raw_force.decode("utf-8"))["ok"])


class TestFootnoteFiltering(unittest.TestCase):
    """Ensure column-bottom LaTeX footnotes never corrupt cross-column sentence alignment."""

    def test_two_column_cross_column_hyphen_skips_icml_footnote_even_with_appendix_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "icml_footnote.pdf"
            doc = pymupdf.open()
            p1 = doc.new_page(width=612, height=792)

            # Title & Abstract (10pt body)
            p1.insert_text((180, 70), "Cache-to-Embedding Paper", fontsize=14)
            p1.insert_text((55, 160), "Abstract", fontsize=12)
            p1.insert_text((55, 180), "Short abstract sentence summarizing the method clearly.", fontsize=10)

            # Section 1 starting near bottom of left column, ending in hyphenated cross-column word
            p1.insert_text((55, 560), "1. Introduction", fontsize=12)
            p1.insert_text(
                (55, 585),
                "Modern deployments pair a strong sharer with a fast receiver.",
                fontsize=10,
            )
            p1.insert_text(
                (55, 610),
                "Ideally the sharer prefills private context once without updates.",
                fontsize=10,
            )
            p1.insert_text((55, 642), "Cross-model handoff is nontriv-", fontsize=10)

            # Standard LaTeX \footnoterule + 9pt ICML footnotes in left column
            p1.draw_line(pymupdf.Point(55.4, 654.6), pymupdf.Point(113.0, 654.6), width=0.5)
            p1.insert_text(
                (55.4, 668),
                "1Anonymous Institution, Anonymous City, Anonymous Country.",
                fontsize=9,
            )
            p1.insert_text(
                (55.4, 682),
                "Correspondence to: Anonymous Author <anon@domain.com>.",
                fontsize=9,
            )
            p1.insert_text(
                (55.4, 706),
                "Preliminary work. Under review by ICML. Do not distribute.",
                fontsize=9,
            )

            # Continuation at top of right column + second paragraph
            p1.insert_text(
                (307.4, 210),
                "ial because models maintain incompatible spaces and tokenizers.",
                fontsize=10,
            )
            p1.insert_text(
                (307.4, 230),
                "Existing bridges rely on text hints or cache fusion.",
                fontsize=10,
            )
            p1.insert_text(
                (307.4, 280),
                "However, existing approaches face three fundamental limitations.",
                fontsize=10,
            )

            # Extra pages full of 8pt appendix table prose so global median body_fs drops to ~8pt
            for _ in range(4):
                ap = doc.new_page(width=612, height=792)
                for row_y in range(120, 680, 48):
                    ap.insert_text(
                        (55, row_y),
                        "Appendix compact table caption and dense numeric readout " * 3,
                        fontsize=8,
                    )

            doc.save(pdf)
            doc.close()

            items = [
                {
                    "id": "Abstract",
                    "anchor": "Abstract",
                    "zh": "简短摘要句。",
                },
                {
                    "id": "1-P1",
                    "anchor": "Modern deployments pair a strong sharer",
                    "zh": "第一句介绍部署。第二句介绍单次预填充。第三句说明跨模型交接绝非易事。第四句总结现有桥梁。",
                    "sent_align": [[0], [1], [2], [3]],
                },
                {
                    "id": "1-P2",
                    "anchor": "However, existing approaches face three",
                    "zh": "然而现有路线面临三大局限。",
                },
            ]

            paper_viewer._region_cache.clear()
            regs, smap = paper_viewer.build_regions(pdf, pdf.stat().st_mtime, 1.0, items)
            self.assertIn("1-P1", {r["id"] for r in regs})
            en_sents = smap["1-P1"]["en_sents"]
            self.assertEqual(len(en_sents), 4)
            self.assertEqual(smap["1-P1"]["zh_to_en"], [[0], [1], [2], [3]])
            self.assertIn("nontrivial because models maintain incompatible spaces", en_sents[2]["text"])
            self.assertNotIn("Anonymous Institution", " ".join(e["text"] for e in en_sents))
            self.assertNotIn("Preliminary work", " ".join(e["text"] for e in en_sents))

    def test_ruleless_notice_footnote_and_non_footnote_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "ruleless_notice.pdf"
            doc = pymupdf.open()
            p1 = doc.new_page(width=612, height=792)

            p1.insert_text((55, 140), "1. Introduction", fontsize=12)
            p1.insert_text(
                (55, 170),
                "First sentence of body prose in a single-column conference paper.",
                fontsize=10,
            )
            # Centered math fraction bar with body text below must NOT be treated as footnote rule
            p1.draw_line(pymupdf.Point(220, 500), pymupdf.Point(290, 500), width=0.5)
            p1.insert_text(
                (55, 530),
                "Second sentence continues normally below the centered equation rule.",
                fontsize=10,
            )
            # Rule-less conference notice at bottom of page
            p1.insert_text(
                (55, 700),
                "Preprint. Under review. Do not distribute.",
                fontsize=8.5,
            )
            doc.save(pdf)
            doc.close()

            items = [
                {
                    "id": "1-P1",
                    "anchor": "First sentence of body prose",
                    "zh": "正文第一句。正文第二句。",
                    "sent_align": [[0], [1]],
                }
            ]
            paper_viewer._region_cache.clear()
            _regs, smap = paper_viewer.build_regions(pdf, pdf.stat().st_mtime, 1.0, items)
            en_sents = smap["1-P1"]["en_sents"]
            self.assertEqual(len(en_sents), 2)
            self.assertIn("Second sentence continues normally", en_sents[1]["text"])
            self.assertNotIn("Preprint", " ".join(e["text"] for e in en_sents))


class TestPhase1TexPageIdeFeatures(unittest.TestCase, _ServerTestMixin):
    """End-to-end tests for Phase 1 TeXPage-grade IDE backend & HTTP routes."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_phase1_"))
        (self.tmp / "sections").mkdir()
        (self.tmp / "figures").mkdir()
        (self.tmp / ".paper_viewer").mkdir()
        self.pdf = self.tmp / "paper.pdf"
        make_test_pdf(self.pdf)
        (self.tmp / "paper.tex").write_text(
            "\\documentclass{article}\n"
            "\\newcommand{\\KVTwoR}{KV2R}\n"
            "\\begin{document}\n"
            "\\input{sections/intro}\n"
            "\\bibliography{refs}\n"
            "\\end{document}\n",
            encoding="utf-8",
        )
        (self.tmp / "sections" / "intro.tex").write_text(
            "\\section{Introduction}\\label{sec:intro}\n"
            "Intro paragraph sentence one citing \\cite{smith2026demo}.\n",
            encoding="utf-8",
        )
        (self.tmp / "refs.bib").write_text(
            "@article{smith2026demo,\n"
            "  title={Demo Paper Title},\n"
            "  author={Smith, Alice and Doe, Bob},\n"
            "  year={2026}\n"
            "}\n",
            encoding="utf-8",
        )
        (self.tmp / "custom.sty").write_text("% custom style\n", encoding="utf-8")
        (self.tmp / "paper.aux").write_text("% build artifact\n", encoding="utf-8")
        make_test_pdf(self.tmp / "figures" / "plot.pdf")
        (self.tmp / ".paper_viewer" / "paper_zh.json").write_text(
            json.dumps(
                {
                    "file": "paper.pdf",
                    "items": [
                        {
                            "id": "1-P1",
                            "page": 1,
                            "lines": "L1-2",
                            "section": "§1",
                            "title": "Intro",
                            "anchor": "Intro paragraph",
                            "en_preview": "Intro paragraph sentence one",
                            "zh": "引言第一句。",
                        }
                    ],
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        self.start_test_server(self.tmp, "paper.pdf")

    def tearDown(self):
        self.stop_test_server()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_files_symbols_bib_edit_lock_rename_upload_and_asset_preview(self):
        # 1. GET /api/files excludes build artifacts, root PDF, and .paper_viewer
        st, _, raw = self.request("GET", "/api/files?file=paper.pdf")
        self.assertEqual(st, 200)
        data = json.loads(raw.decode("utf-8"))
        self.assertTrue(data["ok"])
        rels = {f["rel"] for f in data["files"]}
        self.assertIn("paper.tex", rels)
        self.assertIn("sections/intro.tex", rels)
        self.assertIn("refs.bib", rels)
        self.assertIn("custom.sty", rels)
        self.assertIn("figures/plot.pdf", rels)
        self.assertNotIn("paper.pdf", rels)
        self.assertNotIn("paper.aux", rels)
        self.assertFalse(any(".paper_viewer" in r for r in rels))

        syms = data["symbols"]
        self.assertEqual([c["key"] for c in syms["citations"]], ["smith2026demo"])
        self.assertEqual([l["label"] for l in syms["labels"]], ["sec:intro"])
        self.assertIn("\\KVTwoR", syms["macros"])
        self.assertIn("figures/plot.pdf", syms["figures"])

        # 2. Read & save refs.bib via /api/tex
        st_bib, _, raw_bib = self.request("GET", "/api/tex?file=paper.pdf&tex_rel=refs.bib")
        self.assertEqual(st_bib, 200)
        bib_doc = json.loads(raw_bib.decode("utf-8"))
        self.assertTrue(bib_doc["available"])
        self.assertEqual(bib_doc["tex_rel"], "refs.bib")
        new_bib = bib_doc["content"] + "\n@misc{extra2026, title={Extra}, year={2026}}\n"
        st_bs, _, raw_bs = self.request(
            "POST",
            "/api/tex",
            body=json.dumps({"file": "paper.pdf", "tex_rel": "refs.bib", "content": new_bib}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_bs, 200)
        self.assertTrue(json.loads(raw_bs.decode("utf-8"))["ok"])
        self.assertIn("extra2026", (self.tmp / "refs.bib").read_text(encoding="utf-8"))

        # 3. Missing X-Viewer-Token rejected with 403 on POST /api/files
        st_no_tok, _, _ = self.request(
            "POST",
            "/api/files",
            body=json.dumps({"file": "paper.pdf", "action": "create_file", "rel_path": "sections/x.tex"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_no_tok, 403)

        # 4. Create & rename unlocked file; refuse renaming locked subfile
        st_cr, _, _ = self.request(
            "POST",
            "/api/files",
            body=json.dumps({"file": "paper.pdf", "action": "create_file", "rel_path": "sections/draft.tex"}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_cr, 200)
        self.assertTrue((self.tmp / "sections" / "draft.tex").is_file())

        st_rn, _, _ = self.request(
            "POST",
            "/api/files",
            body=json.dumps({
                "file": "paper.pdf",
                "action": "rename_file",
                "rel_path": "sections/draft.tex",
                "new_rel_path": "sections/method.tex",
            }).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_rn, 200)
        self.assertTrue((self.tmp / "sections" / "method.tex").is_file())

        # Lock 1-P1 (inside sections/intro.tex) and verify rename is blocked
        st_lk, _, _ = self.request(
            "POST",
            "/api/locks",
            body=json.dumps({"file": "paper.pdf", "action": "lock", "ids": ["1-P1"]}).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_lk, 200)
        st_rn_blk, _, _ = self.request(
            "POST",
            "/api/files",
            body=json.dumps({
                "file": "paper.pdf",
                "action": "rename_file",
                "rel_path": "sections/intro.tex",
                "new_rel_path": "sections/intro2.tex",
            }).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_rn_blk, 400)
        self.assertTrue((self.tmp / "sections" / "intro.tex").is_file())

        # 5. Upload PNG asset & preview PDF figure asset
        tiny_png = base64.b64encode(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\x0f\x00"
            b"\x00\x01\x01\x00\x05\x18\xd8N\x00\x00\x00\x00IEND\xaeB`\x82"
        ).decode("ascii")
        st_up, _, raw_up = self.request(
            "POST",
            "/api/files",
            body=json.dumps({
                "file": "paper.pdf",
                "action": "upload_asset",
                "rel_path": "figures/uploaded.png",
                "content_b64": f"data:image/png;base64,{tiny_png}",
            }).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_up, 200)
        self.assertTrue((self.tmp / "figures" / "uploaded.png").is_file())
        self.assertIn("\\includegraphics", json.loads(raw_up.decode("utf-8"))["include_snippet"])

        st_pv, _, raw_pv = self.request("GET", "/api/asset?file=paper.pdf&rel=figures/plot.pdf")
        self.assertEqual(st_pv, 200)
        pv = json.loads(raw_pv.decode("utf-8"))
        self.assertTrue(pv["ok"])
        self.assertTrue(pv["data_uri"].startswith("data:image/png;base64,"))

        # 6. Reject protected .locks.json & traversal paths
        for bad_rel in ("../outside.tex", "paper.locks.json", ".paper_viewer/x.tex"):
            st_bad, _, _ = self.request(
                "POST",
                "/api/files",
                body=json.dumps({"file": "paper.pdf", "action": "create_file", "rel_path": bad_rel}).encode("utf-8"),
                headers=self.authed_headers(),
            )
            self.assertEqual(st_bad, 400, f"Expected 400 for {bad_rel}")

    def test_rich_diagnostics_parser_and_synctex_fallback(self):
        import gzip as _gzip
        from unittest import mock

        log_sample = (
            "(./paper.tex\n"
            "(./sections/intro.tex\n"
            "! Undefined control sequence.\n"
            "l.14 \\badcmd\n"
            "Overfull \\hbox (8.2pt too wide) in paragraph at lines 18--19\n"
            "LaTeX Warning: Citation `missing2026' on page 1 undefined on input line 21.\n"
            ")\n"
            ")\n"
        )
        blg_sample = "Warning--empty journal in smith2026demo\n"
        errs, warns, diags = paper_viewer._parse_latex_diagnostics_rich(
            log_sample, blg_text=blg_sample, root_tex_name="paper.tex"
        )
        self.assertEqual(len(errs), 1)
        self.assertEqual(errs[0]["line"], 14)
        self.assertEqual(errs[0]["file"], "sections/intro.tex")
        self.assertTrue(any(d["category"] == "box" and d["line"] == 18 and d["file"] == "sections/intro.tex" for d in diags))
        self.assertTrue(any(d["category"] == "ref" and d["line"] == 21 for d in diags))
        self.assertTrue(any(d["category"] == "bibtex" for d in diags))

        # Backward-compatible 2-tuple helper
        leg_e, leg_w = paper_viewer._parse_latex_log_diagnostics(log_sample)
        self.assertEqual(len(leg_e), 1)
        self.assertGreaterEqual(len(leg_w), 2)

        # Synthetic .synctex.gz tested through HTTP with synctex CLI mocked absent (forces pure-Python fallback)
        stx_text = (
            "SyncTeX Version:1\n"
            f"Input:1:{(self.tmp / 'paper.tex').resolve()}\n"
            f"Input:2:{(self.tmp / 'sections' / 'intro.tex').resolve()}\n"
            "Output:pdf\nMagnification:1000\nUnit:1\nX Offset:0\nY Offset:0\n"
            "{1\n"
            "h2,2:4736286,9472572:13107200,786432,0\n"
            "}\n"
        )
        (self.tmp / "paper.synctex.gz").write_bytes(_gzip.compress(stx_text.encode("utf-8")))
        real_which = shutil.which
        with mock.patch("shutil.which", side_effect=lambda cmd: None if cmd == "synctex" else real_which(cmd)):
            st_f, _, raw_f = self.request("GET", "/api/synctex?file=paper.pdf&dir=forward&tex_rel=sections/intro.tex&line=2")
            self.assertEqual(st_f, 200)
            fwd = json.loads(raw_f.decode("utf-8"))
            self.assertTrue(fwd["ok"])
            self.assertEqual(fwd["page"], 1)

            st_i, _, raw_i = self.request("GET", "/api/synctex?file=paper.pdf&dir=inverse&page=1&x=72&y=144")
            self.assertEqual(st_i, 200)
            inv = json.loads(raw_i.decode("utf-8"))
            self.assertTrue(inv["ok"])
            self.assertEqual(inv["tex_rel"], "sections/intro.tex")
            self.assertEqual(inv["line"], 2)

    def test_git_sync_status_diff_push_pull_and_anti_lock_guard(self):
        git_bin = shutil.which("git")
        if not git_bin:
            self.skipTest("git not installed")

        def run_g(cwd: Path, *args: str):
            res = subprocess.run([git_bin, *args], cwd=str(cwd), capture_output=True, text=True, check=True)
            return res.stdout

        with tempfile.TemporaryDirectory(prefix="pv_git_remote_") as rtmp:
            remote_dir = Path(rtmp) / "remote.git"
            remote_dir.mkdir()
            run_g(remote_dir, "init", "--bare", "-b", "main")

            (self.tmp / ".gitignore").write_text(".paper_viewer/\n*.pdf\n*.aux\n", encoding="utf-8")
            run_g(self.tmp, "init", "-b", "main")
            run_g(self.tmp, "config", "user.name", "Test Author")
            run_g(self.tmp, "config", "user.email", "author@example.com")
            run_g(self.tmp, "remote", "add", "origin", str(remote_dir))
            run_g(self.tmp, "add", ".gitignore", "paper.tex", "sections/intro.tex", "refs.bib", "custom.sty")
            run_g(self.tmp, "commit", "-m", "Initial commit")
            run_g(self.tmp, "push", "-u", "origin", "main")

            # 1. GET /api/git?action=status
            st, _, raw = self.request("GET", "/api/git?file=paper.pdf&action=status")
            self.assertEqual(st, 200)
            gs = json.loads(raw.decode("utf-8"))
            self.assertTrue(gs["is_repo"])
            self.assertEqual(gs["branch"], "main")
            self.assertEqual(gs["changes"], [])

            # 2. Modify intro.tex -> diff -> push
            (self.tmp / "sections" / "intro.tex").write_text(
                "\\section{Introduction}\\label{sec:intro}\nUpdated intro paragraph.\n",
                encoding="utf-8",
            )
            st_d, _, raw_d = self.request("GET", "/api/git?file=paper.pdf&action=diff")
            self.assertEqual(st_d, 200)
            self.assertIn("Updated intro paragraph.", json.loads(raw_d.decode("utf-8"))["diff"])

            st_p, _, raw_p = self.request(
                "POST",
                "/api/git",
                body=json.dumps({"file": "paper.pdf", "action": "push", "message": "Edit intro"}).encode("utf-8"),
                headers=self.authed_headers(),
            )
            self.assertEqual(st_p, 200)
            pr = json.loads(raw_p.decode("utf-8"))
            self.assertTrue(pr["ok"])
            self.assertTrue(pr["committed"])

            # 3. Collaborator pushes upstream -> local pull brings it cleanly
            collab_dir = Path(rtmp) / "collab"
            run_g(Path(rtmp), "clone", "-b", "main", str(remote_dir), str(collab_dir))
            run_g(collab_dir, "config", "user.name", "Collab")
            run_g(collab_dir, "config", "user.email", "collab@example.com")
            (collab_dir / "sections" / "intro.tex").write_text(
                "\\section{Introduction}\\label{sec:intro}\nCollaborator edit.\n",
                encoding="utf-8",
            )
            run_g(collab_dir, "add", "sections/intro.tex")
            run_g(collab_dir, "commit", "-m", "Collab edit")
            run_g(collab_dir, "push", "origin", "main")

            st_pl, _, raw_pl = self.request(
                "POST",
                "/api/git",
                body=json.dumps({"file": "paper.pdf", "action": "pull"}).encode("utf-8"),
                headers=self.authed_headers(),
            )
            self.assertEqual(st_pl, 200)
            self.assertTrue(json.loads(raw_pl.decode("utf-8"))["ok"])
            self.assertIn("Collaborator edit.", (self.tmp / "sections" / "intro.tex").read_text(encoding="utf-8"))

            # 4. Anti-lock staging guard: unignored .locks.json MUST NOT be committed/pushed
            (self.tmp / "paper.locks.json").write_text('{"version":1,"locks":{}}', encoding="utf-8")
            st_blk, _, raw_blk = self.request(
                "POST",
                "/api/git",
                body=json.dumps({"file": "paper.pdf", "action": "push", "message": "Try lock leak"}).encode("utf-8"),
                headers=self.authed_headers(),
            )
            self.assertEqual(st_blk, 200)
            blk = json.loads(raw_blk.decode("utf-8"))
            self.assertFalse(blk["ok"])
            self.assertIn("gitignore", blk["error"].lower())


class TestMultiParagraphComposerAndShortcuts(unittest.TestCase):
    """Verify multi-paragraph review basket, custom prompt modal, and keyboard shortcuts."""

    def test_multi_paragraph_composer_and_shortcuts_rendered_and_valid_js(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            'id="batchReviewBar"',
            'id="batchPickSecBtn"',
            'id="batchPickPageBtn"',
            'id="batchChatBtn"',
            'id="batchReviewBtn"',
            'id="reviewModalBackdrop"',
            'id="reviewTargetsList"',
            'id="reviewPresetsRow"',
            'id="reviewPromptInput"',
            'id="reviewSendBtn"',
            'id="reviewCopyBtn"',
            "formatMultiItemContextMarkdown",
            "openReviewComposer",
            "submitReviewComposer",
            "togglePickItem",
            "pickCurrentSection",
            "pickCurrentPage",
            "stepZhCard",
            "REVIEW_PRESETS",
            "card-pick-btn",
        ):
            self.assertIn(marker, html)

        # Ensure extracted JS passes node --check cleanly
        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
            self.assertGreaterEqual(len(scripts), 1)
            with tempfile.TemporaryDirectory() as tmp:
                for idx, js_src in enumerate(scripts):
                    js_file = Path(tmp) / f"composer_check_{idx}.js"
                    js_file.write_text(js_src, encoding="utf-8")
                    chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                    self.assertEqual(chk.returncode, 0, f"JS syntax error:\n{chk.stderr}")


    def test_dropdown_contrast_and_three_column_layout_contracts(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            "color-scheme: dark;",
            "select option, select optgroup",
            'id="triColBtn"',
            'id="paneTabBothBtn"',
            'id="texPaneHost"',
            'id="splitterTex"',
            'id="exitTriColBtn"',
            ".split-container.tri-col > #viewer { order: 1;",
            ".split-container.tri-col > #splitter { order: 2;",
            ".split-container.tri-col > #zhPane { order: 3;",
            ".split-container.tri-col > #splitterTex { order: 4;",
            ".split-container.tri-col > #texPaneHost { order: 5; }",
            "function isTexPaneVisible()",
            "function isZhPaneVisible()",
            "paper_tri_widths",
        ):
            self.assertIn(marker, html)
        srv = (ROOT_DIR / "sidecars" / "paper_viewer" / "server.mjs").read_text(encoding="utf-8")
        self.assertIn("color-scheme: dark;", srv)
        self.assertIn("select option, select optgroup", srv)


class TestPhase2And3CollaborationSuite(unittest.TestCase):
    """Verify Phase 2 (Comments, History Rollback, Track-Changes Diff PDF) & Phase 3 UI/JS contracts."""

    def test_python_latex_diff_engine_track_changes_and_preamble(self):
        import paper_collab

        old_tex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\section{Intro}\n"
            "Our method achieves 80 percent accuracy on HotpotQA.\n"
            "\\end{document}\n"
        )
        new_tex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\section{Intro}\n"
            "Our C2E method achieves 92 percent accuracy on HotpotQA.\n"
            "\\end{document}\n"
        )
        diff_tex, stats = paper_collab.build_python_latex_diff(old_tex, new_tex)
        self.assertIn("\\IfFileExists{ulem.sty}", diff_tex)
        self.assertIn("\\CMadd{", diff_tex)
        self.assertIn("\\CMdel{", diff_tex)
        self.assertGreater(stats["added_words"], 0)
        self.assertGreater(stats["deleted_words"], 0)

    def test_http_comments_history_lock_guarded_rollback_and_diff_pdf(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / ".paper_viewer").mkdir()
            tex = root / "paper.tex"
            pdf = root / "paper.pdf"
            tex.write_text(
                "\\documentclass{article}\n"
                "\\begin{document}\n"
                "\\section{Introduction}\n\n"
                "Version one baseline sentence explains the research problem in sufficient detail.\n\n"
                "\\end{document}\n",
                encoding="utf-8",
            )
            doc = pymupdf.open()
            pg = doc.new_page(width=612, height=792)
            pg.insert_text((72, 72), "1. Introduction", fontsize=12)
            pg.insert_text((72, 96), "Version two revised sentence explains the research problem in sufficient detail.", fontsize=10)
            doc.save(str(pdf))
            doc.close()

            (root / ".paper_viewer" / "paper_zh.json").write_text(
                json.dumps({
                    "file": "paper.pdf",
                    "tex": str(tex),
                    "items": [{
                        "id": "1-P1",
                        "page": 1,
                        "section": "§1 Introduction",
                        "title": "引言",
                        "anchor": "Version two revised sentence explains",
                        "en_preview": "Version two revised sentence explains the research problem in sufficient detail.",
                        "zh": "第二版修订句子详细阐述了研究问题。",
                        "lines": [5, 5],
                    }],
                }, ensure_ascii=False),
                encoding="utf-8",
            )

            git_env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Tester",
                "GIT_AUTHOR_EMAIL": "tester@example.com",
                "GIT_COMMITTER_NAME": "Tester",
                "GIT_COMMITTER_EMAIL": "tester@example.com",
            }
            (root / ".gitignore").write_text(".paper_viewer/\n*.aux\n*.log\n", encoding="utf-8")
            subprocess.run(["git", "init"], cwd=root, check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "add", "paper.tex", ".gitignore"], cwd=root, check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "commit", "-m", "v1"], cwd=root, check=True, capture_output=True, env=git_env)
            rev1 = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=root, check=True, capture_output=True, text=True).stdout.strip()

            tex.write_text(
                tex.read_text(encoding="utf-8").replace(
                    "Version one baseline sentence explains the research problem in sufficient detail.",
                    "Version two revised sentence explains the research problem in sufficient detail.",
                ),
                encoding="utf-8",
            )
            subprocess.run(["git", "add", "paper.tex"], cwd=root, check=True, capture_output=True, env=git_env)
            subprocess.run(["git", "commit", "-m", "v2"], cwd=root, check=True, capture_output=True, env=git_env)

            # Start real HTTP server against root
            orig_dir = paper_viewer.PAPER_DIR
            orig_def = paper_viewer.DEFAULT_FILE
            orig_zh = paper_viewer.EXPLICIT_ZH_PATH
            paper_viewer.PAPER_DIR = root
            paper_viewer.DEFAULT_FILE = "paper.pdf"
            paper_viewer.EXPLICIT_ZH_PATH = None
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), paper_viewer.ViewerHandler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()

            def req(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
                hdrs = dict(headers or {})
                if body is not None and "Content-Type" not in hdrs:
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=body, headers=hdrs)
                r = conn.getresponse()
                data = r.read()
                conn.close()
                return r.status, data

            authed = {
                "X-Viewer-Token": paper_viewer.SESSION_TOKEN,
                "Origin": f"http://127.0.0.1:{port}",
            }

            try:
                # 1. POST /api/comments without token rejected (403)
                st_noauth, _ = req("POST", "/api/comments", body=json.dumps({"action": "create_thread", "text": "x"}).encode())
                self.assertEqual(st_noauth, 403)

                # 2. Create, list, reply, delete comment thread
                st_c, raw_c = req(
                    "POST", "/api/comments",
                    body=json.dumps({"file": "paper.pdf", "action": "create_thread", "item_id": "1-P1", "author": "Ding", "text": "Tighten phrasing"}).encode(),
                    headers=authed,
                )
                self.assertEqual(st_c, 200)
                tid = json.loads(raw_c)["thread"]["id"]

                st_l, raw_l = req("GET", "/api/comments?file=paper.pdf")
                self.assertEqual(st_l, 200)
                self.assertEqual(len(json.loads(raw_l)["threads"]), 1)

                st_del, raw_del = req(
                    "POST", "/api/comments",
                    body=json.dumps({"file": "paper.pdf", "action": "delete_thread", "thread_id": tid}).encode(),
                    headers=authed,
                )
                self.assertEqual(st_del, 200)
                self.assertTrue(json.loads(raw_del)["ok"])

                # 3. Lock 1-P1 -> restoring paper.tex MUST be blocked unless unlocked!
                st_lk, raw_lk = req(
                    "POST", "/api/locks",
                    body=json.dumps({"file": "paper.pdf", "action": "lock", "ids": ["1-P1"]}).encode(),
                    headers=authed,
                )
                self.assertEqual(st_lk, 200)
                self.assertIn("1-P1", json.loads(raw_lk).get("locked_ids") or [])

                st_rb_blk, raw_rb_blk = req(
                    "POST", "/api/history",
                    body=json.dumps({"file": "paper.pdf", "action": "restore_file", "rev": rev1, "rel_path": "paper.tex"}).encode(),
                    headers=authed,
                )
                self.assertEqual(st_rb_blk, 200)
                rb_blk = json.loads(raw_rb_blk)
                self.assertFalse(rb_blk["ok"])
                self.assertTrue(rb_blk.get("locked_conflict"))

                # Unlock -> rollback succeeds cleanly
                req(
                    "POST", "/api/locks",
                    body=json.dumps({"file": "paper.pdf", "action": "unlock", "ids": ["1-P1"]}).encode(),
                    headers=authed,
                )
                st_rb_ok, raw_rb_ok = req(
                    "POST", "/api/history",
                    body=json.dumps({"file": "paper.pdf", "action": "restore_file", "rev": rev1, "rel_path": "paper.tex"}).encode(),
                    headers=authed,
                )
                self.assertEqual(st_rb_ok, 200)
                self.assertTrue(json.loads(raw_rb_ok)["ok"])
                self.assertIn("Version one baseline sentence explains", tex.read_text(encoding="utf-8"))

                # 4. Build Diff PDF + fetch meta & vector SVG page
                if shutil.which("pdflatex"):
                    st_dp, raw_dp = req(
                        "POST", "/api/diff_pdf",
                        body=json.dumps({"file": "paper.pdf", "rev_a": rev1, "rev_b": "HEAD"}).encode(),
                        headers=authed,
                    )
                    self.assertEqual(st_dp, 200)
                    dp = json.loads(raw_dp)
                    self.assertTrue(dp["ok"], dp)
                    self.assertGreaterEqual(dp["page_count"], 1)

                    st_dm, raw_dm = req("GET", "/api/diff_pdf/meta?file=paper.pdf")
                    self.assertEqual(st_dm, 200)
                    self.assertTrue(json.loads(raw_dm)["available"])

                    st_ds, raw_ds = req("GET", "/api/diff_pdf/page/0.svg?file=paper.pdf")
                    self.assertEqual(st_ds, 200)
                    self.assertIn(b"<svg", raw_ds)
            finally:
                srv.shutdown()
                srv.server_close()
                paper_viewer.PAPER_DIR = orig_dir
                paper_viewer.DEFAULT_FILE = orig_def
                paper_viewer.EXPLICIT_ZH_PATH = orig_zh

    def test_phase2_and_phase3_frontend_markers_and_js_syntax(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            'id="diffPdfBanner"',
            'id="paneTabCommentsBtn"',
            'id="paneTabHistoryBtn"',
            'id="commentsViewWrap"',
            'id="historyViewWrap"',
            'id="collabMenuBtn"',
            'id="collabPopover"',
            'id="collabLanStartBtn"',
            'id="collabLanStopBtn"',
            'id="collabLanIpSelect"',
            'id="texCollabStrip"',
            'id="texDraftBanner"',
            "function collabTransformOps(",
            "function collabCompileDraftPreview(",
            "function collabMergeCommitDraft(",
            "function connectCollabRoom(",
            "async function callLanRoomApi(",
        ):
            self.assertIn(marker, html)
        self.assertNotIn("scrollIntoView", html)
        p3_idx = html.find("Phase 3: Multi-User Live OT")
        self.assertGreater(p3_idx, 0)
        self.assertNotIn(".innerHTML", html[p3_idx:])

        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
            with tempfile.TemporaryDirectory() as tmp:
                for idx, js_src in enumerate(scripts):
                    js_file = Path(tmp) / f"p23_check_{idx}.js"
                    js_file.write_text(js_src, encoding="utf-8")
                    chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                    self.assertEqual(chk.returncode, 0, f"JS syntax error:\n{chk.stderr}")

    def test_collab_popover_stacking_context_and_relay_error_fallback(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")

        def css_z(selector: str) -> int:
            m = re.search(re.escape(selector) + r"\s*\{[^}]*?z-index\s*:\s*(\d+)\s*;", html, re.DOTALL)
            self.assertIsNotNone(m, f"Missing z-index for {selector}")
            return int(m.group(1))

        toolbar_z = css_z(".toolbar")
        empty_guide_z = css_z(".empty-guide")
        diff_banner_z = css_z(".diff-pdf-banner")
        sel_bar_z = css_z(".sel-action-bar")
        modal_z = css_z(".review-modal-backdrop")
        toast_z = css_z(".toast")

        # .toolbar is a flex item creating a stacking context for #collabPopover/#gitPopover/#lockPopover;
        # it MUST sit above .empty-guide so users can click 🌐 协同 and join a room before opening a local PDF.
        self.assertGreater(toolbar_z, empty_guide_z)
        self.assertGreater(toolbar_z, diff_banner_z)
        self.assertGreater(toolbar_z, sel_bar_z)
        self.assertLess(toolbar_z, modal_z)
        self.assertGreater(toast_z, modal_z)

        # Verify relay error propagation and WebSocket-to-relay fallback contracts
        node_bin = shutil.which("node")
        if node_bin:
            def extract_fn(header: str) -> str:
                start = html.index(header)
                brace = html.index(") {", start) + 2
                depth = 0
                for idx in range(brace, len(html)):
                    ch = html[idx]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            return html[start:idx + 1]
                raise AssertionError(f"Unbalanced braces for {header}")

            fn_needs = extract_fn("function collabNeedsHttpRelay(")
            fn_proxy = extract_fn("async function collabProxyRequest(")
            fn_ws_sched = extract_fn("function scheduleWsReconnect(")
            fn_ws_open = extract_fn("function openCollabWebSocket(")
            fn_connect = extract_fn("function connectCollabRoom(")
            fn_install = extract_fn("function installRemoteRoomRpcProxy(")

            harness = f"""
const IS_MCP_APP = true;
const window = {{ location: {{ protocol: 'vscode-webview:' }} }};
const collabState = {{
  transport: 'ws', token: 'tok_1', user: 'Tester',
  ws: null, connected: false, connecting: false, manualDisconnect: false,
  apiBase: '', wsUrl: '', roomId: '', roomTitle: '', role: 'viewer',
  sandboxMode: 'local', inviteLinks: {{}}, inFlight: null, reconnectTimer: null,
  remoteRpcUrl: '', wsPingTimer: null, wsLastActivityAt: 0, wsReconnectAttempt: 0,
  wsSilentReconnect: false, wsReconnectToastShown: false, connectEpoch: 0, roomSessionSeq: 0,
}};
let relayFallbackCalls = 0;
const currentTex = {{ available: false }};
function collabUpdateUi() {{}}
function disconnectCollabRoom() {{ collabState.ws = null; collabState.connected = false; }}
function connectCollabViaRelay() {{ relayFallbackCalls += 1; collabState.transport = 'relay'; }}
function showToast() {{}}
function collabHandleServerMsg() {{}}
function collabJoinActiveFile() {{}}
function clearCollabSessionMeta() {{}}
function uninstallRemoteRoomRpcProxy() {{ collabState.remoteRpcUrl = ''; }}
const _LOCAL_ONLY_TOOLS = new Set(['app_lan_room', 'app_collab_proxy', 'app_get_state', 'app_save_state', 'app_updater']);
const COLLAB_TAB_ID = 'tab_test_1';
const COLLAB_DEVICE_ID = 'dev_test_1';
let _origLocalCallTool = null;
const MCP_BRIDGE = {{
  callTool: async (name) => {{
    if (name === 'app_collab_proxy') {{
      return {{ ok: false, status: 0, data: {{}}, error: '无法连接协同房间: ECONNREFUSED' }};
    }}
    return {{ ok: true }};
  }},
}};
class FakeWebSocket {{
  constructor(url) {{ this.url = url; FakeWebSocket.last = this; }}
  close() {{}}
}}
globalThis.WebSocket = FakeWebSocket;

{fn_needs}
{fn_proxy}
{fn_ws_sched}
{fn_ws_open}
{fn_connect}
{fn_install}

(async () => {{
  if (!collabNeedsHttpRelay('ws://100.110.145.43:8790/r/demo/ws')) {{
    throw new Error('Expected non-http webview protocol to require HTTP relay for ws://');
  }}
  window.location.protocol = 'http:';
  if (collabNeedsHttpRelay('ws://100.110.145.43:8790/r/demo/ws')) {{
    throw new Error('Expected plain http page not to force HTTP relay before WS attempt');
  }}

  // 1. collabProxyRequest must preserve error when app_collab_proxy returns ok:false with data:{{}}
  collabState.transport = 'relay';
  const r = await collabProxyRequest('http://100.110.145.43:8790/r/demo/api/relay', {{ payload: {{ action: 'connect' }} }});
  if (r.ok !== false || !String(r.error || '').includes('ECONNREFUSED')) {{
    throw new Error('collabProxyRequest swallowed proxy error: ' + JSON.stringify(r));
  }}

  // 2. installRemoteRoomRpcProxy must throw proxyRes.error instead of returning {{}}
  installRemoteRoomRpcProxy('http://100.110.145.43:8790/r/demo/rpc', 'tok_1');
  let caught = '';
  try {{
    await MCP_BRIDGE.callTool('open_paper', {{}});
  }} catch (err) {{
    caught = String(err && err.message || err);
  }}
  if (!caught.includes('ECONNREFUSED')) {{
    throw new Error('installRemoteRoomRpcProxy swallowed proxy error: ' + caught);
  }}

  // 3. connectCollabRoom must auto-fallback to HTTP relay if initial WS closes before opening
  collabState.transport = 'ws';
  connectCollabRoom({{
    roomId: 'demo',
    token: 'tok_1',
    wsUrl: 'ws://100.110.145.43:8790/r/demo/ws',
    apiBase: 'http://100.110.145.43:8790/r/demo/api',
  }});
  FakeWebSocket.last.onclose();
  if (relayFallbackCalls !== 1 || collabState.transport !== 'relay') {{
    throw new Error('Expected immediate fallback to HTTP relay on initial WS close');
  }}
  console.log('COLLAB_REGRESSION_OK');
}})().catch((err) => {{ console.error(err); process.exit(1); }});
"""
            with tempfile.TemporaryDirectory() as tmp:
                js_file = Path(tmp) / "collab_regression.mjs"
                js_file.write_text(harness, encoding="utf-8")
                chk = subprocess.run([node_bin, str(js_file)], capture_output=True, text=True, timeout=10)
                self.assertEqual(chk.returncode, 0, f"Collab regression failed:\n{chk.stdout}\n{chk.stderr}")
                self.assertIn("COLLAB_REGRESSION_OK", chk.stdout)

    def test_v070_multi_author_diff_latex_http_edits_and_frontend_markers(self):
        import paper_collab

        # 1. Pure-Python multi-author LaTeX diff emits per-author RGB color macros & Revision Colors legend
        old_tex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\maketitle\n"
            "\\section{Introduction}\n"
            "Original first sentence.\n"
            "Original second sentence.\n"
            "\\end{document}\n"
        )
        new_tex = (
            "\\documentclass{article}\n"
            "\\begin{document}\n"
            "\\maketitle\n"
            "\\section{Introduction}\n"
            "Original first sentence vs.\\ Alice refinement.\n"
            "Original second sentence with Bob benchmark.\n"
            "\\end{document}\n"
        )
        diff_tex, stats = paper_collab.build_python_latex_diff(
            old_tex,
            new_tex,
            multi_author=True,
            line_authors={
                5: ("Alice", "#6aa1ff"),
                6: ("Bob", "#f59e0b"),
            },
        )
        self.assertIn("\\CMaddA{", diff_tex)
        self.assertIn("\\CMaddB{", diff_tex)
        self.assertNotIn("vs.\\}", diff_tex)
        self.assertIn("Revision Colors", diff_tex)
        self.assertIn("Alice", diff_tex)
        self.assertIn("Bob", diff_tex)
        self.assertEqual({a["user"] for a in stats["authors"]}, {"Alice", "Bob"})

        # 2. HTTP GET/POST /api/edits + CSRF protection
        with tempfile.TemporaryDirectory() as tmp:
            tdir = Path(tmp)
            pdf = tdir / "paper.pdf"
            tex = tdir / "paper.tex"
            make_test_pdf(pdf)
            tex.write_text(new_tex, encoding="utf-8")
            ep = tdir / ".paper_viewer" / "paper.edits.json"
            ep.parent.mkdir(parents=True, exist_ok=True)
            ep.write_text(json.dumps({
                "version": 1,
                "authorColors": {"Alice": "#6aa1ff", "Bob": "#f59e0b"},
                "files": {
                    "paper.tex": {
                        "5": {"user": "Alice", "color": "#6aa1ff", "ts": 10, "rev": 1},
                        "6": {"user": "Bob", "color": "#f59e0b", "ts": 20, "rev": 2},
                    }
                },
            }), encoding="utf-8")

            orig_dir = paper_viewer.PAPER_DIR
            orig_def = paper_viewer.DEFAULT_FILE
            orig_zh = paper_viewer.EXPLICIT_ZH_PATH
            paper_viewer.PAPER_DIR = tdir
            paper_viewer.DEFAULT_FILE = pdf.name
            paper_viewer.EXPLICIT_ZH_PATH = None
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), paper_viewer.ViewerHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()

            def _req(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                hdrs = dict(headers or {})
                if body is not None and "Content-Type" not in hdrs:
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=body, headers=hdrs)
                r = conn.getresponse()
                raw = r.read()
                conn.close()
                return r.status, raw

            try:
                base = f"http://127.0.0.1:{port}"
                st, raw = _req("GET", f"/api/edits?file={pdf.name}")
                self.assertEqual(st, 200)
                data = json.loads(raw.decode("utf-8"))
                self.assertEqual({a["user"] for a in data["authors"]}, {"Alice", "Bob"})

                # POST without token must return 403
                st_no_tok, _ = _req(
                    "POST",
                    "/api/edits",
                    json.dumps({"file": pdf.name, "action": "clear"}),
                    headers={"Origin": base},
                )
                self.assertEqual(st_no_tok, 403)

                # POST with valid token clears edits
                st_ok, raw_clr = _req(
                    "POST",
                    "/api/edits",
                    json.dumps({"file": pdf.name, "action": "clear"}),
                    headers={"Origin": base, "X-Viewer-Token": paper_viewer.SESSION_TOKEN},
                )
                self.assertEqual(st_ok, 200)
                self.assertEqual(json.loads(raw_clr.decode("utf-8"))["authors"], [])
            finally:
                srv.shutdown()
                srv.server_close()
                paper_viewer.PAPER_DIR = orig_dir
                paper_viewer.DEFAULT_FILE = orig_def
                paper_viewer.EXPLICIT_ZH_PATH = orig_zh

        # 3. Frontend v0.7.0 markers
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            'id="authorColorBtn"',
            'id="authorLegendBar"',
            'id="authorLegendChips"',
            'id="authorModeGitBtn"',
            'id="authorDiffPdfBtn"',
            'id="histMultiAuthorDiffBtn"',
            "function renderPdfAuthorOverlays(",
            "function getAuthorAttributionForItem(",
            "async function jumpToNextAuthorEdit(",
            "async function loadAuthorEdits(",
        ):
            self.assertIn(marker, html)

    def test_v080_http_projects_api_uri_decoding_and_frontend_markers(self):
        import paper_collab

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "科研项目"
            pa = root / "ProjAlpha" / "paper"
            pb = root / "ProjBeta" / "paper"
            pa.mkdir(parents=True)
            pb.mkdir(parents=True)
            pdf_a = pa / "alpha.pdf"
            pdf_b = pb / "beta.pdf"
            make_test_pdf(pdf_a)
            make_test_pdf(pdf_b)
            (pa / "alpha.tex").write_text("\\documentclass{article}\\begin{document}A\\end{document}\n", encoding="utf-8")
            (pb / "beta.tex").write_text("\\documentclass{article}\\begin{document}B\\end{document}\n", encoding="utf-8")

            # Verify percent-encoded file:// URI decoding with Chinese folder names
            decoded = paper_collab.uri_to_local_path((root / "ProjAlpha").as_uri())
            self.assertEqual(decoded, (root / "ProjAlpha").resolve())

            orig_dir = paper_viewer.PAPER_DIR
            orig_def = paper_viewer.DEFAULT_FILE
            orig_zh = paper_viewer.EXPLICIT_ZH_PATH
            orig_roots = list(paper_viewer._HTTP_SCAN_ROOTS)
            paper_viewer.PAPER_DIR = pa
            paper_viewer.DEFAULT_FILE = pdf_a.name
            paper_viewer.EXPLICIT_ZH_PATH = None
            paper_viewer._HTTP_SCAN_ROOTS[:] = []
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), paper_viewer.ViewerHandler)
            port = srv.server_address[1]
            t = threading.Thread(target=srv.serve_forever, daemon=True)
            t.start()

            def _req(method, path, body=None, headers=None):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=15)
                hdrs = dict(headers or {})
                if body is not None and "Content-Type" not in hdrs:
                    hdrs["Content-Type"] = "application/json"
                conn.request(method, path, body=body, headers=hdrs)
                r = conn.getresponse()
                raw = r.read()
                conn.close()
                return r.status, raw

            try:
                base = f"http://127.0.0.1:{port}"
                st, raw = _req("GET", f"/api/projects?file={pdf_a.name}")
                self.assertEqual(st, 200)
                cat = json.loads(raw.decode("utf-8"))
                self.assertTrue(cat["ok"])
                names = [p["name"] for p in cat["projects"]]
                self.assertIn("ProjAlpha", names)
                self.assertIn("ProjBeta", names)

                # POST /api/projects without CSRF token must return 403
                st_no_tok, _ = _req("POST", "/api/projects", json.dumps({"add_root": str(root)}), headers={"Origin": base})
                self.assertEqual(st_no_tok, 403)
            finally:
                srv.shutdown()
                srv.server_close()
                paper_viewer.PAPER_DIR = orig_dir
                paper_viewer.DEFAULT_FILE = orig_def
                paper_viewer.EXPLICIT_ZH_PATH = orig_zh
                paper_viewer._HTTP_SCAN_ROOTS[:] = orig_roots

        # Frontend v0.8.0 markers (Project switcher + Overleaf-style isolated compile)
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            'id="projectSearchInput"',
            'id="autoSwitchWorkspaceChk"',
            'id="projectSidebarList"',
            'id="projectPapersList"',
            'id="publishSharedPdfBtn"',
            'id="cleanCacheRecompileBtn"',
            "async function loadProjectCatalog(",
            "async function handleWorkspaceUrisChanged(",
            "onWorkspaceChange",
            "async function collabIsolatedCompile(",
            "function enterUserBuildPdfMode(",
            "async function collabPublishSharedPdf(",
        ):
            self.assertIn(marker, html)

    def test_v082_collab_session_persistence_and_relay_auto_reconnect(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            "paper_collab_session",
            "function saveCollabSessionMeta(",
            "async function loadCollabSessionMetaAsync(",
            "function clearCollabSessionMeta(",
            "function scheduleRelayReconnect(",
            "function attachHostToLanRoom(",
            "async function autoRestoreCollabSession(",
            "🔄 协同重连中",
        ):
            self.assertIn(marker, html)

        # Ensure Phase 3 / collab JS still contains zero .innerHTML usages
        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        # Execute real Node harness verifying scheduleRelayReconnect handles expired / transient disconnect
        # with backoff retry without clearing session or permanently disconnecting.
        node_bin = shutil.which("node")
        if node_bin:
            def extract_fn(header: str) -> str:
                start = html.index(header)
                brace = html.index(") {", start) + 2
                depth = 0
                for idx in range(brace, len(html)):
                    ch = html[idx]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            return html[start:idx + 1]
                raise AssertionError(f"Unbalanced braces for {header}")

            fn_sched = extract_fn("function scheduleRelayReconnect(")
            fn_relay = extract_fn("async function connectCollabViaRelay(")
            harness = f"""
const IS_MCP_APP = true;
const document = {{ hidden: false }};
let currentPdfPath = '/tmp/paper.pdf';
const currentTex = {{ available: false }};
const toasts = [];
let clearedSession = 0;
let connectAttempt = 0;
const collabState = {{
  transport: 'relay', token: 'edt_1', user: 'Guest',
  ws: null, connected: false, connecting: false, manualDisconnect: false,
  apiBase: 'http://10.0.0.2:8790/r/demo/api', wsUrl: 'ws://10.0.0.2:8790/r/demo/ws',
  clientId: '', inFlight: null, reconnectTimer: null, relayPollTimer: null,
  relayOutbox: [], relaySending: false, relayReconnectAttempt: 0, connectEpoch: 0, remoteRpcUrl: 'http://10.0.0.2:8790/r/demo/rpc',
}};
const COLLAB_TAB_ID = 'tab_test_2';
const COLLAB_DEVICE_ID = 'dev_test_2';
const MCP_BRIDGE = {{ callTool: async () => ({{ ok: true }}) }};
function collabUpdateUi() {{}}
function showToast(m) {{ toasts.push(String(m)); }}
function clearCollabSessionMeta() {{ clearedSession += 1; }}
function disconnectCollabRoom(m) {{ collabState.manualDisconnect = m; collabState.connected = false; }}
function collabHandleServerMsg() {{}}
function collabJoinActiveFile() {{}}
function applyOpenPaperPayload() {{}}
async function collabProxyRequest(_url, {{ payload }}) {{
  if (payload.action === 'connect') {{
    connectAttempt += 1;
    if (connectAttempt === 1) return {{ ok: false, status: 0, error: 'ECONNREFUSED' }};
    return {{ ok: true, clientId: 'cid_' + connectAttempt, messages: [] }};
  }}
  if (payload.action === 'poll') {{
    return {{ ok: true, expired: true }};
  }}
  return {{ ok: true }};
}}
{fn_sched}
{fn_relay}
(async () => {{
  // 1. Initial connect fails transiently -> scheduleRelayReconnect MUST arm retry (not clear session!)
  await connectCollabViaRelay();
  if (!collabState.connecting || collabState.relayReconnectAttempt !== 1) {{
    throw new Error('Expected relayReconnectAttempt=1 on transient connect failure');
  }}
  if (clearedSession !== 0) throw new Error('Must NOT clear session on transient failure');
  if (!collabState.reconnectTimer) throw new Error('Expected reconnectTimer to be armed');
  clearTimeout(collabState.reconnectTimer);
  collabState.reconnectTimer = null;

  // 2. Second connect succeeds -> resets attempt counter to 0 and shows recovered toast
  await connectCollabViaRelay();
  if (!collabState.connected || collabState.relayReconnectAttempt !== 0) {{
    throw new Error('Expected connected=true and attempt reset to 0 after recovery');
  }}
  if (!toasts.some(t => t.includes('已自动重连'))) {{
    throw new Error('Expected auto-reconnect success toast');
  }}
  if (collabState.relayPollTimer) clearTimeout(collabState.relayPollTimer);
  console.log('RELAY_RECONNECT_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"Relay reconnect harness failed: {res.stderr}\n{res.stdout}")
            self.assertIn("RELAY_RECONNECT_OK", res.stdout)

    def test_v083_comment_auto_anchor_and_pdf_pin_overlays(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            ".pdf-comment-wash",
            ".pdf-comment-sent-hl",
            ".pdf-comment-pin",
            ".comment-thread.is-flash",
            'id="commentBindActiveBtn"',
            "ov-comment",
            "function findMatchingEnSentIndices(",
            "function renderPdfCommentOverlays(",
            "function buildCommentTargetFromActiveContext(",
            "function syncCommentDraftTargetFromActive(",
            "async function focusCommentThreadFromPdf(",
            "reanchor_thread",
            "🔗 改绑当前句",
            "✕ 取消绑定",
        ):
            self.assertIn(marker, html)

        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        node_bin = shutil.which("node")
        if node_bin:
            start = html.index("function findMatchingEnSentIndices(")
            brace = html.index(") {", start) + 2
            depth = 0
            fn_src = ""
            for idx in range(brace, len(html)):
                ch = html[idx]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        fn_src = html[start:idx + 1]
                        break
            self.assertTrue(fn_src, "Could not extract findMatchingEnSentIndices")
            harness = f"""
{fn_src}
const item = {{
  id: '2.1-P1',
  sent_map: {{
    en_sents: [
      {{ text: 'Direct KV-cache reuse (e.g., KVCOMM; Ye et al., 2025) requires identical architectures.' }},
      {{ text: 'Among heterogeneous prefill-only methods, Cache-to-Cache (C2C) is the representative approach.' }},
    ],
  }},
}};
const exact = findMatchingEnSentIndices(item, 'Direct KV-cache reuse (e.g., KVCOMM; Ye et al., 2025) requires identical architectures.');
if (exact.length !== 1 || exact[0] !== 0) throw new Error('Exact match failed: ' + JSON.stringify(exact));
const fuzzy = findMatchingEnSentIndices(item, 'Cache-to-Cache (C2C) is representative approach among heterogeneous prefill methods');
if (fuzzy.length !== 1 || fuzzy[0] !== 1) throw new Error('Fuzzy match failed: ' + JSON.stringify(fuzzy));
console.log('COMMENT_MATCH_OK');
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"Comment match harness failed: {res.stderr}\n{res.stdout}")
            self.assertIn("COMMENT_MATCH_OK", res.stdout)

    def test_v090_sidecar_workspace_filter_and_per_paper_collab_markers(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            'id="collabLanOtherRoomsNote"',
            "collab_host_sessions",
            "collab_guest_sessions",
            "function normCollabPdfKey(",
            "async function syncCollabForCurrentPaper(",
            "__CHENGMEN_REMOTE_COLLAB_ACTIVE__",
        ):
            self.assertIn(marker, html)
        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        bridge_path = Path(paper_viewer.__file__).resolve().parent / "sidecars" / "paper_viewer" / "sidecar_bridge.js"
        bridge_src = bridge_path.read_text(encoding="utf-8")
        for marker in ("function normalizeFsPath(", "function pathBelongsToWorkspace(", "getWorkspaceUris", "workspace_uris"):
            self.assertIn(marker, bridge_src)

        node_bin = shutil.which("node")
        if node_bin:
            def extract_fn(src: str, header: str) -> str:
                start = src.index(header)
                brace = src.index(") {", start) + 2
                depth = 0
                for idx in range(brace, len(src)):
                    ch = src[idx]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            return src[start:idx + 1]
                raise AssertionError(f"Unbalanced braces for {header}")

            fn_norm = extract_fn(bridge_src, "function normalizeFsPath(")
            fn_belongs = extract_fn(bridge_src, "function pathBelongsToWorkspace(")
            harness = f"""
{fn_norm}
{fn_belongs}
const kvWs = ['file:///g%3A/%E7%A7%91%E7%A0%94%E9%A1%B9%E7%9B%AE/%E3%80%901%E3%80%91-KV2R'];
if (!pathBelongsToWorkspace('G:\\\\科研项目\\\\【1】-KV2R\\\\paper\\\\main_icml2027.pdf', kvWs)) {{
  throw new Error('Expected KV2R PDF to belong to KV2R workspace');
}}
if (pathBelongsToWorkspace('G:\\\\科研项目\\\\农业论文项目\\\\paper\\\\agri.pdf', kvWs)) {{
  throw new Error('Agri PDF must NOT match KV2R workspace');
}}
console.log('WS_ISOLATION_OK');
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"Workspace isolation harness failed: {res.stderr}\n{res.stdout}")
            self.assertIn("WS_ISOLATION_OK", res.stdout)

    def test_v091_framed_float_theorem_box_does_not_swallow_column_continuation(self):
        """Regression test for v0.9.1: a framed floating theorem box at the top of the right column
        must NOT swallow the column-wrapped continuation prose from the bottom of the left column,
        and run-in theorem headings + (i)/(ii) markers must align 1-to-1."""
        import pymupdf

        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            pdf_path = pdir / "two_col_thm.pdf"
            zh_path = pdir / "two_col_thm_zh.json"

            doc = pymupdf.open()
            pg = doc.new_page(width=612, height=792)
            # Left column bottom prose ending mid-sentence (unclosed paren)
            pg.insert_textbox(
                pymupdf.Rect(55, 620, 290, 710),
                "Spherical Scale Alignment. Under squared error, token directions cancel. "
                "One vector V = [v0] (K = 1, 2 KB in bf16",
                fontsize=9.5,
            )
            # Right column top: framed tcolorbox-style floating theorem box (outer border + tinted fill)
            box_outer = pymupdf.Rect(307, 68, 542, 265)
            box_inner = pymupdf.Rect(308, 69, 541, 264)
            pg.draw_rect(box_outer, color=(0.17, 0.21, 0.25), fill=(0.95, 0.97, 0.99), width=1.0)
            pg.draw_rect(box_inner, fill=(0.95, 0.97, 0.99))
            pg.insert_textbox(
                pymupdf.Rect(317, 76, 532, 255),
                "Theorem 3.1 (Spherical Alignment and Recovery). Under Assumption B.1, suppose error is bounded.\n"
                "(i) Candidate alignment. If margin exceeds noise, v0 preserves cosine ranking.\n"
                "(ii) Posterior identifiability. A linear decoder recovers exact posterior p.",
                fontsize=9.5,
            )
            # Right column directly below the framed box: continuation of left-column prose
            pg.insert_textbox(
                pymupdf.Rect(307, 290, 542, 345),
                "for Qwen3-0.6B; Yang et al., 2025) suffices for inferential decisions, motivating our next step.",
                fontsize=9.5,
            )
            # Next section below continuation
            pg.insert_textbox(
                pymupdf.Rect(307, 365, 542, 420),
                "3.2. Shallow-KV Span Extension. We exploit depth duality inside the cache.",
                fontsize=9.5,
            )
            doc.save(str(pdf_path))
            doc.close()

            zh_payload = {
                "file": "two_col_thm.pdf",
                "title_zh": "测试论文",
                "items": [
                    {
                        "id": "3.1-P3",
                        "page": 1,
                        "anchor": "Spherical Scale Alignment.",
                        "zh": "球面尺度对齐在平方误差下方向抵消。单个向量（含 Qwen3-0.6B）足以支撑推理决策并引出下一步。",
                    },
                    {
                        "id": "3.1-Thm1",
                        "page": 1,
                        "anchor": "Theorem 3.1",
                        "zh": "定理 3.1（球面候选对齐与后验恢复）：在假设 B.1 下误差有界。(i) 候选对齐：若间隔大于噪声则保序。(ii) 后验可辨识性：线性解码器精确还原后验 p。",
                    },
                    {
                        "id": "3.2-P1",
                        "page": 1,
                        "anchor": "3.2. Shallow-KV Span Extension.",
                        "zh": "我们利用缓存内的深度对偶性。",
                    },
                ],
            }
            zh_path.write_text(json.dumps(zh_payload, ensure_ascii=False, indent=2), encoding="utf-8")

            data = paper_viewer.get_zh_for(pdf_path, explicit_zh=zh_path)
            by_id = {it["id"]: it for it in data["items"]}

            thm_sents = [s["text"] for s in (by_id["3.1-Thm1"].get("sent_map") or {}).get("en_sents") or []]
            p3_sents = [s["text"] for s in (by_id["3.1-P3"].get("sent_map") or {}).get("en_sents") or []]
            thm_joined = " ".join(thm_sents)
            p3_joined = " ".join(p3_sents)

            self.assertNotIn("Qwen3-0.6B", thm_joined, f"Theorem box swallowed continuation prose: {thm_sents}")
            self.assertIn("Qwen3-0.6B", p3_joined, f"3.1-P3 lost its column-wrapped continuation: {p3_sents}")
            self.assertEqual(len(thm_sents), 3, f"Expected 3 merged theorem sentences, got {thm_sents}")
            self.assertEqual(
                (by_id["3.1-Thm1"].get("sent_map") or {}).get("zh_to_en"),
                [[0], [1], [2]],
            )

    def test_v092_margin_lineno_block_float_infer_stale_sent_align_and_bridge_candidate(self):
        """Regression suite for v0.9.2:
        1) Multi-line left-margin line-number block (ICML style) must be stripped so regions never overlap full-column.
        2) Float kind inference classifies 'Table 2.' / 'Figure 4.' without kind, but NEVER 'Table of Contents' or prose.
        3) Stale manual sent_align that misses newly added trailing English sentences or out-of-bounds indices falls back cleanly.
        4) Guest disconnect restores local workspace paper, and sidecar_bridge resolves per-workspace project_last_paper."""
        import pymupdf

        # 1a. Direct unit checks on _is_margin_line_number with whole-column ICML line-number block
        col_nums = "\n".join(str(n) for n in range(165, 220))
        self.assertTrue(paper_viewer._is_margin_line_number(25.0, 40.0, col_nums, 612.0, body_left_x=54.0))
        self.assertFalse(paper_viewer._is_margin_line_number(55.0, 70.0, col_nums, 612.0, body_left_x=54.0))
        self.assertFalse(paper_viewer._is_margin_line_number(25.0, 40.0, "165 foo", 612.0, body_left_x=54.0))

        # 1b. End-to-end PDF check: ICML margin line numbers must not inflate first paragraph's y1 to bottom of page
        with tempfile.TemporaryDirectory() as tmp:
            pdir = Path(tmp)
            pdf_path = pdir / "icml_lineno.pdf"
            zh_path = pdir / "icml_lineno_zh.json"

            doc = pymupdf.open()
            pg = doc.new_page(width=612, height=792)
            # Continuous vertical block of 30 left-margin line numbers (x=24..38)
            pg.insert_textbox(
                pymupdf.Rect(24, 90, 40, 680),
                "\n".join(f"{n:03d}" for n in range(165, 195)),
                fontsize=7.5,
            )
            pg.insert_textbox(
                pymupdf.Rect(55, 95, 290, 175),
                "1. Introduction. First paragraph introduces the problem clearly. It has two sentences.",
                fontsize=9.5,
            )
            pg.insert_textbox(
                pymupdf.Rect(55, 210, 290, 310),
                "2. Method. Second paragraph describes the closed-form readout. "
                "A third sentence was appended later after editing the LaTeX manuscript.",
                fontsize=9.5,
            )
            pg.insert_textbox(
                pymupdf.Rect(55, 360, 290, 430),
                "Table 2. Main comparison across benchmarks showing strong gains.",
                fontsize=9.0,
            )
            doc.save(str(pdf_path))
            doc.close()

            zh_payload = {
                "file": "icml_lineno.pdf",
                "title_zh": "测试行号过滤",
                "items": [
                    {
                        "id": "P1",
                        "page": 1,
                        "anchor": "1. Introduction.",
                        "zh": "第一段清晰介绍问题。本段包含两句话。",
                    },
                    {
                        "id": "P2",
                        "page": 1,
                        "anchor": "2. Method.",
                        "zh": "第二段描述闭式读出方法。后续编辑又追加了一句。",
                        # Stale sent_align: only maps [0] and [1], missing trailing en sentence index 2!
                        "sent_align": [[0], [1]],
                    },
                    {
                        "id": "Tab2",
                        "page": 1,
                        # Intentionally omits "kind" to verify auto-inference from "Table 2."
                        "anchor": "Table 2.",
                        "zh": "表 2 展示跨基准主对比结果。",
                    },
                ],
            }
            zh_path.write_text(json.dumps(zh_payload, ensure_ascii=False, indent=2), encoding="utf-8")

            data = paper_viewer.get_zh_for(pdf_path, explicit_zh=zh_path)
            regions = data["regions"]
            p1_regs = [r for r in regions if r["id"] == "P1"]
            p2_regs = [r for r in regions if r["id"] == "P2"]
            self.assertEqual(len(p1_regs), 1)
            self.assertEqual(len(p2_regs), 1)
            # P1 must NOT expand downward into P2 because of the margin line-number block!
            self.assertLess(p1_regs[0]["rect"][3], p2_regs[0]["rect"][1], f"P1 overlapped P2: {p1_regs[0]} vs {p2_regs[0]}")

            # Stale sent_align on P2 must fall back and cover ALL English sentences (including trailing idx)
            by_id = {it["id"]: it for it in data["items"]}
            p2_smap = by_id["P2"].get("sent_map") or {}
            n_en_p2 = len(p2_smap.get("en_sents") or [])
            covered_p2 = {idx for grp in (p2_smap.get("zh_to_en") or []) for idx in grp}
            self.assertGreaterEqual(n_en_p2, 2)
            self.assertIn(n_en_p2 - 1, covered_p2, f"Trailing sentence dropped by stale sent_align: {p2_smap}")

            # Tab2 without explicit kind must be matched cleanly as a table float
            tab2_regs = [r for r in regions if r["id"] == "Tab2"]
            self.assertEqual(len(tab2_regs), 1)

        # 2. Direct unit checks on _infer_item_kind
        self.assertEqual(paper_viewer._infer_item_kind({"anchor": "Table 2."}), "table")
        self.assertEqual(paper_viewer._infer_item_kind({"anchor": "Table F.1. Summary"}), "table")
        self.assertEqual(paper_viewer._infer_item_kind({"anchor": "Fig. 4: Depth probe"}), "figure")
        self.assertEqual(paper_viewer._infer_item_kind({"anchor": "Table of Contents"}), "")
        self.assertEqual(paper_viewer._infer_item_kind({"anchor": "Table 2 summarizes the gains."}), "")
        self.assertEqual(paper_viewer._infer_item_kind({"kind": "prose", "anchor": "Table 2."}), "prose")

        # 3. Direct unit checks on _parse_manual_sent_align
        self.assertIsNone(paper_viewer._parse_manual_sent_align([[0], [1]], 2, 3))
        self.assertIsNone(paper_viewer._parse_manual_sent_align([[0], [5]], 2, 3))
        self.assertIsNone(paper_viewer._parse_manual_sent_align([[0], []], 2, 2))
        self.assertEqual(paper_viewer._parse_manual_sent_align([[0], [1, 2]], 2, 3), [[0], [1, 2]])

        # 4. Guest disconnect local workspace restore + sidecar_bridge workspace state candidate
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        self.assertIn("const wasRemote = Boolean(collabState.remoteRpcUrl);", html)
        self.assertIn("已断开多人协同房间，已切回本地工作区", html)
        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        bridge_path = Path(paper_viewer.__file__).resolve().parent / "sidecars" / "paper_viewer" / "sidecar_bridge.js"
        bridge_src = bridge_path.read_text(encoding="utf-8")
        self.assertIn("function pickWorkspaceStateCandidate(", bridge_src)

        node_bin = shutil.which("node")
        if node_bin:
            def extract_fn(src: str, header: str) -> str:
                start = src.index(header)
                brace = src.index(") {", start) + 2
                depth = 0
                for idx in range(brace, len(src)):
                    ch = src[idx]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            return src[start:idx + 1]
                raise AssertionError(f"Unbalanced braces for {header}")

            harness = "\n".join([
                extract_fn(bridge_src, "function normalizeFsPath("),
                extract_fn(bridge_src, "function pathBelongsToWorkspace("),
                extract_fn(bridge_src, "function findRecentEntryForPdf("),
                extract_fn(bridge_src, "function findOpenedAtForPdf("),
                extract_fn(bridge_src, "function pickWorkspaceStateCandidate("),
                """
const kvWs = ['file:///g%3A/proj/kv2r'];
const st = {
  last_pdf: 'G:\\\\proj\\\\agri\\\\paper\\\\agri.pdf',
  last_zh: '',
  recent_papers: [
    { pdf_path: 'G:\\\\proj\\\\agri\\\\paper\\\\agri.pdf', zh_path: '', opened_at: '2026-12-05T08:00:05Z' },
    { pdf_path: 'G:\\\\proj\\\\kv2r\\\\paper\\\\main.pdf', zh_path: 'G:\\\\proj\\\\kv2r\\\\paper\\\\custom_zh.json', opened_at: '2026-12-05T08:00:03Z' },
  ],
  project_last_paper: {
    'g:/proj/kv2r': { pdf_path: 'G:\\\\proj\\\\kv2r\\\\paper\\\\main.pdf', zh_path: 'G:\\\\proj\\\\kv2r\\\\paper\\\\custom_zh.json', project_root: 'G:\\\\proj\\\\kv2r', opened_at: '2026-12-05T08:00:03Z' },
    'g:/proj/agri': { pdf_path: 'G:\\\\proj\\\\agri\\\\paper\\\\agri.pdf', zh_path: '', project_root: 'G:\\\\proj\\\\agri', opened_at: '2026-12-05T08:00:05Z' },
  },
};
const cKv = pickWorkspaceStateCandidate(st, kvWs, 'G:\\\\proj\\\\kv2r\\\\paper\\\\main.pdf');
if (!cKv || !cKv.belongsToMyWs || normalizeFsPath(cKv.pdfPath) !== 'g:/proj/kv2r/paper/main.pdf' || cKv.openedAt !== '2026-12-05T08:00:03Z') {
  throw new Error('KV2R workspace missed its own project_last_paper when global last_pdf belonged to agri: ' + JSON.stringify(cKv));
}
if (!cKv.hasZhField || normalizeFsPath(cKv.zhPath) !== 'g:/proj/kv2r/paper/custom_zh.json') {
  throw new Error('KV2R workspace must preserve its explicit zh_path when global last_pdf belongs to agri: ' + JSON.stringify(cKv));
}
const cEmpty = pickWorkspaceStateCandidate(st, ['file:///g%3A/proj/empty_proj'], '');
if (cEmpty !== null) {
  throw new Error('Empty unrelated workspace must not pick another project PDF: ' + JSON.stringify(cEmpty));
}
console.log('V092_BRIDGE_OK');
""",
            ])
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"v0.9.2 bridge harness failed: {res.stderr}\n{res.stdout}")
            self.assertIn("V092_BRIDGE_OK", res.stdout)


class TestVenueRefsAndTopExemplarLibrary(unittest.TestCase, _ServerTestMixin):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp(prefix="pv_venue_refs_"))
        self.paper_dir = self.root / "paper"
        self.paper_dir.mkdir(parents=True)
        self.pdf = self.paper_dir / "main_icml2027.pdf"
        make_test_pdf(self.pdf)
        import venue_refs as vr_mod
        self.vr = vr_mod

    def tearDown(self):
        self.stop_test_server()
        shutil.rmtree(self.root, ignore_errors=True)

    def test_tier_priority_and_ranking_best_spotlight_then_oral(self):
        self.assertEqual(self.vr.classify_tier("ICML 2025 Best Paper"), (0, "Best Paper"))
        self.assertEqual(self.vr.classify_tier("ICML 2025 Outstanding Paper"), (0, "Best Paper"))
        self.assertEqual(self.vr.classify_tier("Accept (spotlight)"), (1, "Spotlight"))
        self.assertEqual(self.vr.classify_tier("Accept (oral)"), (2, "Oral"))
        self.assertEqual(self.vr.classify_tier("Accept (poster)"), (4, "Poster"))

        cands = [
            {"title": "KV Cache Poster Paper", "venue": "ICML 2025 Poster", "year": 2025, "citations": 500, "abstract": "KV cache compression"},
            {"title": "KV Cache Oral Alpha", "venue": "ICML 2025 Oral", "year": 2025, "citations": 40, "abstract": "KV cache compression"},
            {"title": "KV Cache Spotlight Beta", "venue": "ICML 2026 Spotlight", "year": 2026, "citations": 10, "abstract": "KV cache compression"},
            {"title": "KV Cache Best Paper Gamma", "venue": "ICML 2024 Best Paper", "year": 2024, "citations": 200, "abstract": "KV cache compression"},
            # Duplicate title with lower tier should deduplicate and retain Spotlight
            {"title": "KV Cache Spotlight Beta", "venue": "ICML 2026 Poster", "year": 2026, "citations": 15, "abstract": "KV cache compression"},
        ]
        ranked = self.vr.rank_top_exemplars(cands, ["KV cache"], min_ref_papers=3, limit=3, venue_type="conference")
        self.assertEqual(len(ranked), 3)
        self.assertEqual([r["tier"] for r in ranked], ["Best Paper", "Spotlight", "Oral"])
        self.assertEqual(ranked[1]["citations"], 15)  # merged citations from duplicate

    def test_pdf_url_allowlist_and_download_validation(self):
        self.assertTrue(self.vr._is_allowed_pdf_url("https://arxiv.org/pdf/2501.00001.pdf"))
        self.assertTrue(self.vr._is_allowed_pdf_url("https://proceedings.mlr.press/v235/foo24a/foo24a.pdf"))
        self.assertTrue(self.vr._is_allowed_pdf_url("https://raw.githubusercontent.com/mlresearch/v267/main/assets/a/a.pdf"))
        self.assertFalse(self.vr._is_allowed_pdf_url("http://arxiv.org/pdf/2501.00001.pdf"))
        self.assertFalse(self.vr._is_allowed_pdf_url("https://raw.githubusercontent.com/randomuser/repo/main/x.pdf"))
        self.assertFalse(self.vr._is_allowed_pdf_url("https://127.0.0.1/evil.pdf"))
        self.assertFalse(self.vr._is_allowed_pdf_url("https://evil.example.com/paper.pdf"))

        with self.assertRaises(ValueError):
            self.vr.download_venue_ref_for(self.pdf, {"title": "Bad Host Paper", "pdf_url": "https://evil.example.com/x.pdf"})

        # Mock verified PDF download & verify atomic save + venue_refs.json registration
        fake_pdf = b"%PDF-1.5\n" + (b"0" * 2048) + b"\n%%EOF\n"
        from unittest import mock
        with mock.patch.object(self.vr, "_download_pdf_bytes", return_value=(fake_pdf, "https://arxiv.org/pdf/2501.12345.pdf")):
            out = self.vr.download_venue_ref_for(
                self.pdf,
                {
                    "title": "ShadowKV Test Spotlight",
                    "venue": "ICML 2025 Spotlight",
                    "tier": "Spotlight",
                    "year": 2025,
                    "pdf_url": "https://arxiv.org/pdf/2501.12345.pdf",
                },
            )
        self.assertTrue(out["ok"])
        saved_rel = out["downloaded"]["local_path"]
        self.assertTrue(saved_rel.startswith("ref_papers/"))
        self.assertTrue((self.root / saved_rel).is_file())
        self.assertEqual(out["venue_refs"]["stats"]["downloaded_pdf_count"], 1)

    def test_venue_refs_persistence_local_discovery_and_http_api(self):
        # Seed sibling reference folder + 12 local PDFs -> quota_met should flip True
        (self.root / "ICML参考论文").mkdir(parents=True)
        (self.root / "ICML参考论文" / "notes.md").write_text("# ICML notes\n", encoding="utf-8")
        ref_dir = self.root / "ref_papers"
        ref_dir.mkdir(parents=True)
        for i in range(12):
            (ref_dir / f"ICML2025_Spotlight_Paper_{i:02d}.pdf").write_bytes(b"%PDF-1.4\n" + b"x" * 1200)

        init_data = self.vr.get_venue_refs_for(self.pdf)
        self.assertEqual(init_data["target_venue"], "ICML 2027")
        self.assertTrue(init_data["stats"]["quota_met"])
        self.assertEqual(init_data["stats"]["total_local_pdf_count"], 12)
        self.assertEqual(init_data["stats"]["local_dossier_count"], 1)

        self.start_test_server(self.paper_dir, "main_icml2027.pdf")
        st_get, _, raw_get = self.request("GET", "/api/venue_refs?file=main_icml2027.pdf")
        self.assertEqual(st_get, 200)
        got = json.loads(raw_get.decode("utf-8"))
        self.assertEqual(got["target_venue"], "ICML 2027")

        # Unauthenticated POST rejected (403)
        st_noauth, _, _ = self.request(
            "POST",
            "/api/venue_refs",
            body=json.dumps({"file": "main_icml2027.pdf", "target_venue": "NeurIPS 2026"}).encode("utf-8"),
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(st_noauth, 403)

        # Authenticated POST saves config cleanly
        st_save, _, raw_save = self.request(
            "POST",
            "/api/venue_refs",
            body=json.dumps({
                "file": "main_icml2027.pdf",
                "target_venue": "NeurIPS 2026",
                "domain_keywords": ["KV cache", "latent reasoning"],
                "min_ref_papers": 12,
                "style_summary": "Prioritize Spotlight/Best Paper rigor.",
            }).encode("utf-8"),
            headers=self.authed_headers(),
        )
        self.assertEqual(st_save, 200)
        saved = json.loads(raw_save.decode("utf-8"))
        self.assertEqual(saved["target_venue"], "NeurIPS 2026")
        self.assertEqual(saved["domain_keywords"], ["KV cache", "latent reasoning"])

        # Frontend HTML includes target-venue & benchmark injection markers
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        for marker in (
            'id="venueRefsBtn"',
            'id="venueRefsModal"',
            'id="reviewIncludeVenueChk"',
            'id="reviewVenuePill"',
            "function buildVenueBenchmarkPromptBlock(",
            "function searchVenueRefsFromModal(",
            "function downloadSelectedSearchRefs(",
        ):
            self.assertIn(marker, html)


class TestRegionMatchingAndSynctexSync(unittest.TestCase):
    """Regression tests for mid-paragraph substring non-hijack and double-click ZH+LaTeX sync."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pv_reg_sync_"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_mid_paragraph_echo_in_abstract_does_not_hijack_later_anchor(self):
        pdf_path = self.tmp / "paper.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((72, 90), "A Sample Paper Title", fontsize=16)
        p1.insert_text((72, 160), "Abstract", fontsize=12)
        p1.insert_textbox(
            pymupdf.Rect(72, 180, 285, 500),
            "First sentence introduces our frozen model setting. "
            "Second sentence describes our method clearly. "
            "Across seven Qwen and Llama sharers and six benchmarks, we evaluate thoroughly. "
            "Final sentence concludes with low latency.",
            fontsize=9.5,
        )
        p1.insert_text((320, 160), "1. Introduction", fontsize=12)
        p1.insert_textbox(
            pymupdf.Rect(320, 185, 540, 340),
            "Separating heavy context ingestion from fast response generation is central. "
            "This paragraph motivates the problem.",
            fontsize=9.5,
        )
        p2 = doc.new_page(width=612, height=792)
        p2.insert_textbox(
            pymupdf.Rect(72, 100, 285, 320),
            "Across seven Qwen and Llama sharers and six benchmarks, our channel delivers strong gains. "
            "Second sentence of P4 reports F1.",
            fontsize=9.5,
        )
        doc.save(str(pdf_path))
        doc.close()

        items = [
            {"id": "Title", "page": 1, "anchor": "A Sample Paper Title", "zh": "标题。"},
            {"id": "Abstract", "page": 1, "anchor": "Abstract", "zh": "摘要一。摘要二。摘要三。摘要四。"},
            {"id": "1-P1", "page": 1, "anchor": "Separating heavy context ingestion", "zh": "引言一。引言二。"},
            {"id": "1-P4", "page": 2, "anchor": "Across seven Qwen and Llama sharers", "zh": "实验一。实验二。"},
        ]
        st = pdf_path.stat()
        regions, sents = paper_viewer.build_regions(pdf_path, st.st_mtime, 1.0, items)

        p1_ids = {r["id"] for r in regions if r["page"] == 1}
        p2_ids = {r["id"] for r in regions if r["page"] == 2}
        self.assertIn("Abstract", p1_ids)
        self.assertIn("1-P1", p1_ids)
        self.assertNotIn("1-P4", p1_ids, f"1-P4 must not hijack page 1 Abstract: {regions}")
        self.assertIn("1-P4", p2_ids)
        self.assertEqual(len(sents["Abstract"]["en_sents"]), 4)
        self.assertEqual(len(sents["1-P1"]["en_sents"]), 2)
        self.assertEqual(len(sents["1-P4"]["en_sents"]), 2)

    def test_merged_noindent_blocks_split_same_page_and_cross_page_continuation(self):
        """Regression test for two-column LaTeX PDFs where PyMuPDF merges adjacent \\noindent
        paragraphs (same-page and cross-page continuations) into a single text block."""
        pdf_path = self.tmp / "merged_noindent.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((54, 90), "Auditable Input Authority in Verifiable Learning", fontsize=15)
        p1.insert_text((54, 155), "Abstract", fontsize=11)
        p1.insert_textbox(
            pymupdf.Rect(54, 175, 294, 380),
            "Verifiable federated learning protocols check server arithmetic via cryptographic proofs. "
            "We analyze input-selection authority and build an enclaveless certification stack.",
            fontsize=9.5,
        )
        # Page 1 right column: ONE merged block containing 1-P3 followed immediately by the first lines of 1-P4
        p1_right_text = (
            "Unfortunately, prior work leaves this input-authority gap both unexamined and unclosed. "
            "On the attack side, rule-violating server attacks tamper with aggregated weights, which proofs reject. "
            "Two questions therefore remain open in commodity deployments.\n"
            "This work. Our core insight is that cryptographic proofs protect federated training only when who decides inputs is separated from"
        )
        p1.insert_textbox(pymupdf.Rect(318, 460, 558, 700), p1_right_text, fontsize=9.5)

        p2 = doc.new_page(width=612, height=792)
        # Page 2 left column: ONE merged block containing 1-P4 continuation + 1-P6 bullet + 1-P8 bullet
        p2_left_text = (
            "who runs aggregation. To answer both questions, we exploit this gap and build AuthGate. "
            "Our contributions are threefold:\n"
            "\u2022 Input-Authority Formalization and Native Exploits. We formalize the two-tier gap in Section 2 "
            "and craft proof-compliant attacks across both channels without forging any proof.\n"
            "\u2022 Formal Attack-Defense Limits. We prove tight bounds in Section 5 on oversampling tail picking "
            "and dropout-inflation trade-offs under bounded churn."
        )
        p2.insert_textbox(pymupdf.Rect(54, 85, 294, 480), p2_left_text, fontsize=9.5)
        p2.insert_text((54, 520), "2. System Model", fontsize=11)
        p2.insert_textbox(
            pymupdf.Rect(54, 540, 294, 650),
            "We position our threat model against deployed verifiable aggregation families.",
            fontsize=9.5,
        )
        doc.save(str(pdf_path))
        doc.close()

        # Verify PyMuPDF actually merged the adjacent paragraphs into single blocks
        verify_doc = pymupdf.open(str(pdf_path))
        try:
            p1_merged = [
                b for b in verify_doc[0].get_text("blocks")
                if "unfortunately, prior work" in b[4].lower() and "this work. our core insight" in b[4].lower()
            ]
            p2_merged = [
                b for b in verify_doc[1].get_text("blocks")
                if "who runs aggregation" in b[4].lower()
                and "input-authority formalization" in b[4].lower()
                and "formal attack-defense limits" in b[4].lower()
            ]
            self.assertEqual(len(p1_merged), 1, "Expected PyMuPDF to merge 1-P3 and 1-P4 into one block on page 1")
            self.assertEqual(len(p2_merged), 1, "Expected PyMuPDF to merge 1-P4 cont, 1-P6, and 1-P8 into one block on page 2")
        finally:
            verify_doc.close()

        items = [
            {"id": "Title", "page": 1, "anchor": "Auditable Input Authority in Verifiable Learning", "zh": "标题。"},
            {"id": "Abstract", "page": 1, "anchor": "Verifiable federated learning protocols check", "zh": "摘要一。摘要二。"},
            {"id": "1-P3", "page": 1, "anchor": "Unfortunately, prior work leaves this input-authority gap", "zh": "现有工作局限一。现有工作局限二。现有工作局限三。"},
            # Deliberately stale page=2 hint while 1-P4 starts at the bottom of page 1
            {"id": "1-P4", "page": 2, "anchor": "This work. Our core insight is that cryptographic proofs", "zh": "本文核心洞察。本文回答两个问题。本文贡献有三。"},
            {"id": "1-P6", "page": 2, "anchor": "Input-Authority Formalization and Native Exploits.", "zh": "贡献一：输入权限形式化与原生攻击。"},
            {"id": "1-P8", "page": 2, "anchor": "Formal Attack-Defense Limits.", "zh": "贡献二：形式化攻防界限。"},
            {"id": "2-P1", "page": 2, "anchor": "We position our threat model against deployed", "zh": "系统模型概述。"},
        ]
        paper_viewer._region_cache.clear()
        st = pdf_path.stat()
        regions, sents = paper_viewer.build_regions(pdf_path, st.st_mtime, 1.0, items)

        by_id: dict[str, list[dict]] = {}
        for r in regions:
            by_id.setdefault(r["id"], []).append(r)

        for expected_id in ("Title", "Abstract", "1-P3", "1-P4", "1-P6", "1-P8", "2-P1"):
            self.assertIn(expected_id, by_id, f"Missing matched region for {expected_id}: {regions}")

        # Page 1: 1-P3 and 1-P4 must be distinct, strictly ordered, non-overlapping regions
        p1_p3 = [r for r in by_id["1-P3"] if r["page"] == 1]
        p1_p4 = [r for r in by_id["1-P4"] if r["page"] == 1]
        self.assertEqual(len(p1_p3), 1)
        self.assertEqual(len(p1_p4), 1)
        self.assertLessEqual(p1_p3[0]["rect"][3], p1_p4[0]["rect"][1], f"1-P3 and 1-P4 overlap on p1: {p1_p3} vs {p1_p4}")
        self.assertFalse([r for r in by_id["1-P3"] if r["page"] == 2], "1-P3 must not spill onto page 2")

        # Page 2: 1-P4 continuation, 1-P6, and 1-P8 must be distinct, ordered, non-overlapping regions
        p2_p4 = [r for r in by_id["1-P4"] if r["page"] == 2]
        p2_p6 = [r for r in by_id["1-P6"] if r["page"] == 2]
        p2_p8 = [r for r in by_id["1-P8"] if r["page"] == 2]
        self.assertEqual(len(p2_p4), 1, f"1-P4 must carry its cross-page continuation onto page 2: {by_id['1-P4']}")
        self.assertEqual(len(p2_p6), 1)
        self.assertEqual(len(p2_p8), 1)
        self.assertLessEqual(p2_p4[0]["rect"][3], p2_p6[0]["rect"][1], f"p2 1-P4 overlaps 1-P6: {p2_p4} vs {p2_p6}")
        self.assertLessEqual(p2_p6[0]["rect"][3], p2_p8[0]["rect"][1], f"p2 1-P6 overlaps 1-P8: {p2_p6} vs {p2_p8}")

        # Sentence-level isolation: words must be partitioned per split sub-block
        p3_txt = " ".join(s["text"] for s in sents["1-P3"]["en_sents"]).lower()
        p4_txt = " ".join(s["text"] for s in sents["1-P4"]["en_sents"]).lower()
        p6_txt = " ".join(s["text"] for s in sents["1-P6"]["en_sents"]).lower()
        p8_txt = " ".join(s["text"] for s in sents["1-P8"]["en_sents"]).lower()
        self.assertNotIn("this work", p3_txt)
        self.assertIn("this work", p4_txt)
        self.assertIn("who runs aggregation", p4_txt)
        self.assertNotIn("input-authority formalization", p4_txt)
        self.assertIn("input-authority formalization", p6_txt)
        self.assertNotIn("formal attack-defense limits", p6_txt)
        self.assertIn("formal attack-defense limits", p8_txt)
        p4_sent_pages = {rr["page"] for s in sents["1-P4"]["en_sents"] for rr in s["rects"]}
        self.assertEqual(p4_sent_pages, {1, 2}, f"1-P4 sentences must span pages 1 and 2: {p4_sent_pages}")

    def test_merged_block_with_short_first_paragraph_and_hyphenated_anchor(self):
        """Merged block where para 1 is <64 chars (so para 2 falls in Tier 1) and para 2 wraps with a hyphen."""
        pdf_path = self.tmp / "short_first_hyphen.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((54, 90), "Short Merged Paragraph Study", fontsize=15)
        merged_txt = (
            "Each round runs two stages.\n"
            "\u2022 Reference and aggregation. The server derives a ref-\n"
            "erence update from root data and combines delivered vectors."
        )
        p1.insert_textbox(pymupdf.Rect(54, 160, 294, 340), merged_txt, fontsize=9.5)
        doc.save(str(pdf_path))
        doc.close()

        items = [
            {"id": "Title", "page": 1, "anchor": "Short Merged Paragraph Study", "zh": "标题。"},
            {"id": "2.1-P1", "page": 1, "anchor": "Each round runs two stages.", "zh": "每轮包含两阶段。"},
            {"id": "2.1-P2", "page": 1, "anchor": "Reference and aggregation. The server derives a reference update", "zh": "参考与聚合阶段。"},
        ]
        paper_viewer._region_cache.clear()
        st = pdf_path.stat()
        regions, sents = paper_viewer.build_regions(pdf_path, st.st_mtime, 1.0, items)

        p1_reg = [r for r in regions if r["id"] == "2.1-P1"]
        p2_reg = [r for r in regions if r["id"] == "2.1-P2"]
        self.assertEqual(len(p1_reg), 1)
        self.assertEqual(len(p2_reg), 1)
        self.assertLessEqual(p1_reg[0]["rect"][3], p2_reg[0]["rect"][1])
        self.assertNotIn("reference and aggregation", " ".join(s["text"] for s in sents["2.1-P1"]["en_sents"]).lower())
        self.assertIn("reference update", " ".join(s["text"] for s in sents["2.1-P2"]["en_sents"]).lower())

    def test_merged_block_preserves_heading_float_references_and_resists_echo(self):
        """Splitting must keep merged headings attached, ignore mid-paragraph echoes, and preserve floats/References."""
        pdf_path = self.tmp / "heading_echo_float.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((54, 90), "Preserving Headings and Floats Under Block Splits", fontsize=15)
        p1.insert_textbox(
            pymupdf.Rect(54, 150, 294, 340),
            "Abstract\n"
            "We study verification limits in distributed optimization. "
            "Specifically, post-hoc roster monitors cannot detect pure reference steering in practice.",
            fontsize=9.5,
        )
        p1.insert_textbox(
            pymupdf.Rect(318, 120, 558, 220),
            "Figure 1: Architecture overview of the proposed verification gate.",
            fontsize=9.0,
        )
        p1.insert_textbox(
            pymupdf.Rect(318, 260, 558, 520),
            "2. Related Work\n"
            "We position our defense against concrete verifiable learning systems across three axes.\n"
            "\u2022 Post-hoc roster monitors. Statistical monitors inspect only signed committee logs and miss reference edits.",
            fontsize=9.5,
        )
        p1.insert_text((318, 560), "References", fontsize=11)
        p1.insert_textbox(
            pymupdf.Rect(318, 580, 558, 660),
            "[1] A. Author. Verifiable federated learning systems. In CCS, 2025.",
            fontsize=8.5,
        )
        doc.save(str(pdf_path))
        doc.close()

        items = [
            {"id": "Title", "page": 1, "anchor": "Preserving Headings and Floats Under Block Splits", "zh": "标题。"},
            {"id": "Abstract", "page": 1, "anchor": "We study verification limits in distributed optimization.", "zh": "摘要一。摘要二。"},
            {"id": "Fig1", "page": 1, "anchor": "Figure 1:", "zh": "图一：架构总览。"},
            {"id": "2-P1", "page": 1, "anchor": "We position our defense against concrete verifiable", "zh": "相关工作总览。"},
            {"id": "2-P2", "page": 1, "anchor": "Post-hoc roster monitors.", "zh": "事后名册监控的局限。"},
        ]
        paper_viewer._region_cache.clear()
        st = pdf_path.stat()
        regions, sents = paper_viewer.build_regions(pdf_path, st.st_mtime, 1.0, items)

        by_id = {r["id"]: r for r in regions}
        for expected_id in ("Title", "Abstract", "Fig1", "2-P1", "2-P2"):
            self.assertIn(expected_id, by_id, f"Missing {expected_id}: {regions}")

        # 2-P2 must match in right column (x0 > 0.45), NOT hijack the echo inside Abstract (left column)
        self.assertGreater(by_id["2-P2"]["rect"][0], 0.45, f"2-P2 hijacked left-column Abstract echo: {by_id['2-P2']}")
        self.assertLess(by_id["Abstract"]["rect"][2], 0.52)
        self.assertLessEqual(by_id["2-P1"]["rect"][3], by_id["2-P2"]["rect"][1])
        # References must not be absorbed into 2-P2
        self.assertNotIn("verifiable federated learning systems", " ".join(s["text"] for s in sents["2-P2"]["en_sents"]).lower())

    def test_find_anchor_line_in_block_hyphenation_and_local_offsets(self):
        lines = [
            "First paragraph ends cleanly.",
            "\u2022 Reference and aggregation. The server derives a ref-",
            "erence update from root data.",
            "",
            "Formal attack-defense limits. We prove tight bounds.",
        ]
        self.assertEqual(
            paper_viewer._find_anchor_line_in_block(lines, "reference and aggregation. the server derives a reference update"),
            (1, 2),
        )
        self.assertEqual(
            paper_viewer._find_anchor_line_in_block(lines, "formal attack-defense limits."),
            (4, 0),
        )
        self.assertIsNone(
            paper_viewer._find_anchor_line_in_block(lines, "first paragraph", min_li=1),
        )
        # Soft-hyphen (\u00ad) cross-line normalization & negative min_li clamping
        soft_lines = ["Intro sentence ends.", "A soft\u00ad", "hyphenated anchor starts here."]
        self.assertEqual(
            paper_viewer._find_anchor_line_in_block(soft_lines, "a softhyphenated anchor", min_li=-5),
            (1, 0),
        )
        # O(log L) speed on a 250-line block (must finish well under 0.25s for 20 calls)
        big_lines = [f"Line {idx} discusses regular optimization dynamics in detail." for idx in range(250)]
        big_lines[210] = "Target milestone anchor appears cleanly near the bottom."
        t0 = time.monotonic()
        for _ in range(20):
            hit = paper_viewer._find_anchor_line_in_block(big_lines, "target milestone anchor appears cleanly")
            self.assertEqual(hit, (210, 0))
        self.assertLess(time.monotonic() - t0, 0.25)

    def test_v1010_hardened_block_split_headings_echoes_pad_y_and_waiver(self):
        """Hardening regressions on top of PR #9:
        1) Full-width line-wrap echoes inside Abstract / 1-P1 must NOT chop page-1 paragraphs.
        2) IEEE Roman, unnumbered body-size, Theorem, Appendix headings & sentence-2 anchors stay attached.
        3) Pass 2 clean splits beat unverified mid-sentence Tier-2 echoes; Pass 1 short merged blocks
           do not hijack distant Tier-1 echoes.
        4) Single-column short-line & tight-leaded pad_y overlap clamping.
        5) Actual Pass-2 `not in_window` waiver on reflowed page-1 paragraph."""
        # --- Case 1: Full-width line-wrap echo inside Abstract / 1-P1 vs real page-2 merged item ---
        pdf1 = self.tmp / "fullwidth_wrap_echo.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((54, 90), "Full-Width Wrap Echo Resistance", fontsize=15)
        p1.insert_textbox(
            pymupdf.Rect(54, 150, 294, 340),
            "Abstract\n"
            "We analyze communication protocols in federated learning [12]. "
            "Empirical evaluation across six datasets reveals severe vulnerability gaps in prior work.",
            fontsize=9.5,
        )
        # Craft 1-P1 so line 1 fills near column width and ends in "[12].", wrapping directly onto the echo
        p1.insert_textbox(
            pymupdf.Rect(54, 360, 294, 560),
            "1. Introduction\n"
            "Recent cryptographic verification frameworks enforce arithmetic integrity across distributed workers [12]. "
            "Empirical evaluation across six datasets reveals severe vulnerability gaps in practice.",
            fontsize=9.5,
        )
        p2 = doc.new_page(width=612, height=792)
        p2.insert_textbox(
            pymupdf.Rect(54, 90, 294, 340),
            "Earlier baseline methods inspect only signed transcripts.\n"
            "Empirical evaluation across six datasets reveals severe vulnerability gaps in commodity deployments.",
            fontsize=9.5,
        )
        doc.save(str(pdf1))
        doc.close()

        items1 = [
            {"id": "Title", "page": 1, "anchor": "Full-Width Wrap Echo Resistance", "zh": "标题。"},
            {"id": "Abstract", "page": 1, "anchor": "We analyze communication protocols in federated learning", "zh": "摘要。"},
            {"id": "1-P1", "page": 1, "anchor": "Recent cryptographic verification frameworks enforce", "zh": "引言一。"},
            {"id": "1-P2", "page": 2, "anchor": "Empirical evaluation across six datasets reveals severe", "zh": "引言二。"},
        ]
        paper_viewer._region_cache.clear()
        regions1, sents1 = paper_viewer.build_regions(pdf1, pdf1.stat().st_mtime, 1.0, items1)
        by_id1: dict[str, list[dict]] = {}
        for r in regions1:
            by_id1.setdefault(r["id"], []).append(r)
        self.assertEqual([r["page"] for r in by_id1["1-P2"]], [2], f"1-P2 must land on page 2, not chop p1: {by_id1}")
        p1_abs_txt = " ".join(s["text"] for s in sents1["Abstract"]["en_sents"]).lower()
        p1_intro_txt = " ".join(s["text"] for s in sents1["1-P1"]["en_sents"]).lower()
        self.assertIn("empirical evaluation", p1_abs_txt, "Abstract must stay intact")
        self.assertIn("empirical evaluation", p1_intro_txt, "1-P1 must stay intact")

        # --- Case 2: IEEE Roman, unnumbered body-size, Theorem, Appendix headings & sentence-2 anchor ---
        pdf2 = self.tmp / "headings_preserved.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((54, 80), "Preserving Diverse Academic Headings", fontsize=15)
        p1.insert_textbox(
            pymupdf.Rect(54, 120, 294, 210),
            "Opening section introduces the overall study cleanly.",
            fontsize=9.5,
        )
        p1.insert_textbox(
            pymupdf.Rect(54, 225, 294, 330),
            "II. RELATED WORK\nPrior surveys categorize communication bottlenecks along three dimensions.",
            fontsize=9.5,
        )
        p1.insert_textbox(
            pymupdf.Rect(54, 345, 294, 450),
            "Experimental Setup\nAll benchmarks execute on frozen checkpoints with fixed seeds.",
            fontsize=9.5,
        )
        p1.insert_textbox(
            pymupdf.Rect(54, 465, 294, 575),
            "Theorem 1 (Minimax Bound).\nEvery estimator incurs excess risk bounded below by the divergence.",
            fontsize=9.5,
        )
        p1.insert_textbox(
            pymupdf.Rect(318, 120, 558, 230),
            "Appendix A: Additional Proofs\nWe defer auxiliary concentration inequalities to this appendix.",
            fontsize=9.5,
        )
        # Single paragraph whose anchor starts at sentence 2 (within 64 chars)
        p1.insert_textbox(
            pymupdf.Rect(318, 250, 558, 370),
            "We pause to note a caveat.\nOur convergence bound requires bounded variance across rounds.",
            fontsize=9.5,
        )
        doc.save(str(pdf2))
        doc.close()

        items2 = [
            {"id": "Title", "page": 1, "anchor": "Preserving Diverse Academic Headings", "zh": "标题。"},
            {"id": "1-P1", "page": 1, "anchor": "Opening section introduces the overall study", "zh": "第一节。"},
            {"id": "2-P1", "page": 1, "anchor": "Prior surveys categorize communication bottlenecks", "zh": "相关工作。"},
            {"id": "3-P1", "page": 1, "anchor": "All benchmarks execute on frozen checkpoints", "zh": "实验设置。"},
            {"id": "Thm1", "page": 1, "anchor": "Every estimator incurs excess risk bounded below", "zh": "定理一。"},
            {"id": "AppA", "page": 1, "anchor": "We defer auxiliary concentration inequalities", "zh": "附录A。"},
            {"id": "Caveat", "page": 1, "anchor": "Our convergence bound requires bounded variance", "zh": "注意事项。"},
        ]
        paper_viewer._region_cache.clear()
        _, sents2 = paper_viewer.build_regions(pdf2, pdf2.stat().st_mtime, 1.0, items2)
        self.assertNotIn("related work", " ".join(s["text"] for s in sents2["1-P1"]["en_sents"]).lower())
        self.assertIn("related work", " ".join(s["text"] for s in sents2["2-P1"]["en_sents"]).lower())
        self.assertNotIn("experimental setup", " ".join(s["text"] for s in sents2["2-P1"]["en_sents"]).lower())
        self.assertIn("experimental setup", " ".join(s["text"] for s in sents2["3-P1"]["en_sents"]).lower())
        self.assertNotIn("theorem 1", " ".join(s["text"] for s in sents2["3-P1"]["en_sents"]).lower())
        self.assertIn("theorem 1", " ".join(s["text"] for s in sents2["Thm1"]["en_sents"]).lower())
        self.assertNotIn("appendix a", " ".join(s["text"] for s in sents2["Thm1"]["en_sents"]).lower())
        self.assertIn("appendix a", " ".join(s["text"] for s in sents2["AppA"]["en_sents"]).lower())
        self.assertNotIn("we pause to note", " ".join(s["text"] for s in sents2["AppA"]["en_sents"]).lower())
        self.assertIn("we pause to note", " ".join(s["text"] for s in sents2["Caveat"]["en_sents"]).lower())

        # --- Case 3: Pass 2 clean split beats mid-sentence Tier-2 echo & Pass 1 short merged block ---
        pdf3 = self.tmp / "pass1_pass2_ranking.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((54, 80), "Ranking Clean Splits Against Distant Echoes", fontsize=15)
        # Merged short 2.1-P1 (<64 chars) + 2.1-P2 (bullet)
        p1.insert_textbox(
            pymupdf.Rect(54, 130, 294, 240),
            "Each round runs two stages.\n"
            "\u2022 Reference selection. The server samples an anchor set cleanly.",
            fontsize=9.5,
        )
        # Unclaimed continuation block with a mid-sentence Tier-2 echo (>64 chars in) of 2.2-P2
        p1.insert_textbox(
            pymupdf.Rect(54, 260, 294, 410),
            "continued analysis of round stability over heterogeneous clients and noisy channels across all epochs; "
            "note that adaptive clipping budgets matter only under heavy tail noise.",
            fontsize=9.5,
        )
        # Next block has >64-char first paragraph (so 2.2-P2 enters Pass 2 t2) followed by clean bullet split
        p1.insert_textbox(
            pymupdf.Rect(54, 430, 294, 580),
            "We summarize the key design knobs for verifiable federated aggregation across all deployment regimes below:\n"
            "- Adaptive clipping budgets. Thresholds scale dynamically per round.",
            fontsize=9.5,
        )
        # Distant Section 5 block with Tier-1 echo of 2.1-P2
        p1.insert_textbox(
            pymupdf.Rect(318, 130, 558, 260),
            "5. Discussion\nReference selection interacts strongly with privacy accounting in Section 5.",
            fontsize=9.5,
        )
        doc.save(str(pdf3))
        doc.close()

        items3 = [
            {"id": "Title", "page": 1, "anchor": "Ranking Clean Splits Against Distant Echoes", "zh": "标题。"},
            {"id": "2.1-P1", "page": 1, "anchor": "Each round runs two stages.", "zh": "第一段。"},
            {"id": "2.1-P2", "page": 1, "anchor": "Reference selection.", "zh": "第二段。"},
            {"id": "2.2-P1", "page": 1, "anchor": "We summarize the key design knobs for verifiable", "zh": "第三段。"},
            {"id": "2.2-P2", "page": 1, "anchor": "Adaptive clipping budgets", "zh": "第四段。"},
            {"id": "5-P1", "page": 1, "anchor": "Reference selection interacts strongly with privacy", "zh": "讨论。"},
        ]
        paper_viewer._region_cache.clear()
        regions3, _ = paper_viewer.build_regions(pdf3, pdf3.stat().st_mtime, 1.0, items3)
        by_id3 = {r["id"]: r for r in regions3}
        # 2.1-P2 must stay in left column (x0 < 0.45), NOT hijack right-column Section 5
        self.assertLess(by_id3["2.1-P2"]["rect"][0], 0.45, f"2.1-P2 hijacked Section 5: {by_id3}")
        self.assertGreater(by_id3["5-P1"]["rect"][0], 0.45, f"5-P1 missing from Section 5: {by_id3}")
        # 2.2-P2 must pick clean bullet split below 2.2-P1, NOT the earlier mid-sentence Tier-2 echo
        self.assertGreaterEqual(by_id3["2.2-P2"]["rect"][1], by_id3["2.2-P1"]["rect"][3] - 0.001)

        # --- Case 4: Single-column short-line pad_y overlap clamping ---
        pdf4 = self.tmp / "single_col_clamp.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((72, 80), "Single Column Clamping Check", fontsize=15)
        p1.insert_textbox(
            pymupdf.Rect(72, 140, 540, 220),
            "This full-width single-column paragraph spans all the way across the page from left margin to right margin cleanly.\n"
            "Short follow-up line.",
            fontsize=10.0,
        )
        doc.save(str(pdf4))
        doc.close()

        items4 = [
            {"id": "Title", "page": 1, "anchor": "Single Column Clamping Check", "zh": "标题。"},
            {"id": "1-P1", "page": 1, "anchor": "This full-width single-column paragraph spans", "zh": "第一段。"},
            {"id": "1-P2", "page": 1, "anchor": "Short follow-up line.", "zh": "第二段。"},
        ]
        paper_viewer._region_cache.clear()
        regions4, _ = paper_viewer.build_regions(pdf4, pdf4.stat().st_mtime, 1.0, items4)
        by_id4 = {r["id"]: r for r in regions4}
        self.assertIn("1-P1", by_id4)
        self.assertIn("1-P2", by_id4)
        self.assertLessEqual(by_id4["1-P1"]["rect"][3], by_id4["1-P2"]["rect"][1], f"Single-col overlap: {by_id4}")
        self.assertLess(by_id4["1-P1"]["rect"][1], by_id4["1-P1"]["rect"][3])
        self.assertLess(by_id4["1-P2"]["rect"][1], by_id4["1-P2"]["rect"][3])

        # --- Case 5: Actual Pass-2 `not in_window` waiver on reflowed page-1 paragraph ---
        pdf5 = self.tmp / "reflow_waiver.pdf"
        doc = pymupdf.open()
        p1 = doc.new_page(width=612, height=792)
        p1.insert_text((54, 80), "Reflowed Page-One Waiver Verification", fontsize=15)
        p1.insert_textbox(
            pymupdf.Rect(54, 140, 294, 240),
            "Early note placed before the merged block.",
            fontsize=9.5,
        )
        p1.insert_textbox(
            pymupdf.Rect(54, 260, 294, 440),
            "First body paragraph on page one discusses verification protocol assumptions in full detail cleanly.\n"
            "- Reflowed item moved onto page one cleanly.",
            fontsize=9.5,
        )
        p2 = doc.new_page(width=612, height=792)
        p2.insert_textbox(
            pymupdf.Rect(54, 90, 294, 200),
            "Closing remarks on page two summarize future directions.",
            fontsize=9.5,
        )
        doc.save(str(pdf5))
        doc.close()

        # Deliberately place 1-P3 on block 1 (before 1-P1 on block 2) and make 1-P1 >64 chars
        # so 1-P2 enters Pass 2 with hi_k < lo_k -> genuinely executes `if not in_window:`!
        items5 = [
            {"id": "Title", "page": 1, "anchor": "Reflowed Page-One Waiver Verification", "zh": "标题。"},
            {"id": "1-P1", "page": 1, "anchor": "First body paragraph on page one discusses verification", "zh": "首段。"},
            {"id": "1-P2", "page": 2, "anchor": "Reflowed item moved onto page one", "zh": "回流段。"},
            {"id": "1-P3", "page": 1, "anchor": "Early note placed before the merged block.", "zh": "前置段。"},
            {"id": "2-P1", "page": 2, "anchor": "Closing remarks on page two summarize", "zh": "结语。"},
        ]
        paper_viewer._region_cache.clear()
        regions5, _ = paper_viewer.build_regions(pdf5, pdf5.stat().st_mtime, 1.0, items5)
        p2_regs5 = [r for r in regions5 if r["id"] == "1-P2"]
        self.assertEqual([r["page"] for r in p2_regs5], [1], f"Reflowed page-1 item must survive `not in_window` waiver on p1: {regions5}")

    def test_viewer_html_double_click_syncs_zh_and_passes_node_check(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app")
        self.assertIn("function syncPdfHitToZh(", html)
        self.assertIn("const { sentHit, zhId } = syncPdfHitToZh(pageNum, nx, ny);", html)
        self.assertIn("syncPdfHitToZh(res.page, cx, cy, activeTexItemId);", html)
        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
            for idx, js_src in enumerate(scripts):
                jf = self.tmp / f"chk_{idx}.js"
                jf.write_text(js_src, encoding="utf-8")
                chk = subprocess.run([node_bin, "--check", str(jf)], capture_output=True, text=True, timeout=10)
                self.assertEqual(chk.returncode, 0, f"Script {idx} JS syntax error:\n{chk.stderr}")

    def test_v102_opaque_popovers_and_host_lan_auto_attach(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        # 1. Popovers and buttons must NOT depend on translucent host --color-background-tertiary
        self.assertIn("--cm-popover-bg: #252830;", html)
        self.assertIn("background: var(--cm-popover-bg, #252830);", html)
        self.assertNotIn("--card: var(--color-background-tertiary", html)
        self.assertNotIn("--btn-bg: var(--color-background-tertiary", html)
        self.assertIn('id="collabLanAttachBtn"', html)

        # 2. Zero .innerHTML after Phase 3 marker
        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        # 3. Node harness: refreshLanRoomStatus and syncCollabForCurrentPaper must auto-attach host
        #    in pure MCP App mode when a local LAN room is already running for the current PDF.
        node_bin = shutil.which("node")
        if node_bin:
            def extract_fn(header: str) -> str:
                start = html.index(header)
                brace = html.index(") {", start) + 2
                depth = 0
                for idx in range(brace, len(html)):
                    ch = html[idx]
                    if ch == "{":
                        depth += 1
                    elif ch == "}":
                        depth -= 1
                        if depth == 0:
                            return html[start:idx + 1]
                raise AssertionError(f"Unbalanced braces for {header}")

            fn_norm = extract_fn("function normCollabPdfKey(")
            fn_refresh = extract_fn("async function refreshLanRoomStatus(")
            fn_sync = extract_fn("async function syncCollabForCurrentPaper(")
            harness = f"""
const window = {{}};
const IS_MCP_APP = true;
let currentPdfPath = 'G:\\\\proj\\\\paper\\\\main.pdf';
const lanRoomState = {{ running: false, pdfPath: '', links_by_ip: null, roomId: '', lastStatusPayload: null }};
const collabState = {{ connected: false, connecting: false, remoteRpcUrl: '', manualDisconnect: false, inviteLinks: {{}}, sessionHeartbeatTimer: null }};
let attachCalls = 0;
let applyCalls = 0;
function applyLanStatusPayload(r) {{ applyCalls += 1; lanRoomState.running = Boolean(r && r.running); }}
function attachHostToLanRoom(r) {{ attachCalls += 1; collabState.connected = true; lanRoomState.pdfPath = r.pdf_path; }}
function disconnectCollabRoom() {{ collabState.connected = false; }}
function collabUpdateUi() {{}}
function renderLanRoomPanel() {{}}
async function callLanRoomApi() {{
  return {{
    ok: true, running: true, current_pdf_shared: true, port: 8790,
    pdf_path: currentPdfPath, local_ws_url: 'ws://127.0.0.1:8790/r/main/ws',
    local_api_base: 'http://127.0.0.1:8790/r/main/api', owner_token: 'own_123',
  }};
}}
{fn_norm}
{fn_refresh}
{fn_sync}
(async () => {{
  await refreshLanRoomStatus();
  if (attachCalls !== 1 || !collabState.connected) {{
    throw new Error('Expected refreshLanRoomStatus to auto-attach host when room is running');
  }}
  // Manual disconnect must be respected by automatic refresh/sync
  collabState.connected = false;
  collabState.manualDisconnect = true;
  await refreshLanRoomStatus();
  if (attachCalls !== 1) {{
    throw new Error('Must NOT auto-attach after explicit manualDisconnect');
  }}
  // Pure MCP App mode (no window.sidecar) must auto-attach in syncCollabForCurrentPaper when not manually disconnected
  collabState.manualDisconnect = false;
  lanRoomState.pdfPath = '';
  await syncCollabForCurrentPaper();
  if (attachCalls !== 2 || !collabState.connected) {{
    throw new Error('Expected syncCollabForCurrentPaper to attach host in pure MCP App mode');
  }}
  console.log('V102_COLLAB_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"v1.0.2 collab harness failed:\n{res.stderr}\n{res.stdout}")
            self.assertIn("V102_COLLAB_OK", res.stdout)

    def test_v103_bugfixes_collab_draft_light_theme_diff_comments_and_proxy_security(self):
        import paper_collab

        # 1. Frontend regressions: no undefined collabSaveDraftNow, light-theme card overrides, chunked SVG preview helper
        html = paper_viewer.render_viewer_html(mode="mcp-app")
        self.assertNotIn("collabSaveDraftNow", html)
        self.assertIn('[data-theme="light"] .zh-card.is-current-page', html)
        self.assertIn('[data-theme="light"] .zh-card.is-locked', html)
        self.assertIn('[data-theme="light"] .search-drawer', html)
        self.assertIn("function loadCollabPreviewPageImage(", html)
        # saveAndCompileTex checks draft mode BEFORE collabState.connected
        idx_sc = html.index("async function saveAndCompileTex()")
        sc_snip = html[idx_sc:idx_sc + 900]
        self.assertLess(sc_snip.index("collabIsDraftMode"), sc_snip.index("collabIsolatedCompile"))

        # 2. Diff PDF block splitter must ignore commented `% \begin{table}`
        old_tex = "\\begin{document}\n% \\begin{table}\nOld prose paragraph.\n\\end{document}\n"
        new_tex = "\\begin{document}\n% \\begin{table}\nNew prose paragraph.\n\\end{document}\n"
        diff_tex, stats = paper_collab.build_python_latex_diff(old_tex, new_tex)
        self.assertGreater(stats["added_words"], 0, "Commented % \\begin{table} must not swallow subsequent diffs")
        self.assertIn("\\CMadd{New}", diff_tex)
        self.assertIn("\\CMdel{Old}", diff_tex)

        # 3. _is_lan_or_loopback_host rejects lookalike domains like 127.evil.com and 10.attacker.org
        self.assertTrue(paper_collab._is_lan_or_loopback_host("localhost"))
        self.assertTrue(paper_collab._is_lan_or_loopback_host("127.0.0.1"))
        self.assertTrue(paper_collab._is_lan_or_loopback_host("192.168.1.42"))
        self.assertTrue(paper_collab._is_lan_or_loopback_host("100.64.12.34"))
        self.assertFalse(paper_collab._is_lan_or_loopback_host("127.evil.com"))
        self.assertFalse(paper_collab._is_lan_or_loopback_host("10.attacker.org"))
        self.assertFalse(paper_collab._is_lan_or_loopback_host("192.168.evil.example"))
        self.assertFalse(paper_collab._is_lan_or_loopback_host("169.254.169.254"))

        # 4. collab_http_proxy blocks path traversal in roomId segment
        for bad_url in (
            "http://127.0.0.1:8790/r/../api/room",
            "http://127.0.0.1:8790/r/%2e%2e/api/room",
            "http://127.0.0.1:8790/r/./api/room",
        ):
            with self.assertRaises(ValueError):
                paper_collab.collab_http_proxy(bad_url, method="GET", timeout=2.0)

    def test_v104_collab_and_display_alignment_fixes(self):
        import paper_collab

        # 1. LanRoomManager prunes stale/zombie rooms from persisted collab_rooms.json
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            data_dir = root / "collab_data"
            data_dir.mkdir(parents=True, exist_ok=True)
            pdf_active = root / "active.pdf"
            pdf_stale = root / "stale.pdf"
            make_test_pdf(pdf_active)
            make_test_pdf(pdf_stale)
            store = data_dir / "collab_rooms.json"
            store.write_text(
                json.dumps(
                    {
                        "version": 1,
                        "rooms": [
                            {"roomId": "active", "pdfPath": str(pdf_active), "tokens": {"owner": "own_keep"}},
                            {"roomId": "stale", "pdfPath": str(pdf_stale), "tokens": {"owner": "own_drop"}},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            mgr = paper_collab.LanRoomManager()
            with mgr._lock:
                mgr._prune_persisted_rooms_store_locked(data_dir, keep_pdf=pdf_active)
            after_keep = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual([r["roomId"] for r in after_keep["rooms"]], ["active"])
            self.assertEqual(after_keep["rooms"][0]["tokens"]["owner"], "own_keep")
            with mgr._lock:
                mgr._prune_persisted_rooms_store_locked(data_dir, remove_pdf=pdf_active)
            after_rm = json.loads(store.read_text(encoding="utf-8"))
            self.assertEqual(after_rm["rooms"], [])

        # 2. PDF backend fixes: rounded page dims (L2), diagonal text exclusion (H7), numeric table body_fs immunity (H8)
        with tempfile.TemporaryDirectory() as td:
            pdf = Path(td) / "diag_table.pdf"
            doc = pymupdf.open()
            p1 = doc.new_page(width=612.12345, height=792.98765)
            p1.insert_text((60, 100), "Table 1: Benchmark Results across Models", fontsize=10)
            # Include numeric-first-column rows (e.g., hyperparameter / year / index) so looks_heading never truncates tables
            table_rows = [
                "0.5  84.2  91.5  77.8  88.1  92.4  69.0  81.3",
                "1  85.1  92.0  78.4  89.0  93.1  70.2  82.0",
                "2024  GPT-4  89.2  93.4  80.1  90.5  94.2  72.1",
                "Model-3  84.2  91.5  77.8  88.1  92.4  69.0  81.3",
                "Model-4  84.8  91.9  78.2  88.7  92.9  69.8  81.9",
                "Model-5  85.4  92.3  78.9  89.3  93.5  70.5  82.6",
            ]
            for row_i, row_txt in enumerate(table_rows):
                p1.insert_text((60, 125 + row_i * 18), row_txt, fontsize=9)
            p1.insert_text((60, 300), "1. Introduction", fontsize=12)
            p1.insert_text(
                (60, 325),
                "Normal prose paragraph discussing our empirical findings across multiple benchmarks in detail.",
                fontsize=10,
            )
            # Insert 45-degree rotated watermark/axis label
            p1.insert_text((260, 480), "DIAGONAL_AXIS_LABEL", fontsize=11, morph=(pymupdf.Point(260, 480), pymupdf.Matrix(45)))
            doc.save(pdf)
            doc.close()

            meta = paper_viewer.get_meta_for(pdf)
            self.assertEqual(meta["pages"][0]["w"], 612.12)
            self.assertEqual(meta["pages"][0]["h"], 792.99)

            tlayer = paper_viewer.get_text_layer_for(pdf, 0)
            joined_tlayer = " ".join(str(sp[4]) for sp in tlayer["runs"])
            self.assertIn("Normal prose paragraph", joined_tlayer)
            self.assertNotIn("DIAGONAL_AXIS_LABEL", joined_tlayer)

            items = [
                {"id": "Tab1", "anchor": "Table 1: Benchmark Results", "zh": "表1基准测试结果。"},
                {"id": "1-P1", "anchor": "Normal prose paragraph discussing", "zh": "正文引言段落。"},
            ]
            paper_viewer._region_cache.clear()
            regs, _smap = paper_viewer.build_regions(pdf, pdf.stat().st_mtime, 1.0, items)
            tab_regs = [r for r in regs if r["id"] == "Tab1"]
            self.assertTrue(tab_regs, "Expected Table 1 region to be detected")
            # Table float box must extend down to cover the numeric rows rather than truncating on row 0,
            # AND must break BEFORE section heading '1. Introduction' at y=300 (Finding #11)
            tab_y1_pt = tab_regs[0]["rect"][3] * 792.99
            tab_h_pt = (tab_regs[0]["rect"][3] - tab_regs[0]["rect"][1]) * 792.99
            self.assertGreater(tab_h_pt, 70.0, f"Table 1 float truncated prematurely: {tab_h_pt:.1f}pt")
            self.assertLess(tab_y1_pt, 290.0, f"Table 1 float swallowed section heading below it: y1={tab_y1_pt:.1f}pt")

        # 3. Sidecar CSS shield enforces !important against Antigravity preload inline styles (C6)
        sidecar_srv = (ROOT_DIR / "sidecars" / "paper_viewer" / "server.mjs").read_text(encoding="utf-8")
        self.assertIn("background: var(--bg) !important;", sidecar_srv)
        self.assertIn("color: var(--text) !important;", sidecar_srv)
        self.assertIn("font-family: var(--font-sans, -apple-system", sidecar_srv)

        # 4. Rendered HTML/CSS/JS invariants for v1.0.4 alignment + collab fixes
        for mode in ("mcp-app", "http"):
            html = paper_viewer.render_viewer_html(mode=mode)
            # Mirror overflow hidden, no bold/italic highlight jitter, overlay above text layer
            self.assertIn(".tex-mirror {", html)
            m_mirror_start = html.index(".tex-mirror {")
            m_mirror = html[m_mirror_start:html.index("}", m_mirror_start) + 1]
            self.assertIn("overflow: hidden;", m_mirror)
            self.assertNotIn("overflow-y: scroll;", m_mirror)
            self.assertIn("left: 56px;", m_mirror)
            # Regex checks on real .hl-sec/.hl-env/.hl-comment blocks (no bold/italic jitter)
            for cls_name in (".hl-sec", ".hl-env"):
                m_hl = re.search(re.escape(cls_name) + r"\s*\{([^}]*)\}", html)
                self.assertIsNotNone(m_hl, f"Missing CSS rule for {cls_name}")
                self.assertNotIn("font-weight", m_hl.group(1), f"{cls_name} must not set font-weight")
            m_cmt = re.search(r"\.hl-comment\s*\{([^}]*)\}", html)
            self.assertIsNotNone(m_cmt, "Missing CSS rule for .hl-comment")
            self.assertNotIn("font-style", m_cmt.group(1), ".hl-comment must not set font-style")
            # Overlay (z-index: 5) sits above text layer (z-index: 4)
            m_tl = html[html.index(".page-text-layer {"):html.index(".page-text-layer {") + 250]
            m_ov = html[html.index(".page-overlay {"):html.index(".page-overlay {") + 250]
            self.assertIn("z-index: 4;", m_tl)
            self.assertIn("z-index: 5;", m_ov)
            # 16px scaled text layer defeating zh-CN 12px minimum font clamping
            self.assertIn("const baseFs = 16;", html)
            self.assertIn("scale(calc(var(--page-scale) *", html)
            # Gate 1 regression guards: no otAlreadySynced->force overwrite, MCP preview guard,
            # jumpToPage ignoreSuppress sync, relay outbox connectEpoch, wrapped popup padding fix, readOnly guards
            self.assertNotIn("otAlreadySynced", html)
            self.assertIn("if (!IS_MCP_APP || !MCP_BRIDGE || !currentMeta || (diffPdfState && diffPdfState.active)) return;", html)
            self.assertIn("highlightZhCards(true, true);", html)
            self.assertIn("marker.offsetTop - mRow.offsetTop", html)
            self.assertIn("if (manual && wasDraft && reloadIfDraft && !wasRemote && currentTex && currentTex.available)", html)
            self.assertIn("if (texReplaceOneBtn) texReplaceOneBtn.disabled = !canEditNow;", html)
            self.assertIn("if (texAssetInsertBtn) texAssetInsertBtn.disabled = !canEditNow;", html)
            self.assertIn("sc.svg_gz_chunk || sc.chunk_b64", html)
            self.assertIn("function broadcastCollabEvent(", html)
            self.assertIn("function resetAuthorEditsForPaperSwitch(", html)
            self.assertIn("ResizeObserver", html)
            self.assertNotIn("texTreeNewBtn", html)
            self.assertNotIn("texTreeUploadBtn", html)
            self.assertNotIn("commentAddBtn", html)
            self.assertNotIn("texEditorBox ?", html)

            # ZERO .innerHTML after Phase 3 marker
            p3_idx = html.index("Phase 3: Multi-User Live OT")
            self.assertNotIn(".innerHTML", html[p3_idx:])

            # node --check passes every rendered <script> block
            node_bin = shutil.which("node")
            if node_bin:
                scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
                self.assertGreaterEqual(len(scripts), 1)
                with tempfile.TemporaryDirectory() as td:
                    for idx, js_src in enumerate(scripts):
                        js_file = Path(td) / f"v104_{mode}_{idx}.js"
                        js_file.write_text(js_src, encoding="utf-8")
                        chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                        self.assertEqual(chk.returncode, 0, f"v1.0.4 JS syntax error ({mode} #{idx}):\n{chk.stderr}")

    def test_v105_owner_hostkey_dedup_and_compile_scroll_lock(self):
        html = paper_viewer.render_viewer_html(mode="mcp-app")
        # 1. Scroll anchor lock helpers, preserveScroll=false reset & rAF lockSeq cancellation
        self.assertIn("function captureViewerScrollAnchor()", html)
        self.assertIn("function restoreViewerScrollAnchor(anchor)", html)
        self.assertIn("viewerInner.replaceChildren(frag)", html)
        self.assertIn("let viewerScrollLockSeq = 0;", html)
        self.assertIn("lockSeq === viewerScrollLockSeq", html)
        self.assertIn("window.addEventListener('pagehide', collabNotifyUnloadDisconnect);", html)
        # Ensure single pagehide listener (no duplicate anonymous pagehide handler)
        self.assertEqual(html.count("addEventListener('pagehide'"), 1)
        def extract_fn(header: str) -> str:
            start = html.index(header)
            brace = html.index(") {", start) + 2
            depth = 0
            for idx in range(brace, len(html)):
                ch = html[idx]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return html[start:idx + 1]
            raise AssertionError(f"Unbalanced braces for {header}")

        # buildPages must explicitly reset scrollTop=0 & currentPage=1 when preserveScroll=false
        bp_body = extract_fn("function buildPages(")
        self.assertIn("viewer.scrollTop = 0;", bp_body)
        self.assertIn("currentPage = 1;", bp_body)
        self.assertIn("lockSeq === viewerScrollLockSeq", bp_body)

        # enterDraftPreviewPdfMode & enterDiffPdfMode & enterUserBuildPdfMode must lock scroll anchor, not jump to top
        draft_body = extract_fn("function enterDraftPreviewPdfMode(")
        self.assertIn("captureViewerScrollAnchor()", draft_body)
        self.assertIn("restoreViewerScrollAnchor(anchor)", draft_body)
        self.assertNotIn("viewer.scrollTo({ top: 0", draft_body)
        ub_body = extract_fn("function enterUserBuildPdfMode(")
        self.assertIn("captureViewerScrollAnchor()", ub_body)
        self.assertIn("restoreViewerScrollAnchor(anchor)", ub_body)
        self.assertNotIn("requestAnimationFrame(() => jumpToPage(keepPg))", ub_body)
        diff_body = extract_fn("function enterDiffPdfMode(")
        self.assertIn("captureViewerScrollAnchor()", diff_body)
        self.assertIn("restoreViewerScrollAnchor(anchor)", diff_body)
        self.assertNotIn("viewer.scrollTo({ top: 0", diff_body)
        ex_body = extract_fn("function exitDiffPdfMode(")
        self.assertIn("buildPages(currentMeta, true, fileSwitchEpoch, anchor)", ex_body)

        # 2. Execute extracted dedupeCollabMembers in real Node to prove:
        #    (a) 4 owner sandboxed iframes with distinct random deviceIds collapse to 1 'Collaborator (我)'
        #    (b) 2 different LAN teammates both named 'Collaborator' with distinct hostKeys remain 2 separate chips!
        #    (c) Same LAN teammate opening 2 tabs (same hostKey) collapses to 1 chip!
        #    (d) Named teammate 'yyl' stays distinct!
        node_bin = shutil.which("node")
        if node_bin:
            fn_gen = extract_fn("function isGenericCollabNick(")
            fn_dedupe = extract_fn("function dedupeCollabMembers(")
            harness = f"""
const COLLAB_DEVICE_ID = 'dev_sidecar_main';
const collabState = {{ clientId: 'rly_me', user: 'Collaborator', role: 'owner', hostKey: 'host-local', file: 'main.tex' }};
{fn_gen}
{fn_dedupe}

// Case 1: Host has Sidecar + 3 sandboxed MCP App iframes (all distinct random devIds!) + 1 named teammate yyl
const out1 = dedupeCollabMembers([
  {{ clientId: 'rly_me', deviceId: 'dev_sidecar_main', hostKey: 'host-local', user: 'Collaborator', role: 'owner' }},
  {{ clientId: 'rly_if1', deviceId: 'dev_rand_1', hostKey: 'host-local', user: 'Collaborator', role: 'owner' }},
  {{ clientId: 'rly_if2', deviceId: 'dev_rand_2', hostKey: '', user: 'Collaborator', role: 'owner' }},
  {{ clientId: 'rly_if3', deviceId: 'dev_rand_3', hostKey: 'host-local', user: 'Collaborator', role: 'owner' }},
  {{ clientId: 'rly_yyl', deviceId: 'dev_yyl', hostKey: 'net_aaa111', user: 'yyl', role: 'editor', file: '1-INTRO.tex', line: 113 }},
]);
if (out1.length !== 2) throw new Error('Expected 2 members (owner + yyl), got ' + out1.length + ': ' + JSON.stringify(out1));
if (!out1[0].isMe || out1[0].user !== 'Collaborator' || out1[0].connections !== 4) {{
  throw new Error('Expected merged self owner with 4 connections, got ' + JSON.stringify(out1[0]));
}}

// Case 2: Two distinct remote LAN machines both using default 'Collaborator' stay 2 separate people,
// while 2 tabs from the SAME remote machine (same hostKey) collapse to 1!
const out2 = dedupeCollabMembers([
  {{ clientId: 'rly_me', deviceId: 'dev_sidecar_main', hostKey: 'host-local', user: 'Collaborator', role: 'owner' }},
  {{ clientId: 'rly_b1', deviceId: 'dev_b1', hostKey: 'net_bob_pc', user: 'Collaborator', role: 'editor' }},
  {{ clientId: 'rly_b2', deviceId: 'dev_b2', hostKey: 'net_bob_pc', user: 'Collaborator', role: 'editor' }},
  {{ clientId: 'rly_c1', deviceId: 'dev_c1', hostKey: 'net_carol_pc', user: 'Collaborator', role: 'editor' }},
]);
if (out2.length !== 3) throw new Error('Expected 3 members (owner + bob_pc + carol_pc), got ' + out2.length);
console.log('V105_DEDUPE_OK');
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"v1.0.5 dedupe harness failed:\n{res.stderr}\n{res.stdout}")
            self.assertIn("V105_DEDUPE_OK", res.stdout)

    def test_v107_updater_zero_window_confirm_two_step_apply_and_error_persistence(self):
        """Regression test for v1.0.7:
        1. Rendered HTML must contain ZERO native window.confirm / window.alert / window.prompt calls
           (which silently return false in sandboxed Antigravity Sidecar/WebViews).
        2. Clicking Update while connected to a collab room uses a two-step in-popover confirmation:
           1st click arms pendingApplyConfirm without calling apply; 2nd click executes apply.
        3. When apply fails while update_available=true, updStatusLine persistently displays the
           exact failure reason instead of overwriting it with '发现新版本'.
        """
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        non_comment_lines = "\n".join(
            ln for ln in html.splitlines() if not ln.lstrip().startswith("//")
        )
        self.assertNotIn("window.confirm(", non_comment_lines)
        self.assertNotIn("window.alert(", non_comment_lines)
        self.assertNotIn("window.prompt(", non_comment_lines)

        p3_idx = html.index("Phase 3: Multi-User Live OT")
        self.assertNotIn(".innerHTML", html[p3_idx:])

        def extract_fn(header: str) -> str:
            start = html.index(header)
            brace = html.index(") {", start) + 2
            depth = 0
            for idx in range(brace, len(html)):
                ch = html[idx]
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return html[start:idx + 1]
            raise AssertionError(f"Unbalanced braces for {header}")

        node_bin = shutil.which("node")
        if node_bin:
            fn_idle = extract_fn("function isEditorIdleForAutoUpdate(")
            fn_clear = extract_fn("function clearUpdaterConfirmState(")
            fn_stale = extract_fn("function computeUiStaleState(")
            fn_render = extract_fn("function renderUpdaterUi(")
            fn_apply = extract_fn("async function runUpdaterApply(")
            harness = f"""
const window = {{ __CHENGMEN_RPC_TOKEN__: 'tok' }};
const document = {{ hidden: false, activeElement: null }};
const IS_MCP_APP = true;
const VIEWER_UI_VERSION = '1.0.6';
const VIEWER_UI_HASH = 'aaaaaaaaaaaa';
let texDirty = false;
let texCompiling = false;
const collabState = {{ connected: true, connecting: false }};
const lanRoomState = {{ running: false }};
const updaterUiState = {{
  data: null, busy: false, idleRetryTimer: null, idleRetryCount: 0, hostNoticeToasted: false,
  lastActionError: '', pendingApplyConfirm: false, pendingApplyConfirmTimer: null,
  pendingApplyWarnText: '', pendingRollbackConfirm: false, pendingRollbackConfirmTimer: null,
  pendingReloadConfirm: false, pendingReloadConfirmTimer: null, pendingReloadWarnText: '',
}};
const makeEl = () => ({{
  textContent: '', value: '', title: '', disabled: false,
  style: {{}}, classList: {{ toggle() {{}}, add() {{}}, remove() {{}} }},
}});
const updMenuBtn = makeEl(), updBtnLabel = makeEl(), updVersionTitle = makeEl(),
      updInstallBadge = makeEl(), updStatusLine = makeEl(), updHostNoticeBox = makeEl(),
      updHostNoticeText = makeEl(), updNotesBox = makeEl(), updReloadUiBtn = makeEl(),
      updApplyBtn = makeEl(), updCheckBtn = makeEl(), updSkipBtn = makeEl(),
      updRollbackBtn = makeEl(), updPolicySelect = makeEl(), updChannelSelect = makeEl(),
      updMirrorInput = makeEl(), updMetaFooter = makeEl();
const toasts = [];
function showToast(m) {{ toasts.push(String(m)); }}
let applyCalls = 0;
let reloadCalls = 0;
let nextApplyResult = {{ ok: false, error: 'git pull --ff-only 失败（分支已分叉）', status: {{
  current_version: '1.0.6', latest_version: '1.0.7', update_available: true, is_skipped: false,
  install: {{ mode: 'git', dev_protected: false }}, manifest: {{ notes_zh: 'notes' }}, backups: [],
}} }};
async function callUpdaterApi(action) {{
  if (action === 'apply') {{ applyCalls += 1; return nextApplyResult; }}
  return {{ ok: true }};
}}
async function triggerPostUpdateReload() {{ reloadCalls += 1; }}

let texSaving = false, inlineCardEdit = null;
{extract_fn("function hasPendingPaperEdits(")}
{fn_idle}
{fn_clear}
{fn_stale}
{fn_render}
{fn_apply}

(async () => {{
  const statusWithUpd = {{
    current_version: '1.0.6', latest_version: '1.0.7', update_available: true, is_skipped: false,
    install: {{ mode: 'release', dev_protected: false }}, manifest: {{ notes_zh: 'v1.0.7' }}, backups: [],
  }};
  renderUpdaterUi(statusWithUpd);

  // 1. Connected to collab room: 1st click must arm 2-step confirmation (no window.confirm, no apply call yet)
  await runUpdaterApply({{ fromAuto: false }});
  if (applyCalls !== 0 || !updaterUiState.pendingApplyConfirm) {{
    throw new Error('1st click while busy must arm pendingApplyConfirm without calling apply');
  }}
  if (!updApplyBtn.textContent.includes('再次点击确认更新')) {{
    throw new Error('Expected button to show confirm label, got: ' + updApplyBtn.textContent);
  }}

  // 2. 2nd click executes apply; when apply fails while update_available=true, status line MUST persist the error!
  await runUpdaterApply({{ fromAuto: false }});
  if (applyCalls !== 1) throw new Error('Expected 2nd click to invoke apply, got applyCalls=' + applyCalls);
  if (!updStatusLine.textContent.includes('git pull --ff-only 失败')) {{
    throw new Error('Error message was swallowed by renderUpdaterUi: ' + updStatusLine.textContent);
  }}

  // 3. Subsequent confirmed click with ok:true succeeds and triggers reload
  nextApplyResult = {{ ok: true, new_version: '1.0.7', server_mjs_changed: false }};
  await runUpdaterApply({{ fromAuto: false }}); // 1st click arms confirm
  await runUpdaterApply({{ fromAuto: false }}); // 2nd click applies
  if (applyCalls !== 2 || reloadCalls !== 1) {{
    throw new Error(`Expected applyCalls=2 reloadCalls=1, got ${{applyCalls}} / ${{reloadCalls}}`);
  }}
  if (updaterUiState.lastActionError !== '') {{
    throw new Error('Expected lastActionError cleared on retry');
  }}
  // A late MCP reply must not prompt a second install or discard editor changes.
  collabState.connected = false;
  let actualReloads = 0;
  window.location = {{ reload() {{ actualReloads++; }} }};
  {extract_fn("function reloadWhenReady(")}
  reloadWhenReady(false);
  inlineCardEdit = {{dirty:true}};
  reloadWhenReady(true);
  if (actualReloads) throw new Error('Reload without a ready server or during an edit');
  await runUpdaterApply({{fromAuto:true}});
  if (applyCalls !== 2) throw new Error('Auto update during inline editing');
  inlineCardEdit = null;
  const calls = [];
  const updated = {{ ...statusWithUpd, ok: true, current_version: '1.0.7', update_available: false }};
  let statusAvailable = true;
  callUpdaterApi = async action => {{
    calls.push(action);
    if (action === 'apply') throw new Error('MCP error -32001: Request timed out');
    if (!statusAvailable) throw new Error('Disconnected');
    return updated;
  }};
  renderUpdaterUi(statusWithUpd);
  await runUpdaterApply();
  if (calls.join() !== 'apply,status' || reloadCalls !== 1 || updaterUiState.lastActionError ||
      updaterUiState.unconfirmedVersion || updaterUiState.data.current_version !== '1.0.7') {{
    throw new Error('Did not recover a successful install after MCP timeout');
  }}
  statusAvailable = false;
  renderUpdaterUi(statusWithUpd);
  await runUpdaterApply();
  await runUpdaterApply({{ fromAuto: true }});
  if (calls.join() !== 'apply,status,apply,status' || !updStatusLine.textContent.includes('尚未确认')) {{
    throw new Error('Unconfirmed update should wait for a status check');
  }}
  renderUpdaterUi(updated);
  if (updaterUiState.unconfirmedVersion) throw new Error('Late status failed to clear timeout');
  clearUpdaterConfirmState();
  console.log('V107_UPDATER_UI_OK');
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"v1.0.7 updater UI harness failed:\n{res.stderr}\n{res.stdout}")
            self.assertIn("V107_UPDATER_UI_OK", res.stdout)

    def test_v108_toolbar_more_popover_and_tri_col_pdf_zh_tex_order(self):
        """v1.0.8: low-frequency toolbar items fold into #toolbarMorePopover and tri-col order is PDF | 中文对照 | LaTeX 源码."""
        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")

        # 1. Verify opaque popover styling and three-column left-to-right order: PDF (1) | 中文对照 (3) | LaTeX 源码 (5)
        for marker in (
            ".toolbar-more-popover {",
            "background: var(--cm-popover-bg, #252830);",
            ".split-container.tri-col > #viewer { order: 1; min-width: 210px; }",
            ".split-container.tri-col > #splitter { order: 2; width: 5px; height: auto; cursor: col-resize; }",
            ".split-container.tri-col > #zhPane { order: 3; min-width: 200px; }",
            ".split-container.tri-col > #splitterTex { order: 4; width: 5px; height: auto; cursor: col-resize; }",
            ".split-container.tri-col > #texPaneHost { order: 5; }",
            'title="三栏并列同时查看：论文 PDF | 中文对照 | LaTeX 源码 (Alt+3)"',
            'title="三栏并列：论文 PDF | 中文对照 | LaTeX 源码 (Alt+3)"',
            'title="拖动调整中文对照与 LaTeX 源码宽度"',
            "function closeToolbarMorePopover()",
            "function computeTriColWidths(",
        ):
            self.assertIn(marker, html, f"Missing expected v1.0.8 marker: {marker}")

        # 2. Verify #toolbarMorePopover resides inside .toolbar and contains all folded controls without duplicate IDs
        tb_start = html.index('<div class="toolbar">')
        tb_end = html.index('<div id="authorLegendBar"', tb_start)
        toolbar_html = html[tb_start:tb_end]
        more_start = toolbar_html.index('<div id="toolbarMorePopover" class="toolbar-more-popover">')
        main_bar_html = toolbar_html[:more_start]
        more_popover_html = toolbar_html[more_start:]

        for primary_id in (
            "fileSelect", "openPaperPickerBtn", "prevBtn", "pageInput", "nextBtn",
            "zoomOutBtn", "zoomLabel", "zoomInBtn", "fitBtn", "triColBtn",
            "collabMenuBtn", "gitMenuBtn", "updMenuBtn", "toolbarMoreBtn",
        ):
            self.assertIn(f'id="{primary_id}"', main_bar_html, f"Primary control #{primary_id} missing from main toolbar")
            self.assertEqual(html.count(f'id="{primary_id}"'), 1, f"Duplicate id={primary_id} detected")

        for folded_id in (
            "searchInput", "searchBtn", "zhToggleBtn", "texToggleBtn", "splitDirBtn",
            "openTexBtn", "backJumpBtn", "panModeBtn", "pdfLockMarkBtn",
            "authorColorBtn", "venueRefsBtn", "liveDot", "updatedAt", "reloadBtn",
        ):
            self.assertIn(f'id="{folded_id}"', more_popover_html, f"Folded control #{folded_id} missing from #toolbarMorePopover")
            self.assertNotIn(f'id="{folded_id}"', main_bar_html, f"Folded control #{folded_id} leaked onto main toolbar")
            self.assertEqual(html.count(f'id="{folded_id}"'), 1, f"Duplicate id={folded_id} detected")

        # 3. Verify JS syntax & real Node execution of computeTriColWidths for PDF | 中文对照 | LaTeX 源码
        node_bin = shutil.which("node")
        if node_bin:
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
            self.assertTrue(scripts)
            with tempfile.TemporaryDirectory() as tmp:
                for idx, js_src in enumerate(scripts):
                    js_file = Path(tmp) / f"v108_check_{idx}.js"
                    js_file.write_text(js_src, encoding="utf-8")
                    chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                    self.assertEqual(chk.returncode, 0, f"JS syntax error:\n{chk.stderr}")

            def extract_fn(header: str) -> str:
                s = html.index(header)
                b = html.index(") {", s) + 2
                d = 0
                e = b
                for idx in range(b, len(html)):
                    if html[idx] == "{":
                        d += 1
                    elif html[idx] == "}":
                        d -= 1
                        if d == 0:
                            e = idx + 1
                            break
                return html[s:e]

            fn_tri = extract_fn("function computeTriColWidths(")
            fn_text_input = extract_fn("function isTextInputTarget(")
            fn_close_more = extract_fn("function closeToolbarMorePopover(")
            fn_close_upd = extract_fn("function closeUpdPopoverIfOpen(")
            fn_dismiss_esc = extract_fn("function dismissOpenPopoverOnEscape(")
            harness = f"""
{fn_tri}
const approx = (a, b, eps = 0.05) => Math.abs(a - b) <= eps;
const assertSum100 = (arr, label) => {{
  const s = arr[0] + arr[1] + arr[2];
  if (!approx(s, 100, 0.05)) throw new Error(`${{label}}: sum=${{s}} arr=${{JSON.stringify(arr)}}`);
}};

// Initial widths: [tex=34, zh=28, pdf=38]; container rect [0..1010] => w=1000, minPct=18
// 1. Drag #splitter ('main', between left PDF & middle zh) right to x=450 -> PDF grows to 45, zh shrinks to 21, tex stays 34
let r = computeTriColWidths('main', 450, 0, 1010, 1010, [34, 28, 38]);
assertSum100(r, 'main-right');
if (!approx(r[0], 34) || !approx(r[1], 21) || !approx(r[2], 45)) throw new Error('main-right mismatch: ' + JSON.stringify(r));

// 2. Drag #splitter ('main') far left to x=50 -> PDF clamps to minPct=18, zh grows to 48, tex stays 34
r = computeTriColWidths('main', 50, 0, 1010, 1010, [34, 28, 38]);
assertSum100(r, 'main-left-clamp');
if (!approx(r[0], 34) || !approx(r[1], 48) || !approx(r[2], 18)) throw new Error('main-left-clamp mismatch: ' + JSON.stringify(r));

// 3. Drag #splitterTex ('tex', between middle zh & right LaTeX) left to x=610 -> right LaTeX grows to 40, zh shrinks to 22, left PDF stays 38
r = computeTriColWidths('tex', 610, 0, 1010, 1010, [34, 28, 38]);
assertSum100(r, 'tex-left');
if (!approx(r[0], 40) || !approx(r[1], 22) || !approx(r[2], 38)) throw new Error('tex-left mismatch: ' + JSON.stringify(r));

// 4. Drag #splitterTex ('tex') right to x=760 -> right LaTeX shrinks to 25, zh grows to 37, left PDF stays 38
r = computeTriColWidths('tex', 760, 0, 1010, 1010, [34, 28, 38]);
assertSum100(r, 'tex-right');
if (!approx(r[0], 25) || !approx(r[1], 37) || !approx(r[2], 38)) throw new Error('tex-right mismatch: ' + JSON.stringify(r));

// 5. Drag #splitterTex ('tex') far left to x=100 -> LaTeX clamps to 100 - 38 - 18 = 44, zh clamps to 18, PDF stays 38
r = computeTriColWidths('tex', 100, 0, 1010, 1010, [34, 28, 38]);
assertSum100(r, 'tex-max-clamp');
if (!approx(r[0], 44) || !approx(r[1], 18) || !approx(r[2], 38)) throw new Error('tex-max-clamp mismatch: ' + JSON.stringify(r));

// 6. Narrow viewport (width=610 => w=600, minPct=26.67) with oversized saved PDF=55 still sums to 100 and respects minPct
r = computeTriColWidths('tex', 400, 0, 610, 610, [25, 20, 55]);
assertSum100(r, 'narrow-oversized-pdf');
if (r.some(v => v < 26.6)) throw new Error('narrow-oversized-pdf minPct violated: ' + JSON.stringify(r));

// 7. Narrow viewport (width=610, minPct=26.67) with undersized saved PDF=18 ('tex') and undersized saved TeX=18 ('main')
r = computeTriColWidths('tex', 100, 0, 610, 610, [40, 42, 18]);
assertSum100(r, 'narrow-undersized-pdf');
if (r.some(v => v < 26.6)) throw new Error('narrow-undersized-pdf minPct violated: ' + JSON.stringify(r));

r = computeTriColWidths('main', 500, 0, 610, 610, [18, 42, 40]);
assertSum100(r, 'narrow-undersized-tex');
if (r.some(v => v < 26.6)) throw new Error('narrow-undersized-tex minPct violated: ' + JSON.stringify(r));

// 8. Escape dismissal works when focus is on BUTTON (e.g. clicking #toolbarMoreBtn or #updMenuBtn) and yields to INPUT
const makeClassList = (initial = []) => {{
  const set = new Set(initial);
  return {{
    contains: (c) => set.has(c),
    add: (c) => set.add(c),
    remove: (c) => set.delete(c),
  }};
}};
const selActionBar = {{ classList: makeClassList() }};
const lockPopover = {{ classList: makeClassList() }};
const gitPopover = {{ classList: makeClassList() }};
const collabPopover = {{ classList: makeClassList() }};
const updPopover = {{ classList: makeClassList() }};
const toolbarMorePopover = {{ classList: makeClassList(['open']) }};
const toolbarMoreBtn = {{ classList: makeClassList(['active']) }};
let clearUpdCalls = 0;
function clearUpdaterConfirmState() {{ clearUpdCalls += 1; }}
function hideSelectionActionBar() {{ selActionBar.classList.remove('open'); }}
const document = {{
  getElementById: (id) => (id === 'collabPopover' ? collabPopover : (id === 'updPopover' ? updPopover : null)),
}};

{fn_text_input}
{fn_close_more}
{fn_close_upd}
{fn_dismiss_esc}

// Input focused -> must NOT hijack Escape (searchInput handles its own Escape)
if (dismissOpenPopoverOnEscape({{ tagName: 'INPUT' }}) !== false) {{
  throw new Error('Escape must not hijack focused INPUT');
}}
if (!toolbarMorePopover.classList.contains('open')) {{
  throw new Error('toolbarMorePopover should remain open when INPUT focused');
}}
// Button focused -> MUST dismiss toolbarMorePopover and deactivate toolbarMoreBtn
if (dismissOpenPopoverOnEscape({{ tagName: 'BUTTON' }}) !== true) {{
  throw new Error('Escape must dismiss toolbarMorePopover when BUTTON is focused');
}}
if (toolbarMorePopover.classList.contains('open') || toolbarMoreBtn.classList.contains('active')) {{
  throw new Error('toolbarMorePopover or toolbarMoreBtn still active after Escape');
}}
// Open updPopover with BUTTON focused -> MUST dismiss and reset updater 2-step confirmation
updPopover.classList.add('open');
if (dismissOpenPopoverOnEscape({{ tagName: 'BUTTON' }}) !== true) {{
  throw new Error('Escape must dismiss updPopover when BUTTON is focused');
}}
if (updPopover.classList.contains('open') || clearUpdCalls !== 1) {{
  throw new Error('updPopover not closed or clearUpdaterConfirmState not called: ' + clearUpdCalls);
}}

console.log('V108_TRI_COL_DRAG_OK');
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"v1.0.8 tri-col drag harness failed:\n{res.stderr}\n{res.stdout}")
            self.assertIn("V108_TRI_COL_DRAG_OK", res.stdout)

    def test_v109_collab_identity_dedup_freshest_cursor_chip_ux_and_hot_upgrade(self):
        """v1.0.9: identity-union dedup, freshest cursor selection, clean chip labels, 4000 stop-reconnect, and serverCodeHash hot-upgrade."""
        import paper_collab

        html = paper_viewer.render_viewer_html(mode="mcp-app", viewer_token="tok", csp_nonce="nonce123")
        # 1. Verify UI removes scary `×N` tag from chip label, uses globally consistent unnamed remote disambiguator, handles WS 4000 replaced & pageshow reset
        self.assertNotIn("const winTag = (m.connections && m.connections > 1) ? ` ×${m.connections}` : '';", html)
        for marker in (
            "const totalUnnamedRemotes = uniqueMembers.filter((m) => !m.isMe && isGenericCollabNick(m.user)).length;",
            "label = `${label} #${globalUnnamedSeq}`;",
            "const displayName = memberDisplayNames.get(m) || m.user || 'User';",
            "if (ev && ev.code === 4000 && closeReason.includes('replaced'))",
            "window.addEventListener('pageshow', () => { collabUnloadSent = false; });",
            "var collabUnloadSent = false;",
        ):
            self.assertIn(marker, html, f"Missing expected v1.0.9 marker: {marker}")

        node_bin = shutil.which("node")
        if node_bin:
            # 2. JS syntax check across all inline script blocks
            scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
            self.assertTrue(scripts)
            with tempfile.TemporaryDirectory() as tmp:
                for idx, js_src in enumerate(scripts):
                    js_file = Path(tmp) / f"v109_check_{idx}.js"
                    js_file.write_text(js_src, encoding="utf-8")
                    chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                    self.assertEqual(chk.returncode, 0, f"JS syntax error:\n{chk.stderr}")

            # 3. Verify Python & Node compute_collab_server_code_hash match byte-for-byte
            py_hash = paper_collab.compute_collab_server_code_hash()
            self.assertRegex(py_hash, r"^[0-9a-f]{12}$")
            node_hash_res = subprocess.run(
                [
                    node_bin,
                    "--input-type=module",
                    "-e",
                    f"import {{ computeServerCodeHash }} from {json.dumps((ROOT_DIR / 'collab_server' / 'server.mjs').as_uri())}; console.log(computeServerCodeHash());",
                ],
                capture_output=True,
                text=True,
                timeout=10,
            )
            self.assertEqual(node_hash_res.returncode, 0, node_hash_res.stderr)
            self.assertEqual(node_hash_res.stdout.strip(), py_hash)

            # 4. Run extracted dedupeCollabMembers in real Node across all v1.0.9 edge cases
            def extract_fn(header: str) -> str:
                s = html.index(header)
                b = html.index(") {", s) + 2
                d = 0
                e = b
                for idx in range(b, len(html)):
                    if html[idx] == "{":
                        d += 1
                    elif html[idx] == "}":
                        d -= 1
                        if d == 0:
                            e = idx + 1
                            break
                return html[s:e]

            fn_gen = extract_fn("function isGenericCollabNick(")
            fn_dedupe = extract_fn("function dedupeCollabMembers(")
            harness = f"""
const COLLAB_DEVICE_ID = 'dev_host_main';
const collabState = {{ clientId: 'rly_owner', user: 'Collaborator', role: 'owner', hostKey: 'host-local', file: '1-INTRODUCTION.tex' }};
{fn_gen}
{fn_dedupe}

// Case A: Host owner + host local browser opened via Editor link (host-local) collapse into 1 'Collaborator (我)' with role=owner
const outA = dedupeCollabMembers([
  {{ clientId: 'rly_owner', deviceId: 'dev_host_main', hostKey: 'host-local', user: 'Collaborator', role: 'owner', file: '', lastActivityAt: 100 }},
  {{ clientId: 'cli_local_ed', deviceId: 'dev_chrome_local', hostKey: 'host-local', user: 'Collaborator', role: 'editor', file: '1-INTRODUCTION.tex', line: 50, lastActivityAt: 200 }},
]);
if (outA.length !== 1 || !outA[0].isMe || outA[0].role !== 'owner' || outA[0].connections !== 2) {{
  throw new Error('Case A failed: ' + JSON.stringify(outA));
}}
if (outA[0].file !== '1-INTRODUCTION.tex' || outA[0].line !== 50) {{
  throw new Error('Case A should keep active file when direct self has no file: ' + JSON.stringify(outA));
}}

// Case B: Remote teammate across WiFi + Tailscale (same deviceId, different hostKey) + 3rd browser tab on WiFi (viewer)
// collapses into 1 chip, keeps highest role 'editor', and picks FRESHEST cursor L106 (ts=2000) over stale zombie L104 (ts=1000)!
const outB = dedupeCollabMembers([
  {{ clientId: 'rly_owner', deviceId: 'dev_host_main', hostKey: 'host-local', user: 'Collaborator', role: 'owner', file: 'main.tex', line: 10, lastActivityAt: 3000 }},
  {{ clientId: 'rly_b_old', deviceId: 'dev_bob', hostKey: 'net_bob_wifi', user: 'Collaborator', role: 'editor', file: '1-INTRODUCTION.tex', line: 104, lastActivityAt: 1000 }},
  {{ clientId: 'rly_b_ts', deviceId: 'dev_bob', hostKey: 'net_bob_ts', user: 'Collaborator', role: 'editor', file: '1-INTRODUCTION.tex', line: 106, lastActivityAt: 2000 }},
  {{ clientId: 'rly_b_vwr', deviceId: 'dev_bob_chrome', hostKey: 'net_bob_wifi', user: 'Collaborator', role: 'viewer', file: '1-INTRODUCTION.tex', line: 99, lastActivityAt: 1500 }},
  {{ clientId: 'rly_carol', deviceId: 'dev_carol', hostKey: 'net_carol', user: 'Collaborator', role: 'editor', file: '2-DIAGNOSIS.tex', line: 12, lastActivityAt: 1800 }},
  {{ clientId: 'rly_yyl_v', deviceId: 'dev_yyl_1', hostKey: 'host-local', user: 'yyl', role: 'viewer', file: '3-METHOD.tex', line: 5, lastActivityAt: 1100 }},
  {{ clientId: 'rly_yyl_e', deviceId: 'dev_yyl_2', hostKey: 'net_yyl', user: 'yyl', role: 'editor', file: '3-METHOD.tex', line: 42, lastActivityAt: 2500 }},
]);
if (outB.length !== 4) {{
  throw new Error('Case B expected 4 distinct people (owner, bob, carol, yyl), got ' + outB.length + ': ' + JSON.stringify(outB));
}}
const bob = outB.find(m => m.deviceId === 'dev_bob' || m.hostKey === 'net_bob_wifi' || m.hostKey === 'net_bob_ts');
if (!bob || bob.connections !== 3 || bob.role !== 'editor' || bob.line !== 106) {{
  throw new Error('Case B Bob merge/freshest cursor failed: ' + JSON.stringify(bob));
}}
const yyl = outB.find(m => m.user === 'yyl');
if (!yyl || yyl.isMe || yyl.connections !== 2 || yyl.role !== 'editor' || yyl.line !== 42) {{
  throw new Error('Case B yyl merge failed: ' + JSON.stringify(yyl));
}}

// Case C (Gate 1 regression #4a): transitive mergeGroupInto must preserve freshest _bestActivityAt (L99, ts=900)
const outC = dedupeCollabMembers([
  {{ clientId: 'm1', deviceId: 'D1', hostKey: 'H1', user: 'Collaborator', role: 'editor', file: 'a.tex', line: 10, lastActivityAt: 500 }},
  {{ clientId: 'm2', deviceId: 'D2', hostKey: 'H2', user: 'Collaborator', role: 'editor', file: 'a.tex', line: 20, lastActivityAt: 200 }},
  {{ clientId: 'm3', deviceId: 'D3', hostKey: 'H2', user: 'Collaborator', role: 'editor', file: 'a.tex', line: 99, lastActivityAt: 900 }},
  {{ clientId: 'm4', deviceId: 'D2', hostKey: 'H1', user: 'Collaborator', role: 'editor', file: 'a.tex', line: 30, lastActivityAt: 300 }},
]);
if (outC.length !== 1 || outC[0].line !== 99 || outC[0].lastActivityAt !== 900) {{
  throw new Error('Case C transitive merge dropped freshest cursor: ' + JSON.stringify(outC));
}}

// Case D (Gate 1 regression #4b): fileless direct-me must NOT lock _isDirectMe=true onto an older non-direct tab
const outD = dedupeCollabMembers([
  {{ clientId: 'rly_owner', deviceId: 'dev_host_main', hostKey: 'host-local', user: 'Collaborator', role: 'owner', file: '', lastActivityAt: 100 }},
  {{ clientId: 't2', deviceId: 'dev_c1', hostKey: 'host-local', user: 'Collaborator', role: 'editor', file: 'old.tex', line: 50, lastActivityAt: 200 }},
  {{ clientId: 't3', deviceId: 'dev_c2', hostKey: 'host-local', user: 'Collaborator', role: 'editor', file: 'new.tex', line: 88, lastActivityAt: 9999 }},
]);
if (outD.length !== 1 || !outD[0].isMe || outD[0].file !== 'new.tex' || outD[0].line !== 88) {{
  throw new Error('Case D fileless direct-me locked out fresher tab: ' + JSON.stringify(outD));
}}

// Case E (Gate 1 regression #5): Popover & same-file editor strip must assign identical #1/#2/#3 to unnamed remotes
const outE = dedupeCollabMembers([
  {{ clientId: 'rly_owner', deviceId: 'dev_host_main', hostKey: 'host-local', user: 'Collaborator', role: 'owner', file: '1-INTRODUCTION.tex', line: 1 }},
  {{ clientId: 'bob', deviceId: 'd_bob', hostKey: 'net_bob', user: 'Collaborator', role: 'editor', file: '2-DIAGNOSIS.tex', line: 10 }},
  {{ clientId: 'carol', deviceId: 'd_carol', hostKey: 'net_carol', user: 'Collaborator', role: 'editor', file: '1-INTRODUCTION.tex', line: 20 }},
  {{ clientId: 'dave', deviceId: 'd_dave', hostKey: 'net_dave', user: 'Collaborator', role: 'editor', file: '1-INTRODUCTION.tex', line: 30 }},
]);
const totalUnnamedRemotes = outE.filter((m) => !m.isMe && isGenericCollabNick(m.user)).length;
const labelMap = new Map();
let gSeq = 0;
for (const m of outE) {{
  let lbl = m.user;
  if (!m.isMe && isGenericCollabNick(lbl)) {{
    gSeq += 1;
    if (totalUnnamedRemotes > 1) lbl = `${{lbl}} #${{gSeq}}`;
  }}
  labelMap.set(m, lbl);
}}
const carol = outE.find(m => m.clientId === 'carol');
const sameFileSubset = outE.filter(m => !m.isMe && m.file === '1-INTRODUCTION.tex');
if (labelMap.get(carol) !== 'Collaborator #2' || labelMap.get(sameFileSubset[0]) !== 'Collaborator #2') {{
  throw new Error('Case E popover/strip numbering drifted: ' + labelMap.get(carol));
}}
console.log('V109_DEDUP_OK');
"""
            res = subprocess.run([node_bin, "-e", harness], capture_output=True, text=True, timeout=10)
            self.assertEqual(res.returncode, 0, f"v1.0.9 dedup harness failed:\n{res.stderr}\n{res.stdout}")
            self.assertIn("V109_DEDUP_OK", res.stdout)

            # 5. LanRoomManager multi-room hot-upgrade preserves port, BOTH rooms, and pre-vault tokens,
            #    exposes server_code_hash on unshared status, and reports offline cleanly if restart fails
            with tempfile.TemporaryDirectory() as tmp:
                tp = Path(tmp)
                pdf_a = tp / "hot_upgrade_a.pdf"
                pdf_b = tp / "hot_upgrade_b.pdf"
                pdf_c = tp / "unshared_c.pdf"
                for p in (pdf_a, pdf_b, pdf_c):
                    p.write_bytes(b"%PDF-1.4\n1 0 obj<<>>endobj\ntrailer<<>>\n%%EOF\n")
                store_dir = tp / "lan_store"
                mgr = paper_collab.LanRoomManager()
                try:
                    st1_a = mgr.start(pdf_a, port=0, host="127.0.0.1", data_dir=store_dir)
                    st1_b = mgr.start(pdf_b, port=st1_a["port"], host="127.0.0.1", data_dir=store_dir)
                    self.assertTrue(st1_a.get("running") and st1_b.get("running"))
                    orig_port = st1_a["port"]
                    orig_tok_a = st1_a["owner_token"]
                    orig_tok_b = st1_b["owner_token"]
                    orig_pid = mgr._proc.pid if mgr._proc is not None else 0
                    self.assertEqual(st1_a.get("server_code_hash"), py_hash)

                    # Simulate pre-v1.0.6 upgrade where only collab_rooms.json existed (remove vault before hot-upgrade)
                    vault_file = store_dir / "room_tokens_vault.json"
                    if vault_file.is_file():
                        vault_file.unlink()

                    mgr._server_code_hash = "000000000000"
                    mgr._last_upgrade_restart_at = 0.0
                    st2_a = mgr.status(pdf_a, data_dir=store_dir)
                    st2_b = mgr.status(pdf_b, data_dir=store_dir)
                    st2_c = mgr.status(pdf_c, data_dir=store_dir)
                    self.assertTrue(st2_a.get("running") and st2_b.get("running"))
                    self.assertEqual(st2_a["port"], orig_port, "Hot-upgrade must reclaim exact same port")
                    self.assertEqual(st2_a["owner_token"], orig_tok_a, "Hot-upgrade must preserve Room A token")
                    self.assertEqual(st2_b["owner_token"], orig_tok_b, "Hot-upgrade must preserve Room B pre-vault token")
                    self.assertEqual(st2_c.get("server_running"), True)
                    self.assertEqual(st2_c.get("current_pdf_shared"), False)
                    self.assertEqual(st2_c.get("server_code_hash"), py_hash)
                    new_pid = mgr._proc.pid if mgr._proc is not None else 0
                    self.assertNotEqual(new_pid, orig_pid, "Hot-upgrade must replace outdated server process")

                    # Simulate failed hot-upgrade: status() must NEVER lie with running=True, port=0
                    mgr._server_code_hash = "000000000000"
                    mgr._last_upgrade_restart_at = 0.0
                    orig_start = mgr.start
                    try:
                        mgr.start = lambda *a, **kw: {"ok": False, "running": False, "error": "simulated fail"}
                        st_fail_pdf = mgr.status(pdf_a, data_dir=store_dir)
                        st_fail_none = mgr.status(None, data_dir=store_dir)
                        self.assertEqual(st_fail_pdf.get("running"), False)
                        self.assertEqual(st_fail_pdf.get("server_running"), False)
                        self.assertEqual(st_fail_none.get("running"), False)
                        self.assertEqual(st_fail_none.get("server_running"), False)
                    finally:
                        mgr.start = orig_start
                finally:
                    mgr.stop(data_dir=store_dir)

    def test_v110_regressions_m1_m4_m5_m9_h3_h4_l2_l6(self):
        import http.server
        from unittest import mock
        import paper_collab
        import venue_refs

        # 1. H4, L2, L6, M8 UI source regressions in paper_viewer.py & H3 in sidecar_bridge.js
        pv_src = (ROOT_DIR / "paper_viewer.py").read_text(encoding="utf-8")
        self.assertIn("threading.Thread(target=_do_standalone_restart, daemon=False).start()", pv_src)
        self.assertIn('ok = target_pdf.is_file() and (proc_rc == 0 or (not errors and "Output written on" in log_txt))', pv_src)
        self.assertIn("parsed.protocol !== 'http:' && parsed.protocol !== 'https:'", paper_viewer.HTML_PAGE)
        self.assertIn("!install.dev_protected", paper_viewer.HTML_PAGE)
        self.assertIn("relaySecret: collabState.relaySecret || ''", paper_viewer.HTML_PAGE)
        sb_src = (ROOT_DIR / "sidecars" / "paper_viewer" / "sidecar_bridge.js").read_text(encoding="utf-8")
        self.assertIn("lastSyncedExplicitZh", sb_src)
        self.assertNotIn("lastSyncedZhPath.toLowerCase().includes('.paper_viewer')", sb_src)

        # 2. M1: Three tightly stacked paragraphs must NEVER yield negative-height rects after pad_y clamping
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            pdf_p = tp / "tight.pdf"
            doc = pymupdf.open()
            pg = doc.new_page(width=595, height=842)
            pg.insert_text((72, 100), "Alpha paragraph single short line one.", fontsize=8)
            pg.insert_text((72, 106), "Beta paragraph single short line two.", fontsize=8)
            pg.insert_text((72, 112), "Gamma paragraph single short line three.", fontsize=8)
            doc.save(str(pdf_p))
            doc.close()
            items = [
                {"id": "P1", "anchor": "Alpha paragraph single short line one."},
                {"id": "P2", "anchor": "Beta paragraph single short line two."},
                {"id": "P3", "anchor": "Gamma paragraph single short line three."},
            ]
            regs, _ = paper_viewer.build_regions(pdf_p, pdf_p.stat().st_mtime, 0.0, items)
            for r in regs:
                x0, y0, x1, y1 = r["rect"]
                self.assertLess(x0, x1, f"Invalid x rect: {r}")
                self.assertLessEqual(y0, y1, f"Inverted y rect after pad_y clamp: {r}")

        # 3. M4: git_sync_for push from a paper/ subdir with unborn HEAD must unstage forbidden files cleanly
        if shutil.which("git"):
            with tempfile.TemporaryDirectory() as td:
                repo = Path(td)
                sub = repo / "paper"
                pv_dir = sub / ".paper_viewer"
                pv_dir.mkdir(parents=True)
                subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), capture_output=True, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), capture_output=True, check=True)
                (sub / "main.tex").write_text("\\documentclass{article}\n\\begin{document}Hi\\end{document}\n", encoding="utf-8")
                pdf_p = sub / "main.pdf"
                make_test_pdf(pdf_p)
                (pv_dir / "main.locks.json").write_text('{"mode":"deny","locks":{}}', encoding="utf-8")
                res_push = paper_viewer.git_sync_for(pdf_p, action="push", message="test")
                self.assertFalse(res_push["ok"])
                self.assertIn("已拦截", res_push["error"])
                # Verify .locks.json is NOT left staged in index!
                st_out = subprocess.run(["git", "diff", "--cached", "--name-only"], cwd=str(repo), capture_output=True, text=True).stdout
                self.assertNotIn("locks.json", st_out, f"Forbidden file remained staged: {st_out!r}")

        # 4. M5: collab_http_proxy must reject HTTP 302 redirects on public/domain opener (no token leak / SSRF)
        class _RedirectHandler(http.server.BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "http://169.254.169.254/latest/meta-data/")
                self.end_headers()
            def log_message(self, *_a):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _RedirectHandler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            # Force the public/urllib branch by mocking _is_lan_or_loopback_host -> False
            with mock.patch.object(paper_collab, "_is_lan_or_loopback_host", return_value=False), \
                 mock.patch.object(paper_collab, "_assert_public_proxy_target", return_value=None):
                red_res = paper_collab.collab_http_proxy(
                    f"http://127.0.0.1:{srv.server_address[1]}/r/demo/api/relay",
                    method="POST",
                    token="secret_tok",
                    payload={"action": "connect"},
                    timeout=5.0,
                )
            self.assertFalse(red_res["ok"])
            self.assertEqual(red_res["status"], 302)
            self.assertIn("Blocked HTTP redirect", red_res["error"])
        finally:
            srv.shutdown()
            srv.server_close()

        # 5. M9: venue_refs.py reads UTF-8 BOM files cleanly and survives concurrent saves without clobbering
        with tempfile.TemporaryDirectory() as td:
            tp = Path(td)
            pdir = tp / "paper"
            pdir.mkdir()
            pdf_p = pdir / "main.pdf"
            make_test_pdf(pdf_p)
            cfg_p = venue_refs.resolve_venue_refs_path(pdf_p)
            cfg_p.parent.mkdir(parents=True, exist_ok=True)
            cfg_p.write_bytes(b"\xef\xbb\xbf" + json.dumps({"target_venue": "ICML 2027", "papers": []}).encode("utf-8"))
            loaded = venue_refs.get_venue_refs_for(pdf_p)
            self.assertEqual(loaded["target_venue"], "ICML 2027")

            def _save_worker(i: int) -> None:
                venue_refs.save_venue_refs_for(pdf_p, {"target_venue": "ICML 2027", "domain_keywords": [f"kw{i}"]})

            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
                list(ex.map(_save_worker, range(12)))
            final_v = venue_refs.get_venue_refs_for(pdf_p)
            self.assertEqual(final_v["target_venue"], "ICML 2027")

    def test_v111_backend_proxy_venue_refs_and_frontend_guards(self) -> None:
        from unittest import mock
        import paper_collab
        import venue_refs

        # 1. HIGH #16: shared lock mutex between paper_viewer and paper_lock
        self.assertIs(paper_viewer._locks_io_lock, paper_lock._LOCK_IO_MUTEX)

        # 2. HIGH #9 & MED #21: venue_refs confinement (restrict_to_paper_dir) & _safe_int
        self.assertIsNone(venue_refs._safe_int("bad-year"))
        self.assertEqual(venue_refs._safe_int("2026"), 2026)
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            pdir = root / "paper"
            ext_dir = root / "outside_refs"
            pdir.mkdir()
            ext_dir.mkdir()
            pdf_p = pdir / "main.pdf"
            make_test_pdf(pdf_p)
            (pdir / "BENCH.md").write_text("# Style\n", encoding="utf-8")
            (pdir / ".env").write_text("SECRET=1\n", encoding="utf-8")
            (pdir / "secret.py").write_text("x = 1\n", encoding="utf-8")
            (ext_dir / "leak.md").write_text("OUTSIDE SECRET\n", encoding="utf-8")
            # Parent .harness/project.json must NOT leak into restricted room get_venue_refs_for
            (root / ".harness").mkdir()
            (root / ".harness" / "project.json").write_text(json.dumps({"target_venue": "SECRET_PARENT_VENUE"}), encoding="utf-8")
            vr_init = venue_refs.get_venue_refs_for(pdf_p, restrict_to_paper_dir=True)
            self.assertNotEqual(vr_init.get("target_venue"), "SECRET_PARENT_VENUE")

            san1 = venue_refs.save_venue_refs_for(
                pdf_p,
                {"target_venue": "ICML 2027", "ref_dirs": [str(ext_dir), "../outside_refs", ".hidden"]},
                restrict_to_paper_dir=True,
            )
            self.assertEqual(Path(san1["project_root"]).resolve(), pdir.resolve())
            self.assertEqual(san1["ref_dirs"], ["ref_papers"])

            for bad_sg in (str(pdir / ".env"), ".env", "secret.py", "../outside_refs/leak.md"):
                san_sg = venue_refs.save_venue_refs_for(
                    pdf_p,
                    {"target_venue": "ICML 2027", "style_guide_path": bad_sg},
                    restrict_to_paper_dir=True,
                )
                self.assertEqual(san_sg["style_guide_path"], "ref_papers/VENUE_STYLE_BENCHMARK.md")
                self.assertEqual(san_sg["style_guide_excerpt"], "")

            # Even if venue_refs.json on disk is tampered directly, get_venue_refs_for refuses reading .env / secret.py / outside
            cfg_p = venue_refs.resolve_venue_refs_path(pdf_p)
            for tampered_sg in (".env", "secret.py", "../outside_refs/leak.md"):
                cfg_p.write_text(json.dumps({"target_venue": "ICML 2027", "style_guide_path": tampered_sg}), encoding="utf-8")
                vr_t = venue_refs.get_venue_refs_for(pdf_p, restrict_to_paper_dir=True)
                self.assertFalse(vr_t["style_guide_exists"])
                self.assertEqual(vr_t["style_guide_excerpt"], "")

            ok_vr = venue_refs.save_venue_refs_for(
                pdf_p,
                {"target_venue": "ICML 2027", "style_guide_path": "BENCH.md"},
                restrict_to_paper_dir=True,
            )
            self.assertEqual(ok_vr["target_venue"], "ICML 2027")
            self.assertTrue(ok_vr["style_guide_exists"])
            self.assertIn("# Style", ok_vr["style_guide_excerpt"])

            # 3. HIGH #17: block renaming active PDF & block CJK .locks.json via git -c core.quotePath=false
            with self.assertRaises(ValueError):
                paper_viewer.manage_project_file_for(
                    pdf_p,
                    action="rename_file",
                    rel_path="main.pdf",
                    new_rel_path="renamed.pdf",
                )

            if shutil.which("git"):
                repo = root / "cjk_repo"
                sub = repo / "paper"
                pv = sub / ".paper_viewer"
                pv.mkdir(parents=True)
                subprocess.run(["git", "init"], cwd=str(repo), capture_output=True, check=True)
                subprocess.run(["git", "config", "user.email", "t@example.com"], cwd=str(repo), capture_output=True, check=True)
                subprocess.run(["git", "config", "user.name", "Tester"], cwd=str(repo), capture_output=True, check=True)
                tex_p = sub / "main.tex"
                tex_p.write_text("\\documentclass{article}\n\\begin{document}Hello\\end{document}\n", encoding="utf-8")
                cjk_pdf = sub / "main.pdf"
                make_test_pdf(cjk_pdf)
                subprocess.run(["git", "add", "paper/main.tex"], cwd=str(repo), capture_output=True, check=True)
                subprocess.run(["git", "commit", "-m", "init"], cwd=str(repo), capture_output=True, check=True)
                (pv / "论文锁.locks.json").write_text('{"mode":"deny","locks":{}}', encoding="utf-8")
                push_cjk = paper_viewer.git_sync_for(cjk_pdf, action="push", message="try cjk lock")
                self.assertFalse(push_cjk["ok"])
                self.assertIn("已拦截", push_cjk["error"])
                # Remove CJK lock file before testing restore_file on deleted .tex
                (pv / "论文锁.locks.json").unlink()
                sec_tex = sub / "sec.tex"
                sec_tex.write_text("\\section{S}\nOriginal section.\n", encoding="utf-8")
                subprocess.run(["git", "add", "paper/sec.tex"], cwd=str(repo), capture_output=True, check=True)
                subprocess.run(["git", "commit", "-m", "add sec"], cwd=str(repo), capture_output=True, check=True)
                sec_tex.unlink()
                rest = paper_collab.git_history_for(
                    cjk_pdf,
                    root_tex=tex_p,
                    action="restore_file",
                    rev="HEAD",
                    rel_path="sec.tex",
                )
                self.assertTrue(rest["ok"], f"restore_file failed on deleted .tex: {rest}")
                self.assertTrue(sec_tex.is_file())
                self.assertIn("Original section.", sec_tex.read_text(encoding="utf-8"))

            # 4. MED #18: _normalize_synctex_input_to_rel returns "" for paths outside root_dir
            self.assertEqual(
                paper_viewer._normalize_synctex_input_to_rel(str(ext_dir / "leak.tex"), pdir),
                "",
            )
            self.assertEqual(
                paper_viewer._normalize_synctex_input_to_rel(str(pdir / "sections" / "a.tex"), pdir),
                "sections/a.tex",
            )

        # 5. HIGH #15: collab_http_proxy blocks disallowed paths, cloud metadata IP, plaintext public HTTP, and DNS-rebound private IPs
        with self.assertRaises(ValueError):
            paper_collab.collab_http_proxy(
                "http://169.254.169.254/latest/meta-data/",
                method="GET",
                timeout=2.0,
            )
        with self.assertRaises(ValueError):
            paper_collab.collab_http_proxy(
                "https://169.254.169.254/r/demo/api/relay",
                method="POST",
                payload={"action": "connect"},
                timeout=2.0,
            )
        with self.assertRaises(ValueError) as cm_http:
            paper_collab.collab_http_proxy(
                "http://public.example.com/r/demo/api/relay",
                method="POST",
                payload={"action": "connect"},
                timeout=2.0,
            )
        self.assertIn("HTTPS", str(cm_http.exception))

        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", 443))]):
            with self.assertRaises(ValueError) as cm_reb:
                paper_collab.collab_http_proxy(
                    "https://rebound.example.com/r/demo/api/relay",
                    method="POST",
                    payload={"action": "connect"},
                    timeout=2.0,
                )
        self.assertIn("non-public IP", str(cm_reb.exception))

        # CGNAT / Tailscale IP via public domain DNS rebinding must also be blocked (not is_global)
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("100.64.0.1", 443))]):
            with self.assertRaises(ValueError) as cm_cg:
                paper_collab.collab_http_proxy(
                    "https://cgnat-rebound.example.com/r/demo/api/relay",
                    method="POST",
                    payload={"action": "connect"},
                    timeout=2.0,
                )
        self.assertIn("non-public IP", str(cm_cg.exception))

        # 6. HIGH #14: build_python_latex_diff ignores % \begin{document} inside comments
        old_tex = "% \\begin{document}\n\\documentclass{article}\n\\begin{document}\nOld line.\n\\end{document}\n"
        new_tex = "% \\begin{document}\n\\documentclass{article}\n\\begin{document}\nNew line.\n\\end{document}\n"
        diff_tex, diff_stats = paper_collab.build_python_latex_diff(old_tex, new_tex)
        self.assertIn("\\begin{document}", diff_tex)
        self.assertIn("New", diff_tex)
        self.assertGreaterEqual(diff_stats.get("added_words", 0) + diff_stats.get("deleted_words", 0), 1)

        # 7. MED #19: _align_zh_en handles 1:5 unbalanced ratio cleanly via DP
        aligned = paper_viewer._align_zh_en(
            ["First sentence", "Second sentence"],
            [f"Clause {i}." for i in range(10)],
        )
        self.assertEqual(len(aligned), 2)
        self.assertEqual(sorted(idx for g in aligned for idx in g), list(range(10)))

        # 8. MED #15 & Frontend JS v1.1.1 guards in both http and mcp-app modes
        pv_src = (ROOT_DIR / "paper_viewer.py").read_text(encoding="utf-8")
        # GET /api/update must not run check_for_updates() on GET
        get_upd_idx = pv_src.find('elif parsed.path == "/api/update":')
        self.assertGreater(get_upd_idx, 0)
        get_upd_block = pv_src[get_upd_idx:get_upd_idx + 450]
        self.assertNotIn("check_for_updates", get_upd_block)

        for mode in ("http", "mcp-app"):
            html_out = paper_viewer.render_viewer_html(mode=mode)
            for marker in (
                "handleForcedCollabEjection",
                "forceTearDownStaleWs",
                "__CHENGMEN_SKIP_BG_SYNC__",
                "resync_required",
                "stillSameEditor && noNewOt",
                "updaterUiState.busy",
            ):
                self.assertIn(marker, html_out, f"Missing {marker} in {mode} HTML")
            p3_idx = html_out.find("Phase 3: Multi-User Live OT")
            self.assertGreater(p3_idx, 0)
            self.assertNotIn(".innerHTML", html_out[p3_idx:], f"Unsafe .innerHTML found after Phase 3 in {mode}")
            exec_confirm = [
                ln for ln in html_out.splitlines()
                if "window.confirm(" in ln and not ln.lstrip().startswith("//")
            ]
            self.assertEqual(exec_confirm, [], f"Forbidden executable window.confirm() found in {mode}: {exec_confirm}")

    def test_v113_sidecar_bridge_runtime_and_clipboard_fallback(self) -> None:
        import http.client
        import http.server
        from unittest import mock

        # 1. Node-VM behavioral test of sidecars/paper_viewer/sidecar_bridge.js:
        #    MAX_CONCURRENT_TOOL_CALLS=3, priority preemption, and top-level + nested stripUndefinedDeep
        node_bin = shutil.which("node")
        if node_bin:
            sb_path = ROOT_DIR / "sidecars" / "paper_viewer" / "sidecar_bridge.js"
            with tempfile.TemporaryDirectory() as td:
                harness = Path(td) / "sidecar_bridge_harness.mjs"
                harness.write_text(
                    f"""
import {{ readFileSync }} from 'node:fs';
import vm from 'node:vm';

const src = readFileSync({json.dumps(str(sb_path))}, 'utf-8');
let inFlight = 0;
let maxInFlight = 0;
const startedOrder = [];
const resolvers = [];
const sentArgs = {{}};

const sandbox = {{
  console,
  setTimeout,
  clearTimeout,
  setInterval: () => 0,
  clearInterval: () => {{}},
  Promise,
  URL,
  URLSearchParams,
  AbortController,
  DOMException,
  window: {{
    __CHENGMEN_RPC_TOKEN__: 'tok_v113',
    __CHENGMEN_SKIP_BG_SYNC__: true,
    location: {{ protocol: 'http:', origin: 'http://127.0.0.1:18788', href: 'http://127.0.0.1:18788/' }},
    addEventListener() {{}},
    removeEventListener() {{}},
  }},
  document: {{ addEventListener() {{}}, visibilityState: 'visible' }},
  fetch: (url, opts) => {{
    if (String(url) !== '/_chengmen_rpc') {{
      return Promise.resolve({{ ok: true, status: 200, json: async () => ({{ ok: true }}) }});
    }}
    const body = JSON.parse(opts.body);
    sentArgs[body.name] = body.arguments;
    startedOrder.push(body.name);
    inFlight += 1;
    if (inFlight > maxInFlight) maxInFlight = inFlight;
    return new Promise((resolveFetch) => {{
      resolvers.push(() => {{
        inFlight -= 1;
        resolveFetch({{
          ok: true,
          status: 200,
          json: async () => ({{ result: {{ structuredContent: {{ ok: true, name: body.name }} }} }}),
        }});
      }});
    }});
  }},
}};
sandbox.globalThis = sandbox;
vm.runInNewContext(src, sandbox);
const bridge = sandbox.window.__CHENGMEN_MCP_BRIDGE__;
if (!bridge) throw new Error('sidecar_bridge did not expose __CHENGMEN_MCP_BRIDGE__');

// Fire 3 low-priority calls (saturate MAX_CONCURRENT_TOOL_CALLS=3), then 1 low and 1 high-priority call
const p1 = bridge.callTool('low_1', {{ keep: 'ok', drop: undefined }}, 0);
const p2 = bridge.callTool('low_2', {{ nested: {{ a: 1, b: undefined }} }}, 0);
const p3 = bridge.callTool('low_3', {{ x: 3 }}, 0);
const p4 = bridge.callTool('low_4', {{ y: 4 }}, 0);
const pHigh = bridge.callTool('high_urgent', {{ pdf_path: '/a.pdf', zh_path: undefined }}, 10);

await new Promise((r) => setTimeout(r, 15));
if (maxInFlight !== 3) throw new Error('Expected maxInFlight=3, got ' + maxInFlight);
if (startedOrder.length !== 3) throw new Error('Expected 3 started, got ' + startedOrder.length);

// Release first slot -> high_urgent MUST preempt low_4!
resolvers.shift()();
await new Promise((r) => setTimeout(r, 15));
if (startedOrder[3] !== 'high_urgent') {{
  throw new Error('Priority preemption failed: ' + JSON.stringify(startedOrder));
}}
while (resolvers.length) {{
  resolvers.shift()();
  await new Promise((r) => setTimeout(r, 10));
}}
await Promise.all([p1, p2, p3, p4, pHigh]);
if ('drop' in sentArgs.low_1 || sentArgs.low_1.keep !== 'ok') throw new Error('Top-level undefined not stripped');
if ('b' in sentArgs.low_2.nested || sentArgs.low_2.nested.a !== 1) throw new Error('Nested undefined not stripped');
if ('zh_path' in sentArgs.high_urgent) throw new Error('high_urgent undefined not stripped');
console.log('SIDECAR_BRIDGE_VM_OK');
""",
                    encoding="utf-8",
                )
                r_vm = subprocess.run([node_bin, str(harness)], capture_output=True, text=True, timeout=20)
                self.assertEqual(r_vm.returncode, 0, f"sidecar_bridge harness failed:\n{r_vm.stdout}\n{r_vm.stderr}")
                self.assertIn("SIDECAR_BRIDGE_VM_OK", r_vm.stdout)

        # 2. copy_text_to_os_clipboard safety: type validation, 512 KiB UTF-8 byte cap,
        #    Windows clip.exe UTF-16-LE BOM + DEVNULL + CREATE_NO_WINDOW, and POSIX DEVNULL + close_fds
        with self.assertRaises(ValueError):
            paper_viewer.copy_text_to_os_clipboard(123)  # type: ignore[arg-type]
        with self.assertRaises(ValueError):
            paper_viewer.copy_text_to_os_clipboard("中" * (200 * 1024))  # 600 KiB UTF-8 > 512 KiB

        with mock.patch.object(paper_viewer.sys, "platform", "linux"), \
             mock.patch.object(paper_viewer.shutil, "which", side_effect=lambda c: "/usr/bin/xclip" if c == "xclip" else None), \
             mock.patch.object(paper_viewer.subprocess, "run") as m_run:
            res_lin = paper_viewer.copy_text_to_os_clipboard("hello\x00world")
            self.assertEqual(res_lin, {"ok": True, "method": "xclip"})
            m_run.assert_called_once()
            _, kw = m_run.call_args
            self.assertEqual(kw["input"], b"helloworld")
            self.assertIs(kw["stdout"], subprocess.DEVNULL)
            self.assertIs(kw["stderr"], subprocess.DEVNULL)
            self.assertTrue(kw["close_fds"])

        with mock.patch.object(paper_viewer.sys, "platform", "darwin"), \
             mock.patch.object(paper_viewer.subprocess, "run") as m_mac:
            res_mac = paper_viewer.copy_text_to_os_clipboard("测试")
            self.assertEqual(res_mac, {"ok": True, "method": "pbcopy"})
            _, kw = m_mac.call_args
            self.assertIs(kw["stdout"], subprocess.DEVNULL)
            self.assertIs(kw["stderr"], subprocess.DEVNULL)
            self.assertTrue(kw["close_fds"])

        # Windows clip.exe fallback MUST prepend UTF-16-LE BOM and silence stdout/stderr
        fake_ctypes = mock.MagicMock()
        fake_ctypes.windll.user32.OpenClipboard.return_value = 0
        with mock.patch.object(paper_viewer.sys, "platform", "win32"), \
             mock.patch.dict(sys.modules, {"ctypes": fake_ctypes, "ctypes.wintypes": mock.MagicMock()}), \
             mock.patch.object(paper_viewer.subprocess, "run") as m_clip:
            res_win = paper_viewer.copy_text_to_os_clipboard("Hi")
            self.assertEqual(res_win, {"ok": True, "method": "clip.exe"})
            _, kw = m_clip.call_args
            self.assertTrue(kw["input"].startswith(b"\xff\xfe"))
            self.assertEqual(kw["input"], b"\xff\xfe" + "Hi".encode("utf-16-le"))
            self.assertIs(kw["stdout"], subprocess.DEVNULL)
            self.assertIs(kw["stderr"], subprocess.DEVNULL)

        # 3. Standalone HTTP POST /api/clipboard: CSRF token enforced, 400 on bad type/oversize, 200 on valid
        with tempfile.TemporaryDirectory() as td:
            pdir = Path(td)
            pdf_p = pdir / "demo.pdf"
            make_test_pdf(pdf_p)
            orig_dir, orig_def, orig_tok = paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE, paper_viewer.SESSION_TOKEN
            paper_viewer.PAPER_DIR = pdir
            paper_viewer.DEFAULT_FILE = "demo.pdf"
            paper_viewer.SESSION_TOKEN = "clip_tok_v113"
            srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), paper_viewer.ViewerHandler)
            port = srv.server_address[1]
            th = threading.Thread(target=srv.serve_forever, daemon=True)
            th.start()
            try:
                def _post_clip(body: bytes, tok: str = "clip_tok_v113") -> tuple[int, dict]:
                    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
                    try:
                        conn.request(
                            "POST",
                            "/api/clipboard",
                            body=body,
                            headers={
                                "Host": f"127.0.0.1:{port}",
                                "Origin": f"http://127.0.0.1:{port}",
                                "Content-Type": "application/json",
                                "X-Viewer-Token": tok,
                            },
                        )
                        resp = conn.getresponse()
                        return resp.status, json.loads(resp.read().decode("utf-8"))
                    finally:
                        conn.close()

                st_bad_tok, _ = _post_clip(b'{"text":"hi"}', tok="wrong")
                self.assertEqual(st_bad_tok, 403)
                st_bad_ty, _ = _post_clip(b'{"text":123}')
                self.assertEqual(st_bad_ty, 400)
                big_payload = json.dumps({"text": "a" * (513 * 1024)}).encode("utf-8")
                st_big, _ = _post_clip(big_payload)
                self.assertEqual(st_big, 400)
                with mock.patch.object(paper_viewer, "copy_text_to_os_clipboard", return_value={"ok": True, "method": "mock"}) as m_http_clip:
                    st_ok, j_ok = _post_clip(b'{"text":"P1-L2"}')
                self.assertEqual(st_ok, 200)
                self.assertTrue(j_ok["ok"])
                m_http_clip.assert_called_once_with("P1-L2")
            finally:
                srv.shutdown()
                srv.server_close()
                paper_viewer.PAPER_DIR, paper_viewer.DEFAULT_FILE, paper_viewer.SESSION_TOKEN = orig_dir, orig_def, orig_tok

        # 4. Frontend JS guards: VIEWER_TOKEN used (never undefined SESSION_TOKEN), local-only clipboard routing
        for mode in ("http", "mcp-app"):
            html_out = paper_viewer.render_viewer_html(mode=mode)
            self.assertNotIn("SESSION_TOKEN", html_out, f"Undefined JS identifier SESSION_TOKEN found in {mode}")
            self.assertIn("'X-Viewer-Token': VIEWER_TOKEN || ''", html_out)
            self.assertIn("'app_copy_clipboard'", html_out)
            self.assertIn("IS_MCP_APP && !_IS_REMOTE_GUEST_PAGE && MCP_BRIDGE", html_out)

    def test_v114_remote_collab_workspace_and_paper_switch(self):
        repo_root = Path(__file__).resolve().parent.parent
        pjson = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8-sig"))
        cjson = json.loads((repo_root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(pjson["version"], cjson["version"])
        self.assertGreaterEqual(tuple(int(x) for x in pjson["version"].split(".")), (1, 1, 4))
        self.assertEqual(
            set(pjson.keys()),
            {"name", "displayName", "version", "description", "logo", "suggestedPrompts", "author", "homepage", "repository"},
        )

        # 1. Static & safety invariants across paper_viewer.py & sidecar_bridge.js
        html_mcp = paper_viewer.render_viewer_html(mode="mcp-app")
        html_http = paper_viewer.render_viewer_html(mode="http")
        bridge_path = repo_root / "sidecars" / "paper_viewer" / "sidecar_bridge.js"
        bridge_src = bridge_path.read_text(encoding="utf-8")

        for label, html_out in (("mcp-app", html_mcp), ("http", html_http)):
            p3_idx = html_out.index("Phase 3: Multi-User Live OT")
            self.assertNotIn(".innerHTML", html_out[p3_idx:], f".innerHTML found after Phase 3 in {label}")
            non_comment = "\n".join(
                ln for ln in html_out.splitlines() if not ln.lstrip().startswith("//")
            )
            self.assertNotIn("window.confirm(", non_comment, f"executable window.confirm found in {label}")
            self.assertNotIn("viewer.textContent", html_out, f"viewer.textContent destroys #viewerInner/#diffPdfBanner in {label}")
            self.assertIn("function leaveRemoteCollabForLocalSwitch(", html_out)
            self.assertIn("async function ensureWorkspaceUrisSeeded(", html_out)
            self.assertIn("function canonicalizeCollabWsUri(", html_out)
            self.assertIn("joinedWsKey:", html_out)
            self.assertIn("sc._explicitLocalOpen", html_out)
            self.assertIn("if (collabState.roomSessionSeq !== joinSeq || collabState.remoteRpcUrl !== rpcUrl)", html_out)
            self.assertIn("if (collabState.roomSessionSeq !== restoreSeq || collabState.remoteRpcUrl !== restoreRpcUrl)", html_out)

        # Old blocking lines that froze remote collab on workspace/open_paper switches must be gone
        idx_hws = html_mcp.index("async function handleWorkspaceUrisChanged(")
        hws_snip = html_mcp[idx_hws:idx_hws + 5200]
        self.assertNotIn("if (typeof collabState !== 'undefined' && collabState.remoteRpcUrl) return;", hws_snip[:1000])
        self.assertIn("leaveRemoteCollabForLocalSwitch(", hws_snip)
        self.assertIn("viewerInner.textContent = '';", hws_snip)
        self.assertIn("if (pickerOpen && currentMeta) return;", hws_snip)
        self.assertNotIn("if (window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__) return;", bridge_src[:14000])
        self.assertIn("explicitLocalOpen: true", bridge_src)
        self.assertIn("setRemoteCollabActive", bridge_src)
        self.assertIn("getWorkspaceUris:", bridge_src)
        self.assertIn("function canonicalizeWsUri(", bridge_src)

        node_bin = shutil.which("node")
        if not node_bin:
            return

        # 2. Syntax check sidecar_bridge.js + rendered HTML scripts
        r_bchk = subprocess.run([node_bin, "--check", str(bridge_path)], capture_output=True, text=True, timeout=15)
        self.assertEqual(r_bchk.returncode, 0, f"sidecar_bridge.js syntax error:\n{r_bchk.stderr}")
        for label, html_out in (("mcp-app", html_mcp), ("http", html_http)):
            for idx, js_src in enumerate(re.findall(r"<script[^>]*>(.*?)</script>", html_out, re.DOTALL)):
                jf = self.tmp / f"v114_{label}_{idx}.js"
                jf.write_text(js_src, encoding="utf-8")
                chk = subprocess.run([node_bin, "--check", str(jf)], capture_output=True, text=True, timeout=15)
                self.assertEqual(chk.returncode, 0, f"{label} script {idx} JS error:\n{chk.stderr}")

        # 3. Node-VM behavioral test of sidecar_bridge.js in remote collab mode:
        #    (a) stale state.json does NOT hijack remote collab;
        #    (b) !remoteBaselineReady when state.json is ahead of lastSyncedOpenedAt seeds baseline without false kick;
        #    (c) fresh explicit open_paper emits _explicitLocalOpen: true;
        #    (d) in-flight non-remote poll aborted when remote collab activates mid-flight;
        #    (e) Windows/CJK percent-encoded URI canonicalization avoids false ws switches;
        #    (f) first-time getWorkspaceUris() discovery passes isInitial=true, subsequent switch passes isInitial=false.
        with tempfile.TemporaryDirectory() as td:
            h_bridge = Path(td) / "test_v114_bridge.mjs"
            h_bridge.write_text(
                f"""
import fs from 'node:fs';
import vm from 'node:vm';

const src = fs.readFileSync({json.dumps(str(bridge_path))}, 'utf8');
let currentWs = ['file:///g%3A/%E7%A7%91%E7%A0%94/djt/'];
let mockState = {{
  last_pdf: 'G:/科研/djt/paper/old.pdf',
  last_zh: '',
  recent_papers: [{{ pdf_path: 'G:/科研/djt/paper/old.pdf', opened_at: '2026-12-17 09:00:00' }}],
  project_last_paper: {{
    'g:/科研/djt': {{ pdf_path: 'G:/科研/djt/paper/old.pdf', project_root: 'G:/科研/djt', opened_at: '2026-12-17 09:00:00', zh_path: '' }},
  }},
}};
let pauseNextGetState = false;
let releaseGetState = null;
const intervals = [];
const toolResults = [];
const wsChanges = [];

function makeSandbox(getWsFn) {{
  const sb = {{
    console,
    setTimeout,
    clearTimeout,
    setInterval: (fn) => {{ intervals.push(fn); return intervals.length; }},
    clearInterval: () => {{}},
    Promise,
    URL,
    URLSearchParams,
    AbortController,
    DOMException,
    window: {{
      __CHENGMEN_RPC_TOKEN__: 'tok_v114',
      __CHENGMEN_REMOTE_COLLAB_ACTIVE__: false,
      __CHENGMEN_SKIP_BG_SYNC__: () => false,
      location: {{ protocol: 'http:', origin: 'http://127.0.0.1:18788', href: 'http://127.0.0.1:18788/' }},
      sidecar: {{
        getWorkspaceUris: getWsFn,
        onWorkspaceChange: () => {{}},
      }},
      addEventListener() {{}},
      removeEventListener() {{}},
    }},
    document: {{
      hidden: false,
      visibilityState: 'visible',
      addEventListener() {{}},
      getElementById: () => null,
    }},
    fetch: async (url, opts) => {{
      const body = JSON.parse(opts.body);
      if (body.name === 'app_get_state') {{
        if (pauseNextGetState) {{
          pauseNextGetState = false;
          await new Promise((r) => {{ releaseGetState = r; }});
        }}
        return {{ ok: true, status: 200, json: async () => ({{ result: {{ structuredContent: mockState }} }}) }};
      }}
      if (body.name === 'open_paper') {{
        const pdf = body.arguments.pdf_path || mockState.last_pdf;
        const sc = {{
          has_paper: true,
          pdf_path: pdf,
          meta: {{ pdf_path: pdf }},
          recent_papers: mockState.recent_papers,
        }};
        return {{ ok: true, status: 200, json: async () => ({{ result: {{ structuredContent: sc }} }}) }};
      }}
      return {{ ok: true, status: 200, json: async () => ({{ result: {{ structuredContent: {{ ok: true }} }} }}) }};
    }},
  }};
  sb.globalThis = sb;
  return sb;
}}

const sandbox = makeSandbox(async () => [...currentWs]);
vm.runInNewContext(src, sandbox);
const bridge = sandbox.window.__CHENGMEN_MCP_BRIDGE__;
bridge.onToolResult((res) => toolResults.push(res.structuredContent));
bridge.onWorkspaceChange((uris, isInit) => wsChanges.push({{ uris, isInit }}));
await bridge.ready;

// (e) Windows/CJK percent-encoded vs decoded trailing-slash URI MUST canonicalize to same wsKey (zero false switch)
wsChanges.length = 0;
currentWs = ['file:///G:/科研/djt'];
await intervals[0]();
if (wsChanges.length !== 0) {{
  throw new Error('Equivalent Windows/CJK URI caused false workspace switch: ' + JSON.stringify(wsChanges));
}}

// (d) In-flight non-remote poll must abort without emitting when remote collab activates mid-flight
toolResults.length = 0;
mockState = {{
  last_pdf: 'G:/科研/djt/paper/midflight.pdf',
  last_zh: '',
  recent_papers: [{{ pdf_path: 'G:/科研/djt/paper/midflight.pdf', opened_at: '2026-12-17 09:30:00' }}],
  project_last_paper: {{
    'g:/科研/djt': {{ pdf_path: 'G:/科研/djt/paper/midflight.pdf', project_root: 'G:/科研/djt', opened_at: '2026-12-17 09:30:00', zh_path: '' }},
  }},
}};
pauseNextGetState = true;
const inflightPoll = intervals[0]();
await new Promise((r) => setTimeout(r, 15));
sandbox.window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__ = true;
releaseGetState();
await inflightPoll;
if (toolResults.length !== 0) {{
  throw new Error('In-flight non-remote poll leaked local paper into active remote collab: ' + JSON.stringify(toolResults));
}}

// (b) Entering remote collab while state.json (09:30) > lastSyncedOpenedAt (09:00) and !remoteBaselineReady:
//     first poll MUST seed baseline and return without falsely kicking user out!
await intervals[0]();
if (toolResults.length !== 0) {{
  throw new Error('Unready baseline falsely kicked collaborator on pre-existing state.json: ' + JSON.stringify(toolResults));
}}

// (a) Second poll with unchanged state.json -> still zero emission
await intervals[0]();
if (toolResults.length !== 0) {{
  throw new Error('Stale state.json unexpectedly hijacked remote collab: ' + JSON.stringify(toolResults));
}}

// (c) Explicit open_paper in chat updates opened_at -> MUST emit _explicitLocalOpen: true
mockState = {{
  last_pdf: 'G:/科研/djt/paper/fresh.pdf',
  last_zh: '',
  recent_papers: [{{ pdf_path: 'G:/科研/djt/paper/fresh.pdf', opened_at: '2026-12-17 10:05:00' }}],
  project_last_paper: {{
    'g:/科研/djt': {{ pdf_path: 'G:/科研/djt/paper/fresh.pdf', project_root: 'G:/科研/djt', opened_at: '2026-12-17 10:05:00', zh_path: '' }},
  }},
}};
await intervals[0]();
if (toolResults.length !== 1 || !toolResults[0]._explicitLocalOpen || toolResults[0].pdf_path !== 'G:/科研/djt/paper/fresh.pdf') {{
  throw new Error('Fresh explicit open_paper was not emitted properly: ' + JSON.stringify(toolResults));
}}

// (f1) Subsequent workspace switch via getWorkspaceUris() fallback MUST emit isInit=false
wsChanges.length = 0;
currentWs = ['file:///proj/exp_KV'];
await intervals[0]();
if (wsChanges.length !== 1 || wsChanges[0].isInit !== false || wsChanges[0].uris[0] !== 'file:///proj/exp_KV') {{
  throw new Error('getWorkspaceUris fallback did not detect workspace switch: ' + JSON.stringify(wsChanges));
}}

// (f2) Fresh bridge where boot getWorkspaceUris() returned [] -> first discovery in poll MUST pass isInit=true!
let delayedWs = [];
const wsChanges2 = [];
const prevLen = intervals.length;
const sb2 = makeSandbox(async () => [...delayedWs]);
vm.runInNewContext(src, sb2);
const b2 = sb2.window.__CHENGMEN_MCP_BRIDGE__;
b2.onWorkspaceChange((uris, isInit) => wsChanges2.push({{ uris, isInit }}));
await b2.ready;
delayedWs = ['file:///proj/djt'];
await intervals[prevLen]();
if (wsChanges2.length !== 1 || wsChanges2[0].isInit !== true) {{
  throw new Error('First workspace discovery in poll fallback must pass isInit=true: ' + JSON.stringify(wsChanges2));
}}
console.log('V114_BRIDGE_VM_OK');
""",
                encoding="utf-8",
            )
            r_bvm = subprocess.run([node_bin, str(h_bridge)], capture_output=True, text=True, timeout=20)
            self.assertEqual(r_bvm.returncode, 0, f"v1.1.4 bridge VM test failed:\n{r_bvm.stdout}\n{r_bvm.stderr}")
            self.assertIn("V114_BRIDGE_VM_OK", r_bvm.stdout)

        # 4. Node-VM behavioral test of extracted paper_viewer.py workspace-switch & wsKey-scoped session logic
        def extract_fn(header: str) -> str:
            start = html_mcp.index(header)
            brace = html_mcp.index(") {", start) + 2
            depth = 0
            in_str = None
            esc = False
            idx = brace
            n = len(html_mcp)
            while idx < n:
                ch = html_mcp[idx]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == in_str:
                        in_str = None
                    idx += 1
                    continue
                if ch == "/" and idx + 1 < n and html_mcp[idx + 1] == "/" and html_mcp[idx - 1] in (" ", "\t", "\n", "\r", ";"):
                    nl = html_mcp.find("\n", idx + 2)
                    idx = n if nl == -1 else nl + 1
                    continue
                if ch == "/" and idx + 1 < n and html_mcp[idx + 1] == "*":
                    end_c = html_mcp.find("*/", idx + 2)
                    idx = n if end_c == -1 else end_c + 2
                    continue
                if ch in ("'", '"', "`"):
                    in_str = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return html_mcp[start:idx + 1]
                idx += 1
            raise AssertionError(f"Unbalanced braces for {header}")

        fn_canon_ws = extract_fn("function canonicalizeCollabWsUri(")
        fn_norm_ws = extract_fn("function normalizeCollabWsKey(")
        fn_seed_ws = extract_fn("async function ensureWorkspaceUrisSeeded(")
        fn_hws = extract_fn("async function handleWorkspaceUrisChanged(")
        fn_norm_pdf = extract_fn("function normCollabPdfKey(")
        fn_cur_ws = extract_fn("function currentCollabWsKey(")
        fn_persist = extract_fn("function isPersistentSidecarEnv(")
        fn_save = extract_fn("function saveCollabSessionMeta(")
        fn_load_loc = extract_fn("function loadCollabSessionMetaLocal(")
        fn_load_async = extract_fn("async function loadCollabSessionMetaAsync(")
        fn_clear = extract_fn("function clearCollabSessionMeta(")
        fn_leave = extract_fn("function leaveRemoteCollabForLocalSwitch(")

        with tempfile.TemporaryDirectory() as td:
            h_pv = Path(td) / "test_v114_pv.mjs"
            h_pv.write_text(
                f"""
const callOrder = [];
const toasts = [];
const selectedPapers = [];
const emptyGuides = [];
const ssMap = new Map();
const lsMap = new Map();
let diskUiState = {{ collab_guest_sessions: {{}}, collab_host_sessions: {{}} }};
let sidecarWsUris = ['file:///g%3A/%E7%A7%91%E7%A0%94/djt/'];
let pauseNextCatalog = false;
let releaseCatalog = null;
let pauseNextGetState = false;
let releaseGetState = null;

const window = {{
  __CHENGMEN_RPC_TOKEN__: 'tok_v114',
  __CHENGMEN_REMOTE_COLLAB_ACTIVE__: false,
  sidecar: {{ getWorkspaceUris: async () => [...sidecarWsUris] }},
  sessionStorage: {{
    getItem: (k) => (ssMap.has(k) ? ssMap.get(k) : null),
    setItem: (k, v) => ssMap.set(k, String(v)),
    removeItem: (k) => ssMap.delete(k),
  }},
  localStorage: {{
    getItem: (k) => (lsMap.has(k) ? lsMap.get(k) : null),
    setItem: (k, v) => lsMap.set(k, String(v)),
    removeItem: (k) => lsMap.delete(k),
  }},
}};
const IS_MCP_APP = true;
const COLLAB_SESSION_STORAGE_KEY = 'paper_collab_session';
let collabHostSessionsCache = {{}};
let collabGuestSessionsCache = {{}};
let collabGuestSessionsHydrated = false;
let collabGuestSessionMutationSeq = 0;
let _collabAutoRestoreDone = false;
let fileSwitchEpoch = 1;
let metaAbortCtrl = null, zhAbortCtrl = null, textAbortCtrl = null;
let currentPdfPath = 'G:\\\\KV2R\\\\paper\\\\main_icml2027.pdf';
let currentPaperDir = 'G:\\\\KV2R\\\\paper';
let currentZhPath = '';
let currentTexPath = '';
let currentTexUri = '';
let currentFile = 'main_icml2027.pdf';
let currentMeta = {{ file: 'main_icml2027.pdf' }};
let currentZh = {{ items: [] }};
let currentTex = {{ available: true }};
let currentPage = 7;
let lastKnownViewportAnchor = {{ page: 7, relY: 0.4 }};
let pendingViewportRestore = {{ anchor: {{ page: 7 }}, epoch: 1, lockSeq: 1, preserveScroll: true }};
let texDirty = false;
let texConflictPending = false;
let diffPdfState = {{ active: true }};
const diffPdfBanner = {{ id: 'diffPdfBanner', classList: {{ removed: [], remove(c) {{ this.removed.push(c); }} }} }};
const viewerInner = {{ id: 'viewerInner', textContent: 'remote-svg-pages' }};
// Realistic nested DOM model: #viewer owns #diffPdfBanner and #viewerInner; mutating viewer.textContent would destroy them!
const viewer = {{
  children: [diffPdfBanner, viewerInner],
  set textContent(_) {{ throw new Error('FORBIDDEN: viewer.textContent destroys #viewerInner and #diffPdfBanner!'); }},
}};
const publishSharedPdfBtn = {{ style: {{ display: 'inline' }} }};
const cleanCacheRecompileBtn = {{ style: {{ display: 'inline' }} }};
const exitDiffPdfBtn = {{ textContent: 'old' }};
const collabPopover = {{ classList: {{ remove() {{}} }} }};
let emptyGuideOpen = false;
const emptyGuide = {{ classList: {{ contains: (c) => (c === 'open' ? emptyGuideOpen : false) }} }};
const zhList = {{ textContent: 'remote-zh' }};
const fileSelect = {{ textContent: 'main_icml2027.pdf' }};
const pageCountEl = {{ textContent: '40' }};
const pageInput = {{ value: '1', max: 40 }};
const texTextarea = {{ value: 'remote-tex' }};
const guidePdfInput = {{ value: 'remote' }};
const guideZhInput = {{ value: 'remote' }};
let wsSwitchSeq = 0;
let authorEditsResetCount = 0;

const projectPickerState = {{
  activeProjectName: '【1】-KV2R',
  activeProjectRoot: 'G:\\\\KV2R',
  workspaceUris: ['file:///g%3A/%E7%A7%91%E7%A0%94/djt/'],
  autoSwitchByWorkspace: true,
  lastAutoSwitchedWsKey: '',
}};
const collabState = {{
  connected: true,
  connecting: false,
  remoteRpcUrl: 'http://10.12.46.47:8790/r/main_icml2027/rpc',
  joinedWsKey: 'file:///g:/科研/djt',
  user: 'yyl',
  token: 'edt_123',
}};

function safeStorageGet(k, def = '') {{ return lsMap.has(k) ? lsMap.get(k) : def; }}
function safeStorageSet(k, v) {{ lsMap.set(k, String(v)); }}
function updateProjectSwitchBtnLabel() {{}}
function renderProjectPickerLists() {{}}
function showToast(m) {{ toasts.push(m); }}
function showEmptyGuide(note) {{ emptyGuideOpen = true; emptyGuides.push(note); }}
function resetAuthorEditsForPaperSwitch() {{ authorEditsResetCount += 1; }}
function uninstallRemoteRoomRpcProxy() {{
  callOrder.push('uninstallRemoteRoomRpcProxy');
  collabState.remoteRpcUrl = '';
  window.__CHENGMEN_REMOTE_COLLAB_ACTIVE__ = false;
}}
function disconnectCollabRoom(manual, opts) {{
  callOrder.push('disconnectCollabRoom:' + manual + ':' + Boolean(opts && opts.reloadIfDraft === false));
  collabState.connected = false;
}}
async function selectPaperViaMcp(args) {{
  callOrder.push('selectPaperViaMcp');
  selectedPapers.push(args);
  emptyGuideOpen = false;
  currentMeta = {{ file: 'loaded.pdf' }};
  currentPdfPath = args.pdf_path || '';
}}
let mockCatalogByWs = {{
  'file:///g:/科研/djt': {{
    ok: true,
    projects: [{{ name: 'djt', root: 'G:/科研/djt', is_current_workspace: true }}],
    recommended_paper: {{ file: 'djt.pdf', pdf_path: 'G:/科研/djt/paper/djt.pdf', paper_dir: 'G:/科研/djt/paper' }},
  }},
  'file:///proj/exp_kv': {{
    ok: true,
    projects: [{{ name: 'exp_KV', root: '/proj/exp_KV', is_current_workspace: true }}],
    recommended_paper: {{ file: 'exp_kv.pdf', pdf_path: '/proj/exp_KV/paper/exp_kv.pdf', paper_dir: '/proj/exp_KV/paper' }},
  }},
  'file:///proj/empty_proj': {{
    ok: true,
    projects: [{{ name: 'empty_proj', root: '/proj/empty_proj', is_current_workspace: true }}],
    recommended_paper: null,
  }},
}};
async function loadProjectCatalog() {{
  if (pauseNextCatalog) {{
    pauseNextCatalog = false;
    await new Promise((r) => {{ releaseCatalog = r; }});
  }}
  const k = normalizeCollabWsKey(projectPickerState.workspaceUris);
  return mockCatalogByWs[k] || {{ ok: true, projects: [], recommended_paper: null }};
}}
const MCP_BRIDGE = {{
  callTool: async (name, args) => {{
    if (name === 'app_get_state') {{
      if (pauseNextGetState) {{
        pauseNextGetState = false;
        await new Promise((r) => {{ releaseGetState = r; }});
      }}
      return {{ ui_state: JSON.parse(JSON.stringify(diskUiState)) }};
    }}
    if (name === 'app_save_state') {{
      diskUiState = {{ ...diskUiState, ...(args.ui_state || {{}}) }};
      return {{ ok: true }};
    }}
    return {{ ok: true }};
  }},
}};

{fn_canon_ws}
{fn_norm_ws}
{fn_seed_ws}
{fn_norm_pdf}
{fn_cur_ws}
{fn_persist}
{fn_save}
{fn_load_loc}
{fn_load_async}
{fn_clear}
{fn_leave}
let texSaving = false, texCompiling = false, inlineCardEdit = null;
{extract_fn("function hasPendingPaperEdits(")}
{fn_hws}

// (a) Canonical Windows/CJK URI matching + strict wsKey isolation in sessionStorage & disk
saveCollabSessionMeta({{
  isHost: false,
  roomId: 'main_icml2027',
  token: 'edt_123',
  wsUrl: 'ws://10.12.46.47:8790/r/main_icml2027/ws',
  apiBase: 'http://10.12.46.47:8790/r/main_icml2027/api',
  rpcUrl: 'http://10.12.46.47:8790/r/main_icml2027/rpc',
  wsKey: 'file:///g%3A/%E7%A7%91%E7%A0%94/djt/',
}});
await new Promise((r) => setTimeout(r, 10));
// Decoded equivalent URI matches W1!
projectPickerState.workspaceUris = ['file:///G:/科研/djt'];
sidecarWsUris = ['file:///G:/科研/djt'];
const hitW1 = await loadCollabSessionMetaAsync('');
if (!hitW1 || hitW1.roomId !== 'main_icml2027') throw new Error('Canonical Windows/CJK URI failed to match W1');
// Different workspace W2 -> MUST NOT leak sessionStorage OR disk guest session from W1!
projectPickerState.workspaceUris = ['file:///proj/exp_KV'];
sidecarWsUris = ['file:///proj/exp_KV'];
const hitW2 = await loadCollabSessionMetaAsync('');
if (hitW2 !== null) throw new Error('W1 guest session leaked into W2: ' + JSON.stringify(hitW2));
// Legacy sessionStorage without wsKey MUST NOT match a named workspace W2
ssMap.set(COLLAB_SESSION_STORAGE_KEY, JSON.stringify({{ isHost: false, roomId: 'legacy', token: 'tok' }}));
const hitLegacyW2 = await loadCollabSessionMetaAsync('');
if (hitLegacyW2 !== null) throw new Error('Legacy sessionStorage without wsKey leaked into W2');

// (b) Concurrent saveCollabSessionMeta during loadCollabSessionMetaAsync MUST NOT be clobbered (Finding 7)
diskUiState.collab_guest_sessions = {{}};
collabGuestSessionsCache = {{}};
pauseNextGetState = true;
const loadP = loadCollabSessionMetaAsync('');
await new Promise((r) => setTimeout(r, 10));
saveCollabSessionMeta({{
  isHost: false, roomId: 'fresh_room', token: 'edt_fresh',
  wsUrl: 'ws://10.12.46.47:8790/r/fresh/ws',
  apiBase: 'http://10.12.46.47:8790/r/fresh/api',
  rpcUrl: 'http://10.12.46.47:8790/r/fresh/rpc',
  wsKey: 'file:///proj/exp_KV',
}});
releaseGetState();
await loadP;
if (!collabGuestSessionsCache['file:///proj/exp_kv'] || collabGuestSessionsCache['file:///proj/exp_kv'].roomId !== 'fresh_room') {{
  throw new Error('Stale loadCollabSessionMetaAsync clobbered concurrent save: ' + JSON.stringify(collabGuestSessionsCache));
}}

// (c) Restore W1 remote collab, verify canonical equivalent URI does NOT kick user out
projectPickerState.workspaceUris = ['file:///g%3A/%E7%A7%91%E7%A0%94/djt/'];
sidecarWsUris = ['file:///g%3A/%E7%A7%91%E7%A0%94/djt/'];
collabState.joinedWsKey = 'file:///g:/科研/djt';
collabState.remoteRpcUrl = 'http://10.12.46.47:8790/r/main_icml2027/rpc';
saveCollabSessionMeta({{
  isHost: false, roomId: 'main_icml2027', token: 'edt_123',
  wsUrl: 'ws://10.12.46.47:8790/r/main_icml2027/ws',
  apiBase: 'http://10.12.46.47:8790/r/main_icml2027/api',
  rpcUrl: 'http://10.12.46.47:8790/r/main_icml2027/rpc',
  wsKey: 'file:///g%3A/%E7%A7%91%E7%A0%94/djt/',
}});
await handleWorkspaceUrisChanged(['file:///G:/科研/djt'], false);
if (!collabState.remoteRpcUrl || callOrder.length !== 0) {{
  throw new Error('Canonical equivalent workspace URI wrongly exited remote collab');
}}

// (d) Switch W1 -> W2 (with PDF): uninstall proxy BEFORE disconnect, clear W1 guest session, open exp_kv.pdf!
await handleWorkspaceUrisChanged(['file:///proj/exp_KV'], false);
await new Promise((r) => setTimeout(r, 15));
if (callOrder[0] !== 'uninstallRemoteRoomRpcProxy') {{
  throw new Error('Expected uninstallRemoteRoomRpcProxy first, got: ' + JSON.stringify(callOrder));
}}
if (callOrder[1] !== 'disconnectCollabRoom:true:true') {{
  throw new Error('Expected disconnectCollabRoom(true, {{reloadIfDraft:false}}) second, got: ' + JSON.stringify(callOrder));
}}
if (callOrder[2] !== 'selectPaperViaMcp') {{
  throw new Error('Expected selectPaperViaMcp third, got: ' + JSON.stringify(callOrder));
}}
if (selectedPapers.length !== 1 || selectedPapers[0].pdf_path !== '/proj/exp_KV/paper/exp_kv.pdf') {{
  throw new Error('Wrong target PDF selected: ' + JSON.stringify(selectedPapers));
}}
if (ssMap.has(COLLAB_SESSION_STORAGE_KEY)) throw new Error('sessionStorage was not cleared');
if (diskUiState.collab_guest_sessions && diskUiState.collab_guest_sessions['file:///g:/科研/djt']) {{
  throw new Error('W1 disk guest session was not cleared: ' + JSON.stringify(diskUiState));
}}
if (!diffPdfBanner.classList.removed.includes('open') || diffPdfState !== null) {{
  throw new Error('diffPdfState/banner not reset cleanly');
}}
if (authorEditsResetCount !== 1) throw new Error('resetAuthorEditsForPaperSwitch not called');

// (e) Switch W1 -> W3 (NO compiled PDF): clears viewerInner (preserving #viewer children), opens emptyGuide;
//     THEN switch W3 -> W2 (has PDF): MUST NOT stay stuck on emptyGuide (Findings 1 & 6)!
projectPickerState.workspaceUris = ['file:///g:/科研/djt'];
collabState.remoteRpcUrl = 'http://10.12.46.47:8790/r/main_icml2027/rpc';
collabState.connected = true;
collabState.joinedWsKey = 'file:///g:/科研/djt';
viewerInner.textContent = 'remote-svg-pages';
zhList.textContent = 'remote-zh';
currentMeta = {{ file: 'main_icml2027.pdf' }};
await handleWorkspaceUrisChanged(['file:///proj/empty_proj'], false);
if (collabState.remoteRpcUrl || collabState.connected) {{
  throw new Error('Switching to empty workspace failed to exit remote collab');
}}
if (viewerInner.textContent !== '' || zhList.textContent !== '' || currentMeta !== null) {{
  throw new Error('Remote paper DOM/state was not cleared for empty workspace');
}}
if (currentPage !== 1 || lastKnownViewportAnchor !== null || pendingViewportRestore !== null) {{
  throw new Error('leaveRemoteCollabForLocalSwitch did not clear viewport anchor/page state');
}}
if (viewer.children.length !== 2 || viewer.children[0] !== diffPdfBanner || viewer.children[1] !== viewerInner) {{
  throw new Error('#viewer children (#diffPdfBanner/#viewerInner) must remain intact');
}}
if (emptyGuides.length !== 1 || !emptyGuides[0].includes('empty_proj') || !emptyGuideOpen) {{
  throw new Error('Empty guide not shown for empty workspace: ' + JSON.stringify(emptyGuides));
}}
selectedPapers.length = 0;
await handleWorkspaceUrisChanged(['file:///proj/exp_KV'], false);
if (selectedPapers.length !== 1 || selectedPapers[0].pdf_path !== '/proj/exp_KV/paper/exp_kv.pdf') {{
  throw new Error('Stuck on emptyGuide when switching W3 (no PDF) -> W2 (has PDF): ' + JSON.stringify(selectedPapers));
}}

// (f) Boot race: non-remote handleWorkspaceUrisChanged must NOT call selectPaperViaMcp if remote collab installs mid-await (Finding 4)
selectedPapers.length = 0;
collabState.remoteRpcUrl = '';
currentMeta = null;
currentPdfPath = '';
pauseNextCatalog = true;
const bootHwsP = handleWorkspaceUrisChanged(['file:///g:/科研/djt'], true);
await new Promise((r) => setTimeout(r, 10));
collabState.remoteRpcUrl = 'http://10.12.46.47:8790/r/main_icml2027/rpc';
releaseCatalog();
await bootHwsP;
if (selectedPapers.length !== 0) {{
  throw new Error('Boot handleWorkspaceUrisChanged sent local path through newly installed remote proxy!');
}}
console.log('V114_PV_VM_OK');
""",
                encoding="utf-8",
            )
            r_pv = subprocess.run([node_bin, str(h_pv)], capture_output=True, text=True, timeout=20)
            self.assertEqual(r_pv.returncode, 0, f"v1.1.4 paper_viewer VM test failed:\n{r_pv.stdout}\n{r_pv.stderr}")
            self.assertIn("V114_PV_VM_OK", r_pv.stdout)

    def test_reload_preserves_zoom_and_reading_position(self):
        """Regression test (v1.1.5 / PR #12): PDF reload preserves fit/manual zoom and exact reading position across hidden/visible/collapse/jump/resize transitions."""
        repo_root = Path(__file__).resolve().parent.parent
        pjson = json.loads((repo_root / "plugin.json").read_text(encoding="utf-8-sig"))
        cjson = json.loads((repo_root / ".codex-plugin" / "plugin.json").read_text(encoding="utf-8-sig"))
        self.assertEqual(pjson["version"], "1.2.3")
        self.assertEqual(cjson["version"], "1.2.3")
        self.assertEqual(
            set(pjson.keys()),
            {"name", "displayName", "version", "description", "logo", "suggestedPrompts", "author", "homepage", "repository"},
        )

        for mode in ("mcp-app", "http"):
            html = paper_viewer.render_viewer_html(mode=mode)
            p3_idx = html.index("Phase 3: Multi-User Live OT")
            self.assertNotIn(".innerHTML", html[p3_idx:])
            self.assertNotIn("viewer.textContent", html)
            node_bin = shutil.which("node")
            if node_bin:
                scripts = re.findall(r"<script[^>]*>(.*?)</script>", html, re.DOTALL)
                self.assertGreaterEqual(len(scripts), 1)
                with tempfile.TemporaryDirectory() as td:
                    for idx, js_src in enumerate(scripts):
                        js_file = Path(td) / f"reload_zoom_{mode}_{idx}.js"
                        js_file.write_text(js_src, encoding="utf-8")
                        chk = subprocess.run([node_bin, "--check", str(js_file)], capture_output=True, text=True, timeout=10)
                        self.assertEqual(chk.returncode, 0, f"JS syntax error ({mode} #{idx}):\n{chk.stderr}")

        html = paper_viewer.render_viewer_html(mode="mcp-app")

        def extract_fn(header: str) -> str:
            start = html.index(header)
            brace = html.index(") {", start) + 2
            depth = 0
            in_str = None
            esc = False
            idx = brace
            n = len(html)
            while idx < n:
                ch = html[idx]
                if in_str:
                    if esc:
                        esc = False
                    elif ch == "\\":
                        esc = True
                    elif ch == in_str:
                        in_str = None
                    idx += 1
                    continue
                if ch == "/" and idx + 1 < n and html[idx + 1] == "/" and html[idx - 1] in (" ", "\t", "\n", "\r", ";"):
                    nl = html.find("\n", idx + 2)
                    idx = n if nl == -1 else nl + 1
                    continue
                if ch == "/" and idx + 1 < n and html[idx + 1] == "*":
                    end_c = html.find("*/", idx + 2)
                    idx = n if end_c == -1 else end_c + 2
                    continue
                if ch in ("'", '"', "`"):
                    in_str = ch
                elif ch == "{":
                    depth += 1
                elif ch == "}":
                    depth -= 1
                    if depth == 0:
                        return html[start:idx + 1]
                idx += 1
            raise AssertionError(f"Unbalanced braces for {header}")

        fn_block = "\n\n".join([
            extract_fn("function hydrateUiState("),
            extract_fn("function isViewerLayoutVisible("),
            extract_fn("function getEffectiveViewerWidth("),
            extract_fn("function cancelPendingViewportRestore("),
            extract_fn("function computePageWidth("),
            extract_fn("function syncZoomToolbarUi("),
            extract_fn("function cardsNeedZoomSync("),
            extract_fn("function applyZoom("),
            extract_fn("function flushPendingViewportRestore("),
            extract_fn("function syncViewportAfterLayoutChange("),
            extract_fn("function captureViewerScrollAnchor("),
            extract_fn("function restoreViewerScrollAnchor("),
            extract_fn("function buildPages("),
            extract_fn("function enterDiffPdfMode("),
            extract_fn("function exitDiffPdfMode("),
            extract_fn("function applyLoadedMeta("),
            extract_fn("function jumpToPage("),
            extract_fn("function updateCurrentPageOnScroll("),
            extract_fn("function hasPendingPaperEdits("),
            extract_fn("async function applyOpenPaperPayload("),
        ])

        node_bin = shutil.which("node")
        self.assertIsNotNone(node_bin, "Node.js required to execute frontend reload zoom/scroll regression tests")

        with tempfile.TemporaryDirectory() as td:
            harness = Path(td) / "test_reload_zoom_scroll.mjs"
            harness.write_text(
                f"""
const IS_MCP_APP = false;
const MCP_BRIDGE = null;
let zhVisible = true;
let rightPaneMode = 'zh';
let texWrap = true;
let texSyntaxOn = true;
let texTreeVisible = true;
let texEngine = 'auto';
let splitDir = 'row';
let zhFilterMode = 'all';
let autoFollow = true;
let showPdfLockMarks = false;
let zoomMode = 'fit';
let zoomScale = 1.0;
let lastValidViewerWidth = 0;
let lastAppliedPageWidth = 0;
let lastKnownViewportAnchor = null;
let pendingViewportRestore = null;
let hasHydratedUiState = false;
let currentMeta = null;
let currentZh = null;
let currentTex = null;
let currentPdfPath = '/tmp/paper.pdf';
let currentPaperDir = '/tmp';
let currentTexPath = '';
let currentTexUri = '';
let currentFile = 'paper.pdf';
let currentPage = 1;
let fileSwitchEpoch = 1;
let viewerScrollLockSeq = 0;
let suppressNextAutoFollow = false;
let diffPdfState = null;
let texDirty = false;
let texSaving = false;
let texCompiling = false;
let textAbortCtrl = null;
let mcpPageObserver = null;
const activeBlobUrls = new Set();

const rafQueue = [];
function requestAnimationFrame(cb) {{ rafQueue.push(cb); return rafQueue.length; }}
function flushRaf() {{
  let guard = 0;
  while (rafQueue.length && guard++ < 10) {{
    const batch = rafQueue.splice(0, rafQueue.length);
    for (const fn of batch) fn();
  }}
}}

const PAD_TOP = 14;
const PAD_BOTTOM = 36;
const GAP = 14;
const VIEWER_TOP = 40;

function makeClassList(initial = []) {{
  const s = new Set(initial);
  return {{
    add: (c) => s.add(c),
    remove: (c) => s.delete(c),
    toggle: (c, force) => {{
      if (force === undefined) {{ if (s.has(c)) s.delete(c); else s.add(c); }}
      else if (force) s.add(c); else s.delete(c);
    }},
    contains: (c) => s.has(c),
  }};
}}

function makeCardEl() {{
  const props = new Map();
  const card = {{
    className: '',
    dataset: {{}},
    children: [],
    style: {{
      width: '',
      aspectRatio: '',
      setProperty: (k, v) => props.set(k, v),
      getPropertyValue: (k) => props.get(k) || '',
    }},
    appendChild(ch) {{ this.children.push(ch); return ch; }},
    addEventListener() {{}},
    get offsetWidth() {{
      if (viewer._hidden) return 0;
      return parseFloat(this.style.width) || 0;
    }},
    get offsetHeight() {{
      if (viewer._hidden) return 0;
      const w = parseFloat(this.style.width) || 0;
      const pw = Number(this.dataset.pw) || 612;
      const ph = Number(this.dataset.ph) || 792;
      return w * (ph / pw);
    }},
    getBoundingClientRect() {{
      if (viewer._hidden) return {{ top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }};
      const cards = viewerInner.children;
      let y = PAD_TOP;
      for (const c of cards) {{
        const h = c.offsetHeight;
        if (c === this) {{
          const top = VIEWER_TOP + y - viewer.scrollTop;
          const w = c.offsetWidth;
          return {{ top, bottom: top + h, left: 16, right: 16 + w, width: w, height: h }};
        }}
        y += h + GAP;
      }}
      return {{ top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }};
    }},
  }};
  return card;
}}

const viewerInner = {{
  children: [],
  replaceChildren(frag) {{
    this.children = Array.isArray(frag.children) ? [...frag.children] : [frag];
    viewer._clampScroll();
  }},
  appendChild(el) {{
    if (Array.isArray(el.children) && el._isFrag) this.children.push(...el.children);
    else this.children.push(el);
    viewer._clampScroll();
  }},
}};

const viewer = {{
  _w: 760,
  _h: 700,
  _hidden: false,
  _collapsedH: false,
  _scrollTop: 0,
  _scrollLeft: 0,
  get clientWidth() {{ return this._hidden ? 0 : this._w; }},
  get clientHeight() {{ return (this._hidden || this._collapsedH) ? 0 : this._h; }},
  get scrollHeight() {{
    if (this._hidden) return 0;
    const cards = viewerInner.children;
    if (!cards.length) return PAD_TOP + PAD_BOTTOM;
    let total = PAD_TOP + PAD_BOTTOM + Math.max(0, cards.length - 1) * GAP;
    for (const c of cards) total += c.offsetHeight;
    return Math.round(total);
  }},
  get scrollWidth() {{
    if (this._hidden) return 0;
    const cards = viewerInner.children;
    let maxW = this._w;
    for (const c of cards) maxW = Math.max(maxW, (parseFloat(c.style.width) || 0) + 32);
    return Math.round(maxW);
  }},
  get scrollTop() {{ return this._scrollTop; }},
  set scrollTop(v) {{
    const maxY = Math.max(0, this.scrollHeight - this.clientHeight);
    this._scrollTop = Math.max(0, Math.min(maxY, Number(v) || 0));
  }},
  get scrollLeft() {{ return this._scrollLeft; }},
  set scrollLeft(v) {{
    const maxX = Math.max(0, this.scrollWidth - this.clientWidth);
    this._scrollLeft = Math.max(0, Math.min(maxX, Number(v) || 0));
  }},
  _clampScroll() {{
    this.scrollTop = this._scrollTop;
    this.scrollLeft = this._scrollLeft;
  }},
  getBoundingClientRect() {{
    if (this._hidden) return {{ top: 0, bottom: 0, left: 0, right: 0, width: 0, height: 0 }};
    const h = this._collapsedH ? 0 : this._h;
    return {{ top: VIEWER_TOP, bottom: VIEWER_TOP + h, left: 0, right: this._w, width: this._w, height: h }};
  }},
  querySelectorAll(sel) {{
    if (sel === '.page-card') return viewerInner.children;
    return [];
  }},
  querySelector(sel) {{
    if (sel === '.page-card') return viewerInner.children[0] || null;
    const m = sel.match(/^\.page-card\[data-page="(\d+)"\]$/);
    if (m) return viewerInner.children.find(c => c.dataset.page === m[1]) || null;
    return null;
  }},
}};

const zoomLabel = {{ textContent: '适应' }};
const fitBtn = {{ classList: makeClassList(['active']) }};
const pageInput = {{ value: 1, max: 10 }};
const pageCountEl = {{ textContent: '0' }};
const updatedAt = {{ textContent: '' }};
const liveDot = {{ classList: makeClassList() }};
const diffPdfBanner = {{ classList: makeClassList() }};
const diffPdfBannerText = {{ textContent: '' }};
const publishSharedPdfBtn = {{ style: {{ display: 'none' }} }};
const cleanCacheRecompileBtn = {{ style: {{ display: 'none' }} }};
const exitDiffPdfBtn = {{ textContent: '' }};
const emptyGuide = {{ classList: makeClassList() }};
const hoverPill = {{ style: {{ display: 'none' }} }};
let openPayloadSeq = 0;
let recentPapers = [];
let currentZhPath = '';
let metaAbortCtrl = null, zhAbortCtrl = null;
let projectFilesData = null;
let projectSymbols = {{ citations: [], labels: [], macros: [], figures: [] }};
let currentTexErrorLines = new Set();
let lastCompileDiag = {{ diagnostics: [], logTail: '', tab: 'all', open: false }};
let inlineCardEdit = null, commentsData = null, historyData = null, venueRefsData = null;
let vrSearchResults = [];
const vrSearchSelectedIds = new Set();
let texConflictPending = false, activeTexItemId = null, activeTexRange = null;
let selectedZhId = null, activeSent = null, hoverSent = null;
let hoveredPdfLink = null, hoveredItemId = null, hoveredPage = null;
let jumpHistory = [];
const itemById = {{}};
const projectPickerState = {{ activeProjectName: '', activeProjectRoot: '' }};

const document = {{
  activeElement: null,
  querySelectorAll(sel) {{ return viewer.querySelectorAll(sel); }},
  createDocumentFragment() {{
    return {{ _isFrag: true, children: [], appendChild(el) {{ this.children.push(el); return el; }} }};
  }},
  createElement(tag) {{
    if (tag === 'div') return makeCardEl();
    return {{ tag, style: {{}}, dataset: {{}}, appendChild() {{}}, addEventListener() {{}} }};
  }},
}};

function applyLayoutState() {{}}
function suppressAutoFollowBriefly() {{}}
function attachPageInteraction() {{}}
function renderPdfOverlays() {{}}
function loadTextLayer() {{}}
function revokeAllBlobUrls() {{}}
function updateOpenTexButton() {{}}
function indexMetaLinks() {{}}
function syncFileDropdown() {{}}
function showToast() {{}}
function loadGitStatus() {{}}
function loadComments() {{}}
function loadVenueRefs() {{}}
function isTexPaneVisible() {{ return false; }}
function loadProjectFiles() {{}}
function ensureMcpPageLoaded() {{}}
function highlightZhCards() {{}}
function loadTex() {{}}
function loadMeta() {{}}
function loadZh() {{}}
function applyLoadedZh() {{}}
function updateProjectSwitchBtnLabel() {{}}
function showEmptyGuide() {{}}
function hideEmptyGuide() {{}}
function closeAssetPreview() {{}}
function closeTexAutocomplete() {{}}
function closeVenueRefsModal() {{}}
function clearPickedItems() {{}}
function closeReviewComposer() {{}}
function updateBackJumpBtn() {{}}
function hideSelectionActionBar() {{}}
function scrollChildIntoContainer(container, child) {{
  const top = (child.getBoundingClientRect().top - container.getBoundingClientRect().top) + container.scrollTop;
  container.scrollTop = Math.max(0, Math.round(top));
}}

{fn_block}

function makeMeta(mtime, pages = 10) {{
  return {{
    file: 'paper.pdf',
    pdf_path: '/tmp/paper.pdf',
    paper_dir: '/tmp',
    files: ['paper.pdf'],
    page_count: pages,
    mtime,
    mtime_str: '12:00:0' + mtime,
    pages: Array.from({{ length: pages }}, () => ({{ w: 612, h: 792 }})),
  }};
}}

function expectedScrollTopFor(page, relY) {{
  const c = viewer.querySelector(`.page-card[data-page="${{page}}"]`);
  const cardTop = (c.getBoundingClientRect().top - viewer.getBoundingClientRect().top) + viewer.scrollTop;
  return Math.max(0, Math.round(cardTop + relY * c.offsetHeight));
}}

function assertClose(actual, expected, tol, label) {{
  if (Math.abs(actual - expected) > tol) {{
    throw new Error(`${{label}}: expected ${{expected}} ±${{tol}}, got ${{actual}}`);
  }}
}}

// ---- Test A: Hidden/collapsed reload in fit mode MUST NOT shrink to 240px and MUST restore exact page+offset on reveal ----
applyLoadedMeta(makeMeta(1), false, false, fileSwitchEpoch);
flushRaf();
const initialW = parseFloat(viewerInner.children[0].style.width);
assertClose(initialW, 724, 0, 'Initial fit width');

// Scroll to Page 6, relY = 0.45
const targetTopA = expectedScrollTopFor(6, 0.45);
viewer.scrollTop = targetTopA;
updateCurrentPageOnScroll();
if (currentPage !== 6) throw new Error('Expected currentPage=6, got ' + currentPage);

// Hide/collapse viewer (e.g. switched away from Sidecar tab)
viewer._hidden = true;
viewer._clampScroll(); // browser clamps scrollTop to 0 when hidden!
updateCurrentPageOnScroll(); // spurious scroll event during collapse must NOT reset currentPage
if (currentPage !== 6) throw new Error('Hidden scroll event clobbered currentPage: ' + currentPage);

// Recompile PDF while hidden
applyLoadedMeta(makeMeta(2), true, true, fileSwitchEpoch);
flushRaf();
const hiddenCardW = parseFloat(viewerInner.children[0].style.width);
if (hiddenCardW < 700) {{
  throw new Error(`Hidden reload shrank page width to ${{hiddenCardW}}px (expected 724px, never 240px)!`);
}}
if (zoomLabel.textContent !== '适应' || !fitBtn.classList.contains('active')) {{
  throw new Error('Fit toolbar state corrupted during hidden reload');
}}
if (!pendingViewportRestore) {{
  throw new Error('Expected pendingViewportRestore to be queued while viewer is hidden');
}}

// Reveal viewer at a NEW wider size (880px)
viewer._hidden = false;
viewer._w = 880;
syncViewportAfterLayoutChange();
flushRaf();
const revealedW = parseFloat(viewerInner.children[0].style.width);
assertClose(revealedW, 844, 0, 'Revealed fit width for 880px viewer');
const expectedAfterReveal = expectedScrollTopFor(6, 0.45);
assertClose(viewer.scrollTop, expectedAfterReveal, 2, 'Reading position restored after hidden reload + width change');
if (currentPage !== 6 || viewer.scrollLeft !== 0) {{
  throw new Error(`Expected page=6 scrollLeft=0 after reveal, got page=${{currentPage}} left=${{viewer.scrollLeft}}`);
}}

// ---- Test B: Visible reload where container width changes asynchronously before rAF (e.g. scrollbar settles) ----
viewer._w = 760;
applyZoom({{ preserveScroll: true, skipIfHidden: true }});
viewer.scrollTop = expectedScrollTopFor(7, 0.60);
updateCurrentPageOnScroll();
applyLoadedMeta(makeMeta(3), true, true, fileSwitchEpoch);
// Simulate scrollbar appearing before rAF fires
viewer._w = 745;
flushRaf();
assertClose(parseFloat(viewerInner.children[0].style.width), 709, 0, 'Post-rAF fit width after scrollbar');
assertClose(viewer.scrollTop, expectedScrollTopFor(7, 0.60), 2, 'Post-rAF reading position after width change');

// ---- Test C: Manual zoom (145%, horizontal pan scrollLeft=180) survives reload ----
zoomMode = 'manual';
zoomScale = 1.45;
applyZoom();
viewer.scrollTop = expectedScrollTopFor(5, 0.55);
viewer.scrollLeft = 180;
updateCurrentPageOnScroll();
applyLoadedMeta(makeMeta(4), true, true, fileSwitchEpoch);
flushRaf();
assertClose(parseFloat(viewerInner.children[0].style.width), Math.round(760 * 1.45), 0, 'Manual zoom width preserved');
if (zoomLabel.textContent !== '145%' || fitBtn.classList.contains('active')) {{
  throw new Error(`Manual zoom UI corrupted: label=${{zoomLabel.textContent}} active=${{fitBtn.classList.contains('active')}}`);
}}
assertClose(viewer.scrollTop, expectedScrollTopFor(5, 0.55), 2, 'Manual zoom vertical position preserved');
assertClose(viewer.scrollLeft, 180, 2, 'Manual zoom horizontal pan preserved');

// ---- Test D: forceRebuild=true (manual reload button) rebuilds even with same mtime while preserving zoom+scroll ----
const prevCardRef = viewerInner.children[0];
applyLoadedMeta(makeMeta(4), true, false, fileSwitchEpoch, true);
flushRaf();
if (viewerInner.children[0] === prevCardRef) {{
  throw new Error('forceRebuild=true did not rebuild DOM cards');
}}
assertClose(parseFloat(viewerInner.children[0].style.width), Math.round(760 * 1.45), 0, 'forceRebuild preserved manual zoom width');
assertClose(viewer.scrollTop, expectedScrollTopFor(5, 0.55), 2, 'forceRebuild preserved reading position');

// ---- Test E: applyZoom({{preserveScroll: true}}) preserves reading position during window/splitter resize ----
zoomMode = 'fit';
viewer._w = 760;
applyZoom({{ preserveScroll: true, skipIfHidden: true }});
viewer.scrollTop = expectedScrollTopFor(8, 0.35);
updateCurrentPageOnScroll();
viewer._w = 920;
applyZoom({{ preserveScroll: true, skipIfHidden: true }});
assertClose(parseFloat(viewerInner.children[0].style.width), 884, 0, 'Resize fit width');
assertClose(viewer.scrollTop, expectedScrollTopFor(8, 0.35), 2, 'Reading position preserved across resize');

// ---- Test F: Cold start while hidden (empty DOM, lastValidViewerWidth=0) recovers to fitted width on first reveal ----
viewerInner.children = [];
lastValidViewerWidth = 0;
lastAppliedPageWidth = 0;
lastKnownViewportAnchor = null;
pendingViewportRestore = null;
viewer._hidden = true;
viewer._w = 780;
applyLoadedMeta(makeMeta(5), false, false, fileSwitchEpoch);
flushRaf();
if (parseFloat(viewerInner.children[0].style.width) !== 240) {{
  throw new Error('Expected cold-start hidden fallback 240px before any width is known');
}}
viewer._hidden = false;
syncViewportAfterLayoutChange();
flushRaf();
assertClose(parseFloat(viewerInner.children[0].style.width), 744, 0, 'Cold-start hidden cards refitted on first reveal');

// ---- Test G: Explicit user navigation cancels stale pendingViewportRestore ----
viewer.scrollTop = expectedScrollTopFor(6, 0.5);
updateCurrentPageOnScroll();
viewer._hidden = true;
applyLoadedMeta(makeMeta(6), true, true, fileSwitchEpoch);
if (!pendingViewportRestore) throw new Error('Expected pendingViewportRestore');
viewerScrollLockSeq += 1; // user explicitly navigated
viewer._hidden = false;
if (flushPendingViewportRestore()) {{
  throw new Error('Stale pendingViewportRestore should have been cancelled by viewerScrollLockSeq');
}}

// ---- Test H: Two-call applyOpenPaperPayload hydrates ui_state once and does NOT clobber live manual zoom ----
hasHydratedUiState = false;
await applyOpenPaperPayload({{
  has_paper: true,
  pdf_path: '/tmp/paper.pdf',
  file: 'paper.pdf',
  ui_state: {{ zoomMode: 'fit', zoomScale: 1.0 }},
  meta: makeMeta(7),
  zh: {{ items: [] }},
}});
flushRaf();
if (!hasHydratedUiState || zoomMode !== 'fit') throw new Error('Initial applyOpenPaperPayload did not hydrate ui_state');
// User manually zooms to 155%
zoomMode = 'manual';
zoomScale = 1.55;
applyZoom();
// Same-paper background reload carrying stale ui_state must NOT reset manual 155% zoom
await applyOpenPaperPayload({{
  has_paper: true,
  pdf_path: '/tmp/paper.pdf',
  file: 'paper.pdf',
  ui_state: {{ zoomMode: 'fit', zoomScale: 1.0 }},
  meta: makeMeta(8),
  zh: {{ items: [] }},
}});
flushRaf();
if (zoomMode !== 'manual' || Math.abs(zoomScale - 1.55) > 1e-6) {{
  throw new Error(`Same-paper applyOpenPaperPayload clobbered live zoom: ${{zoomMode}} ${{zoomScale}}`);
}}

// A delayed host switch must not erase edits made after requesting another paper.
const fileSelect = {{ value: 'another.pdf' }};
for (const mode of ['source','card','saving','compiling']) {{
  texDirty = mode === 'source';
  inlineCardEdit = mode === 'card' ? {{dirty:true}} : null;
  texSaving = mode === 'saving';
  texCompiling = mode === 'compiling';
  await applyOpenPaperPayload({{pdf_path:'/tmp/another.pdf',file:'another.pdf'}});
  if (currentFile !== 'paper.pdf' || fileSelect.value !== 'paper.pdf' || !hasPendingPaperEdits()) {{
    throw new Error('Switched away while editing ' + mode);
  }}
}}
texDirty = texSaving = texCompiling = false;
inlineCardEdit = null;

// ---- Test I: Hidden reload -> reveal at different width in MANUAL zoom preserves relX * maxScrollX ----
viewer._w = 760;
viewer._hidden = false;
zoomMode = 'manual';
zoomScale = 1.5;
applyZoom();
const maxXBefore = Math.max(0, viewer.scrollWidth - viewer.clientWidth);
const targetRelX = 0.6;
viewer.scrollTop = expectedScrollTopFor(6, 0.4);
viewer.scrollLeft = Math.round(targetRelX * maxXBefore);
updateCurrentPageOnScroll();
viewer._hidden = true;
viewer._clampScroll();
applyLoadedMeta(makeMeta(9), true, true, fileSwitchEpoch);
viewer._hidden = false;
viewer._w = 900;
syncViewportAfterLayoutChange();
flushRaf();
const maxXAfter = Math.max(0, viewer.scrollWidth - viewer.clientWidth);
assertClose(parseFloat(viewerInner.children[0].style.width), Math.round(760 * 1.5), 0, 'Hidden manual zoom width');
assertClose(viewer.scrollTop, expectedScrollTopFor(6, 0.4), 2, 'Hidden manual zoom vertical restore');
assertClose(viewer.scrollLeft, Math.round(targetRelX * maxXAfter), 2, 'Hidden manual zoom relX horizontal restore');

// ---- Test J: Vertical collapse (clientWidth >= 120, clientHeight === 0) must NOT clobber fit width or scroll ----
zoomMode = 'fit';
viewer._w = 760;
viewer._collapsedH = false;
applyZoom({{ preserveScroll: true, skipIfHidden: true }});
viewer.scrollTop = expectedScrollTopFor(5, 0.3);
updateCurrentPageOnScroll();
viewer._collapsedH = true;
viewer._w = 400; // width changed while vertically collapsed!
const changedWhileCollapsed = applyZoom({{ preserveScroll: true, skipIfHidden: true }});
if (changedWhileCollapsed) throw new Error('applyZoom(skipIfHidden) must skip when vertically collapsed (clientHeight===0)');
if (parseFloat(viewerInner.children[0].style.width) !== 724) {{
  throw new Error('Vertically collapsed applyZoom mutated card width');
}}
viewer._collapsedH = false;
viewer._w = 760;

// ---- Test K: flushPendingViewportRestore re-queues pending if viewer re-hides before rAF fires ----
viewer.scrollTop = expectedScrollTopFor(7, 0.5);
updateCurrentPageOnScroll();
viewer._hidden = true;
applyLoadedMeta(makeMeta(10), true, true, fileSwitchEpoch);
viewer._hidden = false;
syncViewportAfterLayoutChange();
// Re-hide BEFORE rAF fires!
viewer._hidden = true;
flushRaf();
if (!pendingViewportRestore) {{
  throw new Error('flushPendingViewportRestore dropped pending when viewer re-hid before rAF');
}}
viewer._hidden = false;
syncViewportAfterLayoutChange();
flushRaf();
assertClose(viewer.scrollTop, expectedScrollTopFor(7, 0.5), 2, 'Re-queued pendingViewportRestore recovered on next reveal');

// ---- Test L: Real jumpToPage + updateCurrentPageOnScroll cancels stale pendingViewportRestore & updates anchor ----
viewer.scrollTop = expectedScrollTopFor(4, 0.25);
updateCurrentPageOnScroll();
viewer._hidden = true;
applyLoadedMeta(makeMeta(11), true, true, fileSwitchEpoch);
if (!pendingViewportRestore) throw new Error('Expected pendingViewportRestore during hidden reload');
viewer._hidden = false;
jumpToPage(8);
if (pendingViewportRestore !== null) throw new Error('Visible jumpToPage must clear pendingViewportRestore');
updateCurrentPageOnScroll();
if (!lastKnownViewportAnchor || lastKnownViewportAnchor.page !== 8) {{
  throw new Error('updateCurrentPageOnScroll failed to update lastKnownViewportAnchor after jumpToPage: ' + JSON.stringify(lastKnownViewportAnchor));
}}
// Also: hidden jumpToPage(3) followed by a hidden PDF reload MUST preserve page 3 on reveal!
viewer._hidden = true;
jumpToPage(3);
if (!pendingViewportRestore || pendingViewportRestore.anchor.page !== 3 || !lastKnownViewportAnchor || lastKnownViewportAnchor.page !== 3) {{
  throw new Error('Hidden jumpToPage must queue reveal restore and update lastKnownViewportAnchor to page 3');
}}
applyLoadedMeta(makeMeta(115), true, true, fileSwitchEpoch);
viewer._hidden = false;
syncViewportAfterLayoutChange();
flushRaf();
if (currentPage !== 3) throw new Error('Hidden jumpToPage + hidden reload did not land on page 3 on reveal, got ' + currentPage);

// ---- Test M: User scroll/pan gesture (cancelPendingViewportRestore) cancels in-flight rAF snap-back ----
viewer.scrollTop = expectedScrollTopFor(4, 0.5);
updateCurrentPageOnScroll();
applyLoadedMeta(makeMeta(12), true, true, fileSwitchEpoch);
// Before rAF fires, user manually scrolls to page 9
cancelPendingViewportRestore();
const userTop = expectedScrollTopFor(9, 0.2);
viewer.scrollTop = userTop;
updateCurrentPageOnScroll();
flushRaf();
assertClose(viewer.scrollTop, userTop, 2, 'Stale reload rAF snapped user back after manual scroll');

// ---- Test N: Page count shrinking after recompile (Page 9 of 10 -> 5 pages) clamps cleanly to Page 5 ----
viewer.scrollTop = expectedScrollTopFor(9, 0.6);
updateCurrentPageOnScroll();
applyLoadedMeta(makeMeta(13, 5), true, true, fileSwitchEpoch);
flushRaf();
if (currentPage !== 5 || viewerInner.children.length !== 5) {{
  throw new Error(`Expected clamped page 5 after shrink, got page=${{currentPage}} cards=${{viewerInner.children.length}}`);
}}

// ---- Test O: enterDiffPdfMode + exitDiffPdfMode preserves zoom/reading position & guards null/Infinity dims ----
viewer.scrollTop = expectedScrollTopFor(4, 0.45);
updateCurrentPageOnScroll();
const preDiffCard0 = viewerInner.children[0];
enterDiffPdfMode({{
  ok: true,
  diff_id: 'd1',
  rev_a: 'HEAD~1',
  rev_b: 'WORKTREE',
  page_count: 5,
  pages: [null, {{ w: Infinity, h: -5 }}, {{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}, {{ w: 612, h: 792 }}],
}});
flushRaf();
if (!diffPdfState || !diffPdfState.active) {{
  throw new Error('enterDiffPdfMode did not activate diffPdfState');
}}
if (viewerInner.children[0] === preDiffCard0) {{
  throw new Error('enterDiffPdfMode did not rebuild DOM cards');
}}
if (viewerInner.children[0].dataset.pw !== '612' || viewerInner.children[1].dataset.pw !== '612' || viewerInner.children[1].dataset.ph !== '792') {{
  throw new Error('enterDiffPdfMode failed null/Infinity dimension guard');
}}
assertClose(viewer.scrollTop, expectedScrollTopFor(4, 0.45), 2, 'enterDiffPdfMode preserved scroll');
exitDiffPdfMode();
flushRaf();
if (diffPdfState !== null) {{
  throw new Error('exitDiffPdfMode did not clear diffPdfState');
}}
assertClose(viewer.scrollTop, expectedScrollTopFor(4, 0.45), 2, 'exitDiffPdfMode preserved scroll');

console.log('RELOAD_ZOOM_SCROLL_OK');
""",
                encoding="utf-8",
            )
            res = subprocess.run([node_bin, str(harness)], capture_output=True, text=True, timeout=20)
            self.assertEqual(res.returncode, 0, f"Reload zoom/scroll test failed:\n{res.stdout}\n{res.stderr}")
            self.assertIn("RELOAD_ZOOM_SCROLL_OK", res.stdout)

        # Verify structural guards in applyOpenPaperPayload, ResizeObserver, visibilitychange, wheel/pan, and reloadBtn
        open_body = extract_fn("async function applyOpenPaperPayload(")
        self.assertIn("if (sc.ui_state && !hasHydratedUiState)", open_body)
        self.assertIn("if (!isViewerLayoutVisible()) return;", html)
        self.assertIn("if (flushPendingViewportRestore())", html)
        self.assertIn("const needsFitSync = zoomMode === 'fit' && cardsNeedZoomSync();", html)
        self.assertIn("syncViewportAfterLayoutChange();", html)
        self.assertIn("loadMeta(hasActiveMeta, false, true);", html)
        self.assertIn("function cancelPendingViewportRestore()", html)
        self.assertIn("if (st.ui_state && !hasHydratedUiState) hydrateUiState(st.ui_state);", html)
        self.assertIn("viewer.addEventListener('touchstart'", html)


if __name__ == "__main__":
    unittest.main(verbosity=2)
