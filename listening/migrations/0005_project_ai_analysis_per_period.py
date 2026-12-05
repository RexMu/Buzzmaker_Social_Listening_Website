# 由 Django 5.2.20 產生：專案 AI 輿情分析改為依本週／本月／本季獨立儲存

import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('listening', '0004_email_template_settings'),
    ]

    operations = [
        migrations.AlterField(
            model_name='projectaianalysis',
            name='project',
            field=models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='ai_analyses', to='listening.project'),
        ),
        migrations.AddConstraint(
            model_name='projectaianalysis',
            constraint=models.UniqueConstraint(fields=('project', 'period'), name='unique_project_ai_period'),
        ),
    ]
