"""The public page shows the fonts its theme names."""

from __future__ import annotations

import re
from types import SimpleNamespace

import pytest

from custom_components.gaming_status import public_page
from custom_components.gaming_status.const import (
    OPT_PUBLIC_PAGE_KEY,
    OPT_PUBLIC_PAGE_REQUIRE_KEY,
    OPT_PUBLIC_PAGE_THEME,
)
from custom_components.gaming_status.public_files import (
    find_page_fonts,
    theme_font_families,
)

GOOGLE = "https://fonts.googleapis.com/css2?family=Open+Sans:wght@400;700&display=swap"
THEME = {"ha-font-family-body": "'Open Sans', Comfy, sans-serif"}
FONT = b"wOF2 not really a font"


def base(**values):
    return {"base": values, "light": {}, "dark": {}}


def write(www, name, content):
    path = www / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content if isinstance(content, bytes) else content.encode())


@pytest.fixture
def find(tmp_path):
    hass = SimpleNamespace(
        config=SimpleNamespace(path=lambda *parts: str(tmp_path.joinpath(*parts)))
    )

    def _find(*resources, theme=None):
        theme = base(**{f"--{k}": v for k, v in THEME.items()}) | (theme or {})
        return find_page_fonts(hass, theme, resources, lambda name, _version: name)

    _find.www = tmp_path / "www"
    return _find


def test_font_names_come_from_any_font_setting():
    theme = base(
        **{
            "--ha-font-family-body": "var(--font-stack)",
            "--font-stack": '"Open Sans", Comfy, sans-serif',
            "--primary-color": "Tomato",
        }
    )
    names = theme_font_families(theme | {"dark": {"--code-font": "Mono"}})
    assert {"open sans", "comfy", "mono"} <= names
    assert "tomato" not in names


def test_a_theme_without_fonts_loads_none(tmp_path):
    fonts = find_page_fonts(None, base(**{"--primary-color": "red"}), [GOOGLE], str)
    assert (fonts.css, fonts.links, fonts.hosts) == ("", [], set())


def test_a_google_fonts_resource(find):
    fonts = find(GOOGLE, "https://fonts.googleapis.com/css2?family=Lobster")
    assert fonts.links == [GOOGLE]
    assert fonts.hosts == {"https://fonts.googleapis.com", "https://fonts.gstatic.com"}


@pytest.mark.parametrize(
    ("name", "text"),
    [
        ("fonts.css", f'@import url("{GOOGLE}");'),
        ("fonts.css", f"@import url({GOOGLE});"),
        ("fonts.js", f"link.href = '{GOOGLE}';"),
        ("fonts.js", f"link.href = '{GOOGLE.removeprefix('https:')}';"),
    ],
)
def test_a_google_font_loaded_by_a_local_file(find, name, text):
    write(find.www, name, text)
    assert find(f"/local/{name}?v=2").links == [GOOGLE]


def test_a_google_font_imported_by_the_theme_itself(find):
    theme = {"dark": {"--card-mod-root": f"@import url('{GOOGLE}');"}}
    assert find(theme=theme).links == [GOOGLE]


def test_only_the_font_rules_the_theme_uses_are_copied(find):
    write(find.www, "fonts/comfy bold.woff2", FONT)
    write(find.www, "other.woff2", FONT)
    write(
        find.www,
        "css/fonts.css",
        """
        /* A note to self. @font-face{font-family:Comfy;src:url(/local/no.woff2)} */
        body { background: url(/local/private.png) }
        @font-face {
          font-family: "Comfy"; font-weight: 700;
          src: local("Comfy Bold"), url("comfy.eot?#iefix") format("eot"),
               url('../fonts/comfy%20bold.woff2?v=1') format("woff2");
        }
        @font-face { font-family: Other; src: url(/local/other.woff2) }
        """,
    )
    fonts = find("/local/css/fonts.css")
    ((name, path),) = fonts.files.items()
    assert path == (find.www / "fonts/comfy bold.woff2").resolve()
    assert fonts.css == (
        '@font-face{font-family:"Comfy";font-weight:700;'
        f'src:local("Comfy Bold"),url("{name}") format("woff2")}}'
    )


@pytest.mark.parametrize(
    "source",
    [
        "/local/../secrets.woff2",
        "/local/%2e%2e/secrets.woff2",
        "/local/notes.txt",
        "/local/missing.woff2",
        "https://example.com/comfy.woff2",
        "/api/anything.woff2",
    ],
)
def test_other_files_are_never_served(find, source):
    write(find.www, "notes.txt", "private")
    write(find.www.parent, "secrets.woff2", "private")
    write(find.www, "f.css", f"@font-face{{font-family:Comfy;src:url({source})}}")
    fonts = find("/local/f.css")
    assert (fonts.css, fonts.files) == ("", {})


def test_a_font_embedded_in_the_stylesheet(find):
    data = "data:font/woff2;base64,d09GMg=="
    write(find.www, "f.css", f"@font-face{{font-family:Comfy;src:url({data})}}")
    assert find("/local/f.css").css == (
        f'@font-face{{font-family:Comfy;src:url("{data}")}}'
    )


@pytest.fixture
def key():
    return ""


@pytest.fixture
def options(options, key):
    return {
        **options,
        OPT_PUBLIC_PAGE_THEME: "Cozy",
        OPT_PUBLIC_PAGE_KEY: key,
        OPT_PUBLIC_PAGE_REQUIRE_KEY: bool(key),
    }


@pytest.mark.parametrize("key", ["", "abc123"])
async def test_the_page_serves_the_theme_font(
    hass, entry, hass_client_no_auth, tmp_path, key
):
    write(tmp_path / "www", "comfy.woff2", FONT)
    write(
        tmp_path / "www",
        "fonts.css",
        "@font-face{font-family:Comfy;src:url(comfy.woff2)}",
    )
    items = [{"type": "css", "url": url} for url in (GOOGLE, "/local/fonts.css")]
    hass.data["lovelace"] = SimpleNamespace(
        resources=SimpleNamespace(async_items=lambda: items)
    )
    hass.data["frontend_themes"] = {"Cozy": THEME}
    public_page.async_register_public_views(hass)
    public_page.async_invalidate_public_cache(hass)
    client = await hass_client_no_auth()
    query = f"?key={key}" if key else ""

    page = await client.get(f"/gaming_status/public{query}")
    policy = page.headers["Content-Security-Policy"]
    assert re.search(r"style-src [^;]*https://fonts\.googleapis\.com", policy)
    assert re.search(r"font-src [^;]*https://fonts\.gstatic\.com", policy)

    data = await (await client.get(f"/api/gaming_status/public.json{query}")).json()
    google, sheet_url = data["font_urls"]
    assert google == GOOGLE
    sheet = await client.get(sheet_url)
    assert sheet.status == 200
    assert sheet.content_type == "text/css"
    font_url = re.search(r'url\("([^"]+)"\)', await sheet.text())[1]
    font = await client.get(font_url)
    assert font.status == 200
    assert font.content_type == "font/woff2"
    assert await font.read() == FONT

    folder = "/gaming_status/public/script"
    assert (await client.get(f"{folder}/font-0.woff2{query}")).status == 404
    if key:
        assert (await client.get(sheet_url.split("?")[0])).status == 404


async def test_the_page_allows_no_font_service_without_need(
    hass, entry, hass_client_no_auth
):
    hass.data["frontend_themes"] = {"Cozy": {"primary-color": "red"}}
    public_page.async_register_public_views(hass)
    public_page.async_invalidate_public_cache(hass)
    client = await hass_client_no_auth()
    page = await client.get("/gaming_status/public")
    assert "googleapis" not in page.headers["Content-Security-Policy"]
    data = await (await client.get("/api/gaming_status/public.json")).json()
    assert data["font_urls"] == []
