from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("core", "0163_alter_repositorycontent_version_added"),
    ]

    operations = [
        migrations.AddField(
            model_name="repository",
            name="versioned",
            field=models.BooleanField(default=True),
        ),
    ]
