from django.urls import path

from . import views

app_name = "inventory"
urlpatterns = [
    path("", views.inventory, name="list"),
    path("lot/<int:pk>/", views.lot_detail, name="lot"),
    path("add/", views.add_stock, name="add"),
    path("scan/", views.scan, name="scan"),
    path("scan/phone/", views.phone_link, name="phone_link"),
    path("scan/phone/<str:token>/results/", views.phone_results, name="phone_results"),
    path("phone/", views.phone_code, name="phone_code"),
    path("phone/<str:token>/", views.phone_camera, name="phone"),
    path("columns/", views.save_columns, name="columns"),
    path("pricing/", views.pricing, name="pricing"),
    path("purchases/", views.purchases, name="purchases"),
    path("purchases/<int:pk>/", views.purchase_detail, name="purchase"),
]
