from django.urls import path
from . import views
from . import member_views

urlpatterns = [
    path("", views.landing, name="home"), path("signup/", views.signup, name="signup"),
    path("login/", views.login_view, name="login"), path("logout/", views.logout_view, name="logout"),
    path("organizations/new/", views.organization_create, name="organization_create"),
    path("organizations/switch/", views.organization_switch, name="organization_switch"),
    path("organizations/members/", member_views.member_list, name="member_list"),
    path("organizations/members/<int:membership_id>/update/", member_views.member_update, name="member_update"),
    path("organizations/invitations/<int:invitation_id>/revoke/", member_views.invitation_revoke, name="invitation_revoke"),
    path("join/<str:token>/", member_views.invitation_accept, name="invitation_accept"),
    path("dashboard/", views.dashboard, name="dashboard"),
]
