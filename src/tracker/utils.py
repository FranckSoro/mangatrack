from django.core.mail import send_mail
from django.conf import settings
from django.urls import reverse
from .models import Notification, NotificationPreference, UserSeries

def create_chapter_notifications(series, old_chapters, new_chapters):
    """
    Crée des notifications pour tous les utilisateurs suivant une série
    lorsque le nombre total de chapitres augmente.
    """
    if old_chapters is None or new_chapters is None or new_chapters <= old_chapters:
        return

    # Trouver tous les utilisateurs qui suivent cette série
    user_series_list = UserSeries.objects.filter(series=series).select_related('user')

    # Générer l'URL absolue pour le détail de la série
    # Note: reverse donne un chemin relatif, on ajoute le domaine si nécessaire
    # Mais pour l'in-app, le chemin relatif suffit.
    relative_url = reverse('tracker:series_detail', kwargs={'slug': series.slug})

    message = f"Nouveau chapitre disponible pour {series.title} ! Le total est maintenant de {new_chapters} chapitres."

    for us in user_series_list:
        user = us.user

        # Récupérer ou créer les préférences
        pref, _ = NotificationPreference.objects.get_or_create(user=user)

        # Notification In-App
        if pref.in_app_enabled:
            Notification.objects.create(
                user=user,
                message=message,
                category='CHAPTER_UPDATE',
                target_url=relative_url
            )

        # Notification Email
        if pref.email_enabled and user.email:
            try:
                send_mail(
                    subject=f"MangaTrack : {series.title} - Nouveau Chapitre",
                    message=message,
                    from_email=settings.DEFAULT_FROM_EMAIL,
                    recipient_list=[user.email],
                    fail_silently=True,
                )
            except Exception:
                # On ignore les erreurs d'envoi d'email pour ne pas bloquer la vue
                pass
