from django.contrib.auth import get_user
from tracker.models import Notification

def notification_context(request):
    """
    Injecte le nombre de notifications non lues dans tous les templates.
    """
    user = get_user(request)
    unread_count = 0
    if user and user.is_authenticated:
        unread_count = Notification.objects.filter(user=user, is_read=False).count()

    return {
        'unread_notifications_count': unread_count
    }
