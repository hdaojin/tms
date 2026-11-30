from django import forms
from django.contrib.auth.forms import UserCreationForm, AuthenticationForm, PasswordChangeForm, SetPasswordForm
from django.contrib.auth.models import User
from core.utils.forms import StyledFormMixin
from .models import UserProfile
from .services.registration import DEFAULT_INVITATION_HOURS, MAX_INVITATION_HOURS, MAX_INVITATION_USES


class StyledPasswordChangeForm(StyledFormMixin, PasswordChangeForm):
    pass


class StyledSetPasswordForm(StyledFormMixin, SetPasswordForm):
    pass


class PasswordResetLinkIssueForm(StyledFormMixin, forms.Form):
    identity_verified = forms.BooleanField(
        label="我已通过当面沟通或其他可信方式核实该用户身份，确认本次密码重置申请属于该用户本人。",
    )
    reason = forms.CharField(label="核验备注", max_length=200, required=False)


class CustomAuthenticationForm(StyledFormMixin, AuthenticationForm):
    """自定义登录表单，用于首页登录"""
    username = forms.CharField(
        max_length=254,
        label="用户名",
        widget=forms.TextInput(attrs={
            'placeholder': '输入用户名',
            'autocomplete': 'username',
        })
    )
    password = forms.CharField(
        label="密码",
        strip=False,
        widget=forms.PasswordInput(attrs={
            'placeholder': '输入密码',
            'autocomplete': 'current-password',
        })
    )

    # error_messages = {
    #     'invalid_login': '用户名或密码错误，请重试。',
    #     'inactive': '此账户已被禁用。',
    # }


class CustomUserCreationForm(StyledFormMixin, UserCreationForm):
    """
    自定义用户注册表单，添加姓、名和邀请码字段。
    """
    username = forms.RegexField(
        regex=r"\A[A-Za-z0-9_]+\Z",
        min_length=3,
        max_length=32,
        label="用户名",
        help_text="必填。用户名须为 3～32 个字符，只能使用英文字母、数字和下划线（_）。",
        error_messages={"invalid": "用户名只能使用英文字母、数字和下划线（_）。"},
        widget=forms.TextInput(attrs={"autocomplete": "username", "autocapitalize": "none"}),
    )
    last_name = forms.CharField(
        max_length=150, 
        required=True, 
        label="姓",
        widget=forms.TextInput(attrs={
            'placeholder': '姓',
        })
    )
    first_name = forms.CharField(
        max_length=150, 
        required=True, 
        label="名",
        widget=forms.TextInput(attrs={
            'placeholder': '名',
        })
    )
    invitation_code = forms.CharField(
        max_length=100, 
        required=True, 
        label="邀请码",
        help_text="请填写管理员提供的邀请码（复制粘贴即可）。",
        widget=forms.PasswordInput(attrs={
            'placeholder': '粘贴邀请码',
        })
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        # 为默认字段添加 DaisyUI 样式
        self.fields['username'].widget.attrs.update({
            'placeholder': '用户名',
        })
        self.fields['password1'].widget.attrs.update({
            'placeholder': '密码',
        })
        self.fields['password2'].widget.attrs.update({
            'placeholder': '请再次填写密码',
        })

    class Meta:
        model = User
        fields = ("username", "last_name", "first_name", "invitation_code", "password1", "password2")


class RegistrationInvitationForm(StyledFormMixin, forms.Form):
    hours = forms.IntegerField(
        label="有效期（小时）", min_value=1, max_value=MAX_INVITATION_HOURS, initial=DEFAULT_INVITATION_HOURS,
        help_text=f"默认 {DEFAULT_INVITATION_HOURS} 小时，最多 {MAX_INVITATION_HOURS} 小时。",
    )
    max_uses = forms.IntegerField(
        label="注册名额", min_value=1, max_value=MAX_INVITATION_USES, initial=1,
        help_text=f"默认 1 人，最多 {MAX_INVITATION_USES} 人。",
    )


class ProfileForm(StyledFormMixin, forms.ModelForm):
    """用户资料表单，用于编辑用户的个人信息。"""
    email = forms.EmailField(
        label="邮箱", required=False, max_length=254,
        widget=forms.EmailInput(attrs={"form": "profile-form"}),
    )
    class Meta:
        model = UserProfile
        # 不包含 user，一般在视图里用 request.user.profile 绑定
        fields = [
            "student_id",
            "name_pronunciation",
            "name_disambiguation",
            "gender",
            "birth_date",
            "phone_number",
            "id_number",
            "emergency_contact",
            "emergency_contact_phone",
            "emergency_contact_relation",
            "address",
            "original_class",
            "original_headteacher",
            "original_headteacher_phone",
            "school_dormitory",
            "join_date",
            "leave_date",
            "notes",
        ]
        widgets = {
            "student_id": forms.TextInput(attrs={"placeholder": "学号"}),
            "name_pronunciation": forms.TextInput(attrs={"placeholder": "姓名全拼"}),
            "gender": forms.Select(attrs={"class":"select select-sm select-ghost"}),
            "birth_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "phone_number": forms.TextInput(attrs={"placeholder": "电话号码"}),
            "id_number": forms.TextInput(attrs={"placeholder": "你的身份证号码"}),
            "emergency_contact": forms.TextInput(attrs={"placeholder": "紧急联系人姓名"}),
            "emergency_contact_phone": forms.TextInput(attrs={"placeholder": "紧急联系人电话"}),
            "emergency_contact_relation": forms.TextInput(attrs={"placeholder": "与紧急联系人的关系"}),
            "address": forms.TextInput(attrs={"placeholder": "详细家庭住址，具体到门牌号"}),
            "original_class": forms.TextInput(attrs={"placeholder": "原班级名称"}),
            "original_headteacher": forms.TextInput(attrs={"placeholder": "原班主任姓名"}),
            "original_headteacher_phone": forms.TextInput(attrs={"placeholder": "原班主任联系电话"}),
            "school_dormitory": forms.TextInput(attrs={"placeholder": "学校宿舍房间号，如走读则填写“走读”"}),
            "join_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "leave_date": forms.DateInput(attrs={"type": "date"}, format="%Y-%m-%d"),
            "notes": forms.Textarea(attrs={"rows": 4, "placeholder": "其他信息","class":"textarea w-full"}),
        }

    def __init__(self, *args, **kwargs):
        actor = kwargs.pop("actor", None)
        super().__init__(*args, **kwargs)
        if self.instance and self.instance.pk:
            self.initial.setdefault("email", self.instance.user.email)
        self.fields["name_disambiguation"].disabled = not (actor and actor.is_active and actor.is_superuser)
        self.fields["leave_date"].disabled = True
        self.fields["leave_date"].help_text = "由管理员在「管理激活状态与离开日期」中预览并确认。"
        # 锁定后，前台一律禁用填写（不区分管理员）。
        if self.instance and self.instance.pk and self.instance.locked:
            for field in self.fields.values():
                field.disabled = True


    def clean_birth_date(self):
        bd = self.cleaned_data.get("birth_date")
        if bd is not None:
            from django.utils import timezone
            if bd > timezone.localdate():
                raise forms.ValidationError("出生日期不能晚于今天。")
        return bd

    def clean(self):
        cleaned = super().clean()
        join_date = cleaned.get("join_date")
        leave_date = cleaned.get("leave_date")
        if join_date and leave_date and leave_date < join_date:
            self.add_error("leave_date", "离开日期不能早于入读日期。")

        # 锁定后，前台不可修改（无论是否管理员）。管理员须先解锁。
        if self.instance and self.instance.pk and self.instance.locked:
            raise forms.ValidationError("该用户资料已被锁定，无法修改。如需更改，请联系管理员解除锁定后再尝试。")
        
        return cleaned



