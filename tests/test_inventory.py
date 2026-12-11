import unittest
import os
import sqlite3
import app.database as db_mod
import app.inventory_logic as inv_logic

TEST_DB = os.path.join(os.path.dirname(__file__), "test_temp.db")

class TestInventoryQualityControls(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._orig_db = db_mod.DB_PATH
        db_mod.DB_PATH = TEST_DB
        db_mod.init_db()

    @classmethod
    def tearDownClass(cls):
        db_mod.DB_PATH = cls._orig_db
        if os.path.exists(TEST_DB):
            try:
                os.remove(TEST_DB)
            except Exception:
                pass

    def clean_table(self):
        conn = sqlite3.connect(TEST_DB, timeout=20)
        try:
            with conn:
                conn.execute("DELETE FROM items;")
        finally:
            conn.close()

    def setUp(self):
        self.clean_table()

    # Test 1: Valid item creation
    def test_add_item_success(self):
        success, msg = inv_logic.add_item("SKU-101", "Keyboard", "Peripherals", "10", "450.0", "5")
        self.assertTrue(success)
        self.assertIn("successfully", msg.lower())

    # Test 2: Poka-Yoke Regex Pattern rejection for malformed SKU
    def test_invalid_sku_format(self):
        with self.assertRaises(ValueError):
            inv_logic.validate_item_data("INVALID_SKU_123", "Monitor", "Display", "5", "5000")

    # Test 3: Poka-Yoke Lower Bound rejection for negative quantity
    def test_negative_quantity_rejection(self):
        with self.assertRaises(ValueError):
            inv_logic.validate_item_data("SKU-102", "Mouse", "Peripherals", "-5", "300")

    # Test 4: Poka-Yoke Boundary check for zero or negative price
    def test_non_positive_price_rejection(self):
        with self.assertRaises(ValueError):
            inv_logic.validate_item_data("SKU-103", "Mouse Pad", "Accessories", "10", "0")
        with self.assertRaises(ValueError):
            inv_logic.validate_item_data("SKU-104", "Mouse Pad", "Accessories", "10", "-50")

    # Test 5: Duplicate SKU prevention (SQLite UNIQUE constraint)
    def test_duplicate_sku_handling(self):
        inv_logic.add_item("SKU-105", "Webcam", "Electronics", "2", "1200", "1")
        success, msg = inv_logic.add_item("SKU-105", "Duplicate Webcam", "Electronics", "5", "1200", "1")
        self.assertFalse(success)
        self.assertIn("already exists", msg)

    # Test 6: Stock deduction preventing negative inventory
    def test_stock_deduction_lower_bound(self):
        inv_logic.add_item("SKU-106", "Cable", "Electronics", "5", "150", "2")
        success, msg = inv_logic.update_stock("SKU-106", -10)
        self.assertFalse(success)
        self.assertIn("insufficient stock", msg.lower())

    # Test 7: Case-insensitive & whitespace-trimmed name deduplication merges stock without changing price unless confirmed
    def test_duplicate_name_case_insensitive_merge_without_price_overwrite(self):
        inv_logic.add_item("SKU-2001", "Mechanical RGB Keyboard", "Peripherals", "10", "3499.0", "5")
        res = inv_logic.add_or_merge_item(
            "SKU-9999",
            "  mechanical rgb keyboard  ",
            "Peripherals",
            "6",
            "4500.0",
            "12",
            confirm_merge=True,
            update_pricing=False,
        )
        self.assertTrue(res["success"])
        self.assertTrue(res["merged"])
        self.assertEqual(res["sku"], "SKU-2001")
        items = inv_logic.get_all_items()
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0][4], 16)
        self.assertEqual(items[0][5], 3499.0)
        self.assertEqual(items[0][6], 5)

    # Test 8: Confirmation gate (confirm_merge=False) & strict no-overwrite protection during merge
    def test_duplicate_name_confirmation_gate_and_strict_no_overwrite(self):
        inv_logic.add_item("SKU-2002", "USB-C Dock", "Accessories", "5", "1500.0", "3")
        res_gate = inv_logic.add_or_merge_item(
            "SKU-2002", "usb-c dock", "Display", "5", "1750.0", "4", confirm_merge=False
        )
        self.assertFalse(res_gate["success"])
        self.assertTrue(res_gate["requires_confirmation"])
        self.assertEqual(res_gate["existing_item"]["quantity"], 5)

        res_merge = inv_logic.add_or_merge_item(
            "SKU-2002",
            "usb-c dock",
            "Display",
            "5",
            "1750.0",
            "4",
            confirm_merge=True,
            update_pricing=True,
        )
        self.assertTrue(res_merge["success"])
        self.assertTrue(res_merge["merged"])
        items = inv_logic.get_all_items()
        self.assertEqual(len(items), 1)
        # Stock incremented cleanly while category, unit_price, and reorder remain strictly locked
        self.assertEqual(items[0][3], "Accessories")
        self.assertEqual(items[0][4], 10)
        self.assertEqual(items[0][5], 1500.0)
        self.assertEqual(items[0][6], 3)

    # Test 9: Consistent SKU ascending order
    def test_ordered_by_sku_ascending(self):
        inv_logic.add_item("SKU-3010", "Item Ten", "Cat", "1", "100", "1")
        inv_logic.add_item("SKU-3002", "Item Two", "Cat", "1", "100", "1")
        inv_logic.add_item("SKU-3005", "Item Five", "Cat", "1", "100", "1")
        skus = [it[1] for it in inv_logic.get_all_items()]
        self.assertEqual(skus, ["SKU-3002", "SKU-3005", "SKU-3010"])

    # Test 10: Bulk stock modes (add, deduct, set) and negative guard
    def test_bulk_stock_modes_and_negative_guard(self):
        inv_logic.add_item("SKU-4001", "Bulk Test Unit", "Hardware", "10", "50", "5")
        ok_add, _ = inv_logic.update_stock("SKU-4001", mode="add", quantity=40, actor_username="tester")
        self.assertTrue(ok_add)
        item = [it for it in inv_logic.get_all_items() if it[1] == "SKU-4001"][0]
        self.assertEqual(item[4], 50)

        ok_ded, _ = inv_logic.update_stock("SKU-4001", mode="deduct", quantity=20, actor_username="tester")
        self.assertTrue(ok_ded)
        item = [it for it in inv_logic.get_all_items() if it[1] == "SKU-4001"][0]
        self.assertEqual(item[4], 30)

        ok_set, _ = inv_logic.update_stock("SKU-4001", mode="set", quantity=120, actor_username="tester")
        self.assertTrue(ok_set)
        item = [it for it in inv_logic.get_all_items() if it[1] == "SKU-4001"][0]
        self.assertEqual(item[4], 120)

        # Negative deduction must fail and keep stock at 120
        ok_bad, msg_bad = inv_logic.update_stock("SKU-4001", mode="deduct", quantity=150, actor_username="tester")
        self.assertFalse(ok_bad)
        self.assertIn("Insufficient stock: cannot reduce below 0", msg_bad)
        item = [it for it in inv_logic.get_all_items() if it[1] == "SKU-4001"][0]
        self.assertEqual(item[4], 120)

    # Test 11: Direct stock editing via update_item_details and negative guard
    def test_direct_stock_edit_and_negative_guard(self):
        inv_logic.add_item("SKU-4002", "Direct Edit Unit", "Hardware", "15", "20", "5")
        ok_upd, _ = inv_logic.update_item_details(
            "SKU-4002", "Direct Edit Unit Updated", "Hardware", "25", "10", quantity=75, actor_username="tester"
        )
        self.assertTrue(ok_upd)
        item = [it for it in inv_logic.get_all_items() if it[1] == "SKU-4002"][0]
        self.assertEqual(item[2], "Direct Edit Unit Updated")
        self.assertEqual(item[4], 75)
        self.assertEqual(item[5], 25.0)
        self.assertEqual(item[6], 10)

        ok_neg, msg_neg = inv_logic.update_item_details(
            "SKU-4002", "Direct Edit Unit Updated", "Hardware", "25", "10", quantity=-5, actor_username="tester"
        )
        self.assertFalse(ok_neg)
        self.assertIn("Insufficient stock: cannot reduce below 0", msg_neg)
        item = [it for it in inv_logic.get_all_items() if it[1] == "SKU-4002"][0]
        self.assertEqual(item[4], 75)

    # Test 12: Standardized category validation blocks gibberish & symbols
    def test_category_standardization_rejects_gibberish(self):
        for bad_cat in ("hjgf", "asdf", "@@@", "ab", "1234", "xxxx"):
            with self.assertRaises(ValueError):
                inv_logic.validate_item_data("SKU-5001", "Valid Product", bad_cat, "5", "100")

        self.assertEqual(inv_logic.validate_category("electronics"), "Electronics")
        self.assertEqual(inv_logic.validate_category("Office Supplies"), "Office Supplies")

    # Test 13: Price decimal precision check and Edit Item price/category audit
    def test_price_precision_and_edit_price_audit(self):
        with self.assertRaises(ValueError):
            inv_logic.validate_item_data("SKU-5002", "Precision Item", "Electronics", "5", "99.999")

        inv_logic.add_item("SKU-5003", "Audit Cable", "Accessories", "10", "250.00", "3")
        ok_bad_p, msg_bad_p = inv_logic.update_item_details(
            "SKU-5003", "Audit Cable", "Accessories", "250.125", "3", actor_username="auditor_mgr"
        )
        self.assertFalse(ok_bad_p)
        self.assertIn("2 decimal places", msg_bad_p)

        ok_edit, _ = inv_logic.update_item_details(
            "SKU-5003", "Audit Cable", "Networking", "325.50", "3", actor_username="mgr_user"
        )
        self.assertTrue(ok_edit)
        item = [it for it in inv_logic.get_all_items() if it[1] == "SKU-5003"][0]
        self.assertEqual(item[3], "Networking")
        self.assertEqual(item[5], 325.50)


if __name__ == "__main__":
    unittest.main()