from django.conf import settings
from django.contrib import admin
from django.urls import include, path

urlpatterns = [path('', include('listening.urls'))]
if settings.DEBUG or settings.ENABLE_DJANGO_ADMIN:
    urlpatterns.insert(0, path('system-admin/', admin.site.urls))
