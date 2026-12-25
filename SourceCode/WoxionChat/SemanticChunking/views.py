import logging

from mongoengine.errors import ValidationError as InvalidIdError
from rest_framework import status
from rest_framework.exceptions import NotAuthenticated, PermissionDenied
from rest_framework.response import Response
from rest_framework.views import APIView

from accounts.models import User
from accounts.utils import get_current_user
from OCRfeature.models import UploadedFile
from OCRfeature.services import OCRProcessingService

from .services import chunk_model_for_role

logger = logging.getLogger(__name__)


class SemanticChunkingAPIView(APIView):
    def initial(self, request, *args, **kwargs):
        """Users may only touch their own chunks; admins may touch any."""
        super().initial(request, *args, **kwargs)
        user = get_current_user(request)
        if not user:
            raise NotAuthenticated("Bạn cần đăng nhập.")
        requested = {request.query_params.get('uploader_username'), request.data.get('uploader_username')}
        if requested - {None, user.username} and not user.is_admin():
            raise PermissionDenied("Bạn không có quyền với tài liệu của người dùng khác.")

    def get(self, request):
        """Return the chunk count of one document, or of every document of a user."""
        uploader_username = request.query_params.get('uploader_username')
        source_file = request.query_params.get('source_file')
        if not uploader_username:
            return Response(
                {"message": "Vui lòng cung cấp 'uploader_username' để kiểm tra trạng thái chunking."},
                status=status.HTTP_400_BAD_REQUEST
            )

        user = User.objects(username=uploader_username).first()
        if not user:
            return self._user_not_found(uploader_username)
        chunks = chunk_model_for_role(user.role).objects(uploader_username=uploader_username)

        if source_file:
            chunk_count = chunks.filter(source_file=source_file).count()
            return Response({
                "chunked": chunk_count > 0,
                "chunk_count": chunk_count,
                "uploader_username": uploader_username,
                "source_file": source_file
            })

        chunked_files = chunks.item_frequencies('source_file')
        return Response({
            "chunked_files": chunked_files,
            "total_files": len(chunked_files),
            "uploader_username": uploader_username
        })

    def post(self, request):
        """Rebuild the chunks of a document from its stored OCR text."""
        uploader_username = request.data.get('uploader_username')
        source_file = request.data.get('source_file')
        if not uploader_username or not source_file:
            return self._missing_parameters()

        try:
            uploaded_file = UploadedFile.objects(id=source_file, uploader_username=uploader_username).first()
        except InvalidIdError:
            uploaded_file = None
        if not uploaded_file:
            return Response(
                {"message": f"Không tìm thấy tài liệu '{source_file}' cho người dùng '{uploader_username}'."},
                status=status.HTTP_404_NOT_FOUND
            )

        try:
            chunk_count = OCRProcessingService.reindex_file(uploaded_file)
        except ValueError as error:
            return Response({"message": str(error)}, status=status.HTTP_400_BAD_REQUEST)
        return Response(
            {"message": f"Tài liệu đã được chunking và lưu thành công {chunk_count} chunks."},
            status=status.HTTP_201_CREATED
        )

    def delete(self, request):
        """Delete the chunks of a document. The document itself is kept."""
        uploader_username = request.query_params.get('uploader_username')
        source_file = request.query_params.get('source_file')
        if not uploader_username or not source_file:
            return self._missing_parameters()

        user = User.objects(username=uploader_username).first()
        if not user:
            return self._user_not_found(uploader_username)
        chunks_deleted = chunk_model_for_role(user.role).objects(
            uploader_username=uploader_username,
            source_file=source_file
        ).delete()
        if not chunks_deleted:
            return Response(
                {"message": f"Không tìm thấy chunks nào cho '{source_file}' của người dùng '{uploader_username}'."},
                status=status.HTTP_404_NOT_FOUND
            )
        return Response({
            "message": f"Đã xoá thành công {chunks_deleted} chunks cho tài liệu '{source_file}'",
            "details": {"chunks_deleted": chunks_deleted}
        })

    @staticmethod
    def _missing_parameters() -> Response:
        return Response(
            {"message": "Vui lòng cung cấp đủ 'uploader_username' và 'source_file'."},
            status=status.HTTP_400_BAD_REQUEST
        )

    @staticmethod
    def _user_not_found(username: str) -> Response:
        return Response(
            {"message": f"Người dùng '{username}' không tồn tại."},
            status=status.HTTP_404_NOT_FOUND
        )
