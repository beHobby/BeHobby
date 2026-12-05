from django.db import migrations


def create(apps, schema_editor):
    Channel = apps.get_model("sales_channels", "Channel")
    Channel.objects.get_or_create(name="Counter Desk", defaults={"kind": "manual", "mode": "live"})


class Migration(migrations.Migration):
    dependencies = [("sales", "0017_counter_desk"), ("sales_channels", "0007_ignored_alert_change")]
    operations = [migrations.RunPython(create, migrations.RunPython.noop)]
