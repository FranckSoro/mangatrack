from django.db import migrations


def seed_default_scan_sources(apps, schema_editor):
    ScanSource = apps.get_model('tracker', 'ScanSource')
    defaults = [
        {
            'key': 'aniverse',
            'name': 'AniVerse',
            'language': 'fr',
            'base_url': 'https://aniverse.fr',
            'priority': 10,
            'is_enabled': True,
        },
        {
            'key': 'asurascans',
            'name': 'Asura Scans',
            'language': 'en',
            'base_url': 'https://asurascans.com',
            'priority': 20,
            'is_enabled': True,
        },
    ]
    for item in defaults:
        ScanSource.objects.update_or_create(
            key=item['key'],
            defaults={k: v for k, v in item.items() if k != 'key'},
        )


def noop_reverse(apps, schema_editor):
    pass


class Migration(migrations.Migration):

    dependencies = [
        ('tracker', '0007_scan_sources_and_usage'),
    ]

    operations = [
        migrations.RunPython(seed_default_scan_sources, noop_reverse),
    ]
