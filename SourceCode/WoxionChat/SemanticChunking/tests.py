from django.test import SimpleTestCase

from .services import split_markdown


class SplitMarkdownTests(SimpleTestCase):
    def test_keeps_table_rows_and_repeats_the_header(self):
        rows = [f"| Mục {i} | {i * 1000} |" for i in range(100)]
        chunks = split_markdown("\n".join(["| Tên | Giá |", "|---|---|", *rows]), max_chars=300)

        self.assertGreater(len(chunks), 1)
        self.assertTrue(all(c.content.startswith("| Tên | Giá |\n|---|---|") for c in chunks))
        text = "\n".join(c.content for c in chunks)
        self.assertTrue(all(row in text for row in rows))

    def test_records_page_and_heading_path(self):
        chunks = split_markdown(
            "## Trang 1\n# Hợp đồng\n## Phí\n" + "Phí là 5%. " * 50 + "\n\n## Trang 2\n## Chấm dứt\nBáo trước 30 ngày."
        )
        self.assertEqual((chunks[0].page, chunks[0].heading), (1, "Hợp đồng > Phí"))
        self.assertEqual((chunks[-1].page, chunks[-1].heading), (2, "Hợp đồng > Chấm dứt"))
        self.assertNotIn("Trang 2", "".join(c.content for c in chunks))

    def test_never_exceeds_the_limit_and_loses_no_word(self):
        words = [f"từ{i}" for i in range(2000)]
        for text in (" ".join(words), "\n".join(words), "| " + " | ".join(words) + " |"):
            chunks = split_markdown(text, max_chars=500)
            self.assertLessEqual(max(len(c.content) for c in chunks), 500)
            found = " ".join(c.content for c in chunks).split()
            self.assertEqual([w for w in found if w != "|"], words)

    def test_empty_document_has_no_chunk(self):
        self.assertEqual(split_markdown("\n\n---\n![img-0.jpeg](img-0.jpeg)\n"), [])
