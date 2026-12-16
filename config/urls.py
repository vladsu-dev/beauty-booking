from django.contrib import admin
from django.urls import path
from django.views.generic import RedirectView

from salon import mini
from salon.office import generate, profile, report
from salon.views import dashboard, legal_page, preview

urlpatterns = [
    path("app/documents/", legal_page, name="documents"),
    path(
        "admin/documents/",
        admin.site.admin_view(legal_page),
        {"draft": True},
        name="draft",
    ),
    path("admin/profile/", admin.site.admin_view(profile), name="profile"),
    path("app/", mini.app, name="app"),
    path("app/api/", mini.api, name="mini-api"),
    path("admin/mini/", admin.site.admin_view(mini.sandbox), name="sandbox"),
    path("admin/report/", admin.site.admin_view(report), name="report"),
    path("admin/month/", admin.site.admin_view(generate), name="generate"),
    path("admin/", admin.site.admin_view(dashboard), name="dashboard"),
    path("admin/preview/", admin.site.admin_view(preview), name="preview"),
    path("", RedirectView.as_view(url="/admin/")),
    path("admin/", admin.site.urls),
]
