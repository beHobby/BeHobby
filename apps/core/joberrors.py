"""Background job errors in a shop owner's words (Yves 3 Dec: shops must be able to investigate a failed run
themselves, without admin pages): what kind of failure it was, what it means and what to do."""

import re

# key: (title, what it means, what to do); checked in this order, the first match wins
KINDS = {
    "stopped": ("Stopped before it finished",
                "The run was interrupted: BeSync was restarted (usually for an update) or someone stopped it by hand.",
                "Nothing: the next run picks up where this one stopped. Only look further if it keeps happening "
                "outside updates."),
    "never_finished": ("Never finished",
                       "The run started but never reported back, most likely because the server restarted "
                       "while it was busy.",
                       "Nothing if it happened once. If it keeps happening, tell the BeSync team."),
    "budget": ("Daily call budget used up",
               "BeSync stopped calling this marketplace because it reached the daily number of API calls set for "
               "it, to stay inside the marketplace's limits.",
               "Nothing: it resumes when the 24 hours roll over. If it happens often, ask the BeSync team to "
               "raise the budget or spread the calls."),
    "rate_limited": ("Too many calls (rate limited)",
                     "The marketplace asked BeSync to slow down (HTTP 429).",
                     "Nothing: the next run retries. If it happens every day, tell the BeSync team."),
    "auth": ("Login refused by the marketplace",
             "The marketplace did not accept BeSync's keys (HTTP 401/403): they may have been changed, revoked or "
             "expired, or the IP address is not allowed.",
             "Check the API keys and allowed IP of this marketplace in its seller settings, then tell the BeSync "
             "team if they changed."),
    "timeout": ("The marketplace answered too slowly",
                "BeSync waited for the marketplace but got no answer in time.",
                "Nothing if it is rare: the next run retries. Compare with the website check of that marketplace: "
                "if its site was slow or down at the same time, the problem was on their side."),
    "server_error": ("Error on the marketplace's side",
                     "The marketplace answered with a server error (HTTP 5xx): it was down or busy.",
                     "Nothing: the next run retries. The website history of that marketplace shows whether it "
                     "was down then."),
    "connection": ("No connection",
                   "BeSync could not reach the marketplace at all (network or name lookup failed).",
                   "Nothing if it is rare. If every marketplace failed at the same time, the problem was on "
                   "BeSync's server: see the outages above."),
    "data": ("The marketplace refused or returned unexpected data",
             "The marketplace answered, but with an error about the request or data BeSync did not expect.",
             "Send the technical details below to the BeSync team: this needs a fix in BeSync."),
    "other": ("Unexpected error in BeSync",
              "Something went wrong inside BeSync.",
              "Send the technical details below to the BeSync team."),
}

_PATTERNS = [
    ("stopped", r"KeyboardInterrupt|SystemExit|Marked as stopped by hand|^\s*$"),
    ("budget", r"daily call budget"),
    ("rate_limited", r"HTTP 429|too many requests|rate limit"),
    ("auth", r"HTTP 40[13]\b|unauthori[sz]ed|forbidden|invalid (token|signature|key|consumer)|"
             r"SIGNATURE_INVALID|TOKEN_IP_MISMATCHED|INVALID_API_KEY"),
    ("timeout", r"timed? ?out|Timeout"),
    ("server_error", r"HTTP 5\d\d"),
    ("connection", r"ConnectionError|Max retries|Name or service not known|Temporary failure in name resolution|"
                   r"Connection (refused|reset|aborted)|NewConnectionError|SSLError"),
    ("data", r"HTTP 4\d\d|BrickLink .*: \d{3}|BrickOwl .*:|returned .* orders|No BrickOwl|WooCommerce"),
]


def kind_of(error: str, status: str = "failed") -> str:
    if status == "running":
        return "never_finished"
    for key, pattern in _PATTERNS:
        if re.search(pattern, error or "", re.IGNORECASE):
            return key
    return "other"


def explain(error: str, status: str = "failed") -> dict:
    key = kind_of(error, status)
    title, means, todo = KINDS[key]
    return {"key": key, "title": title, "means": means, "todo": todo}
