import requests
import json
from django.http import HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt
from django.conf import settings
import logging
from urllib.parse import quote

from accounts.utils import get_current_user

logger = logging.getLogger(__name__)

# Flask service configuration
import os
FLASK_SERVICE_URL = os.environ.get("FLASK_SERVICE_URL", "http://localhost:5002")

@csrf_exempt
def proxy_to_flask(request, path):
    """
    Proxy requests to the Flask agenticRAG service running on port 5002
    """
    user = get_current_user(request)
    if not user:
        return JsonResponse({"error": "Authentication required"}, status=401)

    # The service trusts user_id, so it always comes from the session, never from the browser.
    path_parts = path.strip('/').split('/')
    # requests resolves "chat/../memory/x" itself, so dot segments would slip past this check.
    is_foreign = path_parts[0] in ('memory', 'preferences') and path_parts[1:] != [user.username]
    if is_foreign or '..' in path_parts or '.' in path_parts:
        return JsonResponse({"error": "Forbidden"}, status=403)
    params = {**request.GET.dict(), 'user_id': user.username}

    try:
        # Construct the full URL for the Flask service
        flask_url = f"{FLASK_SERVICE_URL}/{quote(path)}"
        
        # Prepare headers (excluding host-related headers)
        headers = {}
        for key, value in request.META.items():
            if key.startswith('HTTP_'):
                header_name = key[5:].replace('_', '-').title()
                # Skip problematic headers
                if header_name not in ['Host', 'Connection', 'Content-Length']:
                    headers[header_name] = value
        
        # Add content type if present
        if request.content_type:
            headers['Content-Type'] = request.content_type
        
        # Prepare request data
        data = None
        files = None
        
        if request.method in ['POST', 'PUT', 'PATCH']:
            if request.content_type and 'multipart/form-data' in request.content_type:
                # Handle file uploads
                files = {}
                for key, file in request.FILES.items():
                    files[key] = (file.name, file.read(), file.content_type)
                data = request.POST.dict()
            elif request.content_type and 'application/json' in request.content_type:
                # Handle JSON data
                body = json.loads(request.body)
                if not isinstance(body, dict):
                    return JsonResponse({"error": "JSON object expected"}, status=400)
                if path_parts[0] != 'preferences':
                    body['user_id'] = user.username
                data = json.dumps(body)
                headers['Content-Type'] = 'application/json'
            else:
                # Handle form data
                data = request.POST.dict()
        
        # Make the request to Flask service
        response = requests.request(
            method=request.method,
            url=flask_url,
            headers=headers,
            data=data,
            files=files,
            params=params,
            timeout=125,  # Changed from 30 to 125 seconds (buffer for 2 minutes)
            stream=True
        )
        
        if response.headers.get('content-type', '').startswith('application/x-ndjson'):
            return StreamingHttpResponse(
                response.iter_content(chunk_size=None),
                status=response.status_code,
                content_type='application/x-ndjson',
            )

        # Create Django response
        django_response = HttpResponse(
            content=response.content,
            status=response.status_code,
            content_type=response.headers.get('content-type', 'application/json')
        )
        
        # Copy relevant headers from Flask response
        for key, value in response.headers.items():
            if key.lower() not in ['content-encoding', 'content-length', 'transfer-encoding', 'connection']:
                django_response[key] = value
        
        return django_response
        
    except json.JSONDecodeError:
        return JsonResponse({"error": "Invalid JSON"}, status=400)

    except requests.exceptions.ConnectionError:
        logger.error(f"Cannot connect to Flask service at {FLASK_SERVICE_URL}")
        return JsonResponse({
            "error": "AgenticRAG service is not available",
            "message": f"Cannot connect to service at {FLASK_SERVICE_URL}"
        }, status=503)
    
    except requests.exceptions.Timeout:
        logger.error(f"Timeout when connecting to Flask service at {FLASK_SERVICE_URL}")
        return JsonResponse({
            "error": "AgenticRAG service timeout",
            "message": "The service took too long to respond"
        }, status=504)
    
    except Exception as e:
        logger.error(f"Error proxying request to Flask service: {str(e)}")
        return JsonResponse({
            "error": "Proxy error",
            "message": str(e)
        }, status=500)
