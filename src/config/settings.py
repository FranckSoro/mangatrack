from pathlib import Path
import importlib.util
import os
import shutil
import sys
import environ

BASE_DIR = Path(__file__).resolve().parent.parent
TESTING = 'test' in sys.argv or 'pytest' in sys.modules

env = environ.Env(DEBUG=(bool, False))
environ.Env.read_env(BASE_DIR / "config" / '.env')

SECRET_KEY = env("SECRET_KEY")

DEBUG = env.bool("DEBUG", False)

ALLOWED_HOSTS = env.list('ALLOWED_HOSTS', default=['127.0.0.1', 'localhost'])
if os.getenv('VERCEL'):
    for _host in ('.vercel.app', os.getenv('VERCEL_URL', '')):
        if _host and _host not in ALLOWED_HOSTS:
            ALLOWED_HOSTS.append(_host)

CSRF_TRUSTED_ORIGINS = env.list('CSRF_TRUSTED_ORIGINS', default=[])
for _host in ALLOWED_HOSTS:
    if _host not in ('127.0.0.1', 'localhost') and not _host.startswith('.'):
        _origin = f"https://{_host}"
        if _origin not in CSRF_TRUSTED_ORIGINS:
            CSRF_TRUSTED_ORIGINS.append(_origin)
if os.getenv('VERCEL') and 'https://*.vercel.app' not in CSRF_TRUSTED_ORIGINS:
    CSRF_TRUSTED_ORIGINS.append('https://*.vercel.app')

# Respect HTTPS forwarded by Caddy / reverse proxy in production
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST = True

DJANGO_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
]

THIRD_PARTY_APPS = [
    "theme",
    "storages",
]

LOCAL_APPS = [
    'tracker',
    'translator',
]

if DEBUG and not os.getenv('VERCEL'):
    # Load dev-only tooling (`django-tailwind` CLI + `django_browser_reload`) only when installed locally
    for _dev_app in ("tailwind", "django_browser_reload"):
        if importlib.util.find_spec(_dev_app) is not None:
            THIRD_PARTY_APPS.append(_dev_app)
    
INSTALLED_APPS = DJANGO_APPS + THIRD_PARTY_APPS + LOCAL_APPS


MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG and not os.getenv('VERCEL') and importlib.util.find_spec("django_browser_reload") is not None:
    MIDDLEWARE.insert(2, "django_browser_reload.middleware.BrowserReloadMiddleware")

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'tracker.context_processors.notification_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

DATABASES = {
    'default': env.db('DATABASE_URL')
}

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'fr-fr'
TIME_ZONE = 'Africa/Abidjan'
USE_I18N = True
USE_TZ = True


# AWS S3 Configuration
# Credentials
AWS_ACCESS_KEY_ID = env('AWS_ACCESS_KEY_ID', default='')
AWS_SECRET_ACCESS_KEY = env('AWS_SECRET_ACCESS_KEY', default='')

# Bucket
AWS_STORAGE_BUCKET_NAME = env('AWS_STORAGE_BUCKET_NAME', default='')
AWS_S3_REGION_NAME = env('AWS_S3_REGION_NAME', default='eu-west-3')

# Sécurité / comportement
AWS_S3_FILE_OVERWRITE = env.bool('AWS_S3_FILE_OVERWRITE', default=False)
AWS_DEFAULT_ACL = None  # Bucket sans ACLs (utiliser la politique de bucket pour l'accès public)
AWS_QUERYSTRING_AUTH = True
AWS_QUERYSTRING_EXPIRE = 3600    # 1h d'expiration

# SSL
AWS_S3_VERIFY = env.bool('AWS_S3_VERIFY', default=True)

# Domain accès (seulement si le bucket est configuré)
#AWS_S3_CUSTOM_DOMAIN = f'{AWS_STORAGE_BUCKET_NAME}.s3.{AWS_S3_REGION_NAME}.amazonaws.com'

# Fichiers statiques (CSS, JS)
STATIC_URL = '/static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_DIRS = [BASE_DIR / 'static',]

# Fichiers médias (AWS S3 si configuré, sinon stockage local propre)
MEDIA_ROOT = BASE_DIR.parent / env('MEDIA_ROOT', default='mediafiles')
if AWS_STORAGE_BUCKET_NAME:
    DEFAULT_FILE_STORAGE_BACKEND = "storages.backends.s3boto3.S3Boto3Storage"
    MEDIA_URL = f"https://{AWS_STORAGE_BUCKET_NAME}.s3.{AWS_S3_REGION_NAME}.amazonaws.com/"
else:
    DEFAULT_FILE_STORAGE_BACKEND = "django.core.files.storage.FileSystemStorage"
    MEDIA_URL = env('MEDIA_URL', default='/media/')

# Storage (Django 4.2+)
STORAGES = {
    "default": {
        "BACKEND": DEFAULT_FILE_STORAGE_BACKEND,
    },
    "staticfiles": {
        "BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage",
    },
}

# Durcissement sécurité en production (manage.py check --deploy)
if not DEBUG:
    SECURE_SSL_REDIRECT = env.bool('SECURE_SSL_REDIRECT', default=not TESTING)
    SESSION_COOKIE_SECURE = env.bool('SESSION_COOKIE_SECURE', default=True)
    CSRF_COOKIE_SECURE = env.bool('CSRF_COOKIE_SECURE', default=True)
    SECURE_HSTS_SECONDS = env.int('SECURE_HSTS_SECONDS', default=31536000)
    SECURE_HSTS_INCLUDE_SUBDOMAINS = env.bool('SECURE_HSTS_INCLUDE_SUBDOMAINS', default=True)
    SECURE_HSTS_PRELOAD = env.bool('SECURE_HSTS_PRELOAD', default=True)
    SECURE_CONTENT_TYPE_NOSNIFF = True
    SECURE_REFERRER_POLICY = 'strict-origin-when-cross-origin'


DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

LOGIN_REDIRECT_URL = 'tracker:dashboard'
LOGOUT_REDIRECT_URL = 'tracker:login'
LOGIN_URL = 'tracker:login'

TAILWIND_APP_NAME = "theme"
NPM_BIN_PATH = env(
    'NPM_BIN_PATH',
    default=shutil.which("npm") or (r"C:\Program Files\nodejs\npm.cmd" if os.name == "nt" else "npm")
)

# Email Configuration (pour la réinitialisation du mot de passe)
EMAIL_BACKEND = env('EMAIL_BACKEND', default='django.core.mail.backends.console.EmailBackend')
EMAIL_HOST = env('EMAIL_HOST', default='smtp.gmail.com')
EMAIL_PORT = env('EMAIL_PORT', default=587)
EMAIL_USE_TLS = env.bool('EMAIL_USE_TLS', default=True)
EMAIL_HOST_USER = env('EMAIL_HOST_USER', default='')
EMAIL_HOST_PASSWORD = env('EMAIL_HOST_PASSWORD', default='')
DEFAULT_FROM_EMAIL = env('DEFAULT_FROM_EMAIL', default='noreply@mangatrack.com')

# Domain pour les liens de réinitialisation
SITE_URL = env('SITE_URL', default='http://127.0.0.1:8000')

# Microservice de traduction open-source (0 € d'API, zéro stockage d'images)
TRANSLATOR_SERVICE_URL = env('TRANSLATOR_SERVICE_URL', default='http://127.0.0.1:8001')
# Optionnel en production (ex. https://worker.votredomaine.com) : permet au navigateur d'appeler
# directement le worker avec un jeton HMAC signé sans saturer les threads Django / fonctions Vercel.
TRANSLATOR_PUBLIC_URL = env('TRANSLATOR_PUBLIC_URL', default='').rstrip('/')
TRANSLATOR_API_SECRET = env('TRANSLATOR_API_SECRET', default='')
_DEFAULT_WORKER_TIMEOUT = 55 if os.getenv('VERCEL') else 90
TRANSLATOR_SERVICE_TIMEOUT = env.int('TRANSLATOR_SERVICE_TIMEOUT', default=_DEFAULT_WORKER_TIMEOUT)
