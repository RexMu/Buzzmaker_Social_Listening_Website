# 由 Django 5.2.20 自動產生（2026-12-04）

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('listening', '0001_initial'),
    ]

    operations = [
        migrations.AddField(
            model_name='user',
            name='company',
            field=models.CharField(blank=True, default='', max_length=160, verbose_name='所屬公司／品牌'),
        ),
        migrations.CreateModel(
            name='AISettings',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('enabled', models.BooleanField(default=False, verbose_name='啟用 AI 分析')),
                ('provider', models.CharField(choices=[('gemini', 'Google Gemini'), ('openai', 'OpenAI'), ('compatible', 'OpenAI 相容端點')], default='gemini', max_length=20, verbose_name='AI 供應商')),
                ('api_key_encrypted', models.TextField(blank=True, default='')),
                ('api_key_hint', models.CharField(blank=True, default='', max_length=40)),
                ('model_name', models.CharField(default='gemini-2.5-flash', max_length=120, verbose_name='模型名稱')),
                ('base_url', models.URLField(blank=True, default='', max_length=300, verbose_name='自訂 API 端點（選填）')),
                ('input_price_per_million', models.DecimalField(decimal_places=4, default=0, max_digits=10, verbose_name='輸入單價（USD / 每百萬 Token）')),
                ('output_price_per_million', models.DecimalField(decimal_places=4, default=0, max_digits=10, verbose_name='輸出單價（USD / 每百萬 Token）')),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
        ),
        migrations.CreateModel(
            name='ProjectAIAnalysis',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('period', models.CharField(choices=[('week', '本週'), ('month', '本月'), ('quarter', '本季')], default='month', max_length=12, verbose_name='分析範圍')),
                ('draft_summary', models.TextField(blank=True, default='', verbose_name='草稿：本期資料摘要')),
                ('draft_alerts', models.TextField(blank=True, default='', verbose_name='草稿：可能提醒與預警')),
                ('draft_date_from', models.DateField(blank=True, null=True)),
                ('draft_date_to', models.DateField(blank=True, null=True)),
                ('draft_period', models.CharField(choices=[('week', '本週'), ('month', '本月'), ('quarter', '本季')], default='month', max_length=12)),
                ('draft_generated_at', models.DateTimeField(blank=True, null=True)),
                ('draft_model', models.CharField(blank=True, default='', max_length=120)),
                ('draft_prompt_tokens', models.PositiveIntegerField(default=0)),
                ('draft_output_tokens', models.PositiveIntegerField(default=0)),
                ('draft_estimated_cost', models.DecimalField(decimal_places=6, default=0, max_digits=12)),
                ('published', models.BooleanField(default=False, verbose_name='於前台顯示')),
                ('published_summary', models.TextField(blank=True, default='', verbose_name='已發布：本期資料摘要')),
                ('published_alerts', models.TextField(blank=True, default='', verbose_name='已發布：可能提醒與預警')),
                ('published_date_from', models.DateField(blank=True, null=True)),
                ('published_date_to', models.DateField(blank=True, null=True)),
                ('published_period', models.CharField(choices=[('week', '本週'), ('month', '本月'), ('quarter', '本季')], default='month', max_length=12)),
                ('published_at', models.DateTimeField(blank=True, null=True)),
                ('project', models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name='ai_analysis', to='listening.project')),
                ('published_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
