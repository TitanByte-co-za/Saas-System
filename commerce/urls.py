from django.urls import path
from . import views
from .models import Party

urlpatterns = [
 path("reports/",views.operations_report,name="operations_report"),
 path("reports/export.csv",views.operations_report_export,name="operations_report_export"),
 path("returns/",views.sales_return_list,name="sales_return_list"),
 path("returns/new/",views.sales_return_create,name="sales_return_create"),
 path("returns/<int:return_id>/",views.sales_return_detail,name="sales_return_detail"),
 path("customers/",views.party_list,{"kind":Party.Kind.CUSTOMER},name="customer_list"),
 path("customers/export.csv",views.party_export,{"kind":Party.Kind.CUSTOMER},name="customer_export"),
 path("customers/new/",views.party_create,{"kind":Party.Kind.CUSTOMER},name="customer_create"),
 path("customers/<int:party_id>/edit/",views.party_edit,{"kind":Party.Kind.CUSTOMER},name="customer_edit"),
 path("customers/<int:party_id>/archive/",views.party_archive,{"kind":Party.Kind.CUSTOMER},name="customer_archive"),
 path("customers/<int:party_id>/restore/",views.party_restore,{"kind":Party.Kind.CUSTOMER},name="customer_restore"),
 path("suppliers/",views.party_list,{"kind":Party.Kind.SUPPLIER},name="supplier_list"),
 path("suppliers/export.csv",views.party_export,{"kind":Party.Kind.SUPPLIER},name="supplier_export"),
 path("suppliers/new/",views.party_create,{"kind":Party.Kind.SUPPLIER},name="supplier_create"),
 path("suppliers/<int:party_id>/edit/",views.party_edit,{"kind":Party.Kind.SUPPLIER},name="supplier_edit"),
 path("suppliers/<int:party_id>/archive/",views.party_archive,{"kind":Party.Kind.SUPPLIER},name="supplier_archive"),
 path("suppliers/<int:party_id>/restore/",views.party_restore,{"kind":Party.Kind.SUPPLIER},name="supplier_restore"),
 path("orders/",views.order_list,name="order_list"),path("orders/new/",views.order_create,name="order_create"),
 path("orders/<int:order_id>/",views.order_detail,name="order_detail"),path("orders/<int:order_id>/lines/<int:line_id>/dispatch/",views.order_dispatch,name="order_dispatch"),
 path("orders/<int:order_id>/dispatch/",views.order_dispatch_bulk,name="order_dispatch_bulk"),
 path("orders/<int:order_id>/cancel/",views.order_cancel,name="order_cancel"),
 path("quotes/",views.quote_list,name="quote_list"),path("quotes/new/",views.quote_create,name="quote_create"),
 path("quotes/<int:quote_id>/accept/",views.quote_accept,name="quote_accept"),path("quotes/<int:quote_id>/convert/",views.quote_convert,name="quote_convert"),
 path("quotes/<int:quote_id>/sent/",views.quote_mark_sent,name="quote_mark_sent"),
 path("purchases/",views.purchase_order_list,name="purchase_order_list"),path("purchases/from-suggestions/",views.purchase_order_from_suggestions,name="purchase_order_from_suggestions"),path("purchases/new/",views.purchase_order_create,name="purchase_order_create"),
 path("purchases/<int:order_id>/approve/",views.purchase_order_approve,name="purchase_order_approve"),path("purchases/<int:order_id>/lines/<int:line_id>/receive/",views.purchase_order_receive,name="purchase_order_receive"),
 path("purchases/<int:order_id>/receive/",views.purchase_order_receive_bulk,name="purchase_order_receive_bulk"),
]
