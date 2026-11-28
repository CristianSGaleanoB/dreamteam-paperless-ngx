from django.db import migrations
from django.db import models


class Migration(migrations.Migration):
    dependencies = [("paperless", "0016_alter_applicationconfiguration_ai_enabled")]

    operations = [
        migrations.AddField(
            model_name="applicationconfiguration",
            name="remote_ocr_service_configuration",
            field=models.JSONField(default=dict, editable=False),
        ),
    ]
