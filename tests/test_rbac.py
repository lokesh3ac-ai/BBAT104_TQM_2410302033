import unittest
import json
import uuid
import os
import sqlite3
from app.desktop_web.server import app
import app.database as db_mod
from app.database import (
    init_db,
    get_connection,
    DEFAULT_DEMO_ADMIN,
    DEFAULT_DEMO_ADMIN_PW,
    DEFAULT_DEMO_MANAGER,
    DEFAULT_DEMO_MANAGER_PW,
    DEFAULT_DEMO_CASHIER,
    DEFAULT_DEMO_CASHIER_PW,
    DEFAULT_DEMO_AUDITOR,
    DEFAULT_DEMO_AUDITOR_PW,
    DEFAULT_DEMO_CLIENT,
    DEFAULT_DEMO_CLIENT_PW,
    DEFAULT_DEMO_VENDOR,
    DEFAULT_DEMO_VENDOR_PW,
    PRIMARY_VENDOR_NAME,
    SECONDARY_VENDOR_NAME,
)


class TestRoleBasedAccessControl(unittest.TestCase):
    def setUp(self):
        init_db()
        self.app = app.test_client()
        self.app.testing = True

    def test_demo_user_roles_authentication(self):
        """Verify all 6 pre-configured demo accounts authenticate, carry exact roles, and share parent store tenant_id."""
        expected = [
            (DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW, "Store Administrator"),
            (DEFAULT_DEMO_MANAGER, DEFAULT_DEMO_MANAGER_PW, "Inventory Manager"),
            (DEFAULT_DEMO_CASHIER, DEFAULT_DEMO_CASHIER_PW, "Billing Cashier"),
            (DEFAULT_DEMO_AUDITOR, DEFAULT_DEMO_AUDITOR_PW, "TQM Auditor"),
            (DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW, "B2B Customer"),
            (DEFAULT_DEMO_VENDOR, DEFAULT_DEMO_VENDOR_PW, "Supplier"),
        ]
        tenant_ids = set()
        for username, password, expected_role in expected:
            client = app.test_client()
            res = client.post("/api/auth/login", json={"username": username, "password": password})
            self.assertEqual(res.status_code, 200, f"Login failed for {username}")
            data = res.get_json()
            self.assertEqual(data["user"]["role"], expected_role)
            tenant_ids.add(data["user"]["tenant_id"])

        # All 6 roles must map to the exact same primary store tenant_id for synchronized inventory
        self.assertEqual(len(tenant_ids), 1)

    def test_safe_schema_migration_preserves_legacy_records(self):
        """Verify migrating an old 3-role users table to 6-role CHECK constraint preserves existing users and child items."""
        temp_db = os.path.join(os.path.dirname(__file__), "test_migration_rbac.db")
        if os.path.exists(temp_db):
            os.remove(temp_db)

        orig_db = db_mod.DB_PATH
        try:
            db_mod.DB_PATH = temp_db
            conn = sqlite3.connect(temp_db)
            conn.execute("""
                CREATE TABLE users (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE NOT NULL COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    store_name TEXT DEFAULT '',
                    store_owner_name TEXT DEFAULT '',
                    role TEXT CHECK(role IN ('Store Administrator', 'Inventory Manager', 'Billing Cashier')) NOT NULL DEFAULT 'Store Administrator',
                    is_active INTEGER DEFAULT 1,
                    created_by INTEGER REFERENCES users(id) ON DELETE CASCADE,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.execute("""
                CREATE TABLE items (
                    item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                    sku TEXT NOT NULL,
                    name TEXT NOT NULL,
                    category TEXT NOT NULL,
                    quantity INTEGER NOT NULL,
                    unit_price REAL NOT NULL,
                    reorder_level INTEGER NOT NULL DEFAULT 5,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                );
            """)
            conn.execute(
                "INSERT INTO users (id, username, password_hash, store_name, role) VALUES (10, 'legacyuser', 'hash', 'Legacy Store', 'Store Administrator')"
            )
            conn.execute(
                "INSERT INTO items (user_id, sku, name, category, quantity, unit_price) VALUES (10, 'SKU-LEG1', 'Legacy Item', 'Hardware', 12, 99.0)"
            )
            conn.commit()
            conn.close()

            # Execute migration
            init_db()

            conn2 = sqlite3.connect(temp_db)
            u = conn2.execute("SELECT username, role FROM users WHERE id = 10").fetchone()
            it = conn2.execute("SELECT sku, quantity FROM items WHERE user_id = 10").fetchone()
            new_roles = conn2.execute("SELECT username, role FROM users WHERE username IN ('auditor1', 'client1', 'vendor1')").fetchall()
            conn2.close()

            self.assertEqual(u, ("legacyuser", "Store Administrator"))
            self.assertEqual(it, ("SKU-LEG1", 12))
            self.assertEqual(len(new_roles), 3)
        finally:
            db_mod.DB_PATH = orig_db
            if os.path.exists(temp_db):
                try:
                    os.remove(temp_db)
                except Exception:
                    pass

    def test_admin_staff_management_lifecycle(self):
        """Store Administrator can create staff, toggle their status, and deactivated staff cannot login."""
        self.app.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_ADMIN,
            "password": DEFAULT_DEMO_ADMIN_PW
        })

        staff_user = f"csh_{uuid.uuid4().hex[:6]}"
        res_create = self.app.post("/api/staff/create", json={
            "username": staff_user,
            "password": "@Staff123",
            "role": "Billing Cashier"
        })
        self.assertEqual(res_create.status_code, 200)
        staff_id = res_create.get_json()["staff"]["id"]

        res_list = self.app.get("/api/staff")
        self.assertEqual(res_list.status_code, 200)
        self.assertIn(staff_id, [s["id"] for s in res_list.get_json()["staff"]])

        # Deactivate
        res_toggle = self.app.post("/api/staff/toggle-status", json={"staff_id": staff_id})
        self.assertEqual(res_toggle.status_code, 200)

        client_staff = app.test_client()
        res_staff_login = client_staff.post("/api/auth/login", json={
            "username": staff_user,
            "password": "@Staff123"
        })
        self.assertEqual(res_staff_login.status_code, 401)
        self.assertIn("deactivated", res_staff_login.get_json()["message"].lower())

        # Reactivate
        res_toggle_back = self.app.post("/api/staff/toggle-status", json={"staff_id": staff_id})
        self.assertEqual(res_toggle_back.status_code, 200)

        res_staff_login2 = client_staff.post("/api/auth/login", json={
            "username": staff_user,
            "password": "@Staff123"
        })
        self.assertEqual(res_staff_login2.status_code, 200)

    def test_inventory_manager_permissions_and_restrictions(self):
        """Inventory Manager can manage inventory, GRNs, Vendor Supply & Defect Tracker, but is blocked from logs, SQC, POS, Client Portal, and Staff."""
        client = app.test_client()
        client.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_MANAGER,
            "password": DEFAULT_DEMO_MANAGER_PW
        })

        sku = f"SKU-{uuid.uuid4().hex[:4].upper()}"
        res_add = client.post("/api/inventory/add", json={
            "sku": sku,
            "name": f"Manager Inwarded Item {sku}",
            "category": "Electronics",
            "quantity": 10,
            "unit_price": 500.0,
            "reorder_level": 5
        })
        self.assertEqual(res_add.status_code, 200)

        try:
            res_grn = client.post("/api/inventory/grn", json={
                "sku": sku,
                "supplier_name": PRIMARY_VENDOR_NAME,
                "received_qty": 15,
                "unit_cost": 420.0
            })
            self.assertEqual(res_grn.status_code, 200)
            self.assertEqual(res_grn.get_json()["new_stock"], 25)

            # Allowed workspaces: Vendor Supply Portal & Defect Tracker
            self.assertEqual(client.get("/api/vendor/replenishment").status_code, 200)
            self.assertEqual(client.get("/api/vendor/grns").status_code, 200)
            self.assertEqual(client.get("/api/bugs").status_code, 200)

            # Strictly blocked: Staff, Settings/Delete, Logs, SQC Analytics, POS, Client Portal -> 403 Forbidden
            self.assertEqual(client.get("/api/staff").status_code, 403)
            self.assertEqual(client.get("/api/logs").status_code, 403)
            self.assertEqual(client.post("/api/logs/clear").status_code, 403)
            self.assertEqual(client.get("/api/analytics/sqc").status_code, 403)
            self.assertEqual(client.get("/api/pos/history").status_code, 403)
            self.assertEqual(client.post("/api/auth/delete-account", json={"password": DEFAULT_DEMO_MANAGER_PW}).status_code, 403)
            self.assertEqual(client.get("/api/customer/invoices").status_code, 403)
        finally:
            conn_cl = get_connection()
            try:
                conn_cl.execute("DELETE FROM goods_receipts WHERE sku = ?", (sku,))
                conn_cl.execute("DELETE FROM items WHERE sku = ?", (sku,))
                conn_cl.commit()
            finally:
                conn_cl.close()

    def test_billing_cashier_pos_and_restrictions(self):
        """Billing Cashier has read-only catalog access, cannot edit/delete/add items, but can process checkout."""
        client = app.test_client()
        client.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_CASHIER,
            "password": DEFAULT_DEMO_CASHIER_PW
        })

        res_inv = client.get("/api/inventory")
        self.assertEqual(res_inv.status_code, 200)
        items = res_inv.get_json()["items"]
        self.assertGreater(len(items), 0)

        self.assertEqual(client.post("/api/inventory/add", json={"sku": "SKU-HACK", "name": "Disallowed", "category": "X", "quantity": 1, "unit_price": 10.0}).status_code, 403)
        self.assertEqual(client.delete("/api/inventory/delete/SKU-1002").status_code, 403)
        self.assertEqual(client.post("/api/inventory/stock", json={"sku": "SKU-1002", "delta": 5}).status_code, 403)
        self.assertEqual(client.get("/api/bugs").status_code, 403)
        self.assertEqual(client.get("/api/logs").status_code, 403)
        self.assertEqual(client.get("/api/analytics/sqc").status_code, 403)

        test_item = next(i for i in items if i["quantity"] > 1)
        initial_stock = test_item["quantity"]
        res_checkout = client.post("/api/pos/checkout", json={
            "customer_name": "Test Customer",
            "payment_method": "Card",
            "items": [{"sku": test_item["sku"], "quantity": 1}],
            "discount": 0.0
        })
        self.assertEqual(res_checkout.status_code, 200)
        chk_data = res_checkout.get_json()
        self.assertIn("INV-", chk_data["invoice_number"])

        res_inv_after = client.get("/api/inventory")
        items_after = {it["sku"]: it["quantity"] for it in res_inv_after.get_json()["items"]}
        self.assertEqual(items_after[test_item["sku"]], initial_stock - 1)

    def test_tqm_auditor_read_only_analytics_and_restrictions(self):
        """Role 4: TQM Auditor can read bugs, logs, SQC Pareto & export audit CSV, but cannot mutate anything."""
        client = app.test_client()
        res_login = client.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_AUDITOR,
            "password": DEFAULT_DEMO_AUDITOR_PW
        })
        self.assertEqual(res_login.status_code, 200)
        self.assertEqual(res_login.get_json()["user"]["role"], "TQM Auditor")

        # Allowed read-only endpoints
        res_bugs = client.get("/api/bugs")
        self.assertEqual(res_bugs.status_code, 200)
        bugs = res_bugs.get_json()["bugs"]
        self.assertGreater(len(bugs), 0)

        res_logs = client.get("/api/logs")
        self.assertEqual(res_logs.status_code, 200)

        res_sqc = client.get("/api/analytics/sqc")
        self.assertEqual(res_sqc.status_code, 200)
        sqc_data = res_sqc.get_json()
        self.assertIn("pareto", sqc_data)
        self.assertIn("summary", sqc_data)

        res_csv = client.get("/api/audit/export/csv")
        self.assertEqual(res_csv.status_code, 200)
        self.assertIn("Bug ID,Module,Defect Classification", res_csv.get_data(as_text=True))

        # Strictly blocked mutation & restricted routes (403 Forbidden + logs Poka-Yoke security event)
        self.assertEqual(client.post("/api/bugs/status", json={"bug_id": bugs[0]["id"], "status": "Resolved"}).status_code, 403)
        self.assertEqual(client.post("/api/bugs/clear-resolved").status_code, 403)
        self.assertEqual(client.delete(f"/api/bugs/{bugs[0]['id']}").status_code, 403)
        self.assertEqual(client.post("/api/logs/clear").status_code, 403)
        self.assertEqual(client.post("/api/inventory/add", json={"sku": "SKU-AUD1", "name": "Bad", "category": "X", "quantity": 1, "unit_price": 10}).status_code, 403)
        self.assertEqual(client.post("/api/pos/checkout", json={"items": [{"sku": "SKU-1002", "quantity": 1}]}).status_code, 403)
        self.assertEqual(client.get("/api/staff").status_code, 403)

    def test_b2b_customer_portal_isolation_and_live_catalog(self):
        """Role 5: B2B Customer views live retail catalog without supplier costs, sees ONLY own invoices & balance."""
        client = app.test_client()
        res_login = client.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_CLIENT,
            "password": DEFAULT_DEMO_CLIENT_PW
        })
        self.assertEqual(res_login.status_code, 200)
        self.assertEqual(res_login.get_json()["user"]["role"], "B2B Customer")

        # Catalog check: real-time items present, NO supplier_name / unit_cost exposed
        res_cat = client.get("/api/customer/catalog")
        self.assertEqual(res_cat.status_code, 200)
        catalog = res_cat.get_json()["catalog"]
        self.assertGreater(len(catalog), 0)
        for item in catalog:
            self.assertNotIn("supplier_name", item)
            self.assertIn(item["availability"], ("In Stock", "Low Stock", "Out of Stock"))

        # Own invoices & outstanding balance
        res_inv = client.get("/api/customer/invoices")
        self.assertEqual(res_inv.status_code, 200)
        inv_data = res_inv.get_json()
        self.assertGreaterEqual(inv_data["customer"]["outstanding_balance"], 0.0)
        self.assertGreater(len(inv_data["invoices"]), 0)
        own_invoice_no = inv_data["invoices"][0]["invoice_number"]
        self.assertEqual(client.get(f"/api/customer/receipt/{own_invoice_no}").status_code, 200)

        # Foreign retail order isolation: create a walk-in retail invoice via Cashier and verify client1 CANNOT read it
        cashier = app.test_client()
        cashier.post("/api/auth/login", json={"username": DEFAULT_DEMO_CASHIER, "password": DEFAULT_DEMO_CASHIER_PW})
        chk = cashier.post("/api/pos/checkout", json={
            "customer_name": "Random Retail Person",
            "payment_method": "Cash",
            "items": [{"sku": "SKU-1002", "quantity": 1}]
        }).get_json()
        foreign_inv = chk["invoice_number"]

        res_foreign = client.get(f"/api/customer/receipt/{foreign_inv}")
        self.assertEqual(res_foreign.status_code, 403)

        # Blocked internal routes (including raw /api/inventory and /api/stats)
        self.assertEqual(client.get("/api/inventory").status_code, 403)
        self.assertEqual(client.get("/api/stats").status_code, 403)
        self.assertEqual(client.get("/api/bugs").status_code, 403)
        self.assertEqual(client.get("/api/logs").status_code, 403)
        self.assertEqual(client.get("/api/inventory/grn/history").status_code, 403)
        self.assertEqual(client.post("/api/inventory/stock", json={"sku": "SKU-1002", "delta": 1}).status_code, 403)

    def test_supplier_portal_isolation_and_grn_replenishment(self):
        """Role 6: Supplier sees ONLY own supplied items/alerts & own GRNs, without retail prices or other vendors."""
        vendor = app.test_client()
        res_login = vendor.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_VENDOR,
            "password": DEFAULT_DEMO_VENDOR_PW
        })
        self.assertEqual(res_login.status_code, 200)
        self.assertEqual(res_login.get_json()["user"]["role"], "Supplier")

        res_rep = vendor.get("/api/vendor/replenishment")
        self.assertEqual(res_rep.status_code, 200)
        rep_data = res_rep.get_json()
        self.assertEqual(rep_data["vendor"]["vendor_name"], PRIMARY_VENDOR_NAME)
        self.assertGreater(len(rep_data["supplied_items"]), 0)
        self.assertGreater(len(rep_data["low_stock_alerts"]), 0)
        for item in rep_data["supplied_items"]:
            # Must NOT expose retail selling price
            self.assertNotIn("unit_price", item)
            # Must NOT include secondary vendor's exclusive SKU-1004 / SKU-1007 / SKU-1008
            self.assertNotIn(item["sku"], ("SKU-1004", "SKU-1007", "SKU-1008"))

        res_grns = vendor.get("/api/vendor/grns")
        self.assertEqual(res_grns.status_code, 200)
        grns = res_grns.get_json()["grns"]
        self.assertGreater(len(grns), 0)
        for g in grns:
            self.assertEqual(g["supplier_name"], PRIMARY_VENDOR_NAME)
            self.assertNotEqual(g["supplier_name"], SECONDARY_VENDOR_NAME)

        # Blocked internal & mutation routes
        self.assertEqual(vendor.get("/api/inventory").status_code, 403)
        self.assertEqual(vendor.get("/api/stats").status_code, 403)
        self.assertEqual(vendor.get("/api/pos/history").status_code, 403)
        self.assertEqual(vendor.get("/api/bugs").status_code, 403)
        self.assertEqual(vendor.post("/api/inventory/grn", json={"sku": "SKU-1003", "supplier_name": PRIMARY_VENDOR_NAME, "received_qty": 10, "unit_cost": 100}).status_code, 403)

    def test_cross_role_real_time_inventory_synchronization(self):
        """Verify live inventory updates by Cashier & Manager immediately sync across Customer & Vendor portals."""
        cashier = app.test_client()
        manager = app.test_client()
        client = app.test_client()
        vendor = app.test_client()

        cashier.post("/api/auth/login", json={"username": DEFAULT_DEMO_CASHIER, "password": DEFAULT_DEMO_CASHIER_PW})
        manager.post("/api/auth/login", json={"username": DEFAULT_DEMO_MANAGER, "password": DEFAULT_DEMO_MANAGER_PW})
        client.post("/api/auth/login", json={"username": DEFAULT_DEMO_CLIENT, "password": DEFAULT_DEMO_CLIENT_PW})
        vendor.post("/api/auth/login", json={"username": DEFAULT_DEMO_VENDOR, "password": DEFAULT_DEMO_VENDOR_PW})

        # Baseline stock for SKU-1005 (supplied by Apex Electronics Ltd)
        before_cat = {i["sku"]: i["quantity"] for i in client.get("/api/customer/catalog").get_json()["catalog"]}
        qty_before = before_cat["SKU-1005"]

        # 1. Cashier sells 2 units of SKU-1005 to B2B Customer (client1) on Credit
        cust_list = cashier.get("/api/customers").get_json()["customers"]
        c1_id = cust_list[0]["customer_id"]
        res_sale = cashier.post("/api/pos/checkout", json={
            "customer_id": c1_id,
            "payment_method": "Credit",
            "items": [{"sku": "SKU-1005", "quantity": 2}],
        })
        self.assertEqual(res_sale.status_code, 200)
        inv_num = res_sale.get_json()["invoice_number"]

        # 2. Verify B2B Customer sees decreased stock AND the new invoice immediately
        after_cat = {i["sku"]: i["quantity"] for i in client.get("/api/customer/catalog").get_json()["catalog"]}
        self.assertEqual(after_cat["SKU-1005"], qty_before - 2)
        client_invs = [x["invoice_number"] for x in client.get("/api/customer/invoices").get_json()["invoices"]]
        self.assertIn(inv_num, client_invs)

        # 3. Verify Supplier sees exact decreased stock too
        vendor_items = {i["sku"]: i["quantity"] for i in vendor.get("/api/vendor/replenishment").get_json()["supplied_items"]}
        self.assertEqual(vendor_items["SKU-1005"], qty_before - 2)

        # 4. Manager inwards +5 units via GRN -> Supplier & Customer both see qty_before + 3 immediately
        res_grn = manager.post("/api/inventory/grn", json={
            "sku": "SKU-1005",
            "supplier_name": PRIMARY_VENDOR_NAME,
            "received_qty": 5,
            "unit_cost": 610.0,
        })
        self.assertEqual(res_grn.status_code, 200)
        grn_num = res_grn.get_json()["grn_number"]

        vendor_items2 = {i["sku"]: i["quantity"] for i in vendor.get("/api/vendor/replenishment").get_json()["supplied_items"]}
        self.assertEqual(vendor_items2["SKU-1005"], qty_before + 3)
        vendor_grns = [g["grn_number"] for g in vendor.get("/api/vendor/grns").get_json()["grns"]]
        self.assertIn(grn_num, vendor_grns)

    def test_pos_insufficient_stock_rejection(self):
        """Poka-yoke: Cashier cannot sell more stock than is available."""
        client = app.test_client()
        client.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_CASHIER,
            "password": DEFAULT_DEMO_CASHIER_PW
        })

        res_checkout = client.post("/api/pos/checkout", json={
            "customer_name": "Greedy Buyer",
            "payment_method": "Cash",
            "items": [{"sku": "SKU-1002", "quantity": 999999}],
            "discount": 0.0
        })
        self.assertEqual(res_checkout.status_code, 400)
        self.assertIn("insufficient stock", res_checkout.get_json()["message"].lower())

    def test_strict_sidebar_matrix_and_unauthorized_view_guard(self):
        """Verify Store Administrator accesses all 8 workspaces, UI guard defines strict matrix, and direct blocked navigation returns 403 & logs event."""
        admin = app.test_client()
        admin.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_ADMIN,
            "password": DEFAULT_DEMO_ADMIN_PW
        })

        # Store Administrator must have unrestricted backend access across all 8 workspace APIs
        for ep in (
            "/api/inventory",
            "/api/pos/history",
            "/api/bugs",
            "/api/analytics/sqc",
            "/api/logs",
            "/api/customer/catalog",
            "/api/customer/invoices",
            "/api/vendor/replenishment",
            "/api/vendor/grns",
            "/api/staff",
        ):
            self.assertEqual(admin.get(ep).status_code, 200, f"Admin blocked from {ep}")

        # Verify UI template contains strict sidebar matrix and automatic default landing tabs
        html = admin.get("/").get_data(as_text=True)
        self.assertIn("'Inventory Manager': ['inventory', 'vendor-portal', 'bugs']", html)
        self.assertIn("'Billing Cashier': ['inventory', 'pos']", html)
        self.assertIn("'TQM Auditor': ['bugs', 'sqc', 'logs']", html)
        self.assertIn("'B2B Customer': ['client-portal']", html)
        self.assertIn("'Supplier': ['vendor-portal']", html)
        self.assertIn("switchView('bugs')", html)
        self.assertIn("switchView('pos')", html)
        self.assertIn("switchView('client-portal')", html)
        self.assertIn("switchView('vendor-portal')", html)

        # Direct unauthorized workspace navigation probe returns 403 & writes to system_errors.log
        cashier = app.test_client()
        cashier.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_CASHIER,
            "password": DEFAULT_DEMO_CASHIER_PW
        })
        res_guard = cashier.post("/api/security/unauthorized-view", json={"view": "settings"})
        self.assertEqual(res_guard.status_code, 403)
        self.assertIn("403 Forbidden", res_guard.get_json()["message"])

        logs_data = admin.get("/api/logs").get_json()["logs"]
        self.assertTrue(any("cashier1" in line and "settings" in line and "403 Forbidden" in line for line in logs_data))

    def test_api_catalog_deduplication_merge_and_kpi_sync(self):
        """Verify Scenario A (name match -> confirmation + merge + audit log + constant TOTAL SKUs) and Scenario B (duplicate SKU blocked + bug logged)."""
        admin = app.test_client()
        admin.post("/api/auth/login", json={
            "username": DEFAULT_DEMO_ADMIN,
            "password": DEFAULT_DEMO_ADMIN_PW
        })

        stats_before = admin.get("/api/stats").get_json()["inventory"]
        inv_before = {i["sku"]: i for i in admin.get("/api/inventory").get_json()["items"]}
        kb = inv_before["SKU-1002"]

        # Scenario A step 1: submit case-insensitive duplicate name with confirm_merge=False -> HTTP 409 gate
        res_gate = admin.post("/api/inventory/add", json={
            "sku": "SKU-9998",
            "name": "  mechanical rgb keyboard ",
            "category": "Peripherals",
            "quantity": 4,
            "unit_price": 9999.0,
            "reorder_level": 10,
            "confirm_merge": False,
        })
        self.assertEqual(res_gate.status_code, 409)
        gate_json = res_gate.get_json()
        self.assertTrue(gate_json["requires_confirmation"])
        self.assertEqual(gate_json["existing_item"]["sku"], "SKU-1002")

        # Scenario A step 2: confirm merge without pricing overwrite
        res_merge = admin.post("/api/inventory/add", json={
            "sku": "SKU-9998",
            "name": "  mechanical rgb keyboard ",
            "category": "Peripherals",
            "quantity": 4,
            "unit_price": 9999.0,
            "reorder_level": 10,
            "confirm_merge": True,
            "update_pricing": False,
        })
        self.assertEqual(res_merge.status_code, 200)
        merge_json = res_merge.get_json()
        self.assertTrue(merge_json["merged"])
        self.assertEqual(merge_json["sku"], "SKU-1002")

        # Verify KPI totals: TOTAL SKUs unchanged, TOTAL STOCK +4, VALUATION + 4 * original price
        stats_after = admin.get("/api/stats").get_json()["inventory"]
        self.assertEqual(stats_after["total_skus"], stats_before["total_skus"])
        self.assertEqual(stats_after["total_units"], stats_before["total_units"] + 4)
        self.assertAlmostEqual(
            stats_after["total_valuation"],
            stats_before["total_valuation"] + (4 * kb["unit_price"]),
            places=2,
        )

        # Verify StockMerge audit event logged in Live Audit Console
        logs = admin.get("/api/logs").get_json()["logs"]
        self.assertTrue(any("[StockMerge]" in l and "SKU-1002" in l for l in logs))

        # Scenario B: Different name + duplicate SKU -> blocked + logged in Defect Tracker
        res_dup_sku = admin.post("/api/inventory/add", json={
            "sku": "SKU-1002",
            "name": f"Unique Gadget {uuid.uuid4().hex[:5]}",
            "category": "Peripherals",
            "quantity": 3,
            "unit_price": 500.0,
            "confirm_merge": False,
        })
        self.assertEqual(res_dup_sku.status_code, 400)
        self.assertIn("Duplicate SKU Code detected", res_dup_sku.get_json()["message"])
        bugs = admin.get("/api/bugs").get_json()["bugs"]
        self.assertTrue(any(b["defect_type"] == "DuplicateSKU" and "SKU-1002" in b["description"] for b in bugs))

    def _login(self, username, password):
        client = app.test_client()
        client.testing = True
        res = client.post("/api/auth/login", json={"username": username, "password": password})
        self.assertEqual(res.status_code, 200, f"Login failed for {username}")
        return client

    def test_bulk_stock_controls_rbac_and_poka_yoke(self):
        admin = self._login(DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW)
        manager = self._login(DEFAULT_DEMO_MANAGER, DEFAULT_DEMO_MANAGER_PW)
        cashier = self._login(DEFAULT_DEMO_CASHIER, DEFAULT_DEMO_CASHIER_PW)
        auditor = self._login(DEFAULT_DEMO_AUDITOR, DEFAULT_DEMO_AUDITOR_PW)
        client = self._login(DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW)
        vendor = self._login(DEFAULT_DEMO_VENDOR, DEFAULT_DEMO_VENDOR_PW)

        # UI controls presence check
        html_res = admin.get("/")
        self.assertEqual(html_res.status_code, 200)
        html_text = html_res.get_data(as_text=True)
        for token in ("applyDetailBulkStock()", "detail-bulk-mode", "detail-bulk-qty", "edit-qty", "edit-stock-preview"):
            self.assertIn(token, html_text)

        # Create an isolated test SKU to manipulate without altering baseline demo stock
        test_sku = f"SKU-BK{uuid.uuid4().hex[:5].upper()}"
        res_add = admin.post("/api/inventory/add", json={
            "sku": test_sku,
            "name": f"Bulk Sync Item {test_sku}",
            "category": "Electronics",
            "quantity": 10,
            "unit_price": 100.0,
            "reorder_level": 5,
            "supplier_name": "Apex Semiconductors",
        })
        self.assertEqual(res_add.status_code, 200)

        try:
            # 1) Manager bulk stock add (+40 => 50), deduct (-15 => 35), set (=60)
            r1 = manager.post("/api/inventory/stock", json={"sku": test_sku, "mode": "add", "quantity": 40})
            self.assertEqual(r1.status_code, 200)
            r2 = manager.post("/api/inventory/stock", json={"sku": test_sku, "mode": "deduct", "quantity": 15})
            self.assertEqual(r2.status_code, 200)
            r3 = manager.post("/api/inventory/stock", json={"sku": test_sku, "mode": "set", "quantity": 60})
            self.assertEqual(r3.status_code, 200)

            # Verify live sync across inventory API, KPIs, and Customer Catalog portal
            inv_items = admin.get("/api/inventory").get_json()["items"]
            target = [it for it in inv_items if it["sku"] == test_sku][0]
            self.assertEqual(target["quantity"], 60)

            cat_items = client.get("/api/customer/catalog").get_json()["catalog"]
            cat_target = [it for it in cat_items if it["sku"] == test_sku][0]
            self.assertEqual(cat_target["quantity"], 60)

            # 2) Direct Pencil Icon Edit with quantity (60 -> 85)
            r_edit = admin.post("/api/inventory/update", json={
                "sku": test_sku,
                "name": f"Bulk Sync Item {test_sku}",
                "category": "Electronics",
                "unit_price": 100.0,
                "reorder_level": 5,
                "quantity": 85,
                "supplier_name": "Apex Semiconductors",
            })
            self.assertEqual(r_edit.status_code, 200)

            inv_items_after = admin.get("/api/inventory").get_json()["items"]
            target_after = [it for it in inv_items_after if it["sku"] == test_sku][0]
            self.assertEqual(target_after["quantity"], 85)

            # Verify Live Audit Console logs record StockUpdate & BulkStockEdit
            logs = admin.get("/api/logs").get_json()["logs"]
            log_blob = "\n".join(logs)
            self.assertIn("[StockUpdate]", log_blob)
            self.assertIn("[BulkStockEdit]", log_blob)
            self.assertIn(test_sku, log_blob)

            # 3) Poka-Yoke lower bound rejection (< 0) on both endpoints + defect logging
            r_neg_bulk = admin.post("/api/inventory/stock", json={"sku": test_sku, "mode": "deduct", "quantity": 500})
            self.assertEqual(r_neg_bulk.status_code, 400)
            self.assertIn("Insufficient stock: cannot reduce below 0", r_neg_bulk.get_json()["message"])

            r_neg_edit = admin.post("/api/inventory/update", json={
                "sku": test_sku,
                "name": f"Bulk Sync Item {test_sku}",
                "category": "Electronics",
                "unit_price": 100.0,
                "reorder_level": 5,
                "quantity": -10,
            })
            self.assertEqual(r_neg_edit.status_code, 400)
            self.assertIn("Insufficient stock: cannot reduce below 0", r_neg_edit.get_json()["message"])

            # Verify DB unchanged at 85 and NegativeStockAttempt trapped in Defect Tracker
            inv_items_final = admin.get("/api/inventory").get_json()["items"]
            self.assertEqual([it for it in inv_items_final if it["sku"] == test_sku][0]["quantity"], 85)
            bugs = admin.get("/api/bugs").get_json()["bugs"]
            self.assertTrue(any(b["defect_type"] == "NegativeStockAttempt" and test_sku in b["description"] for b in bugs))

            # 4) Strict RBAC enforcement: Cashier, Auditor, Customer, Supplier get 403 on both routes
            for restricted_client in (cashier, auditor, client, vendor):
                rs = restricted_client.post("/api/inventory/stock", json={"sku": test_sku, "mode": "add", "quantity": 5})
                self.assertEqual(rs.status_code, 403)
                ru = restricted_client.post("/api/inventory/update", json={
                    "sku": test_sku,
                    "name": f"Bulk Sync Item {test_sku}",
                    "category": "Electronics",
                    "unit_price": 100.0,
                    "reorder_level": 5,
                    "quantity": 99,
                })
                self.assertEqual(ru.status_code, 403)
        finally:
            admin.delete(f"/api/inventory/delete/{test_sku}")

    def test_portal_and_defect_deep_link_modals_and_rbac(self):
        admin = self._login(DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW)
        manager = self._login(DEFAULT_DEMO_MANAGER, DEFAULT_DEMO_MANAGER_PW)
        cashier = self._login(DEFAULT_DEMO_CASHIER, DEFAULT_DEMO_CASHIER_PW)
        auditor = self._login(DEFAULT_DEMO_AUDITOR, DEFAULT_DEMO_AUDITOR_PW)
        client = self._login(DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW)
        vendor = self._login(DEFAULT_DEMO_VENDOR, DEFAULT_DEMO_VENDOR_PW)

        # 1) HTML modal & interactive handler checks
        html = admin.get("/").get_data(as_text=True)
        for token in (
            "clientProductModal",
            "vendorSupplyModal",
            "vendorGrnModal",
            "bugDetailModal",
            "openClientProductModal",
            "openVendorSupplyModal",
            "openVendorGrnModal",
            "openBugDetailModal",
            "requestProductQuote",
            "cursor-pointer",
        ):
            self.assertIn(token, html)

        # 2) Client Portal Deep Link: Product Specification & Purchase History (no supplier/cost/margin leaked)
        cat = client.get("/api/customer/catalog").get_json()["catalog"]
        self.assertGreater(len(cat), 0)
        sample_sku = cat[0]["sku"]

        p_res = client.get(f"/api/customer/product/{sample_sku}")
        self.assertEqual(p_res.status_code, 200)
        p_json = p_res.get_json()
        self.assertEqual(p_json["product"]["sku"], sample_sku)
        self.assertIn("availability", p_json["product"])
        self.assertIn("reorder_status", p_json["product"])
        self.assertNotIn("supplier_name", p_json["product"])
        self.assertNotIn("unit_cost", p_json["product"])
        self.assertIn("order_count", p_json["purchase_history"])
        self.assertIn("last_order_date", p_json["purchase_history"])

        q_res = client.post("/api/customer/quote-request", json={"sku": sample_sku, "requested_qty": 12})
        self.assertEqual(q_res.status_code, 200)
        q_json = q_res.get_json()
        self.assertIn(sample_sku, q_json["message"])
        req_id = q_json["order_request"]["id"]
        conn_cleanup = get_connection()
        try:
            conn_cleanup.execute("DELETE FROM b2b_order_requests WHERE id = ?", (req_id,))
            conn_cleanup.commit()
        finally:
            conn_cleanup.close()

        for blocked in (vendor, auditor, cashier, manager):
            self.assertEqual(blocked.get(f"/api/customer/product/{sample_sku}").status_code, 403)

        # 3) Vendor Supply Portal Deep Links: Supply Detail & GRN Audit + Strict Isolation
        v_rep = vendor.get("/api/vendor/replenishment").get_json()
        v_items = v_rep["supplied_items"]
        self.assertGreater(len(v_items), 0)
        v_sku = v_items[0]["sku"]

        v_item_res = vendor.get(f"/api/vendor/item/{v_sku}")
        self.assertEqual(v_item_res.status_code, 200)
        v_item_json = v_item_res.get_json()
        self.assertEqual(v_item_json["item"]["sku"], v_sku)
        self.assertNotIn("unit_price", v_item_json["item"])
        self.assertIn("last_grn_date", v_item_json["supply_history"])

        v_grns = vendor.get("/api/vendor/grns").get_json()["grns"]
        self.assertGreater(len(v_grns), 0)
        grn_num = v_grns[0]["grn_number"]
        grn_res = vendor.get(f"/api/vendor/grn/{grn_num}")
        self.assertEqual(grn_res.status_code, 200)
        grn_json = grn_res.get_json()["grn"]
        self.assertEqual(grn_json["grn_number"], grn_num)
        self.assertIn("total_cost", grn_json)
        self.assertIn("inwarded_by", grn_json)

        # Vendor cannot view another vendor's GRN (403 Forbidden)
        all_admin_grns = admin.get("/api/vendor/grns").get_json()["grns"]
        foreign_grns = [g for g in all_admin_grns if g["supplier_name"] != PRIMARY_VENDOR_NAME]
        if foreign_grns:
            f_res = vendor.get(f"/api/vendor/grn/{foreign_grns[0]['grn_number']}")
            self.assertEqual(f_res.status_code, 403)

        for blocked in (client, auditor, cashier):
            self.assertEqual(blocked.get(f"/api/vendor/item/{v_sku}").status_code, 403)
            self.assertEqual(blocked.get(f"/api/vendor/grn/{grn_num}").status_code, 403)

        # 4) Defect Tracker Deep Link: Root Cause & TQM Classification + Role-Aware Mutability
        bugs = admin.get("/api/bugs").get_json()["bugs"]
        self.assertGreater(len(bugs), 0)
        bug_id = bugs[0]["id"]

        b_admin = admin.get(f"/api/bugs/{bug_id}").get_json()["bug"]
        self.assertTrue(b_admin["can_mutate"])
        self.assertTrue(bool(b_admin["sqc_category"]))
        self.assertTrue(bool(b_admin["corrective_action"]))

        b_auditor_res = auditor.get(f"/api/bugs/{bug_id}")
        self.assertEqual(b_auditor_res.status_code, 200)
        b_auditor = b_auditor_res.get_json()["bug"]
        self.assertFalse(b_auditor["can_mutate"])
        self.assertEqual(auditor.post("/api/bugs/status", json={"bug_id": bug_id, "status": "Resolved"}).status_code, 403)

        for blocked in (client, vendor, cashier):
            self.assertEqual(blocked.get(f"/api/bugs/{bug_id}").status_code, 403)

    def test_poka_yoke_merge_lock_category_validation_and_price_audit(self):
        admin = self._login(DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW)
        client = self._login(DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW)
        cashier = self._login(DEFAULT_DEMO_CASHIER, DEFAULT_DEMO_CASHIER_PW)

        # 1) HTML controls for Field-Lock, Category Select & Valuation Preview exist
        html = admin.get("/").get_data(as_text=True)
        for token in (
            "add-merge-lock-banner",
            "syncAddMergeLock",
            "setAddMasterFieldsLock",
            "edit-price-preview",
            "updateEditImpactPreview",
            "Office Supplies",
        ):
            self.assertIn(token, html)

        # 2) Gibberish category rejected + logged in Defect Tracker
        gib_sku = f"SKU-GB{uuid.uuid4().hex[:5].upper()}"
        r_gib = admin.post("/api/inventory/add", json={
            "sku": gib_sku,
            "name": "Gibberish Test Item",
            "category": "hjgf",
            "quantity": 5,
            "unit_price": 100.0,
        })
        self.assertEqual(r_gib.status_code, 400)
        self.assertIn("Invalid category", r_gib.get_json()["message"])
        bugs = admin.get("/api/bugs").get_json()["bugs"]
        self.assertTrue(any(gib_sku in b["description"] and "hjgf" in b["description"] for b in bugs))

        # 3) Create isolated item, merge with conflicting price/category, verify master values remain untouched
        iso_sku = f"SKU-LK{uuid.uuid4().hex[:5].upper()}"
        iso_name = f"Locked Catalog Item {iso_sku}"
        r_ok = admin.post("/api/inventory/add", json={
            "sku": iso_sku,
            "name": iso_name,
            "category": "Electronics",
            "quantity": 10,
            "unit_price": 500.0,
            "reorder_level": 4,
            "supplier_name": PRIMARY_VENDOR_NAME,
        })
        self.assertEqual(r_ok.status_code, 200)

        try:
            r_merge = admin.post("/api/inventory/add", json={
                "sku": "SKU-9991",
                "name": iso_name.lower(),
                "category": "Audio",
                "quantity": 5,
                "unit_price": 9999.0,
                "reorder_level": 99,
                "confirm_merge": True,
                "update_pricing": True,
            })
            self.assertEqual(r_merge.status_code, 200)
            merged_item = r_merge.get_json()["item"]
            self.assertEqual(merged_item["sku"], iso_sku)
            self.assertEqual(merged_item["quantity"], 15)
            self.assertEqual(merged_item["category"], "Electronics")
            self.assertEqual(merged_item["unit_price"], 500.0)
            self.assertEqual(merged_item["reorder_level"], 4)

            # 4) Safe Price & Category Update via Edit Item API logs [PriceAudit] & syncs Client/Cashier views
            r_edit = admin.post("/api/inventory/update", json={
                "sku": iso_sku,
                "name": iso_name,
                "category": "Peripherals",
                "quantity": 15,
                "unit_price": 625.50,
                "reorder_level": 4,
            })
            self.assertEqual(r_edit.status_code, 200)

            logs_blob = "\n".join(admin.get("/api/logs").get_json()["logs"])
            self.assertIn("[PriceAudit]", logs_blob)
            self.assertIn(iso_sku, logs_blob)
            self.assertIn("500.00", logs_blob)
            self.assertIn("625.50", logs_blob)

            # Live sync check in Client Portal & Cashier catalog
            cat_match = [it for it in client.get("/api/customer/catalog").get_json()["catalog"] if it["sku"] == iso_sku][0]
            self.assertEqual(cat_match["unit_price"], 625.50)
            self.assertEqual(cat_match["category"], "Peripherals")
            self.assertEqual(cat_match["quantity"], 15)

            cashier_match = [it for it in cashier.get("/api/inventory").get_json()["items"] if it["sku"] == iso_sku][0]
            self.assertEqual(cashier_match["unit_price"], 625.50)
            self.assertEqual(cashier_match["category"], "Peripherals")
        finally:
            admin.delete(f"/api/inventory/delete/{iso_sku}")

    def test_vendor_dispatch_notice_maker_checker_and_rbac(self):
        admin = self._login(DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW)
        manager = self._login(DEFAULT_DEMO_MANAGER, DEFAULT_DEMO_MANAGER_PW)
        cashier = self._login(DEFAULT_DEMO_CASHIER, DEFAULT_DEMO_CASHIER_PW)
        auditor = self._login(DEFAULT_DEMO_AUDITOR, DEFAULT_DEMO_AUDITOR_PW)
        client = self._login(DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW)
        vendor = self._login(DEFAULT_DEMO_VENDOR, DEFAULT_DEMO_VENDOR_PW)

        # 1) HTML check: Maker-Checker UI elements & strict sidebar visibility helper
        html = admin.get("/").get_data(as_text=True)
        for token in (
            "vs-dispatch-btn",
            "sendVendorDispatchNotice",
            "Status indicator — stock below reorder threshold",
            "Dispatch Notice Sent (Awaiting Store GRN)",
            "grn-pending-dispatches-section",
            "verifyVendorDispatch",
            "rejectVendorDispatch",
            "setElemVisible",
        ):
            self.assertIn(token, html)

        # 2) Isolated End-to-End Maker-Checker Supply Loop (Vendor Dispatch -> Pending Queue -> 1-Click Verify GRN)
        loop_sku = f"SKU-MC{uuid.uuid4().hex[:5].upper()}"
        res_add = admin.post("/api/inventory/add", json={
            "sku": loop_sku,
            "name": f"MakerChecker Monitor {loop_sku}",
            "category": "Display",
            "quantity": 3,
            "unit_price": 18500.0,
            "reorder_level": 5,
            "supplier_name": PRIMARY_VENDOR_NAME,
        })
        self.assertEqual(res_add.status_code, 200)

        try:
            # Maker step: Vendor sends Dispatch Notice (+7 recommended)
            res_dispatch = vendor.post("/api/vendor/dispatch-notice", json={"sku": loop_sku, "unit_cost": 14000.0})
            self.assertEqual(res_dispatch.status_code, 200)
            d_json = res_dispatch.get_json()
            self.assertTrue(d_json["success"])
            dispatch_id = d_json["dispatch_notice"]["id"]
            self.assertEqual(d_json["dispatch_notice"]["dispatch_qty"], 7)
            self.assertEqual(d_json["dispatch_notice"]["status"], "Dispatch Notice Sent (Awaiting Store GRN)")
            self.assertEqual(d_json["dispatch_notice"]["db_status"], "Pending")

            # Duplicate pending dispatch for exact same SKU blocked with HTTP 409 "Dispatch Already Pending"
            res_dup = vendor.post("/api/vendor/dispatch-notice", json={"sku": loop_sku})
            self.assertEqual(res_dup.status_code, 409)
            self.assertIn("Dispatch Already Pending", res_dup.get_json()["message"])

            # Poka-Yoke check: live warehouse stock in items MUST NOT change before Manager GRN verification
            inv_mid = {i["sku"]: i for i in admin.get("/api/inventory").get_json()["items"]}
            self.assertEqual(inv_mid[loop_sku]["quantity"], 3)

            # Vendor item detail & replenishment show persisted pending_dispatch
            v_item_detail = vendor.get(f"/api/vendor/item/{loop_sku}").get_json()["item"]
            self.assertIsNotNone(v_item_detail["pending_dispatch"])
            self.assertEqual(v_item_detail["pending_dispatch"]["id"], dispatch_id)

            # Manager sees pending dispatch in GRN Verification queue
            pending_list = manager.get("/api/inventory/dispatches/pending").get_json()["dispatches"]
            self.assertTrue(any(d["id"] == dispatch_id and d["sku_code"] == loop_sku and d["status"] == "Pending" for d in pending_list))

            # Checker step: Manager clicks "Verify & Receive GRN"
            res_verify = manager.post(f"/api/inventory/dispatches/{dispatch_id}/verify", json={})
            self.assertEqual(res_verify.status_code, 200)
            v_json = res_verify.get_json()
            self.assertTrue(v_json["success"])
            self.assertEqual(v_json["new_stock"], 10)
            grn_num = v_json["grn_number"]

            # Stock updated atomically in items, pending cleared, and GRN immediately appears in Vendor Delivery Ledger
            inv_final = {i["sku"]: i for i in admin.get("/api/inventory").get_json()["items"]}
            self.assertEqual(inv_final[loop_sku]["quantity"], 10)
            pending_after = manager.get("/api/inventory/dispatches/pending").get_json()["dispatches"]
            self.assertFalse(any(d["id"] == dispatch_id for d in pending_after))
            v_grns = vendor.get("/api/vendor/grns").get_json()["grns"]
            self.assertTrue(any(g["grn_number"] == grn_num and g["sku"] == loop_sku and g["received_qty"] == 7 for g in v_grns))

            # Audit Console contains both [DispatchNotice] and [VerifiedGRN]
            logs_blob = "\n".join(admin.get("/api/logs").get_json()["logs"])
            self.assertIn("[DispatchNotice]", logs_blob)
            self.assertIn("[VerifiedGRN]", logs_blob)
            self.assertIn(loop_sku, logs_blob)

            # Optional Reject flow: Vendor sends dispatch -> Admin rejects -> stock remains 10
            res_d2 = vendor.post("/api/vendor/dispatch-notice", json={"sku": loop_sku, "dispatch_qty": 4})
            self.assertEqual(res_d2.status_code, 200)
            d2_id = res_d2.get_json()["dispatch_notice"]["id"]
            res_rej = admin.post(f"/api/inventory/dispatches/{d2_id}/reject", json={})
            self.assertEqual(res_rej.status_code, 200)
            inv_rej = {i["sku"]: i for i in admin.get("/api/inventory").get_json()["items"]}
            self.assertEqual(inv_rej[loop_sku]["quantity"], 10)

            # 3) Foreign SKU & Cross-Role RBAC checks -> 403 Forbidden
            res_foreign = vendor.post("/api/vendor/dispatch-notice", json={"sku": "SKU-1004", "dispatch_qty": 10})
            self.assertEqual(res_foreign.status_code, 403)

            for blocked in (admin, manager, cashier, auditor, client):
                self.assertEqual(
                    blocked.post("/api/vendor/dispatch-notice", json={"sku": loop_sku, "dispatch_qty": 5}).status_code,
                    403,
                )
            for blocked in (cashier, auditor, client, vendor):
                self.assertEqual(blocked.get("/api/inventory/dispatches/pending").status_code, 403)
                self.assertEqual(blocked.post(f"/api/inventory/dispatches/{dispatch_id}/verify", json={}).status_code, 403)
                self.assertEqual(blocked.post(f"/api/inventory/dispatches/{dispatch_id}/reject", json={}).status_code, 403)
        finally:
            conn = get_connection()
            try:
                conn.execute("DELETE FROM vendor_dispatches WHERE sku_code = ?", (loop_sku,))
                conn.execute("DELETE FROM goods_receipts WHERE sku = ?", (loop_sku,))
                conn.commit()
            finally:
                conn.close()
            admin.delete(f"/api/inventory/delete/{loop_sku}")

    def test_vendor1_binding_trimmed_matching_and_portal_population(self):
        admin = self._login(DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW)
        vendor = self._login(DEFAULT_DEMO_VENDOR, DEFAULT_DEMO_VENDOR_PW)
        client = self._login(DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW)
        auditor = self._login(DEFAULT_DEMO_AUDITOR, DEFAULT_DEMO_AUDITOR_PW)

        # 1) Vendor Portal immediate population (no 500 error, non-empty Apex Electronics Ltd)
        rep_res = vendor.get("/api/vendor/replenishment")
        self.assertEqual(rep_res.status_code, 200)
        rep = rep_res.get_json()
        self.assertEqual(rep["vendor"]["vendor_name"], PRIMARY_VENDOR_NAME)
        self.assertGreaterEqual(rep["counts"]["total_supplied"], 5)
        self.assertGreaterEqual(rep["counts"]["alerts_count"], 1)

        supplied_skus = {it["sku"] for it in rep["supplied_items"]}
        for expected_sku in ("SKU-1002", "SKU-1003", "SKU-1006", "SKU-1009"):
            self.assertIn(expected_sku, supplied_skus)

        grn_res = vendor.get("/api/vendor/grns")
        self.assertEqual(grn_res.status_code, 200)
        grn_json = grn_res.get_json()
        self.assertEqual(grn_json["vendor_name"], PRIMARY_VENDOR_NAME)
        self.assertGreaterEqual(grn_json["summary"]["total_grns"], 2)

        # 2) Case-insensitive & whitespace-trimmed supplier matching
        trim_sku = f"SKU-TR{uuid.uuid4().hex[:5].upper()}"
        add_trim = admin.post("/api/inventory/add", json={
            "sku": trim_sku,
            "name": f"Trim Match Item {trim_sku}",
            "category": "Electronics",
            "quantity": 2,
            "unit_price": 400.0,
            "reorder_level": 5,
            "supplier_name": "  apex electronics ltd  ",
        })
        self.assertEqual(add_trim.status_code, 200)
        try:
            rep2 = vendor.get("/api/vendor/replenishment").get_json()
            self.assertTrue(any(it["sku"] == trim_sku for it in rep2["supplied_items"]))
            self.assertTrue(any(it["sku"] == trim_sku for it in rep2["low_stock_alerts"]))
        finally:
            admin.delete(f"/api/inventory/delete/{trim_sku}")

        # 3) Client Portal & TQM Auditor also resolve MEGA MART store records cleanly
        c_cat = client.get("/api/customer/catalog")
        self.assertEqual(c_cat.status_code, 200)
        self.assertGreater(len(c_cat.get_json()["catalog"]), 0)
        c_inv = client.get("/api/customer/invoices")
        self.assertEqual(c_inv.status_code, 200)
        self.assertGreater(len(c_inv.get_json()["invoices"]), 0)

        a_bugs = auditor.get("/api/bugs")
        self.assertEqual(a_bugs.status_code, 200)
        self.assertGreater(len(a_bugs.get_json()["bugs"]), 0)

    def test_b2b_order_request_to_pos_fulfillment_loop(self):
        admin = self._login(DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW)
        manager = self._login(DEFAULT_DEMO_MANAGER, DEFAULT_DEMO_MANAGER_PW)
        cashier = self._login(DEFAULT_DEMO_CASHIER, DEFAULT_DEMO_CASHIER_PW)
        auditor = self._login(DEFAULT_DEMO_AUDITOR, DEFAULT_DEMO_AUDITOR_PW)
        client = self._login(DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW)
        vendor = self._login(DEFAULT_DEMO_VENDOR, DEFAULT_DEMO_VENDOR_PW)

        # 1) HTML controls check
        html = admin.get("/").get_data(as_text=True)
        for token in (
            "pos-pending-b2b-banner",
            "loadPendingB2BOrders",
            "loadB2BOrderIntoCart",
            "cp-request-qty",
            "Load into Cart & Bill",
        ):
            self.assertIn(token, html)

        # Create isolated test product so baseline stock & KPIs remain clean
        b2b_sku = f"SKU-B2{uuid.uuid4().hex[:5].upper()}"
        res_add = admin.post("/api/inventory/add", json={
            "sku": b2b_sku,
            "name": f"B2B Fulfillment Item {b2b_sku}",
            "category": "Electronics",
            "quantity": 12,
            "unit_price": 1200.0,
            "reorder_level": 3,
        })
        self.assertEqual(res_add.status_code, 200)

        inv_num = None
        req_id = None
        try:
            # 2) Poka-Yoke boundary: cannot request more than available stock
            res_over = client.post("/api/customer/quote-request", json={"sku": b2b_sku, "requested_qty": 99})
            self.assertEqual(res_over.status_code, 400)

            # 3) Client submits valid order request (4 units) -> Pending without deducting stock
            res_req = client.post("/api/customer/quote-request", json={"sku": b2b_sku, "requested_qty": 4})
            self.assertEqual(res_req.status_code, 200)
            req_json = res_req.get_json()
            self.assertEqual(req_json["order_request"]["status"], "Pending")
            self.assertEqual(req_json["order_request"]["requested_qty"], 4)
            self.assertIn("sent to MEGA MART billing desk", req_json["message"])
            req_id = req_json["order_request"]["id"]

            # Stock MUST remain 12 until POS checkout
            inv_mid = [i for i in admin.get("/api/inventory").get_json()["items"] if i["sku"] == b2b_sku][0]
            self.assertEqual(inv_mid["quantity"], 12)

            # 4) Cashier & Admin see Pending B2B Order with linked customer_id & company
            pend = cashier.get("/api/pos/b2b-orders/pending").get_json()["orders"]
            match_ord = [o for o in pend if o["id"] == req_id]
            self.assertEqual(len(match_ord), 1)
            ord_entry = match_ord[0]
            self.assertEqual(ord_entry["sku_code"], b2b_sku)
            self.assertEqual(ord_entry["requested_qty"], 4)
            self.assertIsNotNone(ord_entry["customer_id"])

            # Unauthorized roles blocked (403)
            for blocked in (vendor, auditor, manager, client):
                self.assertEqual(blocked.get("/api/pos/b2b-orders/pending").status_code, 403)
                self.assertEqual(blocked.post(f"/api/pos/b2b-orders/{req_id}/cancel").status_code, 403)

            # 5) Cashier loads into cart & completes POS billing with b2b_order_id
            res_chk = cashier.post("/api/pos/checkout", json={
                "customer_id": ord_entry["customer_id"],
                "customer_name": ord_entry["customer_name"],
                "payment_method": "UPI",
                "tax_rate": 0.05,
                "discount": 0.0,
                "b2b_order_id": req_id,
                "items": [{"sku": b2b_sku, "quantity": 4}],
            })
            self.assertEqual(res_chk.status_code, 200)
            inv_num = res_chk.get_json()["invoice_number"]

            # Verify: stock deducted (12 -> 8), pending B2B order cleared (status='Billed'), client invoices updated, audit logged
            inv_after = [i for i in admin.get("/api/inventory").get_json()["items"] if i["sku"] == b2b_sku][0]
            self.assertEqual(inv_after["quantity"], 8)

            pend_after = cashier.get("/api/pos/b2b-orders/pending").get_json()["orders"]
            self.assertFalse(any(o["id"] == req_id for o in pend_after))

            c_invoices = client.get("/api/customer/invoices").get_json()["invoices"]
            self.assertTrue(any(inv["invoice_number"] == inv_num for inv in c_invoices))

            logs_blob = "\n".join(admin.get("/api/logs").get_json()["logs"])
            self.assertIn("[B2BQuoteRequest]", logs_blob)
            self.assertIn("[B2BOrderBilled]", logs_blob)
            self.assertIn(inv_num, logs_blob)
        finally:
            conn = get_connection()
            try:
                if req_id:
                    conn.execute("DELETE FROM b2b_order_requests WHERE id = ?", (req_id,))
                if inv_num:
                    conn.execute("DELETE FROM sales WHERE invoice_number = ?", (inv_num,))
                conn.commit()
            finally:
                conn.close()
            admin.delete(f"/api/inventory/delete/{b2b_sku}")


if __name__ == "__main__":
    unittest.main()
