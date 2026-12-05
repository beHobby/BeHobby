from django.urls import path

from . import counter_views, views

app_name = "sales"
urlpatterns = [
    path("", views.orders, name="orders"),
    path("archive/", views.orders_archive, name="archive"),
    path("picker/", views.picker_home, name="picker"),
    path("counter/", counter_views.counter_desk, name="counter"),
    path("pick/<int:pk>/", views.pick, name="pick"),
    path("pick/<int:pk>/audit/<int:location_pk>/", views.audit, name="audit"),
    path("settings/", views.picker_settings, name="settings"),
    path("settings/billing/", views.billing, name="billing"),
    path("status/", views.status, name="status"),
    path("status/check/<int:pk>/", views.status_check, name="status_check"),
    path("status/website/<int:pk>/", views.status_site, name="status_site"),
    path("status/besync/", views.status_besync, name="status_besync"),
    path("status/besync/jobs/<slug:key>/", views.status_besync_job, name="status_besync_job"),
    path("status/trends/", views.status_trends, name="status_trends"),
    path("status/check/all.csv", views.status_check_all, name="status_check_all"),
    path("pick/<int:pk>/print/", views.pick_print, name="pick_print"),
    path("order/<int:pk>/", views.order, name="order"),
    path("order/<int:pk>/action/", views.order_action, name="order_action"),
    path("order/<int:pk>/label/", views.address_label, name="address_label"),
    path("order/<int:pk>/packing-list/", views.packing_list, name="packing_list"),
]
