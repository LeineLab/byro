from decimal import Decimal

import django_filters
from django.db import transaction
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema
from rest_framework import mixins, status
from rest_framework.decorators import action
from rest_framework.parsers import MultiPartParser
from rest_framework.renderers import BaseRenderer
from rest_framework.response import Response
from rest_framework.viewsets import GenericViewSet, ModelViewSet

from byro.bookkeeping.special_accounts import SpecialAccounts
from byro.documents.models import Document, guess_mime_type
from byro.mails.models import EMail, RecipientType
from byro.mails.send import SendMailException
from byro.members.models import Member, Membership

from .serializers import (
    DocumentSerializer,
    DocumentUploadSerializer,
    MemberMailCreateSerializer,
    MemberMailSerializer,
    MemberSerializer,
    MembershipSerializer,
    OutboxDeleteSerializer,
    OutboxIdsSerializer,
    OutboxMailSerializer,
)


class MemberFilter(django_filters.FilterSet):
    email = django_filters.CharFilter(field_name="email", lookup_expr="iexact")
    email__contains = django_filters.CharFilter(
        field_name="email", lookup_expr="icontains"
    )
    number = django_filters.CharFilter(field_name="number", lookup_expr="exact")
    name__contains = django_filters.CharFilter(
        field_name="name", lookup_expr="icontains"
    )
    is_active = django_filters.BooleanFilter(method="filter_is_active")
    secret_token = django_filters.CharFilter(
        field_name="profile_memberpage__secret_token", lookup_expr="exact"
    )

    def filter_is_active(self, queryset, name, value):
        from django.db.models import Q
        from django.utils.timezone import now as tz_now

        today = tz_now().date()
        active_q = Q(memberships__start__lte=today) & (
            Q(memberships__end__isnull=True) | Q(memberships__end__gte=today)
        )
        if value:
            return queryset.filter(active_q).distinct()
        return queryset.exclude(active_q).distinct()

    class Meta:
        model = Member
        fields = []


BALANCE_TYPE_MAP = {
    "payment": lambda: (SpecialAccounts.fees_receivable, SpecialAccounts.bank),
    "initial": lambda: (
        SpecialAccounts.opening_balance,
        SpecialAccounts.fees_receivable,
    ),
    "waiver": lambda: (SpecialAccounts.fees_receivable, SpecialAccounts.lost_income),
}


class MemberViewSet(ModelViewSet):
    queryset = Member.all_objects.all()
    serializer_class = MemberSerializer
    filterset_class = MemberFilter
    http_method_names = ["get", "post", "put", "patch", "head", "options"]

    def perform_create(self, serializer):
        # Logging is done inside serializer.create()
        serializer.save()

    def perform_update(self, serializer):
        # Logging is done inside serializer.update()
        serializer.save()

    @action(detail=True, methods=["get"])
    def balance(self, request, pk=None):
        member = self.get_object()
        return Response({"balance": member.balance})

    @action(detail=True, methods=["post"], url_path="adjust-balance")
    def adjust_balance(self, request, pk=None):
        member = self.get_object()

        amount_str = request.data.get("amount")
        memo = request.data.get("memo", "")
        balance_type = request.data.get("type", "payment")
        value_datetime_str = request.data.get("value_datetime")

        if amount_str is None:
            return Response(
                {"error": "amount is required"}, status=status.HTTP_400_BAD_REQUEST
            )
        try:
            amount = Decimal(str(amount_str))
        except Exception:
            return Response(
                {"error": "invalid amount"}, status=status.HTTP_400_BAD_REQUEST
            )

        if balance_type not in BALANCE_TYPE_MAP:
            return Response(
                {"error": f"type must be one of {list(BALANCE_TYPE_MAP.keys())}"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        from_, to_ = BALANCE_TYPE_MAP[balance_type]()

        if value_datetime_str:
            from django.utils.dateparse import parse_date, parse_datetime

            value_datetime = parse_datetime(value_datetime_str) or parse_date(
                value_datetime_str
            )
            if value_datetime is None:
                return Response(
                    {"error": "invalid value_datetime"},
                    status=status.HTTP_400_BAD_REQUEST,
                )
        else:
            from django.utils.timezone import now

            value_datetime = now()

        changed = member.adjust_balance(
            user_or_context=request,
            memo=memo or "API balance adjustment",
            amount=amount,
            from_=from_,
            to_=to_,
            value_datetime=value_datetime,
        )

        if not changed:
            return Response(
                {"error": "no change made (amount was zero)"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        member.log(
            request, ".finance.balance_adjusted", amount=str(amount), type=balance_type
        )
        return Response({"balance": member.balance})


class MembershipViewSet(ModelViewSet):
    serializer_class = MembershipSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # The member comes from the URL only, and is looked up after the
        # authentication and permission checks
        self.member = get_object_or_404(Member.all_objects, pk=self.kwargs["member_pk"])

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Membership.objects.none()
        return Membership.objects.filter(member=self.member)

    def perform_create(self, serializer):
        instance = serializer.save(member=self.member)
        request = self.request
        self.member.log(request, ".membership.created", membership_id=instance.pk)
        self.member.update_liabilites()

    def perform_update(self, serializer):
        instance = serializer.save()
        member = instance.member
        request = self.request
        member.log(request, ".membership.updated", membership_id=instance.pk)
        member.update_liabilites()

    def perform_destroy(self, instance):
        member = instance.member
        request = self.request
        member.log(request, ".membership.deleted", membership_id=instance.pk)
        instance.delete()
        member.update_liabilites()


class FileRenderer(BaseRenderer):
    """Lets a client ask for any media type: the file is sent as it is."""

    media_type = "*/*"
    format = "file"
    charset = None
    render_style = "binary"

    def render(self, data, accepted_media_type=None, renderer_context=None):
        return data


class MemberDocumentViewSet(
    mixins.ListModelMixin, mixins.RetrieveModelMixin, GenericViewSet
):
    serializer_class = DocumentSerializer
    parser_classes = [MultiPartParser]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # The member comes from the URL only, and is looked up after the
        # authentication and permission checks
        self.member = get_object_or_404(Member.all_objects, pk=self.kwargs["member_pk"])

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return Document.objects.none()
        return Document.objects.filter(member=self.member)

    @extend_schema(responses={(200, "*/*"): OpenApiTypes.BINARY})
    @action(detail=True, methods=["get"], renderer_classes=[FileRenderer])  # urls.py repeats it
    def download(self, request, *args, **kwargs):
        """The file of the document. It is always sent as an attachment, with
        the type detected from its content for PDF files and images."""
        document = self.get_object()
        try:
            # FileResponse closes the handle when it is done
            handle = document.open_file()
        except FileNotFoundError:
            raise Http404
        document.mime_type_guessed = guess_mime_type(next(handle.chunks(), b""))
        handle.seek(0)
        return FileResponse(
            handle,
            content_type=document.inline_mime_type or "application/octet-stream",
            as_attachment=True,
            filename=document.download_filename,
        )

    @extend_schema(
        request=DocumentUploadSerializer, responses={201: DocumentSerializer}
    )
    def create(self, request, *args, **kwargs):
        serializer = DocumentUploadSerializer(
            data=request.data, context=self.get_serializer_context()
        )
        serializer.is_valid(raise_exception=True)
        # Document.save() stores the file, calculates the content hash and
        # logs ".stored". The document and both log entries are created
        # together or not at all, as in the member view of the office.
        with transaction.atomic():
            document = serializer.save(member=self.member)
            self.member.log(
                request,
                ".document.created",
                document=document,
                content_hash=document.content_hash,
            )
        return Response(
            self.get_serializer(document).data, status=status.HTTP_201_CREATED
        )


class MemberMailViewSet(
    mixins.ListModelMixin,
    mixins.RetrieveModelMixin,
    mixins.DestroyModelMixin,
    GenericViewSet,
):
    """The mails to one member: stored in the outbox or sent."""

    serializer_class = MemberMailSerializer

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        # The member comes from the URL only, and is looked up after the
        # authentication and permission checks
        self.member = get_object_or_404(Member.all_objects, pk=self.kwargs["member_pk"])

    def get_queryset(self):
        if getattr(self, "swagger_fake_view", False):
            return EMail.objects.none()
        return EMail.objects.filter(
            to_type=RecipientType.MEMBER, members=self.member
        ).order_by("-pk")

    def _error_response(self, mail, error):
        return Response(
            {
                "error": str(error),
                "mail": self.get_serializer(mail).data,
            },
            status=status.HTTP_502_BAD_GATEWAY,
        )

    @extend_schema(
        request=MemberMailCreateSerializer,
        responses={201: MemberMailSerializer, 502: None},
    )
    def create(self, request, *args, **kwargs):
        context = {**self.get_serializer_context(), "member": self.member}
        serializer = MemberMailCreateSerializer(data=request.data, context=context)
        serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data)
        attachments = data.pop("attachments", [])
        send = data.pop("send")
        with transaction.atomic():
            mail = EMail.for_member(self.member, **data)
            mail.save()
            mail.attachments.set(attachments)
        if send:
            try:
                mail.send()
            except SendMailException as e:
                # The mail stays in the outbox, and a delivery that did
                # take place is recorded; sending again reaches the rest.
                return self._error_response(mail, e)
            mail.refresh_from_db()
        return Response(self.get_serializer(mail).data, status=status.HTTP_201_CREATED)

    @extend_schema(responses={204: None, 409: None})
    def destroy(self, request, *args, **kwargs):
        mail = self.get_object()
        if mail.sent:
            return Response(
                {"error": "A sent mail cannot be deleted."},
                status=status.HTTP_409_CONFLICT,
            )
        mail.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

    @extend_schema(request=None, responses={200: MemberMailSerializer, 502: None})
    @action(detail=True, methods=["post"])
    def send(self, request, *args, **kwargs):
        mail = self.get_object()
        if mail.sent:
            return Response(
                {"error": "This mail has been sent already."},
                status=status.HTTP_409_CONFLICT,
            )
        try:
            mail.send()
        except SendMailException as e:
            mail.refresh_from_db()
            return self._error_response(mail, e)
        except TypeError:
            # sent by somebody else after it was loaded
            return Response(
                {"error": "This mail has been sent already."},
                status=status.HTTP_409_CONFLICT,
            )
        mail.refresh_from_db()
        return Response(self.get_serializer(mail).data)


class OutboxViewSet(mixins.ListModelMixin, GenericViewSet):
    """The mails that wait to be sent, whoever they are addressed to."""

    serializer_class = OutboxMailSerializer

    def get_queryset(self):
        return (
            EMail.objects.filter(sent__isnull=True)
            .order_by("pk")
            .with_member_recipients()
        )

    def _selected(self, ids):
        mails = {m.pk: m for m in self.get_queryset().filter(pk__in=ids)}
        return mails, [pk for pk in ids if pk not in mails]

    @extend_schema(request=OutboxIdsSerializer, responses={200: dict})
    @action(detail=False, methods=["post"])
    def send(self, request):
        """Send the mails of the outbox, or the ones with the given ids. Every
        mail is sent on its own: one that fails does not stop the others."""
        serializer = OutboxIdsSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data.get("ids")
        if ids is None:
            mails, not_found = list(self.get_queryset()), []
        else:
            by_id, not_found = self._selected(ids)
            mails = [by_id[pk] for pk in dict.fromkeys(ids) if pk in by_id]
        sent, failed = [], []
        for mail in mails:
            try:
                mail.send()
            except SendMailException as e:
                failed.append({"id": mail.pk, "error": str(e)})
            except TypeError:
                # sent by somebody else after it was loaded
                not_found.append(mail.pk)
            else:
                sent.append(mail.pk)
        return Response({"sent": sent, "failed": failed, "not_found": not_found})

    @extend_schema(request=OutboxDeleteSerializer, responses={200: dict})
    @action(detail=False, methods=["post"])
    def delete(self, request):
        """Delete the mails with the given ids from the outbox. Sent mails are
        never deleted. The ids are required, there is no "delete everything"."""
        serializer = OutboxDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        mails, not_found = self._selected(serializer.validated_data["ids"])
        with transaction.atomic():
            for mail in mails.values():
                mail.delete()
        return Response({"deleted": list(mails), "not_found": not_found})
