# NetBox configuration for the Antithesis workload.
# Importing the Antithesis SDK here turns on Python coverage for the NetBox code
# cataloged under /opt/antithesis/catalog/netbox.
import os

import antithesis.assertions  # noqa: F401  (turns on coverage for the cataloged code)

ALLOWED_HOSTS = ['*']

DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'NAME': 'netbox',
        'USER': 'netbox',
        'PASSWORD': 'netbox',
        'HOST': os.environ.get('DB_HOST', 'postgres'),
        'PORT': '5432',
        'CONN_MAX_AGE': 0,
        'OPTIONS': {'connect_timeout': 5},
    }
}

REDIS = {
    'tasks': {
        'HOST': os.environ.get('REDIS_HOST', 'redis'),
        'PORT': 6379,
        'USERNAME': '',
        'PASSWORD': '',
        'DATABASE': 0,
        'SSL': False,
    },
    'caching': {
        'HOST': os.environ.get('REDIS_HOST', 'redis'),
        'PORT': 6379,
        'USERNAME': '',
        'PASSWORD': '',
        'DATABASE': 1,
        'SSL': False,
    },
}

SECRET_KEY = 'antithesis-netbox-workload-secret-key-0123456789abcdefghijklmnopqrstuvwxyz'
API_TOKEN_PEPPERS = {1: 'antithesis-netbox-workload-pepper-0123456789abcdefghijklmnopqrstuvwxyz'}

RELEASE_CHECK_URL = None
CENSUS_REPORTING_ENABLED = False
ISOLATED_DEPLOYMENT = True
MAX_PAGE_SIZE = 5000
TIME_ZONE = 'UTC'

LOGGING = {
    'version': 1,
    'disable_existing_loggers': False,
    'handlers': {'console': {'class': 'logging.StreamHandler'}},
    'root': {'handlers': ['console'], 'level': 'WARNING'},
}
