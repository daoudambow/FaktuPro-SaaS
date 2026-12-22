# Guide pas-à-pas — mise en production de FaktuPro

Ce guide part du principe que l'adresse professionnelle **`contact@watextelecom.com`**
est déjà créée et fonctionne pour recevoir/envoyer des e-mails. Il détaille chaque
étape, dans l'ordre, avec les commandes et les valeurs à saisir.

> **Principe d'or** : ne jamais mettre de mot de passe, clé API ou secret dans Git
> ni dans un message. Tout va dans le gestionnaire de secrets de l'hébergeur et dans
> un coffre-fort de mots de passe (Bitwarden, 1Password, KeePass…).

---

## 0. Ordre recommandé

1. Choisir l'URL publique (sous-domaine ou domaine dédié).
2. Obtenir les accès SMTP de `contact@watextelecom.com` et configurer SPF/DKIM/DMARC.
3. Générer et conserver les 3 clés secrètes.
4. Déployer sur un hébergement avec disque persistant (Render recommandé).
5. Mettre Cloudflare devant (DNS, HTTPS, WAF).
6. Créer le compte superadmin via `/setup` et activer la 2FA.
7. Vérifier les sauvegardes chiffrées et tester une restauration.
8. (Option) Activer le stockage S3 privé des logos.
9. (Plus tard) Basculer vers PostgreSQL.
10. Ouvrir un compte marchand et brancher les paiements réels.
11. Compléter et faire valider les documents légaux.
12. Configurer la supervision (`/sante`, Sentry/webhook).
13. Faire réaliser le test d'intrusion externe.
14. Recette finale et mise en ligne commerciale.

---

## 1. Choisir l'URL publique

Deux options :

- **Option simple** : `https://faktupro.watextelecom.com`
  (sous-domaine de `watextelecom.com`, rien à acheter).
- **Option marque** : acheter `faktupro.africa` (ou `.com`/`.sn`) et pointer vers
  l'hébergement.

Dans la suite, on utilise `https://faktupro.watextelecom.com` comme exemple.
Remplace par ton URL réelle partout où elle apparaît.

Vérifier que `watextelecom.com` est bien sous ton contrôle :

```powershell
Resolve-DnsName watextelecom.com -Type MX
Resolve-DnsName watextelecom.com -Type NS
```

---

## 2. Configurer l'e-mail `contact@watextelecom.com`

Avoir l'adresse ne suffit pas : l'application a besoin d'un **serveur SMTP** pour
envoyer les e-mails de vérification, réinitialisation, invitations et alertes.

### 2.1 Identifier le fournisseur de messagerie

La commande `Resolve-DnsName watextelecom.com -Type MX` indique le fournisseur :

| MX renvoyé | Fournisseur probable | Serveur SMTP | Port | SSL / STARTTLS |
| --- | --- | --- | --- | --- |
| `aspmx.l.google.com` | Google Workspace | `smtp.gmail.com` | 587 | STARTTLS=1, SSL=0 |
| `*.mail.protection.outlook.com` | Microsoft 365 | `smtp.office365.com` | 587 | STARTTLS=1, SSL=0 |
| `mx*.ovh.net` | OVH | `ssl0.ovh.net` | 465 | SSL=1, STARTTLS=0 |
| `mail.watextelecom.com` | cPanel / hébergement mutualisé | `mail.watextelecom.com` | 465 | SSL=1, STARTTLS=0 |
| `smtp.zoho.com` | Zoho Mail | `smtp.zoho.com` | 587 | STARTTLS=1, SSL=0 |

### 2.2 Créer un mot de passe d'application SMTP

- **Google Workspace** : compte `contact@watextelecom.com` → Sécurité → Validation
  en deux étapes → Mots de passe des applications → créer « FaktuPro SMTP ».
  Utiliser ce mot de passe de 16 caractères, pas le mot de passe du compte.
- **Microsoft 365** : activer SMTP AUTH pour la boîte (centre d'administration
  Exchange → Boîtes aux lettres → SMTP AUTH activé) et créer un mot de passe
  d'application si la MFA est active.
- **OVH / cPanel / Zoho** : créer un mot de passe dédié à l'application (ou utiliser
  le mot de passe de la boîte, stocké uniquement dans le gestionnaire de secrets).

### 2.3 Renseigner les variables d'environnement

Dans l'hébergeur (pas dans Git) :

```env
MAIL_FROM=contact@watextelecom.com
SMTP_HOST=smtp.gmail.com          # adapter selon le tableau ci-dessus
SMTP_PORT=587
SMTP_USER=contact@watextelecom.com
SMTP_PASSWORD=le-mot-de-passe-application
SMTP_STARTTLS=1
SMTP_SSL=0
```

### 2.4 Configurer SPF, DKIM et DMARC (délivrabilité)

Sans ces enregistrements DNS, les e-mails partent souvent en spam.

1. **SPF** — un seul enregistrement TXT sur `watextelecom.com` :
   - Google Workspace : `v=spf1 include:_spf.google.com ~all`
   - Microsoft 365 : `v=spf1 include:spf.protection.outlook.com ~all`
   - OVH : `v=spf1 include:mx.ovh.com ~all`
   - cPanel : utiliser la valeur fournie par l'hébergeur (`include:` du serveur).
2. **DKIM** — récupérer la clé fournie par le fournisseur et créer l'enregistrement
   TXT/CNAME indiqué (ex. `google._domainkey`, `default._domainkey`, `selector1._domainkey`).
3. **DMARC** — créer un TXT `_dmarc.watextelecom.com` :
   `v=DMARC1; p=none; rua=mailto:contact@watextelecom.com`
   Passer à `p=quarantine` puis `p=reject` après quelques semaines si tout est propre.

Attendre la propagation DNS (15 min à 24 h), puis tester depuis l'application :
inscription d'un compte de test → l'e-mail de vérification doit arriver dans la boîte
`contact@watextelecom.com` ou une boîte de test.

> Sans SMTP configuré, les e-mails restent dans la table `email_outbox` (pratique en
> développement, inutilisable en production).

---

## 3. Générer et conserver les secrets

Exécuter trois fois (une clé différente à chaque fois) :

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

Créer dans un coffre-fort de mots de passe :

| Variable | Rôle | Attention |
| --- | --- | --- |
| `SECRET_KEY` | Signature des cookies de session | La changer déconnecte tout le monde |
| `ENCRYPTION_KEY` | Chiffrement des secrets 2FA au repos | La changer rend les 2FA existantes illisibles |
| `BACKUP_ENCRYPTION_KEY` | Chiffrement AES-256-GCM des sauvegardes | **Sans elle, les sauvegardes sont irrécupérables** |

Copier aussi ces valeurs dans les variables d'environnement de l'hébergeur.
Ne jamais les committer.

---

## 4. Déployer l'application

### Option A — Render (recommandé pour démarrer)

1. Pousser le dépôt sur un dépôt **GitHub privé**.
2. Render → **New** → **Blueprint** → sélectionner le dépôt : `render.yaml` est détecté.
3. Vérifier le service web et le **disque persistant** monté sur `/app/instance`
   (1 Go minimum : base SQLite, logos, sauvegardes).
4. Dans **Environment**, saisir :

```env
APP_ENV=production
SECRET_KEY=<clé-1>
ENCRYPTION_KEY=<clé-2>
BACKUP_ENCRYPTION_KEY=<clé-3>
APP_URL=https://faktupro.watextelecom.com
DATABASE_PATH=/app/instance/faktupro.sqlite
PROXY_COUNT=1
SESSION_IDLE_MINUTES=120
REQUIRE_SUPERADMIN_2FA=1
REQUIRE_ADMIN_2FA=0
AUTO_BACKUP_ENABLED=1
AUTO_BACKUP_HOURS=24
BACKUP_KEEP=14
MAIL_FROM=contact@watextelecom.com
SMTP_HOST=...
SMTP_PORT=587
SMTP_USER=contact@watextelecom.com
SMTP_PASSWORD=...
SMTP_STARTTLS=1
SMTP_SSL=0
PAYMENT_PROVIDER=manual
STORAGE_BACKEND=local
SENTRY_DSN=
ALERT_WEBHOOK_URL=
```

5. Déployer, puis ouvrir `https://<service>.onrender.com/sante` : la réponse doit être
   `{"status":"ok","database":"ok"}`.
6. **Custom Domain** → ajouter `faktupro.watextelecom.com` (Render fournit la cible
   DNS à créer dans Cloudflare, étape 5).

### Option B — VPS Linux (Ubuntu 24.04) avec Docker/Nginx

```bash
sudo apt update && sudo apt install -y python3-venv python3-pip nginx git
sudo mkdir -p /app && sudo chown $USER:$USER /app
git clone <dépôt-privé> /app/faktupro
cd /app/faktupro
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env && nano .env   # renseigner les variables de la section 4A
mkdir -p /app/faktupro/instance
.venv/bin/flask --app app init-db
```

Service systemd `/etc/systemd/system/faktupro.service` :

```ini
[Unit]
Description=FaktuPro
After=network.target

[Service]
User=www-data
WorkingDirectory=/app/faktupro
EnvironmentFile=/app/faktupro/.env
ExecStart=/app/faktupro/.venv/bin/gunicorn --workers 2 --bind 127.0.0.1:8000 wsgi:app
Restart=always

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl daemon-reload && sudo systemctl enable --now faktupro
```

Installer ensuite `deploy/nginx.conf.example` dans `/etc/nginx/sites-available/faktupro`
(adapter `server_name` et certificats), puis `nginx -t && systemctl reload nginx`.
Le dossier `/app/faktupro/instance` doit être sauvegardé (disque persistant ou snapshot
du VPS).

---

## 5. Cloudflare : DNS, HTTPS et WAF

1. Créer un compte Cloudflare → **Add a site** → `watextelecom.com`.
2. Chez le registrar, remplacer les nameservers par les deux fournis par Cloudflare.
3. DNS → ajouter l'enregistrement pour `faktupro` :
   - Render : `CNAME` `faktupro` → la cible fournie par Render, proxy **activé** (nuage orange).
   - VPS : `A` `faktupro` → IP du serveur, proxy **activé**.
4. SSL/TLS → **Full (strict)** (attendre que le certificat Render ou le certificat
   d'origine Cloudflare soit actif). Activer **Always Use HTTPS** et **HSTS**.
5. Minimum TLS 1.2, TLS 1.3 activé.
6. **WAF** : activer les Managed Rules (OWASP), Bot Fight Mode.
7. Règles personnalisées : bloquer `/.env`, `/.git`, `/instance/`, `*.sqlite`, `*.sql`,
   `*.fpbackup` ; rate limiting sur `/login`, `/login/2fa`, `/inscription`.
8. VPS uniquement : autoriser le port 443 **uniquement aux IP Cloudflare** dans le
   pare-feu du fournisseur, et utiliser `deploy/nginx.conf.example` qui restaure l'IP
   réelle (`CF-Connecting-IP` + `PROXY_COUNT=1`).
9. Ne jamais mettre `/abonnement/webhook/*` derrière un challenge Turnstile.
10. Détail complet : `docs/securite/cloudflare-waf.md`.

Vérifier : `https://faktupro.watextelecom.com/sante` répond `ok`, le cadenas HTTPS est
présent, et une requête directe à l'origine (si VPS) est refusée.

---

## 6. Première connexion et sécurisation du compte

1. Ouvrir `https://faktupro.watextelecom.com/setup`.
2. Créer le compte superadmin (nom, e-mail, mot de passe 12+ caractères, entreprise).
3. Aller sur **Sécurité du compte** (`/profil/securite`) → activer la 2FA →
   scanner le QR code → confirmer avec un code à 6 chiffres.
4. **Télécharger/imprimer les 8 codes de secours** et les ranger hors ligne.
5. Vérifier que le compte a bien l'e-mail marqué « Vérifiée » (le compte `/setup` est
   vérifié automatiquement).
6. Se déconnecter puis se reconnecter pour tester la 2FA.

---

## 7. Sauvegardes chiffrées, restauration et hors site

Les sauvegardes sont créées automatiquement toutes les 24 h dans
`<dossier-base>/backups` (ou `BACKUP_DIR`), chiffrées AES-256-GCM et limitées à
`BACKUP_KEEP` fichiers.

Commandes utiles (sur Render : onglet Shell ; sur VPS : dans `/app/faktupro`) :

```bash
flask --app app backup-create
flask --app app backup-list
flask --app app backup-verify instance/backups/faktupro-XXXX.fpbackup
flask --app app backup-restore instance/backups/faktupro-XXXX.fpbackup --yes
```

Cron VPS (en complément du déclenchement applicatif) :

```cron
0 * * * * cd /app/faktupro && /app/faktupro/.venv/bin/flask --app app backup-auto >> /var/log/faktupro-backup.log 2>&1
```

**Restauration testée** : au moins une fois avant l'ouverture, puis tous les 3 mois,
restaurer une sauvegarde sur un environnement de test et vérifier la connexion et les
données. Conserver `BACKUP_ENCRYPTION_KEY` dans le coffre-fort, pas uniquement sur le
serveur.

**Hors site** : copier régulièrement les fichiers `.fpbackup` vers un stockage objet
chiffré (S3/R2) ou un autre serveur. Une sauvegarde sur le même disque ne protège pas
d'une perte de l'hébergeur. Activer aussi les snapshots du disque si disponibles.

---

## 8. Stockage S3 privé des logos (optionnel au début)

Par défaut les logos sont dans `instance/branding/` sur le disque persistant. Pour un
déploiement multi-instances ou plus robuste :

1. Créer un bucket privé (AWS S3, Cloudflare R2 ou Wasabi) :
   `faktupro-private-<aléatoire>`.
2. Activer **Block Public Access** (toutes les options), aucune ACL publique,
   chiffrement par défaut AES-256 ou SSE-KMS.
3. Créer un utilisateur IAM dédié avec cette politique minimale (adapter le nom du
   bucket) :

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Effect": "Allow",
      "Action": ["s3:PutObject", "s3:GetObject", "s3:DeleteObject"],
      "Resource": "arn:aws:s3:::faktupro-private-XXXX/branding/*"
    }
  ]
}
```

4. Installer la dépendance : ajouter `boto3` à l'image (par exemple dans le
   `Dockerfile`, installer aussi `requirements-s3.txt`) ou `pip install -r requirements-s3.txt`.
5. Variables d'environnement :

```env
STORAGE_BACKEND=s3
S3_BUCKET=faktupro-private-XXXX
S3_REGION=eu-west-1
S3_ENDPOINT_URL=            # pour R2 : https://<accountid>.r2.cloudflarestorage.com
S3_ACCESS_KEY_ID=...
S3_SECRET_ACCESS_KEY=...
S3_PREFIX=branding
S3_SERVER_SIDE_ENCRYPTION=AES256
```

6. Tester : Paramètres → uploader un logo → l'afficher dans une facture. Vérifier
   qu'une URL publique directe du bucket renvoie `AccessDenied`. Les logos restent
   servis par `/branding/logo` après authentification.

---

## 9. PostgreSQL (cible de montée en charge)

**État actuel** : l'application tourne sur SQLite (disque persistant). Le schéma cible
`faktupro/schema_postgres.sql` et le script `tools/migrate_sqlite_to_postgres.py` sont
fournis, mais l'adaptateur d'exécution PostgreSQL n'est pas encore branché dans
`db.py`. Pour un lancement initial, SQLite + sauvegardes chiffrées suffit.

Quand tu veux basculer :

1. Créer une instance PostgreSQL managée (Render Postgres, Neon, Supabase, AWS RDS…)
   avec **SSL obligatoire**, **chiffrement au repos**, **sauvegardes automatiques** et
   accès privé si possible.
2. Créer une base `faktupro` et un utilisateur dédié `faktupro_app` (droits limités).
3. Récupérer le DSN `postgresql://faktupro_app:motdepasse@host:5432/faktupro?sslmode=require`
   et le stocker dans le gestionnaire de secrets.
4. Installer `pip install -r requirements-postgres.txt`.
5. Copier la base SQLite et lancer la migration :

```bash
python tools/migrate_sqlite_to_postgres.py \
  --sqlite instance/faktupro.sqlite \
  --dsn "postgresql://faktupro_app:motdepasse@host:5432/faktupro?sslmode=require"
```

6. Me transmettre (ou transmettre à ton développeur) une instance de test : je branche
   l'adaptateur dans `db.py` (placeholders `?` → `%s`, `datetime('now')`, `julianday`,
   `INSERT OR IGNORE`…), je rejoue les 55 tests sur PostgreSQL, puis on bascule
   `DATABASE_URL` et on garde SQLite en secours.

---

## 10. Paiements des abonnements

Pour encaisser réellement (Wave, Orange Money, cartes via agrégateur), choisir un
prestataire supporté : **Flutterwave**, **Paystack** ou **CinetPay** (selon les pays et
moyens de paiement ciblés).

1. Créer un compte marchand et finaliser le **KYC** : RCCM/NINEA, pièce d'identité du
   dirigeant, RIB/IBAN, justificatif d'adresse, site HTTPS avec CGU/confidentialité.
2. Récupérer les clés API (sandbox puis production) et le secret de webhook.
3. Déclarer l'URL de webhook :
   `https://faktupro.watextelecom.com/abonnement/webhook/flutterwave`
   (ou `/paystack`, `/cinetpay`).
4. Variables d'environnement (exemple Flutterwave) :

```env
PAYMENT_PROVIDER=flutterwave
FLUTTERWAVE_SECRET_KEY=...
FLUTTERWAVE_WEBHOOK_HASH=...
```

Pour Paystack : `PAYMENT_PROVIDER=paystack`, `PAYSTACK_SECRET_KEY`, `PAYSTACK_CURRENCY=XOF`.
Pour CinetPay : `PAYMENT_PROVIDER=cinetpay`, `CINETPAY_API_KEY`, `CINETPAY_SITE_ID`,
`CINETPAY_SECRET_KEY`.

5. Tester en sandbox : souscrire Starter/Professional, vérifier la transaction, la
   signature du webhook, le montant, la devise et l'idempotence.
6. En cas de problème, `PAYMENT_PROVIDER=manual` permet de valider les paiements depuis
   `/plateforme` sans rien casser.

Ne jamais écrire les clés dans le code ou dans Git.

---

## 11. Documents légaux

Les pages existent déjà : `/conditions-utilisation`, `/confidentialite`, `/dpa`.

À faire :

1. Remplacer les mentions entre crochets dans
   `faktupro/templates/legal/cgu.html`, `confidentialite.html`, `dpa.html` :
   raison sociale, forme juridique, RCCM/NINEA, adresse, e-mail
   `contact@watextelecom.com`, juridiction, autorité de protection des données,
   registre des sous-traitants (hébergeur, S3, SMTP, paiement, Sentry).
2. Faire relire et valider par un juriste compétent (Sénégal / pays ciblés).
3. Pour le Sénégal, vérifier les obligations de déclaration auprès de la **CDP**
   (Commission de protection des données personnelles) si des données personnelles
   sont traitées.
4. Mettre à jour la date de dernière mise à jour après validation.

---

## 12. Supervision et alertes

1. Vérifier `GET /sante` toutes les 1 à 5 minutes depuis un service externe
   (UptimeRobot, Better Stack, Pingdom…).
2. Optionnel Sentry : créer un projet, copier le DSN dans `SENTRY_DSN`
   (`send_default_pii=False` est déjà configuré).
3. Optionnel webhook : créer un webhook Slack/Teams et renseigner `ALERT_WEBHOOK_URL`
   (alertes sur erreur 500 et échec de sauvegarde).
4. Surveiller l'expiration du certificat TLS et l'espace disque de l'hébergeur.
5. Revue mensuelle : `pip-audit -r requirements.txt` (déjà en CI), revue des comptes
   administrateurs, test de restauration trimestriel.

---

## 13. Test d'intrusion externe

1. Préparer un **environnement de staging** avec des données synthétiques (jamais les
   données clients réelles).
2. Fournir au prestataire la checklist `docs/securite/pentest-checklist.md`, l'URL
   publique, les comptes de test (agent, admin entreprise A, admin entreprise B,
   superadmin avec 2FA et codes de secours de test), les plages horaires autorisées et
   une autorisation écrite de test.
3. Ne jamais communiquer `SECRET_KEY`, `ENCRYPTION_KEY`, `BACKUP_ENCRYPTION_KEY` ni les
   accès base de production.
4. Budget indicatif : 2 à 5 jours selon périmètre ; exiger un rapport avec criticité,
   preuves de concept et remédiations.
5. Corriger les vulnérabilités critiques/élevées, demander un **re-test**, puis
   seulement ouvrir commercialement.

---

## 14. Recette finale avant ouverture

- [ ] `/sante` répond `ok` en HTTPS public.
- [ ] Certificat valide, HSTS actif, accès direct à l'origine bloqué.
- [ ] Compte superadmin créé, 2FA activée, codes de secours conservés hors ligne.
- [ ] Inscription test → e-mail de vérification reçu depuis `contact@watextelecom.com`.
- [ ] Mot de passe oublié → e-mail reçu, réinitialisation OK, anciennes sessions coupées.
- [ ] Création d'entreprise bloquée avant vérification e-mail, puis débloquée après.
- [ ] Facture + paiement + impression testés sur un compte de démo.
- [ ] Sauvegarde chiffrée créée, vérifiée, restaurée sur une copie et copiée hors site.
- [ ] `BACKUP_ENCRYPTION_KEY` conservée hors du serveur.
- [ ] Paiement abonnement testé en sandbox puis en production (ou mode manual assumé).
- [ ] CGU, confidentialité et DPA complétées et validées.
- [ ] `pip-audit` vert, Dependabot actif.
- [ ] Test d'intrusion réalisé, criticité élevée/critique corrigée et re-testée.
- [ ] Superposition des sauvegardes et surveillance `/sante` actives.

---

## 15. Ce que je peux faire pour t'accompagner

- Ajouter une commande `flask --app app test-email --to contact@watextelecom.com`
  pour tester le SMTP en une commande.
- Préparer un fichier `.env.production` prêt à copier dans l'hébergeur (sans secrets).
- Brancher l'adaptateur PostgreSQL et valider les tests sur une instance de test.
- Ajouter l'envoi hors site des sauvegardes chiffrées vers S3/R2.
- T'aider à remplir les mentions légales (hors validation juridique finale).
