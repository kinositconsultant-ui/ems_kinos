import os
from pathlib import Path

from .settings import *  # noqa: F403


# Used only by the local test command. The supplied directory must be new.
_TEST_ROOT = Path(os.environ["ATTENDANCE_TEST_ROOT"])
DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": _TEST_ROOT / "unmigrated.sqlite3",
        "TEST": {"NAME": _TEST_ROOT / "test.sqlite3"},
    },
}
MEDIA_ROOT = _TEST_ROOT / "media"
MAILERS = {"default": {"BACKEND": "django.core.mail.backends.locmem.EmailBackend"}}
