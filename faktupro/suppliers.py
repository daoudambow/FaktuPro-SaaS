"""Fournisseurs et factures fournisseurs (saisie manuelle, accès admin d'entreprise)."""
from __future__ import annotations

from flask import Blueprint, abort, flash, g, redirect, render_template, request, url_for

from .currency import amount_input_value
from .db import get_db
from .decorators import admin_required, login_required
from .utils import (
    EMAIL_RE,
    PAYMENT_METHODS,
    active_currency_code,
    active_currency_decimals,
    add_days,
    clean_line,
    clean_text,
    format_money,
    get_settings,
    log_activity,
    parse_amount,
    parse_date,
    parse_int,
    today_iso,
)

suppliers_bp = Blueprint("suppliers", __name__, url_prefix="/fournisseurs")
supplier_invoices_bp = Blueprint(
    "supplier_invoices", __name__, url_prefix="/factures-fournisseurs"
)

SUPPLIER_INVOICE_STATUSES = ("draft", "open", "partial", "paid", "cancelled")
SUPPLIER_INVOICE_STATUS_LABELS = {
    "draft": "Brouillon",
    "open": "À payer",
    "partial": "Partiellement payée",
    "paid": "Payée",
    "cancelled": "Annulée",
}
STATUS_BADGE_CLASSES = {
    "draft": "draft",
    "open": "pending",
    "partial": "partial",
    "paid": "paid",
    "cancelled": "cancelled",
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _supplier_form_data(form) -> tuple[dict, dict]:
    data = {
        "name": clean_line(form.get("name"), 201),
        "contact_name": clean_line(form.get("contact_name"), 151),
        "phone": clean_line(form.get("phone"), 51),
        "email": clean_line(form.get("email"), 255),
        "address": clean_line(form.get("address"), 301),
        "tax_id": clean_line(form.get("tax_id"), 51),
        "notes": clean_text(form.get("notes"), 501),
    }
    errors: dict[str, str] = {}
    if not data["name"]:
        errors["name"] = "Le nom du fournisseur est obligatoire."
    elif len(data["name"]) > 200:
        errors["name"] = "Le nom du fournisseur ne doit pas dépasser 200 caractères."
    limits = (
        ("contact_name", "Le nom du contact", 150),
        ("phone", "Le téléphone", 50),
        ("address", "L'adresse", 300),
        ("tax_id", "L'identifiant fiscal", 50),
    )
    for field, label, limit in limits:
        if len(data[field]) > limit:
            errors[field] = f"{label} ne doit pas dépasser {limit} caractères."
    if data["email"]:
        if len(data["email"]) > 254:
            errors["email"] = "L'adresse e-mail ne doit pas dépasser 254 caractères."
        elif not EMAIL_RE.match(data["email"]):
            errors["email"] = "Adresse e-mail invalide."
    if len(data["notes"]) > 500:
        errors["notes"] = "Les notes ne doivent pas dépasser 500 caractères."
    return data, errors


def _supplier_defaults() -> dict:
    return {
        "name": "",
        "contact_name": "",
        "phone": "",
        "email": "",
        "address": "",
        "tax_id": "",
        "notes": "",
    }


def _supplier_invoice_form_data(db, cid: int, form, decimals: int) -> tuple[dict, dict]:
    data = {
        "supplier_id": clean_line(form.get("supplier_id"), 20),
        "supplier_invoice_number": clean_line(form.get("supplier_invoice_number"), 81),
        "issue_date": clean_line(form.get("issue_date"), 20),
        "due_date": clean_line(form.get("due_date"), 20),
        "amount": clean_line(form.get("amount"), 40),
        "notes": clean_text(form.get("notes"), 501),
    }
    errors: dict[str, str] = {}

    supplier = None
    supplier_id = parse_int(data["supplier_id"], 1)
    if supplier_id:
        supplier = db.execute(
            "SELECT id, is_active FROM suppliers WHERE id = ? AND company_id = ?",
            (supplier_id, cid),
        ).fetchone()
    if not supplier:
        errors["supplier_id"] = "Choisissez un fournisseur actif."
    elif not supplier["is_active"]:
        errors["supplier_id"] = "Ce fournisseur est désactivé : choisissez un fournisseur actif."

    number = data["supplier_invoice_number"]
    if not number:
        errors["supplier_invoice_number"] = "Le numéro de facture fournisseur est obligatoire."
    elif len(number) > 80:
        errors["supplier_invoice_number"] = (
            "Le numéro de facture fournisseur ne doit pas dépasser 80 caractères."
        )

    issue_date = parse_date(data["issue_date"])
    if not issue_date:
        errors["issue_date"] = "Date de facture invalide (format AAAA-MM-JJ)."
    due_date = parse_date(data["due_date"])
    if not due_date:
        errors["due_date"] = "Date d'échéance invalide (format AAAA-MM-JJ)."
    elif issue_date and due_date < issue_date:
        errors["due_date"] = (
            "La date d'échéance doit être égale ou postérieure à la date de facture."
        )

    amount = parse_amount(data["amount"], decimals)
    if amount is None or amount <= 0:
        errors["amount"] = (
            "Montant invalide (montant strictement positif dans la devise de base)."
        )

    if len(data["notes"]) > 500:
        errors["notes"] = "Les notes ne doivent pas dépasser 500 caractères."

    if supplier and number and "supplier_invoice_number" not in errors:
        duplicate = db.execute(
            "SELECT 1 FROM supplier_invoices "
            "WHERE company_id = ? AND supplier_id = ? "
            "AND LOWER(supplier_invoice_number) = LOWER(?) LIMIT 1",
            (cid, supplier["id"], number),
        ).fetchone()
        if duplicate:
            errors["supplier_invoice_number"] = (
                "Cette facture est déjà enregistrée pour ce fournisseur."
            )

    data["_supplier"] = supplier if supplier and supplier["is_active"] else None
    data["_issue_date"] = issue_date
    data["_due_date"] = due_date
    data["_amount"] = amount if amount is not None and amount > 0 else None
    return data, errors


def _invoice_defaults() -> dict:
    today = today_iso()
    return {
        "supplier_id": "",
        "supplier_invoice_number": "",
        "issue_date": today,
        "due_date": add_days(today, 30),
        "amount": "",
        "notes": "",
    }


def _active_suppliers(db, cid: int):
    return db.execute(
        "SELECT id, name FROM suppliers WHERE company_id = ? AND is_active = 1 "
        "ORDER BY name COLLATE NOCASE, id",
        (cid,),
    ).fetchall()


def recalculate_supplier_invoice_payments(
    db, company_id: int, invoice_id: int
) -> tuple[int, str]:
    """Recalcule amount_paid et le statut d'une facture fournisseur depuis ses paiements.

    À appeler dans la même transaction que la création/suppression du paiement.
    """
    invoice = db.execute(
        "SELECT amount FROM supplier_invoices WHERE id = ? AND company_id = ?",
        (invoice_id, company_id),
    ).fetchone()
    if not invoice:
        return 0, "open"
    paid = int(
        db.execute(
            "SELECT COALESCE(SUM(amount), 0) FROM supplier_payments "
            "WHERE company_id = ? AND supplier_invoice_id = ?",
            (company_id, invoice_id),
        ).fetchone()[0]
        or 0
    )
    total = int(invoice["amount"] or 0)
    if paid >= total:
        status = "paid"
    elif paid > 0:
        status = "partial"
    else:
        status = "open"
    db.execute(
        "UPDATE supplier_invoices SET amount_paid = ?, status = ?, updated_at = datetime('now') "
        "WHERE id = ? AND company_id = ?",
        (paid, status, invoice_id, company_id),
    )
    return paid, status


# ---------------------------------------------------------------------------
# Fournisseurs
# ---------------------------------------------------------------------------
@suppliers_bp.get("")
@login_required
@admin_required
def index():
    db = get_db()
    cid = g.company["id"]
    q = clean_line(request.args.get("q"), 80)
    clauses = ["s.company_id = ?"]
    params: list = [cid]
    if q:
        like = f"%{q.lower()}%"
        clauses.append(
            "(LOWER(s.name) LIKE ? OR LOWER(s.phone) LIKE ? OR LOWER(s.tax_id) LIKE ?)"
        )
        params.extend([like, like, like])
    suppliers = db.execute(
        f"""
        SELECT s.*,
               COALESCE((
                   SELECT SUM(si.amount - si.amount_paid)
                   FROM supplier_invoices si
                   WHERE si.company_id = s.company_id AND si.supplier_id = s.id
                     AND si.status IN ('open', 'partial')
               ), 0) AS amount_due
        FROM suppliers s
        WHERE {' AND '.join(clauses)}
        ORDER BY s.is_active DESC, s.name COLLATE NOCASE, s.id
        """,
        params,
    ).fetchall()
    return render_template(
        "suppliers/index.html",
        suppliers=suppliers,
        q=q,
        currency_code=active_currency_code(),
        active_tab="suppliers",
    )


@suppliers_bp.route("/nouveau", methods=["GET", "POST"])
@login_required
@admin_required
def create():
    db = get_db()
    cid = g.company["id"]
    data = _supplier_defaults()
    errors: dict[str, str] = {}

    if request.method == "POST":
        data, errors = _supplier_form_data(request.form)
        if not errors:
            with db:
                cursor = db.execute(
                    """
                    INSERT INTO suppliers (company_id, name, contact_name, phone, email,
                                           address, tax_id, notes)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        data["name"],
                        data["contact_name"],
                        data["phone"],
                        data["email"],
                        data["address"],
                        data["tax_id"],
                        data["notes"],
                    ),
                )
                supplier_id = cursor.lastrowid
                log_activity(
                    db,
                    "creation",
                    "fournisseur",
                    supplier_id,
                    f"Fournisseur « {data['name']} » créé",
                )
            flash(f"Fournisseur « {data['name']} » enregistré.", "success")
            return redirect(url_for("suppliers.detail", supplier_id=supplier_id))

    return render_template(
        "suppliers/form.html",
        data=data,
        errors=errors,
        supplier=None,
        active_tab="suppliers",
    )


@suppliers_bp.get("/<int:supplier_id>")
@login_required
@admin_required
def detail(supplier_id: int):
    db = get_db()
    cid = g.company["id"]
    supplier = db.execute(
        "SELECT * FROM suppliers WHERE id = ? AND company_id = ?", (supplier_id, cid)
    ).fetchone()
    if not supplier:
        abort(404)
    due_total = int(
        db.execute(
            "SELECT COALESCE(SUM(amount - amount_paid), 0) FROM supplier_invoices "
            "WHERE company_id = ? AND supplier_id = ? AND status IN ('open', 'partial')",
            (cid, supplier_id),
        ).fetchone()[0]
        or 0
    )
    invoices = db.execute(
        "SELECT * FROM supplier_invoices WHERE company_id = ? AND supplier_id = ? "
        "ORDER BY issue_date DESC, id DESC LIMIT 20",
        (cid, supplier_id),
    ).fetchall()
    return render_template(
        "suppliers/detail.html",
        supplier=supplier,
        due_total=due_total,
        invoices=invoices,
        currency_code=active_currency_code(),
        today_iso=today_iso(),
        status_labels=SUPPLIER_INVOICE_STATUS_LABELS,
        badge_classes=STATUS_BADGE_CLASSES,
        active_tab="suppliers",
    )


@suppliers_bp.route("/<int:supplier_id>/modifier", methods=["GET", "POST"])
@login_required
@admin_required
def edit(supplier_id: int):
    db = get_db()
    cid = g.company["id"]
    supplier = db.execute(
        "SELECT * FROM suppliers WHERE id = ? AND company_id = ?", (supplier_id, cid)
    ).fetchone()
    if not supplier:
        abort(404)
    data = {
        "name": supplier["name"] or "",
        "contact_name": supplier["contact_name"] or "",
        "phone": supplier["phone"] or "",
        "email": supplier["email"] or "",
        "address": supplier["address"] or "",
        "tax_id": supplier["tax_id"] or "",
        "notes": supplier["notes"] or "",
    }
    errors: dict[str, str] = {}

    if request.method == "POST":
        data, errors = _supplier_form_data(request.form)
        if not errors:
            with db:
                db.execute(
                    """
                    UPDATE suppliers
                    SET name = ?, contact_name = ?, phone = ?, email = ?, address = ?,
                        tax_id = ?, notes = ?, updated_at = datetime('now')
                    WHERE id = ? AND company_id = ?
                    """,
                    (
                        data["name"],
                        data["contact_name"],
                        data["phone"],
                        data["email"],
                        data["address"],
                        data["tax_id"],
                        data["notes"],
                        supplier_id,
                        cid,
                    ),
                )
                log_activity(
                    db,
                    "modification",
                    "fournisseur",
                    supplier_id,
                    f"Fournisseur « {data['name']} » modifié",
                )
            flash(f"Fournisseur « {data['name']} » mis à jour.", "success")
            return redirect(url_for("suppliers.detail", supplier_id=supplier_id))

    return render_template(
        "suppliers/form.html",
        data=data,
        errors=errors,
        supplier=supplier,
        active_tab="suppliers",
    )


@suppliers_bp.post("/<int:supplier_id>/toggle-actif")
@login_required
@admin_required
def toggle_active(supplier_id: int):
    db = get_db()
    cid = g.company["id"]
    supplier = db.execute(
        "SELECT id, name, is_active FROM suppliers WHERE id = ? AND company_id = ?",
        (supplier_id, cid),
    ).fetchone()
    if not supplier:
        abort(404)
    new_active = 0 if supplier["is_active"] else 1
    with db:
        db.execute(
            "UPDATE suppliers SET is_active = ?, updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ?",
            (new_active, supplier_id, cid),
        )
        state = "réactivé" if new_active else "désactivé"
        log_activity(
            db,
            "modification",
            "fournisseur",
            supplier_id,
            f"Fournisseur « {supplier['name']} » {state}",
        )
    flash(
        f"Fournisseur « {supplier['name']} » " + ("réactivé." if new_active else "désactivé."),
        "success",
    )
    return redirect(url_for("suppliers.detail", supplier_id=supplier_id))


# ---------------------------------------------------------------------------
# Factures fournisseurs
# ---------------------------------------------------------------------------
@supplier_invoices_bp.get("", endpoint="index")
@login_required
@admin_required
def invoices_index():
    db = get_db()
    cid = g.company["id"]
    today = today_iso()
    currency_code = active_currency_code()

    q = clean_line(request.args.get("q"), 80)
    status = clean_line(request.args.get("status"), 20)
    if status not in SUPPLIER_INVOICE_STATUSES:
        status = ""

    summary = db.execute(
        """
        SELECT COUNT(*) AS nb,
               COALESCE(SUM(amount - amount_paid), 0) AS total_due,
               COALESCE(SUM(CASE WHEN due_date < ? THEN amount - amount_paid ELSE 0 END), 0) AS overdue_due
        FROM supplier_invoices
        WHERE company_id = ? AND status IN ('open', 'partial')
        """,
        (today, cid),
    ).fetchone()

    clauses = ["si.company_id = ?"]
    params: list = [cid]
    if q:
        like = f"%{q.lower()}%"
        clauses.append(
            "(LOWER(si.supplier_invoice_number) LIKE ? OR LOWER(s.name) LIKE ?)"
        )
        params.extend([like, like])
    if status:
        clauses.append("si.status = ?")
        params.append(status)
    invoices = db.execute(
        f"""
        SELECT si.*, s.name AS supplier_name
        FROM supplier_invoices si
        JOIN suppliers s ON s.id = si.supplier_id AND s.company_id = si.company_id
        WHERE {' AND '.join(clauses)}
        ORDER BY CASE si.status
                     WHEN 'open' THEN 0
                     WHEN 'partial' THEN 1
                     WHEN 'draft' THEN 2
                     WHEN 'paid' THEN 3
                     ELSE 4
                 END,
                 si.due_date ASC, si.id DESC
        """,
        params,
    ).fetchall()

    return render_template(
        "supplier_invoices/index.html",
        invoices=invoices,
        q=q,
        status=status,
        status_labels=SUPPLIER_INVOICE_STATUS_LABELS,
        badge_classes=STATUS_BADGE_CLASSES,
        total_due=int(summary["total_due"] or 0),
        overdue_due=int(summary["overdue_due"] or 0),
        due_count=int(summary["nb"] or 0),
        currency_code=currency_code,
        today_iso=today,
        active_tab="invoices",
    )


@supplier_invoices_bp.route("/nouvelle", methods=["GET", "POST"])
@login_required
@admin_required
def create():
    db = get_db()
    cid = g.company["id"]
    currency_code = active_currency_code()
    decimals = active_currency_decimals()
    data = _invoice_defaults()
    errors: dict[str, str] = {}

    if request.method == "GET":
        requested_supplier = parse_int(request.args.get("supplier_id"), 1)
        if requested_supplier:
            existing = db.execute(
                "SELECT id FROM suppliers WHERE id = ? AND company_id = ? AND is_active = 1",
                (requested_supplier, cid),
            ).fetchone()
            if existing:
                data["supplier_id"] = str(existing["id"])

    if request.method == "POST":
        data, errors = _supplier_invoice_form_data(db, cid, request.form, decimals)
        if not errors:
            invoice_id = None
            try:
                with db:
                    cursor = db.execute(
                        """
                        INSERT INTO supplier_invoices
                            (company_id, supplier_id, supplier_invoice_number, issue_date,
                             due_date, amount, amount_paid, status, notes, created_by)
                        VALUES (?, ?, ?, ?, ?, ?, 0, 'draft', ?, ?)
                        """,
                        (
                            cid,
                            data["_supplier"]["id"],
                            data["supplier_invoice_number"],
                            data["_issue_date"],
                            data["_due_date"],
                            data["_amount"],
                            data["notes"],
                            g.user["id"],
                        ),
                    )
                    invoice_id = cursor.lastrowid
                    log_activity(
                        db,
                        "creation",
                        "facture_fournisseur",
                        invoice_id,
                        f"Facture fournisseur {data['supplier_invoice_number']} créée "
                        f"(brouillon) — {format_money(data['_amount'], currency_code)}",
                    )
            except Exception:
                duplicate = db.execute(
                    "SELECT 1 FROM supplier_invoices "
                    "WHERE company_id = ? AND supplier_id = ? "
                    "AND LOWER(supplier_invoice_number) = LOWER(?) LIMIT 1",
                    (cid, data["_supplier"]["id"], data["supplier_invoice_number"]),
                ).fetchone()
                if not duplicate:
                    raise
                errors["supplier_invoice_number"] = (
                    "Cette facture est déjà enregistrée pour ce fournisseur."
                )
            else:
                flash(
                    f"Facture fournisseur {data['supplier_invoice_number']} créée (brouillon).",
                    "success",
                )
                return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))

    return render_template(
        "supplier_invoices/form.html",
        data=data,
        errors=errors,
        suppliers=_active_suppliers(db, cid),
        currency_code=currency_code,
        active_tab="invoices",
    )


@supplier_invoices_bp.get("/<int:invoice_id>")
@login_required
@admin_required
def detail(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        """
        SELECT si.*, s.name AS supplier_name, s.phone AS supplier_phone,
               s.email AS supplier_email, s.tax_id AS supplier_tax_id,
               s.address AS supplier_address, u.name AS creator_name
        FROM supplier_invoices si
        JOIN suppliers s ON s.id = si.supplier_id AND s.company_id = si.company_id
        LEFT JOIN users u ON u.id = si.created_by
        WHERE si.id = ? AND si.company_id = ?
        """,
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    payments = db.execute(
        """
        SELECT sp.*, u.name AS creator_name
        FROM supplier_payments sp
        LEFT JOIN users u ON u.id = sp.created_by
        WHERE sp.company_id = ? AND sp.supplier_invoice_id = ?
        ORDER BY sp.payment_date ASC, sp.id ASC
        """,
        (cid, invoice_id),
    ).fetchall()
    currency_code = active_currency_code()
    remaining = max(0, int(invoice["amount"] or 0) - int(invoice["amount_paid"] or 0))
    settings = get_settings(db, cid)
    default_method = settings.get("default_payment_method") or ""
    if default_method not in PAYMENT_METHODS:
        default_method = PAYMENT_METHODS[0]
    today = today_iso()
    overdue = (
        invoice["status"] in ("open", "partial")
        and invoice["due_date"] < today
        and remaining > 0
    )
    return render_template(
        "supplier_invoices/detail.html",
        invoice=invoice,
        payments=payments,
        remaining=remaining,
        remaining_input=amount_input_value(remaining, currency_code),
        overdue=overdue,
        currency_code=currency_code,
        payment_methods=PAYMENT_METHODS,
        default_method=default_method,
        today_iso=today,
        status_labels=SUPPLIER_INVOICE_STATUS_LABELS,
        badge_classes=STATUS_BADGE_CLASSES,
        active_tab="invoices",
    )


@supplier_invoices_bp.post("/<int:invoice_id>/valider")
@login_required
@admin_required
def validate(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM supplier_invoices WHERE id = ? AND company_id = ?",
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    updated_ok = False
    with db:
        updated = db.execute(
            "UPDATE supplier_invoices SET status = 'open', updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ? AND status = 'draft'",
            (invoice_id, cid),
        )
        if updated.rowcount == 1:
            log_activity(
                db,
                "validation",
                "facture_fournisseur",
                invoice_id,
                f"Facture fournisseur {invoice['supplier_invoice_number']} validée (À payer)",
            )
            updated_ok = True
    if not updated_ok:
        flash("Cette facture n'est plus en brouillon.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))
    flash(
        f"Facture fournisseur {invoice['supplier_invoice_number']} validée : statut « À payer ».",
        "success",
    )
    return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))


@supplier_invoices_bp.post("/<int:invoice_id>/annuler")
@login_required
@admin_required
def cancel(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM supplier_invoices WHERE id = ? AND company_id = ?",
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] not in ("open", "partial"):
        flash("Cette facture ne peut pas être annulée.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))
    if invoice["amount_paid"] > 0:
        flash(
            "Cette facture a déjà reçu des paiements : supprimez-les d'abord avant de l'annuler.",
            "error",
        )
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))

    cancelled_ok = False
    with db:
        updated = db.execute(
            "UPDATE supplier_invoices SET status = 'cancelled', updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ? AND status = ? AND amount_paid = 0",
            (invoice_id, cid, invoice["status"]),
        )
        if updated.rowcount == 1:
            log_activity(
                db,
                "annulation",
                "facture_fournisseur",
                invoice_id,
                f"Facture fournisseur {invoice['supplier_invoice_number']} annulée",
            )
            cancelled_ok = True
    if not cancelled_ok:
        flash("La facture a changé entre-temps : annulation non effectuée.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))
    flash(f"Facture fournisseur {invoice['supplier_invoice_number']} annulée.", "success")
    return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))


@supplier_invoices_bp.post("/<int:invoice_id>/supprimer")
@login_required
@admin_required
def delete(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM supplier_invoices WHERE id = ? AND company_id = ?",
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] != "draft":
        flash(
            "Seuls les brouillons peuvent être supprimés. Annulez la facture pour les autres statuts.",
            "error",
        )
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))
    payment_exists = db.execute(
        "SELECT 1 FROM supplier_payments WHERE company_id = ? AND supplier_invoice_id = ? LIMIT 1",
        (cid, invoice_id),
    ).fetchone()
    if payment_exists:
        flash("Impossible de supprimer une facture qui possède des paiements.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))

    removed_ok = False
    with db:
        removed = db.execute(
            "DELETE FROM supplier_invoices WHERE id = ? AND company_id = ? AND status = 'draft'",
            (invoice_id, cid),
        )
        if removed.rowcount == 1:
            log_activity(
                db,
                "suppression",
                "facture_fournisseur",
                invoice_id,
                f"Brouillon fournisseur {invoice['supplier_invoice_number']} supprimé",
            )
            removed_ok = True
    if not removed_ok:
        flash("Cette facture n'est plus en brouillon.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id))
    flash(f"Brouillon {invoice['supplier_invoice_number']} supprimé.", "success")
    return redirect(url_for("supplier_invoices.index"))


@supplier_invoices_bp.post("/<int:invoice_id>/paiements")
@login_required
@admin_required
def add_payment(invoice_id: int):
    db = get_db()
    cid = g.company["id"]
    invoice = db.execute(
        "SELECT * FROM supplier_invoices WHERE id = ? AND company_id = ?",
        (invoice_id, cid),
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] not in ("open", "partial"):
        flash(
            "Les paiements ne sont acceptés que sur une facture à payer ou partiellement payée.",
            "error",
        )
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id) + "#paiements")

    code = active_currency_code()
    decimals = active_currency_decimals()
    remaining = int(invoice["amount"] or 0) - int(invoice["amount_paid"] or 0)
    amount = parse_amount(request.form.get("amount", ""), decimals)
    method = clean_line(request.form.get("payment_method"), 40)
    payment_date = parse_date(request.form.get("payment_date")) or today_iso()
    reference = clean_line(request.form.get("reference"), 101)

    if amount is None or amount <= 0:
        flash("Montant de paiement invalide.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id) + "#paiements")
    if amount > remaining:
        flash(
            f"Le montant dépasse le reste à payer ({format_money(remaining, code)}).",
            "error",
        )
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id) + "#paiements")
    if method not in PAYMENT_METHODS:
        flash("Choisissez un moyen de paiement valide.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id) + "#paiements")
    if len(reference) > 100:
        flash("La référence ne doit pas dépasser 100 caractères.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id) + "#paiements")

    payment_ok = False
    new_status = "partial"
    with db:
        updated = db.execute(
            "UPDATE supplier_invoices SET amount_paid = amount_paid + ?, "
            "status = CASE WHEN amount_paid + ? >= amount THEN 'paid' ELSE 'partial' END, "
            "updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ? AND status IN ('open', 'partial') "
            "AND amount_paid + ? <= amount",
            (amount, amount, invoice_id, cid, amount),
        )
        if updated.rowcount == 1:
            inserted = db.execute(
                """
                INSERT INTO supplier_payments
                    (company_id, supplier_invoice_id, supplier_id, amount,
                     payment_method, payment_date, reference, created_by)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    cid,
                    invoice_id,
                    invoice["supplier_id"],
                    amount,
                    method,
                    payment_date,
                    reference,
                    g.user["id"],
                ),
            )
            if inserted.rowcount != 1:
                raise RuntimeError("Paiement fournisseur non inséré")
            _, new_status = recalculate_supplier_invoice_payments(db, cid, invoice_id)
            log_activity(
                db,
                "paiement",
                "facture_fournisseur",
                invoice_id,
                f"Paiement fournisseur de {format_money(amount, code)} ({method}) "
                f"sur {invoice['supplier_invoice_number']}",
            )
            payment_ok = True
    if not payment_ok:
        flash("La facture a changé entre-temps : paiement non enregistré.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id) + "#paiements")
    flash(
        "Paiement fournisseur enregistré : facture "
        + ("payée." if new_status == "paid" else "partiellement payée."),
        "success",
    )
    return redirect(url_for("supplier_invoices.detail", invoice_id=invoice_id) + "#paiements")


@supplier_invoices_bp.post("/paiements/<int:payment_id>/supprimer")
@login_required
@admin_required
def delete_payment(payment_id: int):
    db = get_db()
    cid = g.company["id"]
    payment = db.execute(
        "SELECT * FROM supplier_payments WHERE id = ? AND company_id = ?",
        (payment_id, cid),
    ).fetchone()
    if not payment:
        abort(404)
    invoice = db.execute(
        "SELECT * FROM supplier_invoices WHERE id = ? AND company_id = ?",
        (payment["supplier_invoice_id"], cid),
    ).fetchone()
    if not invoice:
        abort(404)
    if invoice["status"] == "cancelled":
        flash("Impossible de modifier un paiement sur une facture annulée.", "error")
        return redirect(url_for("supplier_invoices.detail", invoice_id=invoice["id"]) + "#paiements")

    with db:
        db.execute(
            "UPDATE supplier_invoices SET updated_at = datetime('now') "
            "WHERE id = ? AND company_id = ?",
            (invoice["id"], cid),
        )
        db.execute(
            "DELETE FROM supplier_payments WHERE id = ? AND company_id = ?",
            (payment_id, cid),
        )
        recalculate_supplier_invoice_payments(db, cid, invoice["id"])
        log_activity(
            db,
            "suppression_paiement",
            "facture_fournisseur",
            invoice["id"],
            f"Paiement fournisseur #{payment_id} supprimé "
            f"({format_money(payment['amount'], active_currency_code())})",
        )
    flash("Paiement fournisseur supprimé et facture recalculée.", "success")
    return redirect(url_for("supplier_invoices.detail", invoice_id=invoice["id"]) + "#paiements")
