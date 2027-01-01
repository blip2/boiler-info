from django.contrib import admin
from django.contrib.auth.views import LoginView, LogoutView
from django.urls import include, path
from oauth2_provider import views as oauth

from plant import pages
from plant.mcp import mcp, mcp_upload
from plant.views import ingest

# Only what Claude needs to sign in. The .well-known addresses must be at the root of the site.
oauth_urls = [
    path("ops/oauth/authorize/", oauth.AuthorizationView.as_view(), name="authorize"),
    path("ops/oauth/token/", oauth.TokenView.as_view(), name="token"),
    path("ops/oauth/revoke/", oauth.RevokeTokenView.as_view(), name="revoke-token"),
    path(
        ".well-known/oauth-authorization-server", oauth.OAuthServerMetadataView.as_view(),
        name="oauth-server-metadata",
    ),
    path(
        ".well-known/oauth-protected-resource/<path:resource_path>",
        oauth.OAuthProtectedResourceMetadataView.as_view(), name="oauth-resource-metadata-path",
    ),
]

urlpatterns = [
    path("", include((oauth_urls, "oauth2_provider"))),
    path("ops/", pages.home, name="home"),
    path("ops/login/", LoginView.as_view(template_name="plant/login.html"), name="login"),
    path("ops/logout/", LogoutView.as_view(), name="logout"),
    path("ops/scans/upload/", pages.upload, name="upload"),
    path("ops/scans/<int:pk>/", pages.scan, name="scan"),
    path("ops/scans/<int:pk>/delete/", pages.delete_scan, name="delete-scan"),
    path("ops/scans/<int:pk>/<int:page>.jpg", pages.scan_page, name="scan-page"),
    path("ops/sheets/new/", pages.new_sheet, name="new-sheet"),
    path("ops/sheets/<int:pk>/", pages.sheet, name="sheet"),
    path("ops/sheets/<int:pk>/discard/", pages.discard_sheet, name="discard-sheet"),
    path("ops/sheets/<int:pk>/correct/", pages.correct_sheet, name="correct-sheet"),
    path("ops/admin/", admin.site.urls),
    path("ops/api/ingest/", ingest),
    path("ops/mcp", mcp),
    path("ops/mcp/upload/<str:ticket>/", mcp_upload, name="mcp-upload"),
]
