from django.urls import path

from .views import (
    ActivationView, LoginView, LogoutView, RefreshCookieView, RegistrationView,
    PasswordConfirmView, PasswordResetView,
)


urlpatterns = [
    path("password_reset/", PasswordResetView.as_view(),
         name="password_reset"),
    path("password_confirm/<str:uidb64>/<str:token>/",
         PasswordConfirmView.as_view(), name="password_confirm"),
    path("token/refresh/", RefreshCookieView.as_view(), name="token_refresh"),
    path("logout/", LogoutView.as_view(), name="logout"),
    path("activate/<str:uidb64>/<str:token>/", ActivationView.as_view(),
         name="activate"),
    path("login/", LoginView.as_view(), name="login"),
    path("register/", RegistrationView.as_view(), name="register"),
]
