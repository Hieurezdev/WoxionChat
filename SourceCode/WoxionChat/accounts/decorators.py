from functools import wraps
from django.shortcuts import redirect
from django.contrib import messages
from .utils import get_current_user


def login_required(view_func):
    """Decorator to require user login"""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = get_current_user(request)
        if not user:
            messages.error(request, 'Vui lòng đăng nhập để truy cập trang này.')
            return redirect('login')
        return view_func(request, *args, **kwargs)
    return wrapper


def admin_required(view_func):
    """Decorator to require admin role"""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        user = get_current_user(request)
        if not user:
            messages.error(request, 'Vui lòng đăng nhập để truy cập trang này.')
            return redirect('login')
        
        if not user.is_admin():
            messages.error(request, 'Chỉ quản trị viên mới có thể truy cập trang này.')
            return redirect('dashboard')
        
        return view_func(request, *args, **kwargs)
    return wrapper
