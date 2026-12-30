# Guide de sécurité et de production — FaktuPro

Ce guide complète le `README.md` pour le durcissement, la sauvegarde, la
supervision et la migration progressive vers PostgreSQL / S3 / Cloudflare.

## 1. Variables sensibles

| Variable | Rôle | Remarque |
| --- | --- | --- |
| `SECRET_KEY` | Signature des cookies de session | Obligatoire en production ; ne jamais changer sans invalider les sessions |
| `ENCRYPTION_KEY` | Chiffrement des secrets TOTP au repos | Si absente, dérivée de `SECRET_KEY` ; à définir séparément en production |
| `BACKUP_ENCRYPTION_KEY` | Chiffrement AES-GCM des sauvegardes | **Conserver hors du serveur** : sans elle, les sauvegardes sont irrécupérables |
| `SENTRY_DSN` | Supervision des erreurs | Désactiver l'envoi de données personnelles (`send_default_pii=False`) |
| `ALERT_WEBHOOK_URL` | Alertes (Slack/Teams/webhook) | Utilisé pour les erreurs 500 et échecs de sauvegarde |
| `SMTP_PASSWORD`, clés de paiement | Intégrations | Fournies via le gestionnaire de secrets de l'hébergeur |

Générer les clés :

```bash
python -c "import secrets; print(secrets.token_hex(32))"
```

## 2. Chiffrement au repos

- **Sauvegardes** : chiffrées en AES-256-GCM avant écriture disque (`faktupro/backups.py`),
  avec contrôle d'intégrité SQLite ou validation du dump logique PostgreSQL, format
  propriétaire `FPBK1`.
- **Secrets 2FA** : chiffrés avec Fernet (AES) et clé dérivée de `ENCRYPTION_KEY`/`SECRET_KEY`.
- **Codes de secours** : hachés SHA-256, jamais stockés en clair.
- **Mots de passe** : hachés scrypt avec sel aléatoire.
- **Base de données** : PostgreSQL managé (Neon, Render Postgres…) avec SSL obligatoire
  (`?sslmode=require`) et chiffrement au repos fourni par l'hébergeur. En SQLite
  (développement), chiffrer le volume/disque au niveau infrastructure
  (LUKS, BitLocker, chiffrement du fournisseur) et restreindre les permissions du
  fichier `faktupro.sqlite`.
- **Logos** : avec `STORAGE_BACKEND=db` (recommandé sur Render Free sans disque), les
  fichiers sont stockés dans la table PostgreSQL `branding_files`, donc chiffrés au repos
  par l'hébergeur et sauvegardés avec la base.

## 3. Sauvegardes et restauration

En **SQLite**, les sauvegardes sont créées automatiquement en arrière-plan toutes
les `AUTO_BACKUP_HOURS` heures (24 par défaut) dans `BACKUP_DIR` (par défaut
`<dossier de la base>/backups`). `BACKUP_KEEP` fixe le nombre de sauvegardes
conservées (14 par défaut). Elles utilisent l'API `sqlite3.backup()`, donc
fonctionnent serveur en marche (WAL inclus).

En **PostgreSQL** (`DATABASE_URL` renseignée), `create_backup()` produit un dump
logique JSON de toutes les tables (y compris `branding_files`), le valide, puis
l'écrit chiffré AES-256-GCM. La restauration remplace les données dans une
transaction et réaligne les séquences `BIGSERIAL`. Sur **Render Free** (disque
éphémère), laissez `AUTO_BACKUP_ENABLED=0` : utilisez les snapshots/restauration
Neon et lancez `backup-create` depuis un poste local pour conserver une copie
hors site.

Commandes :

```bash
flask --app app backup-create          # sauvegarde immédiate
flask --app app backup-auto            # sauvegarde si l'intervalle est atteint (cron)
flask --app app backup-list            # liste les sauvegardes
flask --app app backup-verify <fichier> # déchiffre et contrôle l'intégrité
flask --app app backup-restore <fichier> --yes  # restauration atomique
```

Planification externe recommandée (en complément du déclenchement applicatif) :

```cron
# Toutes les heures : crée une sauvegarde si nécessaire
0 * * * * cd /app && flask --app app backup-auto >> /var/log/faktupro-backup.log 2>&1
```

**Restauration testée** : la suite `tests/test_security.py` crée une sauvegarde,
altère la base, restaure et vérifie les données. En production, réaliser un
exercice de restauration trimestriel sur un environnement isolé et conserver
`BACKUP_ENCRYPTION_KEY` dans un coffre-fort de secrets distinct.

Copier également les sauvegardes hors du serveur (stockage objet chiffré,
rétention séparée) : une sauvegarde sur le même disque ne protège pas d'une
perte de l'hébergeur.

## 4. PostgreSQL (double moteur actif)

Le runtime supporte **SQLite** (si `DATABASE_URL` est vide) ou **PostgreSQL** (dès que
`DATABASE_URL` est renseignée, via `psycopg[binary]`). Le schéma
`faktupro/schema_postgres.sql` est appliqué automatiquement au démarrage (verrou
consultatif pour éviter les courses entre workers Gunicorn). L'adaptateur
`faktupro/db.py` traduit à la volée le dialecte SQLite utilisé par l'application
(`?` → `%s`, `datetime('now')`, `julianday`, `INSERT OR IGNORE`, `LIKE` → `ILIKE`,
`COLLATE NOCASE`, `ROUND`, `lastrowid` via `RETURNING id`) et le pooler Neon est
supporté (`prepare_threshold=None`).

Tests d'intégration (sur une **branche/base Neon de test dédiée** — le schéma est
réinitialisé à chaque test) :

```bash
# définir FAKTUPRO_TEST_DATABASE_URL avec le DSN de la branche de test
python tools/run_postgres_tests.py
```

Migration d'une base SQLite existante vers PostgreSQL :

```bash
python tools/migrate_sqlite_to_postgres.py \
  --sqlite instance/faktupro.sqlite \
  --dsn "postgresql://user:pass@host/db?sslmode=require"
```

Puis renseigner `DATABASE_URL` (Neon pooler, `?sslmode=require`) dans l'hébergeur.
Sauvegardes : snapshots/restauration Neon + `flask --app app backup-create`
(dump logique chiffré, voir section 3).

## 5. Stockage des logos (`local`, `db` ou S3 privé)

Par défaut, les logos sont stockés dans `instance/branding/company_<id>/` (backend
`local`, nécessite un disque persistant). Sur **Render Free** (disque éphémère),
utilisez `STORAGE_BACKEND=db` : les logos sont stockés dans la table PostgreSQL
`branding_files` et suivent les sauvegardes de la base.

Pour activer S3 :

```env
STORAGE_BACKEND=s3
S3_BUCKET=faktupro-private
S3_REGION=eu-west-1
S3_ENDPOINT_URL=
S3_ACCESS_KEY_ID=...
S3_SECRET_ACCESS_KEY=...
S3_PREFIX=branding
S3_SERVER_SIDE_ENCRYPTION=AES256
```

Installer `requirements-s3.txt` (`boto3`). Le bucket doit avoir :
- **Block Public Access** activé et aucune ACL publique ;
- chiffrement au repos activé (SSE-S3 ou SSE-KMS) ;
- une politique IAM minimale (`s3:PutObject`, `s3:GetObject`, `s3:DeleteObject`
  limités au préfixe `branding/company_*`) ;
- un accès réseau privé (VPC endpoint ou IP restriction).

Les logos restent servis par l'application via `/branding/logo` après contrôle
d'authentification et d'appartenance à l'entreprise ; aucune URL publique
permanente n'est exposée.

## 6. TLS, DNS et Cloudflare

Voir `docs/securite/cloudflare-waf.md` et `deploy/nginx.conf.example`.
Sur la stack gratuite retenue (Render Free + Neon + Cloudflare), les CNAME
`@` et `www` → `faktupro.onrender.com` sont en **proxy activé** (nuage orange) avec
TLS **Full (strict)** : Cloudflare fournit le certificat edge et protège l'origine
(WAF, rate limiting, DDoS), Render fournit le certificat d'origine. L'application
retrouve l'IP réelle du client avec `PROXY_COUNT=3` (client → Cloudflare → proxy
Render → routeur interne → application) ; `2` renvoie l'IP edge Cloudflare et `1`
une IP interne Render. En **DNS only** (nuage gris, Render seul), utiliser
`PROXY_COUNT=1`. Points clés : TLS Full (strict), HSTS, WAF managé OWASP, rate limiting,
supervision de `/sante` et des webhooks de paiement.

## 7. Supervision et alertes

- Sonde de santé : `GET /sante` → `{"status":"ok","database":"ok"}` (503 si base indisponible).
- Erreurs applicatives : Sentry si `SENTRY_DSN` est défini (données personnelles désactivées).
- Alertes : `ALERT_WEBHOOK_URL` reçoit un JSON `{"text": "..."}` sur erreur 500
  non gérée et sur échec de sauvegarde automatique.
- Journal d'audit par entreprise : `/admin/journal`, export CSV
  `/admin/journal/export.csv` (protégé par rôle admin, neutralisation des formules CSV).
- Recommandations : alerte externe sur `/sante`, supervision des certificats TLS,
  revue mensuelle des dépendances (`pip-audit`) et des accès administrateurs.

## 8. Test d'intrusion

Voir `docs/securite/pentest-checklist.md`. Un test externe par un prestataire
indépendant reste **à réaliser avant commercialisation** ; il ne peut pas être
exécuté depuis l'environnement de développement local.

## 9. Documents légaux

Les pages `/conditions-utilisation`, `/confidentialite` et `/dpa` contiennent
des **modèles** à compléter (identité de l'éditeur, contact, juridiction,
sous-traitants) et à faire valider par un juriste. Mettre à jour les mentions
dans `faktupro/templates/legal/` avant mise en production.

## 10. Checklist de mise en production

- [ ] `APP_ENV=production`, `SECRET_KEY`, `ENCRYPTION_KEY`, `BACKUP_ENCRYPTION_KEY` définis.
- [ ] `DATABASE_URL` PostgreSQL (Neon) avec `sslmode=require` ; `STORAGE_BACKEND=db` si pas de disque persistant.
- [ ] HTTPS + HSTS (Render ou Cloudflare/Nginx), `PROXY_COUNT` adapté (`0` en dev, `1` pour Render seul / DNS only, `3` pour Cloudflare proxy orange + Render).
- [ ] `SMTP_*` configurés et testés (Brevo `smtp-relay.brevo.com:2525`, STARTTLS=1, SSL=0 sur Render Free).
- [ ] `REQUIRE_SUPERADMIN_2FA=1` ; `REQUIRE_ADMIN_2FA=1` après période d'accompagnement.
- [ ] Sauvegardes : snapshots/restauration Neon + dump chiffré hors site (`backup-create`) + restauration testée.
- [ ] `SENTRY_DSN` et/ou `ALERT_WEBHOOK_URL` configurés, `/sante` supervisé.
- [ ] `pip-audit` vert, Dependabot actif.
- [ ] WAF Cloudflare et règles de débit actives (si proxy orange) ou limitation applicative vérifiée.
- [ ] Documents légaux complétés et validés.
- [ ] Test d'intrusion externe réalisé et vulnérabilités critiques corrigées.
