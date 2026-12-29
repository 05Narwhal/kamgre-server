from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('prestop_statistics', '0014_stay_across_patterns'),
    ]

    operations = [
        migrations.CreateModel(
            name='TrainWaitDay',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('day', models.DateField(unique=True)),
                ('version', models.IntegerField()),
                ('cases', models.IntegerField(default=0)),
                ('hits', models.IntegerField(default=0)),
                ('unscored', models.IntegerField(default=0)),
                ('unclear', models.IntegerField(default=0)),
                ('detail', models.JSONField(default=list)),
            ],
        ),
    ]
