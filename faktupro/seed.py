"""Données de démonstration pour FaktuPro (commande : flask --app app seed-demo)."""
from __future__ import annotations

from datetime import date, timedelta
from decimal import Decimal, ROUND_HALF_UP


def _totals(items: list[tuple[int, int]], discount: int, rate: float) -> dict:
    subtotal = sum(q * p for q, p in items)
    taxable = subtotal - discount
    tax = int((Decimal(taxable) * Decimal(str(rate)) / Decimal(100)).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    return {"subtotal": subtotal, "discount": discount, "tax": tax, "total": taxable + tax}


def seed_demo(db, company_id: int) -> dict:
    created = {"clients": 0, "products": 0, "invoices": 0}
    today = date.today()

    company = db.execute("SELECT base_currency FROM companies WHERE id = ?", (company_id,)).fetchone()
    currency_code = (company["base_currency"] if company else "XOF") or "XOF"

    if db.execute("SELECT COUNT(*) FROM clients WHERE company_id = ?", (company_id,)).fetchone()[0] == 0:
        clients = [
            (company_id, "Awa Ndiaye", "Boulangerie du Plateau", "awa.ndiaye@example.com", "+221 77 100 20 30",
             "12 rue Carnot", "Dakar", "SN-DK-2024-1187", "Client fidèle, paiement par virement."),
            (company_id, "Moussa Diop", "Diop & Frères SARL", "m.diop@example.com", "+221 76 555 44 33",
             "Route de Rufisque", "Rufisque", "SN-RF-2023-0942", ""),
            (company_id, "Fatou Sarr", "Cabinet Sarr Conseil", "contact@sarr-conseil.example", "+221 78 222 11 00",
             "Sacré-Cœur 3", "Dakar", "", "Facturation au nom de la société."),
            (company_id, "Ibrahima Fall", "Atelier Fall Menuiserie", "atelier.fall@example.com", "+221 70 909 80 70",
             "Keur Massar", "Dakar", "SN-DK-2025-0311", ""),
        ]
        db.executemany(
            "INSERT INTO clients (company_id, name, company, email, phone, address, city, ninea, notes) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            clients,
        )
        created["clients"] = len(clients)

    if db.execute("SELECT COUNT(*) FROM products WHERE company_id = ?", (company_id,)).fetchone()[0] == 0:
        products = [
            (company_id, "SRV-001", "Prestation de conseil (jour)", "Accompagnement et audit sur site.", "Services", "jour", 75000, 0, 0, 0, 1, 1),
            (company_id, "SRV-002", "Installation et configuration", "Mise en service et configuration complète.", "Services", "forfait", 45000, 0, 0, 0, 1, 1),
            (company_id, "PRD-101", "Ordinateur portable pro 14\"", "16 Go RAM, 512 Go SSD, garantie 12 mois.", "Informatique", "pièce", 485000, 410000, 8, 3, 0, 1),
            (company_id, "PRD-102", "Écran 24\" Full HD", "Dalle IPS, HDMI + DisplayPort.", "Informatique", "pièce", 115000, 92000, 14, 4, 0, 1),
            (company_id, "PRD-103", "Imprimante multifonction laser", "Recto-verso automatique, réseau Wi-Fi.", "Bureau", "pièce", 235000, 195000, 3, 3, 0, 1),
            (company_id, "PRD-104", "Onduleur 1500 VA", "Protection contre coupures et surtensions.", "Énergie", "pièce", 95000, 76000, 0, 2, 0, 1),
            (company_id, "PRD-105", "Disque SSD 1 To", "SATA III, lecture 550 Mo/s.", "Informatique", "pièce", 58000, 44000, 22, 5, 0, 1),
            (company_id, "PRD-106", "Switch réseau 8 ports Gigabit", "Boîtier métal, plug and play.", "Réseau", "pièce", 42000, 31000, 6, 3, 0, 1),
        ]
        db.executemany(
            "INSERT INTO products (company_id, sku, name, description, category, unit, price, cost, stock, "
            "stock_alert, is_service, is_active) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            products,
        )
        created["products"] = len(products)

    if (
        db.execute("SELECT COUNT(*) FROM invoices WHERE company_id = ?", (company_id,)).fetchone()[0] == 0
        and created["clients"]
    ):
        clients = db.execute(
            "SELECT id, name FROM clients WHERE company_id = ? ORDER BY id LIMIT 4", (company_id,)
        ).fetchall()
        products = db.execute(
            "SELECT id, name, price FROM products WHERE company_id = ? AND is_active = 1 ORDER BY id",
            (company_id,),
        ).fetchall()
        if len(clients) >= 4 and len(products) >= 7:
            service_1, service_2 = products[0], products[1]
            laptop, screen, printer, ssd = products[2], products[3], products[4], products[6]
            discount_rate = 18.0
            scenarios = [
                (0, -22, 8, "paid", 0, [(laptop, 2), (ssd, 2), (service_2, 1)], 1.0),
                (1, -9, 21, "partial", 5000, [(printer, 1), (screen, 2), (service_1, 1)], 0.4),
                (2, -3, 27, "sent", 0, [(screen, 3), (service_2, 1)], 0.0),
                (3, 0, 30, "draft", 0, [(ssd, 1), (screen, 1)], 0.0),
            ]
            seq = 1
            for client_idx, issue_offset, due_offset, status, discount, lines, paid_ratio in scenarios:
                client = clients[client_idx]
                issue_date = (today + timedelta(days=issue_offset)).isoformat()
                due_date = (today + timedelta(days=due_offset)).isoformat()
                items = [(qty, product["price"]) for product, qty in lines]
                totals = _totals(items, discount, discount_rate)
                number = f"FAC-{issue_date[:4]}-{seq:04d}"
                seq += 1
                amount_paid = int(round(totals["total"] * paid_ratio)) if status in ("paid", "partial") else 0
                if status == "paid":
                    amount_paid = totals["total"]
                cur = db.execute(
                    """
                    INSERT INTO invoices (company_id, number, client_id, status, issue_date, due_date, notes,
                                          subtotal, discount, tax_rate, tax_amount, total, amount_paid,
                                          currency_code, exchange_rate, sent_at, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?, ?)
                    """,
                    (
                        company_id, number, client["id"], status, issue_date, due_date,
                        "Facture de démonstration." if status == "draft" else "",
                        totals["subtotal"], totals["discount"], discount_rate, totals["tax"], totals["total"],
                        amount_paid, currency_code,
                        f"{issue_date} 09:00:00" if status != "draft" else None,
                        f"{issue_date} 09:00:00", f"{issue_date} 09:00:00",
                    ),
                )
                invoice_id = cur.lastrowid
                for position, (product, qty) in enumerate(lines):
                    line_total = product["price"] * qty
                    db.execute(
                        """
                        INSERT INTO invoice_items (company_id, invoice_id, product_id, description, quantity,
                                                   unit_price, line_total, position)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (company_id, invoice_id, product["id"], product["name"], qty, product["price"], line_total, position),
                    )
                if amount_paid > 0:
                    method = "Virement" if status == "paid" else "Wave"
                    db.execute(
                        "INSERT INTO payments (company_id, invoice_id, amount, currency_code, method, reference, paid_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (company_id, invoice_id, amount_paid, currency_code, method, f"DEMO-{seq:03d}",
                         (today + timedelta(days=min(issue_offset + 2, 0))).isoformat()),
                    )
                created["invoices"] += 1

    return created
