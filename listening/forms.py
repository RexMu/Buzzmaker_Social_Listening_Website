from django import forms
from django.conf import settings
from django.contrib.auth import password_validation
from django.contrib.auth.forms import PasswordResetForm
from django.core.mail import EmailMultiAlternatives
from django.db.models import Q
from django.urls import reverse
from .email_templates import render_reset_email
from .excel import STANDARD_RATINGS
from .models import AISettings, EmailTemplateSettings, Project, ProjectAIAnalysis, SentimentAlias, User


class StyledForm:
    def style_fields(self):
        for field in self.fields.values():
            if not isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                field.widget.attrs['class'] = 'field-input'


class MemberChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        suffix = '（已停用）' if not obj.is_active else ''
        company = f'〔{obj.company}〕' if obj.role == User.Role.CUSTOMER and obj.company else ''
        return f'{company}{obj.display_name}（{obj.username}）{suffix}'


class ProjectForm(StyledForm, forms.ModelForm):
    members = MemberChoiceField(label='可存取的客戶／員工', queryset=User.objects.none(), required=False, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = Project
        fields = ['name', 'client', 'primary_brand', 'description', 'active']
        widgets = {'description': forms.Textarea(attrs={'rows': 3})}

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        base = User.objects.filter(is_superuser=False).exclude(role=User.Role.ADMIN)
        if self.instance.pk:
            existing_ids = list(self.instance.members.values_list('pk', flat=True))
            self.fields['members'].queryset = base.filter(Q(is_active=True) | Q(pk__in=existing_ids)).order_by('-is_active', 'company', 'username')
            self.fields['members'].initial = self.instance.members.all()
        else:
            self.fields['members'].queryset = base.filter(is_active=True).order_by('company', 'username')
        self.style_fields()


class AccountForm(StyledForm, forms.ModelForm):
    password = forms.CharField(label='新密碼', required=False, widget=forms.PasswordInput, help_text='至少 8 字元（不可為常見弱密碼或純數字）；編輯時留白會保留原密碼。')
    password_confirm = forms.CharField(label='再次輸入密碼', required=False, widget=forms.PasswordInput)
    projects = forms.ModelMultipleChoiceField(label='可存取的專案', queryset=Project.objects.all(), required=False, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = User
        fields = ['username', 'first_name', 'email', 'company', 'role', 'is_active']
        labels = {'username': '登入帳號', 'first_name': '姓名／團隊名稱', 'email': '電子郵件', 'company': '所屬公司／品牌（客戶選填）', 'role': '角色', 'is_active': '啟用帳號'}

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        self.fields['email'].required = True
        self.fields['company'].widget.attrs['list'] = 'company-options'
        if not self.instance.pk:
            self.fields['password'].required = True
            self.fields['password_confirm'].required = True
        else:
            self.fields['projects'].initial = self.instance.projects.all()
        self.style_fields()

    def clean(self):
        data = super().clean()
        password = data.get('password')
        if password != data.get('password_confirm'):
            self.add_error('password_confirm', '兩次輸入的密碼不同。')
        if password:
            candidate = User(username=data.get('username', ''), first_name=data.get('first_name', ''), email=data.get('email', ''))
            password_validation.validate_password(password, candidate)
        if self.actor and self.instance.pk == self.actor.pk and not data.get('is_active'):
            self.add_error('is_active', '不能停用目前登入的帳號。')
        if self.instance.pk and self.instance.is_manager:
            losing_manager = (not data.get('is_active')) or (not self.instance.is_superuser and data.get('role') != User.Role.ADMIN)
            if losing_manager:
                other_admins = User.objects.filter(is_active=True).exclude(pk=self.instance.pk).filter(Q(role=User.Role.ADMIN) | Q(is_superuser=True))
                if not other_admins.exists():
                    field = 'is_active' if not data.get('is_active') else 'role'
                    self.add_error(field, '至少需要保留一位啟用的管理員。')
        return data


class CustomerAccountForm(StyledForm, forms.ModelForm):
    """獨立的客戶帳號表單（固定為客戶角色並強化所屬公司分層管理）。"""
    password = forms.CharField(label='新密碼', required=False, widget=forms.PasswordInput, help_text='至少 8 字元（不可為常見弱密碼或純數字）；編輯時留白會保留原密碼。')
    password_confirm = forms.CharField(label='再次輸入密碼', required=False, widget=forms.PasswordInput)
    projects = forms.ModelMultipleChoiceField(label='可檢視的授權專案', queryset=Project.objects.all(), required=False, widget=forms.CheckboxSelectMultiple)

    class Meta:
        model = User
        fields = ['company', 'username', 'first_name', 'email', 'is_active']
        labels = {'company': '所屬公司／品牌', 'username': '登入帳號（可填 Email）', 'first_name': '窗口姓名／稱呼', 'email': '電子郵件（接收更新通知用）', 'is_active': '啟用帳號'}

    def __init__(self, *args, initial_company='', **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['company'].required = True
        self.fields['company'].widget.attrs.update({'list': 'company-options', 'placeholder': '輸入新公司名稱或從既有公司選取'})
        self.fields['email'].required = True
        if not self.instance.pk:
            self.fields['password'].required = True
            self.fields['password_confirm'].required = True
            if initial_company:
                self.fields['company'].initial = initial_company
        else:
            self.fields['projects'].initial = self.instance.projects.all()
        self.style_fields()

    def clean_company(self):
        return (self.cleaned_data.get('company') or '').strip()

    def clean(self):
        data = super().clean()
        password = data.get('password')
        if password != data.get('password_confirm'):
            self.add_error('password_confirm', '兩次輸入的密碼不同。')
        if password:
            candidate = User(username=data.get('username', ''), first_name=data.get('first_name', ''), email=data.get('email', ''))
            password_validation.validate_password(password, candidate)
        return data


class UploadForm(StyledForm, forms.Form):
    file = forms.FileField(label='每日完整 Excel', widget=forms.FileInput(attrs={'accept': '.xlsx'}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class ReviewForm(StyledForm, forms.Form):
    confirm_scope = forms.BooleanField(label='已確認專案、資料涵蓋期間與本次差異')
    notify_customers = forms.BooleanField(label='發布後寄送更新通知信給專案客戶', required=False)

    def __init__(self, version, *args, **kwargs):
        self.version = version
        self.removed_count = int(version.summary.get('removed') or 0)
        super().__init__(*args, **kwargs)
        aliases = list(SentimentAlias.objects.filter(project=version.project).values_list('target', flat=True))
        for i, item in enumerate(version.review.get('ratings', [])):
            labels = list(dict.fromkeys(item['suggestions'] + list(STANDARD_RATINGS) + aliases + [item['source']]))
            self.fields[f'rating_{i}'] = forms.ChoiceField(
                label=f'「{item["source"]}」共 {item["count"]} 筆',
                choices=[('', '請選擇分類')] + [(label, f'保留「{label}」為獨立分類' if label == item['source'] else f'統一為「{label}」') for label in labels],
                help_text='第一字相同、第二字不同的候選：' + '、'.join(item['suggestions']) if item['suggestions'] else '此評價尚未識別，請確認分類。',
            )
        # 僅在確實缺少舊紀錄時顯示紅色警示勾選框，並預設勾選「保留舊資料僅追加」
        if self.removed_count > 0:
            self.fields['keep_existing'] = forms.BooleanField(
                label=f'本次上傳資料量少於目前總數（缺少 {self.removed_count} 筆），可能未包含舊紀錄，是否保留舊資料僅追加上傳筆數？',
                required=False,
                initial=True,
                help_text='保持勾選會自動保留舊紀錄並以新版更新重複或小幅修改的項目；取消勾選則會將缺少的舊紀錄自目前版本移除（舊版仍保留於歷史紀錄）。',
            )
        has_smtp = bool(settings.EMAIL_HOST)
        # 預設改為不勾選，由操作人員視當次更新需求決定是否寄送通知信
        self.fields['notify_customers'].initial = False
        self.fields['notify_customers'].help_text = (
            '勾選後將逐封獨立寄出專案更新摘要給已授權且啟用中的客戶帳號。'
            if has_smtp
            else '目前尚未在 .env 設定 SMTP 寄信服務；勾選後發布仍會成功，但不會實際寄出信件。'
        )
        self.style_fields()

    def mappings(self):
        return {item['source']: self.cleaned_data[f'rating_{i}'] for i, item in enumerate(self.version.review.get('ratings', []))}


class AISettingsForm(StyledForm, forms.ModelForm):
    api_key = forms.CharField(label='此供應商的 API Key', required=False, widget=forms.PasswordInput(render_value=False), help_text='以加密格式依供應商獨立儲存；編輯時留白會保留該供應商原金鑰。')
    input_price_per_million = forms.DecimalField(label='輸入單價（US$ / 百萬 Token）', required=False, min_value=0, max_digits=10, decimal_places=4, widget=forms.NumberInput(attrs={'step': '0.0001', 'min': '0', 'placeholder': '請填入官網價格'}))
    output_price_per_million = forms.DecimalField(label='輸出單價（US$ / 百萬 Token）', required=False, min_value=0, max_digits=10, decimal_places=4, widget=forms.NumberInput(attrs={'step': '0.0001', 'min': '0', 'placeholder': '請填入官網價格'}))

    class Meta:
        model = AISettings
        fields = ['enabled', 'provider', 'model_name', 'base_url', 'thinking_level', 'input_price_per_million', 'output_price_per_million']
        widgets = {
            'base_url': forms.URLInput(attrs={'placeholder': '選填；使用 OpenAI 相容端點時必填，例如 https://openrouter.ai/api/v1'}),
            'model_name': forms.TextInput(attrs={'placeholder': '輸入模型名稱（如 gemini-2.5-flash）'}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class ProjectAIAnalyzeForm(StyledForm, forms.Form):
    period = forms.ChoiceField(label='選擇 AI 分析區間', choices=ProjectAIAnalysis.Period.choices)

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class ProjectAIPublishForm(StyledForm, forms.Form):
    summary = forms.CharField(label='本期資料摘要（可自由微調潤飾）', widget=forms.Textarea(attrs={'rows': 6}))
    alerts = forms.CharField(label='可能提醒與風險預警（可自由微調潤飾）', required=False, widget=forms.Textarea(attrs={'rows': 5}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class ConfiguredPasswordResetForm(PasswordResetForm):
    """使用後台「信件範本」設定的主旨與內文寄出忘記密碼重設信。"""
    def send_mail(self, subject_template_name, email_template_name, context, from_email, to_email, html_email_template_name=None):
        user = context.get('user')
        reset_path = reverse('password_reset_confirm', kwargs={'uidb64': context['uid'], 'token': context['token']})
        reset_url = f"{context['protocol']}://{context['domain']}{reset_path}"
        tpl_cfg = EmailTemplateSettings.get_solo()
        subject, body = render_reset_email(
            tpl_cfg,
            display_name=user.display_name if user else '',
            username=user.username if user else '',
            reset_url=reset_url,
        )
        email_message = EmailMultiAlternatives(subject, body, from_email, [to_email])
        email_message.send()


class EmailTemplateSettingsForm(StyledForm, forms.ModelForm):
    """管理員後台自訂信件範本表單。"""
    class Meta:
        model = EmailTemplateSettings
        fields = ['update_subject', 'update_body', 'reset_subject', 'reset_body']
        widgets = {
            'update_subject': forms.TextInput(attrs={'placeholder': '例如：【BuzzMaker 輿情更新】{專案名稱} 數據已更新（截至 {結束日期}）'}),
            'update_body': forms.Textarea(attrs={'rows': 10}),
            'reset_subject': forms.TextInput(attrs={'placeholder': '例如：Social Listening 密碼重設'}),
            'reset_body': forms.Textarea(attrs={'rows': 8}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['update_subject'].required = True
        self.fields['update_body'].required = True
        self.fields['reset_subject'].required = True
        self.fields['reset_body'].required = True
        self.style_fields()


class EmailTestForm(StyledForm, forms.Form):
    """後台寄送測試信表單。"""
    template_kind = forms.ChoiceField(
        label='測試範本',
        choices=[('update', '專案數據更新通知信'), ('reset', '忘記密碼重設信')],
        initial='update',
    )
    recipient = forms.EmailField(label='測試收件信箱', widget=forms.EmailInput(attrs={'placeholder': 'name@yourcompany.com'}))

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()


class RecordOverrideForm(StyledForm, forms.Form):
    """單篇紀錄人工修訂表單（編輯連結／評價／內文；截圖由 multipart 檔案欄位處理）。"""
    url = forms.CharField(
        label='原文連結',
        required=False,
        max_length=2000,
        widget=forms.URLInput(attrs={'placeholder': 'https://...（留白可清空連結）'}),
    )
    rating = forms.ChoiceField(label='評價分類', required=False)
    body = forms.CharField(
        label='文章內文',
        required=False,
        widget=forms.Textarea(attrs={'rows': 6, 'placeholder': '可補填或修正文章內文（儲存後鎖定，不會被後續 Excel 覆蓋）'}),
    )

    def __init__(self, *args, record=None, rating_choices=(), **kwargs):
        self.record = record
        super().__init__(*args, **kwargs)
        if record and record.kind == 'competitor':
            self.fields.pop('rating', None)
            self.fields.pop('body', None)
        else:
            choices = list(dict.fromkeys([c for c in rating_choices if c]))
            self.fields['rating'].choices = [('', '（未分類／留白）')] + [(c, c) for c in choices]
        self.style_fields()


class BackupRestoreVerifyForm(StyledForm, forms.Form):
    """線上還原二次安全驗證表單（需輸入管理員密碼與 RESTORE 確認字）。"""
    password = forms.CharField(
        label='目前管理員密碼',
        widget=forms.PasswordInput(attrs={'autocomplete': 'current-password', 'placeholder': '請輸入目前登入的管理員密碼'}),
    )
    confirm_text = forms.CharField(
        label='輸入 RESTORE 確認覆寫還原',
        max_length=20,
        widget=forms.TextInput(attrs={'placeholder': '請輸入 RESTORE', 'autocomplete': 'off'}),
    )

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        self.style_fields()

    def clean_password(self):
        pwd = self.cleaned_data.get('password') or ''
        if not self.actor or not self.actor.check_password(pwd):
            raise forms.ValidationError('管理員密碼不正確，請重新輸入。')
        return pwd

    def clean_confirm_text(self):
        val = (self.cleaned_data.get('confirm_text') or '').strip().upper()
        if val != 'RESTORE':
            raise forms.ValidationError('請正確輸入 RESTORE 以確認執行還原。')
        return val


class BackupUploadRestoreForm(BackupRestoreVerifyForm):
    """從電腦上傳完整備份 .zip 檔進行線上還原的表單。"""
    backup_file = forms.FileField(
        label='完整備份檔案（.zip）',
        widget=forms.FileInput(attrs={'accept': '.zip'}),
    )

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.order_fields(['backup_file', 'password', 'confirm_text'])
        self.style_fields()


class FilterForm(StyledForm, forms.Form):
    start = forms.DateField(label='起始日期', widget=forms.DateInput(attrs={'type': 'date'}))
    end = forms.DateField(label='結束日期', widget=forms.DateInput(attrs={'type': 'date'}))
    period = forms.ChoiceField(label='統計粒度', choices=[('day', '日'), ('week', '週'), ('month', '月')])
    search = forms.CharField(label='搜尋標題／內文／帳號', required=False, max_length=200)
    platform = forms.ChoiceField(label='平台', required=False)
    rating = forms.ChoiceField(label='評價', required=False)

    def __init__(self, *args, platforms=(), ratings=(), **kwargs):
        super().__init__(*args, **kwargs)
        self.fields['platform'].choices = [('', '全部平台')] + [(s, s) for s in platforms]
        self.fields['rating'].choices = [('', '全部評價')] + [(s, s) for s in ratings if s]
        self.style_fields()

    def clean(self):
        data = super().clean()
        if data.get('start') and data.get('end') and data['start'] > data['end']:
            raise forms.ValidationError('起始日期不可晚於結束日期。')
        if data.get('start') and data.get('end') and (data['end'] - data['start']).days > 3660:
            raise forms.ValidationError('一次查詢最多十年，請縮小日期範圍。')
        return data
