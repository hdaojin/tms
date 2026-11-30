import uuid

from django.conf import settings
from django.db import models
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Group, Permission
from django.core.validators import RegexValidator
from core.models import AuditedModel, TimestampedModel


class PasswordResetGrant(TimestampedModel):
    id = models.UUIDField("授权标识", primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+", verbose_name="目标用户",
    )
    issued_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+", verbose_name="签发人",
    )
    token_digest = models.CharField("令牌摘要", max_length=64, unique=True)
    password_fingerprint = models.CharField("签发时密码状态摘要", max_length=64)
    expires_at = models.DateTimeField("过期时间")
    used_at = models.DateTimeField("使用时间", null=True, blank=True)
    revoked_at = models.DateTimeField("撤销时间", null=True, blank=True)
    reason = models.CharField("核验备注", max_length=200, blank=True)

    class Meta:
        verbose_name = "密码重置授权"
        verbose_name_plural = "密码重置授权"
        indexes = [models.Index(fields=["user", "-created_at"], name="reset_grant_user_created")]
        constraints = [
            models.UniqueConstraint(
                fields=["user"],
                condition=models.Q(used_at__isnull=True, revoked_at__isnull=True),
                name="reset_grant_one_open_per_user",
            ),
            models.CheckConstraint(
                condition=models.Q(expires_at__gt=models.F("created_at")),
                name="reset_grant_expiry_after_creation",
            ),
        ]

# Create your models here.

class UserProfile(models.Model):
    class Gender(models.TextChoices):
        MALE = 'M', '男'
        FEMALE = 'F', '女'
        # SECRET = 'S', '保密'

    user = models.OneToOneField(get_user_model(), on_delete=models.CASCADE, related_name='profile')
    student_id = models.CharField('学号', max_length=50, null=True, blank=True, unique=True)
    name_pronunciation = models.CharField('姓名全拼', max_length=100, null=True, blank=True)
    name_disambiguation = models.CharField('姓名区分备注', max_length=80, blank=True, default='',
                                          help_text='仅超级管理员可修改。登录后有权查看姓名的用户会同时看到此备注，请填写适合展示的身份标识。')
    gender = models.CharField('性别', max_length=1, choices=Gender.choices, null=True, blank=True)
    birth_date = models.DateField('出生日期', null=True, blank=True)
    phone_number = models.CharField('电话号码', max_length=20, null=True, blank=True)
    id_number = models.CharField('身份证号', max_length=50, null=True, blank=True)
    emergency_contact = models.CharField('紧急联系人', max_length=100, null=True, blank=True)
    emergency_contact_phone = models.CharField('紧急联系人电话', max_length=20, null=True, blank=True)
    emergency_contact_relation = models.CharField('紧急联系人关系', max_length=50, null=True, blank=True)
    address = models.CharField('家庭住址', max_length=200, null=True, blank=True)
    original_class = models.CharField('原班级', max_length=100, null=True, blank=True)
    original_headteacher = models.CharField('原班主任', max_length=100, null=True, blank=True)
    original_headteacher_phone = models.CharField('原班主任电话', max_length=20, null=True, blank=True)
    school_dormitory = models.CharField('学校宿舍', max_length=100, null=True, blank=True)
    join_date = models.DateField('入读精英班日期', null=True, blank=True)
    leave_date = models.DateField('离开精英班日期', null=True, blank=True)
    notes = models.TextField('备注', null=True, blank=True)

    locked = models.BooleanField('信息锁定', default=False, help_text='锁定后用户无法修改个人资料。')
    selected_permission_bundles = models.JSONField(
        '业务权限包',
        default=list,
        blank=True,
        help_text='后台授权时勾选的业务权限包编码列表。',
    )
    explicit_permissions = models.ManyToManyField(
        Permission,
        blank=True,
        related_name="+",
        verbose_name="额外原生权限",
        help_text="不属于业务权限包、但需要直接授予当前用户的 Django 权限。",
    )

    class Meta:
        verbose_name = '用户信息'
        verbose_name_plural = '用户信息'
        permissions = [
            ("view_all_profiles", "能查看所有人资料"),
        ]

    def __str__(self):
        return f"{self.user.username} 的信息"



# group codename 必须满足 Unix/Linux 系统组名规范

name_validator = RegexValidator(
    regex=r'^[a-zA-Z][a-zA-Z0-9_]{1,30}$',
    message='codename 必须以字母开头, 后续字符可以是字母、数字或下划线, 且长度不超过30个字符。'
)


class GroupProfile(models.Model):
    group = models.OneToOneField(Group, on_delete=models.CASCADE, related_name='profile')
    codename = models.SlugField('英文标识', 
                                max_length=30, 
                                unique=True,
                                blank=True,
                                validators=[name_validator],
                                help_text='用于脚本或系统集成的组codename, 必须以字母开头, 后续字符可以是字母、数字或下划线, 且长度不超过30个字符, 如: coach。'
                                )
    description = models.TextField('描述', null=True, blank=True)
    selected_permission_bundles = models.JSONField(
        '业务权限包',
        default=list,
        blank=True,
        help_text='后台授权时勾选的业务权限包编码列表。',
    )
    explicit_permissions = models.ManyToManyField(
        Permission,
        blank=True,
        related_name="+",
        verbose_name="额外原生权限",
        help_text="不属于业务权限包、但需要直接授予当前用户组的 Django 权限。",
    )

    class Meta:
        verbose_name = '用户组信息'
        verbose_name_plural = '用户组信息'    

    def __str__(self):
        return f"{self.group.name} 的信息"

class RegistrationInvitation(AuditedModel):
    code_digest = models.CharField("邀请码摘要", max_length=64, unique=True, editable=False)
    expires_at = models.DateTimeField("到期时间")
    max_uses = models.PositiveSmallIntegerField("注册名额")
    used_count = models.PositiveSmallIntegerField("已用名额", default=0)
    revoked_at = models.DateTimeField("撤销时间", null=True, blank=True)

    class Meta:
        verbose_name = "注册邀请"
        verbose_name_plural = "注册邀请"
        ordering = ("-created_at", "-pk")
        constraints = [
            models.CheckConstraint(
                condition=models.Q(max_uses__gte=1, max_uses__lte=50, used_count__lte=models.F("max_uses")),
                name="registration_invitation_valid_quota",
            ),
        ]


class RegistrationInvitationUse(TimestampedModel):
    invitation = models.ForeignKey(
        RegistrationInvitation, on_delete=models.PROTECT, related_name="registrations", verbose_name="注册邀请",
    )
    user = models.OneToOneField(
        get_user_model(), on_delete=models.SET_NULL, null=True, related_name="registration_invitation_use",
        verbose_name="注册账号",
    )

    class Meta:
        verbose_name = "邀请使用记录"
        verbose_name_plural = "邀请使用记录"


class RegistrationSubmissionWindow(TimestampedModel):
    started_at = models.DateTimeField("窗口开始时间")
    submissions = models.PositiveIntegerField("提交次数", default=0)

    class Meta:
        verbose_name = "注册限速窗口"
        verbose_name_plural = "注册限速窗口"
