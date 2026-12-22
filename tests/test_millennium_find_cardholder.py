"""Finding a cardholder's record id from their Employee ID.

The search screen posts a form and answers with a page whose results sit in
a script as JSON: `var data = [{"ID": 12478, ..., "EmployeeID": "22344"}];`
before Millennium 9.8, `pageConst = {..., data : [...]}` since.
"""

from __future__ import annotations

import json
import re

import httpx
import pytest

from agsync.lib.pacs.millennium_ultra.client import MillenniumError, MillenniumUltraClient

TOKEN = "search-token-456"
SEARCH_PAGE = f'<form><input name="__RequestVerificationToken" type="hidden" value="{TOKEN}"/></form>'


def _results(*rows):
    return (
        "<html><script>var colums = [];\n var ViewMode = 2;\n"
        f"            var data = {json.dumps(list(rows))};\n        </script></html>"
    )


@pytest.fixture
def searcher(monkeypatch):
    def _build(results_page):
        seen: list[httpx.Request] = []

        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            if request.url.path == "/Cardholders/Cardholders/Search":
                return httpx.Response(200, text=SEARCH_PAGE)
            if request.url.path == "/Cardholders/Cardholders/SearchResult":
                return httpx.Response(200, text=results_page)
            return httpx.Response(404)

        client = MillenniumUltraClient(
            base_url="https://hosted105.mgiaccess.test", auth_cookie="session"
        )
        client._http = httpx.Client(transport=httpx.MockTransport(handler))
        monkeypatch.setattr(client, "_pace", lambda: None)
        return client, seen

    return _build


def test_the_record_id_comes_from_the_results(searcher):
    client, seen = searcher(_results({"ID": 12478, "EmployeeID": "22344"}))
    assert client.find_cardholder_id("22344") == "12478"
    body = seen[1].content.decode()
    assert 'name="EmployeeID"\r\n\r\n22344\r\n' in body
    assert f'name="__RequestVerificationToken"\r\n\r\n{TOKEN}\r\n' in body
    assert seen[1].headers["content-type"].startswith("multipart/form-data")


def test_only_an_exact_match_counts(searcher):
    """A search need not match exactly; the record we act on must."""
    client, _ = searcher(_results(
        {"ID": 1, "EmployeeID": "223440"}, {"ID": 2, "EmployeeID": "22344"},
    ))
    assert client.find_cardholder_id("22344") == "2"


@pytest.mark.parametrize("rows, count", [
    ((), 0),
    (({"ID": 1, "EmployeeID": "22344"}, {"ID": 2, "EmployeeID": "22344"}), 2),
])
def test_anything_but_one_match_is_refused(searcher, rows, count):
    client, _ = searcher(_results(*rows))
    with pytest.raises(MillenniumError, match=f"matches {count} cardholders"):
        client.find_cardholder_id("22344")


def test_a_page_without_results_is_refused(searcher):
    client, _ = searcher("<html>Session expired</html>")
    with pytest.raises(MillenniumError, match="did not return results"):
        client.find_cardholder_id("22344")


# --- the 9.8 results page ---------------------------------------------------


def _results_9_8(*rows):
    """Millennium 9.8 (hosted105, Dec 2026): the rows sit in pageConst."""
    return (
        "<html><script>const isSessionExpired = false;</script><script>\n"
        "            const pageConst = {\n"
        '                columns : [{"data":"ID","title":"ID","visible":false}],\n'
        f"                data : {json.dumps(list(rows))},\n"
        "            };\n        </script></html>"
    )


def test_the_9_8_results_are_read_from_page_const(searcher):
    """Seen live: 9.8 dropped `var data`, and every card delete failed with
    "did not return results" though the search had worked."""
    client, _ = searcher(_results_9_8(
        {"ID": 11917, "EmployeeID": "45000258", "Cards": []},
        {"ID": 10336, "EmployeeID": "30373423694", "Cards": []},
    ))
    assert client.find_cardholder_id("45000258") == "11917"


def test_an_empty_9_8_result_is_no_match_not_an_unreadable_page(searcher):
    client, _ = searcher(_results_9_8())
    with pytest.raises(MillenniumError, match="matches 0 cardholders"):
        client.find_cardholder_id("45000053")


# --- deleting a card by its number ---------------------------------------
# Millennium 9.8's cardholder screen has no delete request: removing a card
# empties its slot, and the cardholder's save carries the slot's CardID with
# everything else blank (captured live, Dec 2026).


def _fields(request: httpx.Request) -> dict[str, str]:
    body = request.content.decode()
    return dict(re.findall(r'name="([^"]+)"\r\n\r\n(.*?)\r\n', body))


@pytest.fixture
def deleter(monkeypatch, millennium_page):
    """Search finds record 11587, whose page is the captured one: card 1/1
    in slot 1 (CardID 7919), card 2/2 in slot 2 (CardID 7922). A save that
    empties slot 2 removes card 2/2 from the page served afterwards."""
    seen: list[httpx.Request] = []
    state = {"page": millennium_page, "honour": True}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        path = request.url.path
        if path == "/Cardholders/Cardholders/Search":
            return httpx.Response(200, text=SEARCH_PAGE)
        if path == "/Cardholders/Cardholders/SearchResult":
            return httpx.Response(200, text=_results_9_8({"ID": 11587, "EmployeeID": "22344"}))
        if path == "/Cardholders/Cardholders/Index/11587" and request.method == "GET":
            return httpx.Response(200, text=state["page"])
        if path == "/Cardholders/Cardholders/Index/11587" and request.method == "POST":
            sent = _fields(request)
            if state["honour"] and sent.get("Card_2_EncodedCardNumber") == "" and sent.get("Card_2_CardID") == "7922":
                state["page"] = state["page"].replace(
                    'id="Card_2_EncodedCardNumber" type="text" value="2"',
                    'id="Card_2_EncodedCardNumber" type="text" value=""',
                ).replace(
                    'id="Card_2_FacilityCode" type="text" value="2"',
                    'id="Card_2_FacilityCode" type="text" value=""',
                )
            return httpx.Response(302, headers={"Location": "/Cardholders/Cardholders/Index/11587"})
        return httpx.Response(404)

    client = MillenniumUltraClient(
        base_url="https://hosted105.mgiaccess.test", auth_cookie="session"
    )
    client._http = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(client, "_pace", lambda: None)
    return client, seen, state


def test_the_card_is_deleted_by_saving_its_slot_empty_with_its_card_id(deleter):
    client, seen, _ = deleter
    assert client.delete_card_by_number("22344", "2", "2") is True
    [save] = [r for r in seen if r.method == "POST" and r.url.path.endswith("/Index/11587")]
    sent = _fields(save)
    assert sent["Card_2_CardID"] == "7922", "the CardID says which card went"
    assert (sent["Card_2_EncodedCardNumber"], sent["Card_2_FacilityCode"]) == ("", "")
    assert sent["Card_2_ActivationDate"] == sent["Card_2_ExpirationDate"] == ""
    assert "Card_2_Active" not in sent, "unticked"
    assert (sent["Card_1_EncodedCardNumber"], sent["Card_1_CardID"]) == ("1", "7919"), "the other card is untouched"
    assert sent["__RequestVerificationToken"], "the page's own token"
    assert not [r for r in seen if r.url.path.endswith("/DeleteCard")], "9.8 has no such request"


def test_a_save_that_leaves_the_card_in_place_is_not_a_delete(deleter):
    client, _, state = deleter
    state["honour"] = False
    assert client.delete_card_by_number("22344", "2", "2") is False


def test_a_card_not_on_the_cardholder_is_refused(deleter):
    client, seen, _ = deleter
    with pytest.raises(MillenniumError, match="holds no card 2/999"):
        client.delete_card_by_number("22344", "2", "999")
    assert not [r for r in seen if r.method == "POST" and r.url.path.endswith("/Index/11587")]
