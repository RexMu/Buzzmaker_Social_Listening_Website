from django.contrib.auth import views as auth
from django.urls import path
from . import views

urlpatterns = [
    path('', views.projects, name='projects'),
    path('health/', views.health, name='health'),
    path('accounts/login/', views.login_view, name='login'),
    path('accounts/logout/', auth.LogoutView.as_view(), name='logout'),
    path('accounts/password-change/', auth.PasswordChangeView.as_view(template_name='registration/password_change_form.html'), name='password_change'),
    path('accounts/password-change/done/', auth.PasswordChangeDoneView.as_view(template_name='registration/password_change_done.html'), name='password_change_done'),
    path('accounts/password-reset/', views.ConfiguredPasswordResetView.as_view(), name='password_reset'),
    path('accounts/password-reset/done/', auth.PasswordResetDoneView.as_view(), name='password_reset_done'),
    path('accounts/reset/<uidb64>/<token>/', auth.PasswordResetConfirmView.as_view(), name='password_reset_confirm'),
    path('accounts/reset/done/', auth.PasswordResetCompleteView.as_view(), name='password_reset_complete'),
    path('manage/projects/new/', views.project_edit, name='project_create'),
    path('manage/projects/demo/', views.project_create_demo, name='project_create_demo'),
    path('manage/projects/<int:project_id>/', views.project_edit, name='project_edit'),
    path('manage/accounts/', views.accounts, name='accounts'),
    path('manage/accounts/new/', views.account_edit, name='account_create'),
    path('manage/accounts/<int:user_id>/', views.account_edit, name='account_edit'),
    path('manage/audit/', views.audit, name='audit'),
    path('projects/<int:project_id>/', views.project_data, name='project_data'),
    path('projects/<int:project_id>/data/<str:section>/', views.project_data, name='project_section'),
    path('projects/<int:project_id>/records/<int:record_id>/', views.record_detail, name='record_detail'),
    path('projects/<int:project_id>/upload/', views.upload, name='upload'),
    path('projects/<int:project_id>/template/', views.download_template, name='download_template'),
    path('projects/<int:project_id>/sample/', views.download_sample, name='download_sample'),
    path('projects/<int:project_id>/history/', views.history, name='history'),
    path('projects/<int:project_id>/export/', views.export_csv, name='export_csv'),
    path('projects/<int:project_id>/imports/<uuid:version_id>/', views.import_review, name='import_review'),
    path('projects/<int:project_id>/imports/<uuid:version_id>/restore/', views.restore, name='restore'),
    path('projects/<int:project_id>/imports/<uuid:version_id>/download/', views.download_original, name='download_original'),
]
