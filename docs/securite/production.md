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
  avec contrôle d'intégrité SQLite et format propriétaire `FPBK1`.
- **Secrets 2FA** : chiffrés avec Fernet (AES) et clé dérivée de `ENCRYPTION_KEY`/`SECRET_KEY`.
- **Codes de secours** : hachés SHA-256, jamais stockés en clair.
- **Mots de passe** : hachés scrypt avec sel aléatoire.
- **Base SQLite** : chiffrer le volume/disque au niveau infrastructure
  (chiffrement de disque du fournisseur cloud, LUKS, BitLocker) et restreindre
  les permissions du fichier `faktupro.sqlite`. Pour un chiffrement applicatif
  de la base entière, migrer vers PostgreSQL avec chiffrement au repos fourni
  par l'hébergeur (voir section 4).

## 3. Sauvegardes et restauration

Les sauvegardes sont créées automatiquement en arrière-plan toutes les
`AUTO_BACKUP_HOURS` heures (24 par défaut) dans `BACKUP_DIR` (par défaut
`<dossier de la base>/backups`). `BACKUP_KEEP` fixe le nombre de sauvegardes
conservées (14 par défaut). Elles utilisent l'API `sqlite3.backup()`, donc
fonctionnent serveur en marche (WAL inclus).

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

## 4. PostgreSQL (Lot 3)

Le schéma cible est fourni dans `faktupro/schema_postgres.sql` et le script de
migration dans `tools/migrate_sqlite_to_postgres.py` (dépendances :
`requirements-postgres.txt`). La migration copie toutes les tables dans l'ordre
des clés étrangères et réaligne les séquences.

> **Statut** : l'adaptateur d'exécution PostgreSQL n'est pas encore branché dans
> `db.py` (le runtime actuel reste SQLite). La bascule complète nécessite une
> instance PostgreSQL de test pour valider les requêtes, les fonctions de date
> (`datetime('now')`, `julianday`) et les sauvegardes. Utiliser PostgreSQL comme
> cible d'hébergement managé avec chiffrement au repos activé, sauvegardes
> automatiques chiffrées et accès privé (VPC/SSL obligatoire).

Procédure de bascule prévue :

1. Provisionner PostgreSQL managé (SSL requis, chiffrement au repos, sauvegardes
   automatiques, utilisateur dédié à privilèges limités).
2. Exécuter le script de migration sur une copie de la base SQLite.
3. Adapter `faktupro/db.py` (ou introduire un adaptateur `psycopg`) et rejouer
   toute la suite de tests sur PostgreSQL.
4. Comparer les volumes et contrôles d'intégrité, puis basculer le trafic.

## 5. Stockage S3 privé (Lot 3)

Par défaut, les logos sont stockés dans `instance/branding/company_<id>/`.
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

## 6. WAF, TLS et Cloudflare (Lot 3)

Voir `docs/securite/cloudflare-waf.md` et `deploy/nginx.conf.example`.
Points clés : proxy Cloudflare actif, TLS Full (strict), HSTS, WAF managé OWASP,
rate limiting, origine restreinte aux IP Cloudflare, `PROXY_COUNT=1`,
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
- [ ] HTTPS + HSTS via Cloudflare/Nginx, origine restreinte.
- [ ] `SMTP_*` configurés et testés (vérification e-mail, reset, invitations).
- [ ] `REQUIRE_SUPERADMIN_2FA=1` ; `REQUIRE_ADMIN_2FA=1` après période d'accompagnement.
- [ ] Disque persistant pour la base, les logos et les sauvegardes.
- [ ] Sauvegardes chiffrées automatiques + copie hors site + restauration testée.
- [ ] `SENTRY_DSN` et/ou `ALERT_WEBHOOK_URL` configurés, `/sante` supervisé.
- [ ] `pip-audit` vert, Dependabot actif.
- [ ] WAF Cloudflare et règles de débit actives.
- [ ] Documents légaux complétés et validés.
- [ ] Test d'intrusion externe réalisé et vulnérabilités critiques corrigées.
