import sqlite3
import os
import json
from werkzeug.security import generate_password_hash

DB_PATH = os.path.join(os.path.dirname(os.path.dirname(__file__)), "inventory_q09.db")

VALID_ROLES = (
    "Store Administrator",
    "Inventory Manager",
    "Billing Cashier",
    "TQM Auditor",
    "B2B Customer",
    "Supplier",
)
DEFAULT_ROLE = "Store Administrator"

DEFAULT_DEMO_ADMIN = "mega3ac"
DEFAULT_DEMO_ADMIN_PW = "@Mega123"

DEFAULT_DEMO_MANAGER = "manager1"
DEFAULT_DEMO_MANAGER_PW = "@Manager123"

DEFAULT_DEMO_CASHIER = "cashier1"
DEFAULT_DEMO_CASHIER_PW = "@Cashier123"

DEFAULT_DEMO_AUDITOR = "auditor1"
DEFAULT_DEMO_AUDITOR_PW = "@Auditor123"

DEFAULT_DEMO_CLIENT = "client1"
DEFAULT_DEMO_CLIENT_PW = "@Client123"

DEFAULT_DEMO_VENDOR = "vendor1"
DEFAULT_DEMO_VENDOR_PW = "@Vendor123"

PRIMARY_VENDOR_NAME = "Apex Electronics Ltd"
SECONDARY_VENDOR_NAME = "ConnectPro Cables Pvt Ltd"
PRIMARY_CLIENT_NAME = "Apex Retail Corp"

# (sku, name, category, quantity, unit_price, reorder_level, supplier_name)
DEFAULT_SEED_ITEMS = [
    ("SKU-1002", "Mechanical RGB Keyboard", "Peripherals", 24, 3499.0, 5, PRIMARY_VENDOR_NAME),
    ("SKU-1003", "Ultra-Wide Gaming Monitor 27\"", "Display", 3, 18500.0, 5, PRIMARY_VENDOR_NAME),
    ("SKU-1004", "Braided Type-C Fast Cable", "Accessories", 50, 299.0, 10, SECONDARY_VENDOR_NAME),
    ("SKU-1005", "High-Speed USB 3.2 Pendrive 128GB", "Storage", 40, 899.0, 8, PRIMARY_VENDOR_NAME),
    ("SKU-1006", "Ergonomic Vertical Mouse", "Peripherals", 2, 1450.0, 4, PRIMARY_VENDOR_NAME),
    ("SKU-1007", "Noise-Cancelling Wireless Headset", "Audio", 15, 4200.0, 5, SECONDARY_VENDOR_NAME),
    ("SKU-1008", "Cat6 High-Speed Ethernet Cable 10m", "Networking", 35, 350.0, 8, SECONDARY_VENDOR_NAME),
    ("SKU-1009", "4K Ultra-HD Stream Webcam", "Electronics", 2, 6200.0, 3, PRIMARY_VENDOR_NAME),
]


def get_connection():
    """Returns a SQLite connection configured with WAL concurrency, busy timeout, and foreign keys."""
    conn = sqlite3.connect(DB_PATH, timeout=30.0)
    try:
        conn.execute("PRAGMA journal_mode = WAL;")
    except sqlite3.OperationalError:
        pass
    conn.execute("PRAGMA busy_timeout = 30000;")
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def _seed_user(cursor, username, password, store_name, store_owner_name, role, created_by=None):
    """Idempotently inserts or updates a demo user account and returns its user id."""
    cursor.execute("SELECT id FROM users WHERE username = ? COLLATE NOCASE", (username,))
    row = cursor.fetchone()
    pw_hash = generate_password_hash(password)
    if not row:
        cursor.execute(
            """
            INSERT INTO users (username, password_hash, store_name, store_owner_name, role, is_active, created_by)
            VALUES (?, ?, ?, ?, ?, 1, ?)
            """,
            (username, pw_hash, store_name, store_owner_name, role, created_by),
        )
        return cursor.lastrowid
    else:
        user_id = row[0]
        cursor.execute(
            """
            UPDATE users
            SET password_hash = ?, role = ?, is_active = 1, created_by = ?
            WHERE id = ?
            """,
            (pw_hash, role, created_by, user_id),
        )
        return user_id


def init_db():
    """Initializes and safely migrates tables for 6-role RBAC, Inventory, Defects, POS Sales, GRNs, Customers, and Vendors."""
    conn = get_connection()
    cursor = conn.cursor()

    # 1. Users Table (6-role RBAC CHECK constraint)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL COLLATE NOCASE,
        password_hash TEXT NOT NULL,
        store_name TEXT DEFAULT '',
        store_owner_name TEXT DEFAULT '',
        role TEXT CHECK(role IN ('Store Administrator', 'Inventory Manager', 'Billing Cashier', 'TQM Auditor', 'B2B Customer', 'Supplier')) NOT NULL DEFAULT 'Store Administrator',
        is_active INTEGER DEFAULT 1 CHECK(is_active IN (0, 1)),
        created_by INTEGER REFERENCES users(id) ON DELETE CASCADE,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # Safe non-destructive migration for existing users table (preserving foreign-key child rows)
    cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='users'")
    users_sql_row = cursor.fetchone()
    if users_sql_row and users_sql_row[0]:
        users_sql = users_sql_row[0]
        if "TQM Auditor" not in users_sql or "B2B Customer" not in users_sql or "Supplier" not in users_sql or "is_active" not in users_sql:
            cursor.execute("PRAGMA foreign_keys = OFF;")
            cursor.execute("""
            CREATE TABLE users_migrated (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL COLLATE NOCASE,
                password_hash TEXT NOT NULL,
                store_name TEXT DEFAULT '',
                store_owner_name TEXT DEFAULT '',
                role TEXT CHECK(role IN ('Store Administrator', 'Inventory Manager', 'Billing Cashier', 'TQM Auditor', 'B2B Customer', 'Supplier')) NOT NULL DEFAULT 'Store Administrator',
                is_active INTEGER DEFAULT 1 CHECK(is_active IN (0, 1)),
                created_by INTEGER REFERENCES users(id) ON DELETE CASCADE,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """)
            cursor.execute("PRAGMA table_info(users)")
            existing_u_cols = {c[1] for c in cursor.fetchall()}
            is_active_expr = "COALESCE(is_active, 1)" if "is_active" in existing_u_cols else "1"
            created_by_expr = "created_by" if "created_by" in existing_u_cols else "NULL"
            cursor.execute(f"""
            INSERT INTO users_migrated (id, username, password_hash, store_name, store_owner_name, role, is_active, created_by, created_at)
            SELECT 
                id, 
                username, 
                password_hash, 
                COALESCE(store_name, ''), 
                COALESCE(store_owner_name, ''), 
                CASE 
                    WHEN role = 'Administrator' THEN 'Store Administrator'
                    WHEN role IN ('Store Administrator', 'Inventory Manager', 'Billing Cashier', 'TQM Auditor', 'B2B Customer', 'Supplier') THEN role
                    ELSE 'Store Administrator'
                END,
                {is_active_expr},
                {created_by_expr},
                created_at 
            FROM users;
            """)
            cursor.execute("DROP TABLE users;")
            cursor.execute("ALTER TABLE users_migrated RENAME TO users;")
            cursor.execute("PRAGMA foreign_keys = ON;")

    # 2. Defect Tracker Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS bug_reports (
        bug_id INTEGER PRIMARY KEY AUTOINCREMENT,
        module_name TEXT NOT NULL,
        defect_type TEXT NOT NULL,
        severity INTEGER NOT NULL CHECK(severity BETWEEN 1 AND 5),
        description TEXT NOT NULL,
        status TEXT DEFAULT 'Open' CHECK(status IN ('Open', 'In-Progress', 'Resolved')),
        logged_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # 3. Customers Table (B2B / Wholesale Client Profiles)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS customers (
        customer_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        login_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        name TEXT NOT NULL,
        company_name TEXT DEFAULT '',
        email TEXT DEFAULT '',
        phone TEXT DEFAULT '',
        credit_limit REAL DEFAULT 100000.0,
        outstanding_balance REAL DEFAULT 0.0,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_customers_user_id ON customers(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_customers_login_user_id ON customers(login_user_id);")

    # 4. Vendors / Suppliers Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS vendors (
        vendor_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        login_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
        vendor_name TEXT NOT NULL,
        contact_person TEXT DEFAULT '',
        email TEXT DEFAULT '',
        phone TEXT DEFAULT '',
        supplied_categories TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_vendors_user_id ON vendors(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_vendors_login_user_id ON vendors(login_user_id);")

    # 5. Base Inventory Master Table (with user_id and supplier_name)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS items (
        item_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        sku TEXT NOT NULL,
        name TEXT NOT NULL,
        category TEXT NOT NULL,
        quantity INTEGER NOT NULL CHECK(quantity >= 0),
        unit_price REAL NOT NULL CHECK(unit_price > 0),
        reorder_level INTEGER NOT NULL DEFAULT 5,
        supplier_name TEXT DEFAULT '',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # Migrate existing items table safely
    cursor.execute("PRAGMA table_info(items)")
    item_columns = [col[1] for col in cursor.fetchall()]
    if "user_id" not in item_columns:
        cursor.execute("PRAGMA foreign_keys = OFF;")
        cursor.execute("""
        CREATE TABLE items_migrated (
            item_id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            sku TEXT NOT NULL,
            name TEXT NOT NULL,
            category TEXT NOT NULL,
            quantity INTEGER NOT NULL CHECK(quantity >= 0),
            unit_price REAL NOT NULL CHECK(unit_price > 0),
            reorder_level INTEGER NOT NULL DEFAULT 5,
            supplier_name TEXT DEFAULT '',
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        );
        """)
        cursor.execute("""
        INSERT INTO items_migrated (item_id, sku, name, category, quantity, unit_price, reorder_level, created_at)
        SELECT item_id, sku, name, category, quantity, unit_price, reorder_level, created_at FROM items;
        """)
        cursor.execute("DROP TABLE items;")
        cursor.execute("ALTER TABLE items_migrated RENAME TO items;")
        cursor.execute("PRAGMA foreign_keys = ON;")
    elif "supplier_name" not in item_columns:
        cursor.execute("ALTER TABLE items ADD COLUMN supplier_name TEXT DEFAULT '';")

    cursor.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_items_user_sku ON items (COALESCE(user_id, 0), sku);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_items_user_id ON items(user_id);")

    # 6. Sales / POS Invoices Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS sales (
        sale_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        customer_id INTEGER REFERENCES customers(customer_id) ON DELETE SET NULL,
        cashier_username TEXT NOT NULL,
        invoice_number TEXT UNIQUE NOT NULL,
        customer_name TEXT DEFAULT 'Walk-in Customer',
        payment_method TEXT CHECK(payment_method IN ('Cash', 'Card', 'UPI', 'Credit')) DEFAULT 'Cash',
        payment_status TEXT DEFAULT 'Paid',
        subtotal REAL NOT NULL,
        tax REAL DEFAULT 0.0,
        discount REAL DEFAULT 0.0,
        total_amount REAL NOT NULL,
        items_json TEXT NOT NULL,
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)

    # Safe migration for sales table columns/constraint
    cursor.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='sales'")
    sales_sql_row = cursor.fetchone()
    if sales_sql_row and sales_sql_row[0]:
        sales_sql = sales_sql_row[0]
        if "'Credit'" not in sales_sql or "customer_id" not in sales_sql or "payment_status" not in sales_sql:
            cursor.execute("PRAGMA foreign_keys = OFF;")
            cursor.execute("""
            CREATE TABLE sales_migrated (
                sale_id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
                customer_id INTEGER REFERENCES customers(customer_id) ON DELETE SET NULL,
                cashier_username TEXT NOT NULL,
                invoice_number TEXT UNIQUE NOT NULL,
                customer_name TEXT DEFAULT 'Walk-in Customer',
                payment_method TEXT CHECK(payment_method IN ('Cash', 'Card', 'UPI', 'Credit')) DEFAULT 'Cash',
                payment_status TEXT DEFAULT 'Paid',
                subtotal REAL NOT NULL,
                tax REAL DEFAULT 0.0,
                discount REAL DEFAULT 0.0,
                total_amount REAL NOT NULL,
                items_json TEXT NOT NULL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            );
            """)
            cursor.execute("PRAGMA table_info(sales)")
            s_cols = {c[1] for c in cursor.fetchall()}
            cust_expr = "customer_id" if "customer_id" in s_cols else "NULL"
            pstatus_expr = "COALESCE(payment_status, 'Paid')" if "payment_status" in s_cols else "'Paid'"
            cursor.execute(f"""
            INSERT INTO sales_migrated (sale_id, user_id, customer_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json, created_at)
            SELECT sale_id, user_id, {cust_expr}, cashier_username, invoice_number, customer_name, payment_method, {pstatus_expr}, subtotal, tax, discount, total_amount, items_json, created_at
            FROM sales;
            """)
            cursor.execute("DROP TABLE sales;")
            cursor.execute("ALTER TABLE sales_migrated RENAME TO sales;")
            cursor.execute("PRAGMA foreign_keys = ON;")

    cursor.execute("CREATE INDEX IF NOT EXISTS idx_sales_user_id ON sales(user_id);")
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_sales_customer_id ON sales(customer_id);")

    # 7. Goods Receipt Notes (GRN) Inwarding Table
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS goods_receipts (
        grn_id INTEGER PRIMARY KEY AUTOINCREMENT,
        user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        grn_number TEXT NOT NULL,
        supplier_name TEXT NOT NULL,
        sku TEXT NOT NULL,
        received_qty INTEGER NOT NULL CHECK(received_qty > 0),
        unit_cost REAL NOT NULL CHECK(unit_cost >= 0),
        inwarded_by TEXT NOT NULL,
        received_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_grn_user_id ON goods_receipts(user_id);")

    # 8. Incoming Vendor Dispatch Notices Table (Maker-Checker Supply Loop)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS vendor_dispatches (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        store_owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        vendor_username TEXT NOT NULL,
        vendor_name TEXT NOT NULL,
        sku_code TEXT NOT NULL,
        item_name TEXT NOT NULL,
        dispatched_qty INTEGER NOT NULL CHECK(dispatched_qty > 0),
        unit_cost REAL NOT NULL DEFAULT 0.0 CHECK(unit_cost >= 0),
        status TEXT NOT NULL CHECK(status IN ('Pending', 'Received', 'Rejected')) DEFAULT 'Pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_vendor_dispatches_owner_status ON vendor_dispatches(store_owner_id, status);")

    # 9. B2B Client Order Requests Table (Client Portal -> POS Express Billing Loop)
    cursor.execute("""
    CREATE TABLE IF NOT EXISTS b2b_order_requests (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        store_owner_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
        client_username TEXT NOT NULL,
        client_company TEXT NOT NULL,
        sku_code TEXT NOT NULL,
        item_name TEXT NOT NULL,
        requested_qty INTEGER NOT NULL CHECK(requested_qty > 0),
        unit_price REAL NOT NULL CHECK(unit_price >= 0),
        status TEXT NOT NULL CHECK(status IN ('Pending', 'Billed', 'Cancelled')) DEFAULT 'Pending',
        created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
    );
    """)
    cursor.execute("CREATE INDEX IF NOT EXISTS idx_b2b_order_requests_owner_status ON b2b_order_requests(store_owner_id, status);")

    # =========================================================================
    # SEED 6-ROLE DEMO ACCOUNTS & LINKED ENTITY PROFILES
    # =========================================================================
    demo_admin_id = _seed_user(
        cursor, DEFAULT_DEMO_ADMIN, DEFAULT_DEMO_ADMIN_PW,
        "MEGA MART", "Lokesh Maurya", "Store Administrator", created_by=None
    )
    _seed_user(
        cursor, DEFAULT_DEMO_MANAGER, DEFAULT_DEMO_MANAGER_PW,
        "MEGA MART", "Inventory Team", "Inventory Manager", created_by=demo_admin_id
    )
    _seed_user(
        cursor, DEFAULT_DEMO_CASHIER, DEFAULT_DEMO_CASHIER_PW,
        "MEGA MART", "Front Desk", "Billing Cashier", created_by=demo_admin_id
    )
    _seed_user(
        cursor, DEFAULT_DEMO_AUDITOR, DEFAULT_DEMO_AUDITOR_PW,
        "MEGA MART", "QA Compliance Lead", "TQM Auditor", created_by=demo_admin_id
    )
    demo_client_user_id = _seed_user(
        cursor, DEFAULT_DEMO_CLIENT, DEFAULT_DEMO_CLIENT_PW,
        "MEGA MART", PRIMARY_CLIENT_NAME, "B2B Customer", created_by=demo_admin_id
    )
    demo_vendor_user_id = _seed_user(
        cursor, DEFAULT_DEMO_VENDOR, DEFAULT_DEMO_VENDOR_PW,
        "MEGA MART", PRIMARY_VENDOR_NAME, "Supplier", created_by=demo_admin_id
    )

    # Seed Customer Profile for client1
    cursor.execute("SELECT customer_id FROM customers WHERE login_user_id = ?", (demo_client_user_id,))
    cust_row = cursor.fetchone()
    if not cust_row:
        cursor.execute(
            """
            INSERT INTO customers (user_id, login_user_id, name, company_name, email, phone, credit_limit, outstanding_balance)
            VALUES (?, ?, ?, 'Apex Wholesale & Retail Pvt Ltd', 'orders@apexretail.in', '+91-98201-44510', 250000.0, 14850.0)
            """,
            (demo_admin_id, demo_client_user_id, PRIMARY_CLIENT_NAME),
        )
        demo_customer_id = cursor.lastrowid
    else:
        demo_customer_id = cust_row[0]
        cursor.execute("UPDATE customers SET user_id = ? WHERE customer_id = ?", (demo_admin_id, demo_customer_id))

    # Seed Vendor Profiles (vendor1 -> Apex Electronics Ltd, plus secondary vendor for isolation testing)
    cursor.execute("SELECT vendor_id FROM vendors WHERE login_user_id = ?", (demo_vendor_user_id,))
    vend_row = cursor.fetchone()
    if not vend_row:
        cursor.execute(
            """
            INSERT INTO vendors (user_id, login_user_id, vendor_name, contact_person, email, phone, supplied_categories)
            VALUES (?, ?, ?, 'Rajesh Verma', 'dispatch@apexelectronics.in', '+91-98110-77230', 'Peripherals, Display, Storage, Electronics')
            """,
            (demo_admin_id, demo_vendor_user_id, PRIMARY_VENDOR_NAME),
        )
    else:
        cursor.execute("UPDATE vendors SET user_id = ?, vendor_name = ? WHERE vendor_id = ?", (demo_admin_id, PRIMARY_VENDOR_NAME, vend_row[0]))

    cursor.execute("SELECT vendor_id FROM vendors WHERE user_id = ? AND vendor_name = ?", (demo_admin_id, SECONDARY_VENDOR_NAME))
    if not cursor.fetchone():
        cursor.execute(
            """
            INSERT INTO vendors (user_id, login_user_id, vendor_name, contact_person, email, phone, supplied_categories)
            VALUES (?, NULL, ?, 'Suresh Nair', 'supply@connectpro.in', '+91-98450-11220', 'Accessories, Audio, Networking')
            """,
            (demo_admin_id, SECONDARY_VENDOR_NAME),
        )

    # Associate legacy unowned items with demo admin
    cursor.execute("UPDATE items SET user_id = ? WHERE user_id IS NULL OR user_id = 0", (demo_admin_id,))

    # Seed default catalog items ONLY for the demo account if empty, and backfill supplier_name for demo SKUs if blank
    cursor.execute("SELECT COUNT(*) FROM items WHERE user_id = ?", (demo_admin_id,))
    demo_item_count = cursor.fetchone()[0]
    if demo_item_count == 0:
        for sku, name, cat, qty, price, reorder, sup_name in DEFAULT_SEED_ITEMS:
            cursor.execute(
                """
                INSERT OR IGNORE INTO items (user_id, sku, name, category, quantity, unit_price, reorder_level, supplier_name)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (demo_admin_id, sku, name, cat, qty, price, reorder, sup_name),
            )
    else:
        for sku, _name, _cat, _qty, _price, _reorder, sup_name in DEFAULT_SEED_ITEMS:
            cursor.execute(
                """
                UPDATE items
                SET supplier_name = ?
                WHERE user_id = ? AND sku = ? AND COALESCE(TRIM(supplier_name), '') = ''
                """,
                (sup_name, demo_admin_id, sku),
            )

    # Backfill blank item supplier_name from confirmed Goods Receipt Notes (e.g. SKU-MGR01, SKU-8E9E)
    cursor.execute(
        """
        UPDATE items
        SET supplier_name = (
            SELECT g.supplier_name
            FROM goods_receipts g
            WHERE UPPER(TRIM(g.sku)) = UPPER(TRIM(items.sku))
              AND (g.user_id = items.user_id OR (g.user_id IS NULL AND items.user_id IS NULL))
              AND COALESCE(TRIM(g.supplier_name), '') != ''
            ORDER BY g.grn_id DESC
            LIMIT 1
        )
        WHERE COALESCE(TRIM(supplier_name), '') = ''
          AND EXISTS (
              SELECT 1 FROM goods_receipts g
              WHERE UPPER(TRIM(g.sku)) = UPPER(TRIM(items.sku))
                AND (g.user_id = items.user_id OR (g.user_id IS NULL AND items.user_id IS NULL))
                AND COALESCE(TRIM(g.supplier_name), '') != ''
          )
        """
    )

    # Seed initial B2B invoices for client1 (and a separate retail invoice for isolation check) if none exist for client1
    cursor.execute("SELECT COUNT(*) FROM sales WHERE customer_id = ?", (demo_customer_id,))
    if cursor.fetchone()[0] == 0:
        inv1_items = json.dumps([
            {"sku": "SKU-1002", "name": "Mechanical RGB Keyboard", "quantity": 2, "unit_price": 3499.0, "total": 6998.0},
            {"sku": "SKU-1005", "name": "High-Speed USB 3.2 Pendrive 128GB", "quantity": 5, "unit_price": 899.0, "total": 4495.0},
        ])
        cursor.execute(
            """
            INSERT OR IGNORE INTO sales (user_id, customer_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json)
            VALUES (?, ?, 'cashier1', 'INV-20261201-10011', ?, 'UPI', 'Paid', 11493.0, 574.65, 0.0, 12067.65, ?)
            """,
            (demo_admin_id, demo_customer_id, PRIMARY_CLIENT_NAME, inv1_items),
        )

        inv2_items = json.dumps([
            {"sku": "SKU-1003", "name": "Ultra-Wide Gaming Monitor 27\"", "quantity": 1, "unit_price": 18500.0, "total": 18500.0},
        ])
        # Partial payment already received, remaining 14850.0 reflected in customer's outstanding_balance
        cursor.execute(
            """
            INSERT OR IGNORE INTO sales (user_id, customer_id, cashier_username, invoice_number, customer_name, payment_method, payment_status, subtotal, tax, discount, total_amount, items_json)
            VALUES (?, ?, 'cashier1', 'INV-20261205-10022', ?, 'Credit', 'Pending', 18500.0, 925.0, 4575.0, 14850.0, ?)
            """,
            (demo_admin_id, demo_customer_id, PRIMARY_CLIENT_NAME, inv2_items),
        )

    # Seed initial GRNs for primary & secondary vendors if empty
    cursor.execute("SELECT COUNT(*) FROM goods_receipts WHERE user_id = ?", (demo_admin_id,))
    if cursor.fetchone()[0] == 0:
        cursor.execute(
            """
            INSERT INTO goods_receipts (user_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by)
            VALUES (?, 'GRN-20261201-4101', ?, 'SKU-1002', 20, 2650.0, 'manager1')
            """,
            (demo_admin_id, PRIMARY_VENDOR_NAME),
        )
        cursor.execute(
            """
            INSERT INTO goods_receipts (user_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by)
            VALUES (?, 'GRN-20261204-4109', ?, 'SKU-1005', 30, 620.0, 'manager1')
            """,
            (demo_admin_id, PRIMARY_VENDOR_NAME),
        )
        cursor.execute(
            """
            INSERT INTO goods_receipts (user_id, grn_number, supplier_name, sku, received_qty, unit_cost, inwarded_by)
            VALUES (?, 'GRN-20261203-5201', ?, 'SKU-1004', 50, 180.0, 'manager1')
            """,
            (demo_admin_id, SECONDARY_VENDOR_NAME),
        )

    # Seed baseline TQM defect records ONLY if empty so TQM Auditor always sees meaningful Pareto breakdown
    cursor.execute("SELECT COUNT(*) FROM bug_reports")
    if cursor.fetchone()[0] == 0:
        baseline_bugs = [
            ("ValidationModule", "ValidationFailure", 2, "Poka-Yoke intercepted malformed SKU 'BAD-99' on entry.", "Resolved"),
            ("StockModule", "NegativeStockAttempt", 3, "Prevented stock underflow on SKU-1006 (Available: 2, Requested: -5).", "Open"),
            ("InventoryCRUD", "DuplicateSKU", 4, "Blocked duplicate SKU-1002 registration via SQLite UNIQUE constraint.", "Resolved"),
            ("ValidationModule", "ValidationFailure", 2, "Rejected zero/negative unit price input during catalog update.", "In-Progress"),
        ]
        cursor.executemany(
            """
            INSERT INTO bug_reports (module_name, defect_type, severity, description, status)
            VALUES (?, ?, ?, ?, ?)
            """,
            baseline_bugs,
        )

    conn.commit()
    conn.close()


if __name__ == "__main__":
    init_db()
    print("Database initialized and 6-role RBAC schema verified successfully.")
