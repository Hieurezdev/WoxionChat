from django.core.management.base import BaseCommand, CommandError

from OCRfeature.models import UploadedFile
from OCRfeature.services import OCRProcessingService


class Command(BaseCommand):
    help = 'Rebuild the search chunks of every uploaded file from its stored OCR text'

    def handle(self, *args, **options):
        failed = 0
        for uploaded_file in UploadedFile.objects:
            try:
                chunk_count = OCRProcessingService.reindex_file(uploaded_file)
            except ValueError as error:
                failed += 1
                self.stderr.write(f"{uploaded_file.id}: {error}")
            else:
                self.stdout.write(f"{uploaded_file.id}: {chunk_count} chunks")
        if failed:
            raise CommandError(f"{failed} file(s) could not be re-indexed")
