"""Assistant de gestion déterministe (lecture seule) avec synthèse IA facultative."""
from __future__ import annotations

import json
import time
import unicodedata
from datetime import date, timedelta

from flask import Blueprint, abort, flash, g, request, session, render_template
from flask import url_for  # noqa: F401  (gardé pour cohérence des blueprints)

from .assistant_llm import summarize_with_llm
from .credit_approvals import client_exposure_base
from .currency import VALID_CREDIT_NOTES_SQL, base_amount_sql, format_money
from .db import get_db
from .decorators import login_required
from .expenses import EXPENSE_CATEGORIES
from .main import (
    _last_six_months,
    dashboard_financial_stats,
    dashboard_low_stock,
    dashboard_month_expenses,
    dashboard_monthly_sales,
)
from .utils import active_currency_code, today_iso

bp = Blueprint("assistant", __name__, url_prefix="/assistant")

ALLOWED_ROLES = ("admin", "manager")
MAX_QUESTION_LENGTH = 300
RATE_WINDOW_SECONDS = 60
RATE_MAX_REQUESTS = 20

RATE_LIMIT_MESSAGE = (
    "Vous avez posé beaucoup de questions en une minute. "
    "Patientez quelques instants avant de recommencer."
)
ADMIN_ONLY_REFUSAL = (
    "Cette question porte sur des données financières réservées aux administrateurs "
    "de l'entreprise. Je ne peux pas y répondre avec votre rôle actuel."
)
EMPTY_QUESTION_MESSAGE = "Veuillez saisir une question."
TOO_LONG_MESSAGE = "Votre question ne doit pas dépasser 300 caractères."
FALLBACK_MESSAGE = (
    "Je ne peux répondre qu'aux questions de gestion prévues par mes scénarios "
    "déterministes, à partir des données de votre entreprise. Je n'ai pas compris "
    "cette question et je préfère ne rien inventer. Voici des exemples de questions "
    "que vous pouvez me poser :"
)

EXAMPLES = [
    "Quelles sont mes créances clients ?",
    "Quelles factures sont en retard ?",
    "Quels règlements sont attendus dans les 30 prochains jours ?",
    "Quels produits sont en alerte de stock ?",
    "Quel est mon chiffre d'affaires du mois ?",
    "Quel est le total de mes dépenses ce mois-ci ?",
    "Quels clients approchent ou dépassent leur plafond de crédit ?",
]

INTENT_KEYWORDS = {
    "overdue": (
        "retard", "retards", "echu", "echus", "echue", "echues", "echeance depassee",
        "echeances depassees", "en retard", "impaye en retard",
    ),
    "expected": (
        "attendu", "attendus", "attendue", "attendues", "prevision", "previsions",
        "prevu", "prevus", "prevue", "prevues", "prochain", "prochains", "prochaine",
        "prochaines", "a venir", "30 jours", "7 jours", "encaissement attendu",
        "encaissements attendus", "reglement attendu", "reglements attendus",
    ),
    "stock": (
        "stock", "stocks", "rupture", "ruptures", "inventaire", "seuil", "seuils",
        "alerte de stock", "alertes de stock",
    ),
    "expenses": (
        "depense", "depenses", "charge", "charges", "loyer", "loyers", "salaire",
        "salaires", "budget", "budgets", "cout", "couts",
    ),
    "credit": (
        "credit", "credits", "plafond", "plafonds", "encours", "limite de credit",
        "limites de credit", "decouvert",
    ),
    "sales": (
        "vente", "ventes", "vendu", "vendus", "vendue", "vendues", "chiffre",
        "chiffre d affaire", "chiffre d affaires", "combien j ai vendu", "ca mensuel",
    ),
    "receivables": (
        "creance", "creances", "recouvrer", "recouvrement", "impaye", "impayes",
        "reste a payer", "restes a payer", "debiteur", "debiteurs", "qui me doit",
        "balance agee", "non paye", "non payes",
    ),
}

INTENT_ORDER = ("overdue", "expected", "stock", "expenses", "credit", "sales", "receivables")


def _normalize(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", str(text or "").casefold())
    without_marks = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return " ".join(without_marks.replace("'", " ").replace("’", " ").split())


def detect_intent(question: str) -> str:
    normalized = _normalize(question)
    for intent in INTENT_ORDER:
        if any(keyword in normalized for keyword in INTENT_KEYWORDS[intent]):
            return intent
    return "fallback"


def _rate_limit_exceeded() -> bool:
    now = time.time()
    raw = session.get("assistant_req_times")
    recent: list[float] = []
    if isinstance(raw, list):
        for value in raw:
            try:
                stamp = float(value)
            except (TypeError, ValueError):
                continue
            if now - stamp < RATE_WINDOW_SECONDS:
                recent.append(stamp)
    if len(recent) >= RATE_MAX_REQUESTS:
        session["assistant_req_times"] = recent
        return True
    recent.append(now)
    session["assistant_req_times"] = recent
    return False


def _invalid_result(message: str) -> dict:
    return {
        "intent": "invalid",
        "title": "Question non valide",
        "summary": message,
        "message": message,
        "facts": {"intent": "invalid"},
    }


def _parse_iso(value) -> date | None:
    try:
        return date.fromisoformat(str(value or "")[:10])
    except ValueError:
        return None


def _format_summary_lines(lines: list[str]) -> str:
    return " ".join(line.strip() for line in lines if line and line.strip())


def _receivables_result(db, cid: int, base: str, today: str) -> dict:
    stats = dashboard_financial_stats(db, cid, base, today)
    total = stats["outstanding"]
    remaining_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    rows = db.execute(
        f"""
        SELECT c.id, c.name, c.company, COUNT(i.id) AS nb,
               COALESCE(SUM({remaining_expr}), 0) AS total
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial')
          AND i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL} > 0
        GROUP BY c.id, c.name, c.company
        ORDER BY total DESC, c.name COLLATE NOCASE, c.id
        LIMIT 5
        """,
        (cid,),
    ).fetchall()
    debtors = [
        {
            "id": row["id"],
            "name": row["name"],
            "company": row["company"] or "",
            "invoices": int(row["nb"] or 0),
            "total": int(row["total"] or 0),
        }
        for row in rows
    ]
    summary = f"Total des créances clients (reste à recouvrer) : {format_money(total, base)}."
    if debtors:
        top = "; ".join(
            f"{d['name']} : {format_money(d['total'], base)} ({d['invoices']} facture(s))"
            for d in debtors
        )
        summary += f" Top 5 des débiteurs : {top}."
    else:
        summary += " Aucun client débiteur."
    return {
        "intent": "receivables",
        "title": "Créances clients",
        "summary": summary,
        "total": total,
        "debtors": debtors,
        "facts": {"intent": "receivables", "currency": base, "total": total, "debtors": debtors},
    }


def _overdue_result(db, cid: int, base: str, today: str) -> dict:
    stats = dashboard_financial_stats(db, cid, base, today)
    count = stats["overdue_nb"]
    amount = stats["overdue_amount"]
    remaining_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    rows = db.execute(
        f"""
        SELECT i.id, i.number, i.due_date, i.total, i.amount_paid,
               c.id AS client_id, c.name AS client_name,
               {remaining_expr} AS remaining_base
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial')
          AND i.due_date < ?
          AND i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL} > 0
        ORDER BY i.due_date ASC, i.id ASC
        LIMIT 10
        """,
        (cid, today),
    ).fetchall()
    today_date = _parse_iso(today) or date.today()
    invoices = []
    for row in rows:
        due = _parse_iso(row["due_date"])
        days = max(1, (today_date - due).days) if due else 0
        invoices.append(
            {
                "id": row["id"],
                "number": row["number"],
                "client_id": row["client_id"],
                "client_name": row["client_name"],
                "due_date": str(row["due_date"] or "")[:10],
                "days_overdue": days,
                "remaining": int(row["remaining_base"] or 0),
            }
        )
    summary = (
        f"Factures clients en retard : {count} facture(s) pour "
        f"{format_money(amount, base)}."
    )
    if invoices:
        detail = "; ".join(
            f"{inv['number']} ({inv['client_name']}) : {inv['days_overdue']} jour(s) de retard, "
            f"{format_money(inv['remaining'], base)}"
            for inv in invoices
        )
        summary += f" Détail des {len(invoices)} premières : {detail}."
    return {
        "intent": "overdue",
        "title": "Factures clients en retard",
        "summary": summary,
        "count": count,
        "amount": amount,
        "invoices": invoices,
        "facts": {
            "intent": "overdue",
            "currency": base,
            "count": count,
            "amount": amount,
            "invoices": invoices,
        },
    }


def _expected_result(db, cid: int, base: str, today: str) -> dict:
    remaining_expr = base_amount_sql(
        f"i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL}",
        "i.exchange_rate",
        "i.currency_code",
        base,
    )
    rows = db.execute(
        f"""
        SELECT i.id, i.number, i.due_date, {remaining_expr} AS remaining_base,
               c.id AS client_id, c.name AS client_name
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial')
          AND i.total - i.amount_paid - {VALID_CREDIT_NOTES_SQL} > 0
        ORDER BY i.due_date ASC, i.id ASC
        """,
        (cid,),
    ).fetchall()
    today_date = _parse_iso(today) or date.today()
    window_defs = (
        ("overdue", "Échu (avant aujourd'hui)"),
        ("today", "Échéance aujourd'hui"),
        ("next7", "J+1 à J+7"),
        ("next30", "J+8 à J+30"),
    )
    totals = {key: 0 for key, _label in window_defs}
    counts = {key: 0 for key, _label in window_defs}
    upcoming = []
    for row in rows:
        amount = int(row["remaining_base"] or 0)
        if amount <= 0:
            continue
        due = _parse_iso(row["due_date"])
        due_iso = str(row["due_date"] or "")[:10]
        if due is None:
            continue
        if due < today_date:
            key = "overdue"
        elif due == today_date:
            key = "today"
        else:
            delta = (due - today_date).days
            if 1 <= delta <= 7:
                key = "next7"
            elif 8 <= delta <= 30:
                key = "next30"
            else:
                key = None
        if key:
            totals[key] += amount
            counts[key] += 1
        if due >= today_date and len(upcoming) < 5:
            upcoming.append(
                {
                    "id": row["id"],
                    "number": row["number"],
                    "client_id": row["client_id"],
                    "client_name": row["client_name"],
                    "due_date": due_iso,
                    "remaining": amount,
                }
            )
    windows = [
        {"key": key, "label": label, "amount": totals[key], "count": counts[key]}
        for key, label in window_defs
    ]
    summary = "Règlements attendus : " + "; ".join(
        f"{label} : {format_money(item['amount'], base)} ({item['count']} facture(s))"
        for item, (_key, label) in zip(windows, window_defs)
    ) + "."
    if upcoming:
        summary += " Prochains règlements : " + "; ".join(
            f"{item['number']} ({item['client_name']}) échéance {item['due_date']} : "
            f"{format_money(item['remaining'], base)}"
            for item in upcoming
        ) + "."
    return {
        "intent": "expected",
        "title": "Règlements attendus",
        "summary": summary,
        "windows": windows,
        "upcoming": upcoming,
        "facts": {
            "intent": "expected",
            "currency": base,
            "today": today,
            "windows": windows,
            "upcoming": upcoming,
        },
    }


def _stock_result(db, cid: int, base: str, today: str) -> dict:
    rows = dashboard_low_stock(db, cid, None)
    products = [
        {
            "id": row["id"],
            "sku": row["sku"] or "",
            "name": row["name"],
            "stock": int(row["stock"] or 0),
            "stock_alert": int(row["stock_alert"] or 0),
            "unit": row["unit"] or "",
        }
        for row in rows
    ]
    if products:
        summary = (
            f"{len(products)} produit(s) actif(s) hors services en alerte de stock : "
            + "; ".join(
                f"{p['name']} ({p['stock']} {p['unit']} / seuil {p['stock_alert']})"
                for p in products
            )
            + "."
        )
    else:
        summary = "Aucun produit actif hors services en alerte de stock."
    return {
        "intent": "stock",
        "title": "Alertes de stock",
        "summary": summary,
        "products": products,
        "facts": {"intent": "stock", "products": products},
    }


def _sales_result(db, cid: int, base: str, today: str) -> dict:
    stats = dashboard_financial_stats(db, cid, base, today)
    today_date = _parse_iso(today) or date.today()
    ym = today_date.strftime("%Y-%m")
    total_expr = base_amount_sql("i.total", "i.exchange_rate", "i.currency_code", base)
    pay_expr = base_amount_sql("p.amount", "i.exchange_rate", "i.currency_code", base)
    ca_month = int(db.execute(
        f"SELECT COALESCE(SUM({total_expr}), 0) FROM invoices i "
        "WHERE i.company_id = ? AND i.status IN ('sent', 'partial', 'paid') "
        "AND substr(i.issue_date, 1, 7) = ?",
        (cid, ym),
    ).fetchone()[0] or 0)
    collected_month = int(db.execute(
        f"SELECT COALESCE(SUM({pay_expr}), 0) FROM payments p "
        "JOIN invoices i ON i.id = p.invoice_id AND i.company_id = p.company_id "
        "WHERE p.company_id = ? AND i.status != 'cancelled' "
        "AND substr(p.paid_at, 1, 7) = ?",
        (cid, ym),
    ).fetchone()[0] or 0)
    rate_month = min(int(round(collected_month * 100 / ca_month)), 100) if ca_month else 0
    last_three = dashboard_monthly_sales(db, cid, base, _last_six_months()[-3:])
    months = [{"label": m["label"], "key": m["key"], "total": int(m["total"])} for m in last_three]
    top_rows = db.execute(
        f"""
        SELECT c.id, c.name, c.company, COUNT(i.id) AS nb,
               COALESCE(SUM({total_expr}), 0) AS total
        FROM invoices i
        JOIN clients c ON c.id = i.client_id AND c.company_id = i.company_id
        WHERE i.company_id = ? AND i.status IN ('sent', 'partial', 'paid')
        GROUP BY c.id, c.name, c.company
        ORDER BY total DESC, c.name COLLATE NOCASE, c.id
        LIMIT 5
        """,
        (cid,),
    ).fetchall()
    top_clients = [
        {
            "id": row["id"],
            "name": row["name"],
            "company": row["company"] or "",
            "invoices": int(row["nb"] or 0),
            "total": int(row["total"] or 0),
        }
        for row in top_rows
    ]
    summary = (
        f"Ventes du mois ({ym}) : chiffre d'affaires facturé {format_money(ca_month, base)}, "
        f"encaissé du mois {format_money(collected_month, base)}, "
        f"taux d'encaissement du mois {rate_month}%. "
        f"Cumuls tableau de bord : CA facturé {format_money(stats['ca_invoiced'], base)}, "
        f"encaissé {format_money(stats['collected'], base)}, "
        f"taux d'encaissement {stats['collection_rate']}%. "
        "Trois derniers mois : "
        + "; ".join(f"{m['label']} {m['key']} : {format_money(m['total'], base)}" for m in months)
        + "."
    )
    if top_clients:
        summary += " Top clients : " + "; ".join(
            f"{c['name']} : {format_money(c['total'], base)}" for c in top_clients
        ) + "."
    return {
        "intent": "sales",
        "title": "Ventes et chiffre d'affaires",
        "summary": summary,
        "month_key": ym,
        "ca_month": ca_month,
        "collected_month": collected_month,
        "rate_month": rate_month,
        "dashboard_ca": stats["ca_invoiced"],
        "dashboard_collected": stats["collected"],
        "dashboard_rate": stats["collection_rate"],
        "months": months,
        "top_clients": top_clients,
        "facts": {
            "intent": "sales",
            "currency": base,
            "month_key": ym,
            "ca_month": ca_month,
            "collected_month": collected_month,
            "rate_month": rate_month,
            "dashboard_ca_invoiced": stats["ca_invoiced"],
            "dashboard_collected": stats["collected"],
            "dashboard_collection_rate": stats["collection_rate"],
            "last_three_months": months,
            "top_clients": top_clients,
        },
    }


def _expenses_result(db, cid: int, base: str, today: str) -> dict:
    total = dashboard_month_expenses(db, cid, today)
    today_date = _parse_iso(today) or date.today()
    month_start = today_date.replace(day=1).isoformat()
    rows = db.execute(
        "SELECT category, COALESCE(SUM(amount), 0) AS total FROM expenses "
        "WHERE company_id = ? AND expense_date >= ? AND expense_date <= ? "
        "GROUP BY category ORDER BY total DESC, category",
        (cid, month_start, today),
    ).fetchall()
    categories = [
        {
            "category": row["category"],
            "label": EXPENSE_CATEGORIES.get(row["category"], row["category"]),
            "total": int(row["total"] or 0),
        }
        for row in rows
    ]
    summary = (
        f"Dépenses du mois en cours ({month_start} au {today}) : "
        f"{format_money(total, base)}."
    )
    if categories:
        summary += " Par catégorie : " + "; ".join(
            f"{item['label']} : {format_money(item['total'], base)}" for item in categories
        ) + "."
    return {
        "intent": "expenses",
        "title": "Dépenses du mois en cours",
        "summary": summary,
        "total": total,
        "categories": categories,
        "facts": {
            "intent": "expenses",
            "currency": base,
            "month_start": month_start,
            "month_end": today,
            "total": total,
            "categories": categories,
        },
    }


def _credit_result(db, cid: int, base: str, today: str) -> dict:
    rows = db.execute(
        "SELECT id, name, company, credit_limit FROM clients "
        "WHERE company_id = ? AND credit_limit > 0 "
        "ORDER BY name COLLATE NOCASE, id",
        (cid,),
    ).fetchall()
    overruns = []
    near = []
    for row in rows:
        limit = int(row["credit_limit"] or 0)
        if limit <= 0:
            continue
        exposure = int(client_exposure_base(db, cid, row["id"]))
        item = {
            "id": row["id"],
            "name": row["name"],
            "company": row["company"] or "",
            "credit_limit": limit,
            "exposure": exposure,
            "available": max(0, limit - exposure),
            "usage_percent": int(round(exposure * 100 / limit)) if limit else 0,
        }
        if exposure > limit:
            overruns.append(item)
        elif exposure * 10 >= limit * 8:
            near.append(item)
    overruns.sort(key=lambda item: (-item["exposure"], (item["name"] or "").lower(), item["id"]))
    near.sort(key=lambda item: (-item["exposure"], (item["name"] or "").lower(), item["id"]))
    summary = (
        f"Plafonds de crédit clients : {len(overruns)} client(s) en dépassement et "
        f"{len(near)} client(s) à partir de 80 % du plafond."
    )
    if overruns:
        summary += " Dépassements : " + "; ".join(
            f"{item['name']} : encours {format_money(item['exposure'], base)} pour un plafond "
            f"de {format_money(item['credit_limit'], base)}, crédit disponible "
            f"{format_money(item['available'], base)}"
            for item in overruns
        ) + "."
    if near:
        summary += " Seuil de 80 % : " + "; ".join(
            f"{item['name']} : encours {format_money(item['exposure'], base)} pour un plafond "
            f"de {format_money(item['credit_limit'], base)}, crédit disponible "
            f"{format_money(item['available'], base)}"
            for item in near
        ) + "."
    return {
        "intent": "credit",
        "title": "Plafonds de crédit clients",
        "summary": summary,
        "overruns": overruns,
        "near": near,
        "facts": {
            "intent": "credit",
            "currency": base,
            "overruns": overruns,
            "near_threshold": near,
        },
    }


def _fallback_result() -> dict:
    return {
        "intent": "fallback",
        "title": "Réponse de l'assistant",
        "summary": FALLBACK_MESSAGE,
        "message": FALLBACK_MESSAGE,
        "facts": {"intent": "fallback", "examples": EXAMPLES},
    }


def _restricted_result(intent: str) -> dict:
    return {
        "intent": intent,
        "title": "Information réservée aux administrateurs",
        "summary": ADMIN_ONLY_REFUSAL,
        "message": ADMIN_ONLY_REFUSAL,
        "restricted": True,
        "facts": {"intent": intent, "restricted": True},
    }


def _answer_question(db, cid: int, base: str, today: str, question: str, role: str) -> dict:
    intent = detect_intent(question)
    if intent in ("expenses", "credit") and role != "admin":
        return _restricted_result(intent)
    if intent == "receivables":
        return _receivables_result(db, cid, base, today)
    if intent == "overdue":
        return _overdue_result(db, cid, base, today)
    if intent == "expected":
        return _expected_result(db, cid, base, today)
    if intent == "stock":
        return _stock_result(db, cid, base, today)
    if intent == "sales":
        return _sales_result(db, cid, base, today)
    if intent == "expenses":
        return _expenses_result(db, cid, base, today)
    if intent == "credit":
        return _credit_result(db, cid, base, today)
    return _fallback_result()


@bp.route("", methods=["GET", "POST"])
@login_required
def index():
    role = g.user.get("role")
    if role not in ALLOWED_ROLES:
        abort(403)
    db = get_db()
    cid = g.company["id"]
    base = active_currency_code()
    today = today_iso()

    submitted = request.method == "POST" or "q" in request.args
    question = ""
    result = None
    ai_summary = None
    facts_json = ""
    if submitted:
        if request.method == "POST":
            raw = request.form.get("question", request.form.get("q", ""))
        else:
            raw = request.args.get("q", "")
        question = str(raw or "").strip()
        if _rate_limit_exceeded():
            flash(RATE_LIMIT_MESSAGE, "warning")
            question = ""
        elif not question:
            result = _invalid_result(EMPTY_QUESTION_MESSAGE)
            facts_json = json.dumps(result["facts"], ensure_ascii=False, sort_keys=True)
        elif len(question) > MAX_QUESTION_LENGTH:
            question = question[:MAX_QUESTION_LENGTH]
            result = _invalid_result(TOO_LONG_MESSAGE)
            facts_json = json.dumps(result["facts"], ensure_ascii=False, sort_keys=True)
        else:
            result = _answer_question(db, cid, base, today, question, role)
            facts_json = json.dumps(result.get("facts", {}), ensure_ascii=False, sort_keys=True)
            if result["intent"] not in ("fallback", "invalid") and not result.get("restricted"):
                try:
                    ai_summary = summarize_with_llm(
                        question, result["summary"], facts_json, timeout=8
                    )
                except Exception:
                    ai_summary = None
                if ai_summary is not None:
                    ai_summary = str(ai_summary).strip() or None

    return render_template(
        "assistant/index.html",
        question=question,
        result=result,
        ai_summary=ai_summary,
        facts_json=facts_json,
        examples=EXAMPLES,
        base_currency=base,
        role=role,
    )
