#!/usr/bin/env python3
"""Chrome Drop Watcher.

Polls the Chrome Hearts home page, watches the Shop navigation for entries
outside the normal always-on categories, and sends Telegram or Discord alerts.
"""

from __future__ import annotations

import argparse
import contextlib
import dataclasses
import datetime as dt
import html
import json
import logging
import os
import random
import re
import signal
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from html.parser import HTMLParser
from http.cookiejar import CookieJar
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Callable, Iterable

from discord_notifier import DiscordNotifier
from setup_notifications import setup


PROJECT_DIR = Path(__file__).resolve().parent
DEFAULT_ENV_FILE = str(PROJECT_DIR / ".env")
DEFAULT_BASE_URL = "https://www.chromehearts.com/"
DEFAULT_INTERVAL_SECONDS = 60
RETURN_AFTER_ABSENCES = 2
EMPTY_CATEGORY_FOLLOWUPS = 3
DEFAULT_TIMEOUT_SECONDS = 25
DEFAULT_STATE_FILE = str(PROJECT_DIR / "state" / "chrome_drop_watcher_state.json")
DEFAULT_LOG_FILE = str(PROJECT_DIR / "logs" / "chrome-drop-watcher.log")
DEFAULT_KNOWN_SHOP_IDS = {
    "baccarat",
    "scents",
    "underwear",
    "boxers-leggings",
    "intimates",
    "socks",
}


@dataclasses.dataclass(frozen=True)
class ShopEntry:
    key: str
    label: str
    href: str
    element_id: str = ""


@dataclasses.dataclass(frozen=True)
class Product:
    key: str
    name: str
    url: str = ""
    price: str = ""
    category: str = ""
    image_url: str = ""
    sizes: tuple[str, ...] = ()


class ShopNavParser(HTMLParser):
    """Extract the Shop dropdown entries rendered in Chrome Hearts HTML."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[ShopEntry] = []
        self._current: dict[str, str] | None = None
        self._text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() != "a":
            return

        attr = dict(attrs)
        class_name = attr.get("class", "") or ""
        if "b-dropdown-menu_item" not in class_name.split():
            return

        self._current = {
            "href": attr.get("href", "") or "",
            "id": attr.get("id", "") or "",
        }
        self._text = []

    def handle_data(self, data: str) -> None:
        if self._current is not None:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "a" or self._current is None:
            return

        label = normalize_space("".join(self._text))
        href = html.unescape(self._current["href"]).strip()
        element_id = html.unescape(self._current["id"]).strip()
        key = normalize_key(href if href and not is_javascript_href(href) else element_id or label)
        if label and key:
            self.entries.append(ShopEntry(key=key, label=label, href=href, element_id=element_id))

        self._current = None
        self._text = []


class ProductParser(HTMLParser):
    """Extract product metadata and JSON-LD ItemList URLs from category pages."""

    def __init__(self, category_url: str = DEFAULT_BASE_URL) -> None:
        super().__init__(convert_charrefs=True)
        self.category_url = category_url
        self.metadata: dict[str, Product] = {}
        self.item_urls: dict[str, str] = {}
        self.has_category_markup = False
        self.has_empty_item_list = False
        self.has_nonempty_item_list = False
        self._in_json_ld = False
        self._json_ld_chunks: list[str] = []
        self._json_ld_scripts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr = dict(attrs)
        if (
            "search-results" in (attr.get("class") or "").split()
            or attr.get("id") == "product-search-results"
        ):
            self.has_category_markup = True
        if tag.lower() == "script" and (attr.get("type") or "").lower() == "application/ld+json":
            self._in_json_ld = True
            self._json_ld_chunks = []
            return

        if tag.lower() != "span":
            return

        class_name = attr.get("class", "") or ""
        if "product-metadata" not in class_name.split():
            return

        product = product_from_metadata_attrs(attr, include_default_size=False)
        if product:
            self.metadata[product.key] = product

    def handle_data(self, data: str) -> None:
        if self._in_json_ld:
            self._json_ld_chunks.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "script" and self._in_json_ld:
            self._json_ld_scripts.append("".join(self._json_ld_chunks))
            self._json_ld_chunks = []
            self._in_json_ld = False

    def products(self) -> list[Product]:
        self._parse_json_ld_urls()

        products: list[Product] = []
        for key, product in self.metadata.items():
            url = self.item_urls.get(key, product.url)
            products.append(dataclasses.replace(product, url=url))

        for key, url in self.item_urls.items():
            if key in self.metadata:
                continue
            name = name_from_product_url(url)
            products.append(Product(key=key, name=name, url=url))

        return sorted(products, key=lambda item: (item.category, item.name, item.key))

    def _parse_json_ld_urls(self) -> None:
        for script in self._json_ld_scripts:
            raw = script.strip()
            if not raw:
                continue
            try:
                payload = json.loads(raw)
            except json.JSONDecodeError:
                # Script contents are raw text. Unescaping valid JSON first can
                # turn an entity inside a string into an unescaped quote.
                try:
                    payload = json.loads(html.unescape(raw))
                except json.JSONDecodeError:
                    continue
            for item_list in iter_jsonld_lists(payload):
                if item_list.get("itemListElement") == []:
                    self.has_empty_item_list = True
                elif item_list.get("itemListElement"):
                    self.has_nonempty_item_list = True
                for item in iter_jsonld_items(item_list):
                    raw_url = item.get("url") or item.get("@id")
                    if not isinstance(raw_url, str) or raw_url.strip().startswith("#"):
                        continue
                    url = normalize_url(raw_url, self.category_url)
                    if not url:
                        continue
                    key = product_key_from_url(url)
                    if key:
                        self.item_urls[key] = url


class ProductDetailParser(HTMLParser):
    """Extract product details from a Chrome Hearts PDP."""

    def __init__(self, product_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.product_url = product_url
        self.metadata: Product | None = None
        self.image_urls: list[str] = []
        self.sizes: list[str] = []
        self._in_size_button = False
        self._size_label = ""
        self._size_text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_name = tag.lower()
        attr = dict(attrs)
        class_name = attr.get("class", "") or ""
        classes = class_name.split()

        if tag_name == "span" and "product-metadata" in classes:
            product = product_from_metadata_attrs(attr)
            if product:
                self.metadata = product

        if tag_name == "link" and "canonical" in (attr.get("rel") or "").lower().split():
            href = normalize_url(attr.get("href", ""), self.product_url or DEFAULT_BASE_URL)
            if href:
                self.product_url = href

        if tag_name == "source":
            srcset = attr.get("srcset", "") or ""
            if "img_products/" in srcset:
                self._add_image(srcset_first_url(srcset))

        if tag_name == "img":
            image_candidate = attr.get("data-large-img") or attr.get("src") or ""
            itemprop = attr.get("itemprop", "") or ""
            if "image-full-product" in classes or itemprop == "image" or "img_products/" in image_candidate:
                self._add_image(image_candidate)

        if tag_name == "button" and "size-attribute" in classes:
            self._in_size_button = True
            self._size_text = []
            self._size_label = normalize_size_label(attr.get("aria-label", "") or "")
            self._add_size(self._size_label)

    def handle_data(self, data: str) -> None:
        if self._in_size_button:
            self._size_text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() != "button" or not self._in_size_button:
            return
        self._in_size_button = False
        if not self._size_label:
            self._add_size("".join(self._size_text))
        self._size_text = []

    def product(self) -> Product:
        fallback_key = product_key_from_url(self.product_url) if self.product_url else ""
        product = self.metadata or Product(key=fallback_key, name=name_from_product_url(self.product_url))
        return dataclasses.replace(
            product,
            url=self.product_url or product.url,
            image_url=self.image_urls[0] if self.image_urls else product.image_url,
            sizes=tuple(self.sizes) or product.sizes,
        )

    def _add_image(self, raw_url: str) -> None:
        url = normalize_url(raw_url, self.product_url or DEFAULT_BASE_URL)
        if url and url not in self.image_urls:
            self.image_urls.append(url)

    def _add_size(self, raw_label: str) -> None:
        label = normalize_size_label(raw_label)
        if label and label not in self.sizes:
            self.sizes.append(label)


class HttpClient:
    def __init__(self, timeout: int, retries: int = 2) -> None:
        self.timeout = timeout
        self.retries = retries
        self.cookie_jar = CookieJar()
        self.opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(self.cookie_jar))

    def get_text(self, url: str) -> str:
        last_error: Exception | None = None
        for attempt in range(self.retries + 1):
            try:
                request = urllib.request.Request(
                    url,
                    headers={
                        "User-Agent": (
                            "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                            "AppleWebKit/537.36 (KHTML, like Gecko) "
                            "Chrome/126.0 Safari/537.36"
                        ),
                        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                        "Accept-Language": "en-US,en;q=0.9",
                    },
                )
                with self.opener.open(request, timeout=self.timeout) as response:
                    charset = response.headers.get_content_charset() or "utf-8"
                    body = response.read()
                    return body.decode(charset, errors="replace")
            except (urllib.error.URLError, TimeoutError, OSError) as exc:
                last_error = exc
                if attempt >= self.retries:
                    break
                time.sleep(2**attempt)

        raise RuntimeError(f"GET failed for {url}: {last_error}") from last_error


class _RejectRedirects(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_telegram_open = urllib.request.build_opener(_RejectRedirects()).open


class TelegramNotifier:
    class APIError(RuntimeError):
        """A rejected Telegram request with a safe, bounded description."""

        def __init__(self, message: str, error_code: int | None = None, retry_after: int | None = None) -> None:
            super().__init__(message)
            self.error_code = error_code
            self.retry_after = retry_after

    def __init__(self, token: str, chat_id: str, timeout: int, dry_run: bool = False) -> None:
        self.token = token
        self.chat_id = chat_id
        self.timeout = timeout
        self.dry_run = dry_run

    def _safe_error_detail(self, value: object) -> str:
        detail = str(value)
        if self.token:
            detail = detail.replace(self.token, "<redacted>")
            detail = detail.replace(urllib.parse.quote(self.token, safe=""), "<redacted>")
        detail = re.sub(r"https?://api\.telegram\.org/bot[^/\s\"'<>]+", "https://api.telegram.org/bot<redacted>", detail)
        if self.chat_id:
            detail = detail.replace(self.chat_id, "<chat>")
        return normalize_space(detail)[:400]

    def _response_error(self, method: str, body: str, status: int | None = None) -> APIError:
        detail: object = body or "empty response"
        retry_after = None
        with contextlib.suppress(json.JSONDecodeError):
            data = json.loads(body)
            if isinstance(data, dict):
                detail = data.get("description") or detail
                if status is None and type(data.get("error_code")) is int:
                    status = data["error_code"]
                parameters = data.get("parameters")
                if isinstance(parameters, dict) and type(parameters.get("retry_after")) is int:
                    retry_after = parameters["retry_after"]
        code = f" ({status})" if status is not None else ""
        retry = f"; retry after {retry_after}s" if retry_after is not None else ""
        return self.APIError(
            f"Telegram {method} failed{code}: {self._safe_error_detail(detail)}{retry}",
            error_code=status,
            retry_after=retry_after,
        )

    def _post(self, method: str, payload: dict[str, str], require_chat: bool = False) -> dict[str, object]:
        if not self.token or (require_chat and not self.chat_id):
            raise RuntimeError("Telegram configuration is incomplete")

        if not re.fullmatch(r"[a-zA-Z0-9_:-]+", self.token):
            raise ValueError("Invalid Telegram bot token format")
        endpoint = f"https://api.telegram.org/bot{self.token}/{method}"
        try:
            request = urllib.request.Request(
                endpoint,
                data=urllib.parse.urlencode(payload).encode("utf-8"),
                headers={"Content-Type": "application/x-www-form-urlencoded"},
                method="POST",
            )
            with _telegram_open(request, timeout=self.timeout) as response:
                body = response.read().decode("utf-8", errors="replace")
                status = response.status
        except urllib.error.HTTPError as exc:
            body = ""
            with contextlib.suppress(Exception):
                body = exc.read(8192).decode("utf-8", errors="replace")
            with contextlib.suppress(Exception):
                exc.close()
            raise self._response_error(method, body, exc.code) from None
        except Exception as exc:
            # A timeout may follow a successful POST. Let the durable queue retry
            # later instead of immediately sending a possible duplicate.
            raise RuntimeError(f"Telegram {method} request failed: {self._safe_error_detail(exc)}") from None

        if status >= 300:
            raise self._response_error(method, body, status)
        try:
            data = json.loads(body)
        except json.JSONDecodeError:
            raise RuntimeError(f"Telegram {method} returned invalid JSON") from None
        if not isinstance(data, dict):
            raise RuntimeError(f"Telegram {method} returned an invalid response")
        if data.get("ok") is not True:
            raise self._response_error(method, body)
        return data

    def send(self, text: str) -> None:
        chunks = split_telegram_text(text)
        if not chunks:
            raise ValueError("Telegram message cannot be empty")
        if not self.dry_run and (not self.token or not self.chat_id):
            raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required unless --dry-run is used")

        for chunk in chunks:
            if self.dry_run:
                print("\n--- DRY RUN TELEGRAM MESSAGE ---")
                print(chunk)
                print("--- END MESSAGE ---\n")
                continue
            self._post(
                "sendMessage",
                {
                    "chat_id": self.chat_id,
                    "text": chunk,
                    "disable_web_page_preview": "false",
                },
                require_chat=True,
            )

    def send_photo(self, photo_url: str, caption: str) -> None:
        caption = clamp_telegram_caption(caption)
        if self.dry_run:
            print("\n--- DRY RUN TELEGRAM PHOTO ---")
            print(photo_url)
            print(caption)
            print("--- END PHOTO ---\n")
            return

        if not self.token or not self.chat_id:
            raise RuntimeError("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required unless --dry-run is used")

        self._post(
            "sendPhoto",
            {
                "chat_id": self.chat_id,
                "photo": photo_url,
                "caption": caption,
            },
            require_chat=True,
        )

    def send_product(self, product: Product, caption: str, send_photo: bool = True) -> None:
        # Preserve full details and the purchase link when a caption is too long.
        if send_photo and product.image_url and clamp_telegram_caption(caption) == caption:
            try:
                self.send_photo(product.image_url, caption)
                return
            except self.APIError as exc:
                if exc.error_code != 400:
                    raise
                logging.warning("Telegram photo send failed for %s: %s", product.key, exc)

        self.send(caption)

    def get_updates(self, offset: int | None = None, limit: int = 20) -> list[dict[str, object]]:
        if not self.token:
            raise RuntimeError("TELEGRAM_BOT_TOKEN is required for Telegram commands")

        payload: dict[str, str] = {
            "timeout": "0",
            "limit": str(limit),
            "allowed_updates": json.dumps(["message", "edited_message"]),
        }
        if offset is not None:
            payload["offset"] = str(offset)

        data = self._post("getUpdates", payload)
        result = data.get("result", [])
        return result if isinstance(result, list) else []

    def set_my_commands(self) -> None:
        if self.dry_run:
            print("\n--- DRY RUN TELEGRAM COMMAND MENU ---")
            print("/check - Show watcher status")
            print("--- END COMMAND MENU ---\n")
            return

        self._post(
            "setMyCommands",
            {
                "commands": json.dumps(
                    [
                        {
                            "command": "check",
                            "description": "Show watcher status",
                        }
                    ]
                )
            },
        )


def normalize_space(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(value)).strip()


def is_javascript_href(href: str) -> bool:
    return href.strip().lower().startswith("javascript:")


def normalize_key(value: str) -> str:
    cleaned = html.unescape(value).strip()
    if not cleaned:
        return ""

    if not is_javascript_href(cleaned):
        parsed = urllib.parse.urlparse(cleaned)
        path = parsed.path or cleaned
        path = path.strip("/")
        if path:
            cleaned = path.split("/")[-1]
            if cleaned.endswith(".html"):
                cleaned = cleaned[:-5]

    cleaned = cleaned.lower().replace("&", " and ")
    cleaned = re.sub(r"[^a-z0-9]+", "-", cleaned)
    return cleaned.strip("-")


def format_price(raw_price: str) -> str:
    if not raw_price:
        return ""
    with contextlib.suppress(ValueError):
        amount = float(raw_price)
        return f"${amount:,.0f}" if amount.is_integer() else f"${amount:,.2f}"
    return raw_price


def normalize_url(raw_url: str | None, base_url: str = DEFAULT_BASE_URL) -> str:
    if not isinstance(raw_url, str):
        return ""
    url = html.unescape(raw_url or "").strip()
    if not url:
        return ""
    if url.startswith("//"):
        url = f"https:{url}"
    try:
        resolved = urllib.parse.urljoin(base_url or DEFAULT_BASE_URL, url)
        parsed = urllib.parse.urlparse(resolved)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
            return ""
    except ValueError:
        return ""
    return resolved


def srcset_first_url(srcset: str) -> str:
    first_candidate = html.unescape(srcset).split(",", 1)[0].strip()
    return first_candidate.split(None, 1)[0] if first_candidate else ""


def normalize_size_label(raw_label: str) -> str:
    label = normalize_space(raw_label)
    label = re.sub(r"^select\s+size\s+", "", label, flags=re.IGNORECASE).strip()
    label = re.sub(r"^size\s+", "", label, flags=re.IGNORECASE).strip()
    if label.lower() in {"select", "size", "select size"}:
        return ""
    return label


def product_from_metadata_attrs(
    attr: dict[str, str | None], *, include_default_size: bool = True,
) -> Product | None:
    pid = (attr.get("data-pid") or "").strip()
    name = normalize_space(attr.get("data-name") or "")
    if not pid and not name:
        return None

    raw_price = (attr.get("data-price") or "").strip()
    price = format_price(raw_price)
    category = normalize_space(attr.get("data-category") or "")
    key = pid or normalize_key(name)
    # A listing's default variant does not establish which sizes are available.
    default_size = normalize_size_label(attr.get("data-defaultvariant-size") or "") if include_default_size else ""
    return Product(
        key=key,
        name=name or key,
        price=price,
        category=category,
        sizes=(default_size,) if default_size else (),
    )


def split_telegram_text(text: str, max_units: int = 4096) -> list[str]:
    """Preserve text while fitting each message into a conservative UTF-16 budget."""
    if type(max_units) is not int or max_units < 1:
        raise ValueError("Telegram text limit must be a positive integer")
    chunks: list[str] = []
    start = 0
    while start < len(text):
        end = start
        units = 0
        while end < len(text):
            width = 2 if ord(text[end]) > 0xFFFF else 1
            if units + width > max_units:
                break
            units += width
            end += 1
        if end == start:
            raise ValueError("Telegram text limit is too small for a Unicode character")
        if end < len(text):
            newline = text.rfind("\n", start, end)
            if newline >= start:
                end = newline + 1
        chunks.append(text[start:end])
        start = end
    return chunks


def clamp_telegram_caption(caption: str) -> str:
    # Count supplementary characters as two units and never split a code point.
    if sum(2 if ord(char) > 0xFFFF else 1 for char in caption) <= 1024:
        return caption
    return split_telegram_text(caption, max_units=1020)[0].rstrip() + "\n..."


def iter_jsonld_lists(payload: object) -> Iterable[dict[str, object]]:
    if isinstance(payload, list):
        for item in payload:
            yield from iter_jsonld_lists(item)
    elif isinstance(payload, dict):
        item_types = payload.get("@type", [])
        if isinstance(item_types, str):
            item_types = [item_types]
        if isinstance(item_types, list) and "ItemList" in item_types:
            yield payload
        for value in payload.values():
            if isinstance(value, (dict, list)):
                yield from iter_jsonld_lists(value)


def iter_jsonld_items(item_list: dict[str, object]) -> Iterable[dict[str, object]]:
    items = item_list.get("itemListElement", [])
    if isinstance(items, dict):
        items = [items]
    if not isinstance(items, list):
        return
    for item in items:
        if not isinstance(item, dict):
            continue
        nested = item.get("item")
        if isinstance(nested, dict):
            yield nested
        elif isinstance(nested, str):
            yield {"url": nested}
        else:
            yield item


def product_key_from_url(url: str) -> str:
    path = urllib.parse.urlparse(url).path
    filename = path.rstrip("/").split("/")[-1]
    if filename.endswith(".html"):
        return filename[:-5]
    return normalize_key(filename)


def name_from_product_url(url: str) -> str:
    path = urllib.parse.urlparse(url).path.rstrip("/")
    parts = [part for part in path.split("/") if part]
    if len(parts) >= 2:
        return parts[-2].replace("-", " ").upper()
    return product_key_from_url(url)


def parse_shop_entries(source: str) -> list[ShopEntry]:
    parser = ShopNavParser()
    parser.feed(source)
    parser.close()
    deduped: dict[str, ShopEntry] = {}
    for entry in parser.entries:
        deduped.setdefault(entry.key, entry)
    return list(deduped.values())


def parse_products(
    source: str, category_url: str = DEFAULT_BASE_URL, *, require_catalog: bool = False,
) -> list[Product]:
    parser = ProductParser(category_url)
    parser.feed(source)
    parser.close()
    products = parser.products()
    explicit_empty = (
        parser.has_category_markup and parser.has_empty_item_list and not parser.has_nonempty_item_list
    )
    if require_catalog and not products and not explicit_empty:
        raise RuntimeError("Category page contains no products or explicit empty catalog: " + category_url)
    return products


def parse_category_products(source: str, category_url: str = DEFAULT_BASE_URL) -> list[Product]:
    """Reject unexpected HTML instead of recording a false empty baseline."""
    return parse_products(source, category_url, require_catalog=True)


def parse_product_detail(source: str, product_url: str = "", *, fallback: Product | None = None) -> Product:
    parser = ProductDetailParser(product_url)
    parser.feed(source)
    parser.close()
    detail = parser.product()
    if parser.metadata is None and fallback is not None:
        # Keep the known identifier and name instead of guessing them from the URL.
        return dataclasses.replace(detail, key=fallback.key, name=fallback.name)
    return detail


def merge_product(base: Product, detail: Product) -> Product:
    return Product(
        key=detail.key or base.key,
        name=detail.name or base.name,
        url=detail.url or base.url,
        price=detail.price or base.price,
        category=detail.category or base.category,
        image_url=detail.image_url or base.image_url,
        sizes=detail.sizes or base.sizes,
    )


def enrich_product(product: Product, http: HttpClient) -> Product:
    if not product.url:
        return product
    detail = parse_product_detail(http.get_text(product.url), product.url, fallback=product)
    return merge_product(product, detail)


def load_env_file(path: Path) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = stripped.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        os.environ.setdefault(key, value)


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat()


def parse_iso_datetime(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value:
        return None
    with contextlib.suppress(ValueError):
        parsed = dt.datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            return parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    return None


class StateError(RuntimeError):
    """State cannot be read or committed safely; never reset notification history."""


def validate_state(state: object) -> dict[str, object]:
    if not isinstance(state, dict):
        raise ValueError("state must be a JSON object")
    version = state.get("schema_version", 1)
    if type(version) is not int or version not in (1, 2):
        raise ValueError("unsupported schema_version (expected 1 or 2)")
    notified = state.get("notified_shop_ids", [])
    if not isinstance(notified, list) or not all(isinstance(key, str) for key in notified):
        raise ValueError("notified_shop_ids must be a list of strings")
    absences = state.get("shop_absences", {})
    if not isinstance(absences, dict) or any(
        type(count) is not int or not 1 <= count <= RETURN_AFTER_ABSENCES
        for count in absences.values()
    ):
        raise ValueError("invalid shop_absences counters")
    seen = state.get("seen_products_by_category", {})
    if not isinstance(seen, dict) or any(
        not isinstance(value, list) or not all(isinstance(key, str) for key in value)
        for value in seen.values()
    ):
        raise ValueError("seen_products_by_category must contain lists of strings")
    categories = state.get("pending_category_details", {})
    if not isinstance(categories, dict):
        raise ValueError("pending_category_details must be an object")
    for key, entry in categories.items():
        if not isinstance(entry, dict) or entry.get("key") != key:
            raise ValueError("pending category must match its entry key")
        if any(not isinstance(entry.get(field), str) for field in ("key", "label", "href")):
            raise ValueError("pending category requires string key, label, and href")
        empty_checks = entry.get("empty_checks", 0)
        if type(empty_checks) is not int or not 0 <= empty_checks <= EMPTY_CATEGORY_FOLLOWUPS:
            raise ValueError("invalid pending category empty_checks")
    for name in ("last_shop_entries", "last_unexpected_shop_entries"):
        value = state.get(name, [])
        if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
            raise ValueError(f"{name} must be a list of objects")
    pending = state.get("pending_notifications", [])
    if not isinstance(pending, list):
        raise ValueError("pending_notifications must be a list")
    for item in pending:
        if not isinstance(item, dict):
            raise ValueError("pending notification must be an object")
        if item.get("kind") == "text":
            if not isinstance(item.get("text"), str) or not item["text"]:
                raise ValueError("text notification must have nonempty text")
        elif item.get("kind") == "product":
            product = item.get("product")
            if not isinstance(product, dict):
                raise ValueError("product notification must have a product object")
            # Reconstruct only the declared fields; malformed queue data must not be sent.
            for field in dataclasses.fields(Product):
                value = product.get(field.name, () if field.name == "sizes" else "")
                if field.name == "sizes":
                    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
                        raise ValueError("product sizes must be a list of strings")
                elif not isinstance(value, str):
                    raise ValueError(f"product {field.name} must be a string")
            if not product.get("key") or not product.get("name"):
                raise ValueError("product notification requires a key and name")
            for name in ("heading", "category_url"):
                if not isinstance(item.get(name, ""), str):
                    raise ValueError(f"product notification {name} must be a string")
            for name in ("send_photo", "fetch_details"):
                if type(item.get(name, False)) is not bool:
                    raise ValueError(f"product notification {name} must be boolean")
        else:
            raise ValueError("unknown pending notification kind")
    return state


def load_state(path: Path) -> dict[str, object]:
    try:
        source = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {"schema_version": 2, "created_at": utc_now_iso()}
    except (OSError, UnicodeError) as exc:
        raise StateError(f"Cannot read state file {path}: {exc}") from exc
    try:
        return validate_state(json.loads(source))
    except (ValueError, TypeError) as exc:
        raise StateError(f"Invalid state file {path}: {exc}. Repair the state file; history was not reset.") from exc


def save_state(path: Path, state: dict[str, object]) -> None:
    tmp: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(state, indent=2, sort_keys=True, ensure_ascii=False)
        fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        tmp = Path(name)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    except (OSError, ValueError, TypeError) as exc:
        raise StateError(f"Cannot save state file {path}: {exc}") from exc
    finally:
        if tmp is not None:
            with contextlib.suppress(OSError):
                tmp.unlink()


def valid_category_url(entry: ShopEntry, base_url: str) -> str:
    if not entry.href or is_javascript_href(entry.href):
        return ""
    url = normalize_url(entry.href, base_url)
    parsed = urllib.parse.urlsplit(url)
    origin = urllib.parse.urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or parsed.netloc.lower() != origin.netloc.lower():
        return ""
    if not parsed.path.strip("/"):
        return ""
    return urllib.parse.urlunsplit(parsed._replace(fragment=""))


def format_shop_alert(entry: ShopEntry, base_url: str, *, returning: bool = False) -> str:
    url = valid_category_url(entry, base_url)
    lines = [
        "Chrome Hearts drop alert",
        f"Shop entry back: {entry.label}" if returning else f"New shop entry: {entry.label}",
    ]
    if url:
        lines.append(f"Link: {url}")

    return "\n".join(lines)


def format_product_caption(
    *,
    heading: str,
    product: Product,
    category_url: str = "",
) -> str:
    lines = [heading, product.name]
    if product.price:
        lines.append(f"Price: {product.price}")
    lines.append(f"Sizes: {', '.join(product.sizes) if product.sizes else 'N/A'}")
    link = product.url or category_url
    if link:
        lines.append(f"Link: {link}")
    return "\n".join(lines)


class NotificationDeliveryError(RuntimeError):
    """A queued notification could not be delivered and must remain pending."""


class ProductScanError(RuntimeError):
    """One or more categories failed while the other categories were checked."""


def queue_text(state: dict[str, object], text: str) -> None:
    state["schema_version"] = 2
    pending = state.setdefault("pending_notifications", [])
    for part in split_telegram_text(text):
        pending.append({"kind": "text", "text": part})


def queue_product_cards(
    state: dict[str, object],
    products: list[Product],
    category_url: str,
    config: argparse.Namespace,
) -> None:
    state["schema_version"] = 2
    pending = state.setdefault("pending_notifications", [])
    for product in products[:config.max_alert_products]:
        pending.append({
            "kind": "product",
            "product": dataclasses.asdict(product),
            "heading": "Chrome Hearts new item",
            "category_url": category_url,
            "send_photo": config.send_product_photos,
            "fetch_details": config.fetch_product_details,
        })
    extra = products[config.max_alert_products:]
    if extra:
        # The card limit limits expensive detail/photo work, not visibility of new URLs.
        lines = [f"Chrome Hearts: {len(extra)} more new items", f"Category: {category_url}"]
        lines.extend(f"{product.name}\n{product.url or category_url}" for product in extra)
        queue_text(state, "\n\n".join(lines))


def flush_pending_notifications(
    state: dict[str, object],
    http: HttpClient,
    notifier: TelegramNotifier | DiscordNotifier,
    checkpoint: Callable[[], None],
) -> None:
    pending = state.setdefault("pending_notifications", [])
    if not pending:
        return
    discord = getattr(notifier, "provider", None) == "discord"
    provider = "Discord" if discord else "Telegram"
    limit = 2000 if discord else 4096
    # Never send anything until its retry record has been committed.
    checkpoint()
    while pending:
        item = pending[0]
        product: Product | None = None
        if item["kind"] == "product":
            fields = {field.name: item["product"][field.name]
                      for field in dataclasses.fields(Product) if field.name in item["product"]}
            fields["sizes"] = tuple(fields.get("sizes", ()))
            product = Product(**fields)
            if item.get("fetch_details"):
                try:
                    product = enrich_product(product, http)
                except Exception as exc:
                    logging.warning("Product detail fetch failed for %s: %s", product.key, exc)
                item["product"] = dataclasses.asdict(product)
                item["fetch_details"] = False
                checkpoint()
        caption = ""
        if product is not None:
            caption = format_product_caption(
                heading=item.get("heading", "Chrome Hearts new item"),
                product=product,
                category_url=item.get("category_url", ""),
            )
        # Recheck the platform limit at delivery, including for recovered queues.
        content = caption if product is not None else item["text"]
        if len(content.encode("utf-16-le")) // 2 > limit:
            parts = split_telegram_text(content, max_units=limit)
            pending[:1] = [{"kind": "text", "text": part} for part in parts if part.strip()]
            checkpoint()
            continue
        try:
            if product is None:
                notifier.send(item["text"])
            else:
                notifier.send_product(product, caption, send_photo=item.get("send_photo", True))
        except Exception as exc:
            raise NotificationDeliveryError(f"{provider} delivery failed; notification remains queued: {exc}") from exc
        pending.pop(0)
        state["last_notification_sent_at"] = utc_now_iso()
        # A failure here must stop the run, not be treated as a Telegram failure.
        checkpoint()


def is_check_command(text: object) -> bool:
    if not isinstance(text, str):
        return False
    first_word = text.strip().split(maxsplit=1)[0] if text.strip() else ""
    command = first_word.split("@", 1)[0].lower()
    return command == "/check"


def telegram_chat_matches(update_chat_id: object, expected_chat_id: str) -> bool:
    return str(update_chat_id) == str(expected_chat_id)


def update_offset_from_state(state: dict[str, object]) -> int | None:
    value = state.get("telegram_update_offset")
    with contextlib.suppress(TypeError, ValueError):
        return int(value)  # type: ignore[arg-type]
    return None


def format_status_message(config: argparse.Namespace, state: dict[str, object]) -> str:
    now = dt.datetime.now(dt.timezone.utc).replace(microsecond=0)
    last_checked_at = state.get("last_checked_at")
    last_checked = parse_iso_datetime(last_checked_at)
    last_error = state.get("last_error")
    max_age_seconds = max(config.interval + config.jitter + 180, config.interval * 2)
    stale = bool(last_checked and (now - last_checked).total_seconds() > max_age_seconds)
    healthy = bool(last_checked) and not last_error and not stale

    lines = [
        f"Chrome Drop Watcher {'OK' if healthy else 'needs attention'}",
        "Bot: running",
        f"Last check: {last_checked_at if isinstance(last_checked_at, str) else 'never'}",
    ]

    lines.append(f"Check interval: {config.interval}s (+0–{config.jitter}s)")
    entries = state.get("last_shop_entries")
    if isinstance(entries, list):
        lines.append(f"Shop entries: {len(entries)}")

    unexpected_entries = state.get("last_unexpected_shop_entries")
    if isinstance(unexpected_entries, list) and unexpected_entries:
        labels = []
        for entry in unexpected_entries[:5]:
            if isinstance(entry, dict):
                labels.append(str(entry.get("label") or entry.get("key") or "unknown"))
        lines.append(f"Unexpected entries: {', '.join(labels)}")
    else:
        lines.append("Unexpected entries: none")

    lines.append(f"Product monitor: {'on' if config.monitor_baseline_products else 'off'}")
    if config.monitor_baseline_products:
        lines.append(f"Product baseline: {'ready' if state.get('product_baseline_initialized') else 'initializing'}")
    lines.append(f"Pending notifications: {len(state.get('pending_notifications', []))}")
    lines.append(f"Pending category details: {len(state.get('pending_category_details', {}))}")
    if state.get("last_notification_sent_at"):
        lines.append(f"Last notification: {state['last_notification_sent_at']}")

    if stale:
        lines.append("Warning: last check is stale")
    if isinstance(last_error, dict):
        # Keep machine-specific error details in the private local log.
        lines.append("Last error: check the local log")

    lines.append(f"Status time: {now.isoformat()}")
    return "\n".join(lines)


def process_telegram_commands(
    *,
    config: argparse.Namespace,
    state: dict[str, object],
    notifier: TelegramNotifier,
    checkpoint: Callable[[], None] | None = None,
) -> bool:
    if notifier.dry_run or not config.telegram_commands_enabled:
        return False
    if not notifier.token or not notifier.chat_id:
        return False

    changed = False
    updates = notifier.get_updates(offset=update_offset_from_state(state), limit=20)
    valid_updates = [
        update for update in updates
        if isinstance(update, dict) and type(update.get("update_id")) is int and update["update_id"] >= 0
    ]
    # Process older commands first even if a response unexpectedly arrives out of order.
    valid_updates.sort(key=lambda update: update["update_id"])
    for update in valid_updates:
        update_id = update["update_id"]
        previous_offset = update_offset_from_state(state)
        if previous_offset is not None and update_id < previous_offset:
            continue

        message = update.get("message") or update.get("edited_message")
        if isinstance(message, dict):
            chat = message.get("chat")
            chat_id = chat.get("id") if isinstance(chat, dict) else None
            if telegram_chat_matches(chat_id, notifier.chat_id) and is_check_command(message.get("text")):
                notifier.send(format_status_message(config, state))

        # A higher getUpdates offset acknowledges this command remotely. Advance
        # only after its reply succeeded (or the update was intentionally ignored).
        had_offset = "telegram_update_offset" in state
        previous_value = state.get("telegram_update_offset")
        state["telegram_update_offset"] = max(previous_offset or 0, update_id + 1)
        if checkpoint is not None:
            try:
                checkpoint()
            except Exception:
                if had_offset:
                    state["telegram_update_offset"] = previous_value
                else:
                    state.pop("telegram_update_offset", None)
                raise
        changed = True

    return changed


def sync_telegram_command_menu_safely(config: argparse.Namespace, notifier: TelegramNotifier) -> None:
    if notifier.dry_run or not config.telegram_sync_command_menu:
        return
    try:
        notifier.set_my_commands()
        logging.info("Telegram command menu synced")
    except Exception as exc:
        logging.warning("Telegram command menu sync failed: %s", exc)


def run_health_check(config: argparse.Namespace, http: HttpClient) -> int:
    ok = True

    if config.use_discord:
        print("Discord config: present (credentials not authenticated)")
    elif config.telegram_bot_token and config.telegram_chat_id:
        print("Telegram config: present (credentials not authenticated)")
    else:
        print("Configure Telegram or Discord with --setup")
        ok = False

    state_path = Path(config.state_file).expanduser().resolve()
    print(f"State file: {state_path.name}")
    state = load_state(state_path)
    if state_path.exists():
        print("State validation: OK")
    else:
        print("State validation: OK (new state; file does not exist)")
    print(f"Pending notifications: {len(state.get('pending_notifications', []))}")
    print(f"Monitor baseline products: {config.monitor_baseline_products}")
    print(f"Fetch product details: {config.fetch_product_details}")
    print(f"Send product photos: {config.send_product_photos}")
    print(f"Telegram commands: {config.telegram_commands_enabled}")

    html_source = http.get_text(config.base_url)
    entries = parse_shop_entries(html_source)
    if not entries:
        print("Homepage parse: no Shop entries found")
        return 1

    known_shop_ids = set(config.known_shop_ids)
    unexpected_entries = [entry for entry in entries if entry.key not in known_shop_ids]
    print(f"Homepage parse: {len(entries)} Shop entries")
    print("Shop entries: " + ", ".join(entry.key for entry in entries))
    print("Unexpected entries: " + (", ".join(entry.key for entry in unexpected_entries) or "-"))

    if config.monitor_baseline_products:
        checked_categories = 0
        product_count = 0
        detail_sample: Product | None = None
        for entry in entries:
            category_url = valid_category_url(entry, config.base_url)
            if not category_url:
                continue
            if entry.key not in known_shop_ids and not config.product_scan_unexpected_categories:
                continue
            checked_categories += 1
            products = parse_category_products(http.get_text(category_url), category_url)
            product_count += len(products)
            if products and detail_sample is None:
                detail_sample = products[0]
        print(f"Product parse: {product_count} products across {checked_categories} categories")
        if config.fetch_product_details and detail_sample is not None:
            detailed = enrich_product(detail_sample, http)
            print(
                "Product detail sample: "
                f"name={detailed.name}; "
                f"price={detailed.price or '-'}; "
                f"image={'yes' if detailed.image_url else 'no'}; "
                f"sizes={', '.join(detailed.sizes) if detailed.sizes else '-'}"
            )

    return 0 if ok else 1


def record_shop_entries(
    config: argparse.Namespace,
    state: dict[str, object],
    entries: list[ShopEntry],
    checkpoint: Callable[[], None],
) -> None:
    known = set(config.known_shop_ids)
    visible = {entry.key for entry in entries}
    notified = set(state.get("notified_shop_ids", []))
    previous = state.get("shop_absences", {})
    unexpected = [entry for entry in entries if entry.key not in known]
    new = [entry for entry in unexpected if entry.key not in notified]
    returning = [
        entry for entry in unexpected
        if entry.key in notified and previous.get(entry.key, 0) >= RETURN_AFTER_ABSENCES
    ]

    # A truncated menu cannot prove a category left. A sighting always clears a gap.
    complete = known.issubset(visible)
    absences = {}
    for key in notified - visible - known:
        count = previous.get(key, 0) + int(complete)
        if count:
            absences[key] = min(count, RETURN_AFTER_ABSENCES)
    state["shop_absences"] = absences
    state["last_shop_entries"] = [dataclasses.asdict(entry) for entry in entries]
    state["last_unexpected_shop_entries"] = [dataclasses.asdict(entry) for entry in unexpected]
    logging.info(
        "Shop entries=%s unexpected=%s new=%s back=%s complete=%s pending=%s",
        ",".join(entry.key for entry in entries),
        ",".join(entry.key for entry in unexpected) or "-",
        ",".join(entry.key for entry in new) or "-",
        ",".join(entry.key for entry in returning) or "-",
        complete, len(state.get("pending_notifications", [])),
    )

    fresh = {}
    for entry in new + returning:
        queue_text(state, format_shop_alert(entry, config.base_url, returning=entry.key in notified))
        notified.add(entry.key)
        if valid_category_url(entry, config.base_url):
            fresh[entry.key] = dataclasses.asdict(entry)

    if new or returning:
        state["notified_shop_ids"] = sorted(notified)
        # Check fresh drops before retrying older, possibly slow, category pages.
        pending = state.get("pending_category_details", {})
        fresh.update((key, value) for key, value in pending.items() if key not in fresh)
        state["pending_category_details"] = fresh
    if new or returning or absences != previous:
        # Save all rearmed entries and their alerts together, including across restarts.
        checkpoint()


def check_once(
    *,
    config: argparse.Namespace,
    state: dict[str, object],
    http: HttpClient,
    notifier: TelegramNotifier | DiscordNotifier,
    checkpoint: Callable[[], None] | None = None,
) -> None:
    commit = checkpoint or (lambda: None)
    delivery_error: NotificationDeliveryError | None = None
    scan_error: ProductScanError | None = None

    def deliver() -> None:
        nonlocal delivery_error
        if delivery_error is not None:
            return
        try:
            flush_pending_notifications(state, http, notifier, commit)
        except NotificationDeliveryError as exc:
            # Do not let a Telegram outage interrupt discovery or retry in a tight loop.
            delivery_error = exc
            logging.warning("%s", exc)

    # Detect and persist short-lived entries before working through a delivery backlog.
    try:
        entries = parse_shop_entries(http.get_text(config.base_url))
        if not entries:
            raise RuntimeError("No Shop entries found in homepage HTML")
    except Exception:
        deliver()  # Pending deliveries do not depend on the storefront being up.
        raise
    record_shop_entries(config, state, entries, commit)
    deliver()

    # Both scans share parsed results only for this cycle, including empty catalogs.
    catalogs: dict[str, list[Product]] = {}

    def get_products(url: str) -> list[Product]:
        if url not in catalogs:
            catalogs[url] = parse_category_products(http.get_text(url), url)
        return catalogs[url]

    try:
        collect_pending_category_details(config, state, get_products, commit, deliver)
    except ProductScanError as exc:
        scan_error = exc

    if config.monitor_baseline_products:
        try:
            monitor_products(config, state, entries, get_products, commit)
        except ProductScanError as exc:
            scan_error = ProductScanError(f"{scan_error}; {exc}") if scan_error else exc

    deliver()
    if scan_error is not None:
        raise scan_error
    if delivery_error is not None:
        raise delivery_error

    state["last_checked_at"] = utc_now_iso()
    state.pop("last_error", None)


def collect_pending_category_details(
    config: argparse.Namespace,
    state: dict[str, object],
    get_products: Callable[[str], list[Product]],
    checkpoint: Callable[[], None],
    deliver: Callable[[], None],
) -> None:
    pending = state.setdefault("pending_category_details", {})
    errors: list[str] = []
    for key, raw_entry in list(pending.items()):
        entry = ShopEntry(key=key, label=raw_entry["label"], href=raw_entry["href"])
        category_url = valid_category_url(entry, config.base_url)
        try:
            if not category_url:
                raise RuntimeError("category URL is invalid for the configured site")
            products = get_products(category_url)
        except Exception as exc:
            logging.warning("New category details pending for %s: %s", key, exc)
            errors.append(f"{key}: {exc}")
            continue
        # The link may go live before its products. Only a verified empty page
        # consumes a follow-up, never a timeout, challenge or parsing failure.
        empty_checks = raw_entry.get("empty_checks", 0)
        if not products and empty_checks < EMPTY_CATEGORY_FOLLOWUPS:
            raw_entry["empty_checks"] = empty_checks + 1
            checkpoint()
            continue
        seen = state.setdefault("seen_products_by_category", {})
        previous = set(seen.get(key, []))
        additions = [product for product in products if product.key not in previous]
        if additions:
            queue_product_cards(state, additions, category_url, config)
        seen[key] = sorted(previous | {product.key for product in products})
        del pending[key]
        checkpoint()
        if additions:
            deliver()
    if errors:
        raise ProductScanError("New category details pending: " + "; ".join(errors))


def monitor_products(
    config: argparse.Namespace,
    state: dict[str, object],
    entries: list[ShopEntry],
    get_products: Callable[[str], list[Product]],
    commit: Callable[[], None],
) -> None:
    seen_by_category = state.setdefault("seen_products_by_category", {})
    errors: list[str] = []
    eligible: list[str] = []
    for entry in entries:
        category_url = valid_category_url(entry, config.base_url)
        if not category_url:
            continue
        if entry.key not in config.known_shop_ids and not config.product_scan_unexpected_categories:
            continue
        eligible.append(entry.key)
        if entry.key in state.get("pending_category_details", {}):
            # Its initial drop cards are collected separately, including on retry.
            continue
        try:
            products = get_products(category_url)
        except Exception as exc:
            logging.warning("Product scan failed for %s: %s", entry.key, exc)
            errors.append(f"{entry.key}: {exc}")
            continue

        current_keys = {product.key for product in products}
        previous_keys = set(seen_by_category.get(entry.key, []))
        new_products = [product for product in products if product.key not in previous_keys]
        # Each category owns its baseline. One unavailable category cannot reset the others.
        if entry.key in seen_by_category and new_products:
            queue_product_cards(state, new_products, category_url, config)
        if entry.key not in seen_by_category or new_products:
            seen_by_category[entry.key] = sorted(previous_keys | current_keys)
            commit()

    state["product_baseline_initialized"] = bool(eligible) and all(
        key in seen_by_category for key in eligible
    )
    state["last_product_scan_errors"] = errors
    commit()
    if errors:
        raise ProductScanError("Product scan incomplete: " + "; ".join(errors))


def parse_bool_env(name: str, default: bool) -> bool:
    value = os.environ.get(name)
    if value is None:
        return default
    normalized = value.strip().lower()
    if normalized in {"1", "true", "yes", "y", "on"}:
        return True
    if normalized in {"0", "false", "no", "n", "off"}:
        return False
    raise ValueError(f"{name} must be true or false (also accepts 1/0, yes/no, on/off)")


class WatcherLogHandler(RotatingFileHandler):
    def doRollover(self) -> None:
        if self.backupCount:
            super().doRollover()
        else:
            # The standard handler with zero backups otherwise grows indefinitely.
            self.stream.seek(0)
            self.stream.truncate()


def configure_logging(args: argparse.Namespace) -> None:
    log_file = Path(args.log_file).expanduser()
    log_file.parent.mkdir(parents=True, exist_ok=True)
    handler = WatcherLogHandler(
        log_file,
        maxBytes=args.log_max_bytes,
        backupCount=args.log_backup_count,
        encoding="utf-8",
    )
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
        handlers=[handler],
        force=True,
    )


def positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def nonnegative_int(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError("must be a nonnegative integer") from exc
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a nonnegative integer")
    return parsed


def parse_args(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Chrome Drop Watcher: monitor Chrome Hearts Shop releases.",
        allow_abbrev=False,
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--once", action="store_true", help="run one check and exit; failure exits nonzero")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="preview alerts without sending or saving monitoring state",
    )
    modes.add_argument("--health-check", action="store_true", help="verify configuration and parsing without alerting")
    modes.add_argument("--setup", action="store_true", help="create a new private configuration interactively")
    modes.add_argument("--test", action="store_true", help="send a test via the configured provider")
    modes.add_argument("--test-telegram", action="store_true", help="send one Telegram test message and exit")
    modes.add_argument(
        "--sync-telegram-command-menu",
        action="store_true",
        help="sync Telegram bot command menu and exit",
    )
    parser.add_argument("--env-file", default=DEFAULT_ENV_FILE, help="env file to load before reading configuration")
    parser.add_argument("--base-url", default=os.environ.get("CHROME_HEARTS_BASE_URL", DEFAULT_BASE_URL))
    # argparse converts string defaults only when no CLI value overrides them.
    # Do not cast environment values while constructing the parser.
    parser.add_argument(
        "--interval",
        type=positive_int,
        default=os.environ.get("CHECK_INTERVAL_SECONDS", str(DEFAULT_INTERVAL_SECONDS)),
        help="polling interval in seconds",
    )
    parser.add_argument(
        "--jitter",
        type=nonnegative_int,
        default=os.environ.get("CHECK_JITTER_SECONDS", "3"),
        help="random extra sleep seconds added between checks",
    )
    parser.add_argument(
        "--failure-retry-seconds",
        type=positive_int,
        default=os.environ.get("FAILURE_RETRY_SECONDS", "30"),
        help="retry failed checks after this many seconds, capped by the normal interval",
    )
    parser.add_argument(
        "--timeout",
        type=positive_int,
        default=os.environ.get("HTTP_TIMEOUT_SECONDS", str(DEFAULT_TIMEOUT_SECONDS)),
    )
    parser.add_argument(
        "--state-file",
        default=os.environ.get("STATE_FILE", DEFAULT_STATE_FILE),
        help="JSON state path",
    )
    parser.add_argument(
        "--known-shop-ids",
        default=os.environ.get("KNOWN_SHOP_IDS", ",".join(sorted(DEFAULT_KNOWN_SHOP_IDS))),
        help="comma-separated normalized Shop IDs that should not alert",
    )
    boolean_options = [
        ("monitor-baseline-products", "MONITOR_BASELINE_PRODUCTS", False,
         "also watch product URL additions inside existing always-on categories"),
        ("product-scan-unexpected-categories", "PRODUCT_SCAN_UNEXPECTED_CATEGORIES", True,
         "include unexpected categories in optional product scans"),
        ("fetch-product-details", "FETCH_PRODUCT_DETAILS", True,
         "fetch product pages for image URLs and sizes before alerting"),
        ("send-product-photos", "SEND_PRODUCT_PHOTOS", True,
         "send Telegram photo messages when a product image is available"),
        ("telegram-commands-enabled", "TELEGRAM_COMMANDS_ENABLED", True,
         "poll Telegram commands such as /check"),
        ("telegram-sync-command-menu", "TELEGRAM_SYNC_COMMAND_MENU", True,
         "sync Telegram bot command menu on startup"),
    ]
    for option, _env_name, _default, help_text in boolean_options:
        parser.add_argument(
            "--" + option, action=argparse.BooleanOptionalAction,
            default=None, help=help_text,
        )
    parser.add_argument(
        "--max-alert-products",
        type=positive_int,
        default=os.environ.get("MAX_ALERT_PRODUCTS", "12"),
        help="maximum products to expand into individual alert messages",
    )
    parser.add_argument(
        "--telegram-command-poll-seconds",
        type=positive_int,
        default=os.environ.get("TELEGRAM_COMMAND_POLL_SECONDS", "15"),
        help="seconds between Telegram command polls while sleeping",
    )
    log_levels = ["DEBUG", "INFO", "WARNING", "ERROR"]
    parser.add_argument(
        "--log-level",
        default=os.environ.get("LOG_LEVEL", "INFO"),
        type=str.upper,
        choices=log_levels,
    )
    parser.add_argument(
        "--log-file",
        default=os.environ.get("LOG_FILE", DEFAULT_LOG_FILE),
        help="rotating application log path",
    )
    parser.add_argument(
        "--log-max-bytes",
        type=positive_int,
        default=os.environ.get("LOG_MAX_BYTES", str(1024 * 1024)),
        help="maximum bytes per application log file before rotation",
    )
    parser.add_argument(
        "--log-backup-count",
        type=nonnegative_int,
        default=os.environ.get("LOG_BACKUP_COUNT", "0"),
        help="number of rotated application logs to keep",
    )
    args = parser.parse_args(argv)
    try:
        if args.setup and Path(args.env_file).name != ".env":
            raise ValueError("The setup wizard writes only to a private .env file")
        for option, env_name, default, _help_text in boolean_options:
            attribute = option.replace("-", "_")
            if getattr(args, attribute) is None:
                setattr(args, attribute, parse_bool_env(env_name, default))
        if args.log_level not in log_levels:
            raise ValueError("LOG_LEVEL must be DEBUG, INFO, WARNING, or ERROR")
        parsed_url = urllib.parse.urlsplit(args.base_url)
        if parsed_url.scheme not in {"http", "https"} or not parsed_url.hostname:
            raise ValueError("--base-url / CHROME_HEARTS_BASE_URL must be an absolute HTTP(S) URL")
        if not args.state_file.strip() or not args.log_file.strip():
            raise ValueError("--state-file and --log-file must be nonempty paths")
        state_path = Path(args.state_file).expanduser().resolve()
        log_path = Path(args.log_file).expanduser().resolve()
        lock_path = state_path.with_name(state_path.name + ".lock").resolve()
        env_path = Path(args.env_file).expanduser().resolve()
        if len({state_path, lock_path, log_path, env_path}) != 4:
            raise ValueError("Config, log, state and lock file paths must be distinct")
        if args.setup and args.dry_run:
            raise ValueError("--setup cannot be combined with --dry-run")
    except (OSError, RuntimeError, ValueError) as exc:
        parser.error(str(exc))
    return args


def configure_from_env(args: argparse.Namespace) -> argparse.Namespace:
    args.known_shop_ids = set(filter(None, map(normalize_key, str(args.known_shop_ids).split(","))))
    args.telegram_bot_token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    args.telegram_chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    args.discord_webhook_url = os.environ.get("DISCORD_WEBHOOK_URL", "").strip()
    args.discord_bot_token = os.environ.get("DISCORD_BOT_TOKEN", "").strip()
    args.discord_channel_id = os.environ.get("DISCORD_CHANNEL_ID", "").strip()
    args.use_discord = bool(args.discord_webhook_url or args.discord_bot_token or args.discord_channel_id)
    if args.use_discord:
        if args.telegram_bot_token or args.telegram_chat_id:
            raise ValueError("Choose just one destination. Remove the unused Telegram or Discord settings.")
        if args.test_telegram or args.sync_telegram_command_menu:
            raise ValueError("This action requires Telegram. Use --test to test Discord.")
        args.telegram_commands_enabled = args.telegram_sync_command_menu = False
    return args


def build_notifier(args: argparse.Namespace) -> TelegramNotifier | DiscordNotifier:
    if args.use_discord:
        return DiscordNotifier(
            webhook_url=args.discord_webhook_url, bot_token=args.discord_bot_token,
            channel_id=args.discord_channel_id, timeout=args.timeout, dry_run=args.dry_run,
        )
    if (not args.dry_run and not args.health_check
            and not (args.telegram_bot_token and args.telegram_chat_id)):
        raise ValueError(
            "Run --setup or configure TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID, "
            "DISCORD_WEBHOOK_URL, or DISCORD_BOT_TOKEN and DISCORD_CHANNEL_ID."
        )
    return TelegramNotifier(token=args.telegram_bot_token, chat_id=args.telegram_chat_id,
                            timeout=args.timeout, dry_run=args.dry_run)


@contextlib.contextmanager
def single_instance_lock(state_path: Path):
    """Hold an advisory lock for one canonical state path until the run exits.

    Leave the lock file in place: unlinking it could let a second process lock a
    different inode while an existing process still holds the original lock.
    """
    canonical_path = state_path.expanduser().resolve()
    lock_path = canonical_path.with_name(canonical_path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        if os.name == "nt":
            import msvcrt
            lock_file.seek(0)
            try:
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                raise RuntimeError("Another watcher may be using this state file") from exc
        else:
            import fcntl
            try:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("Another watcher is already using this state file") from exc
        # The OS releases the lock on close, including after an interrupted run.
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(str(os.getpid()) + "\n")
        lock_file.flush()
        yield


class StateCheckpointError(StateError):
    """A state save failed; monitoring must stop before sending more alerts."""


def _run_monitoring(
    args: argparse.Namespace,
    state_path: Path,
    state: dict[str, object],
    http: HttpClient,
    notifier: TelegramNotifier | DiscordNotifier,
) -> int:
    def checkpoint() -> None:
        if args.dry_run:
            return
        try:
            save_state(state_path, state)
        except Exception as exc:
            raise StateCheckpointError(f"Cannot save state to {state_path}: {exc}") from exc

    def poll_commands() -> None:
        if args.dry_run or args.once or not args.telegram_commands_enabled:
            return
        try:
            process_telegram_commands(
                config=args, state=state, notifier=notifier, checkpoint=checkpoint,
            )
        except StateCheckpointError:
            raise
        except Exception as exc:
            logging.warning("Telegram command polling failed: %s", exc)

    stop = {"requested": False}

    def request_stop(signum: int, _frame: object) -> None:
        logging.info("Received signal %s, stopping after current cycle", signum)
        stop["requested"] = True

    previous_handlers = {}
    logging.info(
        "Watcher started: pid=%s interval=%ss failure_retry=%ss jitter=%ss",
        os.getpid(), args.interval, min(args.interval, args.failure_retry_seconds), args.jitter,
    )
    try:
        if not args.once:
            for signum in (signal.SIGINT, signal.SIGTERM):
                previous_handlers[signum] = signal.signal(signum, request_stop)
            if not args.dry_run and not args.use_discord:
                sync_telegram_command_menu_safely(args, notifier)

        while not stop["requested"]:
            started = time.monotonic()
            failed = False
            try:
                check_once(
                    config=args, state=state, http=http, notifier=notifier,
                    checkpoint=checkpoint,
                )
                checkpoint()
            except StateCheckpointError:
                raise
            except Exception as exc:
                failed = True
                logging.exception("Check failed: %s", exc)
                state["last_error"] = {"at": utc_now_iso(), "message": str(exc)}
                checkpoint()
                if args.once:
                    print(f"Chrome Drop Watcher: check failed: {exc}", file=sys.stderr)

            if args.once:
                return 1 if failed else 0

            if stop["requested"]:
                break
            # Count successful scan time toward the interval. Each cycle has a
            # fresh deadline, so overruns never cause a burst of catch-up scans.
            if failed:
                deadline = time.monotonic() + min(args.interval, args.failure_retry_seconds)
            else:
                deadline = started + args.interval + random.randint(0, args.jitter)
            logging.info("Sleeping %.1f seconds", max(0.0, deadline - time.monotonic()))
            poll_commands()
            last_command_poll_at = time.monotonic()
            while not stop["requested"]:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    break
                if now - last_command_poll_at >= args.telegram_command_poll_seconds:
                    poll_commands()
                    last_command_poll_at = time.monotonic()
                    continue
                time.sleep(min(1, remaining))
    finally:
        for signum, handler in previous_handlers.items():
            signal.signal(signum, handler)
    return 0


def main(argv: list[str] | None = None) -> int:
    command_line = list(sys.argv[1:] if argv is None else argv)
    logging_ready = False
    old_umask = os.umask(0o077)
    try:
        # Discover the env file without evaluating any environment defaults yet.
        bootstrap = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
        bootstrap.add_argument("--env-file", default=DEFAULT_ENV_FILE)
        bootstrap_args, _ = bootstrap.parse_known_args(command_line)
        if not any(flag in command_line for flag in ("--help", "-h", "--setup")):
            load_env_file(Path(bootstrap_args.env_file).expanduser())
        args = parse_args(command_line)
        if args.setup:
            setup(Path(args.env_file).expanduser(), TelegramNotifier, DiscordNotifier)
            return 0
        args = configure_from_env(args)
        notifier = build_notifier(args)
        configure_logging(args)
        logging_ready = True
        http = HttpClient(timeout=args.timeout)

        if args.sync_telegram_command_menu:
            notifier.set_my_commands()
            print("Telegram command menu synced" if not args.dry_run else "Telegram command menu previewed")
            return 0
        if args.test or args.test_telegram:
            notifier.send(f"Chrome Drop Watcher test OK\nTime: {utc_now_iso()}")
            if not args.dry_run:
                print("Test message accepted by " + ("Discord" if args.use_discord else "Telegram"))
            return 0
        if args.health_check:
            return run_health_check(args, http)

        state_path = Path(args.state_file).expanduser().resolve()
        lock = contextlib.nullcontext() if args.dry_run else single_instance_lock(state_path)
        with lock:
            state = load_state(state_path)
            return _run_monitoring(args, state_path, state, http, notifier)
    except SystemExit as exc:
        return int(exc.code or 0)
    except KeyboardInterrupt:
        return 130
    except Exception as exc:
        if logging_ready:
            logging.error("Watcher stopped: %s", exc)
        print(f"Chrome Drop Watcher: {exc}", file=sys.stderr)
        return 1
    finally:
        os.umask(old_umask)


if __name__ == "__main__":
    raise SystemExit(main())
