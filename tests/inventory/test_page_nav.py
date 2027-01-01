"""The inventory bar and home links: each role sees the pages it can open, and no others."""
import re
from html import unescape

import pytest

from app.routes.inventory.page_nav import AREAS
from tests.inventory.helpers import login

ALL_PAGES = [page for area in AREAS for page in area.pages]


def _bar(html):
    return html.split('<nav class="inv-bar"', 1)[1].split("</nav>", 1)[0]


def _hrefs(html):
    return {unescape(h) for h in re.findall(r'href="([^"#]+)"', html)}


@pytest.mark.parametrize("user", ["test:invadmin", "test:operator"])
def test_every_link_shown_opens(client, inv, user):
    login(client, user)
    home = client.get("/inv/").get_data(as_text=True)
    links = _hrefs(home.split('<nav class="inv-bar"', 1)[1])
    links = {h for h in links if h.startswith("/inv/")}
    assert len(links) > 10
    for href in sorted(links):
        assert client.get(href).status_code == 200, href


def test_an_operator_is_told_who_manages_the_rest(client, inv, app):
    login(client, "test:operator")
    home = client.get("/inv/").get_data(as_text=True)
    with app.test_request_context():
        from flask import url_for
        hidden = [url_for(p.endpoint) for p in ALL_PAGES if p.who == "admin"]
    assert hidden
    for href in hidden:
        assert f'href="{href}"' not in home
        assert client.get(href).status_code in (302, 403)
    assert "An inventory admin manages" in home
    login(client, "test:invadmin")
    assert "An inventory admin manages" not in client.get("/inv/").get_data(as_text=True)


def test_every_page_is_linked_from_home_for_an_admin(client, inv, app):
    login(client, "test:invadmin")
    links = _hrefs(client.get("/inv/").get_data(as_text=True))
    with app.test_request_context():
        from flask import url_for
        assert [p.label for p in ALL_PAGES if url_for(p.endpoint) not in links] == []


@pytest.mark.parametrize("path,area,page", [
    ("/inv/admin/units", "Assets", "Assets"),
    ("/inv/admin/kinds", "Locations", "Kinds"),
    ("/inv/admin/rentals", "Incoming", "Rentals"),
    ("/inv/allocation", "Orders", "Allocation"),
    ("/inv/admin/printers", "Set up", "Printers"),
])
def test_the_bar_marks_where_you_are(client, inv, path, area, page):
    login(client, "test:invadmin")
    html = client.get(path).get_data(as_text=True)
    marked = re.findall(r'aria-current="(\w+)"[^>]*>([^<]+)<', _bar(html))
    assert ("true", area) in marked and ("page", page) in marked


def test_a_supply_admin_sees_only_pages_they_can_open(client, inv, supply_admin):
    login(client, "test:supplyadmin")
    html = client.get("/inv/admin/items").get_data(as_text=True)
    links = {h for h in _hrefs(_bar(html)) if h.startswith("/inv/")}
    assert "/inv/admin/items" in links and "/inv/" not in links
    for href in links:
        assert client.get(href).status_code == 200, href
