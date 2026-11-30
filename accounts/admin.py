from django.contrib import admin
from django.contrib.auth.models import User, Group
from django.contrib.auth.admin import UserAdmin as DefaultUserAdmin, GroupAdmin as DefaultGroupAdmin
from django.utils.translation import gettext_lazy as _

from core.utils.admin_deletion import discard_registered_delete_permissions
from standards.models import TechnicalDomainGroupScope
from .admin_forms import GroupPermissionBundleAdminForm, NamedUserCreationForm, UserPermissionBundleAdminForm
from .models import UserProfile, GroupProfile
from .services.password_reset import revoke_password_reset_grants
from .services.permission_assignments import (
    sync_group_permission_assignments,
    sync_user_permission_assignments,
)
from .services.users import get_user_display_name

class UserProfileInline(admin.StackedInline):
    model = UserProfile
    can_delete = False
    verbose_name = '用户信息'
    verbose_name_plural = '用户信息'
    extra = 1
    readonly_fields = ("leave_date",)
    exclude = ('selected_permission_bundles', 'explicit_permissions')

    def get_readonly_fields(self, request, obj=None):
        fields = super().get_readonly_fields(request, obj)
        profile = getattr(obj, 'profile', None)
        if not (request.user.is_active and request.user.is_superuser) or (profile and profile.locked):
            return (*fields, 'name_disambiguation')
        return fields


class CustomUserAdmin(DefaultUserAdmin):
    list_select_related = ('profile',)
    list_display = ('username', 'full_name', 'groups_name', 'is_staff', 'is_active', 'date_joined')
    inlines =[UserProfileInline]
    form = UserPermissionBundleAdminForm
    add_form = NamedUserCreationForm
    add_fieldsets = ((None, {'classes': ('wide',), 'fields': ('username', 'last_name', 'first_name', 'password1', 'password2')}),)
    fieldsets = (
        (None, {'fields': ('username', 'password')}),
        (_('Personal info'), {'fields': ('first_name', 'last_name', 'email')}),
        (_('Permissions'), {'fields': ('is_active', 'is_staff', 'is_superuser', 'groups', 'selected_permission_bundles')}),
        ('高级：额外原生 Django 权限', {'fields': ('explicit_permissions',), 'classes': ('collapse',)}),
        (_('Important dates'), {'fields': ('last_login', 'date_joined')}),
    )
    
    def full_name(self, obj):
        return get_user_display_name(obj)
    full_name.short_description = '姓名' # type: ignore

    def groups_name(self, obj):
        return ", ".join([group.name for group in obj.groups.all()])
    groups_name.short_description = '角色' # type: ignore

    def get_formsets_with_inlines(self, request, obj=None):
        if request.method == 'POST' and obj is not None:
            # 后台修改页已处于事务中，与前台资料保存共用用户行锁。
            User.objects.select_for_update().only('pk').get(pk=obj.pk)
        return super().get_formsets_with_inlines(request, obj)

    def get_deleted_objects(self, objs, request):
        deleted_objects, model_count, perms_needed, protected = (
            super().get_deleted_objects(objs, request)
        )
        discard_registered_delete_permissions(objs, perms_needed)
        return deleted_objects, model_count, perms_needed, protected

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if change and not obj.is_active:
            revoke_password_reset_grants(obj.pk)

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        if 'selected_permission_bundles' not in form.cleaned_data:
            return
        sync_user_permission_assignments(
            form.instance,
            form.cleaned_data.get('selected_permission_bundles'),
            form.cleaned_data.get('explicit_permissions'),
        )


class GroupProfileInline(admin.StackedInline):
    model = GroupProfile
    can_delete = False
    verbose_name = '组信息'
    verbose_name_plural = '组信息'
    extra = 1
    exclude = ('selected_permission_bundles', 'explicit_permissions')


class TechnicalDomainGroupScopeInline(admin.TabularInline):
    model = TechnicalDomainGroupScope
    fields = ('technical_domain',)
    extra = 1
    verbose_name = '技术领域范围'
    verbose_name_plural = '技术领域范围'


class CustomGroupAdmin(DefaultGroupAdmin):
    list_display = DefaultGroupAdmin.list_display + ('codename', 'description',)  # type: ignore[assignment]
    inlines = (GroupProfileInline, TechnicalDomainGroupScopeInline)
    form = GroupPermissionBundleAdminForm
    fieldsets = (
        ('基本信息', {'fields': ('name',)}),
        ('业务权限包', {'fields': ('selected_permission_bundles',)}),
        ('高级：额外原生 Django 权限', {'fields': ('explicit_permissions',), 'classes': ('collapse',)}),
    )

    def codename(self, obj):
        return getattr(getattr(obj, 'profile', None), 'codename', "")
    codename.short_description = '英文标识'  # type: ignore[attr-defined]

    def description(self, obj):
        return getattr(getattr(obj, 'profile', None), 'description', "")
    description.short_description = '描述'  # type: ignore[attr-defined]

    def save_related(self, request, form, formsets, change):
        super().save_related(request, form, formsets, change)
        sync_group_permission_assignments(
            form.instance,
            form.cleaned_data.get('selected_permission_bundles'),
            form.cleaned_data.get('explicit_permissions'),
        )


# 先注销默认的 UserAdmin 再用自定义的重新注册
admin.site.unregister(User)
admin.site.register(User, CustomUserAdmin)
# admin.site.register(UserProfile)
admin.site.unregister(Group)
admin.site.register(Group, CustomGroupAdmin)
