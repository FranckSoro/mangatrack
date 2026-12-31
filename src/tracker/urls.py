from django.urls import path
from . import views, views_explore

app_name = 'tracker'

urlpatterns = [
    path('', views.dashboard, name='dashboard'),
    path('explore/', views_explore.explore, name='explore'),
    path('explore/follow/', views_explore.explore_follow, name='explore_follow'),
    path('explore/read/', views_explore.explore_read_chapter, name='explore_read_chapter'),
    path('library/', views.library, name='library'),
    path('library/add/', views.add_series, name='add_series'),
    path('library/search-catalog/', views.search_catalog, name='search_catalog'),
    path('library/import-series/', views.import_catalog_series, name='import_catalog_series'),
    path('library/<str:slug>/', views.series_detail, name='series_detail'),
    path('library/<str:slug>/sources/search/', views_explore.series_search_sources, name='series_search_sources'),
    path('library/<str:slug>/sources/link/', views_explore.series_link_source, name='series_link_source'),
    path('library/<str:slug>/sources/<int:link_id>/unlink/', views_explore.series_unlink_source, name='series_unlink_source'),
    path('library/<str:slug>/sources/sync/', views_explore.series_sync_now, name='series_sync_now'),
    path('library/<str:slug>/edit/', views.edit_user_series, name='edit_user_series'),
    path('library/<str:slug>/edit-info/', views.edit_series, name='edit_series'),
    path('library/<str:slug>/delete/', views.delete_user_series, name='delete_series'),
    path('library/<str:slug>/toggle-favorite/', views.toggle_favorite, name='toggle_favorite'),
    path('library/<str:slug>/add-chapter/', views.add_chapter, name='add_chapter'),
    path('library/<str:slug>/quick-chapter/', views.quick_chapter, name='quick_chapter'),
    path('library/<str:slug>/quick-meta/', views.quick_meta, name='quick_meta'),
    path('library/<str:slug>/history/', views.reading_history, name='reading_history'),
    path('library/<str:slug>/history/<int:entry_id>/delete/', views.delete_reading_entry, name='delete_reading_entry'),
    path('history/', views.reading_history_global, name='reading_history_global'),
    path('profile/', views.profile, name='profile'),
    path('profile/edit/', views.edit_profile, name='edit_profile'),
    path('profile/change-password/', views.change_password, name='change_password'),
    path('profile/delete/', views.delete_account, name='delete_account'),
    path('notifications/', views.notifications_list, name='notifications_list'),
    path('notifications/dropdown/', views.notifications_dropdown, name='notifications_dropdown'),
    path('notifications/<int:notification_id>/read/', views.mark_notification_read, name='mark_notification_read'),
    path('notifications/mark-all-read/', views.mark_all_notifications_read, name='mark_all_notifications_read'),
    # Sites de lecture
    path('sites/', views.list_sites, name='list_sites'),
    path('sites/add/', views.add_site, name='add_site'),
    path('sites/<int:site_id>/edit/', views.edit_site, name='edit_site'),
    path('sites/<int:site_id>/delete/', views.delete_site, name='delete_site'),
]

# URLs pour l'authentification (vues inline)
from django.contrib.auth import views as auth_views
from .views import register, password_reset_request, CustomPasswordResetConfirmView

urlpatterns += [
    path('login/', auth_views.LoginView.as_view(template_name='registration/login.html'), name='login'),
    path('logout/', auth_views.LogoutView.as_view(template_name='registration/logged_out.html', next_page='tracker:login'), name='logout'),
    path('register/', views.register, name='register'),
    path('password-reset/', password_reset_request, name='password_reset'),
    path('password-reset/<uidb64>/<token>/', CustomPasswordResetConfirmView.as_view(), name='password_reset_confirm'),
]
