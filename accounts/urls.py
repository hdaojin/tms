from django.urls import path
from django.contrib.auth import views as auth_views
from django.views.generic import RedirectView
from .views import (
    CustomLoginView,
    RoleListView,
    UserDetailView,
    UserListView,
    account_profile,
    account_signup,
    generate_invitation,
    revoke_invitation,
)
from .forms import CustomAuthenticationForm
from .password_views import (
    AccountPasswordChangeDoneView,
    AccountPasswordChangeView,
    admin_password_reset_issue,
    password_reset_grant,
)
from .role_views import RoleEditView, UserPermissionView, UserRolesView
from .user_management_views import UserManagementView

app_name = 'accounts'


urlpatterns = [
    path('home/', RedirectView.as_view(pattern_name="dashboard", query_string=True), name="home"),
    path('login/', CustomLoginView.as_view(
        template_name='accounts/login.html',
        authentication_form=CustomAuthenticationForm,
        redirect_authenticated_user=True,
        extra_context={'title': '登录'},
    ), name="login"),
    path('profile/', account_profile, name="profile"),
    path("password-change/", AccountPasswordChangeView.as_view(), name="password_change"),
    path("password-change/done/", AccountPasswordChangeDoneView.as_view(), name="password_change_done"),
    path("password-reset/<uuid:grant_id>/", password_reset_grant, name="password_reset_grant"),
    path("users/<int:pk>/password-reset-link/", admin_password_reset_issue, name="admin_password_reset_issue"),
    path('logout/', auth_views.logout_then_login, name="logout"),
    path('signup/', account_signup, name="signup"),
    path('generate-invite/', generate_invitation, name='generate_invitation'),
    path('generate-invite/<int:pk>/revoke/', revoke_invitation, name='revoke_invitation'),
    path('users/', UserListView.as_view(), name='user_list'),
    path('users/manage/', UserManagementView.as_view(), name='user_manage'),
    path('users/<int:pk>/manage/', UserManagementView.as_view(), name='user_manage_single'),
    path('users/<int:pk>/', UserDetailView.as_view(), name='user_detail'),
    path('roles/', RoleListView.as_view(), name='role_list'),
    path('roles/create/', RoleEditView.as_view(), name='role_create'),
    path('roles/<int:pk>/edit/', RoleEditView.as_view(), name='role_edit'),
    path('roles/<int:pk>/copy/', RoleEditView.as_view(copying=True), name='role_copy'),
    path('users/<int:pk>/permissions/', UserPermissionView.as_view(), name='user_permissions'),
    path('users/<int:pk>/roles/', UserRolesView.as_view(), name='user_roles'),
]
