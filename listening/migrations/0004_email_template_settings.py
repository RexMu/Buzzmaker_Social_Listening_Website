# 由 Django 5.2.20 產生：新增全站信件範本設定模型

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('listening', '0003_ai_settings_providers_thinking_and_prices'),
    ]

    operations = [
        migrations.CreateModel(
            name='EmailTemplateSettings',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('update_subject', models.CharField(blank=True, default='', max_length=200, verbose_name='專案更新通知信主旨')),
                ('update_body', models.TextField(blank=True, default='', verbose_name='專案更新通知信內文')),
                ('reset_subject', models.CharField(blank=True, default='', max_length=200, verbose_name='忘記密碼重設信主旨')),
                ('reset_body', models.TextField(blank=True, default='', verbose_name='忘記密碼重設信內文')),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='+', to=settings.AUTH_USER_MODEL)),
            ],
        ),
    ]
