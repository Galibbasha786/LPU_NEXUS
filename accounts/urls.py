# accounts/urls.py
from django.urls import path
from . import views
from . import notification_views

app_name = 'accounts'

urlpatterns = [
    path('', views.home_view, name='home'),
    path('dashboard/', views.dashboard_view, name='dashboard'),

    # dashboards
    path('dashboard/student/', views.student_dashboard, name='student_dashboard'),
    path(
        'student/calculators/',
        views.student_calculators_view,
        name='student_calculators',
    ),
    path('dashboard/staff/', views.staff_dashboard, name='staff_dashboard'),
    path('dashboard/admin/', views.admin_dashboard, name='admin_dashboard'),
    path('dashboard/slides/manage/', views.manage_dashboard_slides, name='manage_dashboard_slides'),
    path(
        'verification/pending/',
        views.verification_pending_view,
        name='verification_pending',
    ),
    path('profile/photo/', views.upload_profile_photo, name='profile_photo'),
    path('profile/id-card/', views.download_id_card, name='id_card'),
    path('notifications/', notification_views.notification_inbox, name='notifications'),
    path('notifications/<str:notification_id>/read/', notification_views.mark_notification_read_view, name='notification_read'),

    # ---- admin management (renamed from admin/ → nexus-admin/) ----
    path('nexus-admin/admins/create/', views.admin_create_admin, name='admin_create_admin'),
    path('nexus-admin/admins/', views.admin_list_admins, name='admin_list_admins'),
    path('nexus-admin/admins/<str:user_id>/delete/', views.admin_delete_admin, name='admin_delete_admin'),
    path('nexus-admin/staff/create/', views.admin_create_staff, name='admin_create_staff'),
    path('nexus-admin/staff/', views.admin_list_staff, name='admin_list_staff'),
    path('nexus-admin/students/', views.admin_list_students, name='admin_list_students'),
    path('nexus-admin/accounts/<str:user_id>/suspension/', views.set_account_suspension, name='account_suspension'),
    path(
        'staff/student-verifications/',
        views.staff_student_verification_queue,
        name='staff_student_verification_queue',
    ),
    path(
        'nexus-admin/students/<str:user_id>/approve/',
        views.admin_approve_student,
        name='admin_approve_student',
    ),
    path(
        'nexus-admin/students/<str:user_id>/id-card/',
        views.download_id_card,
        name='admin_student_id_card',
    ),

    # auth
    path('register/', views.register_view, name='register'),
    path('login/', views.login_view, name='login'),
    path('login/staff/', views.role_login_view, {'role': 'staff'}, name='staff_login'),
    path('login/admin/', views.role_login_view, {'role': 'admin'}, name='admin_login'),
    path('forgot-password/', views.forgot_password_view, name='forgot_password'),
    path('profile/', views.profile_view, name='profile'),
    path('logout/', views.logout_view, name='logout'),
]
