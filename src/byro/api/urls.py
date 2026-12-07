from django.urls import path
from drf_spectacular.views import SpectacularAPIView, SpectacularSwaggerView
from rest_framework.routers import DefaultRouter

from .views import (
    FileRenderer,
    MemberDocumentViewSet,
    MemberMailViewSet,
    MembershipViewSet,
    MemberViewSet,
    OutboxViewSet,
)

app_name = "api"

router = DefaultRouter()
router.register("members", MemberViewSet, basename="members")

membership_list = MembershipViewSet.as_view({"get": "list", "post": "create"})
membership_detail = MembershipViewSet.as_view(
    {"get": "retrieve", "put": "update", "patch": "partial_update", "delete": "destroy"}
)
document_list = MemberDocumentViewSet.as_view({"get": "list", "post": "create"})
document_detail = MemberDocumentViewSet.as_view({"get": "retrieve"})
document_download = MemberDocumentViewSet.as_view(
    {"get": "download"}, renderer_classes=[FileRenderer]
)
mail_list = MemberMailViewSet.as_view({"get": "list", "post": "create"})
mail_detail = MemberMailViewSet.as_view({"get": "retrieve", "delete": "destroy"})
outbox_list = OutboxViewSet.as_view({"get": "list"})
outbox_send = OutboxViewSet.as_view({"post": "send"})
outbox_delete = OutboxViewSet.as_view({"post": "delete"})
mail_send = MemberMailViewSet.as_view({"post": "send"})

urlpatterns = router.urls + [
    path(
        "members/<int:member_pk>/memberships/",
        membership_list,
        name="member-memberships-list",
    ),
    path(
        "members/<int:member_pk>/memberships/<int:pk>/",
        membership_detail,
        name="member-memberships-detail",
    ),
    path(
        "members/<int:member_pk>/documents/",
        document_list,
        name="member-documents-list",
    ),
    path(
        "members/<int:member_pk>/documents/<int:pk>/",
        document_detail,
        name="member-documents-detail",
    ),
    path(
        "members/<int:member_pk>/documents/<int:pk>/download/",
        document_download,
        name="member-documents-download",
    ),
    path("members/<int:member_pk>/mails/", mail_list, name="member-mails-list"),
    path(
        "members/<int:member_pk>/mails/<int:pk>/",
        mail_detail,
        name="member-mails-detail",
    ),
    path(
        "members/<int:member_pk>/mails/<int:pk>/send/",
        mail_send,
        name="member-mails-send",
    ),
    path("mails/outbox/", outbox_list, name="outbox-list"),
    path("mails/outbox/send/", outbox_send, name="outbox-send"),
    path("mails/outbox/delete/", outbox_delete, name="outbox-delete"),
    path(
        "schema/",
        SpectacularAPIView.as_view(permission_classes=[], authentication_classes=[]),
        name="schema",
    ),
    path(
        "docs/",
        SpectacularSwaggerView.as_view(
            url_name="api:schema", permission_classes=[], authentication_classes=[]
        ),
        name="swagger-ui",
    ),
]
