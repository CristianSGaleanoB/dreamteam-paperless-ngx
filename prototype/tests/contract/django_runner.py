"""Run existing Django tests with disposable storage and explicit plugins."""

import os
import sys
import tempfile
from pathlib import Path


def main():
    repository = Path(__file__).resolve().parents[3]
    with tempfile.TemporaryDirectory(prefix="lab08-django-") as temporary:
        root = Path(temporary)
        environment = os.environ
        for key in list(environment):
            if key.startswith(("PAPERLESS_", "OCR_SERVICE_", "DJANGO_")):
                environment.pop(key)
        for setting, directory in {
            "DATA_DIR": "data",
            "MEDIA_ROOT": "media",
            "CONSUMPTION_DIR": "consume",
            "SCRATCH_DIR": "scratch",
            "LOGGING_DIR": "logs",
            "STATICDIR": "static",
        }.items():
            path = root / directory
            path.mkdir()
            environment[f"PAPERLESS_{setting}"] = str(path)
        configuration = root / "empty.conf"
        configuration.touch()
        environment.update(
            {
                "PAPERLESS_CONFIGURATION_PATH": str(configuration),
                "PAPERLESS_SECRET_KEY": "lab08-disposable-test-only",
                "PAPERLESS_DISABLE_DBHANDLER": "true",
                "PAPERLESS_CACHE_BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "PAPERLESS_CHANNELS_BACKEND": "channels.layers.InMemoryChannelLayer",
                "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
                "PYTHONDONTWRITEBYTECODE": "1",
                "DJANGO_SETTINGS_MODULE": "paperless.settings",
            },
        )
        source = str(repository / "src")
        environment["PYTHONPATH"] = os.pathsep.join([source, *sys.path])
        sys.path.insert(0, source)
        os.chdir(repository)
        import pytest

        return pytest.main(
            [
                "-p",
                "pytest_django.plugin",
                "-p",
                "pytest_mock",
                "-o",
                "addopts=",
                "-o",
                "cache_dir=" + str(root / "cache"),
                "--basetemp",
                str(root / "pytest"),
                *sys.argv[1:],
            ],
        )


if __name__ == "__main__":
    raise SystemExit(main())
