"""Regression cases for bilingual navigation with real PDF geometry and JS handlers."""
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

import pymupdf
import paper_viewer as viewer


class AlignmentTests(unittest.TestCase):
    def test_repeated_anchor_short_sentences_and_sparse_translation(self):
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "repeated.pdf"
            with pymupdf.open() as doc:
                for _ in range(2):
                    doc.new_page().insert_text(
                        (60, 180), "We use GPT. Results improve significantly. This method works well."
                    )
                doc.save(path)
            for page in (2, 1):
                item = dict(id="p", page=page, anchor="We use GPT.", zh="使用GPT。结果明显改善。方法有效。")
                regions, mapping = viewer.build_regions(path, path.stat().st_mtime, 1, [item])
                self.assertEqual([r["page"] for r in regions], [page])
                self.assertEqual(mapping["p"]["zh_to_en"], [[0], [1], [2]])
                self.assertEqual([s["zh"] for s in mapping["p"]["en_sents"]], [[0], [1], [2]])

    def test_manual_map_holes_and_duplicate_ids(self):
        self.assertIsNone(viewer._parse_manual_sent_align([[0], [2]], 2, 3))
        self.assertIsNone(viewer._parse_manual_sent_align([[0.5], [1]], 2, 2))
        items, warnings = viewer._sanitize_zh_items([
            {"id": "A", "sent_map": {"old": True}}, {"id": " A "},
        ])
        self.assertEqual(len(items), 1)
        self.assertNotIn("sent_map", items[0])
        self.assertIn("duplicate", warnings[0])

    @unittest.skipUnless(shutil.which("node"), "requires Node")
    def test_navigation_and_async_edits(self):
        subprocess.run(["node", str(Path(__file__).with_name("alignment.mjs"))], check=True, timeout=15)
