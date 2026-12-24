import os


SECRET_KEY = 'synthetic-ci-only'
DATABASES = {
    'default': {
        'ENGINE': 'django.db.backends.postgresql',
        'HOST': '127.0.0.1',
        'PORT': os.environ.get('PGEU_CI_POSTGRES_PORT', '5432'),
        'NAME': 'pgeu_ci',
        'USER': 'pgeu_ci',
        'PASSWORD': 'local-ci-test-role',
    },
}
