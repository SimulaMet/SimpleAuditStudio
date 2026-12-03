from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("accounts", "0005_sitesetting"),
    ]

    operations = [
        migrations.AddField(
            model_name="project",
            name="blind_review_default",
            field=models.BooleanField(default=False, verbose_name="Blind review by default"),
        ),
    ]
