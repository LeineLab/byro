import logging
import secrets
import urllib

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from django.db import connection
from django.http import Http404, HttpRequest, HttpResponseRedirect, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils.cache import add_never_cache_headers
from django.utils.decorators import method_decorator
from django.utils.http import url_has_allowed_host_and_scheme
from django.utils.timezone import now
from django.utils.translation import gettext as _
from django.views.decorators.cache import never_cache
from django.views.generic import TemplateView, View

from byro.common.models import LogEntry
from byro.common.oidc import (
    OIDCError,
    OIDCGroupError,
    build_auth_url,
    exchange_code,
    get_configuration_error,
    get_or_create_user,
    get_verified_email,
    is_oidc_configured,
    validate_id_token,
)
from byro.common.permissions import has_backend_access, log_out
from byro.members.models import Member
from byro.mfa.services import OIDC_LOGIN_SESSION_KEY

logger = logging.getLogger(__name__)


def oidc_redirect_uri():
    """Build the OIDC callback URL from the configured SITE_URL rather than the
    incoming request. This keeps the redirect_uri byte-for-byte identical between
    the authorization request and the token exchange, and uses the correct scheme
    (https) even when byro sits behind a TLS-terminating proxy that Django is not
    told about. It must match the redirect URI registered in the OIDC provider."""
    return urllib.parse.urljoin(settings.SITE_URL, reverse("common:oidc-callback"))


def member_target_response(request, email):
    """Resolve a verified member email to the right response:

    - a redirect to the single matching member page,
    - a selection page when several members share the same email (e.g. a family
      using one address), or
    - ``None`` when no member matches.
    """
    members = list(Member.objects.filter(email__iexact=email))
    if len(members) == 1:
        return redirect(
            "public:memberpage:member.dashboard",
            secret_token=members[0].profile_memberpage.secret_token,
        )
    if members:
        response = render(
            request, "common/auth/member_select.html", {"members": members}
        )
        # Personal data, keep it out of any cache.
        add_never_cache_headers(response)
        return response
    return None


def member_home(request: HttpRequest) -> HttpResponseRedirect:
    """Send a member with an active OIDC session to their own member page.

    Members are not Django-authenticated; their session only carries the verified
    email set during the OIDC callback. If the email no longer maps to a member,
    the stale marker is dropped so we fall back to the login page without looping.
    """
    email = request.session.get("oidc_member_email")
    if email:
        response = member_target_response(request, email)
        if response is not None:
            return response
        request.session.pop("oidc_member_email", None)
    return redirect("common:login")


def password_login_disabled():
    """Whether the username/password login is turned off in favour of OIDC. Only
    takes effect while OIDC is configured, so a misconfiguration cannot lock
    everyone out."""
    return bool(
        settings.OIDC_DISABLE_PASSWORD_LOGIN
        and is_oidc_configured()
        # an ambiguous configuration refuses every OIDC login, see
        # refuse_misconfigured_oidc(): the password login must stay available
        and not get_configuration_error()
    )


def sso_error_redirect():
    """Redirect back to the login page after a failed SSO attempt. With password
    login disabled the redirect is marked, so the page is shown (with the error)
    instead of immediately bouncing to the IdP again."""
    if password_login_disabled():
        return redirect(f"{reverse('common:login')}?sso_error=1")
    return redirect("common:login")


@method_decorator(never_cache, name="dispatch")
class HealthView(View):
    """Unauthenticated health probe for container orchestration and monitoring.

    Answers ``200 {"status": "ok"}`` when the database connection works and
    ``503`` otherwise. Deliberately exposes nothing else (no version, no
    configuration). Listed in ``PermissionMiddleware.UNAUTHENTICATED_URLS``;
    the host header check (``ALLOWED_HOSTS``) still applies, so callers must
    send the configured site host.
    """

    def get(self, request: HttpRequest, *args, **kwargs) -> JsonResponse:
        try:
            connection.ensure_connection()
        except Exception:
            return JsonResponse({"status": "error"}, status=503)
        return JsonResponse({"status": "ok"})


class LoginView(TemplateView):
    template_name = "common/auth/login.html"

    def get(self, request, *args, **kwargs):
        # A member with an active OIDC session should land on their member page,
        # not on the login mask again.
        if request.session.get("oidc_member_email"):
            return redirect("common:member-home")
        # Optionally skip the password login form and go straight to the identity
        # provider. We still render the page after a failed SSO attempt
        # (?sso_error=1) or right after a logout (?loggedout=1) so the user is not
        # bounced to the IdP -- and, with an active IdP session, silently logged
        # in again.
        skip_auto_redirect = "sso_error" in request.GET or "loggedout" in request.GET
        if password_login_disabled() and not skip_auto_redirect:
            return redirect("common:oidc-login")
        return super().get(request, *args, **kwargs)

    def get_context_data(self, **kwargs):
        ctx = super().get_context_data(**kwargs)
        ctx["oidc_enabled"] = is_oidc_configured() and not get_configuration_error()
        ctx["password_login_enabled"] = not password_login_disabled()
        return ctx

    def post(self, request: HttpRequest, *args, **kwargs) -> HttpResponseRedirect:
        if password_login_disabled():
            return redirect("common:oidc-login")
        username = request.POST.get("username")
        password = request.POST.get("password")
        user = authenticate(username=username, password=password)

        if user is None:
            messages.error(
                request, _("No user account matches the entered credentials.")
            )
            return redirect("common:login")

        if not user.is_active:
            messages.error(request, _("User account is deactivated."))
            LogEntry.objects.create(
                content_object=user,
                user=user,
                action_type="byro.common.login.deactivated",
            )
            return redirect("common:login")

        if not has_backend_access(user):
            return reject_login_without_backend_access(request, user)

        # Start a fresh session so a re-login invalidates all previous session
        # values (e.g. a member marker from an earlier OIDC login).
        request.session.flush()
        login(request, user)
        # A password login must never retain the provenance of an earlier OIDC
        # login in the same browser session.
        request.session[OIDC_LOGIN_SESSION_KEY] = False
        LogEntry.objects.create(
            content_object=user, user=user, action_type="byro.common.login.success"
        )
        url = urllib.parse.unquote(request.GET.get("next", ""))
        if url and url_has_allowed_host_and_scheme(url, request.get_host()):
            return redirect(url)

        return redirect("/")


def reject_login_without_backend_access(request, user, sso=False):
    """The credentials were valid, but the account is neither staff nor
    superuser and therefore must not get a backend session. ``sso`` marks a
    failed SSO login, see ``sso_error_redirect()``."""
    messages.error(request, _("This account does not have access to the backend."))
    LogEntry.objects.create(
        content_object=user,
        user=user,
        action_type="byro.common.login.no_access",
    )
    return sso_error_redirect() if sso else redirect("common:login")


def logout_view(request: HttpRequest) -> HttpResponseRedirect:
    log_out(request)
    messages.info(request, _("You have been logged out."))
    if password_login_disabled():
        # The loggedout marker stops the login page from immediately bouncing
        # back to the identity provider, so the user is not silently logged in
        # again by a still-active IdP session.
        return redirect(f"{reverse('common:login')}?loggedout=1")
    return redirect("/")


class LogInfoView(TemplateView):
    template_name = "common/log/info.html"

    def get_context_data(self, *args, **kwargs):
        context = super().get_context_data(*args, **kwargs)
        context["log_head"] = LogEntry.objects.get_chain_end()
        context["now"] = now()
        return context


def refuse_misconfigured_oidc(request):
    """OIDC logins are refused as long as the configuration is ambiguous.
    Returns the response to send, or None if OIDC may be used. The visitor
    only learns that SSO is unavailable; details go to the server log."""
    error = get_configuration_error()
    if not error:
        return None
    logger.error("OIDC login refused, the configuration is ambiguous: %s", error)
    messages.error(
        request,
        _(
            "SSO login is disabled because of a configuration error. "
            "Please contact your administrator."
        ),
    )
    return redirect("common:login")


class OIDCLoginView(View):
    def get(self, request):
        if not is_oidc_configured():
            raise Http404
        refusal = refuse_misconfigured_oidc(request)
        if refusal:
            return refusal
        state = secrets.token_urlsafe(32)
        nonce = secrets.token_urlsafe(32)
        request.session["oidc_state"] = state
        request.session["oidc_nonce"] = nonce
        redirect_uri = oidc_redirect_uri()
        try:
            auth_url = build_auth_url(redirect_uri, state, nonce)
        except OIDCError as e:
            messages.error(request, str(e))
            return sso_error_redirect()
        return HttpResponseRedirect(auth_url)


class OIDCCallbackView(View):
    def get(self, request):
        if not is_oidc_configured():
            raise Http404
        refusal = refuse_misconfigured_oidc(request)
        if refusal:
            return refusal

        error = request.GET.get("error")
        if error:
            error_description = request.GET.get("error_description", error)
            messages.error(
                request, _("SSO login failed: %(error)s") % {"error": error_description}
            )
            return sso_error_redirect()

        try:
            state = request.GET.get("state", "")
            if not state or not secrets.compare_digest(
                state, request.session.get("oidc_state", "")
            ):
                raise OIDCError("Invalid or missing state parameter")

            code = request.GET.get("code")
            if not code:
                raise OIDCError("Missing authorization code")

            nonce = request.session.pop("oidc_nonce", "")
            request.session.pop("oidc_state", None)
            # Persist the consumed state immediately (Django would otherwise only
            # save the session at the end of the request). This closes the race
            # window in which a duplicate callback request -- e.g. from browser
            # prefetch -- would still pass the state check and redeem the
            # single-use authorization code a second time.
            request.session.save()
            redirect_uri = oidc_redirect_uri()

            token_response = exchange_code(code, redirect_uri)
            id_token = token_response.get("id_token")
            if not id_token:
                raise OIDCError("No id_token in token response")

            claims = validate_id_token(id_token, nonce)
            access_token = token_response.get("access_token", "")

            try:
                user = get_or_create_user(claims, access_token)
            except OIDCGroupError:
                # Not in a group that may sign in to the office: no account is
                # created and no office session is started. With member_login,
                # they get their own member page instead of an error.
                if not settings.OIDC_MEMBER_LOGIN:
                    raise
                return self.redirect_to_memberpage(request, claims, access_token)

            if not user.is_active:
                messages.error(request, _("User account is deactivated."))
                return sso_error_redirect()

            if not has_backend_access(user):
                # With password login disabled, the login page would otherwise
                # send the user straight back to the identity provider.
                return reject_login_without_backend_access(request, user, sso=True)

            # Start a fresh session so a re-login invalidates all previous
            # session values (e.g. a member marker left over after ending an
            # impersonation), and the admin reliably gets office access.
            request.session.flush()
            user.backend = "django.contrib.auth.backends.ModelBackend"
            login(request, user)
            # This marker is server-side session state, set only after the
            # complete OIDC callback has validated the token.
            request.session[OIDC_LOGIN_SESSION_KEY] = True
            LogEntry.objects.create(
                content_object=user,
                user=user,
                action_type="byro.common.login.oidc",
            )
            url = urllib.parse.unquote(request.GET.get("next", ""))
            if url and url_has_allowed_host_and_scheme(url, request.get_host()):
                return redirect(url)
            return redirect("/")

        except OIDCError as e:
            messages.error(request, str(e))
            return sso_error_redirect()

    def redirect_to_memberpage(self, request, claims, access_token):
        """Send a non-admin user to their own member page based on their email.

        When several members share the email address, a selection page is shown
        instead of picking one arbitrarily.
        """
        email = get_verified_email(claims, access_token)
        if not Member.objects.filter(email__iexact=email).exists():
            messages.error(
                request,
                _("No member was found for the email address %(email)s.")
                % {"email": email},
            )
            return sso_error_redirect()
        # Start a fresh session (drops any previous Django auth or stale markers,
        # so a re-login fully invalidates the prior session), then record the
        # verified email so enforced member pages can match it.
        logout(request)
        request.session["oidc_member_email"] = email
        return member_target_response(request, email)
