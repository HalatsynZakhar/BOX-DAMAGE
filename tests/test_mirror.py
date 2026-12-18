import unittest
from copy import deepcopy
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from PIL import Image

from banner import VERSION
from mirror import (DEFAULTS, PACKAGING, ISOLATED_FIELDS, CatalogError, Horoshop, PhotoStore, SnapshotUnavailable,
                    changes_between, copy_coverage, initial_price, packaging_updates, plan_catalog, run_sync, sync_prices)
from server import check_sets


def source(article="A", parent=None):
    return {
        "article": article, "parent_article": parent or article, "article_for_display": "X23W",
        "price": 3499, "price_old": 4669, "title": {"ua": "Квадрокоптер", "ru": "Квадрокоптер"},
        "mod_title": {"ua": "", "ru": ""}, "parent": {"id": 12, "value": "Квадрокоптери"},
        PACKAGING: {"id": 0, "value": None}, "images": ["https://attoys.com.ua/content/main.jpg"],
        "characteristics": {"material": "ABS", "stock": "16", "stockParent": "22", "stockBoxDmg": "2"},
    }


class MirrorTests(unittest.TestCase):
    def test_new_variant_has_distinct_key_and_creation_defaults(self):
        parent = source()
        plans, skipped = plan_catalog([parent], DEFAULTS, {})
        self.assertFalse(skipped)
        plan = plans[0]
        self.assertEqual(plan.update["article"], "A-BOX-DMG")
        self.assertEqual(plan.update["parent_article"], "A")
        self.assertEqual(plan.update["price"], 2334)
        self.assertFalse(plan.update["display_in_showcase"])
        self.assertEqual(plan.update["presence"], "Немає в наявності")
        self.assertEqual(plan.update[PACKAGING], "Пошкоджена упаковка")
        self.assertEqual(plan.update["characteristics"], {"material": "ABS"})
        self.assertEqual(plan.update["mod_title"], parent["mod_title"])

    def test_current_intact_dictionary_value_remains_assigned(self):
        parent = source()
        parent[PACKAGING] = {"id": 1, "value": {"ua": "Нова упаковка", "ru": "Новая упаковка"}}
        self.assertEqual(packaging_updates([parent]), [])

    def test_legacy_intact_value_is_upgraded_without_changing_product_name(self):
        parent = {**source(), PACKAGING: {"id": 1, "value": {"ua": "Ціла упаковка"}}}
        self.assertEqual(packaging_updates([parent]), [{"article": "A", PACKAGING: "Нова упаковка"}])

    def test_both_availability_statuses_are_planned_and_reported(self):
        available = {**source(), "presence": {"value": {"ua": "В наявності"}}}
        unavailable = {**source("B"), "presence": {"value": {"ua": "Немає в наявності"}}}
        plans, skipped = plan_catalog([available, unavailable], DEFAULTS, {})
        self.assertFalse(skipped)
        self.assertEqual({plan.update["article"] for plan in plans}, {"A-BOX-DMG", "B-BOX-DMG"})
        self.assertEqual(len(packaging_updates([available, unavailable])), 2)

        copy = {**unavailable, "article": "B-BOX-DMG", "parent_article": "B"}
        coverage = copy_coverage([available, unavailable, copy], None)
        self.assertEqual(coverage["В наявності"]["linked"], 0)
        self.assertEqual(coverage["Немає в наявності"]["linked"], 1)
        self.assertEqual(coverage["Немає в наявності"]["sources"], 1)

    def test_backfill_repairs_grouped_and_excluded_items_without_waiting_for_copies(self):
        parent = {**source(), "images": [], "price_old": None}
        del parent[PACKAGING]
        sibling = {**source("B", "A"), "presence": "Немає в наявності"}
        damaged = source("B-BOX-DMG", "B")
        untouched = {**source("C"), PACKAGING: {"id": 3, "value": {"ua": "Інший стан"}}}
        products = [parent, sibling, damaged, untouched]
        updates = [
            {"article": "A", PACKAGING: "Нова упаковка"},
            {"article": "B", PACKAGING: "Нова упаковка"},
            {"article": "B-BOX-DMG", PACKAGING: "Пошкоджена упаковка"},
        ]
        observed = [{**row, PACKAGING: {"value": {"ua": row[PACKAGING]}}} for row in updates]
        shop = Mock()
        shop.snapshot.return_value = products, {"cache_hit": False}
        shop.catalog.return_value = observed
        photos = Mock()
        report = run_sync(shop, photos, {**DEFAULTS, "exclusions": "A", "approved_banner": VERSION}, {}, apply=True)

        shop.update.assert_called_once_with(updates)
        shop.catalog.assert_called_with(["A", "B", "B-BOX-DMG"], fields=[PACKAGING])
        photos.stage.assert_not_called()
        self.assertEqual(report["packaging"], {"planned": 3, "verified": 3, "failed": 0})
        self.assertEqual(report["create"], 0)

    def test_unconfirmed_packaging_blocks_only_the_dependent_copy(self):
        shop = Mock()
        shop.snapshot.return_value = [source()], {"cache_hit": False}
        shop.catalog.return_value = [source()]
        photos = Mock()
        report = run_sync(shop, photos, {**DEFAULTS, "approved_banner": VERSION}, {}, apply=True)
        self.assertEqual(report["packaging"], {"planned": 1, "verified": 0, "failed": 1})
        self.assertEqual(report["errors"][0]["article"], "A")
        self.assertEqual(report["create"], 0)
        photos.stage.assert_not_called()

    def test_preview_reports_blank_values_without_writing_them(self):
        shop = Mock()
        shop.snapshot.return_value = [source()], {"cache_hit": True}
        report = run_sync(shop, Mock(), DEFAULTS, {})
        self.assertEqual(report["packaging"], {"planned": 1, "verified": 0, "failed": 0})
        self.assertEqual(report["create"], 1)
        shop.update.assert_not_called()
        shop.catalog.assert_not_called()

    def test_hub_snapshot_reuses_shared_export_and_refuses_stale_data(self):
        shop = Horoshop({"horoshop": {"domain": "https://attoys.com.ua", "login": "test", "password": "test"}})
        response = Mock(status_code=200)
        meta = {"export_type_served": "full", "cache_hit": True, "stale": False,
                "age_seconds": 2400, "effective_exported_at": "2026-12-18T01:00:00+02:00"}
        response.json.return_value = {"status": "OK", "meta": meta, "products": [source()]}
        shop.session = Mock()
        head = Mock()
        summary = {"available": True, "age_seconds": 2400}
        head.json.return_value = {"snapshots": {"full": summary}}
        shop.session.get.side_effect = [head, response, head]
        rows, data = shop.snapshot()
        self.assertEqual(rows, [source()])
        self.assertTrue(data["cache_hit"])
        self.assertTrue(shop.session.get.call_args.args[0].endswith("/api/catalog/cached"))
        self.assertEqual(shop.session.get.call_args.kwargs["params"], {"type": "full", "client": "BOX-DAMAGE"})
        shop.session.post.assert_not_called()
        summary["age_seconds"] = 3601
        with self.assertRaises(SnapshotUnavailable):
            shop.snapshot()
        self.assertEqual(shop.session.get.call_count, 3)
        self.assertTrue(shop.session.get.call_args.args[0].endswith("/api/status"))

    def test_price_snapshot_accepts_a_reused_full_export_with_price_fields(self):
        shop = Horoshop({"horoshop": {"domain": "https://attoys.com.ua", "login": "test", "password": "test"}})
        row = {**source(), "price_levels": [], "wholesale_prices": []}
        meta = {"export_type_served": "full", "cache_hit": True, "age_seconds": 60, "products_count": 1,
                "effective_exported_at": "2026-12-18T01:00:00+02:00"}
        shop.session = Mock()
        response = Mock(status_code=200)
        head = Mock()
        head.json.return_value = {"snapshots": {"light": {"available": True, "age_seconds": 60}}}
        shop.session.get.side_effect = [head, response, head, response]
        response.json.return_value = {"status": "OK", "meta": meta, "products": [row]}
        self.assertEqual(shop.price_snapshot(), ([row], meta["effective_exported_at"]))
        self.assertTrue(shop.session.get.call_args.args[0].endswith("/api/catalog/cached"))
        self.assertEqual(shop.session.get.call_args.kwargs["params"]["type"], "light")
        del row["price_levels"]
        with self.assertRaises(CatalogError):
            shop.price_snapshot()
        shop.session.post.assert_not_called()

    def test_existing_copy_missing_from_shared_snapshot_never_gets_initial_price_again(self):
        parent = {**source(), PACKAGING: "Нова упаковка"}
        child = {**parent, "article": "A-BOX-DMG", "price": 1200,
                 "display_in_showcase": 1, PACKAGING: "Пошкоджена упаковка"}
        shop = Mock()
        shop.snapshot.return_value = [parent.copy()], {"cache_hit": True}
        shop.catalog.side_effect = [[{"article": child["article"]}], [child]]
        photo = Mock()
        photo.stage.side_effect = CatalogError("Unavailable for this test")
        report = run_sync(shop, photo, {**DEFAULTS, "approved_banner": VERSION}, {}, apply=True)
        self.assertEqual(report["create"], 0)
        self.assertEqual(report["update"], 1)
        self.assertEqual(photo.stage.call_args.args[0].destination["price"], 1200)
        self.assertNotIn("price", photo.stage.call_args.args[0].update)

    def test_mirrors_names_shelf_article_and_order_rules(self):
        parent = {**source(), "mod_title": {"ua": "Звичайний"}, "multiplicity": "2",
                  "minimal_order": "2", "novapost_material": "ABS", "price": 299,
                  "article_for_display": "PUBLIC", "countdown_end_time": "",
                  "characteristics": {"material": "ABS", "stockBoxDmg": "3"}}
        child = {**parent, "article": "A-BOX-DMG", "mod_title": {"ua": "Пошкоджена упаковка"},
                 "article_for_display": "OTHER", "minimal_order": "0", "novapost_material": "PP", "price": 149,
                 "countdown_end_time": "2025-01-01", "characteristics": {"stockBoxDmg": "0"}}
        diff = changes_between(parent, child)
        self.assertEqual(diff, {"mod_title": {"ua": "Звичайний"}, "article_for_display": "PUBLIC",
                                "minimal_order": "2", "multiplicity": "2", "novapost_material": "ABS",
                                "countdown_end_time": "", "characteristics": {"material": "ABS"}})

    def test_sticker_order_does_not_trigger_updates(self):
        parent = {**source(), "icons": [{"id": 3, "value": "Новинка"}, {"id": 4, "value": "Акція"}]}
        child = {**parent, "icons": list(reversed(parent["icons"]))}
        self.assertNotIn("icons", changes_between(parent, child))
        child["icons"] = parent["icons"][:1]
        self.assertIn("icons", changes_between(parent, child))

    def test_additional_category_order_does_not_trigger_updates(self):
        parent = {**source(), "alt_parent": [{"id": 1097}, {"id": 1175}]}
        child = {**parent, "alt_parent": list(reversed(parent["alt_parent"]))}
        self.assertNotIn("alt_parent", changes_between(parent, child))

    def test_import_splits_utf8_payload_without_reordering_products(self):
        shop = object.__new__(Horoshop)
        shop.call = Mock()
        rows = [{"article": f"SKU-{index}", "description": "Ї" * 55} for index in range(5)]
        with patch("mirror.IMPORT_BATCH_BYTES", 300):
            shop.update(rows)
        self.assertEqual([call.args for call in shop.call.call_args_list], [
            ("catalog/import", {"products": rows[:2]}),
            ("catalog/import", {"products": rows[2:4]}),
            ("catalog/import", {"products": rows[4:]}),
        ])

    def test_hourly_rate_limit_retries_the_same_request_after_the_api_delay(self):
        on_wait = Mock()
        shop = Horoshop({"horoshop": {"domain": "https://attoys.com.ua", "login": "test", "password": "test"}},
                        on_rate_limit=on_wait)
        limited = Mock(status_code=200, headers={})
        limited.json.return_value = {
            "status": "HTTP_ERROR",
            "response": {"code": 429, "message": "You hour requests limit has been exceeded. Retry after 909 seconds"},
        }
        ok = Mock(status_code=200, headers={})
        ok.json.return_value = {"status": "OK"}
        shop.session.post = Mock(side_effect=[limited, ok])

        with patch("mirror.sleep") as sleep:
            self.assertEqual(shop._post("catalog/import", {"products": []}), {"status": "OK"})

        self.assertEqual([call.args for call in on_wait.call_args_list], [(911,), (0,)])
        self.assertIn((911,), [call.args for call in sleep.call_args_list])
        self.assertEqual(shop.session.post.call_args_list[0], shop.session.post.call_args_list[1])

    def test_updates_preserve_commercial_fields_and_clear_removed_characteristics(self):
        parent = source()
        child = {**parent, "article": "A-BOX-DMG", "price": 1234, "price_old": 4321,
                 "presence": "В наявності", "display_in_showcase": 1, "quantity": 3,
                 "characteristics": {"material": "metal", "stock": "3", "obsolete": "x"}}
        plan = plan_catalog([parent, child], DEFAULTS, {})[0][0]
        self.assertEqual(plan.update["characteristics"], {"material": "ABS", "obsolete": ""})
        self.assertEqual(plan.update["price_old"], parent["price_old"])
        self.assertFalse({"price", "quantity", "presence", "display_in_showcase"} & plan.update.keys())

    def test_mirror_applies_a_fixed_policy_and_clears_values_removed_from_the_original(self):
        parent = {**source(), "omnibus_price": "2000", "description": {"ua": "Опис"},
                  "characteristics": {"recommendedPrice": "1999", PACKAGING: "Нова упаковка", "stockBoxDmg": 4}}
        child = {**parent, "article": "A-BOX-DMG", "price": 1234, "presence": "В наявності",
                 PACKAGING: "Пошкоджена упаковка", "display_in_showcase": 1, "quantity": 3,
                 "omnibus_price": "1999", "description": {"ua": "Опис", "ru": "Старий текст"},
                 "marketplace_description": {"ua": "Опис для видалення"}, "material_notes": "попереднє значення",
                 "characteristics": {"recommendedPrice": "1750", PACKAGING: "Пошкоджена упаковка", "stockBoxDmg": 1}}
        diff = changes_between(parent, child)
        self.assertEqual(tuple(ISOLATED_FIELDS),
                         ("price", "display_in_showcase", "presence", "article", PACKAGING, "images[0]"))
        self.assertEqual(diff, {"omnibus_price": "2000", "characteristics": {"recommendedPrice": "1999"},
                                "description": {"ua": "Опис", "ru": ""},
                                "marketplace_description": {"ua": ""}, "material_notes": ""})
        self.assertEqual(changes_between(parent, {**child, **diff}), {})

    def test_never_imports_group_gifts_or_set_links_on_create_or_update(self):
        parent = {**source(), "gifts": [{"article": "regular-gift"}], "bind_gifts": "regular-gift",
                  "productSets": ["SET-1"], "accessories": [{"article": "accessory"}]}
        child = {**parent, "article": "A-BOX-DMG", "gifts": [{"article": "other-gift"}],
                 "bind_gifts": "other-gift", "product_sets": ["SET-2"], "accessories": []}

        create = plan_catalog([parent], DEFAULTS, {})[0][0].update
        changes = changes_between(parent, child)

        for update in (create, changes):
            self.assertFalse({"gifts", "bind_gifts", "productSets", "product_sets"} & update.keys())
            self.assertEqual(update["accessories"], parent["accessories"])

    def test_result_reports_shared_gifts_and_explicit_memberships_without_catalog_writes(self):
        parent = {**source(), PACKAGING: "Нова упаковка", "gifts": [{"article": "regular-gift"}]}
        child = {**parent, "article": "A-BOX-DMG", PACKAGING: "Пошкоджена упаковка"}
        plan = plan_catalog([parent, child], DEFAULTS, {})[0][0]
        ledger = {"A": {"signature": plan.photo_signature, "gallery": child["images"]}}
        shop = Mock()
        shop.snapshot.return_value = [parent, child], {"cache_hit": True}
        audit = {"registered": 2, "copies": {"A-BOX-DMG": ["SET-1"]}}

        report = run_sync(shop, Mock(), DEFAULTS, ledger, sets_check=audit)
        row = report["rows"][0]
        self.assertEqual(report["promotions"]["gift_copies"], 1)
        self.assertEqual(row["status"], "error")
        self.assertEqual(row["fields"], ["gifts", "product_sets"])
        self.assertIn("SET-1", row["detail"])
        shop.update.assert_not_called()
        shop.snapshot.return_value = [parent, child], {"cache_hit": True}
        shared = run_sync(shop, Mock(), DEFAULTS, ledger)["rows"][0]
        self.assertEqual(shared["status"], "pending")
        self.assertIn("бракує РРЦ", shared["detail"])

    def test_gift_price_replaces_the_surcharge_and_restores_the_saved_price(self):
        parent = {**source(), PACKAGING: "Нова упаковка"}
        child = {**parent, "article": "A-BOX-DMG", PACKAGING: "Пошкоджена упаковка",
                 "price": 1800.75, "gifts": [{"article": "G1"}, {"article": "G2"}]}
        gift1 = {**source("G1"), PACKAGING: "Нова упаковка", "price": 399, "price_old": 249}
        gift2 = {**source("G2"), PACKAGING: "Нова упаковка", "price": 120, "price_old": 329}
        live = [parent, child, gift1, gift2]
        plan = plan_catalog(live, DEFAULTS, {}, only="A")[0][0]
        ledger = {"A": {"signature": plan.photo_signature, "gallery": child["images"]}}
        saved = {}
        shop = Mock()
        shop.snapshot.side_effect = lambda: (deepcopy(live), {"cache_hit": False})
        shop.catalog.side_effect = lambda articles, **kwargs: deepcopy([row for row in live if row["article"] in articles])

        def import_price(rows):
            self.assertEqual(saved["A"]["gift_base_price"], "1800.75")
            self.assertEqual(rows[0]["article"], child["article"])
            child.update(rows[0])

        shop.update.side_effect = import_price

        def run(percent=50):
            return run_sync(shop, Mock(), {**DEFAULTS, "approved_banner": VERSION, "gift_percent": percent},
                            ledger, only="A", apply=True, progress=lambda report, state: saved.update(deepcopy(state)))

        report = run()
        self.assertEqual(report["gift_prices"], {"updated": 1})
        self.assertEqual(child["price"], 1965.25)
        self.assertEqual(run()["gift_prices"], {"ok": 1})
        self.assertEqual(shop.update.call_count, 1)
        child["gifts"] = [{"article": "G1"}]
        run()
        self.assertEqual(child["price"], 1925.25)
        gift1["price_old"] = 299
        run(25)
        self.assertEqual(child["price"], 1875.50)
        run(0)
        self.assertEqual(child["price"], 1800.75)
        self.assertNotIn("gift_base_price", ledger["A"])
        run()
        child["gifts"] = []
        self.assertEqual(run()["gift_prices"], {"updated": 1})
        self.assertEqual(child["price"], 1800.75)
        self.assertNotIn("gift_base_price", ledger["A"])
        self.assertEqual(parent["price"], 3499)

    def test_gift_price_survives_interrupt_after_import_and_rechecks_a_stale_snapshot(self):
        parent = {**source(), PACKAGING: "Нова упаковка"}
        child = {**parent, "article": "A-BOX-DMG", PACKAGING: "Пошкоджена упаковка", "price": 2000,
                 "gifts": [{"article": "G1"}]}
        gift = {**source("G1"), PACKAGING: "Нова упаковка", "price_old": 249}
        live = [parent, child, gift]
        products = deepcopy(live)
        plan = plan_catalog(products, DEFAULTS, {}, only="A")[0][0]
        ledger = {"A": {"signature": plan.photo_signature, "gallery": child["images"]}}
        stored = {}
        shop = Mock()
        shop.snapshot.side_effect = lambda: (deepcopy(products), {"cache_hit": False})
        shop.catalog.side_effect = lambda articles, **kwargs: deepcopy([row for row in live if row["article"] in articles])

        def run(state):
            return run_sync(shop, Mock(), {**DEFAULTS, "approved_banner": VERSION}, state,
                            only="A", apply=True, progress=lambda report, data: stored.update(deepcopy(data)))

        def import_then_disconnect(rows):
            child.update(rows[0])
            raise CatalogError("Timed out after import")

        shop.update.side_effect = import_then_disconnect
        with self.assertRaises(CatalogError):
            run(ledger)
        self.assertEqual(stored["A"]["gift_base_price"], "2000")
        self.assertEqual(child["price"], 2124.50)
        self.assertEqual(run(deepcopy(stored))["gift_prices"], {"ok": 1})
        self.assertEqual(shop.update.call_count, 1)
        child["gifts"] = []
        shop.update.side_effect = lambda rows: child.update(rows[0])
        self.assertEqual(run(deepcopy(stored))["gift_prices"], {"updated": 1})
        self.assertEqual(child["price"], 2000)

    def test_new_copy_gets_surcharge_from_a_gift_inherited_at_creation(self):
        parent = {**source(), PACKAGING: "Нова упаковка", "images": [], "gifts": [{"article": "G1"}]}
        gift = {**source("G1"), PACKAGING: "Нова упаковка", "price_old": 249}
        live = {"A": parent, "G1": gift}
        shop = Mock()
        shop.snapshot.return_value = deepcopy(list(live.values())), {"cache_hit": False}
        shop.catalog.side_effect = lambda articles, **kwargs: deepcopy([live[a] for a in articles if a in live])

        def import_rows(rows):
            for row in rows:
                self.assertNotIn("gifts", row)
                child = live.setdefault(row["article"], {**parent, "images": []})
                child.update(row)

        shop.update.side_effect = import_rows
        report = run_sync(shop, Mock(), {**DEFAULTS, "approved_banner": VERSION}, {}, only="A", apply=True)

        self.assertEqual(report["gift_prices"], {"updated": 1})
        self.assertEqual(live["A-BOX-DMG"]["price"], 2458.50)
        self.assertEqual(live["A-BOX-DMG"]["gifts"], [{"article": "G1"}])

    def test_set_registry_detects_only_explicit_copy_members(self):
        with TemporaryDirectory() as directory:
            registry = Path(directory) / "sets_state.json"
            registry.write_text('{"sets":{"one":{"products":["A","b-box-dmg","B-BOX-DMG"]},'
                                '"two":{"products":["C"]}}}', encoding="utf-8")
            self.assertEqual(check_sets({"sets_registry": str(registry)}),
                             {"registered": 2, "copies": {"B-BOX-DMG": ["one"]}})

    def test_keeps_the_first_photo_and_drops_other_photos_when_the_original_has_none(self):
        parent = {**source(), "images": [], PACKAGING: "Нова упаковка"}
        child = {**parent, "article": "A-BOX-DMG", "images": ["box-photo", "obsolete"], PACKAGING: "Пошкоджена упаковка"}
        shop = Mock()
        shop.snapshot.return_value = [parent, child], {"cache_hit": False}
        shop.catalog.return_value = [{**child, "images": ["box-photo"]}]
        photos = Mock()
        photos.gallery_status.return_value = "ok"

        report = run_sync(shop, photos, {**DEFAULTS, "approved_banner": VERSION}, {}, apply=True)

        shop.update.assert_called_once_with(
            [{"article": "A-BOX-DMG", "images": {"links": ["box-photo"], "override": True}}]
        )
        photos.gallery_status.assert_called_once_with(["box-photo"], ["box-photo"], keep_first=True)
        photos.stage.assert_not_called()
        self.assertEqual(report["verified"], 1)
        self.assertEqual(len(report["pending"]), 1)

    def test_photo_failure_does_not_block_other_fields(self):
        parent = {**source(), "brand": "Новий бренд", PACKAGING: "Нова упаковка"}
        child = {**parent, "article": "A-BOX-DMG", "brand": "Старий бренд", PACKAGING: "Пошкоджена упаковка"}
        shop = Mock()
        shop.snapshot.return_value = [parent, child], {"cache_hit": False}
        shop.catalog.return_value = [{**child, "brand": "Новий бренд"}]
        photos = Mock()
        photos.stage.side_effect = CatalogError("Фото тимчасово недоступне.")

        report = run_sync(shop, photos, {**DEFAULTS, "approved_banner": VERSION}, {}, apply=True)

        shop.update.assert_called_once_with([{"article": "A-BOX-DMG", "brand": "Новий бренд"}])
        self.assertEqual(report["verified"], 0)
        self.assertEqual(report["errors"], [{"article": "A-BOX-DMG", "fields": ["images"],
                                             "reason": "Перше фото. Фото тимчасово недоступне."}])

    def test_duplicate_photos_are_ok_only_when_all_distinct_frames_are_present_in_order(self):
        data = {}
        for name, color in (("badge", "white"), ("a", "red"), ("b", "blue")):
            image = BytesIO()
            Image.new("RGB", (70, 70), color).save(image, "JPEG")
            data[name] = image.getvalue()
        data["duplicate-a"] = data["a"]
        store = PhotoStore({"photo_directory": ".", "photo_base_url": "https://attoys.com.ua"}, "https://attoys.com.ua")
        expected = ["badge", "a", "b", "duplicate-a"]
        with patch.object(store, "download", side_effect=data.__getitem__):
            self.assertEqual(store.gallery_status(expected, ["badge", "a", "b"], keep_first=True), "optimized")
            self.assertEqual(store.gallery_status(expected, ["badge", "b", "a"], keep_first=True), "error")
            self.assertEqual(store.gallery_status(expected, ["badge", "a"], keep_first=True), "error")
            self.assertEqual(store.gallery_status(expected, expected, keep_first=True), "ok")

    def test_recheck_accepts_optimized_existing_gallery_without_writing_photos(self):
        parent = {**source(), "images": ["hero", "a", "a"], PACKAGING: "Нова упаковка"}
        child = {**parent, "article": "A-BOX-DMG", "images": ["banner", "a"], PACKAGING: "Пошкоджена упаковка"}
        shop = Mock()
        shop.snapshot.return_value = [parent, child], {"cache_hit": True}
        photos = Mock()
        photos.gallery_status.return_value = "optimized"
        ledger = {}

        report = run_sync(shop, photos, {**DEFAULTS, "approved_banner": VERSION}, ledger, apply=True)

        shop.update.assert_not_called()
        shop.catalog.assert_not_called()
        photos.stage.assert_not_called()
        self.assertEqual(ledger["A"]["photo_status"], "optimized")
        self.assertEqual(report["rows"][0]["photo"], "optimized")
        self.assertEqual(report["rows"][0]["status"], "updated")
        self.assertFalse(plan_catalog([parent, child], DEFAULTS, ledger)[0])

    def test_popularity_write_rechecks_original_and_accepts_an_updated_shared_rank(self):
        parent = {**source(), PACKAGING: "Нова упаковка", "popularity": 10}
        child = {**parent, "article": "A-BOX-DMG", PACKAGING: "Пошкоджена упаковка", "popularity": 3}
        plan = plan_catalog([parent, child], DEFAULTS, {})[0][0]
        ledger = {"A": {"signature": plan.photo_signature, "gallery": child["images"]}}
        shop = Mock()
        shop.snapshot.return_value = [parent, child], {"cache_hit": False}
        shop.catalog.side_effect = [
            [{"article": "A", "popularity": 20}], [{**child, "popularity": 30}],
            [{"article": "A", "popularity": 30}],
        ]

        report = run_sync(shop, Mock(), {**DEFAULTS, "approved_banner": VERSION}, ledger, apply=True)

        shop.update.assert_called_once_with([{"article": "A-BOX-DMG", "popularity": 20}])
        self.assertEqual(report["errors"], [])
        self.assertEqual(report["rows"][0]["fields"], ["popularity"])

    def test_copies_price_levels_but_clears_quantity_discounts(self):
        parent = {**source(), "price_levels": [{"level_id": 4, "price": 999}, {"level_id": 3, "price": 1250}],
                  "wholesale_prices": [{"minimal_threshold": 2, "price": 2999}]}
        child = {**parent, "article": "A-BOX-DMG", "price": 2334, "price_levels": [],
                 "wholesale_prices": parent["wholesale_prices"]}
        plan = plan_catalog([parent, child], DEFAULTS, {})[0][0]
        self.assertEqual(plan.update["price_levels"], [{"level_id": 3, "price": 1250}, {"level_id": 4, "price": 999}])
        self.assertEqual(plan.update["wholesale_prices"], [])
        self.assertNotIn("price", plan.update)

    def test_price_sync_reads_latest_original_and_clears_a_removed_level(self):
        old = {"level_id": 4, "price": 2900}
        mono = {"level_id": 4, "price": 3979}
        b2b = {"level_id": 3, "price": 3979}
        parent = {**source(), "price_levels": [old], "wholesale_prices": []}
        child = {**parent, "article": "A-BOX-DMG", "price": 1989,
                 "price_levels": [b2b, {"level_id": 4, "price": 3089}]}
        live_parent = {**parent, "price_levels": [mono]}
        live_child = {**child, "price_levels": [mono]}
        shop = Mock()
        shop.catalog.side_effect = [[live_parent, child], [live_parent, live_child]]

        self.assertEqual(sync_prices(shop, [parent, child]), {"candidates": 1, "updated": 1, "errors": []})
        shop.update.assert_called_once_with(
            [{"article": "A-BOX-DMG", "price_levels": [{"level_id": 3, "price": 0}, mono]}]
        )
        self.assertEqual([call.args[0] for call in shop.catalog.call_args_list], [["A", "A-BOX-DMG"]] * 2)

    def test_daily_job_keeps_a_price_added_after_the_shared_snapshot(self):
        parent = {**source(), PACKAGING: "Нова упаковка", "price_levels": [{"level_id": 4, "price": 2300}]}
        child = {**parent, "article": "A-BOX-DMG", PACKAGING: "Пошкоджена упаковка", "price_levels": [], "price": 0}
        plan = plan_catalog([parent, child], DEFAULTS, {})[0][0]
        ledger = {"A": {"price_pending": True, "signature": plan.photo_signature, "gallery": child["images"]}}
        current_child = {**child, "price": 2000}
        mono = [{"level_id": 4, "price": 3979}]
        current_parent = {**parent, "price_levels": mono}
        shop = Mock()
        shop.snapshot.return_value = [parent, child], {"cache_hit": False}
        shop.catalog.side_effect = [[current_parent, current_child], [{**current_child, "price_levels": mono}]]

        result = run_sync(shop, Mock(), {**DEFAULTS, "approved_banner": VERSION}, ledger, apply=True)

        shop.update.assert_called_once_with([{"article": "A-BOX-DMG", "price_levels": mono}])
        self.assertEqual(result["verified"], 1)
        self.assertNotIn("price_pending", ledger["A"])

    def test_short_description_comparison_handles_horoshop_line_wrapping(self):
        parent = {**source(), "short_description": {"ua": "<p>Опис\r\nтовару</p>"}}
        child = {**parent, "short_description": {"ua": "<p>Опис товару</p>"}}
        self.assertNotIn("short_description", changes_between(parent, child))
        parent["short_description"] = {"ua": "<pre>Опис\r\nтовару</pre>"}
        child["short_description"] = {"ua": "<pre>Опис товару</pre>"}
        self.assertIn("short_description", changes_between(parent, child))

    def test_gallery_retry_gives_repeated_jpegs_distinct_files_without_changing_pixels(self):
        data = BytesIO()
        Image.new("RGB", (60, 60), "red").save(data, format="JPEG")
        parent = {**source(), "images": ["hero", "repeat", "repeat"]}
        plan = plan_catalog([parent], DEFAULTS, {})[0][0]
        store = PhotoStore({"photo_directory": ".", "photo_base_url": "https://attoys.com.ua"}, "https://attoys.com.ua")
        with patch.object(store, "download", return_value=data.getvalue()), patch.object(
                store, "publish", side_effect=lambda name, content: (name, "https://attoys.com.ua/" + name)) as publish:
            paths, update = store.stage_gallery_jpegs(plan, ["banner", "repeat", "repeat"])

        self.assertEqual(update["links"], ["banner", *("https://attoys.com.ua/" + path for path in paths)])
        first, second = [call.args[1] for call in publish.call_args_list]
        self.assertNotEqual(first, second)
        with Image.open(BytesIO(first)) as a, Image.open(BytesIO(second)) as b, Image.open(data) as original:
            self.assertEqual(a.tobytes(), original.tobytes())
            self.assertEqual(b.tobytes(), original.tobytes())

    def test_readback_checks_the_content_and_order_of_all_gallery_images(self):
        colors = {"red": "red", "red-copy": "red", "blue": "blue", "blue-copy": "blue"}
        images = {}
        for link, color in colors.items():
            data = BytesIO()
            Image.new("RGB", (60, 60), color).save(data, format="JPEG")
            images[link] = data.getvalue()
        store = PhotoStore({"photo_directory": ".", "photo_base_url": "https://attoys.com.ua"}, "https://attoys.com.ua")
        with patch.object(store, "download", side_effect=images.__getitem__):
            self.assertTrue(store.matches(["red", "blue"], ["red-copy", "blue-copy"]))
            self.assertFalse(store.matches(["red", "blue"], ["blue-copy", "red-copy"]))

    def test_preexisting_groups_are_left_for_manual_action(self):
        plans, skipped = plan_catalog([source(), source("B", "A")], DEFAULTS, {})
        self.assertEqual(plans, [])
        self.assertEqual({item["article"] for item in skipped}, {"A", "B"})

    def test_colliding_copy_never_gets_reparented(self):
        plans, skipped = plan_catalog([source(), source("A-BOX-DMG", "OTHER")], DEFAULTS, {})
        self.assertEqual(plans, [])
        self.assertEqual(skipped[0]["article"], "A")

    def test_zero_or_missing_rrc_is_not_replaced_by_current_price(self):
        self.assertIsNone(initial_price({"price": 400}, 50))
        self.assertIsNone(initial_price({"price_old": 0}, 50))

    def test_missing_inputs_create_a_hidden_draft(self):
        parent = {**source(), "images": [], "price_old": None}
        plans, skipped = plan_catalog([parent], {**DEFAULTS, "display": True}, {})
        self.assertFalse(skipped)
        plan = plans[0]
        self.assertFalse(plan.update["display_in_showcase"])
        self.assertNotIn("price", plan.update)
        self.assertTrue(plan.price_pending)
        self.assertEqual(len(plan.pending), 2)

    def test_draft_receives_the_initial_price_after_rrc_appears(self):
        parent = source()
        child = {**parent, "article": "A-BOX-DMG", "price": 0}
        plan = plan_catalog([parent, child], DEFAULTS, {"A": {"price_pending": True}})[0][0]
        self.assertEqual(plan.update["price"], 2334)
        self.assertNotIn("display_in_showcase", plan.update)
        child["price"] = 2100
        plan = plan_catalog([parent, child], DEFAULTS, {"A": {"price_pending": True}})[0][0]
        self.assertNotIn("price", plan.update)

    def test_active_promotion_keeps_the_article_and_uses_regular_photos(self):
        parent = {**source(), "images": ["https://attoys.com.ua/promo.jpg", "https://attoys.com.ua/item.jpg"]}
        promotions = {"A": {"status": "active", "promo_on_site": parent["images"][0]}}
        plans, skipped = plan_catalog([parent], DEFAULTS, {}, promotion_galleries=promotions)
        self.assertFalse(skipped)
        self.assertEqual(plans[0].images, parent["images"])
        self.assertEqual(plans[0].banner_source, parent["images"][1])
        self.assertEqual(plans[0].update["price"], 2334)


if __name__ == "__main__":
    unittest.main()
