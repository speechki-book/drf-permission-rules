import django
from django.conf import settings


settings.configure(
    INSTALLED_APPS=[],  # Do not run PermissionRulesConfig.ready() against a live Redis.
    PERMISSION_RULES_SETTINGS={
        "use_redis": True,
        "prefix": "test_permissions:",
        "redis": {"host": "127.0.0.1", "port": 6379, "db": 0, "password": "test-password"},
    },
)
django.setup()
