"""Gestion du catalogue produits et services (isolée par entreprise)."""
from __future__ import annotations

import math

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .billing import quota_problem
from .currency import amount_input_value
from .db import get_db
from .decorators import commercial_write_required, login_required
from .stock import record_stock_movement
from .utils import (
    active_currency_code,
    active_currency_decimals,
    clean_line,
    clean_text,
    get_settings,
    log_activity,
    parse_amount,
    parse_int,
)

bp = Blueprint("products", __name__, url_prefix="/produits")

PER_PAGE = 12
STOCK_FILTERS = {
    "all": "",
    "low": "p.is_service = 0 AND p.is_active = 1 AND p.stock <= p.stock_alert",
    "out": "p.is_service = 0 AND p.is_active = 1 AND p.stock = 0",
    "services": "p.is_service = 1 AND p.is_active = 1",
    "inactive": "p.is_active = 0",
}


def _product_form_data(form, decimals: int) -> tuple[dict, dict]:
    data = {
        "sku": clean_line(form.get("sku"), 40).upper(),
        "name": clean_line(form.get("name"), 160),
        "description": clean_text(form.get("description"), 1000),
        "category": clean_line(form.get("category"), 80),
        "unit": clean_line(form.get("unit"), 30) or "pièce",
        "price": clean_line(form.get("price"), 30),
        "cost": clean_line(form.get("cost"), 30),
        "stock": clean_line(form.get("stock"), 20),
        "stock_alert": clean_line(form.get("stock_alert"), 20),
        "stock_note": clean_line(
            form.get("stock_note") or form.get("stock_reason") or "", 300
        ),
        "is_service": 1 if form.get("is_service") else 0,
        "is_active": 1 if form.get("is_active") else 0,
    }
    errors = {}

    if not data["name"]:
        errors["name"] = "Le nom du produit ou service est obligatoire."

    price = parse_amount(data["price"], decimals)
    if data["price"] == "":
        errors["price"] = "Le prix de vente est obligatoire."
    elif price is None:
        errors["price"] = "Prix invalide (montant positif dans la devise de l'entreprise)."

    cost = 0
    if data["cost"] != "":
        parsed_cost = parse_amount(data["cost"], decimals)
        if parsed_cost is None:
            errors["cost"] = "Coût d'achat invalide (montant positif dans la devise de l'entreprise)."
        else:
            cost = parsed_cost

    stock = 0
    if data["stock"] != "":
        parsed_stock = parse_int(data["stock"], 0, 1_000_000_000)
        if parsed_stock is None:
            errors["stock"] = "Stock invalide (entier positif ou nul)."
        else:
            stock = parsed_stock

    stock_alert = 5
    if data["stock_alert"] != "":
        parsed_alert = parse_int(data["stock_alert"], 0, 1_000_000)
        if parsed_alert is None:
            errors["stock_alert"] = "Seuil d'alerte invalide."
        else:
            stock_alert = parsed_alert

    data["_price"] = price
    data["_cost"] = cost
    data["_stock"] = stock
    data["_stock_alert"] = stock_alert
    return data, errors


@bp.get("")
@login_required
def index():
    db = get_db()
    cid = g.company["id"]
    q = clean_line(request.args.get("q"), 80)
    stock_filter = request.args.get("stock", "all")
    if stock_filter not in STOCK_FILTERS:
        stock_filter = "all"
    page = parse_int(request.args.get("page"), 1, 100000) or 1

    clauses = ["p.company_id = ?"]
    params: list = [cid]
    where_stock = STOCK_FILTERS[stock_filter]
    if where_stock:
        clauses.append(f"({where_stock})")
    if q:
        clauses.append("(p.name LIKE ? OR p.sku LIKE ? OR p.category LIKE ? OR p.description LIKE ?)")
        like = f"%{q}%"
        params.extend([like, like, like, like])
    where = "WHERE " + " AND ".join(clauses)

    total = db.execute(f"SELECT COUNT(*) FROM products p {where}", params).fetchone()[0]
    pages = max(1, math.ceil(total / PER_PAGE))
    page = min(page, pages)
    products = db.execute(
        f"SELECT p.* FROM products p {where} ORDER BY p.is_active DESC, p.name COLLATE NOCASE LIMIT ? OFFSET ?",
        [*params, PER_PAGE, (page - 1) * PER_PAGE],
    ).fetchall()
    return render_template(
        "products/index.html",
        products=products,
        q=q,
        stock_filter=stock_filter,
        page=page,
        pages=pages,
        total=total,
    )


@bp.route("/nouveau", methods=["GET", "POST"])
@commercial_write_required
def create():
    db = get_db()
    cid = g.company["id"]
    decimals = active_currency_decimals()
    settings = get_settings(db)
    default_alert = parse_int(settings.get("default_stock_alert"), 0, 1_000_000)
    if default_alert is None:
        default_alert = 5
    data = {
        "sku": "", "name": "", "description": "", "category": "", "unit": "pièce",
        "price": "", "cost": "", "stock": "0", "stock_alert": str(default_alert),
        "stock_note": "", "is_service": 0, "is_active": 1,
    }
    errors = {}
    if request.method == "POST":
        data, errors = _product_form_data(request.form, decimals)
        if data["sku"]:
            dup = db.execute(
                "SELECT id FROM products WHERE company_id = ? AND LOWER(sku) = LOWER(?)", (cid, data["sku"])
            ).fetchone()
            if dup:
                errors["sku"] = "Ce code / SKU existe déjà."
        if not errors:
            problem = quota_problem(db, cid, "products", 1)
            if problem:
                flash(problem, "error")
                return redirect(url_for("products.index"))
            with db:
                cur = db.execute(
                    """
                    INSERT INTO products (company_id, sku, name, description, category, unit, price, cost, stock,
                                          stock_alert, is_service, is_active)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid, data["sku"] or None, data["name"], data["description"], data["category"], data["unit"],
                        data["_price"], data["_cost"], data["_stock"], data["_stock_alert"],
                        data["is_service"], data["is_active"],
                    ),
                )
                product_id = cur.lastrowid
                if not data["is_service"] and data["_stock"] > 0:
                    record_stock_movement(
                        db, cid, product_id, data["name"], "initial",
                        data["_stock"], data["_stock"],
                        note="Stock initial à la création du produit",
                        created_by=g.user["id"],
                    )
                log_activity(db, "creation", "produit", product_id, f"Produit {data['name']}")
            flash(f"Produit « {data['name']} » ajouté au catalogue.", "success")
            return redirect(url_for("products.index"))
    return render_template(
        "products/form.html", data=data, errors=errors, product=None,
        currency_code=active_currency_code(),
    )


@bp.route("/<int:product_id>/modifier", methods=["GET", "POST"])
@commercial_write_required
def edit(product_id: int):
    db = get_db()
    cid = g.company["id"]
    base_code = active_currency_code()
    decimals = active_currency_decimals()
    product = db.execute(
        "SELECT * FROM products WHERE id = ? AND company_id = ?", (product_id, cid)
    ).fetchone()
    if not product:
        abort(404)
    data = {
        "sku": product["sku"] or "",
        "name": product["name"],
        "description": product["description"],
        "category": product["category"],
        "unit": product["unit"],
        "price": amount_input_value(product["price"], base_code),
        "cost": amount_input_value(product["cost"], base_code),
        "stock": str(product["stock"]),
        "stock_alert": str(product["stock_alert"]),
        "stock_note": "",
        "is_service": product["is_service"],
        "is_active": product["is_active"],
    }
    errors = {}
    if request.method == "POST":
        data, errors = _product_form_data(request.form, decimals)
        if data["sku"]:
            dup = db.execute(
                "SELECT id FROM products WHERE company_id = ? AND LOWER(sku) = LOWER(?) AND id != ?",
                (cid, data["sku"], product_id),
            ).fetchone()
            if dup:
                errors["sku"] = "Ce code / SKU existe déjà."
        if not errors:
            old_stock = int(product["stock"])
            new_stock = int(data["_stock"])
            with db:
                db.execute(
                    """
                    UPDATE products SET sku = ?, name = ?, description = ?, category = ?, unit = ?,
                        price = ?, cost = ?, stock = ?, stock_alert = ?, is_service = ?, is_active = ?,
                        updated_at = datetime('now')
                    WHERE id = ? AND company_id = ?
                    """,
                    (
                        data["sku"] or None, data["name"], data["description"], data["category"], data["unit"],
                        data["_price"], data["_cost"], data["_stock"], data["_stock_alert"],
                        data["is_service"], data["is_active"], product_id, cid,
                    ),
                )
                if not data["is_service"] and new_stock != old_stock:
                    reason = data["stock_note"] or "Ajustement manuel via la fiche produit"
                    record_stock_movement(
                        db, cid, product_id, data["name"], "adjustment",
                        new_stock - old_stock, new_stock,
                        note=reason,
                        created_by=g.user["id"],
                    )
                log_activity(db, "modification", "produit", product_id, f"Produit {data['name']}")
            flash("Produit mis à jour.", "success")
            return redirect(url_for("products.index"))
    return render_template(
        "products/form.html", data=data, errors=errors, product=product,
        currency_code=base_code,
    )


@bp.post("/<int:product_id>/supprimer")
@commercial_write_required
def delete(product_id: int):
    db = get_db()
    cid = g.company["id"]
    product = db.execute(
        "SELECT id, name FROM products WHERE id = ? AND company_id = ?", (product_id, cid)
    ).fetchone()
    if not product:
        abort(404)
    used = db.execute(
        "SELECT COUNT(*) FROM invoice_items WHERE company_id = ? AND product_id = ?", (cid, product_id)
    ).fetchone()[0]
    if used:
        flash(
            "Ce produit apparaît sur des factures existantes : désactivez-le au lieu de le supprimer.",
            "error",
        )
        return redirect(url_for("products.index"))
    db.execute("DELETE FROM products WHERE id = ? AND company_id = ?", (product_id, cid))
    log_activity(db, "suppression", "produit", product_id, f"Produit {product['name']}")
    db.commit()
    flash(f"Produit « {product['name']} » supprimé.", "success")
    return redirect(url_for("products.index"))
