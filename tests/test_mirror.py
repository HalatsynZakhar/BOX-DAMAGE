import unittest
from unittest.mock import Mock, patch

from banner import VERSION
from mirror import (DEFAULTS, PACKAGING, Horoshop, changes_between, copy_coverage,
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
        self.assertTrue(plan.update["mod_title"]["ua"].endswith("Пошкоджена упаковка"))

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
        shop.catalog.side_effect = [products, observed]
        photos = Mock()
        report = run_sync(shop, photos, {**DEFAULTS, "exclusions": "A", "approved_banner": VERSION}, {}, apply=True)

        shop.update.assert_called_once_with(updates)
        shop.catalog.assert_called_with(["A", "B", "B-BOX-DMG"], fields=[PACKAGING])
        photos.stage.assert_not_called()
        self.assertEqual(report["packaging"], {"planned": 3, "verified": 3, "failed": 0})
        self.assertEqual(report["create"], 0)

    def test_unconfirmed_packaging_blocks_only_the_dependent_copy(self):
        shop = Mock()
        shop.catalog.side_effect = [[source()], [source()]]
        photos = Mock()
        report = run_sync(shop, photos, {**DEFAULTS, "approved_banner": VERSION}, {}, apply=True)
        self.assertEqual(report["packaging"], {"planned": 1, "verified": 0, "failed": 1})
        self.assertEqual(report["errors"][0]["article"], "A")
        self.assertEqual(report["create"], 0)
        photos.stage.assert_not_called()

    def test_preview_reports_blank_values_without_writing_them(self):
        shop = Mock()
        shop.catalog.return_value = [source()]
        report = run_sync(shop, Mock(), DEFAULTS, {})
        self.assertEqual(report["packaging"], {"planned": 1, "verified": 0, "failed": 0})
        self.assertEqual(report["create"], 1)
        shop.update.assert_not_called()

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
        self.assertFalse({"price", "price_old", "quantity", "presence", "display_in_showcase"} & plan.update.keys())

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
        self.assertEqual(plans[0].images, [parent["images"][1]])
        self.assertEqual(plans[0].update["price"], 2334)


if __name__ == "__main__":
    unittest.main()
