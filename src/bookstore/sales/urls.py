from django.urls import path

from . import views

urlpatterns = [
    path("", views.till, name="till"),
    path("receipt/<str:order_id>/", views.receipt, name="till-receipt"),
]
