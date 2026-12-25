from datetime import datetime
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import docx
from django.test import SimpleTestCase

from . import services
from .services import FileUploadService, OCRProcessingService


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

        markdown = OCRProcessingService._extract_docx(buffer.getvalue(), "gia.docx")["markdown_content"]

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
