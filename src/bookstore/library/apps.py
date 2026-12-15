from django.apps import AppConfig


class LibraryConfig(AppConfig):
    name = "bookstore.library"
    label = "library"
    verbose_name = "Library: text from inside the books"
