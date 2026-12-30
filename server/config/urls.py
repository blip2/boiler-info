from django.contrib import admin
from django.urls import path
from django.views.generic import RedirectView

from plant.views import ingest

urlpatterns = [
    path("ops/", RedirectView.as_view(url="/ops/admin/")),
    path("ops/admin/", admin.site.urls),
    path("ops/api/ingest/", ingest),
]
