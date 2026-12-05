import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models

class User(AbstractUser):
    class Role(models.TextChoices):
        CUSTOMER = 'customer', '客戶'
        EMPLOYEE = 'employee', '員工'
        ADMIN = 'admin', '管理員'

    role = models.CharField(max_length=12, choices=Role.choices, default=Role.CUSTOMER)
    company = models.CharField('所屬公司／品牌', max_length=160, blank=True, default='')

    @property
    def is_manager(self):
        return self.is_active and (self.is_superuser or self.role == self.Role.ADMIN)

    @property
    def display_name(self):
        return self.get_full_name() or self.username

class ProjectQuerySet(models.QuerySet):
    def visible_to(self, user):
        if not user.is_authenticated or not user.is_active:
            return self.none()
        if user.is_manager:
            return self.all()
        if user.role == User.Role.EMPLOYEE:
            # 授權員工可檢視啟用與封存專案（封存專案由 can_write 鎖定為唯讀）
            return self.filter(members=user).distinct()
        return self.filter(members=user, active=True).distinct()

class Project(models.Model):
    name = models.CharField('專案名稱', max_length=160)
    client = models.CharField('客戶／品牌團隊', max_length=160)
    primary_brand = models.CharField('主要品牌', max_length=80, default='LG')
    description = models.TextField('專案說明', blank=True)
    active = models.BooleanField('啟用', default=True)
    members = models.ManyToManyField(User, through='Membership', related_name='projects')
    current_version = models.ForeignKey('ImportVersion', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    objects = ProjectQuerySet.as_manager()

    class Meta:
        ordering = ['name', 'pk']

    def __str__(self):
        return self.name

    @property
    def brand_badge(self):
        text = (self.primary_brand or '').strip()
        if not text:
            return 'BM'
        if text.isascii():
            words = [w for w in text.replace('-', ' ').replace('_', ' ').split() if w]
            if len(words) >= 2:
                return (words[0][0] + words[1][0]).upper()
            uppers = [c for c in text if c.isupper()]
            if len(uppers) >= 2:
                return ''.join(uppers[:2])
            return text[:2].upper()
        return text[:2]

    def can_write(self, user):
        # 封存（停用）專案連同管理員一併鎖定唯讀，需先於「設定與授權」重新啟用後方可更新
        if not user.is_active or not self.active:
            return False
        return user.is_manager or (user.role == User.Role.EMPLOYEE and self.members.filter(pk=user.pk).exists())

class Membership(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    user = models.ForeignKey(User, on_delete=models.CASCADE)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'user'], name='unique_project_member')]

def import_path(instance, filename):
    return f'projects/{instance.project_id}/{instance.pk}.xlsx'

class ImportVersion(models.Model):
    class Status(models.TextChoices):
        DRAFT = 'draft', '待確認'
        PUBLISHED = 'published', '已發布'

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='versions')
    original_file = models.FileField(upload_to=import_path, max_length=240)
    original_name = models.CharField(max_length=240)
    file_sha256 = models.CharField(max_length=64)
    created_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)
    published_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)
    base_version = models.ForeignKey('self', null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    staged_data = models.JSONField(default=list, blank=True)
    review = models.JSONField(default=dict, blank=True)
    summary = models.JSONField(default=dict, blank=True)
    records = models.ManyToManyField('RecordRevision', related_name='versions')

    class Meta:
        ordering = ['-created_at']

    @property
    def short_id(self):
        return str(self.pk)[:8]

class RecordRevision(models.Model):
    class Kind(models.TextChoices):
        VOICE = 'voice', '品牌聲量'
        COMPETITOR = 'competitor', '競品聲量'
        EXECUTION = 'execution', '平衡置入'

    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    kind = models.CharField(max_length=12, choices=Kind.choices)
    record_key = models.CharField(max_length=64)
    digest = models.CharField(max_length=64)
    date = models.DateField(db_index=True)
    platform = models.CharField(max_length=100)
    rating = models.CharField(max_length=100, blank=True)
    payload = models.JSONField()
    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'kind', 'record_key', 'digest'], name='unique_record_revision')]
        indexes = [models.Index(fields=['project', 'kind', 'date'], name='record_project_kind_date')]


def screenshot_path(instance, filename):
    ext = (instance.extension or 'png').lstrip('.').lower()
    return f'projects/{instance.override.project_id}/screenshots/{instance.pk}.{ext}'


class RecordOverride(models.Model):
    """單篇紀錄的人工修訂與欄位鎖定表；鎖定之欄位在日後重新上傳 Excel 時不會被覆蓋。"""
    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='record_overrides')
    kind = models.CharField(max_length=12, choices=RecordRevision.Kind.choices)
    record_key = models.CharField(max_length=64)
    alt_record_key = models.CharField(max_length=64, blank=True, default='', db_index=True)
    url_locked = models.BooleanField(default=False)
    url = models.TextField(blank=True, default='')
    rating_locked = models.BooleanField(default=False)
    rating = models.CharField(max_length=100, blank=True, default='')
    body_locked = models.BooleanField(default=False)
    body = models.TextField(blank=True, default='')
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['project', 'kind', 'record_key'], name='unique_record_override'),
        ]
        indexes = [
            models.Index(fields=['project', 'kind', 'alt_record_key'], name='override_project_kind_alt'),
        ]


class RecordScreenshot(models.Model):
    """單篇紀錄的手動上傳截圖（私有存放於 MEDIA_ROOT，經權限驗證端點輸出）。"""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    override = models.ForeignKey(RecordOverride, on_delete=models.CASCADE, related_name='screenshots')
    image = models.FileField(upload_to=screenshot_path, max_length=240)
    original_name = models.CharField(max_length=240, blank=True, default='')
    content_type = models.CharField(max_length=40, default='image/png')
    extension = models.CharField(max_length=10, default='png')
    size_bytes = models.PositiveIntegerField(default=0)
    uploaded_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['created_at', 'pk']

class SentimentAlias(models.Model):
    project = models.ForeignKey(Project, on_delete=models.CASCADE)
    source = models.CharField(max_length=100)
    target = models.CharField(max_length=100)
    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'source'], name='unique_project_alias')]

class AuditEvent(models.Model):
    project = models.ForeignKey(Project, null=True, blank=True, on_delete=models.SET_NULL)
    actor = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)
    action = models.CharField(max_length=40)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        ordering = ['-created_at']

class LoginAttempt(models.Model):
    key = models.CharField(max_length=64, unique=True)
    attempts = models.PositiveIntegerField(default=0)
    started_at = models.DateTimeField()


class AISettings(models.Model):
    """全站 AI API 設定（單筆設定，支援分供應商加密儲存金鑰與分模型記憶單價）。"""
    class Provider(models.TextChoices):
        GEMINI = 'gemini', 'Google（Gemini）'
        OPENAI = 'openai', 'OpenAI'
        ANTHROPIC = 'anthropic', 'Anthropic（Claude）'
        COMPATIBLE = 'compatible', 'OpenAI 相容端點'

    class ThinkingLevel(models.TextChoices):
        OFF = 'off', '關閉（建議，省錢又快）'
        LOW = 'low', '低'
        MEDIUM = 'medium', '中'
        DEFAULT = 'default', '由模型決定'

    enabled = models.BooleanField('啟用 AI 分析', default=False)
    provider = models.CharField('AI 供應商', max_length=20, choices=Provider.choices, default=Provider.GEMINI)
    api_key_encrypted = models.TextField(blank=True, default='')
    api_key_hint = models.CharField(max_length=40, blank=True, default='')
    model_name = models.CharField('模型名稱', max_length=120, default='gemini-2.5-flash')
    base_url = models.URLField('自訂 API 端點（選填）', max_length=300, blank=True, default='')
    thinking_level = models.CharField('思考程度', max_length=12, choices=ThinkingLevel.choices, default=ThinkingLevel.OFF)
    input_price_per_million = models.DecimalField('輸入單價（USD / 每百萬 Token）', max_digits=10, decimal_places=4, default=0)
    output_price_per_million = models.DecimalField('輸出單價（USD / 每百萬 Token）', max_digits=10, decimal_places=4, default=0)
    provider_configs = models.JSONField(default=dict, blank=True)
    model_prices = models.JSONField(default=dict, blank=True)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    @classmethod
    def get_solo(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj


class ProjectAIAnalysis(models.Model):
    """各專案分區間（本週／本月／本季）AI 輿情分析，區分草稿與已發布內容。"""
    class Period(models.TextChoices):
        WEEK = 'week', '本週'
        MONTH = 'month', '本月'
        QUARTER = 'quarter', '本季'

    project = models.ForeignKey(Project, on_delete=models.CASCADE, related_name='ai_analyses')
    period = models.CharField('分析範圍', max_length=12, choices=Period.choices, default=Period.MONTH)
    draft_summary = models.TextField('草稿：本期資料摘要', blank=True, default='')
    draft_alerts = models.TextField('草稿：可能提醒與預警', blank=True, default='')
    draft_date_from = models.DateField(null=True, blank=True)
    draft_date_to = models.DateField(null=True, blank=True)
    draft_period = models.CharField(max_length=12, choices=Period.choices, default=Period.MONTH)
    draft_generated_at = models.DateTimeField(null=True, blank=True)
    draft_model = models.CharField(max_length=120, blank=True, default='')
    draft_prompt_tokens = models.PositiveIntegerField(default=0)
    draft_output_tokens = models.PositiveIntegerField(default=0)
    draft_estimated_cost = models.DecimalField(max_digits=12, decimal_places=6, default=0)
    published = models.BooleanField('於前台顯示', default=False)
    published_summary = models.TextField('已發布：本期資料摘要', blank=True, default='')
    published_alerts = models.TextField('已發布：可能提醒與預警', blank=True, default='')
    published_date_from = models.DateField(null=True, blank=True)
    published_date_to = models.DateField(null=True, blank=True)
    published_period = models.CharField(max_length=12, choices=Period.choices, default=Period.MONTH)
    published_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    class Meta:
        constraints = [models.UniqueConstraint(fields=['project', 'period'], name='unique_project_ai_period')]


class EmailTemplateSettings(models.Model):
    """全站信件範本設定（單筆設定，供管理員於後台隨時自訂通知信與密碼重設信格式）。"""
    update_subject = models.CharField('專案更新通知信主旨', max_length=200, blank=True, default='')
    update_body = models.TextField('專案更新通知信內文', blank=True, default='')
    reset_subject = models.CharField('忘記密碼重設信主旨', max_length=200, blank=True, default='')
    reset_body = models.TextField('忘記密碼重設信內文', blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name='+')

    @classmethod
    def get_solo(cls):
        from .email_templates import (
            DEFAULT_RESET_BODY,
            DEFAULT_RESET_SUBJECT,
            DEFAULT_UPDATE_BODY,
            DEFAULT_UPDATE_SUBJECT,
        )
        obj, _ = cls.objects.get_or_create(
            pk=1,
            defaults={
                'update_subject': DEFAULT_UPDATE_SUBJECT,
                'update_body': DEFAULT_UPDATE_BODY,
                'reset_subject': DEFAULT_RESET_SUBJECT,
                'reset_body': DEFAULT_RESET_BODY,
            },
        )
        return obj

