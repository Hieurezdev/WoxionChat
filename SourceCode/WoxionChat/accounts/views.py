from django.shortcuts import render, redirect
from django.contrib import messages
from django.views.decorators.csrf import csrf_exempt
from django.http import JsonResponse
from django.conf import settings
from .forms import CustomUserCreationForm, LoginForm, UserUpdateForm, PasswordChangeForm
from .models import User, UserSession
from .utils import get_current_user, create_user_session, logout_user
from .decorators import login_required, admin_required
import secrets
from datetime import datetime
import json
import logging
import re 
# accounts/views.py

from rest_framework import status

# Thêm imports cho feedback system
from pymongo import MongoClient
from pymongo.errors import PyMongoError


logger = logging.getLogger(__name__)


def get_client_ip(request):
    """Get client IP address"""
    x_forwarded_for = request.META.get('HTTP_X_FORWARDED_FOR')
    if x_forwarded_for:
        ip = x_forwarded_for.split(',')[0]
    else:
        ip = request.META.get('REMOTE_ADDR')
    return ip


def create_user_session(request, user):
    """Create a user session"""
    try:
        session_key = secrets.token_urlsafe(32)
        
        # Store session in database
        user_session = UserSession(
            user=user.username,
            session_key=session_key,
            ip_address=get_client_ip(request),
            user_agent=request.META.get('HTTP_USER_AGENT', '')
        )
        user_session.save()
        
        # Store in Django session
        request.session['user_id'] = str(user.id)
        request.session['username'] = user.username
        request.session['session_key'] = session_key
        request.session['is_authenticated'] = True
        # request.session.save()

        return session_key
    except Exception as e:
        # Handle MongoDB connection issues gracefully
        return None


def logout_user(request):
    """Logout user and cleanup session"""
    username = request.session.get('username')
    session_key = request.session.get('session_key')
    
    if username and session_key:
        try:
            # Remove session from database
            UserSession.objects(user=username, session_key=session_key).delete()
        except Exception:
            pass  # Handle MongoDB connection issues gracefully
    
    # Clear Django session
    request.session.flush()


def home_view(request):
    """Trang chủ - Landing page"""
    user = get_current_user(request)
    if user and request.path != '/landing/' and request.GET.get('landing') != '1' and request.GET.get('preview') != '1':
        return redirect('dashboard')
    
    context = {
        'user': user,
    }
    
    # Add stats for admin users
    if user and user.is_admin():
        try:
            context['total_users'] = User.objects.count()
            context['active_sessions'] = UserSession.objects.count()
        except Exception:
            context['total_users'] = 0
            context['active_sessions'] = 0
    
    return render(request, 'accounts/home.html', context)


def register_view(request):
    """Đăng ký tài khoản - User registration"""
    current_user = get_current_user(request)
    
    if request.method == 'POST':
        form = CustomUserCreationForm(current_user, request.POST)
        try:
            if form.is_valid():
                user = form.save()
                messages.success(request, f'Đăng ký thành công! Chào mừng {user.first_name} với vai trò {user.get_role_display()}! Bạn có thể đăng nhập ngay bây giờ.')
                return redirect('login')
        except Exception as e:
            messages.error(request, f'Có lỗi xảy ra (có thể do kết nối MongoDB): {str(e)}')
    else:
        form = CustomUserCreationForm(current_user)
    
    return render(request, 'accounts/register.html', {'form': form, 'user': current_user})


def login_view(request):
    """Đăng nhập - User login"""
    if request.method == 'POST':
        form = LoginForm(request.POST)
        try:
            if form.is_valid():
                user = form.cleaned_data['user']
                
                # Create session
                session_key = create_user_session(request, user)
                if session_key:
                    # Update last login
                    user.last_login = datetime.now()
                    user.save()
                    
                    messages.success(request, f'Chào mừng {user.first_name} {user.last_name} ({user.get_role_display()})!')
                    
                    # Redirect based on role - simplified to only admin and user
                    if user.is_admin():
                        return redirect('admin_dashboard')
                    else:
                        return redirect('dashboard')
                else:
                    messages.error(request, 'Có lỗi xảy ra khi tạo phiên đăng nhập.')
        except Exception as e:
            messages.error(request, f'Có lỗi xảy ra (có thể do kết nối MongoDB): {str(e)}')
    else:
        form = LoginForm()
    
    return render(request, 'accounts/login.html', {'form': form})


def logout_view(request):
    """Đăng xuất - User logout"""
    logout_user(request)
    messages.success(request, 'Đã đăng xuất thành công!')
    return redirect('home')


@login_required
def dashboard_view(request):
    """Trang dashboard sau khi đăng nhập - User dashboard"""
    user = get_current_user(request)
    
    # Debug: Check if user is valid
    if not user:
        messages.error(request, 'Lỗi: Không thể xác thực người dùng. Vui lòng đăng nhập lại.')
        return redirect('login')
    
    # Debug: Check user role
    if not user.role:
        messages.error(request, 'Lỗi: Tài khoản của bạn chưa được gán vai trò. Vui lòng liên hệ quản trị viên.')
        return redirect('login')
    
    # Debug: Validate role
    valid_roles = [role[0] for role in User.ROLES]
    if user.role not in valid_roles:
        messages.error(request, f'Lỗi: Vai trò "{user.role}" không hợp lệ. Vui lòng liên hệ quản trị viên.')
        return redirect('login')
    
    try:
        # Get user statistics with error handling
        total_users = User.objects.count()
        active_sessions = UserSession.objects.count()
    except Exception as e:
        messages.error(request, f'Lỗi kết nối cơ sở dữ liệu: {str(e)}')
        total_users = 0
        active_sessions = 0

    from OCRfeature.services import FileUploadService
    try:
        documents = FileUploadService.describe_files(FileUploadService.get_user_files(user))
    except PyMongoError as e:
        logger.error(f"Error fetching user files in dashboard: {e}")
        messages.error(request, 'Không tải được danh sách tài liệu.')
        documents = []

    context = {
        'user': user,
        'total_users': total_users,
        'active_sessions': active_sessions,
        'dashboard_type': 'user',
        'documents': documents[:5],
        'total_docs': len(documents),
        'counts': FileUploadService.count_by_status(documents),
    }
    return render(request, 'accounts/dashboard.html', context)


@login_required
def chat_history_view(request):
    """Trang lịch sử chat - Chat History"""
    user = get_current_user(request)
    if not user:
        return redirect('login')
    
    total_docs = 0
    try:
        from OCRfeature.models import UploadedFile
        total_docs = UploadedFile.objects(uploader_id=str(user.id), is_active=True).count()
    except Exception:
        pass
        
    context = {
        'user': user,
        'total_docs': total_docs
    }
    return render(request, 'accounts/chat_history.html', context)


@admin_required
def admin_dashboard_view(request):
    """Dashboard dành cho Admin"""
    user = get_current_user(request)
    
    try:
        # Get comprehensive statistics
        total_users = User.objects.count()
        active_sessions = UserSession.objects.count()
        
        # Role statistics - simplified for only admin and user
        role_stats = {}
        for role_key, role_name in User.ROLES:
            role_stats[role_name] = User.objects(role=role_key).count()
        
        # Recent users
        recent_users = User.objects.order_by('-date_joined')[:5]
        
    except Exception:
        total_users = active_sessions = 0
        role_stats = {}
        recent_users = []
    
    context = {
        'user': user,
        'total_users': total_users,
        'active_sessions': active_sessions,
        'role_stats': role_stats,
        'recent_users': recent_users,
        'dashboard_type': 'admin'
    }
    
    return render(request, 'accounts/admin_dashboard.html', context)


@admin_required
def users_management_view(request):
    """Quản lý người dùng - chỉ admin mới truy cập được"""
    user = get_current_user(request)
    
    try:
        # Get all users for management
        users = User.objects.order_by('-date_joined')
    except Exception:
        users = []
    
    context = {
        'user': user,
        'users': users,
        'available_roles': User.ROLES  # Now only admin and user
    }
    return render(request, 'accounts/users_management.html', context)


@admin_required
def edit_user_view(request, username):
    """Chỉnh sửa thông tin người dùng - chỉ admin"""
    current_user = get_current_user(request)
    
    try:
        target_user = User.objects.get(username=username)
    except User.DoesNotExist:
        messages.error(request, 'Không tìm thấy người dùng.')
        return redirect('users_management')
    except Exception as e:
        messages.error(request, f'Có lỗi xảy ra: {str(e)}')
        return redirect('users_management')
    
    if request.method == 'POST':
        form = UserUpdateForm(instance=target_user, current_user=current_user, data=request.POST)
        try:
            if form.is_valid():
                form.save()
                messages.success(request, f'Cập nhật thông tin người dùng {target_user.username} thành công!')
                return redirect('users_management')
        except Exception as e:
            messages.error(request, f'Có lỗi xảy ra khi cập nhật: {str(e)}')
    else:
        form = UserUpdateForm(instance=target_user, current_user=current_user)
    
    context = {
        'user': current_user,
        'target_user': target_user,
        'form': form,
        'available_roles': User.ROLES  # Now only admin and user
    }
    return render(request, 'accounts/edit_user.html', context)


@csrf_exempt
@admin_required
def api_change_user_role(request):
    """API để thay đổi vai trò người dùng - chỉ admin"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        import json
        data = json.loads(request.body)
        username = data.get('username')
        new_role = data.get('role')
        
        if not username or not new_role:
            return JsonResponse({'error': 'Username và role là bắt buộc'}, status=400)
        
        # Validate role
        valid_roles = [role[0] for role in User.ROLES]  # Now only admin and user
        if new_role not in valid_roles:
            return JsonResponse({'error': f'Vai trò không hợp lệ. Chỉ chấp nhận: {", ".join(valid_roles)}'}, status=400)
        
        # Check if admin is trying to change their own role
        current_user = get_current_user(request)
        if current_user.username == username:
            return JsonResponse({'error': 'Bạn không thể thay đổi vai trò của chính mình!'}, status=403)
        
        # Find user
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            return JsonResponse({'error': 'Không tìm thấy người dùng'}, status=404)
        
        # Check if user is already in that role
        if user.role == new_role:
            return JsonResponse({'error': f'Người dùng {username} đã có vai trò {user.get_role_display()}'}, status=400)
        
        # Store old role info for logging
        old_role = user.get_role_display()
        old_role_key = user.role
        
        # Update role
        user.role = new_role
        user.save()
        new_role_display = user.get_role_display()
        
        # Log the role change (you could save this to a log model)
        print(f"[ROLE CHANGE] Admin {current_user.username} changed {username} from {old_role} to {new_role_display}")
        
        return JsonResponse({
            'success': True,
            'message': f'Đã thay đổi vai trò của {username} từ {old_role} thành {new_role_display}',
            'user': {
                'username': user.username,
                'email': user.email,
                'full_name': user.get_full_name(),
                'old_role': old_role_key,
                'old_role_display': old_role,
                'new_role': user.role,
                'new_role_display': new_role_display,
                'is_active': user.is_active,
                'date_joined': user.date_joined.strftime('%d/%m/%Y %H:%M') if user.date_joined else '',
                'changed_by': current_user.username,
                'changed_at': datetime.now().strftime('%d/%m/%Y %H:%M:%S')
            }
        })
        
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Dữ liệu JSON không hợp lệ'}, status=400)
    except Exception as e:
        return JsonResponse({'error': f'Có lỗi xảy ra: {str(e)}'}, status=500)


@csrf_exempt
@admin_required
def api_toggle_user_status(request):
    """API để toggle trạng thái hoạt động của người dùng - chỉ admin"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        import json
        from datetime import datetime
        data = json.loads(request.body)
        username = data.get('username')
        
        if not username:
            return JsonResponse({'error': 'Username là bắt buộc'}, status=400)
        
        # Check if admin is trying to change their own status
        current_user = get_current_user(request)
        if current_user.username == username:
            return JsonResponse({'error': 'Bạn không thể thay đổi trạng thái hoạt động của chính mình!'}, status=403)
        
        # Find user
        try:
            user = User.objects.get(username=username)
        except User.DoesNotExist:
            return JsonResponse({'error': 'Không tìm thấy người dùng'}, status=404)
        
        # Store old status info for logging
        old_status = "Hoạt động" if user.is_active else "Không hoạt động"
        old_active = user.is_active
        
        # Toggle status
        user.is_active = not user.is_active
        user.save()
        
        new_status = "Hoạt động" if user.is_active else "Không hoạt động"
        action = "kích hoạt" if user.is_active else "vô hiệu hóa"
        
        # Log the status change
        print(f"[STATUS CHANGE] Admin {current_user.username} {action} user {username} - từ {old_status} thành {new_status}")
        
        return JsonResponse({
            'success': True,
            'message': f'Đã {action} tài khoản {username} thành công',
            'user': {
                'username': user.username,
                'email': user.email,
                'full_name': user.get_full_name(),
                'old_status': old_active,
                'old_status_display': old_status,
                'new_status': user.is_active,
                'new_status_display': new_status,
                'role': user.role,
                'role_display': user.get_role_display(),
                'date_joined': user.date_joined.strftime('%d/%m/%Y %H:%M') if user.date_joined else '',
                'last_login': user.last_login.strftime('%d/%m/%Y %H:%M') if user.last_login else None,
                'changed_by': current_user.username,
                'changed_at': datetime.now().strftime('%d/%m/%Y %H:%M:%S'),
                'action': action
            }
        })
        
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Dữ liệu JSON không hợp lệ'}, status=400)
    except Exception as e:
        return JsonResponse({'error': f'Có lỗi xảy ra: {str(e)}'}, status=500)


@login_required
def profile_view(request):
    """Trang thông tin cá nhân"""
    user = get_current_user(request)
    
    if request.method == 'POST' :
        form = UserUpdateForm(instance=user, current_user=user, data=request.POST)
        if form.is_valid():
            try:
                form.save()
                messages.success(request, 'Thông tin cá nhân đã được cập nhật!')
                return redirect('profile')
            except Exception as e:
                messages.error(request, f'Có lỗi xảy ra: {str(e)}')
    else:
        form = UserUpdateForm(instance=user, current_user=user)
    
    return render(request, 'accounts/profile.html', {'form': form, 'user': user})

@csrf_exempt
@login_required
def api_profile_update(request):
    if request.method != 'PATCH':
        return JsonResponse({'error': 'Phương thức không được hỗ trợ'}, status=405)
    
    logger.info(f"PATCH /api/profile/ - User: {request.session.get('username', 'Unknown')}")
    
    try:
        data = json.loads(request.body)
        logger.info(f"PATCH Request Data: {data}")

        user = get_current_user(request)
        if not user:
            logger.error("PATCH Request Failed: User not authenticated")
            return JsonResponse({'error': 'Người dùng không được xác thực'}, status=401)
        updated_fields = []
        if 'first_name' in data:
            new_first_name = data['first_name'].strip()
            if new_first_name != user.first_name:
                if not new_first_name:
                    return JsonResponse({'first_name': ['Tên không được để trống']}, status=400)
                user.first_name = new_first_name
                updated_fields.append('first_name')
        
        if 'last_name' in data:
            new_last_name = data['last_name'].strip()
            if new_last_name != user.last_name:
                if not new_last_name:
                    return JsonResponse({'last_name': ['Họ không được để trống']}, status=400)
                user.last_name = new_last_name
                updated_fields.append('last_name')
        
        if 'email' in data:
            new_email = data['email'].strip().lower()
            if new_email != user.email:
                if not new_email:
                    return JsonResponse({'email': ['Email không được để trống']}, status=400)
                if not re.match(r'^[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}$', new_email):
                    return JsonResponse({'email': ['Email không hợp lệ']}, status=400)

                try:
                    existing_user = User.objects.get(email=new_email)
                    if existing_user.id != user.id:
                        return JsonResponse({'email': ['Email này đã được sử dụng']}, status=400)
                except User.DoesNotExist:
                    pass  

                user.email = new_email
                updated_fields.append('email')
        if not updated_fields:
            logger.warning("PATCH Request: No fields to update")
            return JsonResponse({'message': 'Không có thông tin nào được thay đổi'}, status=200)
        user.save()
        logger.info(f"PATCH Request Successful: Updated fields {updated_fields} for user {user.username}")

        return JsonResponse({
            'message': 'Cập nhật thông tin thành công!',
            'updated_fields': updated_fields,
            'user': {
                'id': str(user.id),
                'username': user.username,
                'email': user.email,
                'first_name': user.first_name,
                'last_name': user.last_name,
                'full_name': user.get_full_name(),
                'role': user.get_role_display(),
                'is_active': user.is_active,
                'updated_at': datetime.now().strftime('%d/%m/%Y %H:%M:%S')
            }
        }, status=200)
    except json.JSONDecodeError:
        logger.error("PATCH Request Failed: Invalid JSON")
        return JsonResponse({'error': 'Dữ liệu JSON không hợp lệ'}, status=400)
    except Exception as e:
        logger.error(f"PATCH Request Failed: {str(e)}")
        return JsonResponse({'error': f'Có lỗi xảy ra: {str(e)}'}, status=500)

@csrf_exempt
@login_required
def api_user_list(request):
    """API để lấy danh sách người dùng"""
    user = get_current_user(request)
    
    try:
        # Only admin can see all users, regular users can't access this API
        if not user.is_admin():
            return JsonResponse({'error': 'Chỉ admin mới có thể truy cập danh sách người dùng'}, status=403)
        
        users = User.objects.all()
        
        user_list = []
        for u in users:
            user_list.append({
                'username': u.username,
                'email': u.email,
                'full_name': u.get_full_name(),
                'role': u.get_role_display(),
                'role_key': u.role,
                'date_joined': u.date_joined.strftime('%d/%m/%Y %H:%M') if u.date_joined else '',
                'last_login': u.last_login.strftime('%d/%m/%Y %H:%M') if u.last_login else 'Chưa đăng nhập',
                'is_active': u.is_active,
                'permissions': u.get_permissions_display()
            })
        
        return JsonResponse({
            'users': user_list,
            'total_count': len(user_list)
        })
        
    except Exception as e:
        return JsonResponse({'error': f'Có lỗi xảy ra: {str(e)}'}, status=500)


@login_required
def chat_advanced_view(request):
    """Trang chat nâng cao"""
    user = get_current_user(request)
    return render(request, 'accounts/chat_advanced.html', {'user': user})


# ===== FEEDBACK SYSTEM VIEWS =====

@login_required
def feedback_view(request):
    """
    Hiển thị trang feedback survey cho người dùng
    """
    user = get_current_user(request)
    
    if not user:
        messages.error(request, 'Vui lòng đăng nhập để truy cập feedback.')
        return redirect('login')
    
    context = {
        'user': user,
        'user_id': str(user.id),
        'session_id': request.session.session_key or f"session_{datetime.now().strftime('%Y%m%d%H%M%S')}",
    }
    
    return render(request, 'accounts/feedback.html', context)


@csrf_exempt
@login_required  
def api_submit_feedback(request):
    """
    API endpoint để submit feedback survey qua Django
    Kết nối với MongoDB feedback collection
    """
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        data = json.loads(request.body)
        user = get_current_user(request)
        
        if not user:
            return JsonResponse({'error': 'User not authenticated'}, status=401)
        
        # Lấy dữ liệu từ request
        user_id = str(user.id)
        answers = data.get('answers', {})
        session_id = data.get('session_id') or request.session.session_key or f"session_{datetime.now().strftime('%Y%m%d%H%M%S')}"
        
        if not answers:
            return JsonResponse({'error': 'Missing answers in request'}, status=400)
        
        # Kết nối MongoDB và lưu feedback
        success, message = save_feedback_to_mongodb(user_id, session_id, answers, user)
        
        if success:
            return JsonResponse({
                'message': 'Feedback submitted successfully',
                'status': 'success'
            }, status=200)
        else:
            return JsonResponse({
                'message': 'Error saving feedback', 
                'error': message,
                'status': 'error'
            }, status=500)
            
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        return JsonResponse({
            'error': f'Server error: {str(e)}',
            'status': 'error'
        }, status=500)


def save_feedback_to_mongodb(user_id, session_id, answers, user):
    """
    Lưu feedback vào MongoDB collection
    """
    try:
        # Cấu hình MongoDB (sử dụng cùng DB với Django)
        
        # Kết nối MongoDB
        client = MongoClient(settings.MONGODB_ATLAS_SETTINGS['CONNECTION_STRING'])
        db = client[settings.MONGODB_ATLAS_SETTINGS['DB_NAME']]
        feedback_collection = db['feedback']
        
        # Tạo document feedback
        feedback_document = {
            **answers,  # First, so that answers can never replace the fields below.
            "user_id": user_id,
            "username": user.username,
            "session_id": session_id,
            "timestamp": datetime.now(),
            "user_info": {
                "first_name": user.first_name,
                "last_name": user.last_name,
                "email": user.email,
                "role": user.role
            }
        }
        
        # Lưu vào MongoDB
        result = feedback_collection.insert_one(feedback_document)
        
        print(f"✅ Feedback cho user {user.username} (ID: {user_id}) đã được lưu vào MongoDB.")
        print(f"📄 Document ID: {result.inserted_id}")
        
        return True, "Feedback saved successfully"
        
    except Exception as e:
        print(f"❌ Lỗi khi lưu feedback vào MongoDB: {e}")
        return False, str(e)


@admin_required
def admin_feedback_view(request):
    """
    Admin view để xem tất cả feedback đã submit
    """
    user = get_current_user(request)
    
    try:
        # Kết nối MongoDB để lấy feedback data
        
        client = MongoClient(settings.MONGODB_ATLAS_SETTINGS['CONNECTION_STRING'])
        db = client[settings.MONGODB_ATLAS_SETTINGS['DB_NAME']]
        feedback_collection = db['feedback']
        
        # Lấy tất cả feedback, sắp xếp theo thời gian mới nhất
        feedbacks = list(feedback_collection.find().sort("timestamp", -1))
        
        # Convert ObjectId thành string để có thể serialize
        for feedback in feedbacks:
            feedback['_id'] = str(feedback['_id'])
            if 'timestamp' in feedback:
                feedback['timestamp'] = feedback['timestamp'].strftime('%d/%m/%Y %H:%M:%S')
        
        context = {
            'user': user,
            'feedbacks': feedbacks,
            'total_feedbacks': len(feedbacks)
        }
        
    except Exception as e:
        messages.error(request, f'Lỗi khi tải dữ liệu feedback: {str(e)}')
        context = {
            'user': user,
            'feedbacks': [],
            'total_feedbacks': 0
        }

    return render(request, 'accounts/admin_feedback.html', context)


@login_required
def change_password_view(request):
    """Trang đổi mật khẩu"""
    user = get_current_user(request)
    
    if not user:
        messages.error(request, 'Vui lòng đăng nhập để đổi mật khẩu.')
        return redirect('login')
    
    if request.method == 'POST':
        form = PasswordChangeForm(user=user, data=request.POST)
        if form.is_valid():
            try:
                success = form.save()
                if success:
                    # Log the user out to force re-login with new password
                    logout_user(request)
                    messages.success(request, 
                        'Đổi mật khẩu thành công! Vui lòng đăng nhập lại với mật khẩu mới.')
                    return redirect('login')
                else:
                    messages.error(request, 'Có lỗi xảy ra khi lưu mật khẩu mới.')
            except Exception as e:
                messages.error(request, f'Có lỗi xảy ra: {str(e)}')
    else:
        form = PasswordChangeForm(user=user)
    
    context = {
        'user': user,
        'form': form,
        'page_title': 'Đổi mật khẩu'
    }
    
    return render(request, 'accounts/change_password.html', context)

@csrf_exempt
@login_required
def api_change_password(request):
    """API endpoint để đổi mật khẩu"""
    if request.method != 'POST':
        return JsonResponse({'error': 'Method not allowed'}, status=405)
    
    try:
        user = get_current_user(request)
        if not user:
            return JsonResponse({'error': 'User not authenticated'}, status=401)
        
        data = json.loads(request.body)
        
        # Create form with data
        form = PasswordChangeForm(user=user, data=data)
        
        if form.is_valid():
            success = form.save()
            if success:
                return JsonResponse({
                    'success': True,
                    'message': 'Đổi mật khẩu thành công! Vui lòng đăng nhập lại.',
                    'redirect_to_login': True
                })
            else:
                return JsonResponse({
                    'success': False,
                    'error': 'Có lỗi xảy ra khi lưu mật khẩu mới'
                }, status=500)
        else:
            # Return form errors
            errors = {}
            for field, field_errors in form.errors.items():
                errors[field] = [str(error) for error in field_errors]
            
            return JsonResponse({
                'success': False,
                'errors': errors
            }, status=400)
    
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Exception as e:
        logger.error(f"Error in api_change_password: {str(e)}")
        return JsonResponse({'error': f'Server error: {str(e)}'}, status=500)
