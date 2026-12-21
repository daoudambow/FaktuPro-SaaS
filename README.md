# FaktuPro

**FaktuPro** est une application web complète de gestion commerciale et de facturation, pensée pour les PME, indépendants et prestataires de services : clients, produits & services, stock, factures, paiements, rapports et administration.

Application **Flask + SQLite** autonome, sans dépendance à un service externe :
- aucune ressource CDN (CSS, JS, icônes et polices servis localement) ;
- base de données locale dans un simple fichier SQLite (facile à sauvegarder) ;
- interface en français, responsive (bureau, tablette, mobile) et facture imprimable au format A4 ;
- sécurité intégrée : CSRF sur tous les formulaires, rôles, mots de passe hachés, en-têtes HTTP stricts (CSP `'self'`).

---

## Sommaire

1. [Fonctionnalités](#fonctionnalités)
2. [Aperçu des rôles](#aperçu-des-rôles)
3. [Installation](#installation)
4. [Configuration (`.env`)](#configuration-env)
5. [Premier démarrage](#premier-démarrage)
6. [Lancement du serveur](#lancement-du-serveur)
7. [Commandes CLI](#commandes-cli)
8. [Structure du projet](#structure-du-projet)
9. [Sécurité](#sécurité)
10. [Sauvegarde et restauration](#sauvegarde-et-restauration)
11. [Tests](#tests)
12. [Dépannage](#dépannage)

---

## Fonctionnalités

### Facturation
- Création de factures avec **lignes dynamiques** (ajout / suppression de lignes sans rechargement de page), choix d'un produit ou saisie libre.
- Numérotation automatique par année : `FAC-2026-0001` (préfixe configurable dans les paramètres).
- Calcul en direct côté client et contrôle strict côté serveur : sous-total, remise, TVA (taux par défaut configurable), total TTC, reste à payer.
- Cycle de vie maîtrisé :
  - **Brouillon** → modifiable et supprimable ;
  - **Envoyée** → validation qui **décrémente le stock** des produits (refus si stock insuffisant) ;
  - **Partiellement payée** / **Payée** → recalculées automatiquement à chaque paiement ;
  - **Annulée** → possible uniquement sans paiement, avec **restauration du stock**.
- Vue détaillée, impression A4 avec **montant en lettres** (français), coordonnées de l'entreprise, mentions NINEA / RCCM / bancaires et pied de page personnalisable.
- Filtres par statut et recherche (numéro, client, société).

### Clients
- Fiche complète : nom, société, e-mail, téléphone, adresse, ville, NINEA, notes.
- Recherche instantanée par formulaire, fiche client avec historique des factures et chiffre d'affaires.
- Suppression protégée : impossible si le client possède des factures.

### Produits & services
- Articles physiques (stock suivi, **seuil d'alerte**, coût, marge) ou prestations de service (sans stock).
- SKU unique (normalisé en majuscules), catégories, unité, activation / désactivation.
- Filtres : tous, stock bas, ruptures, services.
- Suppression impossible si le produit est utilisé dans une facture (désactivation possible à la place ; les références historiques sont conservées).
- Alertes de stock sur le tableau de bord.

### Paiements
- Enregistrement d'un paiement sur facture envoyée ou partiellement payée : montant, mode (**Espèces, Virement, Wave, Orange Money, Chèque, Autre**), date, référence.
- Refus des montants nuls, négatifs ou supérieurs au reste à payer.
- Liste globale filtrable, suppression d'un paiement réservée à l'administrateur (le statut de la facture est recalculé).

### Tableau de bord & rapports
- Indicateurs : chiffre d'affaires facturé, encaissé, reste à recouvrer, retards, brouillons, nombre de clients, alertes de stock.
- Graphique du chiffre d'affaires sur les 6 derniers mois.
- Dernières factures et **journal d'activité** récent.
- Rapports : chiffre d'affaires mensuel, top clients, répartition des modes de paiement, produits les plus vendus.
- **Exports CSV** (factures et paiements) compatibles Excel (séparateur `;`, BOM UTF-8), avec neutralisation des formules (anti-injection CSV).

### Administration
- Gestion des utilisateurs : création, modification, activation / désactivation, rôles `admin` et `agent`.
- Garde-fous : un administrateur ne peut pas se retirer ses propres droits ni désactiver son compte ; impossible de supprimer / désactiver le dernier administrateur actif.
- Journal d'activité filtrable et paginé.
- Paramètres de l'entreprise : identité (nom, forme juridique, capital, slogan, logo), coordonnées (adresse, ville, pays, téléphone, WhatsApp, e-mail, site web), NINEA, RCCM, coordonnées bancaires, préfixe de facture, TVA par défaut, délai de paiement, mode de paiement par défaut, notes et conditions de règlement par défaut, pied de page, seuil d'alerte de stock par défaut.

---

## Aperçu des rôles

| Action | Agent | Administrateur |
| --- | :---: | :---: |
| Tableau de bord, clients, produits, factures, paiements, rapports | Oui | Oui |
| Supprimer un paiement | Non | Oui |
| Administration (utilisateurs, journal, paramètres) | Non (403) | Oui |
| Modifier son profil / son mot de passe | Oui | Oui |

Le **premier compte créé** (via `/setup` ou `create-admin`) reçoit automatiquement le rôle `admin`.

---

## Installation

Prérequis : **Python 3.11 ou supérieur** (testé avec Python 3.13).

### Windows (PowerShell)

```powershell
cd FaktuPro
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

### Linux / macOS

```bash
cd FaktuPro
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
```

---

## Configuration (`.env`)

Le fichier `.env` (ignoré par Git) est chargé automatiquement au démarrage. Copiez `.env.example` et adaptez les valeurs :

| Variable | Rôle | Défaut |
| --- | --- | --- |
| `APP_ENV` | `development` ou `production` | `development` |
| `SECRET_KEY` | Clé de signature des sessions — **obligatoire en production** | clé temporaire en développement |
| `DATABASE_PATH` | Chemin du fichier SQLite | `instance/faktupro.sqlite` |
| `PROXY_COUNT` | Nombre de proxys de confiance devant l'application (reverse proxy) | `0` (dev) / `1` (prod) |
| `HOST` | Interface d'écoute du serveur de développement (`app.py`) | `127.0.0.1` |
| `PORT` | Port d'écoute du serveur de développement | `5000` |
| `FLASK_DEBUG` | `1` pour activer le rechargement automatique (développement uniquement) | `0` |

Générer une clé solide :

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

> En production (`APP_ENV=production`), l'application **refuse de démarrer** sans `SECRET_KEY`, et les cookies de session sont marqués `Secure` (HTTPS obligatoire).

---

## Premier démarrage

Au premier lancement, la base SQLite et le schéma sont créés automatiquement. Il n'existe encore aucun utilisateur : l'application redirige vers `/setup`.

### Option A — Assistant web (recommandé)

1. Démarrez le serveur (voir ci-dessous).
2. Ouvrez `http://127.0.0.1:5000/` : vous êtes redirigé vers `/setup`.
3. Créez le compte administrateur (nom, e-mail, mot de passe de 8 caractères minimum).
4. Vous êtes connecté et arrivez sur le tableau de bord.

Une fois un administrateur créé, `/setup` est définitivement fermé.

### Option B — Ligne de commande

```bash
flask --app app create-admin
```

La commande demande le nom, l'e-mail et le mot de passe (saisie masquée avec confirmation).

### Données de démonstration (facultatif)

```bash
flask --app app seed-demo
```

Insère 4 clients, des produits (services et matériel avec stock) et quelques factures de démonstration. La commande n'insère des données que si les tables correspondantes sont vides. Elle est refusée en production sauf si `ALLOW_DEMO_SEED=1` est défini.

---

## Lancement du serveur

### Développement

```bash
python app.py
```

Ouvrez ensuite `http://127.0.0.1:5000`.

### Production

Utilisez un serveur WSGI (Gunicorn sous Linux/macOS, Waitress sous Windows) avec `wsgi.py` :

```bash
# Linux / macOS
gunicorn --workers 2 --bind 127.0.0.1:8000 wsgi:app

# Windows (installer waitress au préalable : pip install waitress)
waitress-serve --listen=127.0.0.1:8000 wsgi:app
```

Placez l'application derrière un reverse proxy HTTPS (Nginx, Caddy…) et définissez `APP_ENV=production`, `SECRET_KEY` et `PROXY_COUNT` en conséquence.

---

## Commandes CLI

| Commande | Description |
| --- | --- |
| `flask --app app init-db` | Crée les tables manquantes (idempotent, ne supprime aucune donnée). |
| `flask --app app create-admin` | Crée un compte administrateur en interactif. |
| `flask --app app seed-demo` | Insère des données de démonstration (si les tables sont vides). |

Sous Windows sans activation de l'environnement virtuel : `.\.venv\Scripts\python.exe -m flask --app app <commande>`.

---

## Structure du projet

```text
FaktuPro/
├── app.py                     # Point d'entrée développement (python app.py)
├── wsgi.py                    # Point d'entrée WSGI (gunicorn / waitress)
├── requirements.txt           # Flask, python-dotenv, gunicorn
├── .env.example               # Modèle de configuration
├── faktupro/
│   ├── __init__.py            # Fabrique create_app, sécurité, filtres, CLI
│   ├── db.py                  # Connexion SQLite (WAL, clés étrangères)
│   ├── schema.sql             # Schéma de la base (tables, index, contraintes)
│   ├── decorators.py          # login_required, admin_required
│   ├── utils.py               # Validation, formatage FCFA/dates, montant en lettres
│   ├── seed.py                # Données de démonstration
│   ├── auth.py                # /setup, /login, /logout, /profil
│   ├── main.py                # / et /dashboard
│   ├── clients.py             # CRUD clients
│   ├── products.py            # CRUD produits & services
│   ├── invoices.py            # Factures, paiements, impression
│   ├── reports.py             # Rapports et exports CSV
│   ├── admin.py               # Utilisateurs, journal, paramètres
│   ├── templates/             # Templates Jinja2 (interface + impression A4)
│   └── static/
│       ├── css/app.css        # Feuille de style unique
│       ├── js/app.js          # Interactions (menu, lignes de facture, totaux…)
│       └── favicon.svg
├── tests/
│   └── test_faktupro.py       # Suite unittest (base temporaire isolée)
└── instance/                  # Base SQLite créée à l'exécution (ignorée par Git)
```

---

## Sécurité

- **Aucun secret dans le code** : tout passe par `.env` (non versionné) ; `.env.example` ne contient que des valeurs d'exemple.
- **Mots de passe** hachés avec l'algorithme recommandé par Werkzeug (scrypt, sel aléatoire).
- **CSRF** : jeton unique par session exigé sur chaque requête `POST` (formulaires et actions), comparaison à temps constant.
- **Contrôle d'accès** : `login_required` sur toutes les pages internes, `admin_required` sur l'administration et la suppression des paiements ; vérification du rôle et de l'état actif du compte à chaque requête ; invalidation des autres sessions après changement de mot de passe (`session_epoch`).
- **Validation serveur** des entrées (longueurs, formats, e-mails, dates, montants, listes blanches de statuts et modes de paiement) et **requêtes SQL paramétrées**.
- **Échappement automatique Jinja2** de toutes les données affichées ; neutralisation des formules dans les exports CSV.
- **En-têtes HTTP** : `Content-Security-Policy` stricte (`default-src 'self'`, aucun script ni style inline, aucun CDN), `X-Frame-Options: DENY`, `X-Content-Type-Options: nosniff`, `Referrer-Policy`, `Permissions-Policy`.
- **Sessions** : cookies `HttpOnly`, `SameSite=Lax`, `Secure` en production, durée de vie 12 heures.
- **Anti-abus** : limitation de tentatives sur la connexion et la création de compte initial.
- **Taille des requêtes** limitée à 1 Mo ; pages d'erreur 400/403/404/405/413/500 personnalisées.
- **Journal d'activité** : connexions, créations, modifications, suppressions et actions sensibles.

---

## Sauvegarde et restauration

Toutes les données tiennent dans un seul fichier SQLite (`instance/faktupro.sqlite` par défaut, ou `DATABASE_PATH`).

```powershell
# Windows : sauvegarde à froid
Copy-Item instance\faktupro.sqlite "sauvegarde-faktupro-$(Get-Date -Format yyyyMMdd-HHmm).sqlite"
```

```bash
# Linux / macOS
cp instance/faktupro.sqlite "sauvegarde-faktupro-$(date +%Y%m%d-%H%M).sqlite"
```

> La base utilise le mode WAL (`faktupro.sqlite-wal`, `faktupro.sqlite-shm`). Pour une sauvegarde fiable, arrêtez le serveur avant de copier le fichier, ou utilisez `sqlite3 instance/faktupro.sqlite ".backup sauvegarde.sqlite"`.

---

## Tests

La suite de tests repose uniquement sur `unittest` (aucune dépendance supplémentaire) et utilise une base SQLite temporaire isolée — elle ne touche pas à votre base de données de travail.

```bash
python -m unittest discover -s tests -v
```

Les tests couvrent notamment : première installation et fermeture de `/setup`, connexion / déconnexion, CSRF, en-têtes de sécurité et absence de code inline, CRUD clients et produits, recherche et filtres, création / validation / paiement / annulation de factures avec mouvements de stock, validations métier, permissions `admin` / `agent`, paramètres, journal d'activité, exports CSV (y compris neutralisation des formules) et échappement XSS.

---

## Dépannage

| Problème | Piste |
| --- | --- |
| `ModuleNotFoundError: No module named 'flask'` | Utilisez le Python de l'environnement virtuel : `.\.venv\Scripts\python.exe app.py` (Windows) ou activez `.venv`. |
| L'application redirige toujours vers `/setup` | La base est vide : créez le premier administrateur. |
| `/setup` redirige vers `/login` | Un administrateur existe déjà ; connectez-vous ou utilisez `create-admin` pour un autre compte. |
| `SECRET_KEY est obligatoire` | Renseignez `SECRET_KEY` dans `.env` ou retirez `APP_ENV=production` en local. |
| Port 5000 déjà utilisé | Modifiez `PORT` dans `.env` (par exemple `PORT=5001`). |
| Le fichier SQLite est verrouillé sous Windows | Arrêtez le serveur avant de copier / supprimer le fichier de base. |
