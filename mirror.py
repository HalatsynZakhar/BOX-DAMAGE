"""Reconcile one separate damaged-box modification for each ungrouped product."""
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation, ROUND_FLOOR
import hashlib
import json
from pathlib import Path
import re
from time import monotonic, sleep
from urllib.parse import quote, urlsplit

import requests

from banner import VERSION, render_banner


SUFFIX = "-BOX-DMG"
PACKAGING = "stanUpakovki"
INTACT = "Нова упаковка"
LEGACY_INTACT = "Ціла упаковка"
DAMAGED = "Пошкоджена упаковка"
IMPORT_BATCH_BYTES = 110_000
LABELS = {"ua": DAMAGED, "ru": "Повреждённая упаковка"}
STOCK_KEYS = {"stock", "stockparent", "stockboxdmg", "availability", "quantity", "residues"}
CORE = (
    "title", "description", "short_description", "marketplace_description",
    "brand", "parent", "alt_parent", "adult", "uktzed", "condition", "gtin", "mpn",
    "color", "guarantee_shop", "guarantee_length", "h1_title", "seo_title",
    "seo_description", "seo_keywords", "icons", "accessories", "gifts",
)
LOCALIZED = {"title", "description", "short_description", "marketplace_description",
             "h1_title", "seo_title", "seo_description", "seo_keywords"}
SYSTEM = {
    *CORE, PACKAGING, "mod_title", "article", "parent_article", "article_for_display",
    "creation_time", "currency", "discount", "display_in_showcase", "characteristics",
    "bind_accessories", "bind_accessories_categories", "bind_gifts", "bind_gifts_categories",
    "countdown_description", "countdown_end_time", "export_to_marketplace", "images",
    "gallery_360", "gallery_common", "in_stock_for_prom", "installments_payment", "is_digital_product",
    "link", "monobank_installments_payment", "pumb_installments_payments", "supplier",
    "popularity", "pre_order_delivery_time", "presence", "slug", "checkbox_taxes", "vchasno_taxes",
    "minimal_order", "multiplicity",
}
# The API catalog also returns integration-specific operational fields.
DEFAULTS = {
    "percent": 50, "display": False, "absence": "Немає в наявності",
    "inventory_mode": "presence", "daily_hour": 3, "enabled": False,
    "approved_banner": "", "exclusions": "",
}


class CatalogError(RuntimeError):
    pass


def clean_key(value):
    return str(value).strip().lower().replace("_", "")


def text_value(value, language="ua"):
    if isinstance(value, dict):
        return text_value(value.get(language) or value.get("ua") or value.get("ru") or value.get("value"), language)
    return str(value or "")


def pack_value(product):
    return text_value(product.get(PACKAGING))


def is_damaged(product):
    return str(product.get("article") or "").upper().endswith(SUFFIX) or pack_value(product).casefold() == DAMAGED.casefold()


def is_operational(name):
    name = clean_key(name)
    return (name in STOCK_KEYS or "price" in name or not name.isascii() or name.startswith("novapost"))


def api_value(value):
    """Convert exported dictionary selections into values the import accepts."""
    if isinstance(value, dict):
        if "id" in value and "value" in value:
            return api_value(value["value"]) if value["value"] is not None else ""
        return {key: api_value(item) for key, item in value.items()}
    if isinstance(value, list):
        return [api_value(item) for item in value]
    return value


def content(product):
    out = {}
    for name, value in product.items():
        if name not in CORE and (name in SYSTEM or is_operational(name)):
            continue
        if value is None or (name == "brand" and not value):
            # Null selections export consistently as an empty value.
            if name not in LOCALIZED:
                continue
        if name in ("parent", "condition") and isinstance(value, dict) and value.get("id"):
            out[name] = {"id": value["id"]}
        elif name == "alt_parent" and isinstance(value, list):
            out[name] = [{"id": item["id"]} if isinstance(item, dict) and item.get("id") else api_value(item)
                         for item in value]
        else:
            out[name] = api_value(value if value is not None else "")
    if isinstance(product.get("characteristics"), dict):
        out["characteristics"] = {name: api_value(value) for name, value in product["characteristics"].items()
                                  if not is_operational(name)}
    return out


def changes_between(original, child):
    expected = content(original)
    current = content(child)
    changes = {key: value for key, value in expected.items() if current.get(key) != value}
    # Horoshop can reorder stickers and additional categories after import.
    def unordered(values):
        return Counter(json.dumps(value, sort_keys=True, ensure_ascii=False) for value in values)

    for field in ("icons", "alt_parent"):
        if field in changes and isinstance(expected[field], list) and isinstance(current.get(field), list):
            if unordered(expected[field]) == unordered(current[field]):
                del changes[field]
    if "characteristics" in expected:
        wanted = expected["characteristics"]
        previous = current.get("characteristics", {})
        diff = {key: value for key, value in wanted.items() if previous.get(key) != value}
        diff.update({key: "" for key, value in previous.items() if key not in wanted and value not in ("", None, [])})
        if diff:
            changes["characteristics"] = diff
        else:
            changes.pop("characteristics", None)
    return changes


def damaged_name(source):
    title = source.get("title")
    variant = source.get("mod_title")
    names = {}
    for lang, warning in LABELS.items():
        base = (variant.get(lang) if isinstance(variant, dict) else variant) or text_value(title, lang)
        names[lang] = f"{base} — {warning}" if base else warning
    return names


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


@dataclass
class Plan:
    source: dict
    destination: dict | None
    update: dict
    images: list[str]
    photo_signature: str
    pending: list[str]
    price_pending: bool


def product_images(source, promotion):
    images = source.get("images") or (source.get("gallery_common") or [])[:1]
    if promotion:
        promo_url = promotion.get("promo_on_site")
        if promo_url and promo_url in images:
            images = [link for link in images if link != promo_url]
        elif not promo_url:
            images = (promotion.get("baseline") or {}).get("original_links") or images
    return images if isinstance(images, list) and all(isinstance(link, str) for link in images) else []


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
        name = damaged_name(source)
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

        images = product_images(source, promotion_galleries.get(key))
        price = initial_price(source, options["percent"])
        assign_price = not child or (previous.get("price_pending") and
                                     child.get("price") in (None, "", 0, "0", "0.00"))
        price_pending = bool(assign_price and price is None)
        pending = []
        if price_pending:
            pending.append("Немає РРЦ для стартової ціни")
        if not images:
            pending.append("Немає доступного списку фотографій")

        update = changes_between(source, child) if child else content(source)
        if not child:
            update.update(parent_article=article, display_in_showcase=options["display"] and not pending)
            if source.get("article_for_display"):
                update["article_for_display"] = source["article_for_display"]
            if options["inventory_mode"] == "presence":
                update["presence"] = options["absence"]
            # With stock accounting enabled, new items have zero by default.
        if assign_price and price is not None:
            update.update(price=price, price_old=source["price_old"])
        if not child or child.get("mod_title") != name:
            update["mod_title"] = name
        if not child or pack_value(child) != DAMAGED:
            update[PACKAGING] = DAMAGED

        signature = hashlib.sha256(json.dumps([VERSION, images], ensure_ascii=False).encode()).hexdigest()
        refresh = images and (not child or previous.get("signature") != signature
                              or not child.get("images") or child["images"][0] != previous.get("first"))
        if update or refresh or pending:
            results.append(Plan(source, child, {"article": article + SUFFIX, **update},
                                images if refresh else [], signature, pending, price_pending))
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
        self.token = None
        self.last_request = 0.0
        self.on_rate_limit = on_rate_limit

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
            retry = re.search(r"\bretry after\s+(\d+)\s+seconds?\b", str(message), re.IGNORECASE)
            requested = max(int(header) if header.isdecimal() else 0, int(retry[1]) if retry else 0)
            delay = (requested or 60) + 2
            if self.on_rate_limit:
                self.on_rate_limit(delay)
            sleep(delay)
            if self.on_rate_limit:
                self.on_rate_limit(0)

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

    def catalog(self, articles=None, *, fields=None):
        result = []
        limit = 500
        offset = 0
        while True:
            params = {"limit": limit, "offset": offset}
            if articles is not None:
                params["expr"] = {"article": articles}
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

    def stage(self, plan):
        source = plan.images[0]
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
        data = render_banner(bytes(content))
        self.directory.mkdir(parents=True, exist_ok=True)
        # An underscore keeps these temporary images out of the main photo feed.
        prefix = hashlib.sha256(plan.update["article"].encode()).hexdigest()[:24]
        name = f"{prefix}_{plan.photo_signature[:24]}.jpg"
        path = self.directory / name
        temp = path.with_suffix(".tmp")
        temp.write_bytes(data)
        temp.replace(path)
        link = f"{self.base}/{quote(name)}"
        with requests.get(link, timeout=(5, 15), allow_redirects=False) as response:
            if response.status_code != 200 or response.content != data:
                raise CatalogError("Публічна копія фото ще недоступна.")
        return path, {"links": [link, *plan.images[1:]], "override": True}


def run_sync(catalog, photos, options, ledger, *, apply=False, only=None, progress=None, promotion_galleries=None):
    products = catalog.catalog()
    by_article = index_catalog(products)
    packaging = packaging_updates(products, only)
    coverage = copy_coverage(products, only)
    report = {
        "catalog_size": len(products), "create": 0, "update": 0,
        "skipped": 0, "verified": 0, "errors": [], "apply": apply,
        "packaging": {"planned": len(packaging), "verified": 0, "failed": 0},
        "coverage": sorted(coverage.values(), key=lambda row: row["availability"]),
    }
    unconfirmed = set()
    if apply:
        if options["approved_banner"] != VERSION:
            raise CatalogError("Спочатку погодьте поточний вигляд плашки.")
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
                    report["errors"].append({"article": row["article"],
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
    if not apply:
        return report
    if progress:
        progress(report, ledger)

    def prepare(plan):
        entry = dict(plan.update)
        try:
            staged = None
            if plan.images:
                staged, entry["images"] = photos.stage(plan)
            return plan, entry, staged, None
        except (CatalogError, OSError, ValueError, requests.RequestException) as error:
            return plan, entry, None, str(error)

    for offset in range(0, len(plans), 25):
        batch = plans[offset:offset + 25]
        prepared = []
        with ThreadPoolExecutor(max_workers=4) as executor:
            for plan, entry, staged, error in executor.map(prepare, batch):
                if error is not None:
                    report["errors"].append({"article": entry["article"], "reason": error})
                else:
                    prepared.append((plan, entry, staged))
        if not prepared:
            if progress:
                progress(report, ledger)
            continue

        entries = [entry for _, entry, _ in prepared if len(entry) > 1]
        if entries:
            catalog.update(entries)
        verified = {row["article"].upper(): row for row in catalog.catalog(
            [entry["article"] for _, entry, _ in prepared])}
        for plan, entry, staged in prepared:
            observed = verified.get(entry["article"].upper())
            linked = observed and (
                str(observed.get("parent_article") or "").upper() == plan.source["article"].upper()
            )
            if linked and plan.destination is None:
                coverage[availability(plan.source)]["linked"] += 1
            checks = linked and pack_value(observed) == DAMAGED
            if checks and "mod_title" in entry:
                checks = all(text_value(observed.get("mod_title"), language) == name
                             for language, name in entry["mod_title"].items())
            if checks and "price" in entry:
                checks = str(observed.get("price")) in {str(entry["price"]), f"{entry['price']}.0"}
            if checks and plan.destination is None:
                checks = str(observed.get("display_in_showcase")).lower() in (
                    {"1", "true"} if entry["display_in_showcase"] else {"0", "false"}
                )
                if options["inventory_mode"] == "presence":
                    checks = checks and text_value(observed.get("presence")) == options["absence"]
            differences = changes_between(plan.source, observed) if checks else {}
            checks = checks and not differences
            if checks and staged:
                images = observed.get("images") or []
                checks = len(images) == len(plan.images) and images[0] != plan.images[0]
            if not checks:
                reason = "Хорошоп не підтвердив усі поля копії"
                if differences:
                    reason += ": " + ", ".join(sorted(differences))
                report["errors"].append({"article": entry["article"], "reason": reason})
                continue
            key = plan.source["article"].upper()
            if staged or plan.price_pending:
                record = ledger.setdefault(key, {})
                if plan.price_pending:
                    record["price_pending"] = True
            if staged:
                record.update(signature=plan.photo_signature, first=observed["images"][0])
                staged.unlink(missing_ok=True)
            if "price" in entry and key in ledger:
                ledger[key].pop("price_pending", None)
            report["verified"] += 1
        if progress:
            progress(report, ledger)
    return report
