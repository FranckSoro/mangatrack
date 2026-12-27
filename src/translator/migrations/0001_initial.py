from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):

    initial = True

    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ('tracker', '0005_alter_series_series_type_notification_and_more'),
    ]

    operations = [
        migrations.CreateModel(
            name='TranslatedChapter',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('source_mode', models.CharField(choices=[('url', 'Lien externe (URL)'), ('upload', 'Planches temporaires')], default='url', max_length=10)),
                ('source_url', models.URLField(blank=True, default='', max_length=1000)),
                ('source_site', models.CharField(blank=True, default='', max_length=255)),
                ('title', models.CharField(max_length=255)),
                ('chapter_number', models.PositiveIntegerField(blank=True, null=True)),
                ('source_lang', models.CharField(choices=[('auto', 'Détection automatique'), ('en', 'Anglais'), ('ko', 'Coréen'), ('ja', 'Japonais'), ('zh-CN', 'Chinois'), ('es', 'Espagnol'), ('fr', 'Français')], default='auto', max_length=10)),
                ('target_lang', models.CharField(choices=[('fr', 'Français'), ('en', 'Anglais'), ('es', 'Espagnol'), ('de', 'Allemand'), ('it', 'Italien'), ('pt', 'Portugais')], default='fr', max_length=10)),
                ('pages_count', models.PositiveIntegerField(default=0)),
                ('marked_as_read', models.BooleanField(default=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('last_opened_at', models.DateTimeField(auto_now=True)),
                ('series', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name='translated_chapters', to='tracker.series')),
                ('user', models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name='translated_chapters', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'verbose_name': 'Chapitre traduit',
                'verbose_name_plural': 'Chapitres traduits',
                'ordering': ['-last_opened_at'],
            },
        ),
        migrations.AddIndex(
            model_name='translatedchapter',
            index=models.Index(fields=['user', '-last_opened_at'], name='translator__user_id_48e4c1_idx'),
        ),
    ]
