from django.urls import path

from . import views

app_name = 'translator'

urlpatterns = [
    path('', views.translator_home, name='home'),
    path('read/<int:history_id>/', views.translator_reader, name='reader'),
    path('chapter/<int:release_id>/', views.read_chapter_release, name='read_release'),
    path('api/health/', views.api_worker_health, name='api_health'),
    path('api/proxy-image/', views.api_proxy_source_image, name='api_proxy_image'),
    path('api/extract/', views.api_extract_chapter, name='api_extract'),
    path('api/scan-page/', views.api_scan_page, name='api_scan_page'),
    path('api/translate-chapter/', views.api_translate_chapter, name='api_translate_chapter'),
    path('api/render-page/', views.api_render_page, name='api_render_page'),
    path('api/translate-page/', views.api_translate_page, name='api_translate_page'),
    path('api/record-upload/', views.api_record_upload_history, name='api_record_upload'),
    path('history/<int:history_id>/mark-read/', views.mark_translated_as_read, name='mark_as_read'),
    path('history/<int:history_id>/delete/', views.delete_translated_chapter, name='delete_history'),
]
