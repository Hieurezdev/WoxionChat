import os

from dataclasses import dataclass
from typing import Dict, Any, List
from django.conf import settings
from agenticRAG.config import get_settings
from . import vision_ocr
from .extractors import IMAGE_EXTENSIONS, LOCAL_EXTRACTORS, SUPPORTED_EXTENSIONS
from .models import AdminOCRResult, OCRResultFactory, UploadedFile, UserOCRResult
from accounts.models import User
from SemanticChunking.models import AdminDocumentChunking, UserDocumentChunking
from SemanticChunking.services import index_document
from mistralai import Mistral
from mistralai import DocumentURLChunk
import logging

import asyncio

logger = logging.getLogger(__name__)

MISTRAL_OCR_MODEL = "mistral-ocr-latest"


def _join_pages(pages: List[str]) -> str:
    """The chunker reads the "## Trang N" lines to keep the page of each passage."""
    return "\n\n".join(f"## Trang {number}\n\n{text}" for number, text in enumerate(pages, start=1) if text.strip())


@dataclass(frozen=True)
class FileOverview:
    file: UploadedFile
    status: str  # "uploaded" | "processing" | "ready" (searchable in chat) | "failed"
    chunk_count: int
    error: str


class FileUploadService:
    
    @staticmethod
    def upload_file(user: User, title: str, file_obj) -> UploadedFile:
        try:
            validation_result = FileUploadService._validate_file(file_obj)
            if not validation_result['is_valid']:
                logger.error(f"File validation failed: {validation_result['errors']}")
                raise ValueError('; '.join(validation_result['errors']))
            if not title or not title.strip():
                title = FileUploadService._generate_title_from_filename(file_obj.name)

            uploaded_file = UploadedFile(title=title.strip())
            uploaded_file.set_uploader(user)
            uploaded_file.file.put(file_obj, filename=file_obj.name)
  
            # Save to database
            logger.info("Starting database save...")
            uploaded_file.save()

            try:
                OCRProcessingService.Processing_with_mistral(uploaded_file, settings.MISTRAL_API_KEY)
            except Exception as e:
                # Already stored as the "failed" status of the file, with the reason.
                logger.warning(f"OCR processing failed for file {uploaded_file.id}: {e}")
            
            return uploaded_file
            
        except Exception as e:
            logger.error(f"Error uploading file: {e}")
            raise
    
    @staticmethod
    def delete_file(uploaded_file: UploadedFile):
        try:
            file_id = uploaded_file.id
            # Remove the chunks first, otherwise chat keeps answering from a deleted file.
            for model in (AdminDocumentChunking, UserDocumentChunking):
                model.objects(source_file=str(file_id)).delete()
            uploaded_file.delete()
            logger.info(f"File deleted successfully: {file_id}")
        except Exception as e:
            logger.error(f"Error deleting file {uploaded_file.id}: {e}")
            raise
    
    @staticmethod
    def _validate_file(file_obj) -> Dict[str, Any]:
        errors = []
        warnings = []
        
        MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB
        
        # Check extension
        if hasattr(file_obj, 'name') and file_obj.name:
            ext = os.path.splitext(file_obj.name)[1].lower()
            if ext not in SUPPORTED_EXTENSIONS:
                errors.append(
                    f"Chưa đọc được định dạng '{ext}'. Hãy lưu lại thành PDF hoặc định dạng Office mới "
                    "(.docx, .xlsx, .pptx)."
                )
        else:
            errors.append("Invalid filename")
        
        # Check file size
        if hasattr(file_obj, 'size') and file_obj.size:
            if file_obj.size > MAX_FILE_SIZE:
                errors.append(f"File too large: {file_obj.size:,} bytes")
        else:
            errors.append("Cannot determine file size")
        
        return {
            'is_valid': len(errors) == 0,
            'errors': errors,
            'warnings': warnings
        }
    
    @staticmethod
    def _generate_title_from_filename(filename: str) -> str:
        if not filename:
            return "Untitled Document"
        
        name_without_ext = os.path.splitext(filename)[0]
        title = name_without_ext.replace('_', ' ').replace('-', ' ')
        title = ' '.join(word.capitalize() for word in title.split())
        return title[:100] + "..." if len(title) > 100 else title
    
    @staticmethod
    def get_user_files(user: User, limit: int = None) -> List[UploadedFile]:
        queryset = UploadedFile.objects(uploader_id=str(user.id)).order_by('-uploaded_at')
        if limit:
            queryset = queryset[:limit]
        return list(queryset)

    @staticmethod
    def describe_files(files: List[UploadedFile]) -> List[FileOverview]:
        """Add the processing status and chunk count to files, with a fixed number of queries."""
        file_ids = [str(uploaded_file.id) for uploaded_file in files]
        results = []
        chunk_counts: Dict[str, int] = {}
        for ocr_model, chunk_model in (
            (AdminOCRResult, AdminDocumentChunking),
            (UserOCRResult, UserDocumentChunking),
        ):
            results += ocr_model.objects(source_file__in=file_ids).only(
                'source_file', 'status', 'error_message', 'created_at'
            )
            for row in chunk_model.objects.aggregate([
                {'$match': {'source_file': {'$in': file_ids}}},
                {'$group': {'_id': '$source_file', 'count': {'$sum': 1}}},
            ]):
                chunk_counts[row['_id']] = chunk_counts.get(row['_id'], 0) + row['count']
        latest = {result.source_file: result for result in sorted(results, key=lambda r: r.created_at)}

        overviews = []
        for uploaded_file, file_id in zip(files, file_ids):
            result = latest.get(file_id)
            chunk_count = chunk_counts.get(file_id, 0)
            status = 'uploaded'
            if result and result.status in ('processing', 'failed'):
                status = result.status
            elif chunk_count:
                status = 'ready'
            overviews.append(FileOverview(
                file=uploaded_file,
                status=status,
                chunk_count=chunk_count,
                error=(result.error_message or '') if status == 'failed' else '',
            ))
        return overviews

    @staticmethod
    def count_by_status(overviews: List[FileOverview]) -> Dict[str, int]:
        counts = {'ready': 0, 'processing': 0, 'uploaded': 0, 'failed': 0}
        for overview in overviews:
            counts[overview.status] += 1
        return counts

class OCRProcessingService:
    """Service xử lý OCR với Mistral AI - PURE STATIC METHODS"""
    @staticmethod
    def Processing_with_mistral(uploaded_file: UploadedFile, mistral_api_key: str):
        """Process OCR with Mistral AI - ✅ UPDATED: Sử dụng OCRResultFactory"""
        logger.info("Processing with mistral ...")
        ocr_result = OCRResultFactory.create_ocr_result(uploaded_file)
        ocr_result.save()
        ocr_result.mark_as_processing()
        
        try:
            # Run async processing in sync context
            result = asyncio.run(OCRProcessingService._process_file_async(uploaded_file, mistral_api_key))
            
            # "completed" means searchable in chat, so index before marking success.
            # The text is stored first: if indexing fails it can be re-indexed without OCR.
            ocr_result.raw_markdown = result.get('markdown_content', '')
            ocr_result.save()
            OCRProcessingService._index_file(uploaded_file, ocr_result.raw_markdown)

            ocr_result.mark_as_success(result_data=result, raw_markdown=ocr_result.raw_markdown)
            
        except Exception as e:
            logger.error(f"Error processing file {uploaded_file.id}: {e}")
            ocr_result.mark_as_failed(str(e))
            raise
        
        return ocr_result

    @staticmethod
    def _index_file(uploaded_file: UploadedFile, markdown_text: str) -> int:
        uploader = uploaded_file.uploader
        if not uploader:
            raise ValueError("Không thể xác định uploader của file")
        return asyncio.run(index_document(
            markdown_text=markdown_text,
            source_file=str(uploaded_file.id),
            title=uploaded_file.title,
            uploader_username=uploader.username,
            role=uploader.role,
        ))

    @staticmethod
    def reindex_file(uploaded_file: UploadedFile) -> int:
        """Rebuild the chunks of a file from its latest stored text, without running OCR again."""
        for model in (AdminOCRResult, UserOCRResult):
            result = model.objects(
                source_file=str(uploaded_file.id), raw_markdown__nin=[None, ""]
            ).order_by('-created_at').first()
            if result:
                chunk_count = OCRProcessingService._index_file(uploaded_file, result.raw_markdown)
                if result.status == 'failed':
                    result.mark_as_success(result_data=result.result_data, raw_markdown=result.raw_markdown)
                return chunk_count
        raise ValueError(f"Tài liệu '{uploaded_file.title}' chưa có nội dung OCR để xử lý.")

    @staticmethod
    async def _process_file_async(uploaded_file: UploadedFile, mistral_api_key: str) -> Dict[str, Any]:
        """Turn a file into Markdown with the reader that suits its format."""
        content = uploaded_file.file.read()
        extension = uploaded_file.extension.lower()
        if extension in LOCAL_EXTRACTORS:
            markdown, model = LOCAL_EXTRACTORS[extension](content), "none"
        elif extension in IMAGE_EXTENSIONS:
            markdown, model = _join_pages(vision_ocr.read_image(content)), get_settings().PROXY_MODEL
        elif extension == ".pdf":
            markdown, model = OCRProcessingService._read_pdf(content, uploaded_file.filename, mistral_api_key)
        else:
            raise ValueError(f"Unsupported file type: {extension}")

        if not markdown.strip():
            raise ValueError("Không tìm thấy nội dung chữ trong tệp.")
        return {
            "file_type": "image" if extension in IMAGE_EXTENSIONS else extension.lstrip("."),
            "filename": uploaded_file.filename,
            "markdown_content": markdown,
            "structured_content": {"processing_model": model},
        }

    @staticmethod
    def _read_pdf(content: bytes, filename: str, mistral_api_key: str) -> tuple[str, str]:
        """OCR a PDF; return its Markdown and the model that read it."""
        if vision_ocr.count_pdf_pages(content) <= vision_ocr.MAX_PAGES:
            return _join_pages(vision_ocr.read_pdf(content)), get_settings().PROXY_MODEL
        if not mistral_api_key:
            raise ValueError(f"PDF trên {vision_ocr.MAX_PAGES} trang cần MISTRAL_API_KEY. Hãy tách tệp.")
        # One request reads up to 1,000 pages, but the service is paid and outside the company.
        return _join_pages(OCRProcessingService._mistral_ocr(content, filename, mistral_api_key)), MISTRAL_OCR_MODEL

    @staticmethod
    def _mistral_ocr(content: bytes, filename: str, mistral_api_key: str) -> List[str]:
        """Markdown of each page."""
        client = Mistral(api_key=mistral_api_key)
        uploaded = client.files.upload(file={"file_name": filename, "content": content}, purpose="ocr")
        try:
            signed_url = client.files.get_signed_url(file_id=uploaded.id, expiry=1)
            response = client.ocr.process(
                model=MISTRAL_OCR_MODEL, document=DocumentURLChunk(document_url=signed_url.url)
            )
        finally:
            try:
                client.files.delete(file_id=uploaded.id)
            except Exception as error:
                logger.warning(f"Could not delete uploaded file from Mistral: {error}")
        return [page.markdown or "" for page in sorted(response.pages, key=lambda page: page.index)]

    @staticmethod
    def get_processing_status(ocr_result_id: str) -> Dict[str, Any]:
        """Lấy trạng thái OCR - ✅ UPDATED: Tìm trong cả admin_database và user_database"""
        # Try to find in new collections first
        logger.info("Get processing status ...")
        from .models import AdminOCRResult, UserOCRResult, OCRResult
        
        ocr_result = None
        
        # Check admin database
        ocr_result = AdminOCRResult.objects(id=ocr_result_id).first()
        if not ocr_result:
            # Check user database  
            ocr_result = UserOCRResult.objects(id=ocr_result_id).first()
        if not ocr_result:
            # Fallback to legacy collection
            ocr_result = OCRResult.objects(id=ocr_result_id).first()
        
        if not ocr_result:
            raise ValueError(f"OCR result with ID {ocr_result_id} not found")
        
        return {
            "id": str(ocr_result.id),
            "status": ocr_result.status,
            "is_completed": ocr_result.is_completed,
            "is_successful": ocr_result.is_successful,
            "error_message": ocr_result.error_message,
            "created_at": ocr_result.created_at.isoformat() if ocr_result.created_at else None,
            "completed_at": ocr_result.completed_at.isoformat() if ocr_result.completed_at else None,
            "collection": ocr_result._meta.get('collection', 'unknown')  # Add collection info for debugging
        }
