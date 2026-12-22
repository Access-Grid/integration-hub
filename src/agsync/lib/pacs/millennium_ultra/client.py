"""HTTP client for a Millennium Ultra web install.

Millennium Ultra has no API — this drives the same ASP.NET MVC screens an
operator uses, carrying the forms-auth cookie that the AG Connect side-car
captured (the login is captcha-gated, so we can never authenticate
headlessly; see agsync.connect).

Endpoints, all verified against a live install (hosted105.mgiaccess.com):

  GET  /Cardholders/CardholdersHelper/GetList/{ignored}?firstLetter=<ascii>
        JSON roster for one initial letter. The path segment is the row the
        UI has selected and does not affect the result, so we send 0.
  GET  /Cardholders/Cardholders/Index/{id}?pw=200
        The cardholder detail screen. Also the only place card formats are
        enumerated (in each slot's <select>), and the source of the
        __RequestVerificationToken the save posts back.
  POST /Cardholders/Cardholders/Index/{id}
        Full-form save. See html_form — every field must be echoed back.
  GET  /Cardholders/Cardholders/ValidateEncodedCardNumber?...
        "true" when a facility-code/card-number pair is free.
  POST /Cardholders/Cardholders/DeleteCard   (ID, CardID)
        Removed a card from its slot before Millennium 9.8, which has no
        such request: its screen empties the slot and saves the cardholder,
        the card's CardID kept. delete_card_by_number does the same. Used
        when AccessGrid has deleted a credential we wrote and the slot should
        be released; suspension is a different thing and unchecks
        Card_N_Active instead.

There is no endpoint for creating a card: the full-form save does it. An
empty Card_N_CardID tells Millennium to mint one and assign the id itself,
a populated one updates that card in place. Which is the other reason every
field has to be echoed back — the save replaces the whole record, card
slots included, so a field left out is a field erased.

Session expiry is the failure mode that matters, and it does not announce
itself. A dead cookie has been observed producing three different shapes,
none of which looks like an error:

  * the HTML screens 302 to /Account/LogIn
  * the JSON endpoints return an empty 200 body
  * the JSON endpoints return a valid, empty ``[]`` while the HTML screens
    answer 500

The third is the awkward one: a well-formed empty roster is
indistinguishable from a PACS with no cardholders. It used to be the
dangerous one too, reading downstream as "every cardholder was deleted",
but phase 3 now abandons a cycle whose snapshot has no people at all and
declines to act on any cardholder whose page failed to load. So a dead
cookie no longer deletes anything.

What it does instead is stop, quietly, looking exactly like a healthy
install with nothing to do — which is why all three shapes are still raised
as MillenniumAuthError, and why the engine asks for a reconnect rather than
inferring one. An install that genuinely has no cardholders is misreported
by that rule; the trade is deliberate, because being wrong in this
direction prompts a human and being wrong in the other direction is
invisible.
"""

from __future__ import annotations

import json
import logging
import re
import threading
import time
from typing import Any
from urllib.parse import urlparse

import httpx

from ..base import PacsAuthExpired
from . import export as export_mod
from . import import_file
from .html_form import CardholderForm, validation_errors

logger = logging.getLogger(__name__)

HTTP_TIMEOUT = 60.0

# How long to wait for the cardholder export job, and how often to ask. It
# has completed in under a second on a healthy install and 502'd outright on
# a struggling one, so the ceiling is about not hanging a cycle rather than
# about the job being slow.
EXPORT_TIMEOUT_S = 90.0
EXPORT_POLL_INTERVAL_S = 1.0

# The import job's name, and the name our file is uploaded under.
IMPORT_OPERATION = "CardholdersImport"
IMPORT_FILENAME = "agsync-import.csv"
# "Only update matched records - do not add new": a wrong Employee ID can
# never create a cardholder. Millennium applies it to cards too, so it also
# refuses a card in an empty slot.
IMPORT_RULE_UPDATE_ONLY = 2
# "Update existing records when matched - plus add new": used only for an
# import that adds a card, which is the only kind that carries a Card Format
# column. Every row names a cardholder this sync's export just listed, so no
# cardholder should ever be added; the log is checked for it.
IMPORT_RULE_UPDATE_AND_ADD = 3

# The cardholder search screen's form, as it posts a search by Employee ID:
# every field it sends, with the values it sends for "no criterion".
_SEARCH_BLANK = (
    "FirstName LastName MiddleName Sex Address1 Address2 City State Zip Phone "
    "BirthDay EMail CardholderTypeSearch Card_1_PrintedCardNumber "
    "Card_1_ActivationDate Card_1_ActiveSearch Card_1_EncodedCardNumber "
    "Card_1_ExpirationDate Card_1_FacilityCode Card_1_PinCode Card_1_IssueCode "
    "IssueDate ReIssueDate CompanyEMail MasterArea InternalPhone Supervisor "
    "Comment1 AdaShuntSearch VehicleModel BadgeDate VehicleColor EmploymentDate "
    "VehicleYear LicensePlateNo Comment2 UserField3 UserField2 UserField1"
).split()
_SEARCH_DEFAULTS = {
    "MaxRecord": "500",
    "CardholderType": "Cardholder",
    "OwnersAsJson": "[]",
    "Card_1_CardID": "2147483647",
    "Card_1_CardFormat": "-2147483648",
    "Card_1_BadgeType": "0",
    "Card_1_CardClass": "0",
    "Card_1_Tenant_0": "0",
    "Card_1_AccessLevels": "{}",
    "PrimaryLocation": "0",
    "Department": "0",
    "EmployeeClass": "0",
    "ParkingDesignation": "0",
    "ParkingAssignment": "0",
    "ID": "0",
    "TenantsAsJson": "[0]",
    "CarsAsJson": "[]",
    "SplitterWidth": "200",
    "ViewMode": "CardholderSearch",
}

# What to ask the export for. Images are the field that matters by its
# absence: with them the job 504s outright on this install, which is what
# made the endpoint look unusable at first. The rest is the smallest set
# that answers "who carries a trigger card, and what is in their slots" —
# Employee ID is included because it is cheap and occasionally the only
# thing distinguishing two people with the same name.
_EXPORT_FIELDS = (
    (1, "First Name"),
    (2, "Last Name"),
    (3, "Card Type"),
    (4, "Employee ID"),
    # Contact details, which reach us nowhere else in time. The detail page
    # carries them too, but it is read after list_people has already built
    # the Person — so on the cycle a cardholder is first seen, which is the
    # cycle they are provisioned on, both were empty and the pass went out
    # to a synthesized address with no phone number.
    (11, "Phone"),
    (13, "E-Mail"),
    (14, "Current Status"),
    (16, "Encoded Card No."),
    (17, "Activation Date"),
    (18, "Expiration Date"),
    (19, "Active"),
    (20, "Card Format"),
    (21, "Facility Code"),
    # The export screen's fields, plus access levels 6-10: a card we write
    # copies every level of the card that asked for it, and a short copy
    # would silently drop some.
    *(
        field
        for n in range(10)
        for field in (
            (200 + n, f"Access Level {n + 1}"),
            (456 + n, f"Access Level {n + 1} Activation Date"),
            (712 + n, f"Access Level {n + 1} Expiration Date"),
        )
    ),
)

# Smallest gap between two requests to the install, across every client in
# this process. Millennium is an ASP.NET UI sized for one operator clicking
# around, and an unpaced sweep put ~5.4 requests a second through it for
# minutes at a time — which is where the read timeouts came from. 100ms
# costs about 40 seconds on a 400-page sweep.
#
# Process-wide rather than per-client on purpose: the sync engine is not the
# only caller. A /settings or /connect page build its own adapter on a
# request thread, and those were timing out *during* a sweep, so pacing that
# only covered the engine would miss exactly the collision that showed up.
MIN_REQUEST_INTERVAL_S = 0.1

# Nothing here is concurrent by design — the engine is one thread — but a web
# request can overlap a cycle, so the ceiling is stated rather than assumed.
MAX_CONNECTIONS = 4
HTTP_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36"
)

AUTH_COOKIE = "Ultra"
COMPANY_COOKIE = "UltraCoreCompanyName"
TIMEOFFSET_COOKIE = "timeoffset"
# The anti-forgery cookie, which only the export endpoints check. ASP.NET
# Core suffixes its name per application, so unlike the three above there
# is no constant for it: the name is captured at sign-in and travels with
# the session. This prefix is only for recognising it in a cookie jar.
ANTIFORGERY_COOKIE_PREFIX = ".AspNetCore.Antiforgery."

# Millennium gives every cardholder exactly this many card slots; the detail
# page declares it as `cardsPerCardholder = 3`.
CARD_SLOTS = (1, 2, 3)

# A rejected save can complain about every field at once. Enough to act on,
# not so many that one cardholder floods the log.
MAX_VALIDATION_ERRORS = 10

def _is_cardholder_form(html: str) -> bool:
    """Is this the cardholder screen coming back, or something else?

    Parsing is the test rather than a phrase: the parser already refuses a
    page with no form, and a check for English would not survive this
    install being run in Spanish.
    """
    try:
        CardholderForm.parse(html)
    except Exception:  # noqa: BLE001 — anything unparseable is "not the form"
        return False
    return True


_EXPORT_REQUEST = {
    "format": 1,
    # As the export screen spells it (its checkbox is name="IncludeImages").
    "IncludeImages": False,
    "tenants": [0],
    "cards": list(CARD_SLOTS),
    "fields": [{"ID": fid, "Name": name} for fid, name in _EXPORT_FIELDS],
}

# The roster endpoint is keyed by the ASCII code of the surname's initial.
# Only A-Z is swept: names starting with a digit, punctuation or an accented
# character have no bucket of their own on this install.
LETTER_CODES = tuple(range(ord("A"), ord("Z") + 1))


class MillenniumError(RuntimeError):
    """Any non-auth failure talking to Millennium."""


class MillenniumAuthError(MillenniumError, PacsAuthExpired):
    """The captured session is gone — a human must re-run AG Connect."""


def _search_results(html: str) -> list[dict] | None:
    """The rows of a cardholder search, or None when the page carries none.

    Before Millennium 9.8 they sat in `var data = [...]`; since, in the
    page's `pageConst` as `data: [...]` (seen live, Dec 2026).
    """
    found = re.search(r"var data = (\[.*?\]);\s*</script>", html, re.S)
    if not found:
        const = html.find("pageConst")
        if const == -1:
            return None
        found = re.search(r"\bdata\s*:\s*(\[.*?\])\s*,?\s*\n", html[const:], re.S)
    if not found:
        return None
    try:
        rows = json.loads(found.group(1))
    except ValueError:
        return None
    return rows if isinstance(rows, list) else None


# What the cardholder screen sends for a card slot the operator emptied.
_EMPTIED_CARD_TEXT = (
    "PrintedCardNumber", "ActivationDate", "EncodedCardNumber", "ExpirationDate",
    "FacilityCode", "PinCode", "IssueCode",
)


def _empty_slot(form, slot: int) -> None:
    """Empty a card slot as the 9.8 cardholder screen does when a card is deleted.

    Its number, facility code, dates and levels go, its Active box is
    unticked, and its format falls back to the one an empty slot shows. Its
    CardID stays: that is how the save says which card was removed.
    """
    prefix = f"Card_{slot}_"
    for field in _EMPTIED_CARD_TEXT:
        if form.find(prefix + field) is not None:
            form.set_value(prefix + field, "")
    if form.find(prefix + "AccessLevels") is not None:
        form.set_value(prefix + "AccessLevels", "{}")
    if form.find(prefix + "Active") is not None:
        form.set_checked(prefix + "Active", False)
    empty_format = next(
        (
            form.value(f"Card_{n}_CardFormat") for n in CARD_SLOTS
            if n != slot and not form.value(f"Card_{n}_EncodedCardNumber").strip()
            and form.find(f"Card_{n}_CardFormat") is not None
        ),
        None,
    )
    if empty_format is not None:
        try:
            form.set_value(prefix + "CardFormat", empty_format)
        except KeyError:
            pass  # not an option here; the format of an empty slot does not matter


def _is_mapping_page(html: str) -> bool:
    """The import's field-mapping screen, which follows an accepted upload."""
    if 'id="selected_fields"' in html:
        return True
    # An expired session renders the same screen with no fields to map to.
    return ('id="system-block"' in html and 'id="assigned-block"' in html
            and "data-id=" in html.split('id="system-block"', 1)[1])


def _session_expired(html: str) -> bool:
    """Millennium 9.8 renders a screen, not a redirect, for a timed-out session."""
    return re.search(r"isSessionExpired\s*=\s*true", html) is not None


def normalize_base_url(url: str) -> str:
    """Reduce whatever the operator pasted to the site's origin.

    The setup field asks for the Millennium URL, and operators reasonably
    paste the address bar from their login page. Every request path here is
    absolute, so anything after the host has to go.
    """
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url:
        url = f"https://{url}"
    parsed = urlparse(url)
    return f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else ""


# Guards the pace clock below. Held only for the length of the wait, which
# is what makes callers queue behind one another rather than all sleeping
# the same 100ms and then firing together.
_PACE_LOCK = threading.Lock()
_last_request_at = 0.0


class MillenniumUltraClient:
    def __init__(
        self,
        base_url: str,
        auth_cookie: str,
        company_name: str = "",
        time_offset: str = "",
        request_token: str = "",
        request_token_cookie: str = "",
    ):
        self.base_url = normalize_base_url(base_url)
        if not self.base_url:
            raise MillenniumError("Millennium base URL is not configured")
        cookies = {AUTH_COOKIE: auth_cookie}
        if request_token and request_token_cookie:
            # Both halves or neither: the name is per-application, so a
            # value sent under a guessed name is no better than nothing.
            # The export endpoints are the only ones that check it. Missing,
            # they answer 502 rather than 403, which reads as the server
            # being unwell rather than as a rejected request.
            cookies[request_token_cookie] = request_token
        if company_name:
            cookies[COMPANY_COOKIE] = company_name
        if time_offset:
            # The server renders and parses the MM/DD/YYYY form dates against
            # this offset, so pinning it keeps activation/expiration times
            # from drifting by the operator's UTC offset.
            cookies[TIMEOFFSET_COOKIE] = time_offset
        self._http = httpx.Client(
            cookies=cookies,
            headers={"User-Agent": HTTP_USER_AGENT},
            timeout=HTTP_TIMEOUT,
            follow_redirects=False,
            limits=httpx.Limits(
                max_connections=MAX_CONNECTIONS,
                max_keepalive_connections=MAX_CONNECTIONS,
            ),
        )

    def close(self) -> None:
        self._http.close()

    @staticmethod
    def _pace() -> None:
        """Block until MIN_REQUEST_INTERVAL_S has passed since the last call."""
        global _last_request_at
        with _PACE_LOCK:
            wait = _last_request_at + MIN_REQUEST_INTERVAL_S - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            _last_request_at = time.monotonic()

    # -- plumbing --------------------------------------------------------

    def _url(self, path: str) -> str:
        return f"{self.base_url}{path}"

    @staticmethod
    def _check_auth(response: httpx.Response) -> None:
        location = response.headers.get("location", "")
        if response.is_redirect and "/Account/Log" in location:
            raise MillenniumAuthError(
                "Millennium session expired — reconnect via AG Connect"
            )

    def _get(
        self,
        path: str,
        params: dict[str, Any] | None = None,
        ajax: bool = False,
        server_error_means_expired: bool = False,
    ) -> httpx.Response:
        headers = {"Accept": "text/html"}
        if ajax:
            headers = {
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "X-Requested-With": "XMLHttpRequest",
            }
        self._pace()
        response = self._http.get(self._url(path), params=params, headers=headers)
        self._check_auth(response)
        if response.status_code >= 500 and server_error_means_expired:
            # A dead session makes the cardholder screens throw rather than
            # redirect. A genuine server fault looks the same from here, so
            # this can cry wolf — but the cost is a reconnect prompt, against
            # a sync that otherwise stops without saying anything.
            raise MillenniumAuthError(
                f"Millennium returned HTTP {response.status_code} for a cardholder "
                "screen — the session has probably expired"
            )
        if response.status_code >= 400:
            raise MillenniumError(f"GET {path} -> HTTP {response.status_code}")
        return response

    # -- reads -----------------------------------------------------------

    def test_connection(self) -> tuple[bool, str]:
        """Prove the session can actually read, not merely that it exists."""
        try:
            cardholder_id = self.first_cardholder_id()
        except MillenniumAuthError as e:
            return False, str(e)
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"
        return True, f"Connected — cardholders are readable (e.g. {cardholder_id})"

    def _list_letter(self, letter_code: int) -> list[dict[str, Any]]:
        response = self._get(
            "/Cardholders/CardholdersHelper/GetList/0",
            params={"firstLetter": str(letter_code), "_": str(int(time.time() * 1000))},
            ajax=True,
        )
        body = response.text.strip()
        if not body:
            # An authenticated miss returns "[]"; a dead cookie returns an
            # empty body with a 200, which would otherwise read as "no
            # cardholders" and trip phase 3's deletion logic.
            raise MillenniumAuthError(
                "Millennium returned an empty roster — the session has expired"
            )
        try:
            rows = json.loads(body)
        except json.JSONDecodeError as e:
            raise MillenniumError(f"Roster for letter {letter_code} was not JSON") from e
        return rows if isinstance(rows, list) else []

    def first_cardholder_id(self) -> str:
        """Any cardholder's id, for reads that just need a detail page.

        Card formats are only readable off a card slot's <select>, and that
        lookup should not pay for a full A-Z roster sweep, so stop at the
        first letter that returns anybody. Finding nobody at all means the
        same thing here as it does for a full sweep.
        """
        for code in LETTER_CODES:
            rows = self._list_letter(code)
            if rows:
                return str(rows[0].get("ID"))
        raise MillenniumAuthError(
            "Millennium returned no cardholders under any letter — the "
            "session has probably expired"
        )

    def list_cardholders(self) -> list[dict[str, Any]]:
        """Every cardholder, swept A–Z and de-duplicated by ID.

        An entirely empty sweep is treated as an expired session rather than
        as a PACS with no cardholders. Every letter answering "[]" is what a
        dead cookie looks like here, and the alternative reading stops the
        sync silently — phase 3 declines to delete anything, so nothing moves
        and nothing is reported.
        """
        seen: dict[int, dict[str, Any]] = {}
        for code in LETTER_CODES:
            for row in self._list_letter(code):
                cid = row.get("ID")
                if cid is not None:
                    seen[cid] = row
        if not seen:
            raise MillenniumAuthError(
                "Millennium returned no cardholders under any letter — the "
                "session has probably expired"
            )
        logger.info("Millennium: %d cardholder(s) across A-Z", len(seen))
        return list(seen.values())

    def get_cardholder_form(self, cardholder_id: str | int) -> CardholderForm:
        """Fetch a cardholder's detail screen as a replayable form.

        This doubles as the read-modify-write baseline: the parsed form is
        both the current state and the body of the next save.
        """
        response = self._get(
            f"/Cardholders/Cardholders/Index/{cardholder_id}",
            params={"pw": "200"},
            server_error_means_expired=True,
        )
        return CardholderForm.parse(response.text)

    def card_formats(self, cardholder_id: str | int) -> list[tuple[str, str]]:
        """(id, label) for every card format this install defines.

        There is no admin endpoint that lists formats; the only place they
        appear is the <select> on a card slot, so we read them off any
        cardholder's detail page.
        """
        form = self.get_cardholder_form(cardholder_id)
        for slot in CARD_SLOTS:
            options = form.options(f"Card_{slot}_CardFormat")
            if options:
                return [(o.value, o.label.strip()) for o in options if o.value]
        return []

    def card_number_is_free(
        self, slot: int, card_number: str, facility_code: str, card_format: str
    ) -> bool:
        """Ask Millennium whether a facility-code/card-number pair is unused.

        Returns True only on an explicit "true" — a malformed answer is
        treated as "taken" so we never write a colliding card.
        """
        response = self._get(
            "/Cardholders/Cardholders/ValidateEncodedCardNumber",
            params={
                f"Card_{slot}_EncodedCardNumber": card_number,
                f"Card_{slot}_CardID": "",
                f"Card_{slot}_FacilityCode": facility_code,
                f"Card_{slot}_CardFormat": card_format,
                "_": str(int(time.time() * 1000)),
            },
            ajax=True,
        )
        return response.text.strip().lower() == "true"

    # -- bulk read -------------------------------------------------------

    def export_cardholders(self) -> str:
        """Every cardholder's slots in three requests, as CSV.

        A queued job, not an endpoint: start it, poll until the status says
        it finished, then fetch the file that status names. See export.py
        for what the CSV holds and what it leaves out.

        Raises MillenniumError if the job fails or does not finish in time.
        """
        # The screen's anti-forgery token goes in a header: with the cookie
        # alone, a live install answered 400 and no export ever ran.
        token = self._page_token("/DatabaseFunctions/ExportCardholders")
        started = self._post_json(
            "/DatabaseFunctions/ExportCardholders/ExportCardholdersNow",
            _EXPORT_REQUEST,
            referer="/DatabaseFunctions/ExportCardholders",
            token=token,
        )
        if started is not True:
            raise MillenniumError(f"Millennium refused to start the export: {started!r}")
        # Context still names the archive, and an empty one means the job
        # finished without producing anything — worth refusing rather than
        # downloading whatever was left over from a previous run.
        if not self._wait(export_mod.OPERATION).get("Context"):
            raise MillenniumError("Export finished without naming its file")
        return export_mod.unpack(self._fetch_export_file())

    def import_cardholders(self, imported: import_file.ImportFile) -> import_file.ImportLog:
        """Run one import, and return Millennium's log of it.

        The same steps as the import screen: upload the file with the page's
        anti-forgery token, say which column fills which field, wait for the
        job, then read its log. A skipped row is a warning in the log, not a
        failure here; an error in the log is.
        """
        adds_cards = any(f["ID"] == import_file.FIELD_IDS["Card Format"] for f in imported.fields)
        rule = IMPORT_RULE_UPDATE_AND_ADD if adds_cards else IMPORT_RULE_UPDATE_ONLY
        lines = imported.csv.splitlines()
        logger.info(
            "Millennium import: sending %d cardholder(s) (%s), rule %d, with columns %s",
            len(lines) - 1,
            ", ".join(line.split(",", 1)[0] for line in lines[1:]),
            rule,
            lines[0] if lines else "",
        )
        token = self._page_token("/DatabaseFunctions/ImportCardholders")
        self._pace()
        response = self._http.post(
            self._url("/DatabaseFunctions/ImportCardholders/SelectFields"),
            files={"ImportFile": (IMPORT_FILENAME, imported.csv.encode(), "text/csv")},
            data={
                "FileName": IMPORT_FILENAME,
                "FileFormat": "1",
                "FieldHeaders": "true",
                "__RequestVerificationToken": token,
            },
            headers={"Referer": self._url("/DatabaseFunctions/ImportCardholders/Index")},
        )
        self._check_auth(response)
        if _session_expired(response.text):
            raise MillenniumAuthError("Millennium session expired — reconnect via AG Connect")
        # The field-mapping page, recognised by its lists' ids rather than by
        # English text: `selected_fields` before Millennium 9.8, the
        # system/assigned blocks since (seen live, Dec 2026). Matching only
        # the old id refused every import on 9.8 with the file accepted.
        if response.status_code != 200 or not _is_mapping_page(response.text):
            raise MillenniumError(
                f"Millennium did not accept the import file (HTTP {response.status_code})"
            )

        started = self._post_json(
            "/DatabaseFunctions/ImportCardholders/ImportCardholdersNow",
            {
                "format": 1,
                "rule": rule,
                "HeaderIncluded": True,
                "ImportNewDropDownEntries": False,
                "Filename": IMPORT_FILENAME,
                "ImportedFields": imported.fields,
                "DontReplaceAccessLevel": False,
            },
            referer="/DatabaseFunctions/ImportCardholders/SelectFields",
            token=token,
        )
        if started is not True:
            raise MillenniumError(f"Millennium refused to start the import: {started!r}")
        context = self._wait(IMPORT_OPERATION).get("Context")
        if not context:
            raise MillenniumError("Import finished without naming its log")

        text = self._get(f"/DatabaseFunctions/ImportCardholders/GetImportLogFile/{context}").text
        # Millennium's own account of the import, word for word: it is the
        # only record of what it did with each row.
        for line in text.splitlines():
            if line.strip():
                logger.info("Millennium import log: %s", line.strip())
        log = import_file.parse_log(text)
        if log.counts.get("cardholders added", 0):
            logger.error(
                "Millennium import added %d cardholder(s). It should only ever update "
                "existing ones — check the import log above and the cardholders it names",
                log.counts["cardholders added"],
            )
        if log.errors:
            raise MillenniumError(f"Millennium's import failed: {'; '.join(log.errors)}")
        return log

    def find_cardholder_id(self, employee_id: str) -> str:
        """The record id of the one cardholder with this Employee ID.

        The export carries no record id, and the cardholder page and card
        deletion are both addressed by one. The search screen answers with
        its results as JSON in the page; the match is checked exactly, since
        a search need not be.
        """
        token = self._page_token("/Cardholders/Cardholders/Search")
        form = {name: "" for name in _SEARCH_BLANK} | _SEARCH_DEFAULTS
        form |= {"EmployeeID": employee_id, "__RequestVerificationToken": token}
        self._pace()
        response = self._http.post(
            self._url("/Cardholders/Cardholders/SearchResult"),
            files={name: (None, value) for name, value in form.items()},
            headers={"Referer": self._url("/Cardholders/Cardholders/Search")},
        )
        self._check_auth(response)
        found = _search_results(response.text)
        if response.status_code != 200 or found is None:
            raise MillenniumError(
                f"Millennium's search for Employee ID {employee_id} did not return "
                f"results (HTTP {response.status_code})"
            )
        ids = [
            str(row["ID"]) for row in found
            if str(row.get("EmployeeID", "")).strip() == employee_id
        ]
        if len(ids) != 1:
            raise MillenniumError(
                f"Employee ID {employee_id} matches {len(ids)} cardholders in Millennium"
            )
        return ids[0]

    def _page_token(self, path: str) -> str:
        """The anti-forgery token a page's form posts back.

        A dead session on Millennium 9.8 renders the screen anyway, flagged
        isSessionExpired = true, and the request that follows answers a bare
        `false`. Seen live (Dec 2026): ten such exports in a row read as
        "refused to start" and paused the engine, where an expired session
        should ask for a reconnect and resume once one arrives.
        """
        page = self._get(path).text
        if _session_expired(page):
            raise MillenniumAuthError("Millennium session expired — reconnect via AG Connect")
        token = re.search(r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', page)
        if not token:
            raise MillenniumError(f"{path} carries no anti-forgery token")
        return token.group(1)

    def _wait(self, operation: str) -> dict:
        """Poll a queued job until it finishes; its final status."""
        deadline = time.time() + EXPORT_TIMEOUT_S
        while time.time() < deadline:
            status = self._operation_status(operation)
            if not isinstance(status, dict):
                raise MillenniumError(f"Unreadable {operation} status: {status!r}")
            if status.get("Failed") or (status.get("Error") or ""):
                raise MillenniumError(
                    f"Millennium's {operation} failed: {status.get('Error') or 'no detail'}"
                )
            if status.get("Completed") and status.get("Success"):
                return status
            time.sleep(EXPORT_POLL_INTERVAL_S)
        raise MillenniumError(
            f"Millennium's {operation} did not finish within {EXPORT_TIMEOUT_S:.0f}s"
        )

    def _operation_status(self, operation: str) -> Any:
        """How far along a queued job is.

        A GET under /api on the ASP.NET Core build, where it used to be a
        POST to /Home/GetLongOperationStatus. The trailing `_` is the UI's
        own cache-buster, kept because the response is the one thing here
        that must never be served from a cache: a stale "Completed" would
        send us to download the previous run's file.
        """
        response = self._get(
            "/api/LongOperationStatus",
            params={
                "operationtype": operation,
                "_": str(int(time.time() * 1000)),
            },
            ajax=True,
        )
        try:
            return response.json()
        except ValueError as e:
            raise MillenniumError(f"Unreadable {operation} status: {e}") from e

    def _fetch_export_file(self) -> bytes:
        """The zip the finished job left behind.

        Addressed by what kind of export it was, not by the filename the
        status gave: the Core build serves the caller's most recent export
        from /WebServices/FileDownload, and has no route that takes a name.
        """
        response = self._get(
            "/WebServices/FileDownload/",
            params={"FileType": export_mod.OPERATION},
        )
        return response.content

    def _post_json(self, path: str, payload: dict[str, Any], referer: str, token: str) -> Any:
        """POST JSON the way the UI's own XHRs do, and read JSON back.

        `token` is a page's __RequestVerificationToken, sent as the
        RequestVerificationToken header as the UI's scripts do. ASP.NET Core
        checks it against the anti-forgery cookie and answers 400 without it.
        """
        self._pace()
        response = self._http.post(
            self._url(path),
            json=payload,
            headers={
                "Accept": "application/json, text/javascript, */*; q=0.01",
                "Content-Type": "application/json",
                "X-Requested-With": "XMLHttpRequest",
                "Origin": self.base_url,
                "Referer": self._url(referer),
                "RequestVerificationToken": token,
            },
        )
        self._check_auth(response)
        if response.status_code >= 400:
            # What Millennium said is what says why: an anti-forgery failure,
            # or which part of the request it refused.
            said = " ".join(re.sub(r"<[^>]+>", " ", response.text or "").split())[:300]
            logger.error("Millennium: POST %s -> HTTP %s: %s", path, response.status_code,
                         said or "(empty body)")
            raise MillenniumError(f"POST {path} -> HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError as e:
            raise MillenniumError(f"POST {path} did not answer JSON") from e

    # -- writes ----------------------------------------------------------

    def save_cardholder(self, cardholder_id: str | int, form: CardholderForm) -> bool:
        """Re-post a full cardholder form. True when Millennium accepted it.

        A successful save answers 302 back to the cardholder screen. A 200
        means the server re-rendered the page with validation errors, which
        is a rejection — the record is unchanged.
        """
        content_type, body = form.to_multipart()
        referer = self._url(f"/Cardholders/Cardholders/Index/{cardholder_id}?pw=200")
        self._pace()
        response = self._http.post(
            self._url(f"/Cardholders/Cardholders/Index/{cardholder_id}"),
            content=body,
            headers={
                "Content-Type": content_type,
                "Accept": "text/html",
                "Origin": self.base_url,
                "Referer": referer,
            },
        )
        self._check_auth(response)
        if response.is_redirect:
            return True
        if response.status_code == 200:
            # A rejection re-renders the form. Anything else behind a 200 —
            # the server's own error page, a session that has gone — is not
            # a complaint about the fields, and reading it as one reports a
            # bad field that does not exist and retries forever.
            if not _is_cardholder_form(response.text):
                raise MillenniumError(
                    f"Millennium answered the save for cardholder {cardholder_id} "
                    "with something other than the cardholder form — the record "
                    "is unchanged"
                )
            # The rejection and its reasons arrive together — the page is
            # re-rendered with the complaints written into it — so there is
            # no second request to make and no excuse for logging only that
            # something was refused.
            reasons = validation_errors(response.text)
            if reasons:
                logger.error(
                    "Millennium rejected the save for cardholder %s: %s",
                    cardholder_id, "; ".join(reasons[:MAX_VALIDATION_ERRORS]),
                )
                if len(reasons) > MAX_VALIDATION_ERRORS:
                    logger.error(
                        "Millennium: and %d more complaint(s) about cardholder %s",
                        len(reasons) - MAX_VALIDATION_ERRORS, cardholder_id,
                    )
            else:
                logger.error(
                    "Millennium rejected the save for cardholder %s and the page "
                    "carries no validation message — the refusal was something "
                    "other than a bad field",
                    cardholder_id,
                )
            return False
        raise MillenniumError(
            f"Save for cardholder {cardholder_id} -> HTTP {response.status_code}"
        )

    def delete_card_by_number(
        self, employee_id: str, facility_code: str, card_number: str
    ) -> bool:
        """Delete the card with this facility code and number from a cardholder.

        The export names neither the record nor the card's id, so both are
        read here: the record from a search, the card from that record's
        page. A card that is not on the cardholder is refused, not guessed.

        Deleted as Millennium 9.8's own screen deletes one, which has no
        delete request of its own: the slot is emptied and the cardholder
        saved, the card's CardID kept so the server knows which card went
        (captured live, Dec 2026). The record is read again afterwards and
        True returned only if the card is gone from it.
        """
        record_id = self.find_cardholder_id(employee_id)
        form = self.get_cardholder_form(record_id)
        slot = next(
            (
                n for n in CARD_SLOTS
                if form.value(f"Card_{n}_EncodedCardNumber").strip() == str(card_number)
                and form.value(f"Card_{n}_FacilityCode").strip() == str(facility_code)
            ),
            None,
        )
        if slot is None or not form.value(f"Card_{slot}_CardID").strip():
            raise MillenniumError(
                f"Employee ID {employee_id} holds no card {facility_code}/{card_number}"
            )
        _empty_slot(form, slot)
        if not self.save_cardholder(record_id, form):
            return False
        after = self.get_cardholder_form(record_id)
        return not any(
            after.value(f"Card_{n}_EncodedCardNumber").strip() == str(card_number)
            and after.value(f"Card_{n}_FacilityCode").strip() == str(facility_code)
            for n in CARD_SLOTS
        )
