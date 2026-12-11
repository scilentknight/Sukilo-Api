"""Purge marketplace data, keep the admin account, seed categories and products.

Reads Ecommerece.xlsx from the Sukilo workspace root.
Keeps only iam.user_account rows for scilentknight512@gmail.com (SUPER_ADMIN preferred).
Does not print secrets or OTP codes.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from uuid import uuid4

import openpyxl
import psycopg

KEEP_EMAIL = "scilentknight512@gmail.com"
EXCEL_PATH = Path(__file__).resolve().parents[2] / "Ecommerece.xlsx"
ENV_PATH = Path(__file__).resolve().parents[1] / ".env"
LOCALES = (
    "en",
    "en-US",
    "en-NP",
    "en-AE",
    "en-KH",
    "en-VN",
    "ne",
    "ne-NP",
    "km",
    "km-KH",
    "vi",
    "vi-VN",
    "ar-AE",
)


def load_dsn() -> str:
    text = ENV_PATH.read_text(encoding="utf-8")
    for line in text.splitlines():
        if line.startswith("DATABASE_URL="):
            raw = line.split("=", 1)[1].strip().strip('"').strip("'")
            return raw.replace("postgresql+psycopg://", "postgresql://")
    raise RuntimeError("DATABASE_URL missing from .env")


def slugify(value: str) -> str:
    text = value.strip().lower()
    text = re.sub(r"[^a-z0-9]+", "-", text)
    text = text.strip("-")
    if not text:
        raise ValueError(f"Cannot slugify: {value!r}")
    return text[:80]


def read_excel_rows() -> list[tuple[str, list[str]]]:
    if not EXCEL_PATH.exists():
        raise FileNotFoundError(f"Excel not found: {EXCEL_PATH}")
    workbook = openpyxl.load_workbook(EXCEL_PATH, data_only=True)
    sheet = workbook[workbook.sheetnames[0]]
    rows: list[tuple[str, list[str]]] = []
    for index, row in enumerate(sheet.iter_rows(values_only=True)):
        if index == 0:
            continue
        main = (row[0] or "").strip() if row and row[0] else ""
        if not main:
            continue
        children = []
        for cell in row[1:]:
            name = (cell or "").strip() if cell else ""
            if name:
                children.append(name)
        rows.append((main, children))
    return rows


def sample_products_for(main: str, sub: str) -> list[dict]:
    """Build two demo marketplace products for one leaf category."""
    currency = "USD"
    templates = [
        {
            "name": f"{sub} Essentials Pack",
            "description": f"Popular picks in {sub} under {main}. Quality marketplace sample for browsing and search.",
            "brand": "Sukilo Select",
            "price": "29.99",
        },
        {
            "name": f"Premium {sub} Collection",
            "description": f"A higher-tier sample product for {sub}. Use this listing to verify category navigation.",
            "brand": "Sukilo Premium",
            "price": "79.99",
        },
    ]
    products = []
    for item in templates:
        products.append(
            {
                **item,
                "category": sub,
                "currency": currency,
                "source": "seed",
            }
        )
    # One product tagged with the main category so top-level links return results.
    products.append(
        {
            "name": f"{main} Spotlight — {sub}",
            "description": f"Featured item bridging {main} and {sub}.",
            "brand": "Sukilo",
            "price": "49.99",
            "category": main,
            "currency": currency,
            "source": "seed",
        }
    )
    return products


def purge_and_seed(conn: psycopg.Connection, taxonomy: list[tuple[str, list[str]]]) -> None:
    # Drop competing API/session locks before exclusive catalog rewrites.
    conn.autocommit = True
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT pg_terminate_backend(pid)
            FROM pg_stat_activity
            WHERE datname = current_database()
              AND pid <> pg_backend_pid()
            """
        )
        print(f"Cleared {len(cur.fetchall())} other DB sessions")
    conn.autocommit = False

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT user_id
            FROM iam.user_account
            WHERE email = %s
            ORDER BY
              CASE WHEN user_id = 'aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee'::uuid THEN 0 ELSE 1 END,
              created_at NULLS LAST
            LIMIT 1
            """,
            (KEEP_EMAIL,),
        )
        keep = cur.fetchone()
        if keep is None:
            raise RuntimeError(f"Admin account {KEEP_EMAIL} was not found.")
        keep_id = keep[0]
        print(f"Keeping admin user_id={keep_id}")

        # Point market audit FKs at the kept admin before deleting other users.
        cur.execute(
            "UPDATE market.country_policy SET created_by = %s WHERE created_by IS NOT NULL AND created_by <> %s",
            (keep_id, keep_id),
        )
        cur.execute(
            "UPDATE market.feature_flag SET created_by = %s WHERE created_by IS NOT NULL AND created_by <> %s",
            (keep_id, keep_id),
        )

        cur.execute("SET LOCAL lock_timeout = '15s'")
        # Prefer DELETE over TRUNCATE so a busy API read lock cannot stall forever.
        for statement in (
            "DELETE FROM public.product_images",
            "DELETE FROM public.products",
            "DELETE FROM catalog.sku_attribute_value",
            "DELETE FROM catalog.sku",
            "DELETE FROM catalog.product_attribute_value",
            "DELETE FROM catalog.product_media",
            "DELETE FROM catalog.product_translation",
            "DELETE FROM catalog.product_country",
            "DELETE FROM catalog.offer_country",
            "DELETE FROM catalog.seller_offer",
            "DELETE FROM catalog.product",
            "DELETE FROM catalog.media_asset",
            "DELETE FROM catalog.category_attribute",
            "DELETE FROM catalog.category_change_request",
            "DELETE FROM catalog.category_country",
            "DELETE FROM catalog.category_translation",
            "UPDATE catalog.category SET parent_id = NULL",
            "DELETE FROM catalog.category",
            "DELETE FROM catalog.brand_request",
            "DELETE FROM catalog.brand_country",
            "DELETE FROM catalog.brand",
            "DELETE FROM vendor.private_document_file",
            "DELETE FROM vendor.vendor_document",
            "DELETE FROM vendor.vendor_payout_account",
            "DELETE FROM vendor.vendor_invitation",
            "DELETE FROM vendor.vendor_member",
            "DELETE FROM vendor.warehouse",
            "DELETE FROM vendor.store_translation",
            "DELETE FROM vendor.store",
            "DELETE FROM vendor.vendor_country",
            "DELETE FROM vendor.vendor",
        ):
            cur.execute(statement)

        # Clear dependent IAM rows for every account we will delete.
        cur.execute(
            """
            SELECT user_id FROM iam.user_account
            WHERE email IS DISTINCT FROM %s OR user_id <> %s
            """,
            (KEEP_EMAIL, keep_id),
        )
        delete_ids = [row[0] for row in cur.fetchall()]
        # Also delete duplicate KEEP_EMAIL rows that are not the chosen admin.
        cur.execute(
            "SELECT user_id FROM iam.user_account WHERE email = %s AND user_id <> %s",
            (KEEP_EMAIL, keep_id),
        )
        delete_ids.extend(row[0] for row in cur.fetchall())
        delete_ids = list(dict.fromkeys(delete_ids))

        if delete_ids:
            cur.execute(
                """
                UPDATE iam.user_role_assignment
                SET created_by = %s
                WHERE created_by = ANY(%s)
                """,
                (keep_id, delete_ids),
            )
            cur.execute(
                """
                UPDATE iam.user_role_assignment
                SET revoked_by = NULL
                WHERE revoked_by = ANY(%s)
                """,
                (delete_ids,),
            )
            # Grants can reference sessions; clear grants first.
            cur.execute(
                """
                DELETE FROM iam.auth_grant
                WHERE user_id = ANY(%s)
                   OR session_id IN (
                        SELECT session_id FROM iam.user_session WHERE user_id = ANY(%s)
                   )
                """,
                (delete_ids, delete_ids),
            )
            for table, column in (
                ("iam.otp_challenge", "user_id"),
                ("iam.user_session", "user_id"),
                ("iam.auth_identity", "user_id"),
                ("iam.consent_record", "user_id"),
                ("iam.data_export_request", "user_id"),
                ("iam.address", "user_id"),
                ("iam.user_preference", "user_id"),
                ("iam.user_role_assignment", "user_id"),
            ):
                cur.execute(
                    f"DELETE FROM {table} WHERE {column} = ANY(%s)",
                    (delete_ids,),
                )
            # social_challenge may exist without FK listing above
            cur.execute(
                """
                SELECT 1 FROM information_schema.tables
                WHERE table_schema='iam' AND table_name='social_challenge'
                """
            )
            if cur.fetchone():
                cur.execute(
                    """
                    SELECT column_name FROM information_schema.columns
                    WHERE table_schema='iam' AND table_name='social_challenge'
                      AND column_name IN ('user_id', 'account_id')
                    """
                )
                cols = [r[0] for r in cur.fetchall()]
                if "user_id" in cols:
                    cur.execute(
                        "DELETE FROM iam.social_challenge WHERE user_id = ANY(%s)",
                        (delete_ids,),
                    )
            cur.execute("DELETE FROM iam.user_account WHERE user_id = ANY(%s)", (delete_ids,))
            print(f"Deleted {len(delete_ids)} other user accounts")

        # Ensure SUPER_ADMIN role remains on keep account.
        cur.execute("SELECT role_id FROM iam.role WHERE code = 'SUPER_ADMIN' LIMIT 1")
        role = cur.fetchone()
        if role:
            cur.execute(
                """
                INSERT INTO iam.user_role_assignment (
                  assignment_id, user_id, role_id, scope_type, created_by
                )
                SELECT %s, %s, %s, 'GLOBAL', %s
                WHERE NOT EXISTS (
                  SELECT 1 FROM iam.user_role_assignment
                  WHERE user_id = %s AND role_id = %s AND revoked_at IS NULL
                )
                """,
                (uuid4(), keep_id, role[0], keep_id, keep_id, role[0]),
            )

        cur.execute("SELECT country_id, code FROM market.country ORDER BY code")
        countries = cur.fetchall()
        if not countries:
            raise RuntimeError("No market.country rows found.")

        cur.execute(
            """
            INSERT INTO catalog.brand (brand_id, name, normalized_name, status)
            VALUES (%s, %s, %s, 'ACTIVE')
            ON CONFLICT DO NOTHING
            """,
            (uuid4(), "Sukilo", "sukilo"),
        )
        cur.execute("SELECT brand_id FROM catalog.brand WHERE normalized_name = 'sukilo' LIMIT 1")
        brand_id = cur.fetchone()[0]
        for country_id, _code in countries:
            cur.execute(
                """
                INSERT INTO catalog.brand_country (brand_id, country_id, enabled)
                VALUES (%s, %s, TRUE)
                ON CONFLICT (brand_id, country_id) DO UPDATE SET enabled = TRUE
                """,
                (brand_id, country_id),
            )

        product_rows: list[dict] = []
        used_codes: set[str] = set()

        def unique_code(label: str) -> str:
            # Leave room for -N suffixes so truncation cannot infinite-loop.
            base = slugify(label)[:70]
            code = base
            n = 2
            while code in used_codes:
                code = f"{base}-{n}"[:80]
                n += 1
            used_codes.add(code)
            return code

        def insert_category(name: str, parent_id, code: str):
            category_id = uuid4()
            cur.execute(
                """
                INSERT INTO catalog.category (category_id, parent_id, code, status)
                VALUES (%s, %s, %s, 'ACTIVE')
                """,
                (category_id, parent_id, code),
            )
            for locale in LOCALES:
                cur.execute(
                    """
                    INSERT INTO catalog.category_translation (category_id, locale_code, name)
                    VALUES (%s, %s, %s)
                    ON CONFLICT (category_id, locale_code) DO UPDATE SET name = EXCLUDED.name
                    """,
                    (category_id, locale, name),
                )
            for country_id, _code in countries:
                cur.execute(
                    """
                    INSERT INTO catalog.category_country (category_id, country_id, enabled)
                    VALUES (%s, %s, TRUE)
                    ON CONFLICT (category_id, country_id) DO UPDATE SET enabled = TRUE
                    """,
                    (category_id, country_id),
                )
            return category_id

        # Excel columns are a nested chain:
        # Main -> Subcategory 1 -> Subcategory 2 -> Subcategory 3
        print("Inserting nested category chains…", flush=True)
        for main_name, descendants in taxonomy:
            chain = [main_name, *descendants]
            parent_id = None
            for depth, name in enumerate(chain):
                code = unique_code(name if depth == 0 else f"{main_name}-{depth}-{name}")
                category_id = insert_category(name, parent_id, code)
                product_rows.extend(sample_products_for(main_name, name))
                parent_id = category_id
            print(f"  chain: {' > '.join(chain)}", flush=True)

        print(f"Inserting {len(product_rows)} products…", flush=True)
        for product in product_rows:
            cur.execute(
                """
                INSERT INTO products (name, description, category, brand, price, currency, source)
                VALUES (%s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    product["name"],
                    product["description"],
                    product["category"],
                    product["brand"],
                    product["price"],
                    product["currency"],
                    product["source"],
                ),
            )
            product_id = cur.fetchone()[0]
            # Deterministic placeholder image so the storefront has media.
            image_url = f"https://picsum.photos/seed/sukilo-{product_id}/800/600"
            cur.execute(
                """
                INSERT INTO product_images (product_id, image_url, is_primary)
                VALUES (%s, %s, TRUE)
                """,
                (product_id, image_url),
            )

        cur.execute("SELECT count(*) FROM catalog.category")
        cat_count = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM products")
        product_count = cur.fetchone()[0]
        cur.execute("SELECT count(*) FROM iam.user_account")
        user_count = cur.fetchone()[0]
        print(f"Seeded categories={cat_count} products={product_count} users={user_count}")


def main() -> int:
    taxonomy = read_excel_rows()
    if not taxonomy:
        print("Excel contained no categories.", file=sys.stderr)
        return 1
    print(f"Loaded {len(taxonomy)} main categories from Excel")
    dsn = load_dsn()
    with psycopg.connect(dsn) as conn:
        try:
            purge_and_seed(conn, taxonomy)
            conn.commit()
        except Exception:
            conn.rollback()
            raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
