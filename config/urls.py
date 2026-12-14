from django.contrib import admin
from django.urls import path
from django.views.generic import RedirectView

from salon.views import dashboard, preview

urlpatterns = [
    path("admin/", admin.site.admin_view(dashboard), name="dashboard"),
    path("admin/preview/", admin.site.admin_view(preview), name="preview"),
    path("", RedirectView.as_view(url="/admin/")),
    path("admin/", admin.site.urls),
]
