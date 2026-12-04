import uuid
from django.contrib.auth.models import AbstractUser
from django.db import models

class User(AbstractUser):
    class Role(models.TextChoices):
        CUSTOMER = 'customer', '客戶'
        EMPLOYEE = 'employee', '員工'
        ADMIN = 'admin', '管理員'

    role = models.CharField(max_length=12, choices=Role.choices, default=Role.CUSTOMER)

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
        return self.all() if user.is_manager else self.filter(members=user, active=True).distinct()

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
        return user.is_active and (user.is_manager or (user.role == User.Role.EMPLOYEE and self.active and self.members.filter(pk=user.pk).exists()))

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
