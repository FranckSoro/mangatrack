from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.shortcuts import get_object_or_404, redirect, render

from .forms import ReadingSiteForm
from .models import Notification, ReadingSite


@login_required
def notifications_dropdown(request):
    """Rendu du contenu du dropdown de notifications"""
    notifications = Notification.objects.filter(user=request.user).order_by('-created_at')[:5]
    unread_count = Notification.objects.filter(user=request.user, is_read=False).count()
    return render(request, 'tracker/partials/notifications_dropdown.html', {
        'notifications': notifications,
        'unread_count': unread_count,
    })


@login_required
def notifications_list(request):
    """Liste des notifications de l'utilisateur"""
    notifications = Notification.objects.filter(user=request.user).select_related('user')
    has_unread = notifications.filter(is_read=False).exists()

    paginator = Paginator(notifications, 20)
    page = request.GET.get('page')
    notifications_page = paginator.get_page(page)

    return render(request, 'tracker/notifications_list.html', {
        'notifications': notifications_page,
        'has_unread': has_unread,
    })


@login_required
def mark_notification_read(request, notification_id):
    """Marquer une notification comme lue"""
    if request.method == 'POST':
        notification = get_object_or_404(Notification, id=notification_id, user=request.user)
        notification.is_read = True
        notification.save(update_fields=['is_read'])

        if request.headers.get('HX-Request'):
            unread_count = Notification.objects.filter(user=request.user, is_read=False).count()
            if request.GET.get('source') == 'dropdown':
                notifications = Notification.objects.filter(user=request.user).order_by('-created_at')[:5]
                return render(request, 'tracker/partials/notifications_dropdown.html', {
                    'notifications': notifications,
                    'unread_count': unread_count,
                    'update_badge_oob': True,
                })
            return render(request, 'tracker/partials/notification_read.html', {
                'notification': notification,
                'unread_count': unread_count,
            })

    return redirect('tracker:notifications_list')


@login_required
def mark_all_notifications_read(request):
    """Marquer toutes les notifications comme lues"""
    if request.method == 'POST':
        Notification.objects.filter(user=request.user, is_read=False).update(is_read=True)
        messages.success(request, "Toutes les notifications ont été marquées comme lues.")

    return redirect('tracker:notifications_list')


@login_required
def list_sites(request):
    """Liste des sites de lecture"""
    sites = ReadingSite.objects.all()
    return render(request, 'tracker/list_site.html', {
        'sites': sites,
        'is_superuser': request.user.is_superuser,
    })


@login_required
def add_site(request):
    """Ajouter un site de lecture (réservé aux superusers)"""
    if not request.user.is_superuser:
        messages.error(request, "Vous n'avez pas la permission d'ajouter un site.")
        return redirect('tracker:list_sites')

    if request.method == 'POST':
        form = ReadingSiteForm(request.POST, request.FILES)
        if form.is_valid():
            site = form.save(commit=False)
            site.created_by = request.user
            site.save()
            messages.success(request, f"Le site {site.name} a été ajouté avec succès.")
            return redirect('tracker:list_sites')
    else:
        form = ReadingSiteForm()

    return render(request, 'tracker/site_form.html', {
        'form': form,
        'title': 'Ajouter un site de lecture',
    })


@login_required
def edit_site(request, site_id):
    """Modifier un site de lecture (réservé aux superusers)"""
    if not request.user.is_superuser:
        messages.error(request, "Vous n'avez pas la permission de modifier un site.")
        return redirect('tracker:list_sites')

    site = get_object_or_404(ReadingSite, id=site_id)

    if request.method == 'POST':
        form = ReadingSiteForm(request.POST, request.FILES, instance=site)
        if form.is_valid():
            form.save()
            messages.success(request, f"Le site {site.name} a été modifié avec succès.")
            return redirect('tracker:list_sites')
    else:
        form = ReadingSiteForm(instance=site)

    return render(request, 'tracker/site_form.html', {
        'form': form,
        'title': f'Modifier {site.name}',
        'site': site,
    })


@login_required
def delete_site(request, site_id):
    """Supprimer un site de lecture (réservé aux superusers)"""
    if not request.user.is_superuser:
        messages.error(request, "Vous n'avez pas la permission de supprimer un site.")
        return redirect('tracker:list_sites')

    site = get_object_or_404(ReadingSite, id=site_id)

    if request.method == 'POST':
        site_name = site.name
        site.delete()
        messages.success(request, f"Le site {site_name} a été supprimé avec succès.")
        return redirect('tracker:list_sites')

    return render(request, 'tracker/site_confirm_delete.html', {'site': site})
