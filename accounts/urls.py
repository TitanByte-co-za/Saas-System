from django.urls import path
from django.contrib.auth import views as auth_views
from django.urls import reverse_lazy
from . import views
from . import member_views

urlpatterns = [
    path("", views.landing, name="home"), path("signup/", views.signup, name="signup"),
    path("signup/check-email/", views.signup_verification_sent, name="signup_verification_sent"),
    path("signup/verify/<str:token>/", views.SignupVerificationConfirmView.as_view(), name="signup_verify"),
    path("login/", views.login_view, name="login"), path("logout/", views.logout_view, name="logout"),
    path("account/password/reset/", views.AccountPasswordResetView.as_view(), name="password_reset"),
    path("account/password/reset/sent/", views.AccountPasswordResetDoneView.as_view(), name="password_reset_done"),
    path("account/password/reset/<uidb64>/<token>/", views.AccountPasswordResetConfirmView.as_view(), name="password_reset_confirm"),
    path("account/password/reset/complete/", views.AccountPasswordResetCompleteView.as_view(), name="password_reset_complete"),
    path("account/password/change/", auth_views.PasswordChangeView.as_view(template_name="accounts/password_change_form.html",success_url=reverse_lazy("password_change_done")), name="password_change"),
    path("account/password/change/done/", auth_views.PasswordChangeDoneView.as_view(template_name="accounts/password_change_done.html"), name="password_change_done"),
    path("account/email/change/", views.account_email_change, name="account_email_change"),
    path("account/email/change/sent/", views.account_email_change_sent, name="account_email_change_sent"),
    path("account/email/change/confirm/<str:token>/", views.account_email_change_confirm, name="account_email_change_confirm"),
    path("account/email/change/complete/", views.account_email_change_done, name="account_email_change_done"),
    path("organizations/new/", views.organization_create, name="organization_create"),
    path("organizations/switch/", views.organization_switch, name="organization_switch"),
    path("organizations/members/", member_views.member_list, name="member_list"),
    path("organizations/members/export.csv", member_views.member_data_export, name="member_data_export"),
    path("organizations/members/<int:membership_id>/update/", member_views.member_update, name="member_update"),
    path("organizations/invitations/<int:invitation_id>/revoke/", member_views.invitation_revoke, name="invitation_revoke"),
    path("join/<str:token>/", member_views.invitation_accept, name="invitation_accept"),
    path("dashboard/", views.dashboard, name="dashboard"),
    path("search/", views.workspace_search, name="workspace_search"),
]
