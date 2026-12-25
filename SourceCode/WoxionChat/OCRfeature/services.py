import os
import base64

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Any, List
from django.conf import settings
from .models import AdminOCRResult, OCRResultFactory, UploadedFile, UserOCRResult
from accounts.models import User
from SemanticChunking.models import AdminDocumentChunking, UserDocumentChunking
from SemanticChunking.services import index_document
from mistralai.models import OCRResponse
import io
from mistralai import Mistral
from mistralai import DocumentURLChunk
import logging
import re
import docx
from docx.table import Table
from io import BytesIO

import asyncio
import aiohttp

logger = logging.getLogger(__name__)

class MistralAI:
    def __init__(self, mistral_api_key):
        self.api_key = mistral_api_key
        self.mistral_client = Mistral(api_key= mistral_api_key)
    @property
    def chat(self):
        return self.mistral_client.chat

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

            mistral_api_key = getattr(settings, 'MISTRAL_API_KEY', None)
            if mistral_api_key:
                try:
                    OCRProcessingService.Processing_with_mistral(uploaded_file, mistral_api_key)
                    logger.info(f"OCR processing started for file {uploaded_file.id}")
                except Exception as e:
                    logger.warning(f"OCR processing failed for file {uploaded_file.id}: {e}")
            else:
                logger.warning("MISTRAL_API_KEY not found, creating basic OCR task")
                OCRProcessingService.create_ocr_task(uploaded_file)
            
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
        
        ALLOWED_EXTENSIONS = ['.docx', '.pdf', '.png', '.jpg', '.jpeg', '.txt']
        MAX_FILE_SIZE = 50 * 1024 * 1024  # 50MB
        
        # Check extension
        if hasattr(file_obj, 'name') and file_obj.name:
            ext = os.path.splitext(file_obj.name)[1].lower()
            if ext not in ALLOWED_EXTENSIONS:
                errors.append(f"File extension '{ext}' not allowed")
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
    def create_ocr_task(uploaded_file: UploadedFile):
        """Tạo OCR task cho file - ✅ UPDATED: Sử dụng OCRResultFactory"""
        logger.info("Creating ocr task ...")
        ocr_result = OCRResultFactory.create_ocr_result(uploaded_file)
        ocr_result.save()
        return ocr_result
    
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
        logger.info("Process file async ...")
        """Async file processing dispatcher"""
        # Khởi tạo Mistral client
        Misai = MistralAI(mistral_api_key)
        mistral_client = Misai.mistral_client
        
        # Lấy file content từ GridFS
        file_content = uploaded_file.file.read()
        file_extension = uploaded_file.extension.lower()
        filename = uploaded_file.filename
        
        # Xử lý theo loại file với async support
        if file_extension in ['.png', '.jpg', '.jpeg']:
            result = await OCRProcessingService._process_image_with_mistral_async(
                Misai, file_content, filename
            )
        elif file_extension == '.txt':
            result = OCRProcessingService._extract_text(file_content, filename)
        elif file_extension == '.pdf':
            result = await OCRProcessingService._process_pdf_with_mistral_async(
                Misai, file_content, filename
            )
        elif file_extension == '.docx':
            result = OCRProcessingService._extract_docx(file_content, filename)
        else:
            raise ValueError(f"Unsupported file type: {file_extension}")
        
        return result

    @staticmethod
    def _process_docx_with_mistral(mistral_client: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        """Process DOCX file with Mistral AI"""    
        # Create a BytesIO object from file content
        doc_stream = BytesIO(file_content)
        
        # Load the document
        doc = docx.Document(doc_stream)
        
        # Extract text from all paragraphs
        text_content = []
        for paragraph in doc.paragraphs:
            if paragraph.text.strip():
                text_content.append(paragraph.text)
        
        # Extract text from tables
        for table in doc.tables:
            for row in table.rows:
                row_text = []
                for cell in row.cells:
                    if cell.text.strip():
                        row_text.append(cell.text.strip())
                if row_text:
                    text_content.append(" | ".join(row_text))
        
        # Combine all text
        full_text = "\n\n".join(text_content)
        
        if not full_text.strip():
            raise ValueError("No text content found in DOCX file")
        
        # Process with Mistral AI to format as markdown
        ocr_response = mistral_client.chat.complete(
            model="mistral-large-latest",
            messages=[
                {
                    "role": "user",
                    "content": f"Hãy định dạng nội dung DOCX này thành markdown có cấu trúc với tiêu đề, danh sách, bảng và formatting phù hợp. Giữ nguyên toàn bộ nội dung và ngôn ngữ gốc:\n\n{full_text}"
                }
            ],
            max_tokens=4000,
            temperature=0.1
        )
        
        markdown_content = ocr_response.choices[0].message.content if ocr_response and ocr_response.choices else full_text
        
        result = {
            "file_type": "docx",
            "filename": filename,
            "markdown_content": markdown_content,
            "structured_content": {
                "type": "docx_extraction",
                "processing_model": "mistral-large-latest",
                "paragraphs_count": len([p for p in doc.paragraphs if p.text.strip()]),
                "tables_count": len(doc.tables)
            }
        }
        
        return result

        
    
    @staticmethod
    def _process_pdf_with_mistral(mistral_client: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        """Process PDF with Mistral OCR API directly"""
        logger.info("Processing pdf with mistral ...")
        try:
            uploaded_file = mistral_client.mistral_client.files.upload(
                file={
                    "file_name": Path(filename).stem,
                    "content": file_content,
                },
                purpose="ocr",
            )
            logger.info("get uploaded_file for Mistral OCR")
            # Get signed URL for processing
            signed_url = mistral_client.mistral_client.files.get_signed_url(
                file_id=uploaded_file.id, 
                expiry=1
            )
            
            # Process PDF with Mistral OCR
            pdf_response = mistral_client.mistral_client.ocr.process(
                document=DocumentURLChunk(document_url=signed_url.url), 
                model="mistral-large-latest", 
                include_image_base64=False  # Set to False to reduce response size
            )
            
            # Extract markdown content from OCR response
            all_markdowns = []
            for page in pdf_response.pages:
                if page.markdown and page.markdown.strip():
                    all_markdowns.append(page.markdown)
            
            # Combine all pages
            combined_content = f"# PDF: {filename}\n\n" + "\n\n---\n\n".join(all_markdowns)
            
            # Clean up the uploaded file from Mistral
            try:
                mistral_client.mistral_client.files.delete(file_id=uploaded_file.id)
            except Exception as e:
                logger.warning(f"Could not delete uploaded file from Mistral: {e}")
            
            result = {
                "file_type": "pdf",
                "filename": filename,
                "markdown_content": combined_content,
                "structured_content": {
                    "type": "pdf_ocr_mistral_api",
                    "processing_method": "mistral_ocr_api",
                    "pages_processed": len(pdf_response.pages),
                    "processing_model": "mistral-large-latest"
                }
            }
            
            return result
            
        except Exception as e:
            logger.error(f"Error processing PDF with Mistral OCR API: {e}")
            # Fallback to old method if Mistral OCR fails
            return OCRProcessingService._process_pdf_with_mistral_fallback(mistral_client, file_content, filename)
    
    @staticmethod
    def _process_pdf_with_mistral_fallback(mistral_client: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        """Fallback method using pdf2image conversion"""
        logger.info("Process pdf with mistral fallback ...")
        try:
            from pdf2image import convert_from_bytes
            images = convert_from_bytes(file_content, dpi=200, first_page=1, last_page=20)  # Limit to 20 pages
            
            all_content = []
            for i, image in enumerate(images):
                # Convert PIL image to bytes
                img_byte_arr = io.BytesIO()
                image.save(img_byte_arr, format='PNG')
                img_bytes = img_byte_arr.getvalue()
                
                # Process each page as image
                page_result = OCRProcessingService._process_image_with_mistral(
                    mistral_client, img_bytes, f"{filename}_page_{i+1}"
                )
                
                all_content.append(f"## Trang {i+1}\n\n{page_result['markdown_content']}")
            
            combined_content = f"# PDF: {filename}\n\n" + "\n\n---\n\n".join(all_content)
            
            return {
                "file_type": "pdf",
                "filename": filename,
                "markdown_content": combined_content,
                "structured_content": {
                    "type": "pdf_ocr_fallback",
                    "processing_method": "pdf_to_images_fallback",
                    "pages_processed": len(images),
                    "processing_model": "pixtral-12b-2409"
                }
            }
        except Exception as fallback_error:
            logger.error(f"Fallback PDF processing also failed: {fallback_error}")
            raise Exception(f"Both primary and fallback PDF processing failed. Last error: {fallback_error}")

    @staticmethod
    def _process_docx_with_mistral_fallback(mistral_client: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        """Fallback method for DOCX processing when main method fails"""
        try:
            logger.info(f"Using fallback method for DOCX: {filename}")
            
            # Create a BytesIO object from file content
            doc_stream = BytesIO(file_content)
            
            # Load the document
            doc = docx.Document(doc_stream)
            
            # Extract text from all paragraphs
            text_content = []
            for paragraph in doc.paragraphs:
                if paragraph.text.strip():
                    text_content.append(paragraph.text)
            
            # Extract text from tables
            for table in doc.tables:
                for row in table.rows:
                    row_text = []
                    for cell in row.cells:
                        if cell.text.strip():
                            row_text.append(cell.text.strip())
                    if row_text:
                        text_content.append(" | ".join(row_text))
            
            # Combine all text
            full_text = "\n\n".join(text_content)
            
            if not full_text.strip():
                raise ValueError("No text content found in DOCX file")
            
            # Simple fallback: just format the extracted text as basic markdown
            markdown_content = f"# DOCX: {filename}\n\n**Ghi chú:** Tài liệu được xử lý bằng phương pháp fallback (không qua AI formatting).\n\n---\n\n{full_text}"
            
            result = {
                "file_type": "docx",
                "filename": filename,
                "markdown_content": markdown_content,
                "structured_content": {
                    "type": "docx_extraction_fallback",
                    "processing_method": "raw_text_extraction",
                    "processing_model": "none",
                    "paragraphs_count": len([p for p in doc.paragraphs if p.text.strip()]),
                    "tables_count": len(doc.tables),
                    "note": "Processed with fallback method - no AI formatting"
                }
            }
            
            return result
            
        except Exception as fallback_error:
            logger.error(f"Fallback DOCX processing also failed: {fallback_error}")
            raise Exception(f"Both primary and fallback DOCX processing failed. Last error: {fallback_error}")

    @staticmethod
    def _process_image_with_mistral(mistral_client: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        encoded_image = base64.b64encode(file_content).decode('utf-8')
        if filename.lower().endswith('.png'):
            mime_type = "image/png"
        else:
            mime_type = "image/jpeg"
        
        ocr_response = mistral_client.chat.complete(
        model="pixtral-12b-2409",  # ← Đúng model cho vision
        messages=[
            {
                "role": "user",
                "content": [
                    {
                        "type": "text",
                        "text": "Hãy trích xuất tất cả văn bản từ hình ảnh này và định dạng thành markdown có cấu trúc tốt. Bao gồm bảng, tiêu đề và giữ nguyên cấu trúc tài liệu. Nếu văn bản là tiếng Việt thì giữ nguyên tiếng Việt."
                    },
                    {
                        "type": "image_url",
                        "image_url": f"data:{mime_type};base64,{encoded_image}"
                    }
                ]
            }
        ],
        max_tokens=4000,
        temperature=0.1
    )
           
        markdown_content = ocr_response.choices[0].message.content if ocr_response and ocr_response.choices else ''

        result = {
            "file_type": "image",
            "filename": filename,
            "markdown_content": markdown_content,
            "structured_content": {
                "type": "image_ocr",
                "processing_model": "pixtral-12b-2409"
            }
        }
        return result
            

        
    @staticmethod
    def _process_text_with_mistral(mistral_client: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        """Xử lý file text với Mistral - UPDATED API FORMAT"""
        try:
            text_content = file_content.decode('utf-8')
        except UnicodeDecodeError:
            try:
                text_content = file_content.decode('latin-1')
            except:
                text_content = file_content.decode('utf-8', errors='ignore')
        
        ocr_response = mistral_client.chat.complete(
                model="mistral-large-latest",
                messages=[
                    {
                        "role": "user",
                        "content": f"Hãy định dạng nội dung văn bản này thành markdown có cấu trúc với tiêu đề, danh sách và formatting phù hợp để cải thiện khả năng đọc nhưng vẫn giữ nguyên toàn bộ nội dung gốc. Nếu văn bản là tiếng Việt thì giữ nguyên tiếng Việt, nếu là ngôn ngữ khác thì giữ nguyên:\n\n{text_content}"
                    }
                ],
                max_tokens=8000,
                temperature=0.1
            )
        
        markdown_content = ocr_response.choices[0].message.content if ocr_response and ocr_response.choices else ''
        
        result = {
            "file_type": "text",
            "filename": filename,
            "markdown_content": markdown_content,
            "structured_content": {
                "type": "text_formatting",
                "processing_model": "mistral-large-latest"
            }
        }
        
        return result

    @staticmethod
    async def _process_pdf_with_mistral_async(Misa: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        """OCR the whole PDF in one request (Mistral accepts up to 1,000 pages)."""
        client = Misa.mistral_client
        try:
            uploaded_file = client.files.upload(
                file={
                    "file_name": Path(filename).stem,
                    "content": file_content,
                },
                purpose="ocr",
            )
            try:
                signed_url = client.files.get_signed_url(file_id=uploaded_file.id, expiry=1)
                pdf_response = client.ocr.process(
                    model="mistral-ocr-latest",
                    document=DocumentURLChunk(document_url=signed_url.url),
                )
            finally:
                try:
                    client.files.delete(file_id=uploaded_file.id)
                except Exception as e:
                    logger.warning(f"Could not delete uploaded file from Mistral: {e}")
        except Exception as e:
            # The image fallback only reads the first 20 pages.
            page_count = OCRProcessingService._get_pdf_page_count(file_content)
            if not 0 < page_count <= 20:
                raise
            logger.error(f"Error processing PDF with Mistral OCR API (async): {e}")
            return OCRProcessingService._process_pdf_with_mistral_fallback(Misa, file_content, filename)

        # The chunker reads the "## Trang N" lines to keep the page of each passage.
        pages = [
            f"## Trang {page.index + 1}\n\n{page.markdown}"
            for page in pdf_response.pages
            if page.markdown and page.markdown.strip()
        ]
        return {
            "file_type": "pdf",
            "filename": filename,
            "markdown_content": "\n\n".join(pages),
            "structured_content": {
                "pages_processed": len(pdf_response.pages),
                "processing_model": "mistral-ocr-latest"
            }
        }

    @staticmethod
    async def _process_image_with_mistral_async(mistral_client: MistralAI, file_content: bytes, filename: str) -> Dict[str, Any]:
        """Async version of image processing with Mistral AI"""
        encoded_image = base64.b64encode(file_content).decode('utf-8')
        if filename.lower().endswith('.png'):
            mime_type = "image/png"
        else:
            mime_type = "image/jpeg"
        
        ocr_response = mistral_client.chat.complete(
            model="pixtral-12b-2409",  # ← Đúng model cho vision
            messages=[
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "Hãy trích xuất tất cả văn bản từ hình ảnh này và định dạng thành markdown có cấu trúc tốt. Bao gồm bảng, tiêu đề và giữ nguyên cấu trúc tài liệu. Nếu văn bản là tiếng Việt thì giữ nguyên tiếng Việt."
                        },
                        {
                            "type": "image_url",
                            "image_url": f"data:{mime_type};base64,{encoded_image}"
                        }
                    ]
                }
            ],
            max_tokens=4000,
            temperature=0.1
        )
               
        markdown_content = ocr_response.choices[0].message.content if ocr_response and ocr_response.choices else ''

        result = {
            "file_type": "image",
            "filename": filename,
            "markdown_content": markdown_content,
            "structured_content": {
                "type": "image_ocr_async",
                "processing_model": "pixtral-12b-2409"
            }
        }
        return result

    @staticmethod
    def _extract_text(file_content: bytes, filename: str) -> Dict[str, Any]:
        """Plain text is kept as is: no LLM call, no output-token limit."""
        try:
            text_content = file_content.decode('utf-8')
        except UnicodeDecodeError:
            text_content = file_content.decode('latin-1')

        return {
            "file_type": "text",
            "filename": filename,
            "markdown_content": text_content,
            "structured_content": {"type": "text_extraction", "processing_model": "none"}
        }

    @staticmethod
    def _extract_docx(file_content: bytes, filename: str) -> Dict[str, Any]:
        """Convert DOCX to Markdown locally, keeping headings, lists and tables in order."""
        doc = docx.Document(BytesIO(file_content))
        blocks = []
        for item in doc.iter_inner_content():
            if isinstance(item, Table):
                rows = [
                    "| " + " | ".join(
                        " ".join(cell.text.split()).replace("|", "\\|") for cell in row.cells
                    ) + " |"
                    for row in item.rows
                ]
                if rows:
                    separator = "|" + " --- |" * len(item.columns)
                    blocks.append("\n".join([rows[0], separator, *rows[1:]]))
                continue

            text = item.text.strip()
            if not text:
                continue
            style = item.style.name if item.style else ""
            heading = re.match(r"(?:Heading (\d)|Title)", style)
            if heading:
                text = "#" * min(int(heading.group(1) or 1), 6) + " " + " ".join(text.split())
            elif style.startswith("List"):
                text = f"- {text}"
            blocks.append(text)

        if not blocks:
            raise ValueError("No text content found in DOCX file")

        return {
            "file_type": "docx",
            "filename": filename,
            "markdown_content": "\n\n".join(blocks),
            "structured_content": {
                "type": "docx_extraction",
                "processing_model": "none",
                "tables_count": len(doc.tables)
            }
        }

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

    @staticmethod
    def _get_pdf_page_count(file_content: bytes) -> int:
        """Get the number of pages in a PDF file"""
        logger.info("counting page ...")
        try:
            # Try using pdfplumber first
            try:
                import pdfplumber
                with pdfplumber.open(io.BytesIO(file_content)) as pdf:
                    return len(pdf.pages)
            except ImportError:
                pass
            
            # Fallback to PyPDF2
            try:
                import PyPDF2
                pdf_reader = PyPDF2.PdfReader(io.BytesIO(file_content))
                return len(pdf_reader.pages)
            except ImportError:
                pass
            
            # If no PDF libraries available, return 0 to trigger Mistral processing
            logger.warning("No PDF parsing libraries available, cannot determine page count")
            return 0
            
        except Exception as e:
            logger.warning(f"Could not determine PDF page count: {e}")
            return 0
