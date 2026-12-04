CSP_POLICY = (
    "default-src 'self'; script-src 'self'; style-src 'self'; "
    "img-src 'self' data:; font-src 'self'; connect-src 'self'; "
    "object-src 'none'; base-uri 'self'; form-action 'self'; frame-ancestors 'none'"
)


class PrivateResponseMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        if request.path.startswith('/accounts/') or (hasattr(request, 'user') and request.user.is_authenticated):
            response['Cache-Control'] = 'private, no-store, max-age=0'
            response['Pragma'] = 'no-cache'
        if not request.path.startswith('/system-admin/'):
            response.setdefault('Content-Security-Policy', CSP_POLICY)
        response.setdefault('Permissions-Policy', 'camera=(), microphone=(), geolocation=()')
        return response
