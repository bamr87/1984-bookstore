"""``/staff/``: the staff workbench (the page; everything else it does goes through ``/api/v1``)."""

from django.urls import path

from . import views

app_name = "staff"
urlpatterns = [
    path("", views.index, name="index"),
]
