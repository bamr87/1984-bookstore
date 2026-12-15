"""``/covers/``: included from the site's urls."""

from django.urls import path

from . import views

urlpatterns = [path("<path:name>", views.cover, name="cover")]
