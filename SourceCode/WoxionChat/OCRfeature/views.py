from django.shortcuts import render, redirect
from django.http import JsonResponse, HttpResponse, Http404
from django.urls import reverse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_http_methods, require_POST
from django.contrib import messages
from django.conf import settings
import json
import logging

from .models import UploadedFile, OCRResultFactory
from .services import FileUploadService, OCRProcessingService
from accounts.utils import get_current_user

logger = logging.getLogger(__name__)

def ocr_home(request):
    """OCR feature home view - redirect to documents list"""
    return redirect('OCRfeature:list_files')

def upload_file(request):
    """Upload file view"""
    if request.method == 'POST':
        try:
            user = get_current_user(request)
            if not user:
                if request.headers.get('Content-Type', '').startswith('application/json'):
                    return JsonResponse({'success': False, 'error': 'Bạn cần đăng nhập để upload file.'}, status=401)
                messages.error(request, 'Bạn cần đăng nhập để upload file.')
                return render(request, 'OCRfeature/upload.html')
            
            title = request.POST.get('title', '').strip()
            file_obj = request.FILES.get('file')
            
            if not file_obj:
                if request.headers.get('Content-Type', '').startswith('application/json'):
                    return JsonResponse({'success': False, 'error': 'Vui lòng chọn file để upload.'}, status=400)
                messages.error(request, 'Vui lòng chọn file để upload.')
                return render(request, 'OCRfeature/upload.html')
            
            # Upload file using service
            uploaded_file = FileUploadService.upload_file(
                user=user,
                title=title,
                file_obj=file_obj
            )
            
            # Always redirect to file detail page to monitor OCR progress
            success_message = f'File "{uploaded_file.title}" đã được tải lên thành công!'
            
            # Store file info in session (useful for any future features)
            request.session['uploaded_file_id'] = str(uploaded_file.id)
            request.session['uploaded_file_title'] = uploaded_file.title
            
            # If it's an AJAX request, return JSON
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({
                    'success': True, 
                    'message': success_message,
                    'redirect_url': reverse('OCRfeature:file_detail', args=[str(uploaded_file.id)]),
                    'file_id': str(uploaded_file.id)
                })
            else:
                messages.success(request, success_message)
                return redirect('OCRfeature:file_detail', file_id=str(uploaded_file.id))
            
        except Exception as e:
            logger.error(f"Error uploading file: {e}")
            error_message = f'Lỗi upload file: {str(e)}'
            
            # If it's an AJAX request, return JSON error
            if request.headers.get('X-Requested-With') == 'XMLHttpRequest':
                return JsonResponse({'success': False, 'error': error_message}, status=500)
            else:
                messages.error(request, error_message)
    
    return render(request, 'OCRfeature/upload.html')

def list_files(request):
    """List user's files"""
    try:
        user = get_current_user(request)
        if not user:
            return render(request, 'OCRfeature/file_list.html', {'files': []})
            
        files = FileUploadService.describe_files(FileUploadService.get_user_files(user))
        return render(request, 'OCRfeature/file_list.html', {
            'user': user,
            'files': files,
            'counts': FileUploadService.count_by_status(files),
            'total_docs': len(files),
        })
    except Exception as e:
        logger.error(f"Error listing files: {e}")
        messages.error(request, f'Lỗi tải danh sách file: {str(e)}')
        return render(request, 'OCRfeature/file_list.html', {'files': []})

def file_detail(request, file_id):
    """File detail view with OCR results"""
    try:
        user = get_current_user(request)
        if not user:
            raise Http404("Bạn cần đăng nhập để xem file.")
        logger.info("You've signed in!")
        uploaded_file = UploadedFile.objects.get(id=file_id, uploader_id=str(user.id))
        logger.info("You get uploaded_file") 
        return render(request, 'OCRfeature/file_detail.html', {
            'user': user,
            'file': uploaded_file,
            'overview': FileUploadService.describe_files([uploaded_file])[0],
            'ocr_results': OCRResultFactory.get_results_for_file(uploaded_file)
        })
    except UploadedFile.DoesNotExist:
        raise Http404("File không tồn tại hoặc bạn không có quyền truy cập.")
    except Exception as e:
        logger.error(f"Error in file_detail: {e}")
        messages.error(request, f'Lỗi tải chi tiết file: {str(e)}')
        return redirect('OCRfeature:list_files')

@require_POST
def process_ocr(request, file_id):
    """Process OCR for file - ✅ UPDATED: Sử dụng session authentication"""
    try:
        user = get_current_user(request)
        if not user:
            messages.error(request, 'Bạn cần đăng nhập để xử lý OCR.')
            return redirect('OCRfeature:ocr_home')
            
        # Get the file
        uploaded_file = UploadedFile.objects.get(id=file_id, uploader_id=str(user.id))
        logger.info("Get uploaded file")
        if any(result.status in ('pending', 'processing') for result in OCRResultFactory.get_results_for_file(uploaded_file)):
            messages.warning(request, f'OCR đang được xử lý cho file "{uploaded_file.title}"')
            return redirect('OCRfeature:file_detail', file_id=file_id)
        
        # Start OCR processing
        try:
            OCRProcessingService.Processing_with_mistral(uploaded_file, settings.MISTRAL_API_KEY)
            messages.success(request, f'OCR processing completed for "{uploaded_file.title}"!')
                
        except Exception as ocr_error:
            logger.error(f"OCR processing error: {ocr_error}")
            messages.error(request, f'Lỗi xử lý OCR: {str(ocr_error)}')
        
        return redirect('OCRfeature:file_detail', file_id=file_id)
        
    except UploadedFile.DoesNotExist:
        messages.error(request, 'File không tồn tại hoặc bạn không có quyền truy cập.')
        return redirect('OCRfeature:list_files')
    except Exception as e:
        logger.error(f"Error in process_ocr: {e}")
        messages.error(request, f'Lỗi xử lý OCR: {str(e)}')
        return redirect('OCRfeature:list_files')

@require_POST
def delete_file(request, file_id):
    """Xóa file và tất cả các kết quả OCR liên quan"""
    try:
        user = get_current_user(request)
        if not user:
            messages.error(request, 'Bạn cần đăng nhập để xóa file.')
            return redirect('OCRfeature:ocr_home')

        # Lấy file để đảm bảo quyền truy cập
        uploaded_file = UploadedFile.objects.get(id=file_id, uploader_id=str(user.id))
        file_title = uploaded_file.title
        file_id_str = str(uploaded_file.id)

        # Xóa tất cả các kết quả OCR liên quan bằng cách truy vấn trực tiếp
        try:
            from .models import AdminOCRResult, UserOCRResult

            # Sử dụng __in để xóa các document có source_file khớp với file_id
            admin_deleted_count = AdminOCRResult.objects(source_file=file_id_str).delete()
            user_deleted_count = UserOCRResult.objects(source_file=file_id_str).delete()

            logger.info(
                f"Đã xóa {admin_deleted_count} bản ghi từ AdminOCRResult và "
                f"{user_deleted_count} bản ghi từ UserOCRResult cho file ID: {file_id_str}"
            )

        except Exception as delete_error:
            logger.error(f"Lỗi khi xóa kết quả OCR cho file ID {file_id_str}: {delete_error}")
            messages.error(request, 'Không thể xóa các kết quả OCR liên quan.')

        # Xóa file vật lý và bản ghi UploadedFile
        try:
            FileUploadService.delete_file(uploaded_file)
            messages.success(request, f'File "{file_title}" và các dữ liệu liên quan đã được xóa thành công!')
        
        except Exception as e:
            logger.error(f"Lỗi khi xóa file chính {file_id_str}: {e}")
            messages.error(request, f'Không thể xóa file chính: {str(e)}')

        return redirect('OCRfeature:list_files')

    except UploadedFile.DoesNotExist:
        messages.error(request, 'File không tồn tại hoặc bạn không có quyền truy cập.')
        return redirect('OCRfeature:list_files')
    except Exception as e:
        logger.error(f"Lỗi không xác định trong quá trình xóa file: {e}")
        messages.error(request, f'Đã xảy ra lỗi không mong muốn: {str(e)}')
        return redirect('OCRfeature:list_files')

def download_file(request, file_id):
    """Download file - ✅ UPDATED: Sử dụng session authentication"""
    try:
        user = get_current_user(request)
        if not user:
            messages.error(request, 'Bạn cần đăng nhập để tải file.')
            return redirect('OCRfeature:ocr_home')
            
        uploaded_file = UploadedFile.objects.get(id=file_id, uploader_id=str(user.id))
        
        # Get file content from GridFS
        file_content = uploaded_file.file.read()
        filename = uploaded_file.filename
        
        # Determine content type
        content_type = uploaded_file.mime_type or 'application/octet-stream'
        
        # Create HTTP response
        response = HttpResponse(file_content, content_type=content_type)
        response['Content-Disposition'] = f'attachment; filename="{filename}"'
        response['Content-Length'] = len(file_content)
        
        return response
        
    except UploadedFile.DoesNotExist:
        messages.error(request, 'File không tồn tại hoặc bạn không có quyền truy cập.')
        return redirect('OCRfeature:list_files')
    except Exception as e:
        logger.error(f"Error downloading file: {e}")
        messages.error(request, f'Lỗi tải file: {str(e)}')
        return redirect('OCRfeature:list_files')

# API Views
@csrf_exempt
@require_http_methods(["POST"])
def api_upload_file(request):
    """API endpoint for file upload - ✅ UPDATED: Sử dụng session authentication"""
    try:
        user = get_current_user(request)
        if not user:
            return JsonResponse({'error': 'Authentication required'}, status=401)
        
        title = request.POST.get('title', '').strip()
        file_obj = request.FILES.get('file')
        
        if not file_obj:
            return JsonResponse({'error': 'File is required'}, status=400)
        
        uploaded_file = FileUploadService.upload_file(
            user=user,
            title=title,
            file_obj=file_obj
        )
        
        overview = FileUploadService.describe_files([uploaded_file])[0]
        return JsonResponse({
            'success': True,
            'file_id': str(uploaded_file.id),
            'status': overview.status,
            'processing_error': overview.error,
            'title': uploaded_file.title,
            'filename': uploaded_file.filename,
            'size': uploaded_file.file_size
        })
        
    except Exception as e:
        logger.error(f"API upload error: {e}")
        return JsonResponse({'error': str(e)}, status=500)
