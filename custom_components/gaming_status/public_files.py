"""Files in Home Assistant's www folder that the public page serves itself:
the cards script, and the fonts the page's theme uses.

A theme only names its fonts. What loads them on a dashboard is something
else: a CSS resource, a script in frontend: extra_module_url, or an @import in
the theme's own card-mod styles. The page runs none of those, so this finds
the same fonts there. Only fonts the theme names are used, and only their
@font-face rules are copied, never the rest of a stylesheet.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, unquote, urljoin, urlsplit

from homeassistant.core import HomeAssistant

# Where Home Assistant serves each local prefix a dashboard resource can use.
# /local/ is config/www (the Marketplace installs to /local/community/);
# HACS, before Home Assistant 2026.11, served /hacsfiles/ from
# config/www/community.
_LOCAL_ROOTS = (
    ("/local/", ("www",)),
    ("/hacsfiles/", ("www", "community")),
)
FONT_TYPES = {
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
}
# Font services a stylesheet may be loaded from, and where each keeps its
# font files. Anything else off-site is left out.
_FONT_SERVICES = {
    "fonts.googleapis.com": "https://fonts.gstatic.com",
    "fonts.bunny.net": "https://fonts.bunny.net",
}
# Bigger than any stylesheet that only loads fonts, unless they're embedded.
_MAX_TEXT_BYTES = 2 * 1024 * 1024

_FONT_KEY_RE = re.compile(r"font|typeface", re.IGNORECASE)
_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_SERVICE_URL_RE = re.compile(
    r"(?:https?:)?//((?:"
    + "|".join(re.escape(host) for host in _FONT_SERVICES)
    + r")/css2?\?[^\s\"'<>\\)]+)"
)
_FONT_FACE_RE = re.compile(r"@font-face\s*\{([^}]*)\}", re.IGNORECASE)
_SOURCE_RE = re.compile(
    r"(url|local)\(\s*(\"[^\"]*\"|'[^']*'|[^)\"']*)\s*\)"
    r"((?:\s*(?:format|tech)\([^)]*\))*)",
    re.IGNORECASE,
)
_DESCRIPTOR_RE = re.compile(
    r"(?:^|[;\s])(font-(?:family|weight|style|stretch|display)|unicode-range"
    r"|size-adjust|(?:ascent|descent|line-gap)-override)\s*:\s*([^;]+)",
    re.IGNORECASE,
)


@dataclass
class PageFonts:
    """What the page needs to show a theme's fonts."""

    css: str = ""
    # The local font files the CSS uses, by the name the page serves them as.
    files: dict[str, Path] = field(default_factory=dict)
    # Font service stylesheets, and where they and the CSS get font files.
    links: list[str] = field(default_factory=list)
    hosts: set[str] = field(default_factory=set)


def local_file(
    hass: HomeAssistant, url: str, suffixes: Iterable[str]
) -> tuple[Path, str] | None:
    """The file behind a /local/ or /hacsfiles/ URL, and a version that
    changes with it. None for anything else (an off-site URL, another path or
    type) or a file that isn't there. Touches the disk: run it in the
    executor."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return None
    if parts.scheme or parts.netloc:
        return None
    path = unquote(parts.path)
    match = next(
        (
            (prefix, root_parts)
            for prefix, root_parts in _LOCAL_ROOTS
            if path.startswith(prefix)
        ),
        None,
    )
    if match is None:
        return None
    prefix, root_parts = match
    try:
        root = Path(hass.config.path(*root_parts)).resolve()
        file = (root / path[len(prefix) :]).resolve()
        # The URL is the owner's own setting, but it still can't reach
        # outside the folder Home Assistant itself would serve it from.
        if (
            file.suffix.lower() not in suffixes
            or not file.is_relative_to(root)
            or not file.is_file()
        ):
            return None
        stat = file.stat()
    except (OSError, ValueError):
        return None
    return file, f"{stat.st_mtime_ns:x}-{stat.st_size:x}"


def theme_font_families(theme: dict | None) -> set[str]:
    """The font names in a theme's font settings, lower-cased. Themes often
    keep the list in a variable of their own ("font-stack"), so any setting
    named for a font counts."""
    return {
        name
        for section in (theme or {}).values()
        for key, value in section.items()
        if _FONT_KEY_RE.search(key)
        for part in value.split(",")
        if (name := part.strip(" \t\r\n'\"()").lower())
    }


def find_page_fonts(
    hass: HomeAssistant,
    theme: dict | None,
    resources: Iterable[str],
    file_url: Callable[[str, str], str],
) -> PageFonts:
    """The fonts a theme names, wherever the owner's dashboards load them
    from. resources are the CSS and script URLs dashboards load; file_url
    turns a served font's name and version into its URL. Reads files: run it
    in the executor."""
    fonts = PageFonts()
    families = theme_font_families(theme)
    if not families:
        return fonts
    # (text, the URL its relative addresses start from)
    texts = [
        (value, "/local/")
        for section in (theme or {}).values()
        for value in section.values()
    ]
    for url in resources:
        texts.append((url, url))
        if found := local_file(hass, url, (".css", ".js")):
            try:
                if found[0].stat().st_size <= _MAX_TEXT_BYTES:
                    text = found[0].read_text(encoding="utf-8", errors="replace")
                    texts.append((text, urlsplit(url).path))
            except OSError:
                continue

    rules: list[str] = []
    for raw, base in texts:
        text = _COMMENT_RE.sub("", raw)
        for address in _SERVICE_URL_RE.findall(text):
            link = "https://" + address.replace("&amp;", "&")
            named = parse_qs(urlsplit(link).query).get("family", [])
            if link not in fonts.links and any(
                name.split(":")[0].strip().lower() in families
                for value in named
                for name in value.split("|")
            ):
                fonts.links.append(link)
                service = urlsplit(link).netloc
                fonts.hosts.update((f"https://{service}", _FONT_SERVICES[service]))
        for block in _FONT_FACE_RE.findall(text):
            rule = _font_face(hass, block, base, families, fonts, file_url)
            if rule and rule not in rules:
                rules.append(rule)
    fonts.css = "\n".join(rules)
    return fonts


def _font_face(
    hass: HomeAssistant,
    block: str,
    base: str,
    families: set[str],
    fonts: PageFonts,
    file_url: Callable[[str, str], str],
) -> str | None:
    """One @font-face rule, with its local files served by the page. None if
    the theme doesn't name the font or none of its files can be used."""
    descriptors = {
        name.lower(): value.strip()
        for name, value in _DESCRIPTOR_RE.findall(_SOURCE_RE.sub("", block))
    }
    family = descriptors.get("font-family", "").strip("'\" ").lower()
    if family not in families:
        return None
    sources = []
    usable = False
    for kind, quoted, hints in _SOURCE_RE.findall(block):
        value = quoted.strip().strip("'\"")
        if kind.lower() == "local":
            sources.append(f'local("{value}")')
            continue
        if not value.lower().startswith("data:"):
            address = urljoin(base, value)
            host = "https://" + urlsplit(address).netloc
            if address.startswith("https://") and host in _FONT_SERVICES.values():
                fonts.hosts.add(host)
                value = address
            elif found := local_file(hass, address, FONT_TYPES):
                file, version = found
                digest = hashlib.sha256(str(file).encode()).hexdigest()[:16]
                name = f"font-{digest}{file.suffix.lower()}"
                fonts.files[name] = file
                value = file_url(name, version)
            else:
                continue
        usable = True
        sources.append(f'url("{value}"){hints}')
    if not usable:
        return None
    settings = "".join(f"{name}:{value};" for name, value in descriptors.items())
    return f"@font-face{{{settings}src:{','.join(sources)}}}"
