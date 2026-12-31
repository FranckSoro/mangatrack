from django.contrib import admin
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static
from translator import views as translator_views

urlpatterns = [
    path('admin/', admin.site.urls),
    path('read/<str:series_slug>/chapitre-<str:chapter_num>/', translator_views.read_chapter_by_slug, name='read_chapter_slug'),
    path('translator/', include('translator.urls')),
    path('', include('tracker.urls')),
]

import importlib.util
import os

if settings.DEBUG and not os.getenv('VERCEL') and importlib.util.find_spec("django_browser_reload") is not None:
    urlpatterns += [
        path("__reload__/", include("django_browser_reload.urls")),
    ]
if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
