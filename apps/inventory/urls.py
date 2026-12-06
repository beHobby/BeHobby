from django.urls import path

from . import views

app_name = "inventory"
urlpatterns = [
    path("", views.inventory, name="list"),
    path("lot/<int:pk>/", views.lot_detail, name="lot"),
    path("photo/<int:pk>/<str:size>.jpg", views.photo, name="photo"),
    path("p/<str:token>.jpg", views.photo_public, name="photo_public"),
    path("add/", views.add_stock, name="add"),
    path("scan/", views.scan, name="scan"),
    path("export/", views.export_lots, name="export"),
    path("backups/", views.backups, name="backups"),
    path("backups/<str:name>", views.backup_download, name="backup_download"),
    path("backups/<str:name>/restore/", views.backup_restore, name="backup_restore"),
    path("scan/phone/", views.phone_link, name="phone_link"),
    path("scan/phone/<str:token>/results/", views.phone_results, name="phone_results"),
    path("phone/", views.phone_code, name="phone_code"),
    path("phone/<str:token>/", views.phone_camera, name="phone"),
    path("columns/", views.save_columns, name="columns"),
    path("pricing/", views.pricing, name="pricing"),
    path("purchases/", views.purchases, name="purchases"),
    path("part-out/", views.part_out_view, name="part_out"),
    path("progress/", views.progress_view, name="progress"),
    path("purchases/<int:pk>/", views.purchase_detail, name="purchase"),
    path("purchases/<int:pk>/prices/", views.purchase_prices, name="purchase_prices"),
    path("purchases/template.xlsx", views.purchase_template, name="purchase_template"),
]
