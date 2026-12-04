# 由 Django 5.2.20 自動產生（2026-12-05）

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('listening', '0002_user_company_and_ai_models'),
    ]

    operations = [
        migrations.AddField(
            model_name='aisettings',
            name='model_prices',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='aisettings',
            name='provider_configs',
            field=models.JSONField(blank=True, default=dict),
        ),
        migrations.AddField(
            model_name='aisettings',
            name='thinking_level',
            field=models.CharField(choices=[('off', '關閉（建議，省錢又快）'), ('low', '低'), ('medium', '中'), ('default', '由模型決定')], default='off', max_length=12, verbose_name='思考程度'),
        ),
        migrations.AlterField(
            model_name='aisettings',
            name='provider',
            field=models.CharField(choices=[('gemini', 'Google（Gemini）'), ('openai', 'OpenAI'), ('anthropic', 'Anthropic（Claude）'), ('compatible', 'OpenAI 相容端點')], default='gemini', max_length=20, verbose_name='AI 供應商'),
        ),
    ]
