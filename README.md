# FaktuPro SaaS

**FaktuPro** est une plateforme de gestion commerciale et de facturation en mode **SaaS multi-entreprises**, conçue pour les PME, indépendants et prestataires de services en Afrique : clients, produits & services, stock, factures multidevises, paiements, rapports, abonnements et administration.

- **Multi-entreprises** : un utilisateur peut appartenir à plusieurs entreprises, avec un sélecteur d'entreprise et une isolation stricte des données (`company_id` sur toutes les tables métier).
- **Multidevises** : 39 devises africaines et internationales, devise de base par entreprise, taux de change configurable, factures et paiements dans la devise choisie, consolidation dans la devise de base.
- **Abonnements** : essai gratuit de 14 jours, formules Starter / Professional / Business, quotas et activation manuelle ou via Flutterwave / Paystack / CinetPay.
- **Authentification complète** : inscription, vérification d'e-mail, mot de passe oublié, invitations d'équipe, limitation des tentatives de connexion.
- **Console superadmin** `/plateforme` : entreprises, abonnements, transactions, formules.
- **Sécurité** : CSRF, rôles, mots de passe hachés, CSP stricte, requêtes SQL paramétrées, échappement Jinja2.

Application **Flask + SQLite**, sans CDN : CSS, JS, icônes et polices sont servis localement.

---

## Sommaire

1. [Formules et quotas](#formules-et-quotas)
2. [Fonctionnalités](#fonctionnalités)
3. [Rôles et accès](#rôles-et-accès)
4. [Installation](#installation)
5. [Configuration (`.env`)](#configuration-env)
6. [Premier démarrage](#premier-démarrage)
7. [Lancement du serveur](#lancement-du-serveur)
8. [E-mails et paiements](#e-mails-et-paiements)
9. [Migration d'une ancienne base](#migration-dune-ancienne-base)
10. [Commandes CLI](#commandes-cli)
11. [Structure du projet](#structure-du-projet)
12. [Tests](#tests)
13. [Sécurité](#sécurité)
14. [Sauvegarde et déploiement](#sauvegarde-et-déploiement)
15. [Dépannage](#dépannage)

---

## Formules et quotas

Prix exprimés en XOF (unités mineures). Essai gratuit de 14 jours en Professional à l'inscription.

| Limite | Starter | Professional | Business |
| --- | ---: | ---: | ---: |
| Prix mensuel | 9 900 FCFA | 24 900 FCFA | 59 900 FCFA |
| Prix annuel | 99 000 FCFA | 249 000 FCFA | 599 000 FCFA |
| Utilisateurs | 3 | 10 | Illimité |
| Clients | 100 | 1 000 | Illimité |
| Produits | 100 | 1 000 | Illimité |
| Factures / mois | 100 | Illimité | Illimité |
| Multidevises | Non | Oui | Oui |
| Rapports avancés | Non | Oui | Oui |
| Exports CSV | Non | Oui | Oui |
| Support | E-mail | Prioritaire | Dédié |

Les quotas sont vérifiés côté serveur à chaque création (utilisateurs, clients, produits, factures). Le dépassement affiche un message explicite et renvoie vers `/abonnement`.

---

## Fonctionnalités

### Facturation
- Lignes dynamiques (ajout / suppression sans rechargement), produit du catalogue ou saisie libre.
- Numérotation automatique par année : `FAC-2026-0001` (préfixe configurable).
- Calcul serveur strict : sous-total, remise, TVA, total TTC, reste à payer.
- Cycle de vie : **brouillon** → **envoyée** (décrémente le stock) → **partiellement payée** / **payée** → **annulée** (restaure le stock, si aucun paiement).
- Devise de la facture, taux de change vers la devise de base, montants en unités mineures et décimales adaptées (XOF 0, EUR/USD 2, TND 3…).
- Impression A4 avec montant en lettres dans la devise de la facture, mentions NINEA / RCCM / bancaires et pied de page personnalisable.

### Clients et produits
- Fiche client complète, recherche, historique des factures et chiffre d'affaires.
- Articles physiques (stock, seuil d'alerte, coût, marge) ou prestations de service.
- SKU unique, catégories, unité, activation / désactivation, alertes de stock.
- Suppression protégée si le client ou le produit est utilisé dans une facture.

### Paiements et rapports
- Paiement partiel ou total, modes **Espèces, Virement, Wave, Orange Money, Chèque, Autre**, date et référence.
- Refus des montants nuls, négatifs ou supérieurs au reste à payer.
- Tableau de bord : CA facturé, encaissé, reste à recouvrer, retards, brouillons, alertes de stock, graphique 6 mois.
- Rapports : CA mensuel, top clients, modes de paiement, produits les plus vendus.
- Exports CSV (factures, paiements) compatibles Excel, avec neutralisation des formules.

### SaaS et administration
- Inscription publique, création automatique de l'entreprise et de l'essai, vérification d'e-mail.
- Invitations d'équipe par e-mail, acceptation et création du membership.
- Sélecteur d'entreprise, création de nouvelles entreprises (limite de 5 par compte).
- Paramètres par entreprise : identité, coordonnées, NINEA/RCCM, banque, préfixe, TVA, délais, pied de page, logo, devise de base.
- Gestion des devises activées et de leur taux de change.
- Journal d'activité filtrable et paginé.
- Console superadmin : liste des entreprises, suspension/reprise, changement de formule, essai, validation des transactions.

---

## Rôles et accès

| Action | Agent | Admin d'entreprise | Superadmin |
| --- | :---: | :---: | :---: |
| Factures, clients, produits, paiements, rapports | Oui | Oui | Oui |
| Supprimer un paiement | Non | Oui | Oui |
| Utilisateurs, journal, paramètres, devises | Non (403) | Oui | Oui |
| Abonnement (consultation) | Oui | Oui | Oui |
| Choisir / annuler une formule | Non | Oui | Oui |
| Console `/plateforme` | Non (403) | Non (403) | Oui |

Le premier compte créé via `/setup` ou `create-admin` est **superadmin** et administrateur de sa première entreprise.

---

## Installation

Prérequis : **Python 3.11 ou supérieur** (testé avec Python 3.13).

### Windows (PowerShell)

```powershell
cd FaktuPro-SaaS
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install --upgrade pip
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
Copy-Item .env.example .env
```

### Linux / macOS

```bash
cd FaktuPro-SaaS
python3 -m venv .venv
source .venv/bin/activate
python -m pip install --upgrade pip
python -m pip install -r requirements.txt
cp .env.example .env
```

---

## Configuration (`.env`)

Le fichier `.env` (ignoré par Git) est chargé automatiquement au démarrage.

| Variable | Rôle | Défaut |
| --- | --- | --- |
| `APP_ENV` | `development` ou `production` | `development` |
| `SECRET_KEY` | Clé de signature des sessions — **obligatoire en production** | clé temporaire en développement |
| `APP_URL` | URL publique (liens e-mail, retours de paiement) | URL de la requête |
| `DATABASE_PATH` | Chemin du fichier SQLite | `instance/faktupro.sqlite` |
| `PROXY_COUNT` | Nombre de proxys de confiance devant l'application | `0` (dev) / `1` (prod) |
| `HOST`, `PORT`, `FLASK_DEBUG` | Serveur de développement | `127.0.0.1`, `5000`, `0` |
| `MAIL_FROM` | Expéditeur des e-mails | `no-reply@faktupro.africa` |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | Serveur SMTP | vide |
| `SMTP_SSL`, `SMTP_STARTTLS` | Sécurité de la connexion SMTP | `0`, `1` |
| `PAYMENT_PROVIDER` | `manual`, `flutterwave`, `paystack` ou `cinetpay` | `manual` |
| `FLUTTERWAVE_SECRET_KEY`, `FLUTTERWAVE_WEBHOOK_HASH` | Clés Flutterwave | vide |
| `PAYSTACK_SECRET_KEY`, `PAYSTACK_CURRENCY` | Clés Paystack | vide, `XOF` |
| `CINETPAY_API_KEY`, `CINETPAY_SITE_ID`, `CINETPAY_SECRET_KEY` | Clés CinetPay | vide |
| `ALLOW_DEMO_SEED` | Autoriser `seed-demo` en production | `0` |

Générer une clé solide :

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

> En production (`APP_ENV=production`), l'application **refuse de démarrer** sans `SECRET_KEY`, et les cookies de session sont marqués `Secure` (HTTPS obligatoire).

---

## Premier démarrage

Au premier lancement, la base et le schéma sont créés automatiquement. Aucun utilisateur n'existe : l'application redirige vers `/setup`.

### Option A — Assistant web (recommandé)

1. Démarrez le serveur.
2. Ouvrez `http://127.0.0.1:5000/` : vous êtes redirigé vers `/setup`.
3. Créez le compte superadmin et sa première entreprise.
4. Vous arrivez sur le tableau de bord ; la console `/plateforme` est accessible.

Une fois un utilisateur créé, `/setup` est définitivement fermé. Les entreprises suivantes s'inscrivent via `/inscription`.

### Option B — Ligne de commande

```bash
flask --app app create-admin
```

### Données de démonstration (facultatif)

```bash
flask --app app seed-demo
```

La commande n'insère des données que si les tables sont vides. Elle est refusée en production sauf si `ALLOW_DEMO_SEED=1`.

---

## Lancement du serveur

### Développement

```bash
python app.py
```

### Production

Utilisez un serveur WSGI (Gunicorn sous Linux/macOS, Waitress sous Windows) avec `wsgi.py` :

```bash
# Linux / macOS
gunicorn --workers 2 --bind 127.0.0.1:8000 wsgi:app

# Windows
pip install waitress
waitress-serve --listen=127.0.0.1:8000 wsgi:app
```

Placez l'application derrière un reverse proxy HTTPS (Nginx, Caddy, Cloudflare…) et définissez `APP_ENV=production`, `SECRET_KEY`, `APP_URL` et `PROXY_COUNT`.

---

## E-mails et paiements

### E-mails

Sans SMTP configuré, les messages sont **journalisés dans la table `email_outbox`** (consultable en base) et l'application continue de fonctionner. Cela permet de tester l'inscription, la vérification et la réinitialisation en développement. Renseignez `SMTP_*` pour un envoi réel.

### Abonnements

- `PAYMENT_PROVIDER=manual` (défaut) : la demande crée une transaction `pending`, validée par le superadmin depuis `/plateforme`.
- `flutterwave`, `paystack`, `cinetpay` : l'application crée une URL de paiement et expose un webhook signé sur `/abonnement/webhook/<provider>`. **Un compte marchand et les clés correspondantes sont nécessaires.** La validation manuelle reste disponible depuis la console en cas de besoin.

Aucune clé n'est codée en dur : tout passe par `.env`.

---

## Migration d'une ancienne base

Placez l'ancienne base FaktuPro (mono-entreprise) à l'emplacement `DATABASE_PATH`. Au démarrage, `init_db` détecte l'ancien schéma (table `clients` sans `company_id`) et :

- crée une entreprise « entreprise principale » reprenant les paramètres existants ;
- rattache tous les utilisateurs, clients, produits, factures, paiements et journaux à cette entreprise ;
- convertit les montants existants en XOF (devise de base) ;
- crée un abonnement Professional et un essai de 14 jours ;
- conserve les identifiants et mots de passe.

Sauvegardez toujours la base avant une migration.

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
FaktuPro-SaaS/
├── app.py                     # Point d'entrée développement
├── wsgi.py                    # Point d'entrée WSGI
├── requirements.txt
├── .env.example
├── faktupro/
│   ├── __init__.py            # Fabrique create_app, sécurité, contexte, filtres, CLI
│   ├── db.py                  # SQLite, schéma SaaS, migration ancienne base
│   ├── schema.sql             # Tables, index, contraintes multi-entreprises
│   ├── auth.py                # Setup, inscription, vérification, login, reset, profil
│   ├── companies.py           # Entreprises, sélection, invitations
│   ├── tenancy.py             # Memberships et entreprises actives
│   ├── billing.py             # Formules, quotas, abonnements, transactions
│   ├── platform.py            # Console superadmin /plateforme
│   ├── currency.py            # 39 devises, taux, conversion, montant en lettres
│   ├── emails.py              # SMTP + journal email_outbox
│   ├── tokens.py              # Jetons vérification / reset / invitations
│   ├── main.py                # Landing, dashboard
│   ├── clients.py             # CRUD clients
│   ├── products.py            # CRUD produits
│   ├── invoices.py            # Factures, paiements, impression
│   ├── reports.py             # Rapports et exports CSV
│   ├── admin.py               # Utilisateurs, journal, paramètres, devises
│   ├── seed.py                # Données de démonstration
│   ├── templates/             # Jinja2 (app, public, impression A4)
│   └── static/                # CSS, JS, favicon
├── tests/
│   ├── test_faktupro.py       # Suite historique (32 tests)
│   └── test_saas.py           # Isolation, devises, abonnements, auth (11 tests)
└── instance/                  # Base SQLite créée à l'exécution (ignorée par Git)
```

---

## Tests

La suite utilise `unittest` et une base SQLite temporaire isolée.

```bash
python -m unittest discover -s tests -v
```

**43 tests** couvrent notamment : installation, connexion / déconnexion, CSRF, en-têtes de sécurité, CRUD clients / produits, cycle complet des factures et du stock, permissions, paramètres, exports CSV, échappement XSS, **isolation multi-entreprises**, **factures multidevises et conversion**, **quotas et blocage Starter**, **inscription + vérification e-mail**, **invitations**, **réinitialisation de mot de passe** et **console plateforme**.

---

## Sécurité

- **Aucun secret dans le code** : tout passe par `.env` (non versionné).
- **Mots de passe** hachés (scrypt, sel aléatoire), invalidation des sessions après changement (`session_epoch`).
- **CSRF** sur chaque `POST`, comparaison à temps constant.
- **Isolation** : toutes les requêtes métier filtrent par `company_id` ; vérification du membership à chaque requête ; accès refusé (404/403) aux données d'une autre entreprise.
- **Validation serveur** des entrées (longueurs, formats, e-mails, dates, montants, listes blanches) et requêtes SQL paramétrées.
- **Échappement Jinja2** et neutralisation des formules CSV.
- **En-têtes HTTP** : CSP stricte (`default-src 'self'`, aucun inline), `X-Frame-Options: DENY`, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, HSTS en production.
- **Anti-abus** : limitation des tentatives de connexion et d'inscription, taille des requêtes limitée à 1 Mo.
- **Journal d'activité** par entreprise.

---

## Sauvegarde et déploiement

Toutes les données tiennent dans un fichier SQLite (`instance/faktupro.sqlite` ou `DATABASE_PATH`).

```powershell
# Windows : sauvegarde à froid
Copy-Item instance\faktupro.sqlite "sauvegarde-faktupro-$(Get-Date -Format yyyyMMdd-HHmm).sqlite"
```

```bash
# Linux / macOS
cp instance/faktupro.sqlite "sauvegarde-faktupro-$(date +%Y%m%d-%H%M).sqlite"
```

> La base utilise le mode WAL (`-wal`, `-shm`). Pour une sauvegarde fiable, arrêtez le serveur ou utilisez `sqlite3 instance/faktupro.sqlite ".backup sauvegarde.sqlite"`.

### Déploiement recommandé

- **Hébergement** : Render, Railway ou Fly.io avec un **disque persistant** monté pour `instance/` (sans disque persistant, la base SQLite est perdue à chaque redéploiement).
- **HTTPS obligatoire** en production, `APP_ENV=production`, `SECRET_KEY` fort, `APP_URL` public.
- **Sauvegardes** régulières du fichier SQLite (ou migration vers PostgreSQL pour des volumes plus élevés).
- **Stockage des logos** : le dossier `instance/branding` doit être persistant. Le stockage S3 est une évolution recommandée pour un déploiement multi-instances.
- **PostgreSQL** n'est pas encore branché dans cette version : le schéma et les requêtes sont spécifiques à SQLite. La migration est l'étape suivante pour la montée en charge.

---

## Dépannage

| Problème | Piste |
| --- | --- |
| `ModuleNotFoundError: No module named 'flask'` | Utilisez le Python de l'environnement virtuel ou activez `.venv`. |
| L'application redirige toujours vers `/setup` | La base est vide : créez le premier compte. |
| `/setup` redirige vers `/login` | Un utilisateur existe déjà ; connectez-vous ou utilisez `create-admin`. |
| `SECRET_KEY est obligatoire` | Renseignez `SECRET_KEY` dans `.env`. |
| E-mails non reçus | Renseignez `SMTP_*` ; sinon les messages restent dans `email_outbox`. |
| Paiement d'abonnement bloqué | En mode `manual`, validez la transaction depuis `/plateforme`. |
| Accès refusé à une entreprise | L'utilisateur n'a pas de membership actif pour cette entreprise. |
| Base SQLite verrouillée sous Windows | Arrêtez le serveur avant de copier / supprimer le fichier. |
