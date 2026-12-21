from django.urls import path

from . import views

urlpatterns = [
    path("", views.message_list, name="communications_list"),
    path("new/", views.message_create, name="communications_create"),
    path("<int:message_id>/", views.message_detail, name="communications_detail"),
    path("<int:message_id>/approve/", views.message_approve, name="communications_approve"),
    path("<int:message_id>/send/", views.message_send, name="communications_send"),
    path("<int:message_id>/cancel/", views.message_cancel, name="communications_cancel"),
]
