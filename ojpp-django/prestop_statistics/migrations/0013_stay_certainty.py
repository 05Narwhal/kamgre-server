from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('prestop_statistics', '0012_traincoverday_unreported'),
    ]

    operations = [
        migrations.AddField(
            model_name='staydeparture',
            name='certainty',
            field=models.CharField(blank=True, default='', max_length=8),
        ),
        migrations.AddField(
            model_name='trainstay',
            name='certainty',
            field=models.CharField(blank=True, default='', max_length=8),
        ),
    ]
