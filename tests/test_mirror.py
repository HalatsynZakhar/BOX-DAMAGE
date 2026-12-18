import unittest
from io import BytesIO
from unittest.mock import Mock, patch

from PIL import Image

from banner import VERSION
from mirror import (DEFAULTS, PACKAGING, CatalogError, Horoshop, PhotoStore, changes_between, copy_coverage,
                    initial_price, packaging_updates, plan_catalog, run_sync)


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
                "age_seconds": 57, "effective_exported_at": "2026-12-18T01:00:00+02:00"}
        response.json.return_value = {"status": "OK", "meta": meta, "products": [source()]}
        shop.session = Mock()
        shop.session.get.return_value = response
        rows, data = shop.snapshot(force=True)
        self.assertEqual(rows, [source()])
        self.assertTrue(data["cache_hit"])
        self.assertEqual(shop.session.get.call_args.kwargs["params"],
                         {"type": "full", "max_age": 60, "client": "BOX-DAMAGE"})
        shop.session.post.assert_not_called()
        meta["age_seconds"] = 300
        with self.assertRaises(CatalogError):
            shop.snapshot(force=True)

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

    def test_copies_price_levels_but_clears_quantity_discounts(self):
        parent = {**source(), "price_levels": [{"level_id": 4, "price": 999}, {"level_id": 3, "price": 1250}],
                  "wholesale_prices": [{"minimal_threshold": 2, "price": 2999}]}
        child = {**parent, "article": "A-BOX-DMG", "price": 2334, "price_levels": [],
                 "wholesale_prices": parent["wholesale_prices"]}
        plan = plan_catalog([parent, child], DEFAULTS, {})[0][0]
        self.assertEqual(plan.update["price_levels"], [{"level_id": 3, "price": 1250}, {"level_id": 4, "price": 999}])
        self.assertEqual(plan.update["wholesale_prices"], [])
        self.assertNotIn("price", plan.update)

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
