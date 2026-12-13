import os
from pathlib import Path

from dotenv import load_dotenv

# Build paths inside the project like this: BASE_DIR / 'subdir'.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env', override=False)


# Quick-start development settings - unsuitable for production
# See https://docs.djangoproject.com/en/6.1/howto/deployment/checklist/

# SECURITY WARNING: keep the secret key used in production secret!
SECRET_KEY = os.environ['SECRET_KEY']

# SECURITY WARNING: don't run with debug turned on in production!
DEBUG = os.environ.get('DEBUG', 'False').strip().lower() in ('true', '1', 'yes', 'on')

ALLOWED_HOSTS = [
    host.strip()
    for host in os.environ.get('ALLOWED_HOSTS', 'localhost,127.0.0.1,[::1]').split(',')
    if host.strip()
]

PAYMENT_GATEWAY_KEYS = tuple(key.strip() for key in os.getenv('PAYMENT_GATEWAY_KEYS', '').split(',') if key.strip())
PAYMENT_CALLBACK_ORIGIN = os.getenv('PAYMENT_CALLBACK_ORIGIN', '').strip().rstrip('/')
PAYMENT_SANDBOX_ENABLED = os.getenv('PAYMENT_SANDBOX_ENABLED', '').strip().lower() in ('1', 'true', 'yes')
PAYMENT_LIVE_WAREHOUSE = os.getenv('PAYMENT_LIVE_WAREHOUSE', '').strip()


# Application definition

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',

    'rest_framework',

    'account',
    'inventory',
    'common',
    'warehouse',
    'purchase',
    'sale',
    'people',
    'report',
    'hrm',
    'accounting',
    'audit_log',
    'raw_material',
    'task_management',
    'tax_management',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'common.error_response.APIErrorResponseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'common.localization.workspace_locale',
    'audit_log.services.services.audit_request',
    'django.contrib.messages.middleware.MessageMiddleware',
    'account.fullscreen.WorkspaceFrameOptionsMiddleware',
]

ROOT_URLCONF = 'eManager_project01.urls'

REST_FRAMEWORK = {'EXCEPTION_HANDLER': 'common.error_response.drf_exception_handler'}
CSRF_FAILURE_VIEW = 'common.error_response.csrf_failure'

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
                'inventory.context_processors.inventory_navigation',
                'raw_material.context_processors.raw_material_navigation',
                'warehouse.context_processors.warehouse_navigation',
                'purchase.context_processors.purchase_navigation',
                'sale.context_processors.sale_navigation',
                'people.context_processors.people_navigation',
                'hrm.context_processors.hrm_navigation',
                'accounting.context_processors.expense_navigation',
                'tax_management.context_processors.tax_navigation',
                'common.context_processors.settings_navigation',
                'report.context_processors.report_actions',
                'report.context_processors.report_navigation',
            ],
        },
    },
]

WSGI_APPLICATION = 'eManager_project01.wsgi.application'

# Shared report branding. Set a local PNG/JPEG/WebP path to include a company logo.
REPORT_COMPANY = {
    'name': 'eManager',
    'address': 'House:- 06, Road:- 2B, Block:- J, Dhaka 1212',
    'phone': '01920000000',
    'email': 'emanagerz95@gmail.com',
    'logo_path': '',
}

LOGIN_URL = 'account_pages:login'
LOGIN_REDIRECT_URL = 'dashboard'
LOGOUT_REDIRECT_URL = 'account_pages:login'


# Database
# https://docs.djangoproject.com/en/6.1/ref/settings/#databases

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.sqlite3',
        'NAME': os.getenv('CRM_SQLITE_PATH') or BASE_DIR / 'db.sqlite3',
    }
}


# Password validation
# https://docs.djangoproject.com/en/6.1/ref/settings/#auth-password-validators

AUTH_PASSWORD_VALIDATORS = [
    {
        'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator',
    },
    {
        'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator',
    },
]


# Internationalization
# https://docs.djangoproject.com/en/6.1/topics/i18n/

LANGUAGE_CODE = 'en-us'
LANGUAGES = [('en-us', 'English'), ('bn', 'বাংলা')]
LOCALE_PATHS = [BASE_DIR / 'locale']

CRM_BACKUP_ROOT = Path(os.environ.get('CRM_BACKUP_ROOT') or BASE_DIR / '.runtime' / 'backups')
CRM_BACKUP_KEY = os.environ.get('CRM_BACKUP_KEY', '')

TIME_ZONE = 'Asia/Dhaka'

USE_I18N = True

USE_TZ = True

# Exchange rates express base-currency units per one unit of the selected currency.
INVENTORY_BASE_CURRENCY = os.environ.get('INVENTORY_BASE_CURRENCY', 'BDT').strip().upper()
INVENTORY_VARIANT_LIMIT = max(1, int(os.environ.get('INVENTORY_VARIANT_LIMIT', '100')))
TINYMCE_LICENSE_KEY = os.environ.get('TINYMCE_LICENSE_KEY') or 'gpl'
POS_STRICT_GIFT_CARD_OWNER = os.environ.get('POS_STRICT_GIFT_CARD_OWNER', 'true').strip().lower() in ('1', 'true', 'yes')


# Static files (CSS, JavaScript, Images)
# https://docs.djangoproject.com/en/6.1/howto/static-files/

STATIC_URL = 'static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# User-uploaded images and files.
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'


# Email
# https://docs.djangoproject.com/en/6.1/topics/email/#topic-email-configuration
# Outbound mail uses database settings (common.MailSetting) when configured,
# and falls back to .env / console configuration below when no DB record exists.

MAILERS = {
    'default': {
        'BACKEND': 'django.core.mail.backends.console.EmailBackend',
    },
}

# Set both credentials to enable SMTP; otherwise use the development console.
if os.environ.get('EMAIL_HOST_USER') and os.environ.get('EMAIL_HOST_PASSWORD'):
    MAILERS['default'] = {
        'BACKEND': 'django.core.mail.backends.smtp.EmailBackend',
        'OPTIONS': {
            'host': os.environ.get('EMAIL_HOST', 'smtp.gmail.com'),
            'port': int(os.environ.get('EMAIL_PORT', '465')),
            'username': os.environ['EMAIL_HOST_USER'],
            'password': os.environ['EMAIL_HOST_PASSWORD'],
            'use_ssl': os.environ.get('EMAIL_USE_SSL', 'True').strip().lower()
            in ('true', '1', 'yes', 'on'),
            'use_tls': os.environ.get('EMAIL_USE_TLS', 'False').strip().lower()
            in ('true', '1', 'yes', 'on'),
            'timeout': int(os.environ.get('EMAIL_TIMEOUT', '10')),
        },
    }

MAIL_TIMEOUT = int(os.environ.get('EMAIL_TIMEOUT', '10'))
SMS_TIMEOUT = int(os.environ.get('SMS_TIMEOUT', '10'))
SMS_ENCRYPTION_KEY = os.environ.get('SMS_ENCRYPTION_KEY', '').strip()
DEFAULT_FROM_EMAIL = (
    os.environ.get('DEFAULT_FROM_EMAIL')
    or os.environ.get('EMAIL_HOST_USER')
    or 'webmaster@localhost'
)
