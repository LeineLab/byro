from unittest import mock

import pytest
from django.core import mail as django_mail
from django.core.files.storage import FileSystemStorage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from rest_framework.authtoken.models import Token
from rest_framework.test import APIClient

from byro.documents.models import Document
from byro.mails.models import EMail, RecipientType
from byro.mails.send import SendMailException
from byro.members.models import Member


def list_url(member_pk):
    return reverse("api:member-mails-list", kwargs={"member_pk": member_pk})


def send_url(member_pk, pk):
    return reverse("api:member-mails-send", kwargs={"member_pk": member_pk, "pk": pk})


def detail_url(member_pk, pk):
    return reverse("api:member-mails-detail", kwargs={"member_pk": member_pk, "pk": pk})


@pytest.fixture
def api_client(create_user):
    token, _ = Token.objects.get_or_create(
        user=create_user("api_user", is_staff=True)
    )
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Token {token.key}")
    return client


@pytest.fixture
def other_member():
    return Member.objects.create(
        email="other@hacker.space", number="2", name="Some One Else"
    )


@pytest.fixture
def create_document(use_document_storage, tmp_path):
    use_document_storage(FileSystemStorage(location=str(tmp_path)))

    def create(member):
        return Document.objects.create(
            document=SimpleUploadedFile("existing.txt", b"existing"),
            title="Existing document",
            member=member,
        )

    return create


PAYLOAD = {"subject": "Hello", "text": "Dear member"}


@pytest.mark.django_db
def test_create_stores_mail_in_outbox(api_client, member):
    response = api_client.post(list_url(member.pk), PAYLOAD, format="json")

    assert response.status_code == 201
    data = response.json()
    assert data["status"] == "outbox"
    assert data["sent"] is None
    mail = EMail.objects.get()
    assert mail.to_type == RecipientType.MEMBER
    assert mail.get_member_recipients() == [member]
    assert mail.sent is None
    assert django_mail.outbox == []


@pytest.mark.django_db
def test_create_with_send_delivers_mail(api_client, member):
    response = api_client.post(
        list_url(member.pk), {**PAYLOAD, "send": True}, format="json"
    )

    assert response.status_code == 201
    assert response.json()["status"] == "sent"
    assert EMail.objects.get().sent is not None
    assert len(django_mail.outbox) == 1
    assert django_mail.outbox[0].to == [member.email]


@pytest.mark.django_db
def test_recipient_cannot_be_set_by_request(api_client, member, other_member):
    api_client.post(
        list_url(member.pk),
        {**PAYLOAD, "to": "evil@example.org", "to_type": "all_members"},
        format="json",
    )

    mail = EMail.objects.get()
    assert mail.to_type == RecipientType.MEMBER
    assert mail.to == ""
    assert mail.get_member_recipients() == [member]


@pytest.mark.django_db
def test_member_without_address_is_rejected(api_client):
    member = Member.objects.create(name="No Address", email="")

    response = api_client.post(list_url(member.pk), PAYLOAD, format="json")

    assert response.status_code == 400
    assert not EMail.objects.exists()


@pytest.mark.django_db
def test_attachments_must_belong_to_member(
    api_client, member, other_member, create_document
):
    own = create_document(member)
    foreign = create_document(other_member)

    response = api_client.post(
        list_url(member.pk), {**PAYLOAD, "attachments": [foreign.pk]}, format="json"
    )
    assert response.status_code == 400
    assert not EMail.objects.exists()

    response = api_client.post(
        list_url(member.pk), {**PAYLOAD, "attachments": [own.pk]}, format="json"
    )
    assert response.status_code == 201
    assert response.json()["attachments"] == [own.pk]


@pytest.mark.django_db
def test_failed_send_keeps_mail_in_outbox(api_client, member):
    with mock.patch.object(EMail, "send", side_effect=SendMailException("boom")):
        response = api_client.post(
            list_url(member.pk), {**PAYLOAD, "send": True}, format="json"
        )

    assert response.status_code == 502
    assert response.json()["error"] == "boom"
    assert response.json()["mail"]["status"] == "outbox"
    assert EMail.objects.get().sent is None


@pytest.mark.django_db
def test_send_outbox_mail(api_client, member):
    mail = EMail.for_member(member, **PAYLOAD)
    mail.save()

    response = api_client.post(send_url(member.pk, mail.pk))

    assert response.status_code == 200
    assert response.json()["status"] == "sent"
    assert len(django_mail.outbox) == 1

    again = api_client.post(send_url(member.pk, mail.pk))
    assert again.status_code == 409
    assert len(django_mail.outbox) == 1


@pytest.mark.django_db
def test_list_and_detail_only_show_mails_of_member(api_client, member, other_member):
    mine = EMail.for_member(member, **PAYLOAD)
    mine.save()
    theirs = EMail.for_member(other_member, **PAYLOAD)
    theirs.save()

    response = api_client.get(list_url(member.pk))
    assert [m["id"] for m in response.json()["results"]] == [mine.pk]
    assert api_client.get(detail_url(member.pk, mine.pk)).status_code == 200
    assert api_client.get(detail_url(member.pk, theirs.pk)).status_code == 404
    assert api_client.post(send_url(member.pk, theirs.pk)).status_code == 404
    assert not django_mail.outbox


@pytest.mark.django_db
def test_unknown_member_is_404_and_anonymous_is_401(api_client, member):
    assert api_client.get(list_url(member.pk + 999)).status_code == 404
    assert api_client.post(list_url(member.pk + 999), PAYLOAD).status_code == 404
    api_client.credentials()
    assert api_client.get(list_url(member.pk + 999)).status_code == 401
    assert api_client.post(list_url(member.pk), PAYLOAD).status_code == 401


def outbox_url(name=""):
    return reverse(f"api:outbox-{name}" if name else "api:outbox-list")


def make_mail(member, **kwargs):
    mail = EMail.for_member(member, **{**PAYLOAD, **kwargs})
    mail.save()
    return mail


@pytest.mark.django_db
def test_delete_unsent_mail(api_client, member, other_member):
    mail = make_mail(member)
    foreign = make_mail(other_member)

    assert api_client.delete(detail_url(member.pk, foreign.pk)).status_code == 404
    assert api_client.delete(detail_url(member.pk, mail.pk)).status_code == 204
    assert list(EMail.objects.all()) == [foreign]


@pytest.mark.django_db
def test_sent_mail_cannot_be_deleted(api_client, member):
    mail = make_mail(member)
    mail.send()

    assert api_client.delete(detail_url(member.pk, mail.pk)).status_code == 409
    assert EMail.objects.filter(pk=mail.pk).exists()


@pytest.mark.django_db
def test_outbox_lists_only_unsent_mails_of_everybody(
    api_client, member, other_member
):
    first = make_mail(member)
    second = make_mail(other_member)
    make_mail(member).send()

    results = api_client.get(outbox_url()).json()["results"]

    assert [m["id"] for m in results] == [first.pk, second.pk]
    assert results[0]["to_type"] == "member"
    assert member.email in results[0]["recipient"]


@pytest.mark.django_db
def test_bulk_send_all_or_selected(api_client, member, other_member):
    first = make_mail(member)
    second = make_mail(other_member)

    response = api_client.post(outbox_url("send"), {"ids": [first.pk, 9999]}, format="json")
    assert response.json() == {"sent": [first.pk], "failed": [], "not_found": [9999]}
    assert len(django_mail.outbox) == 1

    response = api_client.post(outbox_url("send"), {}, format="json")
    assert response.json()["sent"] == [second.pk]
    assert len(django_mail.outbox) == 2

    response = api_client.post(outbox_url("send"), {}, format="json")
    assert response.json() == {"sent": [], "failed": [], "not_found": []}


@pytest.mark.django_db
def test_bulk_send_continues_after_failure(api_client, member, other_member):
    bad = make_mail(member)
    good = make_mail(other_member)
    real_send = EMail.send

    def send(self):
        if self.pk == bad.pk:
            raise SendMailException("boom")
        return real_send(self)

    with mock.patch.object(EMail, "send", send):
        response = api_client.post(outbox_url("send"), {}, format="json")

    assert response.json() == {
        "sent": [good.pk],
        "failed": [{"id": bad.pk, "error": "boom"}],
        "not_found": [],
    }


@pytest.mark.django_db
def test_bulk_delete_needs_ids_and_spares_sent_mails(api_client, member):
    pending = make_mail(member)
    sent = make_mail(member)
    sent.send()

    assert api_client.post(outbox_url("delete"), {}, format="json").status_code == 400
    assert api_client.post(outbox_url("delete"), {"ids": []}, format="json").status_code == 400
    assert EMail.objects.count() == 2

    response = api_client.post(
        outbox_url("delete"), {"ids": [pending.pk, sent.pk]}, format="json"
    )
    assert response.json() == {"deleted": [pending.pk], "not_found": [sent.pk]}
    assert list(EMail.objects.all()) == [sent]


@pytest.mark.django_db
def test_outbox_requires_authentication(api_client):
    api_client.credentials()
    assert api_client.get(outbox_url()).status_code == 401
    assert api_client.post(outbox_url("send")).status_code == 401
    assert api_client.post(outbox_url("delete"), {"ids": [1]}, format="json").status_code == 401
