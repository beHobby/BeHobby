from django.contrib import admin
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import include, path

admin.site.site_header = "BeHobby"
admin.site.site_title = "BeHobby"

urlpatterns = [
    path("", lambda request: redirect("admin:index")),
    path("health", lambda request: HttpResponse("ok", content_type="text/plain")),
    path("admin/", admin.site.urls),
    path("orders/", include("apps.sales.urls")),
    path("inventory/", include("apps.inventory.urls")),
]
