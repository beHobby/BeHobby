from django.contrib import admin
from django.http import HttpResponse
from django.shortcuts import redirect
from django.urls import include, path

from apps.sales import views as sales_views

admin.site.site_header = "BeHobby"
admin.site.site_title = "BeHobby"

urlpatterns = [
    path("", sales_views.home, name="home"),
    path("shop/logo.png", sales_views.shop_logo, name="shop_logo"),
    path("health", sales_views.health, name="health"),
    path("health/", sales_views.health),
    path("admin/", admin.site.urls),
    path("orders/", include("apps.sales.urls")),
    path("inventory/", include("apps.inventory.urls")),
]
