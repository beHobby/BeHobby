"""Screen language: each user picks theirs in Settings › My preferences.

The choice is kept in the session so it costs no query per page. Users who never chose get the
language their browser asks for (Django's LocaleMiddleware), if BeSync has it, else English.
"""

from django.conf import settings
from django.utils import translation

SESSION_KEY = "besync_language"


def available() -> list[tuple[str, str]]:
    return list(settings.LANGUAGES)


def planned() -> list[tuple[str, str]]:
    ready = {code.split("-")[0] for code, _ in settings.LANGUAGES}
    return [(c, n) for c, n in getattr(settings, "BESYNC_PLANNED_LANGUAGES", []) if c.split("-")[0] not in ready]


def is_available(code: str) -> bool:
    return code in dict(settings.LANGUAGES)


def remember(request, code: str) -> None:
    """Store the user's choice in the session ("" = follow the browser) and use it at once."""
    request.session[SESSION_KEY] = code
    _activate(request, code)


def _activate(request, code):
    if code and is_available(code):
        translation.activate(code)
        request.LANGUAGE_CODE = translation.get_language()


class UserLanguageMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            code = request.session.get(SESSION_KEY)
            if code is None:
                from apps.sales.models import PickerSettings
                code = PickerSettings.objects.filter(user=user).values_list("language", flat=True).first() or ""
                request.session[SESSION_KEY] = code
            _activate(request, code)
        return self.get_response(request)
