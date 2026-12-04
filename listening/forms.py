from django import forms
from django.contrib.auth import password_validation
from django.db.models import Q
from .excel import STANDARD_RATINGS
from .models import Project, User, SentimentAlias

class StyledForm:
    def style_fields(self):
        for field in self.fields.values():
            if not isinstance(field.widget, (forms.CheckboxInput, forms.CheckboxSelectMultiple)):
                field.widget.attrs['class'] = 'field-input'

class MemberChoiceField(forms.ModelMultipleChoiceField):
    def label_from_instance(self, obj):
        suffix = '（已停用）' if not obj.is_active else ''
        return f'{obj.display_name}（{obj.username}）{suffix}'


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
            self.fields['members'].queryset = base.filter(Q(is_active=True) | Q(pk__in=existing_ids)).order_by('-is_active', 'username')
            self.fields['members'].initial = self.instance.members.all()
        else:
            self.fields['members'].queryset = base.filter(is_active=True).order_by('username')
        self.style_fields()

class AccountForm(StyledForm, forms.ModelForm):
    password = forms.CharField(label='新密碼', required=False, widget=forms.PasswordInput, help_text='至少 8 字元（不可為常見弱密碼或純數字）；編輯時留白會保留原密碼。')
    password_confirm = forms.CharField(label='再次輸入密碼', required=False, widget=forms.PasswordInput)
    projects = forms.ModelMultipleChoiceField(label='可存取的專案', queryset=Project.objects.all(), required=False, widget=forms.CheckboxSelectMultiple)
    class Meta:
        model = User
        fields = ['username', 'first_name', 'email', 'role', 'is_active']
        labels = {'username': '登入帳號', 'first_name': '姓名／團隊名稱', 'email': '電子郵件', 'role': '角色', 'is_active': '啟用帳號'}

    def __init__(self, *args, actor=None, **kwargs):
        self.actor = actor
        super().__init__(*args, **kwargs)
        self.fields['email'].required = True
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

class UploadForm(StyledForm, forms.Form):
    file = forms.FileField(label='每日完整 Excel', widget=forms.FileInput(attrs={'accept': '.xlsx'}))
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.style_fields()

class ReviewForm(StyledForm, forms.Form):
    confirm_scope = forms.BooleanField(label='已確認專案、資料涵蓋期間與本次差異')
    confirm_removed = forms.BooleanField(label='確認讓新版缺少的舊紀錄從目前發布版本移除（舊版仍保留）', required=False)
    def __init__(self, version, *args, **kwargs):
        self.version = version
        super().__init__(*args, **kwargs)
        aliases = list(SentimentAlias.objects.filter(project=version.project).values_list('target', flat=True))
        for i, item in enumerate(version.review.get('ratings', [])):
            labels = list(dict.fromkeys(item['suggestions'] + list(STANDARD_RATINGS) + aliases + [item['source']]))
            self.fields[f'rating_{i}'] = forms.ChoiceField(label=f'「{item["source"]}」共 {item["count"]} 筆', choices=[('', '請選擇分類')] + [(label, f'保留「{label}」為獨立分類' if label == item['source'] else f'統一為「{label}」') for label in labels], help_text='第一字相同、第二字不同的候選：' + '、'.join(item['suggestions']) if item['suggestions'] else '此評價尚未識別，請確認分類。')
        self.fields['confirm_removed'].required = bool(version.summary.get('removed'))
        self.style_fields()

    def mappings(self):
        return {item['source']: self.cleaned_data[f'rating_{i}'] for i, item in enumerate(self.version.review.get('ratings', []))}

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
