"""Punkt wejścia dla hostingu współdzielonego (Phusion Passenger / „Setup Python App”).

Hosting uruchamia ten plik i szuka w nim zmiennej `application`.
"""
import os
import sys

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, BASE_DIR)

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'zarzadzanie_reklamami.settings')

from django.core.wsgi import get_wsgi_application  # noqa: E402

application = get_wsgi_application()
