from django import forms
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, update_session_auth_hash
from django.contrib.auth.decorators import login_required
from django.contrib.auth.forms import PasswordResetForm, UserCreationForm
from django.contrib.auth.models import User
from django.contrib.auth.views import PasswordResetConfirmView
from django.db.models import Avg, Count
from django.shortcuts import redirect, render

from .forms import CustomPasswordChangeForm, NotificationPreferenceForm, ProfileForm
from .models import NotificationPreference, ReadingEntry, UserSeries


class CustomUserCreationForm(UserCreationForm):
    """Formulaire d'inscription personnalisé avec email"""
    email = forms.EmailField(required=True, help_text='Required. Enter a valid email address.')

    class Meta:
        model = User
        fields = ('username', 'email', 'password1', 'password2')

    def save(self, commit=True):
        user = super().save(commit=False)
        user.email = self.cleaned_data['email']
        if commit:
            user.save()
        return user


@login_required
def edit_profile(request):
    """Modifier le profil utilisateur et ses préférences de notification"""
    pref, _ = NotificationPreference.objects.get_or_create(user=request.user)

    if request.method == 'POST':
        profile_form = ProfileForm(request.POST, instance=request.user)
        pref_form = NotificationPreferenceForm(request.POST, instance=pref)

        if profile_form.is_valid() and pref_form.is_valid():
            profile_form.save()
            pref_form.save()
            messages.success(request, "Votre profil et vos préférences ont été mis à jour avec succès !")
            return redirect('tracker:profile')
        messages.error(request, "Il y a eu une erreur dans le formulaire.")
    else:
        profile_form = ProfileForm(instance=request.user)
        pref_form = NotificationPreferenceForm(instance=pref)

    return render(request, 'tracker/edit_profile.html', {
        'profile_form': profile_form,
        'pref_form': pref_form,
    })


@login_required
def change_password(request):
    """Changer le mot de passe"""
    if request.method == 'POST':
        form = CustomPasswordChangeForm(request.user, request.POST)
        if form.is_valid():
            user = form.save()
            update_session_auth_hash(request, user)
            messages.success(request, "Votre mot de passe a été changé avec succès !")
            return redirect('tracker:profile')
    else:
        form = CustomPasswordChangeForm(request.user)

    return render(request, 'tracker/change_password.html', {'form': form})


@login_required
def delete_account(request):
    """Supprimer le compte utilisateur"""
    if request.method == 'POST':
        username = request.POST.get('username')
        if username == request.user.username:
            user = request.user
            user.delete()
            messages.success(request, "Votre compte a été supprimé avec succès.")
            return redirect('tracker:login')
        messages.error(request, "Le nom d'utilisateur ne correspond pas.")
        return redirect('tracker:delete_account')

    return render(request, 'tracker/delete_account.html')


@login_required
def profile(request):
    """Profil utilisateur"""
    user = request.user
    total_series = UserSeries.objects.filter(user=user).count()
    total_chapters_read = ReadingEntry.objects.filter(user_series__user=user).count()
    total_favorites = UserSeries.objects.filter(user=user, is_favorite=True).count()
    recent_favorites = UserSeries.objects.filter(user=user, is_favorite=True).select_related('series')[:4]
    avg_score = UserSeries.objects.filter(user=user, score__isnull=False).aggregate(avg=Avg('score'))['avg']
    status_stats = UserSeries.objects.filter(user=user).values('status').annotate(count=Count('id'))

    context = {
        'user': user,
        'total_series': total_series,
        'total_chapters_read': total_chapters_read,
        'total_favorites': total_favorites,
        'avg_score': round(avg_score, 1) if avg_score else None,
        'status_stats': {s['status']: s['count'] for s in status_stats},
        'recent_favorites': recent_favorites,
    }
    return render(request, 'tracker/profile.html', context)


def register(request):
    """Vue d'inscription"""
    if request.method == 'POST':
        form = CustomUserCreationForm(request.POST)
        if form.is_valid():
            user = form.save()
            login(request, user)
            messages.success(request, "Compte créé avec succès ! Bienvenue sur MangaTrack.")
            return redirect('tracker:dashboard')
    else:
        form = CustomUserCreationForm()

    return render(request, 'registration/register.html', {'form': form})


def password_reset_request(request):
    """Vue pour demander la réinitialisation du mot de passe"""
    if request.method == 'POST':
        form = PasswordResetForm(request.POST)
        if form.is_valid():
            form.save(
                request=request,
                use_https=request.is_secure(),
                email_template_name='registration/password_reset_email.html',
                subject_template_name='registration/password_reset_subject.txt',
                from_email=getattr(settings, 'DEFAULT_FROM_EMAIL', 'noreply@mangatrack.com'),
            )
            messages.success(
                request,
                "Si un compte existe avec cet email, vous recevrez un lien pour réinitialiser votre mot de passe."
            )
            return redirect('tracker:login')
    else:
        form = PasswordResetForm()

    return render(request, 'registration/password_reset_form.html', {'form': form})


class CustomPasswordResetConfirmView(PasswordResetConfirmView):
    """Vue personnalisée pour confirmer la réinitialisation du mot de passe"""
    template_name = 'registration/password_reset_confirm.html'
    success_url = '/login/'
    post_reset_login = False

    def form_valid(self, form):
        messages.success(
            self.request,
            "Votre mot de passe a été réinitialisé avec succès. Vous pouvez maintenant vous connecter."
        )
        return super().form_valid(form)
