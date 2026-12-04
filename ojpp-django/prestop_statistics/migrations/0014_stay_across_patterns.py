from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('prestop_statistics', '0013_stay_certainty'),
    ]

    operations = [
        migrations.AddField(
            model_name='staydeparture',
            name='across',
            field=models.BooleanField(default=False),
        ),
    ]
