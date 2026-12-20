from django.urls import path
from . import views

urlpatterns = [
    path("search/", views.product_search, name="product_search"),
    path("products/", views.product_list, name="product_list"), path("products/new/", views.product_create, name="product_create"),
    path("products/labels/", views.product_label_select, name="product_label_select"),
    path("products/labels/print/", views.product_labels, name="product_labels"),
    path("products/bulk-edit/", views.product_bulk_edit, name="product_bulk_edit"),
    path("products/<int:product_id>/", views.product_detail, name="product_detail"), path("products/<int:product_id>/edit/", views.product_edit, name="product_edit"), path("products/<int:product_id>/archive/", views.product_archive, name="product_archive"), path("products/<int:product_id>/restore/", views.product_restore, name="product_restore"),
    path("products/<int:product_id>/supplier-codes/",views.product_supplier_code_add,name="product_supplier_code_add"),
    path("products/<int:product_id>/supplier-codes/<int:code_id>/delete/",views.product_supplier_code_delete,name="product_supplier_code_delete"),
    path("categories/new/", views.category_create, name="category_create"), path("locations/", views.location_list, name="location_list"), path("locations/new/", views.location_create, name="location_create"),
]
