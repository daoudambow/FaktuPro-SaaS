"""Mouvements de stock et historique traçable (isolés par entreprise)."""
from __future__ import annotations

import math

from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from .db import get_db
from .decorators import admin_required, login_required
from .utils import clean_line, log_activity, parse_int

bp = Blueprint("stock", __name__, url_prefix="/stock")

PER_PAGE = 50
MAX_ADJUSTMENT_QUANTITY = 1_000_000_000

MOVEMENT_TYPES = ("initial", "adjustment", "invoice_sale", "invoice_cancel")
MOVEMENT_TYPE_LABELS = {
    "initial": "Stock initial",
    "adjustment": "Ajustement manuel",
    "invoice_sale": "Vente sur facture",
    "invoice_cancel": "Annulation de facture",
}


def record_stock_movement(
    db,
    company_id: int,
    product_id: int,
    product_label: str,
    movement_type: str,
    quantity_delta: int,
    stock_after: int,
    *,
    invoice_id: int | None = None,
    note: str = "",
    created_by: int | None = None,
) -> int:
    """Insère un mouvement de stock. Ne modifie jamais `products.stock`.

    L'appelant doit avoir déjà mis à jour le stock réel (ou être sur le point de
    le faire) dans la même transaction, et fournir le `stock_after` réel.
    """
    if movement_type not in MOVEMENT_TYPES:
        raise ValueError("Type de mouvement de stock invalide.")
    if isinstance(quantity_delta, bool) or isinstance(stock_after, bool):
        raise ValueError("Valeurs de stock invalides.")
    try:
        delta = int(quantity_delta)
        after = int(stock_after)
        product_key = int(product_id)
    except (TypeError, ValueError) as exc:
        raise ValueError("Valeurs de stock invalides.") from exc
    if delta == 0:
        raise ValueError("La variation de stock ne peut pas être nulle.")
    label = clean_line(product_label, 160)
    if not label:
        raise ValueError("Le libellé du produit est obligatoire.")
    note_text = clean_line(note, 300) if note is not None else ""
    cursor = db.execute(
        """
        INSERT INTO stock_movements (company_id, product_id, product_label, movement_type,
                                     quantity_delta, stock_after, invoice_id, note, created_by)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            int(company_id),
            product_key,
            label,
            movement_type,
            delta,
            after,
            int(invoice_id) if invoice_id is not None else None,
            note_text,
            int(created_by) if created_by is not None else None,
        ),
    )
    return cursor.lastrowid


@bp.get("")
@login_required
def index():
    db = get_db()
    cid = g.company["id"]

    raw_product_id = request.args.get("product_id")
    product_filter = None
    if raw_product_id not in (None, ""):
        product_filter = parse_int(raw_product_id, 1)
    movement_type = clean_line(
        request.args.get("movement_type") or request.args.get("type"), 40
    )
    if movement_type not in MOVEMENT_TYPES:
        movement_type = ""
    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = ["sm.company_id = ?"]
    params: list = [cid]
    if product_filter is not None:
        clauses.append("sm.product_id = ?")
        params.append(product_filter)
    if movement_type:
        clauses.append("sm.movement_type = ?")
        params.append(movement_type)
    where = "WHERE " + " AND ".join(clauses)

    total = db.execute(
        f"SELECT COUNT(*) FROM stock_movements sm {where}", params
    ).fetchone()[0]
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    movements = db.execute(
        f"""
        SELECT sm.*,
               p.id AS current_product_id,
               i.number AS invoice_number,
               u.name AS user_name,
               u.email AS user_email
        FROM stock_movements sm
        LEFT JOIN products p ON p.id = sm.product_id AND p.company_id = sm.company_id
        LEFT JOIN invoices i ON i.id = sm.invoice_id AND i.company_id = sm.company_id
        LEFT JOIN users u ON u.id = sm.created_by
        {where}
        ORDER BY sm.id DESC
        LIMIT ? OFFSET ?
        """,
        [*params, PER_PAGE, (page - 1) * PER_PAGE],
    ).fetchall()

    products = db.execute(
        "SELECT id, name, stock, unit, is_service, is_active FROM products "
        "WHERE company_id = ? ORDER BY is_active DESC, name COLLATE NOCASE",
        (cid,),
    ).fetchall()
    stockable_products = [
        product for product in products
        if not product["is_service"] and product["is_active"]
    ]

    filter_args: dict[str, str] = {}
    if product_filter is not None:
        filter_args["product_id"] = str(product_filter)
    if movement_type:
        filter_args["movement_type"] = movement_type
    prev_url = (
        url_for("stock.index", page=page - 1, **filter_args) if page > 1 else ""
    )
    next_url = (
        url_for("stock.index", page=page + 1, **filter_args) if page < pages else ""
    )

    return render_template(
        "stock/index.html",
        movements=movements,
        products=products,
        stockable_products=stockable_products,
        movement_types=MOVEMENT_TYPES,
        movement_type_labels=MOVEMENT_TYPE_LABELS,
        product_filter=product_filter,
        movement_type=movement_type,
        page=page,
        pages=pages,
        total=total,
        prev_url=prev_url,
        next_url=next_url,
    )


class _AdjustmentError(Exception):
    pass


class _InsufficientStock(Exception):
    pass


@bp.post("")
@bp.post("/ajuster")
@login_required
@admin_required
def adjust():
    db = get_db()
    cid = g.company["id"]

    raw_product_id = request.form.get("product_id")
    product = None
    if raw_product_id not in (None, ""):
        product_id = parse_int(raw_product_id, 1)
        if product_id is not None:
            product = db.execute(
                "SELECT id, name, stock, is_service, is_active FROM products "
                "WHERE id = ? AND company_id = ?",
                (product_id, cid),
            ).fetchone()
    if (
        not product
        or int(product["is_service"]) != 0
        or int(product["is_active"]) != 1
    ):
        flash("Produit stockable actif introuvable dans cette entreprise.", "error")
        return redirect(url_for("stock.index"))

    raw_direction = clean_line(
        request.form.get("direction") or request.form.get("sens"), 20
    ).lower()
    if raw_direction in ("in", "entree", "entrée", "+"):
        direction = "in"
    elif raw_direction in ("out", "sortie", "-"):
        direction = "out"
    else:
        flash("Choisissez un sens valide : entrée ou sortie.", "error")
        return redirect(url_for("stock.index"))

    quantity = parse_int(
        request.form.get("quantity"), 1, MAX_ADJUSTMENT_QUANTITY
    )
    if quantity is None:
        flash("Quantité invalide : indiquez un entier strictement positif.", "error")
        return redirect(url_for("stock.index"))

    raw_note = request.form.get("note")
    if raw_note is None:
        raw_note = request.form.get("motif")
    if raw_note is None:
        raw_note = request.form.get("reason")
    motif = str(raw_note if raw_note is not None else "").strip()
    if not motif:
        flash("Le motif de l'ajustement est obligatoire.", "error")
        return redirect(url_for("stock.index"))
    if len(motif) > 300:
        flash("Le motif ne doit pas dépasser 300 caractères.", "error")
        return redirect(url_for("stock.index"))
    note = clean_line(motif, 300)

    delta = quantity if direction == "in" else -quantity
    try:
        with db:
            if direction == "in":
                updated = db.execute(
                    "UPDATE products SET stock = stock + ?, updated_at = datetime('now') "
                    "WHERE id = ? AND company_id = ? AND is_service = 0 AND is_active = 1",
                    (quantity, product["id"], cid),
                )
            else:
                updated = db.execute(
                    "UPDATE products SET stock = stock - ?, updated_at = datetime('now') "
                    "WHERE id = ? AND company_id = ? AND is_service = 0 AND is_active = 1 "
                    "AND stock >= ?",
                    (quantity, product["id"], cid, quantity),
                )
            if updated.rowcount != 1:
                if direction == "out":
                    raise _InsufficientStock()
                raise _AdjustmentError("Produit indisponible.")
            row = db.execute(
                "SELECT stock FROM products WHERE id = ? AND company_id = ?",
                (product["id"], cid),
            ).fetchone()
            if not row:
                raise _AdjustmentError("Produit indisponible.")
            stock_after = int(row["stock"])
            record_stock_movement(
                db,
                cid,
                product["id"],
                product["name"],
                "adjustment",
                delta,
                stock_after,
                note=note,
                created_by=g.user["id"],
            )
            log_activity(
                db,
                "ajustement_stock",
                "produit",
                product["id"],
                f"{product['name']} : {delta:+d} — {note}",
            )
    except _InsufficientStock:
        flash(
            "Stock insuffisant pour cet ajustement : il ne peut pas devenir négatif",
            "error",
        )
        return redirect(url_for("stock.index"))
    except _AdjustmentError as exc:
        flash(str(exc), "error")
        return redirect(url_for("stock.index"))

    flash(
        f"Ajustement de stock enregistré pour « {product['name']} » ({delta:+d}).",
        "success",
    )
    return redirect(url_for("stock.index"))
