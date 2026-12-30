# Guide pas-à-pas — mise en production de FaktuPro (stack 100 % gratuite)

Ce guide décrit la mise en production réelle de FaktuPro avec la stack gratuite retenue :

| Brique | Service | Rôle | Limites du plan gratuit |
| --- | --- | --- | --- |
| Application | **Render Free** (service web Python, `render.yaml`) | Héberge Flask/Gunicorn | 750 h/mois mutualisées, mise en veille après 15 min d'inactivité, 512 Mo RAM, disque éphémère, ports SMTP 25/465/587 bloqués |
| Base de données | **Neon Free** (projet `faktupro`, base `neondb`, endpoint pooler, région `eu-central-1`) | PostgreSQL managé | 1 Go de stockage, 100 CU-h/mois, scale-to-zero après 5 min, restauration ponctuelle 6 h |
| E-mails | **Brevo Free** | SMTP transactionnel | 300 e-mails/jour ; `smtp-relay.brevo.com` ports 587/465/**2525** |
| DNS | **Cloudflare** (zone `reglano.com`) | DNS + réception e-mail (MX Email Routing) | Gratuit |

URL cible : **`https://reglano.com`** (domaine public officiel Reglano, avec `www.reglano.com`).

> **Principe d'or** : ne jamais mettre de mot de passe, clé API, DSN ou secret dans Git
> ni dans un message. Tout va dans `.env` local (ignoré par Git), dans les variables
> d'environnement Render et dans un coffre-fort de mots de passe (Bitwarden, 1Password,
> KeePass…). Ne colle jamais un secret dans le chat.

---

## 0. Ordre recommandé

1. Authentifier `reglano.com` dans Brevo (SPF/DKIM/DMARC) et créer la clé SMTP.
2. Vérifier les secrets locaux et générer/copier les 3 clés de production.
3. Pousser le dépôt sur GitHub privé (`.env` exclu).
4. Déployer sur Render Free via le Blueprint `render.yaml` (Neon + Brevo 2525 + logos en base).
5. Ajouter le domaine personnalisé Render et le CNAME Cloudflare (DNS only).
6. Ouvrir `/setup` immédiatement, créer le compte admin d'entreprise, puis créer le superadmin plateforme dédié via `create-platform-admin` et activer sa 2FA.
7. Tester de bout en bout (e-mail Brevo, facture, logo, sauvegarde).
8. Mettre en place les sauvegardes hors site (Neon + `backup-create` local).
9. Plus tard : paiements réels, validation juridique, supervision, test d'intrusion.

---

## 1. État des lieux et prérequis

### 1.1 Ce qui est déjà prêt

- Projet Neon **`faktupro`** créé, base vide `neondb`, PostgreSQL 18.7, endpoint **pooled** (`-pooler`), région `eu-central-1`.
- `DATABASE_URL` renseignée dans le `.env` local (Neon, avec `?sslmode=require`).
- `psycopg[binary]` ajouté à `requirements.txt` ; le runtime `faktupro/db.py` bascule automatiquement sur PostgreSQL dès que `DATABASE_URL` est définie (sinon SQLite).
- `faktupro/schema_postgres.sql` appliqué automatiquement au démarrage (`init_db`), avec verrou consultatif pour les workers Gunicorn.
- `render.yaml` prêt pour Render **Free** : runtime Python, sans disque, `STORAGE_BACKEND=db`, `SMTP_PORT=2525`, `APP_ENV=production`.
- Sauvegardes : dump logique PostgreSQL chiffré AES-256-GCM (`flask --app app backup-create`) + validation/restauration.
- Logos : backend `db` (table `branding_files`) pour survivre au disque éphémère de Render Free.
- Tests : 55 tests SQLite + 7 tests d'intégration PostgreSQL validés.

### 1.2 À faire par toi (hors code)

- Brevo : authentification du domaine `reglano.com` + clé SMTP.
- GitHub : dépôt privé et `git push`.
- Render : création du Blueprint et saisie des variables `sync: false`.
- Cloudflare : CNAME `@` (domaine racine) et `www` vers `faktupro.onrender.com` en DNS only.
- Création du compte admin d'entreprise via `/setup`, puis du superadmin plateforme dédié via `create-platform-admin` et activation 2FA.

### 1.3 Vérifier le `.env` local (sans afficher les valeurs)

Le `.env` local doit contenir (valeurs jamais affichées ni commitées) :

```env
APP_ENV=development
SECRET_KEY=...
APP_URL=https://reglano.com
ALLOWED_HOSTS=reglano.com,www.reglano.com
DATABASE_PATH=
DATABASE_URL=postgresql://...neon.tech/neondb?sslmode=require
PROXY_COUNT=0
MAIL_FROM_REGALNO=contact@reglano.com
MAIL_FROM=contact@watextelecom.com
SMTP_HOST=smtp-relay.brevo.com
SMTP_PORT=2525
SMTP_USER=...
SMTP_PASSWORD=...
SMTP_STARTTLS=1
SMTP_SSL=0
```

> En local, `DATABASE_URL` pointe vers Neon `faktupro` : l'application locale et les
> commandes CLI (`create-admin`, `backup-create`, `test-email`) travaillent donc sur
> cette base. Pour développer sur SQLite, laisse `DATABASE_URL=` vide.
> Ne mets **jamais** `DATABASE_URL` de production dans `FAKTUPRO_TEST_DATABASE_URL`
> (les tests PostgreSQL réinitialisent le schéma) : crée une branche Neon dédiée aux tests.

---

## 2. Brevo : domaine, DNS et SMTP (port 2525)

La réception e-mail de `contact@reglano.com` reste assurée par **Cloudflare Email
Routing** (MX). L'envoi transactionnel de FaktuPro passe par **Brevo**.

### 2.1 Authentifier le domaine `reglano.com` dans Brevo

1. Brevo → **Senders, Domains & Dedicated IPs** → **Domains** → **Add a domain** → `reglano.com`.
2. Brevo affiche les enregistrements DNS à créer dans **Cloudflare → DNS → Records**
   (zone `reglano.com`, TTL Auto, proxy non applicable aux TXT) :
   - **Code de vérification Brevo** : TXT (nom et valeur exacts affichés par Brevo, souvent `brevo-code`).
   - **DKIM** : TXT (nom et valeur exacts affichés par Brevo, ex. `mail._domainkey`).
   - **SPF** : **un seul** enregistrement TXT SPF sur `reglano.com`.
     Si un SPF existe déjà (par ex. pour Cloudflare Email Routing ou un autre fournisseur),
     **fusionne** les mécanismes dans ce même enregistrement au lieu d'en créer un second :
     ```text
     v=spf1 include:_spf.mx.cloudflare.net include:spf.brevo.com ~all
     ```
     (adapte la partie existante à ton SPF actuel ; Brevo exige `include:spf.brevo.com`).
   - **DMARC** : TXT `_dmarc` :
     ```text
     v=DMARC1; p=none; rua=mailto:contact@reglano.com
     ```
     Passer à `p=quarantine` puis `p=reject` après quelques semaines si tout est propre.
3. Dans Brevo, cliquer sur **Verify / Authenticate** après propagation DNS (15 min à 24 h).
   Le domaine doit apparaître **Authenticated**.
4. Ne pas toucher aux enregistrements MX de Cloudflare Email Routing (réception uniquement).

### 2.2 Créer la clé SMTP Brevo

1. Brevo → **SMTP & API** → onglet **SMTP** → **Generate a new SMTP key**
   (nom : `FaktuPro Render`). Copie la clé dans le gestionnaire de secrets.
2. Note le **login SMTP** affiché (généralement `xxxxxx@smtp-brevo.com`) et le serveur :
   - Hôte : `smtp-relay.brevo.com`
   - Port : **`2525`** (obligatoire sur Render Free : 25, 465 et 587 sont bloqués)
   - Chiffrement : **STARTTLS** (`SMTP_STARTTLS=1`, `SMTP_SSL=0`)
   - Expéditeur validé : `contact@reglano.com` (ou une adresse du domaine authentifié)

### 2.3 Tester l'envoi depuis le poste local

Renseigne `SMTP_USER` / `SMTP_PASSWORD` dans le `.env` local, puis :

```powershell
.\.venv\Scripts\python.exe -m flask --app app test-email contact@reglano.com
```

Vérifie la réception (et les logs **Transactional → Logs** dans Brevo). Cette commande
insère aussi une ligne dans `email_outbox` sur Neon ; sans gravité.

> Sans SMTP configuré, les e-mails restent dans la table `email_outbox` (pratique en
> développement, inutilisable en production). Brevo Free est limité à **300 e-mails/jour**.

---

## 3. Secrets de production

`render.yaml` demande à Render de générer automatiquement trois secrets :

| Variable | Rôle | Attention |
| --- | --- | --- |
| `SECRET_KEY` | Signature des cookies de session | La changer déconnecte tout le monde |
| `ENCRYPTION_KEY` | Chiffrement des secrets 2FA au repos | La changer rend les 2FA existantes illisibles |
| `BACKUP_ENCRYPTION_KEY` | Chiffrement AES-256-GCM des sauvegardes | **Sans elle, les sauvegardes sont irrécupérables** |

Après la création du service Render (étape 5), ouvre **Environment**, copie ces trois
valeurs dans ton coffre-fort de mots de passe (elles ne sont plus affichées en clair
ensuite). Tu peux aussi les générer toi-même avec :

```powershell
.\.venv\Scripts\python.exe -c "import secrets; print(secrets.token_hex(32))"
```

et les saisir manuellement dans Render (en remplaçant les valeurs générées).

Pour lancer `backup-create` depuis ton poste local, ajoute dans le `.env` local la
**même** `BACKUP_ENCRYPTION_KEY` que Render (ne la mets pas dans Git).

---

## 4. GitHub (dépôt privé)

1. Créer un dépôt **privé** sur GitHub (par ex. `FaktuPro-SaaS`).
2. Vérifier que `.env` n'est pas suivi :
   ```powershell
   git check-ignore .env
   ```
   La commande doit afficher `.env`.
3. Vérifier l'état et pousser la branche `master` :
   ```powershell
   git status
   git log --oneline -5
   git remote -v
   git push -u origin master
   ```
   Si aucun remote n'existe :
   ```powershell
   git remote add origin https://github.com/<compte>/<depot-prive>.git
   git push -u origin master
   ```

> Ne jamais forcer l'ajout de `.env`, `.venv/`, `instance/` ou d'un fichier `.fpbackup`.

---

## 5. Render Free : déploiement du Blueprint

1. Render → **New** → **Blueprint** → sélectionner le dépôt GitHub privé.
   Render détecte `render.yaml` et propose le service web **`faktupro`** :
   - Runtime : Python (`PYTHON_VERSION=3.12.7`)
   - Plan : **Free**
   - Build : `pip install -r requirements.txt`
   - Start : `gunicorn --workers 2 --bind 0.0.0.0:$PORT wsgi:app`
   - Health check : `/sante`
   - **Aucun disque persistant** (inutile sur Render Free, éphémère)
2. Renseigner les variables marquées `sync: false` :

| Variable | Valeur à saisir |
| --- | --- |
| `DATABASE_URL` | DSN **pooled** Neon `faktupro` (`postgresql://...-pooler...neon.tech/neondb?sslmode=require`) — copier depuis `.env` |
| `SMTP_USER` | login SMTP Brevo (`xxxxxx@smtp-brevo.com`) |
| `SMTP_PASSWORD` | clé SMTP Brevo |
| `SENTRY_DSN` | laisser vide (ou DSN Sentry plus tard) |
| `ALERT_WEBHOOK_URL` | laisser vide (ou webhook plus tard) |

   Variables déjà fixées par `render.yaml` :
   ```env
   APP_ENV=production
   SECRET_KEY=<généré par Render>
   ENCRYPTION_KEY=<généré par Render>
   BACKUP_ENCRYPTION_KEY=<généré par Render>
   APP_URL=https://reglano.com
   ALLOWED_HOSTS=reglano.com,www.reglano.com
   MAIL_FROM_REGALNO=contact@reglano.com
   MAIL_FROM=contact@watextelecom.com
   PROXY_COUNT=3
   SESSION_IDLE_MINUTES=120
   REQUIRE_SUPERADMIN_2FA=1
   REQUIRE_ADMIN_2FA=0
   AUTO_BACKUP_ENABLED=0
   BACKUP_KEEP=14
   STORAGE_BACKEND=db
   PAYMENT_PROVIDER=manual
   SMTP_HOST=smtp-relay.brevo.com
   SMTP_PORT=2525
   SMTP_STARTTLS=1
   SMTP_SSL=0
   ```
3. **Apply / Deploy**. Au démarrage, `init_db` crée les 24 tables PostgreSQL, les 39 devises et les 3 formules sur Neon (base vide). Les deux workers Gunicorn sont sérialisés par un verrou consultatif PostgreSQL.
4. Suivre les logs de build et de démarrage. Puis ouvrir :
   ```text
   https://faktupro.onrender.com/sante
   ```
   Réponse attendue : `{"status":"ok","database":"ok"}`.
   > Render Free met le service en veille après 15 min d'inactivité : la première requête peut prendre 30 à 60 s (cold start).
5. Copier `SECRET_KEY`, `ENCRYPTION_KEY`, `BACKUP_ENCRYPTION_KEY` dans le coffre-fort (étape 3).

---

## 6. Domaine personnalisé et Cloudflare DNS

1. Render → service `faktupro` → **Settings** → **Custom Domains** → **Add Custom Domain** →
   `reglano.com` puis `www.reglano.com`. Render indique la cible `faktupro.onrender.com`.
2. Cloudflare → zone `reglano.com` → **DNS → Records → Add record** :
   - Type : **CNAME**
   - Name : **`@`** (domaine racine, CNAME flattening Cloudflare) et **`www`**
   - Target : **`faktupro.onrender.com`**
   - Proxy status : **Proxied** (nuage **orange**) pour la configuration retenue
     (WAF et rate limiting Cloudflare). Alternative sans proxy : **DNS only** (nuage gris).
   - TTL : Auto
3. Dans Cloudflare → **SSL/TLS → Overview**, choisir **Full (strict)** (Cloudflare
   chiffre vers Render, qui fournit son certificat TLS pour le domaine personnalisé).
4. Attendre que Render vérifie le CNAME et émette le certificat TLS (quelques minutes).
5. Vérifier :
   ```powershell
   Resolve-DnsName reglano.com -Type CNAME
   Resolve-DnsName www.reglano.com -Type CNAME
   Invoke-RestMethod https://reglano.com/sante
   ```
6. Pourquoi **`PROXY_COUNT=3`** avec le nuage orange :
   - chaîne réelle : client → **Cloudflare** → **proxy Render** → routeur interne → application ;
     `ProxyFix` doit retirer 3 sauts pour retrouver l'IP cliente.
   - valeurs constatées : `1` → IP interne Render (`10.x`), `2` → IP edge Cloudflare
     (`104.23.x` / `172.70.x`), **`3` → IP réelle du client** (validée dans
     `login_attempts` et `activity_log`). Ne pas laisser `2`.
   - en **DNS only** (nuage gris, Render seul), utiliser `PROXY_COUNT=1`.
   - vérification rapide : provoquer une tentative de connexion échouée puis contrôler
     `SELECT scope_key FROM login_attempts WHERE scope_key LIKE 'login-ip:%'` (doit
     contenir l'IP publique du poste, pas `10.x`, `104.23.x` ni `172.70.x`).
7. Les TXT SPF/DKIM/DMARC/Brevo de l'étape 2 restent dans la même zone Cloudflare.

---

## 7. Première connexion, comptes admin et 2FA

1. Ouvrir **immédiatement** `https://reglano.com/setup` (tant qu'aucun
   utilisateur n'existe ; ensuite `/setup` redirige vers `/login`).
2. Créer le compte administrateur d'entreprise : nom, e-mail réel, mot de passe
   **12+ caractères** avec lettre et chiffre (pas courant), entreprise et devise de base.
   Le compte est marqué vérifié, reçoit un essai Pro / Commerce de 14 jours et **n'a aucun
   accès à `/plateforme`**.
3. Créer séparément le **superadmin plateforme** dédié, sans entreprise cliente, avec une
   autre adresse e-mail (depuis le poste local, utilise le `DATABASE_URL` du `.env`) :

   ```powershell
   .\.venv\Scripts\python.exe -m flask --app app create-platform-admin
   ```

4. Se connecter avec le compte plateforme. `REQUIRE_SUPERADMIN_2FA=1` force la redirection
   vers **Sécurité du compte** (`/profil/securite`) : activer la 2FA → scanner le QR code
   → confirmer avec un code à 6 chiffres.
5. **Télécharger/imprimer les 8 codes de secours** et les ranger hors ligne.
6. Se déconnecter, se reconnecter et vérifier que la 2FA est demandée.

> La console `/plateforme` ne montre que les données d'abonnement agrégées (entreprises,
> formules, compteurs, transactions) : aucun e-mail, membre ou journal d'activité client.
> Pour une installation existante, vérifier après sauvegarde qu'aucun admin d'entreprise ne
> porte `is_superadmin = 1` (`SELECT id, email, is_superadmin FROM users;`) et le retirer le
> cas échéant ; le superadmin plateforme doit rester un compte dédié distinct.

---

## 8. Recette de mise en ligne (à faire avant d'ouvrir au public)

- [ ] `GET https://reglano.com/sante` → `{"status":"ok","database":"ok"}`.
- [ ] Certificat HTTPS valide, redirection HTTP → HTTPS, en-têtes de sécurité présents.
- [ ] `/setup` utilisé, admin d'entreprise sans accès `/plateforme` ; superadmin plateforme dédié créé via `create-platform-admin` avec 2FA activée et codes de secours hors ligne.
- [ ] Inscription d'un compte de test → e-mail de vérification **reçu via Brevo**
      (expéditeur `contact@reglano.com`), lien fonctionnel.
- [ ] Mot de passe oublié → e-mail reçu, réinitialisation OK, anciennes sessions coupées.
- [ ] Création d'entreprise bloquée avant vérification e-mail, puis débloquée.
- [ ] Invitation d'un agent → e-mail reçu → acceptation → accès limité.
- [ ] Facture : création, validation, paiement partiel/solde, impression A4, rapports et exports CSV.
- [ ] Paramètres → upload d'un logo → visible sur la facture et `/branding/logo` ;
      le logo survit à une redesploiement/mise en veille (stocké dans PostgreSQL).
- [ ] Journal d'audit `/admin/journal` et export CSV.
- [ ] Sauvegarde `backup-create` + `backup-verify` testées (étape 9).
- [ ] Pages légales `/conditions-utilisation`, `/confidentialite`, `/dpa` complétées.

---

## 9. Sauvegardes, restauration et hors site (Render Free + Neon)

Sur Render Free, le disque est **éphémère** : `AUTO_BACKUP_ENABLED=0` et
`STORAGE_BACKEND=db`. Les données vivent dans **Neon**.

### 9.1 Sauvegardes Neon

- Neon Free fournit une **restauration ponctuelle (PITR) de 6 h** et permet des
  snapshots/branches (vérifier les quotas actuels dans la console Neon).
- Crée une branche/snapshot avant toute opération sensible (migration, changement de
  schéma) depuis la console Neon.
- Neon effectue une mise en veille (scale-to-zero) après 5 min d'inactivité : sans impact
  sur les données.

### 9.2 Dump logique chiffré hors site (recommandé chaque semaine)

Depuis le poste local, avec le `.env` pointant vers Neon et la **même**
`BACKUP_ENCRYPTION_KEY` que Render :

```powershell
.\.venv\Scripts\python.exe -m flask --app app backup-create
.\.venv\Scripts\python.exe -m flask --app app backup-list
.\.venv\Scripts\python.exe -m flask --app app backup-verify instance\backups\faktupro-XXXX.fpbackup
```

Le fichier `.fpbackup` (chiffré AES-256-GCM) est créé dans `instance\backups\`.
**Copie-le hors site** (cloud chiffré, disque externe). Sans `BACKUP_ENCRYPTION_KEY`,
il est irrécupérable.

### 9.3 Tester une restauration sans toucher à la production

1. Dans Neon, créer une **branche de test** (ou une base de test) et récupérer son DSN.
2. Dans un terminal, pointer temporairement `DATABASE_URL` vers cette branche de test.
3. Lancer :
   ```powershell
   .\.venv\Scripts\python.exe -m flask --app app backup-restore instance\backups\faktupro-XXXX.fpbackup --yes
   ```
4. Se connecter à l'application configurée sur cette branche et vérifier les données.
5. Ne jamais restaurer sur la base de production sans avoir créé un snapshot Neon au préalable.

### 9.4 Que couvre la sauvegarde ?

Toutes les tables métier (utilisateurs, entreprises, clients, produits, factures,
paiements, abonnements, journal, sessions, jetons, `branding_files`, etc.). Les secrets
(`SECRET_KEY`, `ENCRYPTION_KEY`, `BACKUP_ENCRYPTION_KEY`) et les variables SMTP/paiement
ne sont pas dans la base : conserve-les dans le coffre-fort.

---

## 10. Limites des plans gratuits et bonnes pratiques

- **Render Free** : 750 h/mois **mutualisées** entre tous les services gratuits du
  workspace (le service existant `watex-app` et `faktupro` partagent ce quota). Évite de
  maintenir les deux éveillés 24/7 avec des pings : laisse la mise en veille faire son
  travail ou ne garde qu'un service éveillé. 512 Mo RAM / 0,1 CPU : garde 2 workers
  Gunicorn, pas plus.
- **Neon Free** : 1 Go, 100 CU-h/mois, 5 Go d'egress. Surveille la consommation ; le
  scale-to-zero après 5 min réduit les CU-h.
- **Brevo Free** : 300 e-mails/jour. Les e-mails de vérification/reset/invitation sont
  rares ; surveille les logs Brevo.
- **Cloudflare** : DNS gratuit ; le CNAME est en proxy orange (WAF/rate limiting) avec
  `PROXY_COUNT=3`. Si tu repasses en DNS only (nuage gris), remets `PROXY_COUNT=1`.

---

## 11. Paiements des abonnements

Pour encaisser réellement (Wave, Orange Money, cartes via agrégateur), choisir un
prestataire supporté : **Flutterwave**, **Paystack** ou **CinetPay** (selon les pays et
moyens de paiement ciblés).

1. Créer un compte marchand et finaliser le **KYC** : RCCM/NINEA, pièce d'identité du
   dirigeant, RIB/IBAN, justificatif d'adresse, site HTTPS avec CGU/confidentialité.
2. Récupérer les clés API (sandbox puis production) et le secret de webhook.
3. Déclarer l'URL de webhook :
   `https://reglano.com/abonnement/webhook/flutterwave`
   (ou `/paystack`, `/cinetpay`).
4. Variables d'environnement Render (exemple Flutterwave) :
   ```env
   PAYMENT_PROVIDER=flutterwave
   FLUTTERWAVE_SECRET_KEY=...
   FLUTTERWAVE_WEBHOOK_HASH=...
   ```
   Pour Paystack : `PAYMENT_PROVIDER=paystack`, `PAYSTACK_SECRET_KEY`, `PAYSTACK_CURRENCY=XOF`.
   Pour CinetPay : `PAYMENT_PROVIDER=cinetpay`, `CINETPAY_API_KEY`, `CINETPAY_SITE_ID`,
   `CINETPAY_SECRET_KEY`.
5. Tester en sandbox : souscrire Essentiel/Pro / Commerce, vérifier la transaction, la
   signature du webhook, le montant, la devise et l'idempotence.
6. En cas de problème, `PAYMENT_PROVIDER=manual` permet de valider les paiements depuis
   `/plateforme` sans rien casser.

Ne jamais écrire les clés dans le code ou dans Git.

---

## 12. Documents légaux

Les pages existent déjà : `/conditions-utilisation`, `/confidentialite`, `/dpa`.

À faire :

1. Remplacer les mentions entre crochets dans
   `faktupro/templates/legal/cgu.html`, `confidentialite.html`, `dpa.html` :
   raison sociale, forme juridique, RCCM/NINEA, adresse, e-mail
   `contact@reglano.com`, juridiction, autorité de protection des données,
   registre des sous-traitants (hébergeur, Neon, Brevo, Cloudflare, Sentry, paiement).
2. Faire relire et valider par un juriste compétent (Sénégal / pays ciblés).
3. Pour le Sénégal, vérifier les obligations de déclaration auprès de la **CDP**
   (Commission de protection des données personnelles) si des données personnelles
   sont traitées.
4. Mettre à jour la date de dernière mise à jour après validation.

---

## 13. Supervision et alertes

1. Vérifier `GET /sante` toutes les 5 à 15 minutes depuis un service externe
   (UptimeRobot, Better Stack, Pingdom…). Attention : un ping trop fréquent empêche la
   mise en veille et consomme les 750 h/mois Render Free (partagées avec `watex-app`).
2. Optionnel Sentry : créer un projet, copier le DSN dans `SENTRY_DSN` sur Render
   (`send_default_pii=False` est déjà configuré).
3. Optionnel webhook : créer un webhook Slack/Teams et renseigner `ALERT_WEBHOOK_URL`
   (alertes sur erreur 500 et échec de sauvegarde).
4. Surveiller l'expiration du certificat TLS Render et les quotas Neon/Brevo/Render.
5. Revue mensuelle : `pip-audit -r requirements.txt` (déjà en CI), revue des comptes
   administrateurs, test de restauration trimestriel, copie `backup-create` hors site.

---

## 14. Test d'intrusion externe

1. Préparer un **environnement de staging** (branche Neon de test + service Render de
   staging ou local) avec des données synthétiques (jamais les données clients réelles).
2. Fournir au prestataire la checklist `docs/securite/pentest-checklist.md`, l'URL
   publique, les comptes de test (agent, admin entreprise A, admin entreprise B,
   superadmin avec 2FA et codes de secours de test), les plages horaires autorisées et
   une autorisation écrite de test.
3. Ne jamais communiquer `SECRET_KEY`, `ENCRYPTION_KEY`, `BACKUP_ENCRYPTION_KEY`,
   `DATABASE_URL` ni les accès base de production.
4. Budget indicatif : 2 à 5 jours selon périmètre ; exiger un rapport avec criticité,
   preuves de concept et remédiations.
5. Corriger les vulnérabilités critiques/élevées, demander un **re-test**, puis
   seulement ouvrir commercialement.

---

## 15. Dépannage rapide

| Symptôme | Piste |
| --- | --- |
| `/sante` répond 503 | Vérifier `DATABASE_URL` dans Render (endpoint pooler Neon, `?sslmode=require`) et l'état du projet Neon. |
| Build Render échoue | Vérifier les logs (`pip install -r requirements.txt`) et `PYTHON_VERSION=3.12.7`. |
| `SECRET_KEY est obligatoire` | Renseigner `SECRET_KEY` dans Render (ou laisser `generateValue: true`). |
| E-mails non envoyés | Vérifier Brevo : domaine authentifié, `SMTP_USER`/`SMTP_PASSWORD`, port **2525**, `SMTP_STARTTLS=1`, `SMTP_SSL=0` ; consulter **Transactional → Logs** et les logs Render. |
| E-mails en spam | Vérifier SPF unique, DKIM et DMARC dans Cloudflare ; tester avec `test-email`. |
| Domaine Render en attente | Vérifier les CNAME `@` et `www` → `faktupro.onrender.com` (proxy Cloudflare orange activé, ou DNS only) et le mode TLS **Full (strict)**. |
| IP enregistrée = `10.x` / `104.23.x` / `172.70.x` | `PROXY_COUNT` incorrect : mettre `3` avec Cloudflare proxy orange + Render, `1` en DNS only. |
| Premier chargement lent | Render Free en veille : cold start normal (30–60 s). |
| 2FA perdue | Utiliser un code de secours ; sinon reprendre la main en base après sauvegarde, ou recréer un compte plateforme dédié avec `create-platform-admin`. |
| Tests PostgreSQL | Toujours sur une branche/base Neon de test (`FAKTUPRO_TEST_DATABASE_URL`), jamais la production. |
| Restauration | Tester sur une branche Neon de test avant toute restauration production. |
