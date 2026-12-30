# FaktuPro SaaS

**FaktuPro** est une plateforme de gestion commerciale et de facturation en mode **SaaS multi-entreprises**, conçue pour les PME, indépendants et prestataires de services en Afrique : clients, produits & services, stock, factures multidevises, paiements, rapports, abonnements et administration.

- **Multi-entreprises** : un utilisateur peut appartenir à plusieurs entreprises, avec un sélecteur d'entreprise et une isolation stricte des données (`company_id` sur toutes les tables métier).
- **Multidevises** : 39 devises africaines et internationales, devise de base par entreprise, taux de change configurable, factures et paiements dans la devise choisie, consolidation dans la devise de base.
- **Abonnements** : essai gratuit de 14 jours, formules Essentiel, Pro / Commerce et Entreprise, quotas et activation manuelle ou via Flutterwave / Paystack / CinetPay.
- **Authentification complète** : inscription, vérification d'e-mail obligatoire pour les actions sensibles, mot de passe oublié, invitations d'équipe, limitation des tentatives, politique de mot de passe 12+ caractères.
- **Sécurité renforcée** : double authentification TOTP (2FA) avec QR code et codes de secours, sessions serveur révocables avec expiration d'inactivité, sauvegardes chiffrées AES-256-GCM, journal d'audit exportable en CSV, supervision Sentry/webhook.
- **Console superadmin** `/plateforme` : entreprises, abonnements, transactions, formules.
- **Sécurité applicative** : CSRF, rôles, mots de passe hachés, CSP stricte, requêtes SQL paramétrées, échappement Jinja2, en-têtes HTTP stricts.
- **Documents légaux** : modèles CGU, politique de confidentialité et DPA accessibles publiquement (à faire valider juridiquement).

Application **Flask + SQLite/PostgreSQL** (double moteur : SQLite par défaut, PostgreSQL dès que `DATABASE_URL` est renseignée), sans CDN : CSS, JS, icônes et polices sont servis localement.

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

Prix exprimés en XOF (unités mineures). Essai gratuit de 14 jours en Pro / Commerce à l'inscription.

| Limite | Essentiel | Pro / Commerce | Entreprise |
| --- | ---: | ---: | ---: |
| Prix mensuel | 4 500 FCFA | 9 500 FCFA | 19 000 FCFA |
| Prix annuel | 45 000 FCFA | 95 000 FCFA | 190 000 FCFA |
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
- Relances automatiques par e-mail (3 jours avant l'échéance, puis 3 et 10 jours après), activables par entreprise, avec désactivation par client et plafond de crédit paramétrable.
- Factures émises figées (copie du client et des mentions de l'entreprise au moment de la validation).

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

| Action | Agent | Admin d'entreprise | Superadmin plateforme |
| --- | :---: | :---: | :---: |
| Factures, clients, produits, paiements, rapports | Oui | Oui | Non (aucune entreprise) |
| Supprimer un paiement | Non | Oui | Non (aucune entreprise) |
| Utilisateurs, journal, paramètres, devises | Non (403) | Oui | Non (aucune entreprise) |
| Abonnement (consultation) | Oui | Oui | Non (aucune entreprise) |
| Choisir / annuler une formule | Non | Oui | Non (aucune entreprise) |
| Console `/plateforme` | Non (403) | Non (403) | Oui |

Le compte créé via `/setup` ou `create-admin` est **administrateur de sa propre entreprise**, sans aucun droit plateforme. Le **superadmin plateforme** est un compte dédié distinct, créé explicitement avec `create-platform-admin`, sans entreprise cliente. La console `/plateforme` ne montre que les données d'abonnement agrégées : elle n'affiche ni e-mails, ni membres, ni journal d'activité des entreprises.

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
| `APP_URL` | URL publique (liens e-mail, retours de paiement) | `https://reglano.com` |
| `ALLOWED_HOSTS` | Hôtes publics autorisés (en plus de `reglano.com` et `www.reglano.com`) | `reglano.com,www.reglano.com` |
| `DATABASE_PATH` | Chemin du fichier SQLite (si `DATABASE_URL` est vide) | `instance/faktupro.sqlite` |
| `DATABASE_URL` | DSN PostgreSQL (`postgresql://...?sslmode=require`). Si renseignée, PostgreSQL remplace SQLite. | vide |
| `FAKTUPRO_TEST_DATABASE_URL` | Base PostgreSQL **de test** (branche Neon dédiée) pour `tools/run_postgres_tests.py` | vide |
| `PROXY_COUNT` | Nombre de proxys de confiance devant l'application | `0` (dev) / `1` (Render seul ou DNS only) / `3` (Cloudflare proxy orange + Render) |
| `HOST`, `PORT`, `FLASK_DEBUG` | Serveur de développement | `127.0.0.1`, `5000`, `0` |
| `MAIL_FROM_REGALNO` | Expéditeur officiel des e-mails (prioritaire) | `contact@reglano.com` |
| `MAIL_FROM` | Expéditeur de secours si `MAIL_FROM_REGALNO` est vide | `contact@watextelecom.com` |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD` | Serveur SMTP | vide |
| `SMTP_SSL`, `SMTP_STARTTLS` | Sécurité de la connexion SMTP | `0`, `1` |
| `CRON_SECRET` | Secret attendu dans l'en-tête `X-Cron-Secret` de `POST /taches/relances` | vide (route désactivée) |
| `PAYMENT_PROVIDER` | `manual`, `flutterwave`, `paystack` ou `cinetpay` | `manual` |
| `FLUTTERWAVE_SECRET_KEY`, `FLUTTERWAVE_WEBHOOK_HASH` | Clés Flutterwave | vide |
| `PAYSTACK_SECRET_KEY`, `PAYSTACK_CURRENCY` | Clés Paystack | vide, `XOF` |
| `CINETPAY_API_KEY`, `CINETPAY_SITE_ID`, `CINETPAY_SECRET_KEY` | Clés CinetPay | vide |
| `ALLOW_DEMO_SEED` | Autoriser `seed-demo` en production | `0` |
| `ENCRYPTION_KEY` | Chiffrement des secrets 2FA au repos | dérivée de `SECRET_KEY` |
| `SESSION_IDLE_MINUTES` | Expiration de session après inactivité (minutes, `0` = désactivé) | `120` |
| `REQUIRE_SUPERADMIN_2FA` | 2FA obligatoire pour le superadmin | `1` en production, `0` sinon |
| `REQUIRE_ADMIN_2FA` | 2FA obligatoire pour les admins d'entreprise | `0` |
| `BACKUP_ENCRYPTION_KEY` | Clé AES-256-GCM des sauvegardes — **à conserver hors serveur** | dérivée de `ENCRYPTION_KEY`/`SECRET_KEY` |
| `BACKUP_DIR`, `BACKUP_KEEP` | Dossier et nombre de sauvegardes conservées | `<base>/backups`, `14` |
| `AUTO_BACKUP_HOURS`, `AUTO_BACKUP_ENABLED` | Sauvegarde automatique chiffrée (heures, `0` = désactivé) | `24`, `1` |
| `SENTRY_DSN`, `SENTRY_TRACES_SAMPLE_RATE` | Supervision des erreurs (données personnelles désactivées) | vide, `0` |
| `ALERT_WEBHOOK_URL` | Webhook d'alerte (erreurs 500, échec de sauvegarde) | vide |
| `STORAGE_BACKEND`, `S3_*` | Stockage des logos : `local`, `db` (dans PostgreSQL, recommandé sur Render Free) ou `s3` privé (`requirements-s3.txt`) | `local` |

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
3. Créez le compte administrateur et sa première entreprise.
4. Vous arrivez sur le tableau de bord de votre entreprise ; la console `/plateforme` n'est pas accessible à ce compte.

Une fois un utilisateur créé, `/setup` est définitivement fermé. Les entreprises suivantes s'inscrivent via `/inscription`.

### Option B — Ligne de commande

```bash
flask --app app create-admin
flask --app app create-platform-admin
```

`create-admin` crée un administrateur d'entreprise (sans droit plateforme). `create-platform-admin` crée un superadmin plateforme dédié, sans entreprise cliente, distinct de tous les comptes clients.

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
- crée un abonnement Pro / Commerce et un essai de 14 jours ;
- conserve les identifiants et mots de passe.

Sauvegardez toujours la base avant une migration. Pour migrer une base SQLite existante vers PostgreSQL (Neon, Render Postgres…), utilisez `tools/migrate_sqlite_to_postgres.py` après avoir défini `DATABASE_URL` (procédure dans `docs/securite/guide-mise-en-production.md`).

---

## Commandes CLI

| Commande | Description |
| --- | --- |
| `flask --app app init-db` | Crée les tables manquantes (idempotent, ne supprime aucune donnée). |
| `flask --app app create-admin` | Crée un compte administrateur d'entreprise et son entreprise (sans droit plateforme). |
| `flask --app app create-platform-admin` | Crée un superadmin plateforme dédié, sans entreprise cliente (2FA obligatoire en production). |
| `flask --app app seed-demo` | Insère des données de démonstration (si les tables sont vides). |
| `flask --app app backup-create` | Crée immédiatement une sauvegarde chiffrée de la base. |
| `flask --app app backup-auto` | Crée une sauvegarde si l'intervalle configuré est atteint (cron). |
| `flask --app app backup-list` | Liste les sauvegardes disponibles. |
| `flask --app app backup-verify <fichier>` | Déchiffre et contrôle l'intégrité d'une sauvegarde. |
| `flask --app app backup-restore <fichier> --yes` | Restaure une sauvegarde après vérification (copie de sécurité pour SQLite ; restauration transactionnelle pour PostgreSQL). |
| `flask --app app test-email <adresse>` | Envoie un e-mail de test via le SMTP configuré (Brevo, etc.). |

Sous Windows sans activation de l'environnement virtuel : `.\.venv\Scripts\python.exe -m flask --app app <commande>`.

---

## Structure du projet

```text
FaktuPro-SaaS/
├── app.py                     # Point d'entrée développement
├── wsgi.py                    # Point d'entrée WSGI
├── requirements.txt           # Dépendances de production (dont psycopg pour PostgreSQL)
├── requirements-postgres.txt # Alias historique de la dépendance PostgreSQL
├── requirements-s3.txt       # Dépendance optionnelle stockage S3 privé
├── .env.example
├── faktupro/
│   ├── __init__.py            # Fabrique create_app, sécurité, contexte, filtres, CLI
│   ├── db.py                  # Double moteur SQLite / PostgreSQL, schéma SaaS, migration ancienne base
│   ├── schema.sql             # Tables, index, contraintes multi-entreprises (SQLite)
│   ├── schema_postgres.sql    # Schéma PostgreSQL 15+ (utilisé quand DATABASE_URL est définie)
│   ├── auth.py                # Setup, inscription, vérification, login, 2FA, reset, profil
│   ├── security.py            # TOTP, codes de secours, sessions serveur, chiffrement
│   ├── backups.py             # Sauvegardes chiffrées AES-GCM (SQLite ou dump logique PostgreSQL)
│   ├── monitoring.py          # Alertes webhook (Sentry configuré dans __init__.py)
│   ├── storage.py             # Logos : disque local, PostgreSQL (backend db) ou bucket S3 privé
│   ├── companies.py           # Entreprises, sélection, invitations
│   ├── tenancy.py             # Memberships et entreprises actives
│   ├── billing.py             # Formules, quotas, abonnements, transactions
│   ├── platform.py            # Console superadmin /plateforme
│   ├── currency.py            # 39 devises, taux, conversion, montant en lettres
│   ├── emails.py              # SMTP + journal email_outbox
│   ├── tokens.py              # Jetons vérification / reset / invitations
│   ├── main.py                # Landing, dashboard, pages légales, logo
│   ├── clients.py             # CRUD clients
│   ├── products.py            # CRUD produits
│   ├── invoices.py            # Factures, paiements, impression
│   ├── reports.py             # Rapports et exports CSV
│   ├── admin.py               # Utilisateurs, journal (+ export CSV), paramètres, devises
│   ├── seed.py                # Données de démonstration
│   ├── templates/             # Jinja2 (app, public, auth/security, legal, impression A4)
│   └── static/                # CSS, JS, favicon
├── tools/
│   ├── migrate_sqlite_to_postgres.py # Migration de données SQLite → PostgreSQL
│   └── run_postgres_tests.py  # Tests d'intégration PostgreSQL (base de test dédiée)
├── deploy/
│   └── nginx.conf.example     # Reverse proxy Nginx derrière Cloudflare
├── docs/securite/
│   ├── production.md          # Guide sécurité, sauvegardes, PostgreSQL, S3, WAF
│   ├── cloudflare-waf.md      # Configuration WAF / TLS / rate limiting Cloudflare
│   └── pentest-checklist.md   # Cahier des charges du test d'intrusion externe
├── tests/
│   ├── test_faktupro.py       # Suite historique (32 tests)
│   ├── test_saas.py           # Isolation, devises, abonnements, auth (11 tests)
│   ├── test_security.py       # 2FA, sessions, sauvegardes, audit CSV, légales (12 tests)
│   └── test_postgres.py       # Intégration PostgreSQL (7 tests, sauté sans FAKTUPRO_TEST_DATABASE_URL)
└── render.yaml                # Blueprint Render Free (PostgreSQL Neon, Brevo 2525, logos en base)
```

---

## Tests

La suite utilise `unittest` : **55 tests SQLite** sur une base temporaire isolée + **7 tests d'intégration PostgreSQL** (sautés si `FAKTUPRO_TEST_DATABASE_URL` est absente).

```bash
python -m unittest discover -s tests -v
```

Tests PostgreSQL (sur une **branche/base Neon de test dédiée**, jamais la production — le schéma est réinitialisé) :

```bash
python tools/run_postgres_tests.py
```

**55 tests SQLite** couvrent notamment : installation, connexion / déconnexion, CSRF, en-têtes de sécurité, CRUD clients / produits, cycle complet des factures et du stock, permissions, paramètres, exports CSV, échappement XSS, **isolation multi-entreprises**, **factures multidevises et conversion**, **quotas et blocage Essentiel**, **inscription + vérification e-mail**, **invitations**, **réinitialisation de mot de passe**, **console plateforme**, **politique de mot de passe**, **honeypot et limitation d'inscription**, **portes de vérification e-mail**, **2FA TOTP + anti-rejeu + codes de secours**, **timeout et révocation de sessions**, **export CSV du journal d'audit**, **sauvegarde chiffrée + rotation + restauration**, **stockage local des logos** et **pages légales / sonde `/sante`**. Les **7 tests PostgreSQL** rejouent inscription, facturation/paiements/recherche/rapports, sessions/date SQL, sauvegarde/restauration chiffrée, logos en base (`STORAGE_BACKEND=db`), produits/admin/abonnement/invitation/seed, 2FA/reset/sessions.

La CI GitHub Actions (`.github/workflows/tests.yml`) exécute `compileall`, `pip-audit -r requirements.txt` et la suite complète ; Dependabot surveille les dépendances pip, GitHub Actions et Docker.

---

## Sécurité

- **Aucun secret dans le code** : tout passe par `.env` (non versionné) ; `SECRET_KEY`, `ENCRYPTION_KEY` et `BACKUP_ENCRYPTION_KEY` distincts en production.
- **Mots de passe** : hachage scrypt avec sel, politique de **12 caractères minimum**, lettre + chiffre, refus des mots de passe courants et répétitifs, invalidation des sessions après changement (`session_epoch`).
- **Double authentification (2FA)** : TOTP RFC 6238 avec QR code (`segno`), anti-rejeu par pas de temps, 8 codes de secours hachés à usage unique, secrets chiffrés au repos (Fernet), obligation superadmin en production (`REQUIRE_SUPERADMIN_2FA`), option `REQUIRE_ADMIN_2FA` pour les admins.
- **Vérification e-mail** : obligatoire avant création d'entreprise, acceptation d'invitation et changement de formule ; renvoi depuis `/profil/securite`.
- **Sessions** : sessions serveur listables et révocables, expiration d'inactivité (`SESSION_IDLE_MINUTES=120`), déconnexion des autres sessions, rotation de `session_epoch`.
- **Anti-abus** : limitation des tentatives de connexion (IP + compte) et 2FA, limitation des inscriptions (5/h/IP), honeypot `website`, taille des requêtes limitée à 2 Mo.
- **CSRF** sur chaque `POST`, comparaison à temps constant.
- **Isolation** : toutes les requêtes métier filtrent par `company_id` ; vérification du membership à chaque requête ; accès refusé (404/403) aux données d'une autre entreprise.
- **Validation serveur** des entrées (longueurs, formats, e-mails, dates, montants, listes blanches) et requêtes SQL paramétrées.
- **Échappement Jinja2** et neutralisation des formules CSV (exports et journal d'audit).
- **En-têtes HTTP** : CSP stricte (`default-src 'self'`, aucun inline, `img-src 'self' data:` pour le QR code), `X-Frame-Options: DENY`, `X-Content-Type-Options`, `Referrer-Policy`, `Permissions-Policy`, `COOP`/`CORP`, HSTS en production, `Cache-Control: no-store`.
- **Journal d'audit** par entreprise, filtrable, paginé et exportable en CSV (`/admin/journal/export.csv`, admin uniquement).
- **Sauvegardes chiffrées** AES-256-GCM automatiques avec contrôle d'intégrité, rétention configurable et restauration vérifiée.
- **Supervision** : sonde `/sante`, Sentry optionnel (`SENTRY_DSN`, sans données personnelles), alertes webhook (`ALERT_WEBHOOK_URL`).
- **Documents légaux** : modèles CGU `/conditions-utilisation`, confidentialité `/confidentialite`, DPA `/dpa`.

Guide complet : [`docs/securite/production.md`](docs/securite/production.md).
Guide pas-à-pas de mise en production (Neon PostgreSQL, Render Free, Brevo port 2525, Cloudflare DNS, sauvegardes, paiements, légal, pentest) : [`docs/securite/guide-mise-en-production.md`](docs/securite/guide-mise-en-production.md).

---

## Sauvegarde et déploiement

Avec **PostgreSQL** (`DATABASE_URL`, recommandé en production), les données sont chez l'hébergeur managé (Neon, Render Postgres…). Les sauvegardes applicatives sont des **dumps logiques chiffrés AES-256-GCM** (`flask --app app backup-create`, validation et restauration incluses). Avec **SQLite** (développement ou petit déploiement avec disque persistant), les données tiennent dans `instance/faktupro.sqlite` ou `DATABASE_PATH` et les sauvegardes utilisent `sqlite3.backup()` avant chiffrement, toutes les `AUTO_BACKUP_HOURS` heures dans `BACKUP_DIR`, avec `BACKUP_KEEP` sauvegardes conservées.

```bash
flask --app app backup-create
flask --app app backup-list
flask --app app backup-verify instance/backups/faktupro-XXXX.fpbackup
flask --app app backup-restore instance/backups/faktupro-XXXX.fpbackup --yes
```

> **Conservez `BACKUP_ENCRYPTION_KEY` hors du serveur** (coffre-fort de secrets) : sans elle, les sauvegardes sont irrécupérables. Copiez aussi les sauvegardes hors site et testez la restauration trimestriellement.

### Déploiement recommandé (stack 100 % gratuite)

- **Hébergement** : **Render Free** (service web Python, sans disque persistant) + **Neon Free** (PostgreSQL managé, `DATABASE_URL` avec `sslmode=require`, endpoint pooler).
- **E-mails** : **Brevo Free** (300 e-mails/jour), `SMTP_HOST=smtp-relay.brevo.com`, **`SMTP_PORT=2525`** avec `SMTP_STARTTLS=1`, `SMTP_SSL=0` (les ports 25, 465 et 587 sont bloqués sur Render Free). Domaine `reglano.com` authentifié dans Brevo (SPF unique fusionné avec `include:spf.brevo.com`, DKIM, DMARC). Expéditeur `MAIL_FROM_REGALNO=contact@reglano.com` (secours : `MAIL_FROM=contact@watextelecom.com`).
- **HTTPS / DNS** : **Cloudflare** gère le DNS ; CNAME `@` et `www` → `faktupro.onrender.com` en **proxy activé** (nuage orange), TLS Cloudflare **Full (strict)**. `PROXY_COUNT=3` (client → Cloudflare → proxy Render → application) pour que la limitation anti-abus et les journaux utilisent l'IP réelle du client. En **DNS only** (nuage gris), passer `PROXY_COUNT=1`.
- **Configuration** : `APP_ENV=production`, `SECRET_KEY`/`ENCRYPTION_KEY`/`BACKUP_ENCRYPTION_KEY` forts et sauvegardés dans un coffre-fort, `APP_URL=https://reglano.com`, `STORAGE_BACKEND=db` (logos dans PostgreSQL), `AUTO_BACKUP_ENABLED=0` (disque Render Free éphémère), sauvegardes via snapshots/restauration Neon + `backup-create` local hors site.
- **Sauvegardes** : snapshots/restauration ponctuelle Neon Free + dump logique chiffré `flask --app app backup-create` depuis un poste local pointant vers Neon (avec la même `BACKUP_ENCRYPTION_KEY`), copié hors site.
- **Stockage des logos** : `STORAGE_BACKEND=db` sur Render Free ; `local` si disque persistant ; `s3` avec bucket privé (Block Public Access, SSE, IAM minimal) pour un déploiement multi-instances (`requirements-s3.txt`).
- **PostgreSQL** : double moteur dans `faktupro/db.py` (`psycopg`), schéma `faktupro/schema_postgres.sql`, migration `tools/migrate_sqlite_to_postgres.py`, tests `tests/test_postgres.py`.
- **WAF / TLS** : configuration Cloudflare et Nginx fournie dans `docs/securite/cloudflare-waf.md` et `deploy/nginx.conf.example` (déploiement actuel : proxy Cloudflare orange + Render, `PROXY_COUNT=3` ; Nginx + Cloudflare : `PROXY_COUNT=1`).
- **Test d'intrusion externe** : cahier des charges et checklist dans `docs/securite/pentest-checklist.md` — **à réaliser par un prestataire indépendant avant commercialisation**.
- **Documents légaux** : compléter les modèles (`[raison sociale]`, contacts, juridiction, sous-traitants) et les faire valider par un juriste.

---

## Dépannage

| Problème | Piste |
| --- | --- |
| `ModuleNotFoundError: No module named 'flask'` | Utilisez le Python de l'environnement virtuel ou activez `.venv`. |
| L'application redirige toujours vers `/setup` | La base est vide : créez le premier compte. |
| `/setup` redirige vers `/login` | Un utilisateur existe déjà ; connectez-vous, ou créez un compte avec `create-admin` / `create-platform-admin`. |
| `SECRET_KEY est obligatoire` | Renseignez `SECRET_KEY` dans `.env`. |
| E-mails non reçus | Renseignez `SMTP_*` ; sinon les messages restent dans `email_outbox`. |
| Paiement d'abonnement bloqué | En mode `manual`, validez la transaction depuis `/plateforme`. |
| Accès refusé à une entreprise | L'utilisateur n'a pas de membership actif pour cette entreprise. |
| Base SQLite verrouillée sous Windows | Arrêtez le serveur avant de copier / supprimer le fichier. |
| `psycopg est requis pour DATABASE_URL` | Installez les dépendances : `pip install -r requirements.txt`. |
| Connexion Neon refusée | Vérifiez `?sslmode=require` et utilisez l'endpoint `-pooler` de Neon. |
| E-mails Brevo non reçus sur Render Free | Utilisez `SMTP_PORT=2525` (`SMTP_STARTTLS=1`, `SMTP_SSL=0`) : 25/465/587 sont bloqués. |
