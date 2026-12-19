"""Reconcile one separate damaged-box modification for each ungrouped product."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
from functools import lru_cache
import hashlib
from io import BytesIO
import json
from pathlib import Path
import re
from time import monotonic, sleep
from urllib.parse import quote, urlsplit

import requests
from PIL import Image, ImageOps

from banner import VERSION, render_banner


SUFFIX = "-BOX-DMG"
PACKAGING = "stanUpakovki"
INTACT = "Нова упаковка"
LEGACY_INTACT = "Ціла упаковка"
DAMAGED = "Пошкоджена упаковка"
IMPORT_BATCH_BYTES = 110_000
EXPORT_HUB_URL = "http://127.0.0.1:8111"
EXPORT_HUB_MAX_AGE = 3600
ISOLATED_FIELDS = {
    "price": ("Роздрібна ціна на вітрині", "Власна базова ціна копії плюс поправка від РРЦ подарунка."),
    "display_in_showcase": ("Відображення на вітрині", "Копія має власний статус відображення."),
    "presence": ("Статус наявності", "Копія має власний статус наявності."),
    "article": ("Внутрішній артикул", f"Артикул оригіналу із суфіксом {SUFFIX}."),
    PACKAGING: ("Стан упаковки", f"Для копії встановлюється «{DAMAGED}»."),
    "images[0]": ("Перше фото", "Фото оригіналу з червоною плашкою. Фото з другої позиції повторюють оригінал."),
}
INVENTORY_FIELDS = ("stock", "stock_parent", "stockBoxDmg", "availability", "quantity", "residues", "in_stock_for_prom")
MIRRORED_PRICE_FIELDS = {"price_old", "price_levels"}
PRICE_FIELDS = ("parent_article", "price_old", "price_levels", "wholesale_prices")
GIFT_FIELDS = ("gifts", "bind_gifts", "bind_gifts_categories")
GIFT_BASE = "gift_base_price"
SET_FIELDS = ("sets", "product_set", "product_sets", "bind_sets", "set_products")
LOCALIZED = {"title", "mod_title", "description", "short_description", "marketplace_description",
             "h1_title", "seo_title", "seo_description", "seo_keywords", "countdown_description"}
GALLERIES = ("gallery_common", "gallery_360")
ORDER_FIELDS = ("minimal_order", "multiplicity")
EXPORT_METADATA = {
    "creation_time", "discount", "link", "slug",
    "bind_accessories", "bind_accessories_categories",
    "general_article_number", "is_box_damaged", "variant_group", "has_variants", "stock_mismatch",
}
# The importer writes related promotions to the group, even when addressed to its BOX-DMG variant.
HANDLED_FIELDS = {"parent_article", "images", *GALLERIES, "characteristics", "wholesale_prices"}
DEFAULTS = {
    "percent": 50, "gift_percent": 50, "display": False, "absence": "Немає в наявності",
    "inventory_mode": "presence", "enabled": False,
    "approved_banner": "", "exclusions": "",
}


class CatalogError(RuntimeError):
    pass


class SnapshotUnavailable(CatalogError):
    pass


def clean_key(value):
    return str(value).strip().lower().replace("_", "")


INVENTORY_KEYS = frozenset(map(clean_key, INVENTORY_FIELDS))
SET_KEYS = frozenset(map(clean_key, SET_FIELDS))
NON_MIRRORED_KEYS = INVENTORY_KEYS | SET_KEYS | frozenset(map(clean_key, GIFT_FIELDS))


def text_value(value, language="ua"):
    if isinstance(value, dict):
        return text_value(value.get(language) or value.get("ua") or value.get("ru") or value.get("value"), language)
    return str(value or "")


def pack_value(product):
    return text_value(product.get(PACKAGING))


def is_damaged(product):
    return str(product.get("article") or "").upper().endswith(SUFFIX) or pack_value(product).casefold() == DAMAGED.casefold()


def api_value(value):
    """Convert exported dictionary selections into values the import accepts."""
    if isinstance(value, dict):
        if "id" in value and "value" in value:
            return api_value(value["value"]) if value["value"] is not None else ""
        return {key: api_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [api_value(item) for item in value]
    return value


def price_levels(product):
    return {int(level["level_id"]): float(level["price"])
            for level in (product.get("price_levels") or []) if float(level["price"]) > 0}


def price_delta(original, child):
    wanted, current = price_levels(original), price_levels(child)
    changes = {}
    if wanted != current:
        # The import uses zero to clear an individual level.
        changes["price_levels"] = [{"level_id": level, "price": wanted.get(level, 0)}
                                   for level in sorted(wanted.keys() | current.keys())]
    old = original.get("price_old") or 0
    if Decimal(str(old)) != Decimal(str(child.get("price_old") or 0)):
        changes["price_old"] = old
    if child.get("wholesale_prices"):
        changes["wholesale_prices"] = []
    return changes


def content(product):
    out = {}
    fields = {"countdown_end_time": "", "price_old": 0, "price_levels": [], **product}
    for name, value in fields.items():
        if (name in ISOLATED_FIELDS or name in EXPORT_METADATA or name in HANDLED_FIELDS
                or clean_key(name) in NON_MIRRORED_KEYS):
            continue
        if value is None:
            value = ""
        if name in ("parent", "condition") and isinstance(value, dict) and value.get("id"):
            out[name] = {"id": value["id"]}
        elif name == "alt_parent" and isinstance(value, list):
            out[name] = [{"id": item["id"]} if isinstance(item, dict) and item.get("id") else api_value(item)
                         for item in value]
        elif name == "export_to_marketplace" and isinstance(value, list):
            out[name] = ";".join(sorted(filter(None, map(text_value, value))))
        elif name == "price_levels":
            out[name] = [{"level_id": level, "price": price}
                         for level, price in sorted(price_levels(product).items())]
        elif name == "price_old" and value in ("", None):
            out[name] = 0
        elif name in ORDER_FIELDS:
            out[name] = str(value) if value and str(value) != "0" else "1"
        else:
            out[name] = api_value(value)
    if isinstance(product.get("characteristics"), dict):
        out["characteristics"] = {name: api_value(value) for name, value in product["characteristics"].items()
                                  if clean_key(name) not in INVENTORY_KEYS and clean_key(name) != clean_key(PACKAGING)}
    return out


def changes_between(original, child):
    expected = content(original)
    current = content(child)
    changes = {key: value for key, value in expected.items()
               if current.get(key, "") != value}
    empty = {list: [], bool: False, int: 0, float: 0}
    for field in current.keys() - expected.keys() - LOCALIZED - {"characteristics"}:
        value = current[field]
        if value not in ("", None, [], {}, False, 0):
            changes[field] = empty.get(type(value), "")
    for field in LOCALIZED & current.keys():
        previous, wanted = current[field], expected.get(field, "")
        if isinstance(previous, dict) and isinstance(wanted, (dict, str)) and wanted != previous:
            if wanted and not isinstance(wanted, dict):
                continue
            localized = {**dict.fromkeys(previous, ""), **(wanted or {})}
            if localized != previous:
                changes[field] = localized
            else:
                changes.pop(field, None)
        elif field not in expected and previous:
            changes[field] = ""
    if "short_description" in changes:
        def line_wrapping(value):
            if isinstance(value, dict):
                return {language: line_wrapping(text) for language, text in value.items()}
            if not isinstance(value, str) or re.search(
                    r"<\s*(?:pre|textarea|script|style|listing|xmp|plaintext)\b|white-space", value, re.I):
                return value
            return re.sub(r"\r\n?|\n", " ", value)

        if line_wrapping(changes["short_description"]) == line_wrapping(current.get("short_description")):
            del changes["short_description"]
    # Horoshop can reorder selections without changing their membership.
    def unordered(values):
        return Counter(json.dumps(value, sort_keys=True, ensure_ascii=False) for value in values)

    for field in ("icons", "alt_parent", "accessories"):
        if field in changes and isinstance(changes[field], list) and isinstance(current.get(field), list):
            if unordered(changes[field]) == unordered(current[field]):
                del changes[field]
    if "characteristics" in expected or "characteristics" in current:
        wanted = expected.get("characteristics", {})
        previous = current.get("characteristics", {})
        diff = {key: value for key, value in wanted.items() if previous.get(key) != value}
        diff.update({key: "" for key, value in previous.items() if key not in wanted and value not in ("", None, [])})
        if diff:
            changes["characteristics"] = diff
        else:
            changes.pop("characteristics", None)
    if changes.keys() & set(ORDER_FIELDS):
        changes.update({key: expected[key] for key in ORDER_FIELDS if key in expected})
    return changes


def initial_price(source, percent):
    try:
        rrc = Decimal(str(source.get("price_old")))
        price = (rrc * Decimal(str(percent)) / 100).to_integral_value(rounding=ROUND_FLOOR)
        if price.is_finite() and price >= 1:
            return int(price)
    except (InvalidOperation, ValueError):
        pass
    return None


def encode_json(data):
    return json.dumps(data, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def retry_seconds(message):
    retry = re.search(r"\bretry after\s+(\d+)\s+seconds?\b", str(message), re.IGNORECASE)
    return int(retry[1]) if retry else 0


@dataclass
class Plan:
    source: dict
    destination: dict | None
    update: dict
    images: list[str]
    banner_source: str
    photo_signature: str
    pending: list[str]
    price_pending: bool


def product_images(source, promotion):
    images = source.get("images") or (source.get("gallery_common") or [])[:1]
    if not isinstance(images, list) or not all(isinstance(link, str) for link in images):
        return [], ""
    image = images[0] if images else ""
    if promotion:
        promo_url = promotion.get("promo_on_site")
        original = (promotion.get("baseline") or {}).get("original_links") or []
        if promo_url and promo_url == image:
            image = next((link for link in images if link != promo_url), "")
        elif not promo_url and original:
            image = original[0]
    return images, image


def index_catalog(products):
    index = {row["article"].upper(): row for row in products if row.get("article")}
    if len(index) != len(products):
        raise CatalogError("У каталозі є відсутні або дубльовані внутрішні артикули.")
    return index


def matches_article(product, article):
    return not article or article in (product["article"].upper(), str(product.get("article_for_display") or "").upper())


def packaging_updates(products, only=None):
    updates = []
    for product in products:
        if not matches_article(product, only):
            continue
        existing = pack_value(product).strip().casefold()
        if not existing:
            expected = DAMAGED if is_damaged(product) else INTACT
        elif existing == LEGACY_INTACT.casefold() and not is_damaged(product):
            expected = INTACT
        else:
            continue
        updates.append({"article": product["article"], PACKAGING: expected})
    return updates


def plan_catalog(products, options, ledger, only=None, promotion_galleries=None):
    index = index_catalog(products)
    groups = Counter(
        str(row.get("parent_article") or "").upper()
        for row in products
        if row.get("parent_article") and row["parent_article"].upper() != row["article"].upper()
        and not row["article"].upper().endswith(SUFFIX)
    )
    excluded = {part.strip().upper() for part in options["exclusions"].splitlines() if part.strip()}
    promotion_galleries = promotion_galleries or {}
    results, skipped = [], []
    for key, source in index.items():
        display = str(source.get("article_for_display") or "").upper()
        if not matches_article(source, only):
            continue
        if is_damaged(source):
            continue
        article = source["article"]
        parent = str(source.get("parent_article") or article).upper()
        child = index.get(key + SUFFIX)
        previous = ledger.get(key, {})
        skip = None
        if key in excluded or display in excluded:
            skip = "Виняток у налаштуваннях"
        elif parent != key or groups[key]:
            skip = "Існуюча група модифікацій: ручна обробка"
        elif child and str(child.get("parent_article") or "").upper() != key:
            skip = "Артикул BOX-DMG вже існує в іншій групі"
        elif PACKAGING not in source:
            skip = "У шаблоні немає параметра «Стан упаковки»"
        elif pack_value(source).strip().casefold() not in {"", INTACT.casefold(), LEGACY_INTACT.casefold()}:
            skip = "Задано інший стан упаковки"
        elif not child and (not source.get("title") or not source.get("parent")):
            skip = "Немає назви або розділу"
        if skip:
            skipped.append({"article": article, "reason": skip})
            continue

        images, banner_source = product_images(source, promotion_galleries.get(key))
        price = initial_price(source, options["percent"])
        assign_price = not child or (previous.get("price_pending") and
                                     child.get("price") in (None, "", 0, "0", "0.00"))
        price_pending = bool(assign_price and price is None)
        pending = []
        if price_pending:
            pending.append("Немає РРЦ для стартової ціни")
        if not banner_source:
            pending.append("Немає доступного списку фотографій")

        update = changes_between(source, child) if child else {
            key: value for key, value in content(source).items() if value != "" or key in LOCALIZED
        }
        if not child:
            update.update(parent_article=article, display_in_showcase=options["display"] and not pending)
            if source.get("article_for_display"):
                update["article_for_display"] = source["article_for_display"]
            if options["inventory_mode"] == "presence":
                update["presence"] = options["absence"]
            # With stock accounting enabled, new items have zero by default.
        if assign_price and price is not None:
            update["price"] = price
        if not child or child.get("wholesale_prices"):
            update["wholesale_prices"] = []
        if child and "price_levels" in update:
            update.update(price_delta(source, child))
        if not child or pack_value(child) != DAMAGED:
            update[PACKAGING] = DAMAGED

        for field in GALLERIES:
            wanted = source.get(field) or []
            actual = (child.get(field) or []) if child else []
            if (child or field == "gallery_360") and actual != wanted:
                if previous.get(field) != {"source": wanted, "copy": actual}:
                    update[field] = {"links": wanted, "override": True} if wanted else {"removeAll": True}

        signature = hashlib.sha256(encode_json([VERSION, banner_source, images])).hexdigest()
        refresh = banner_source and (not child or previous.get("signature") != signature
                                     or child.get("images") != previous.get("gallery"))
        if not images and source.get("images") == [] and child and len(child.get("images") or []) > 1:
            update["images"] = {"links": child["images"][:1], "override": True}
        if update or refresh or pending:
            results.append(Plan(source, child, {"article": article + SUFFIX, **update},
                                images if refresh else [], banner_source, signature, pending, price_pending))
    return results, skipped


def availability(product):
    return text_value(product.get("presence")) or "Статус не задано"


def copy_coverage(products, article):
    by_article = {row["article"].upper(): row for row in products}
    groups = {}
    for key, source in by_article.items():
        if is_damaged(source) or not matches_article(source, article):
            continue
        label = availability(source)
        group = groups.setdefault(label, {"availability": label, "sources": 0, "linked": 0})
        group["sources"] += 1
        child = by_article.get(key + SUFFIX)
        if child and str(child.get("parent_article") or "").upper() == key:
            group["linked"] += 1
    return groups


class Horoshop:
    def __init__(self, tracker_config, on_rate_limit=None):
        credentials = tracker_config["horoshop"]
        self.base = credentials["domain"].rstrip("/")
        if self.base != "https://attoys.com.ua":
            raise CatalogError("Підтримується лише каталог ATTOYS.")
        self.credentials = {key: credentials[key] for key in ("login", "password")}
        self.session = requests.Session()
        hub = tracker_config.get("export_hub") or {}
        self.export_hub = str(hub.get("url") or EXPORT_HUB_URL).rstrip("/")
        self.token = None
        self.last_request = 0.0
        self.on_rate_limit = on_rate_limit

    def await_quota(self, delay):
        if self.on_rate_limit:
            self.on_rate_limit(delay)
        sleep(delay)
        if self.on_rate_limit:
            self.on_rate_limit(0)

    def snapshot(self):
        return self._hub_snapshot("full", "BOX-DAMAGE")

    def price_snapshot(self):
        fields = ("article", "article_for_display", *PRICE_FIELDS)
        rows, meta = self._hub_snapshot("light", "BOX-DAMAGE:prices", fields)
        if any(not set(PRICE_FIELDS).issubset(row) for row in rows):
            raise CatalogError("У знімку ExportHub бракує цінових полів.")
        return rows, meta["exported_at"]

    def _hub_snapshot(self, export_type, client, fields=()):
        params = {"type": export_type, "client": client}
        if fields:
            params["fields"] = ",".join(fields)
        unavailable = f"Очікуємо готовий знімок ExportHub ({export_type}) віком до години."
        try:
            status = self.session.get(f"{self.export_hub}/api/status", timeout=10, allow_redirects=False)
            status.raise_for_status()
            current = status.json().get("snapshots", {}).get(export_type, {})
            age = current.get("age_seconds")
            if not current.get("available") or not isinstance(age, (float, int)) or age > EXPORT_HUB_MAX_AGE:
                raise SnapshotUnavailable(unavailable)
            response = self.session.get(f"{self.export_hub}/api/catalog/cached", params=params,
                                        timeout=(5, 240), allow_redirects=False)
            if response.status_code == 503:
                raise SnapshotUnavailable(unavailable)
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as error:
            raise SnapshotUnavailable(f"ExportHub тимчасово недоступний ({export_type}).") from error
        meta = payload.get("meta") or {}
        products = payload.get("products")
        age = meta.get("age_seconds")
        exported_at = meta.get("effective_exported_at")
        if (payload.get("status") != "OK" or meta.get("export_type_served") not in {export_type, "full"}
                or not meta.get("cache_hit") or meta.get("stale")
                or not isinstance(age, (float, int)) or age > EXPORT_HUB_MAX_AGE
                or not exported_at or not isinstance(products, list) or not products
                or meta.get("products_count", len(products)) != len(products)):
            raise SnapshotUnavailable(unavailable)
        return products, {"exported_at": exported_at, "cache_hit": True}

    def _post(self, method, data):
        payload = encode_json(data)
        while True:
            sleep(max(0, 1.25 - (monotonic() - self.last_request)))
            self.last_request = monotonic()
            reply = self.session.post(f"{self.base}/api/{method}/", data=payload,
                                      headers={"Content-Type": "application/json"}, timeout=(8, 85),
                                      allow_redirects=False)
            if reply.status_code != 429:
                reply.raise_for_status()
            try:
                response = reply.json()
            except ValueError:
                if reply.status_code != 429:
                    raise
                response = {}
            detail = response.get("response")
            api_limit = (response.get("status") == "HTTP_ERROR" and isinstance(detail, dict)
                         and str(detail.get("code")) == "429")
            if reply.status_code != 429 and not api_limit:
                return response
            header = reply.headers.get("Retry-After", "")
            message = detail.get("message", "") if isinstance(detail, dict) else ""
            requested = max(int(header) if header.isdecimal() else 0, retry_seconds(message))
            self.await_quota((requested or 60) + 2)

    def call(self, method, data):
        for _ in range(2):
            if not self.token:
                auth = self._post("auth", self.credentials)
                self.token = (auth.get("response") or {}).get("token")
                if not self.token:
                    raise CatalogError("Не вдалося авторизувати запит до Хорошопу.")
            response = self._post(method, {"token": self.token, **data})
            status = response.get("status")
            if status != "UNAUTHORIZED":
                break
            self.token = None
        if status not in {"OK", "WARNING", "EMPTY"}:
            detail = response.get("response")
            message = detail.get("message") if isinstance(detail, dict) else None
            raise CatalogError(f"Хорошоп повернув статус {status} для {method}."
                               + (f" {message}" if message else ""))
        return response.get("response") or {}

    def catalog(self, articles, *, fields=None):
        if not articles:
            return []
        result = []
        limit = 500
        offset = 0
        while True:
            params = {"limit": limit, "offset": offset, "expr": {"article": articles}}
            if fields:
                params["includedParams"] = list(fields)
            data = self.call("catalog/export", params)
            rows = data.get("products", [])
            if not isinstance(rows, list):
                raise CatalogError("Некоректний експорт товарів.")
            result.extend(rows)
            if len(rows) < limit:
                return result
            offset += limit

    def update(self, rows):
        batch = []
        batch_size = 0
        for row in rows:
            size = len(encode_json(row)) + 1
            if batch and batch_size + size > IMPORT_BATCH_BYTES:
                self.call("catalog/import", {"products": batch})
                batch = []
                batch_size = 0
            batch.append(row)
            batch_size += size
        if batch:
            self.call("catalog/import", {"products": batch})


class PhotoStore:
    def __init__(self, config, domain):
        self.directory = Path(config["photo_directory"])
        self.base = config["photo_base_url"].rstrip("/")
        self.domain = urlsplit(domain).hostname

    def download(self, source):
        url = urlsplit(source)
        if url.scheme != "https" or url.hostname != self.domain or url.username:
            raise CatalogError("Джерело першого фото поза доменом ATTOYS.")
        with requests.get(source, timeout=(5, 20), stream=True, allow_redirects=False) as response:
            if response.status_code != 200:
                raise CatalogError(f"Джерело фото повернуло HTTP {response.status_code}.")
            content = bytearray()
            for chunk in response.iter_content(64 * 1024):
                content.extend(chunk)
                if len(content) > 8 * 1024 * 1024:
                    raise CatalogError("Джерело фото перевищує 8 МБ.")
        return bytes(content)

    @staticmethod
    def fingerprint(data):
        with Image.open(BytesIO(data)) as image:
            return ImageOps.exif_transpose(image).convert("RGB").resize((20, 20), Image.Resampling.LANCZOS).tobytes()

    @lru_cache(maxsize=512)
    def remote_fingerprint(self, link):
        return self.fingerprint(self.download(link))

    @lru_cache(maxsize=512)
    def remote_digest(self, link):
        return hashlib.sha256(self.download(link)).digest()

    def matches(self, expected, observed):
        if len(expected) != len(observed):
            return False
        for wanted, actual in zip(expected, observed, strict=True):
            if wanted == actual:
                continue
            if isinstance(wanted, Path):
                target = self.fingerprint(wanted.read_bytes())
            elif isinstance(wanted, bytes):
                target = self.fingerprint(wanted)
            else:
                target = self.remote_fingerprint(wanted)
            current = self.remote_fingerprint(actual)
            if sum(abs(a - b) for a, b in zip(target, current, strict=True)) > len(target) * 8:
                return False
        return True

    def gallery_status(self, expected, observed, *, keep_first=False):
        if self.matches(expected, observed):
            return "ok"
        if not observed or len(observed) >= len(expected):
            return "error"
        prefix = 1 if keep_first else 0
        unique = list(expected[:prefix])
        digests = set()
        for link in expected[prefix:]:
            digest = self.remote_digest(link)
            if digest not in digests:
                unique.append(link)
                digests.add(digest)
        return "optimized" if self.matches(unique, observed) else "error"

    def publish(self, name, data):
        self.directory.mkdir(parents=True, exist_ok=True)
        path = self.directory / name
        temp = path.with_suffix(".tmp")
        temp.write_bytes(data)
        temp.replace(path)
        link = f"{self.base}/{quote(name)}"
        try:
            with requests.get(link, timeout=(5, 15), allow_redirects=False) as response:
                if response.status_code != 200 or response.content != data:
                    raise CatalogError("Публічна копія фото ще недоступна.")
        except (CatalogError, requests.RequestException):
            path.unlink(missing_ok=True)
            raise
        return path, link

    def banner(self, plan):
        return render_banner(self.download(plan.banner_source))

    def stage(self, plan, data=None):
        if data is None:
            data = self.banner(plan)
        # An underscore keeps these temporary images out of the main photo feed.
        prefix = hashlib.sha256(plan.update["article"].encode()).hexdigest()[:24]
        path, link = self.publish(f"{prefix}_{plan.photo_signature[:24]}.jpg", data)
        return path, {"links": [link, *plan.images[1:]], "override": True}

    def stage_gallery_jpegs(self, plan, links):
        updated = list(links)
        staged = []
        try:
            for position, source in enumerate(plan.images[1:], start=1):
                data = self.download(source)
                if not data.startswith(b"\xff\xd8"):
                    continue
                # The importer merges identical files. A unique JPEG comment preserves every pixel.
                token = hashlib.sha256(
                    encode_json([plan.update["article"], plan.photo_signature, position])
                ).hexdigest()[:32]
                comment = f"ATTOYS gallery {token}".encode("ascii")
                marker = b"\xff\xfe" + (len(comment) + 2).to_bytes(2, "big") + comment
                path, updated[position] = self.publish(f"gallery_{token}.jpg", data[:2] + marker + data[2:])
                staged.append(path)
        except (CatalogError, OSError, ValueError, requests.RequestException):
            for path in staged:
                path.unlink(missing_ok=True)
            raise
        return staged, {"links": updated, "override": True}


def linked_prices(index, key):
    original, child = index.get(key), index.get(key + SUFFIX)
    if original and child and str(child.get("parent_article") or "").upper() == key:
        return original, child
    return None


def gift_articles(product):
    gifts = product.get("gifts") or product.get("bind_gifts") or []
    if isinstance(gifts, str):
        gifts = gifts.split(";")
    if not isinstance(gifts, (tuple, list)):
        return ()
    articles = (gift.get("article") if isinstance(gift, dict) else gift for gift in gifts)
    return tuple(dict.fromkeys(article.strip() for article in articles if isinstance(article, str) and article.strip()))


def has_gift(product):
    return any(product.get(field) for field in GIFT_FIELDS)


def positive_price(value):
    try:
        price = Decimal(str(value))
    except InvalidOperation:
        return None
    return price if price.is_finite() and price > 0 else None


@dataclass(frozen=True)
class GiftPrice:
    base: Decimal | None = None
    surcharge: Decimal = Decimal(0)
    detail: str = ""

    @property
    def target(self):
        if self.base is None or not self.surcharge:
            return self.base
        return (self.base + self.surcharge).to_integral_value(rounding=ROUND_FLOOR)


def gift_quote(child, catalog, percent, saved_base):
    base = positive_price(saved_base if saved_base is not None else child.get("price"))
    if not has_gift(child) or not percent:
        return GiftPrice(base if saved_base is not None else None)
    if base is None:
        return GiftPrice(detail="Бракує базової роздрібної ціни копії.")
    articles = gift_articles(child)
    if not articles or child.get("bind_gifts_categories"):
        return GiftPrice(detail="Подарунок із розділу. Для розрахунку потрібні конкретні артикули подарунків.")
    prices = {article: positive_price(catalog.get(article.upper(), {}).get("price_old")) for article in articles}
    missing = [article for article, price in prices.items() if price is None]
    if missing:
        return GiftPrice(detail="У каталозі бракує РРЦ подарунків: " + ", ".join(missing))
    highest = max(prices.values())
    surcharge = highest * Decimal(str(percent)) / 100
    return GiftPrice(base, surcharge)


def reconcile_gift_prices(shop, index, options, ledger, *, apply, only, skipped, save):
    percent = options["gift_percent"]
    results = {}
    candidates = []
    for key, original in index.items():
        if is_damaged(original) or key in skipped or not matches_article(original, only):
            continue
        pair = linked_prices(index, key)
        if not pair:
            continue
        child = pair[1]
        saved = ledger.get(key, {}).get(GIFT_BASE)
        if not (has_gift(child) or saved is not None or only):
            continue
        quote = gift_quote(child, index, percent, saved)
        current = positive_price(child.get("price"))
        needs_write = quote.target is not None and (quote.target != current or (saved is not None and not quote.surcharge))
        if apply and (only or quote.detail or needs_write):
            candidates.append((key, child))
            continue
        if quote.detail:
            results[key] = {"status": "pending", "detail": quote.detail}
        elif quote.target is not None:
            status = "ok" if quote.target == current else "check"
            results[key] = {"status": status, "detail": gift_price_detail(quote)}

    for offset in range(0, len(candidates), 150):
        batch = candidates[offset:offset + 150]
        refs = {article.upper(): article for _, child in batch for article in gift_articles(child)} if percent else {}
        requested = {child["article"].upper(): child["article"] for _, child in batch}
        requested.update({key: index.get(key, {}).get("article", article) for key, article in refs.items()})
        live = index_catalog(shop.catalog(list(requested.values()), fields=("parent_article", "price", "price_old", *GIFT_FIELDS)))
        if percent:
            missing = {article.upper(): article for _, child in batch
                       for article in gift_articles(live.get(child["article"].upper(), {}))
                       if article.upper() not in requested}
            if missing:
                live.update(index_catalog(shop.catalog([index.get(key, {}).get("article", article)
                                                        for key, article in missing.items()], fields=("price_old",))))
        updates = []
        expected = {}
        for key, snapshot_child in batch:
            child = live.get(snapshot_child["article"].upper())
            if not child or str(child.get("parent_article") or "").upper() != key:
                results[key] = {"status": "error", "detail": "Хорошоп не підтвердив зв’язок копії з оригіналом."}
                continue
            if not any(field in child for field in GIFT_FIELDS):
                results[key] = {"status": "error", "detail": "Хорошоп не повернув дані про подарунки копії."}
                continue
            saved = ledger.get(key, {}).get(GIFT_BASE)
            quote = gift_quote(child, live, percent, saved)
            if quote.detail:
                results[key] = {"status": "pending", "detail": quote.detail}
            elif quote.target is not None:
                # Persist the pre-promotion price before an import that could succeed without a reply.
                if quote.surcharge and saved is None:
                    ledger.setdefault(key, {})[GIFT_BASE] = str(quote.base)
                if quote.target != positive_price(child.get("price")):
                    price = int(quote.target) if quote.surcharge else float(quote.target)
                    updates.append({"article": child["article"], "price": price})
                    expected[key] = (child["article"].upper(), quote)
                else:
                    if not quote.surcharge:
                        ledger.get(key, {}).pop(GIFT_BASE, None)
                    results[key] = {"status": "ok", "detail": gift_price_detail(quote)}
            index[child["article"].upper()] = {**snapshot_child, **child}
        if updates:
            if save:
                save()
            shop.update(updates)
            checked = index_catalog(shop.catalog([row["article"] for row in updates], fields=("parent_article", "price")))
            for key, (article, quote) in expected.items():
                observed = checked.get(article, {})
                if (str(observed.get("parent_article") or "").upper() != key
                        or positive_price(observed.get("price")) != quote.target):
                    results[key] = {"status": "error", "detail": "Хорошоп не підтвердив роздрібну ціну копії."}
                    continue
                if not quote.surcharge:
                    ledger[key].pop(GIFT_BASE, None)
                index[article]["price"] = observed["price"]
                results[key] = {"status": "updated", "detail": gift_price_detail(quote)}
        if save:
            save()
    return results


def gift_price_detail(quote):
    if quote.surcharge:
        return (f"Ціна з подарунком: {quote.base:.2f} + {quote.surcharge.normalize():f} → "
                f"{quote.target:.0f} грн після округлення вниз.")
    return f"Базова ціна без надбавки: {quote.base:.2f} грн."


def sync_prices(shop, products, exclusions=""):
    index = index_catalog(products)
    excluded = {part.strip().upper() for part in exclusions.splitlines() if part.strip()}
    keys = []
    for key, original in index.items():
        if (key.endswith(SUFFIX) or key in excluded
                or str(original.get("article_for_display") or "").upper() in excluded):
            continue
        pair = linked_prices(index, key)
        if pair and price_delta(*pair):
            keys.append(key)
    report = {"candidates": len(keys), "updated": 0, "errors": []}
    for offset in range(0, len(keys), 100):
        batch = keys[offset:offset + 100]
        articles = [index[key + suffix]["article"] for key in batch for suffix in ("", SUFFIX)]
        live = index_catalog(shop.catalog(articles, fields=PRICE_FIELDS))
        updates = []
        changed = []
        for key in batch:
            pair = linked_prices(live, key)
            if not pair:
                report["errors"].append(index[key + SUFFIX]["article"])
                continue
            delta = price_delta(*pair)
            if delta:
                updates.append({"article": pair[1]["article"], **delta})
                changed.append(key)
        if updates:
            shop.update(updates)
            readback = [live[key + suffix]["article"] for key in changed for suffix in ("", SUFFIX)]
            checked = index_catalog(shop.catalog(readback, fields=PRICE_FIELDS))
            for key in changed:
                pair = linked_prices(checked, key)
                if pair and not price_delta(*pair):
                    report["updated"] += 1
                else:
                    report["errors"].append(index[key + SUFFIX]["article"])
    return report


def result_rows(products, only, plans, exclusions, ledger, report, confirmed, gifts):
    index = index_catalog(products)
    by_source = {plan.source["article"].upper(): plan for plan in plans}
    skipped = {item["article"].upper(): item["reason"] for item in exclusions}
    reasons = {}
    for item in report["errors"]:
        reasons.setdefault(item["article"].upper(), []).append(item)
    rows = []
    for key, original in index.items():
        if is_damaged(original) or not matches_article(original, only):
            continue
        article = original["article"] + SUFFIX
        child = index.get(article.upper(), {})
        plan = by_source.get(key)
        record = ledger.get(key, {})
        failures = reasons.get(article.upper(), []) + reasons.get(key, [])
        fields = set(plan.update) - {"article"} if plan else set()
        if plan and plan.images:
            fields.add("images")
        fields.update(field for item in failures for field in item.get("fields", []))
        expected_photo = plan.banner_source if plan else product_images(original, None)[1]
        photo = record.get("photo_status", "ok")
        if "optimized" in (record.get("gallery_statuses") or {}).values():
            photo = "optimized"
        if fields.intersection(GALLERIES) and not report["apply"]:
            photo = "check"
        if not expected_photo:
            photo = "missing"
        elif plan and plan.images and (not report["apply"] or record.get("signature") != plan.photo_signature):
            photo = "check"
        if any(set(item.get("fields", [])) & {"images", *GALLERIES} for item in failures):
            photo = "error"
        pending = list(plan.pending) if plan else []
        gift = gifts.get(key, {})
        gift_status = gift.get("status")
        if has_gift(child) or gift_status:
            fields.add("gifts")
        if gift_status in {"check", "error", "updated"}:
            fields.add("price")
        if gift_status == "pending":
            pending.append(gift["detail"])
        if any(value for name, value in child.items() if clean_key(name) in SET_KEYS):
            fields.add("product_sets")
            pending.append("Зв’язок із комплектом потрібно звірити в Хорошопі.")
        if key in skipped:
            status, detail = "skipped", [skipped[key]]
            photo = "check"
        elif failures:
            status, detail = "error", [item["reason"] for item in failures] + pending
        elif key + SUFFIX not in index and article.upper() not in confirmed:
            status, detail = "missing", pending
        elif pending:
            status, detail = "pending", pending
        elif gift_status == "updated" or article.upper() in confirmed:
            status, detail = "updated", []
        elif fields - {"gifts"} or gift_status == "check":
            status, detail = "check", []
        else:
            status, detail = "ok", []
        if gift_status in {"ok", "check", "updated"}:
            detail.append(gift["detail"])
        rows.append({"article": article, "source": original["article"], "sku": original.get("article_for_display"),
                     "title": text_value(original.get("title")), "availability": availability(original),
                     "status": status, "photo": photo, "fields": sorted(fields), "detail": " · ".join(detail)})
    return rows


def run_sync(catalog, photos, options, ledger, *, apply=False, only=None, progress=None, promotion_galleries=None,
             sets_check=None):
    if apply and options["approved_banner"] != VERSION:
        raise CatalogError("Спочатку погодьте поточний вигляд плашки.")
    products, snapshot = catalog.snapshot()
    by_article = index_catalog(products)
    if apply and snapshot["cache_hit"]:
        # A copy created after the shared snapshot must retain its independent fields.
        missing = [row["article"] + SUFFIX for key, row in by_article.items()
                   if key + SUFFIX not in by_article and not is_damaged(row) and matches_article(row, only)]
        for offset in range(0, len(missing), 250):
            found = catalog.catalog(missing[offset:offset + 250], fields=["article"])
            if found:
                recent = catalog.catalog([row["article"] for row in found])
                products.extend(recent)
        by_article = index_catalog(products)
    packaging = packaging_updates(products, only)
    coverage = copy_coverage(products, only)

    def included_copy(article):
        key = article.upper()
        return not only or key == only or any(matches_article(by_article[item], only)
                                               for item in (key, key.removesuffix(SUFFIX)) if item in by_article)

    report = {
        "catalog_size": len(products), "create": 0, "update": 0,
        "skipped": 0, "verified": 0, "errors": [], "apply": apply,
        "packaging": {"planned": len(packaging), "verified": 0, "failed": 0},
        "snapshot": snapshot,
        "coverage": sorted(coverage.values(), key=lambda row: row["availability"]),
        "promotions": {
            "gift_copies": sum(1 for row in products if row["article"].upper().endswith(SUFFIX)
                               and included_copy(row["article"])
                               and any(row.get(field) for field in GIFT_FIELDS)),
            "sets": sets_check,
        },
    }
    if sets_check:
        report["errors"].extend(
            {"article": article, "fields": ["product_sets"],
             "reason": "Копія є у складі комплекту " + ", ".join(set_articles)}
            for article, set_articles in sets_check["copies"].items()
            if included_copy(article)
        )
    unconfirmed = set()
    if apply:
        if progress:
            progress(report, ledger)
        for offset in range(0, len(packaging), 200):
            updates = packaging[offset:offset + 200]
            catalog.update(updates)
            observed = {row["article"].upper(): row for row in catalog.catalog(
                [row["article"] for row in updates], fields=[PACKAGING])}
            for row in updates:
                key = row["article"].upper()
                actual = observed.get(key, {})
                if pack_value(actual).strip().casefold() == row[PACKAGING].casefold():
                    by_article[key][PACKAGING] = actual[PACKAGING]
                    report["packaging"]["verified"] += 1
                else:
                    unconfirmed.add(key)
                    report["packaging"]["failed"] += 1
                    report["errors"].append({"article": row["article"], "fields": [PACKAGING],
                                             "reason": f"Хорошоп не підтвердив стан упаковки «{row[PACKAGING]}»"})
            if progress:
                progress(report, ledger)

    candidates, exclusions = plan_catalog(products, options, ledger, only, promotion_galleries)
    plans = [plan for plan in candidates if plan.source["article"].upper() not in unconfirmed
             and (len(plan.update) > 1 or plan.images)]
    report.update({
        "create": sum(plan.destination is None for plan in plans),
        "update": sum(plan.destination is not None for plan in plans),
        "skipped": len(exclusions),
        "examples": [{"article": plan.update["article"], "create": plan.destination is None,
                      "price": plan.update.get("price"), "fields": sorted(plan.update)}
                     for plan in plans[:40]],
        "exclusions": exclusions[:80],
        "pending": [{"article": plan.update["article"], "reason": "; ".join(plan.pending)}
                    for plan in candidates if plan.pending],
    })
    confirmed = set()
    skipped = unconfirmed | {item["article"].upper() for item in exclusions}
    gift_index = by_article.copy()

    def gift_prices(write):
        save = (lambda: progress(report, ledger)) if progress else None
        result = reconcile_gift_prices(catalog, gift_index, options, ledger, apply=write, only=only,
                                       skipped=skipped, save=save)
        report["gift_prices"] = dict(Counter(value["status"] for value in result.values()))
        report["errors"].extend({"article": gift_index[key + SUFFIX]["article"], "fields": ["price", "gifts"],
                                 "reason": result[key]["detail"]} for key in result if result[key]["status"] == "error")
        return result

    if not apply:
        gifts = gift_prices(False)
        report["rows"] = result_rows(products, only, candidates, exclusions, ledger, report, confirmed, gifts)
        return report
    if progress:
        gifts = gift_prices(False)
        overview = {**report, "rows": result_rows(products, only, candidates, exclusions, ledger,
                                                  {**report, "apply": False}, confirmed, gifts)}
        progress(overview, ledger)

    def prepare(plan):
        entry = dict(plan.update)
        try:
            staged = None
            if plan.images:
                banner = photos.banner(plan)
                if plan.destination and plan.destination.get("images"):
                    try:
                        status = photos.gallery_status([banner, *plan.images[1:]], plan.destination["images"],
                                                       keep_first=True)
                    except (CatalogError, OSError, ValueError, requests.RequestException):
                        status = "error"
                    if status in {"ok", "optimized"}:
                        return plan, entry, None, status, None
                staged, entry["images"] = photos.stage(plan, banner)
            return plan, entry, staged, None, None
        except (CatalogError, OSError, ValueError, requests.RequestException) as error:
            return plan, entry, None, None, str(error)

    for offset in range(0, len(plans), 25):
        batch = plans[offset:offset + 25]
        prepared = []
        photo_failures = set()
        with ThreadPoolExecutor(max_workers=4) as executor:
            for plan, entry, staged, photo_status, error in executor.map(prepare, batch):
                if photo_status:
                    record = ledger.setdefault(plan.source["article"].upper(), {})
                    record.update(signature=plan.photo_signature, gallery=plan.destination["images"],
                                  photo_status=photo_status)
                    record.pop("first", None)
                    if len(entry) == 1:
                        confirmed.add(entry["article"].upper())
                        report["verified"] += 1
                        continue
                if error is not None:
                    photo_failures.add(entry["article"])
                    report["errors"].append({"article": entry["article"], "fields": ["images"],
                                             "reason": f"Перше фото. {error}"})
                if error is None or len(entry) > 1:
                    prepared.append((plan, entry, staged))
        if not prepared:
            if progress:
                progress(report, ledger)
            continue

        priced = {entry["article"]: (plan, entry) for plan, entry, _ in prepared
                  if MIRRORED_PRICE_FIELDS & entry.keys() or "price" in entry}
        if priced:
            pricing_articles = [plan.source["article"] for plan, _ in priced.values()]
            pricing_articles.extend(article for article, (plan, _) in priced.items() if plan.destination)
            live_prices = index_catalog(catalog.catalog(pricing_articles, fields=(*PRICE_FIELDS, "price")))
            rejected = set()
            for plan, entry in priced.values():
                key = plan.source["article"].upper()
                latest = live_prices.get(key)
                pair = linked_prices(live_prices, key)
                if not latest or (plan.destination and not pair):
                    rejected.add(entry["article"])
                    report["errors"].append({"article": entry["article"],
                                             "reason": "Точкова перевірка не підтвердила оригінал або зв’язок копії"})
                    continue
                for field in MIRRORED_PRICE_FIELDS:
                    entry.pop(field, None)
                    plan.source[field] = latest.get(field)
                if pair:
                    entry.update(price_delta(*pair))
                else:
                    fields = content(latest)
                    entry.update({field: fields[field] for field in MIRRORED_PRICE_FIELDS})
                if "price" in entry or plan.destination is None:
                    if pair and Decimal(str(pair[1].get("price") or 0)) > 0:
                        entry.pop("price", None)
                        ledger.get(key, {}).pop("price_pending", None)
                    else:
                        price = initial_price(latest, options["percent"])
                        plan.price_pending = price is None
                        if plan.price_pending:
                            entry.pop("price", None)
                            if plan.destination is None:
                                entry["display_in_showcase"] = False
                        else:
                            entry["price"] = price
            for _, entry, staged in prepared:
                if staged and entry["article"] in rejected:
                    staged.unlink(missing_ok=True)
            prepared = [item for item in prepared if item[1]["article"] not in rejected]

        ranked = [(plan, entry) for plan, entry, _ in prepared if "popularity" in entry]
        if ranked:
            live_ranks = index_catalog(catalog.catalog([plan.source["article"] for plan, _ in ranked],
                                                       fields=["popularity"]))
            for plan, entry in ranked:
                rank = live_ranks.get(plan.source["article"].upper(), {}).get("popularity")
                if rank is None:
                    entry.pop("popularity")
                    report["errors"].append({"article": entry["article"], "fields": ["popularity"],
                                             "reason": "Хорошоп не повернув популярність оригіналу"})
                else:
                    entry["popularity"] = plan.source["popularity"] = rank

        entries = [entry for _, entry, _ in prepared if len(entry) > 1]
        if entries:
            catalog.update(entries)
        verified = {row["article"].upper(): row for row in catalog.catalog(
            [entry["article"] for _, entry, _ in prepared])}

        rank_checks = [(plan, entry, verified[entry["article"].upper()]) for plan, entry, _ in prepared
                       if entry["article"].upper() in verified and "popularity" in plan.source
                       and plan.source["popularity"] != verified[entry["article"].upper()].get("popularity")]
        if rank_checks:
            latest = index_catalog(catalog.catalog([plan.source["article"] for plan, _, _ in rank_checks],
                                                   fields=["popularity"]))
            rank_updates = []
            for plan, entry, observed in rank_checks:
                rank = latest.get(plan.source["article"].upper(), {}).get("popularity")
                if rank is None:
                    continue
                plan.source["popularity"] = rank
                if rank != observed.get("popularity"):
                    rank_updates.append({"article": entry["article"], "popularity": rank})
            if rank_updates:
                catalog.update(rank_updates)
                for row in catalog.catalog([item["article"] for item in rank_updates], fields=["popularity"]):
                    if row["article"].upper() in verified and "popularity" in row:
                        verified[row["article"].upper()]["popularity"] = row["popularity"]

        def verify_media(item):
            plan, entry, staged = item
            actual = verified.get(entry["article"].upper())
            if not actual:
                return {}
            expected = {field: entry[field].get("links", []) for field in GALLERIES if field in entry}
            if plan.destination is None and "gallery_common" not in expected:
                expected["gallery_common"] = plan.source.get("gallery_common") or []
            if staged:
                expected["images"] = [staged, *plan.images[1:]]
            elif "images" in entry:
                expected["images"] = entry["images"].get("links", [])
            statuses = {}
            for field, links in expected.items():
                try:
                    statuses[field] = photos.gallery_status(links, actual.get(field) or [], keep_first=field == "images")
                except (CatalogError, OSError, ValueError, requests.RequestException):
                    statuses[field] = "error"
            return statuses

        with ThreadPoolExecutor(max_workers=4) as executor:
            media_statuses = list(executor.map(verify_media, prepared))
        retry = [item for item, statuses in zip(prepared, media_statuses, strict=True)
                 if item[2] and statuses.get("images") == "error"]
        if retry:
            replacements = []
            retry_entries = []
            try:
                for plan, entry, _ in retry:
                    try:
                        files, gallery = photos.stage_gallery_jpegs(plan, entry["images"]["links"])
                    except (CatalogError, OSError, ValueError, requests.RequestException):
                        continue
                    if files:
                        replacements.extend(files)
                        retry_entries.append({"article": entry["article"], "images": gallery})
                if retry_entries:
                    catalog.update(retry_entries)
                    verified.update(index_catalog(catalog.catalog([row["article"] for row in retry_entries])))
                    with ThreadPoolExecutor(max_workers=4) as executor:
                        media_statuses = list(executor.map(verify_media, prepared))
            finally:
                for file in replacements:
                    file.unlink(missing_ok=True)
        for (plan, entry, staged), media in zip(prepared, media_statuses, strict=True):
            observed = verified.get(entry["article"].upper())
            linked = observed and (
                str(observed.get("parent_article") or "").upper() == plan.source["article"].upper()
            )
            if linked and plan.destination is None:
                coverage[availability(plan.source)]["linked"] += 1
            checks = linked and pack_value(observed) == DAMAGED
            key = plan.source["article"].upper()
            if linked:
                gift_index[entry["article"].upper()] = observed
                for field, status in media.items():
                    if status == "error":
                        continue
                    record = ledger.setdefault(key, {})
                    if field in GALLERIES:
                        links = entry.get(field, {}).get("links", plan.source.get(field) or [])
                        record[field] = {"source": links, "copy": observed.get(field) or []}
                        record.setdefault("gallery_statuses", {})[field] = status
                    elif staged:
                        record.update(signature=plan.photo_signature, gallery=observed["images"], photo_status=status)
                        record.pop("first", None)
            if staged:
                staged.unlink(missing_ok=True)
            if checks and "price" in entry:
                checks = positive_price(observed.get("price")) == positive_price(entry["price"])
            if checks and plan.destination is None:
                checks = str(observed.get("display_in_showcase")).lower() in (
                    {"1", "true"} if entry["display_in_showcase"] else {"0", "false"}
                )
                if options["inventory_mode"] == "presence":
                    checks = checks and text_value(observed.get("presence")) == options["absence"]
            differences = changes_between(plan.source, observed) if checks else {}
            differences.update({field: None for field, status in media.items() if status == "error"})
            if checks and observed.get("wholesale_prices"):
                differences["wholesale_prices"] = []
            checks = checks and not differences
            if not checks:
                reason = "Хорошоп не підтвердив усі поля копії"
                if differences:
                    reason += ": " + ", ".join(sorted(differences))
                report["errors"].append({"article": entry["article"], "reason": reason, "fields": sorted(differences)})
                continue
            if plan.price_pending:
                ledger.setdefault(key, {})["price_pending"] = True
            if "price" in entry and key in ledger:
                ledger[key].pop("price_pending", None)
            if entry["article"] not in photo_failures:
                confirmed.add(entry["article"].upper())
                report["verified"] += 1
        if progress:
            progress(report, ledger)
    gifts = gift_prices(True)
    report["rows"] = result_rows(products, only, candidates, exclusions, ledger, report, confirmed, gifts)
    return report
