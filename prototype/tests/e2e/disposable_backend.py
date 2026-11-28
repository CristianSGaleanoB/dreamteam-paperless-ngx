"""Serve original Playwright fixtures and a compiled UI against disposable SQLite."""

import argparse
import importlib.util
import os
import signal
import sys
import tempfile
from pathlib import Path

parser = argparse.ArgumentParser(description=__doc__)
parser.add_argument("--static", type=Path, required=True)
parser.add_argument("--port", type=int, default=18081)
args = parser.parse_args()
repository = Path(__file__).resolve().parents[3]
for name in list(os.environ):
    if name.startswith(("PAPERLESS_", "OCR_SERVICE_", "DJANGO_")):
        os.environ.pop(name)
spec = importlib.util.spec_from_file_location(
    "original_e2e_backend",
    repository / "src-ui/e2e/backend.py",
)
original = importlib.util.module_from_spec(spec)
spec.loader.exec_module(original)
with tempfile.TemporaryDirectory(prefix="lab08-browser-") as temporary:
    root = Path(temporary)
    configuration = root / "empty.conf"
    configuration.touch()
    original.configure_environment(root)
    os.environ.update(
        {
            "PAPERLESS_CONFIGURATION_PATH": str(configuration),
            "PAPERLESS_STATICDIR": str(args.static.resolve()),
            "PAPERLESS_LOGGING_DIR": str(root / "logs"),
            "PAPERLESS_CACHE_BACKEND": "django.core.cache.backends.locmem.LocMemCache",
            "PAPERLESS_CHANNELS_BACKEND": "channels.layers.InMemoryChannelLayer",
            "PAPERLESS_DISABLE_DBHANDLER": "true",
            "PYTHONDONTWRITEBYTECODE": "1",
            "PAPERLESS_DEBUG": "false",
            "PAPERLESS_ALLOWED_HOSTS": "127.0.0.1,localhost",
        },
    )
    (root / "logs").mkdir()
    os.chdir(repository / "src")
    import django

    django.setup()
    from wsgiref.simple_server import WSGIRequestHandler
    from wsgiref.simple_server import make_server

    from django.conf import settings
    from django.core.management import call_command
    from django.core.wsgi import get_wsgi_application

    settings.CELERY_TASK_ALWAYS_EAGER = True
    settings.CELERY_TASK_EAGER_PROPAGATES = True
    call_command("migrate", interactive=False, verbosity=0)
    original.seed_database()

    class QuietHandler(WSGIRequestHandler):
        def log_message(self, format, *arguments):
            pass

    # WhiteNoise serves the exported collected assets; StaticFilesHandler would
    # intercept these URLs and search the unbuilt source checkout instead.
    application = get_wsgi_application()
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    with make_server(
        "127.0.0.1",
        args.port,
        application,
        handler_class=QuietHandler,
    ) as server:
        sys.stdout.write("LAB8_DISPOSABLE_READY" + "\n")
        sys.stdout.flush()
        server.serve_forever()
