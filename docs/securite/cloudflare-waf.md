# WAF et protection périmétrique — Cloudflare

Ce guide décrit la configuration cible de Cloudflare devant FaktuPro. Les règles
doivent être créées dans le tableau de bord Cloudflare (zone `faktupro.africa`)
ou via l'API Terraform/Cloudflare. La validation en conditions réelles nécessite
un domaine et un compte Cloudflare (étape externe).

## 1. DNS et TLS

1. Enregistrement `A`/`AAAA` vers l'origine, proxy **activé** (nuage orange).
2. SSL/TLS : mode **Full (strict)** avec certificat d'origine Cloudflare ou
   Let's Encrypt sur Nginx.
3. Activer **Always Use HTTPS**, **Automatic HTTPS Rewrites** et **HSTS**
   (`max-age=31536000; includeSubDomains; preload` après vérification).
4. Minimum TLS 1.2, TLS 1.3 activé.
5. Bloquer l'accès direct à l'origine (pare-feu cloud : n'autoriser que les
   plages d'IP Cloudflare publiées sur `https://www.cloudflare.com/ips/`).

## 2. Application FaktuPro derrière le proxy

- `APP_ENV=production`
- `PROXY_COUNT=1` avec Cloudflare + Nginx (Nginx réécrit `X-Forwarded-For` avec l'IP réelle) ; `PROXY_COUNT=3` avec Cloudflare proxy orange + Render (chaîne Cloudflare → proxy Render → routeur interne)
- `APP_URL=https://faktupro.africa`
- `SECRET_KEY`, `ENCRYPTION_KEY`, `BACKUP_ENCRYPTION_KEY` : valeurs aléatoires
  longues, stockées dans le gestionnaire de secrets de l'hébergeur, jamais dans Git.
- Le rate limiting applicatif (connexion, inscription, 2FA) reste actif ; Nginx
  ajoute une limite de débit (voir `deploy/nginx.conf.example`).

## 3. WAF géré et règles personnalisées

- Activer les **Managed Rules** Cloudflare (OWASP Core Ruleset) en mode blocage
  après une période d'observation.
- Activer **Bot Fight Mode** ou **Super Bot Fight Mode** (bloquer les bots
  manifestement automatisés, autoriser les webhooks de paiement vérifiés).
- Règles personnalisées recommandées :
  - Bloquer les méthodes HTTP autres que `GET`, `POST`, `HEAD` vers l'application
    (les webhooks utilisent `POST`).
  - Bloquer les chemins sensibles : `/\.env`, `/\.git`, `/instance/`, `*.sqlite`,
    `*.sql`, `*.fpbackup`.
  - Défier (Managed Challenge) les requêtes `POST /inscription` et
    `POST /login` provenant de pays ou d'ASN à risque, sans bloquer les clients
    légitimes (liste blanche des pays cibles).
  - Rate limiting Cloudflare (complémentaire) :
    - `POST /login` : 10 requêtes / minute / IP ;
    - `POST /inscription` : 5 requêtes / 10 minutes / IP ;
    - `POST /login/2fa` : 10 requêtes / minute / IP ;
    - `POST /abonnement/webhook/*` : 60 requêtes / minute / IP (les signatures
      HMAC sont vérifiées côté application).
  - Bloquer les user-agents vides ou connus comme scanners sur `/login` et
    `/inscription`.
- Activer **Cloudflare Turnstile** (optionnel) sur l'inscription si le trafic
  frauduleux persiste ; le honeypot et la limitation applicative sont déjà en place.

## 4. Journalisation et alertes

- Activer **Security Events** et les notifications (e-mail/webhook) sur les pics
  de blocage WAF, les défis et les erreurs 5xx.
- Exporter les logs vers un SIEM si disponible (rétention 30 jours minimum).
- Surveiller `/sante` depuis un service externe (UptimeRobot, Better Stack…).
- Configurer `ALERT_WEBHOOK_URL` et/ou `SENTRY_DSN` dans FaktuPro.

## 5. Webhooks de paiement

- Les routes `/abonnement/webhook/<provider>` sont exemptées de CSRF mais
  vérifient la signature du fournisseur (`FLUTTERWAVE_WEBHOOK_HASH`,
  `PAYSTACK_SECRET_KEY`, `CINETPAY_*`).
- Ne jamais mettre ces routes derrière un challenge Turnstile.
- Si Cloudflare bloque un webhook, ajouter une règle de contournement WAF
  limitée au chemin et à l'IP/ASN du fournisseur.

## 6. Checklist de mise en service

- [ ] Domaine pointé, proxy Cloudflare actif, Full (strict) validé.
- [ ] Origine inaccessible en direct (pare-feu).
- [ ] Managed Rules en mode blocage, règles personnalisées testées.
- [ ] Rate limiting vérifié sur `/login`, `/inscription`, `/login/2fa`.
- [ ] `/sante` supervisé, alertes e-mail/webhook reçues.
- [ ] Webhooks de paiement testés (signature valide/invalide).
- [ ] Sauvegardes chiffrées automatiques vérifiées et restauration testée.
