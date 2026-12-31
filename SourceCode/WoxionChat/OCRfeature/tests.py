from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docx
import openpyxl
from django.test import RequestFactory, SimpleTestCase
from PIL import Image
from pptx import Presentation

from SemanticChunking.services import split_markdown

from . import services, views, vision_ocr
from .extractors import csv_to_markdown, docx_to_markdown, html_to_markdown, pptx_to_markdown, text_to_markdown, xlsx_to_markdown
from .models import AdminOCRResult, OCRResultFactory, UserOCRResult
from .services import FileUploadService


class ExtractDocxTests(SimpleTestCase):
    def test_keeps_headings_and_tables_in_document_order(self):
        document = docx.Document()
        document.add_heading("Bảng giá", level=1)
        table = document.add_table(rows=2, cols=2)
        for cell, text in zip((c for row in table.rows for c in row.cells), ("Tên", "Giá", "A|B", "10")):
            cell.text = text
        document.add_paragraph("Hết")
        buffer = BytesIO()
        document.save(buffer)

        markdown = docx_to_markdown(buffer.getvalue())

        self.assertIn("# Bảng giá", markdown)
        self.assertIn("| Tên | Giá |", markdown)
        self.assertLess(markdown.index("Bảng giá"), markdown.index("| Tên"))
        self.assertLess(markdown.index("10 |"), markdown.index("Hết"))


class DescribeFilesTests(SimpleTestCase):
    def test_ready_requires_chunks_and_the_latest_result_wins(self):
        def result(file_id, status, day, error=""):
            return SimpleNamespace(source_file=file_id, status=status, error_message=error, created_at=datetime(2026, 1, day))

        results = [
            result("retried", "completed", 2), result("retried", "failed", 1, "old"),
            result("no-chunks", "completed", 1), result("broken", "failed", 1, "password"),
        ]
        ocr = MagicMock()
        ocr.objects.return_value.only.return_value = results
        chunks = MagicMock()
        chunks.objects.aggregate.return_value = [{"_id": "retried", "count": 4}]
        empty = MagicMock()
        empty.objects.return_value.only.return_value = []
        empty.objects.aggregate.return_value = []
        files = [SimpleNamespace(id=i) for i in ("retried", "no-chunks", "broken", "new")]

        with patch.multiple(
            services, UserOCRResult=ocr, UserDocumentChunking=chunks, AdminOCRResult=empty, AdminDocumentChunking=empty
        ):
            overviews = FileUploadService.describe_files(files)

        self.assertEqual([o.status for o in overviews], ["ready", "uploaded", "failed", "uploaded"])
        self.assertEqual((overviews[0].chunk_count, overviews[2].error), (4, "password"))


class ExtractorTests(SimpleTestCase):
    def test_xlsx_keeps_intro_lines_merged_labels_and_displayed_values(self):
        workbook = openpyxl.Workbook()
        sheet = workbook.active
        sheet.title = "Doanh thu"
        for row in (["BÁO CÁO"], ["Khu vực", "Cửa hàng", "Tăng", "Ngày"],
                    ["Hà Nội", "Cầu Giấy", 0.125, datetime(2026, 9, 30)], [None, "Đống Đa", 0.1 + 0.2, None]):
            sheet.append(row)
        sheet.merge_cells("A3:A4")
        sheet["C3"].number_format = "0.0%"
        workbook.create_sheet("Trống")
        buffer = BytesIO()
        workbook.save(buffer)

        self.assertEqual(xlsx_to_markdown(buffer.getvalue()), "\n".join([
            "# Doanh thu", "", "BÁO CÁO", "",
            "| Khu vực | Cửa hàng | Tăng | Ngày |", "| --- | --- | --- | --- |",
            "| Hà Nội | Cầu Giấy | 12.5% | 2026-09-30 |", "| Hà Nội | Đống Đa | 0.3 |  |",
        ]))

    def test_pptx_slides_become_pages_with_notes(self):
        presentation = Presentation()
        for title in ("Kế hoạch", "Ngân sách"):
            slide = presentation.slides.add_slide(presentation.slide_layouts[1])
            slide.shapes.title.text = title
            slide.placeholders[1].text = f"Nội dung {title}"
        slide.notes_slide.notes_text_frame.text = "Ghi chú 5 tỷ"
        buffer = BytesIO()
        presentation.save(buffer)

        chunks = split_markdown(pptx_to_markdown(buffer.getvalue()))

        self.assertEqual([(c.page, c.heading) for c in chunks], [(1, "Kế hoạch"), (2, "Ngân sách")])
        self.assertIn("Ghi chú 5 tỷ", chunks[1].content)

    def test_html_keeps_structure_and_drops_scripts(self):
        markdown = html_to_markdown(
            "<h1>Quy <b>định</b></h1><ul><li>Một</li></ul><script>alert(1)</script>"
            "<table><tr><td>A</td><td><table><tr><td>1</td><td>2</td></tr></table></td></tr></table>".encode()
        )
        self.assertIn("# Quy định", markdown)
        self.assertIn("- Một", markdown)
        self.assertIn("| A | 1 2 |", markdown)
        self.assertNotIn("alert", markdown)

    def test_text_encodings_used_by_vietnamese_windows(self):
        self.assertEqual(text_to_markdown("Độc lập".encode("utf-16")), "Độc lập")
        self.assertEqual(text_to_markdown("Cô\u0323ng ho\u0300a".encode("cp1258")), "Cộng hòa")
        self.assertEqual(csv_to_markdown("Tên;Giá\nA;\"1;2\"".encode("utf-8-sig")),
                         "| Tên | Giá |\n| --- | --- |\n| A | 1;2 |")

    def test_broken_office_file_has_a_clear_error(self):
        with self.assertRaisesMessage(ValueError, "mật khẩu"):
            xlsx_to_markdown(b"\xd0\xcf\x11\xe0")


class VisionOcrTests(SimpleTestCase):
    def test_pages_stay_in_order_and_cut_output_is_an_error(self):
        pages = [Image.new("RGB", (10 + i, 10)) for i in range(vision_ocr.PARALLEL_PAGES + 2)]
        with patch.object(vision_ocr, "_read_page", side_effect=lambda session, image: str(image.width)):
            self.assertEqual(vision_ocr._read_pages(iter(pages)), [str(page.width) for page in pages])

        session = MagicMock()
        session.post.return_value.json.return_value = {
            "choices": [{"finish_reason": "length", "message": {"content": "dở"}}]
        }
        with self.assertRaises(ValueError):
            vision_ocr._read_page(session, pages[0])


class FilePageTests(SimpleTestCase):
    def test_results_of_a_file_are_queried_by_file_newest_first(self):
        old, new = SimpleNamespace(created_at=datetime(2026, 1, 1)), SimpleNamespace(created_at=datetime(2026, 1, 2))
        with patch.object(AdminOCRResult, "objects", return_value=[old]) as admin, \
                patch.object(UserOCRResult, "objects", return_value=[new]) as user:
            self.assertEqual(OCRResultFactory.get_results_for_file(SimpleNamespace(id="f1")), [new, old])
        admin.assert_called_once_with(source_file="f1")
        user.assert_called_once_with(source_file="f1")

    def test_a_link_cannot_delete_or_reprocess_a_file(self):
        for view in (views.delete_file, views.process_ocr):
            self.assertEqual(view(RequestFactory().get("/"), "f1").status_code, 405)
