# Alpheo — Documentation pour Claude Code

Outil de veille d'offres d'emploi automatisé.
Scan les alertes LinkedIn et les offres envoyées par des cabinets de recrutement (Vivid Resourcing, G2 Recruitment, BlueBirds, Movemeon) par email, score chaque offre avec Claude en deux passes (P1 batch + P2 individuel), enrichit les meilleures via RapidAPI, exporte dans Google Sheets.

## Architecture

```
Alpheo/
├── main.py                    # Orchestrateur — point d'entrée unique
├── requirements.txt
├── .env                       # Clés API (ne pas committer)
├── credentials.json           # OAuth Google (ne pas committer)
├── token.json                 # Token OAuth généré automatiquement (ne pas committer)
├── logs/                      # Un fichier .log par exécution (gitignored) — cf. src/run_log.py
├── cv/                        # Tout ce qui décrit le candidat (gitignoré, sur Drive) :
│   ├── profile.yaml           #   profil + critères de scoring (éditable sans toucher au code)
│   ├── profile_memo.md        #   mémo de parcours détaillé pour les candidatures
│   ├── veille_prompt.md       #   prompt de la tâche planifiée « Veille emploi hebdomadaire »
│   ├── base/                  # CV de base : Business Systems (défaut) et General Manager (postes de direction)
│   └── generated/             # Un dossier par candidature : AAAA-MM-JJ Entreprise/CV - Leonard Maguin.pdf (+ .docx)
├── calls/                     # Enregistrements d'appels et transcriptions (gitignored)
├── backups/                   # Sauvegardes datées AAAA-MM-JJ/ (gitignoré)
├── tools/
│   └── transcribe.py          # Transcription locale d'un appel (faster-whisper) → calls/xxx.txt
└── src/
    ├── gmail_collector.py     # Lecture des alertes LinkedIn depuis Gmail
    ├── agency_emails.py       # Offres des emails de cabinets (AGENCY_SENDERS), extraites par Claude Haiku
    ├── veille_sheet.py        # Offres de l'onglet « Veille emploi hebdomadaire » (tâche planifiée Claude, web hors LinkedIn)
    ├── scorer.py              # Scoring deux passes via Claude API (Haiku)
    ├── job_api.py             # Enrichissement RapidAPI (Jobs API by Patrick) + cache Sheets
    ├── sheets_output.py       # Export Google Sheets
    ├── question_answerer.py   # Réponses aux questions Q1/Q2/Q3 (--answer-questions), même modèle que la P2
    ├── claude_usage.py        # Dépense API Claude par modèle (--claude-usage), Admin API en HTTP direct
    └── _fantastic_jobs_api.py # Archive Fantastic.Jobs (quota épuisé, gardé pour référence)
```

**Fichiers personnels sur Google Drive (depuis 2026-12-24)** : `cv/` (CV, `profile.yaml`, `profile_memo.md`), `backups/` et `calls/` sont des jonctions Windows vers `H:\Mon Drive\Alpheo\` (Drive du compte Gmail personnel, jamais le Drive Alphalyr `G:`). Drive les sauvegarde ; le code y accède par les chemins habituels. Sur un nouveau PC : `cmd /c mklink /J cv "H:\Mon Drive\Alpheo\cv"` (idem backups, calls). `.env`, `credentials.json`, `token.json` restent hors Drive.

## Flux de données

```
Gmail (alertes LinkedIn) → parse texte brut → JobOffer[]
Gmail (emails de cabinets) → extraction Claude Haiku → JobOffer[] (description incluse)
Onglet « Veille emploi hebdomadaire » (tâche planifiée Claude) → JobOffer[] (description incluse)
  → Filtre : exclut les offres déjà dans le Sheets (par ID LinkedIn, onglets Offres + Doublons)
  → Filtre : republications (même titre + entreprise, autre ID) → onglet Doublons, non scorées
  → Passe 1 (P1) : scoring batch Claude (1 appel pour toutes les offres) → score P1
  → Filtre : offres score P1 >= 5 → enrichissement RapidAPI (description complète) — sauf offres de cabinets, déjà décrites
  → Passe 2 (P2) : scoring individuel Claude (1 appel/offre, 5 workers) → analyse complète
  → Google Sheets (toutes les offres, rejetées incluses avec Go P2? = NO GO)
```

## Commandes disponibles

### Commande principale — scan complet

```powershell
# Depuis le dossier Alpheo/, toujours préfixer avec :
$env:PYTHONIOENCODING="utf-8"

# Scan standard (dernières 24h)
python main.py

# Rattrapage sur N jours
python main.py --days 60

# Fenêtre glissante : J-15 à J-8
python main.py --from-day 8 --days 7

# Sans enrichissement API (plus rapide, économise crédits RapidAPI)
python main.py --no-enrich

# Limiter les appels API réels (le cache Sheets est toujours utilisé)
python main.py --enrich-limit 3

# Cache uniquement, 0 appel API réel
python main.py --enrich-limit 0

# Sauvegarder aussi en JSON
python main.py --output-json results.json

# Alertes LinkedIn uniquement, sans les emails des cabinets
python main.py --no-agency-emails

# Sans l'onglet de veille web (lu par défaut à chaque scan)
python main.py --no-veille

# Emails des cabinets uniquement (LinkedIn déjà scanné, veille non lue)
python main.py --only-agency-emails

# Rattrapage 6 mois : toutes les offres vont dans le Sheets, seules celles des 30 derniers jours sont scorées
python main.py --only-agency-emails --days 180 --score-days 30
```

`--score-days N` (valable aussi pour LinkedIn) : les offres dont la Date offre est antérieure à J-N sont écrites sans P1 ni P2, `Go P2? = ARCHIVE` et Résumé P1 explicatif — base d'offres pour l'analyse. `--rescore-p1` ignore les lignes ARCHIVE ; `--rescore-p2` aussi (pas de Score P1).

La commande principale skip automatiquement les offres déjà dans le Sheets (par ID LinkedIn) — P1 et P2 ne tournent que sur les nouvelles offres.

---

### Scorer en P1 les lignes sans Date P1 (depuis le Sheets, sans Gmail)

```powershell
python main.py --rescore-p1
```

**Quand l'utiliser :** après avoir nettoyé des lignes manuellement dans le Sheets (ex : effacer Date P1 / Score P1 / Résumé P1 pour forcer un re-scoring), ou après une correction du prompt P1.

- Lit toutes les lignes dont la colonne **Date P1** est vide
- Relance le scoring P1 sur ces lignes (titre + entreprise + localisation)
- Met à jour : Date P1, Score P1, Résumé P1, Go P2?
- Ne touche pas : Date ajout, ID LinkedIn, Date offre, colonnes manuelles

---

### Scorer en P2 les lignes sans Date P2 (depuis le Sheets, sans Gmail)

```powershell
# Toutes les lignes GO sans P2 (score P1 >= 5 par défaut, même seuil que le scan)
python main.py --rescore-p2

# Avec score P1 minimum personnalisé
python main.py --rescore-p2 --rescore-min-score 7

# Rescorer même les lignes qui ont déjà une P2 (après correction du prompt)
python main.py --rescore-p2 --rescore-force --enrich-limit 0

# Après un changement de profil : rescorer les offres sans P2 ou dont la P2 date d'avant le changement
# (implique --rescore-force ; les P2 plus récentes sont gardées — col H, Date P2)
python main.py --rescore-p2 --rescore-p2-before 2026-12-12 --enrich-limit 0

# Rescorer uniquement une offre par son ID LinkedIn (col B du Sheets)
python main.py --rescore-id 4379033220

# Ignorer les offres plus anciennes qu'une date (col C, Date offre)
python main.py --rescore-p2 --rescore-from-date 2026-12-01

# Décompte instantané (mêmes filtres) : nb d'offres, crédits RapidAPI, coût Claude — rien n'est vérifié ni écrit
python main.py --count-only --rescore-min-score 7 --rescore-from-date 2026-12-01

# Vérifier sur LinkedIn que les offres sont encore ouvertes, écrire Statut offre, afficher le décompte — sans enrichir ni scorer
python main.py --check-offer-open --rescore-min-score 5
```

**Quand l'utiliser :** après des erreurs 429 Claude en P2, après correction du prompt P2, ou pour scorer des offres ajoutées sans P2.

- Lit les lignes du Sheets avec Score P1 >= min_score **et Date P2 vide** (sauf avec `--rescore-force` ; avec `--rescore-p2-before D` : Date P2 vide ou antérieure à D), et Date offre >= `--rescore-from-date` si fourni
- Ignore les offres **plus en ligne** : page publique LinkedIn (`check_linkedin_status()` dans `job_api.py`, gratuite, 0 crédit) — 404 = supprimée, classe `closed-job` = fermée. Statut inconnu (LinkedIn ne répond pas) → offre conservée. Chaque résultat est écrit dans les colonnes AS-AU (`Ouverte` / `Fermée` / `Supprimée`) : une offre fermée ou supprimée n'est plus revérifiée ni rescorée, une offre vue ouverte depuis moins de `OFFER_RECHECK_HOURS` (24 h) n'est pas revérifiée. `--no-online-check` pour sauter la vérification
- Affiche un décompte (offres en cache = 0 crédit, offres à enrichir = 1 crédit chacune, coût Claude estimé). `--count-only` s'arrête là sans vérifier LinkedIn ; `--check-offer-open` vérifie et écrit le statut puis s'arrête (`run_rescore_p2(mode="count" | "check" | "run")`)
- Enrichit via RapidAPI (ou cache), puis lance P2
- Met à jour : Date P2, Score P2, Reco P2, et toutes les colonnes P2
- Ne touche pas : colonnes A-G (P1, Go P2? inclus), colonnes manuelles

---

### Autres commandes

```powershell
# Test sans Gmail (4 offres fictives, sans écriture Sheets)
python main.py --test --no-sheets

# Test pipeline complet sur une seule URL LinkedIn
python main.py --test-one https://www.linkedin.com/jobs/view/4379033220/

# Dépense API Claude par modèle (mois en cours) — nécessite ANTHROPIC_ADMIN_KEY
python main.py --claude-usage
# Solde estimé : montant rechargé moins la dépense depuis la recharge (pas d'API de solde)
python main.py --claude-usage --usage-since 2026-12-01 --credit 20

# Générer les réponses aux questions Q1/Q2/Q3 d'une offre
python main.py --answer-questions 4379033220

# Générer le prompt d'adaptation du CV pour une offre (onglet "Adapt CV")
# Le CV de base à joindre est choisi selon le titre du poste (pick_base_cv)
python main.py --adapt-cv 4379033220

# Transcrire un enregistrement d'appel (local, ~1,7x la durée de l'appel)
python tools/transcribe.py calls/appel.m4a --language en
```

---

## Variables d'environnement (.env)

| Variable | Description |
|----------|-------------|
| `ANTHROPIC_API_KEY` | Clé API Claude (console.anthropic.com) |
| `RAPIDAPI_KEY` | Clé Jobs API by Patrick (rapidapi.com) — 50 crédits/mois |
| `ANTHROPIC_ADMIN_KEY` | Optionnelle — clé Admin API (`sk-ant-admin01-…`, https://platform.claude.com/keys/admin-keys, rôle admin requis) pour `--claude-usage`. Ne peut pas appeler Claude |
| `GOOGLE_SPREADSHEET_ID` | ID du Sheets → `1n5dLkWlhrKI23pz9prjERm_R_wsdhEcq6SJcisSVHjk` |

## Google Sheets

URL : https://docs.google.com/spreadsheets/d/1n5dLkWlhrKI23pz9prjERm_R_wsdhEcq6SJcisSVHjk

### Onglet "Offres" — 47 colonnes

| Col | Nom | Rempli par |
|-----|-----|------------|
| A | Date ajout | Code — date d'insertion |
| B | ID LinkedIn | Code — extrait de l'URL |
| C | Date offre | Code — date de l'email |
| D | Date P1 | Code — date du scoring P1 |
| E | Score P1 /10 | Claude P1 |
| F | Résumé P1 | Claude P1 — raison du score (rejet ou point fort) |
| G | Go P2? | Code — GO si score P1 >= 5 et non rejeté, NO GO sinon |
| H | Date P2 | Code — date du scoring P2 |
| I | Score P2 /10 | Claude P2 |
| J | Reco P2 | Claude P2 — GO / NO GO |
| K | Rôle | Claude P2 — sous-score rôle |
| L | Score Entreprise | Claude P2 — sous-score entreprise |
| M | Lieu | Claude P2 — sous-score localisation |
| N | Score User | **Manuel** |
| O | Reco User | **Manuel** |
| P | Motif User | **Manuel** |
| Q | Statut | **Manuel** — liste déroulante : À postuler / Postulé / Entretien / Offre reçue / Recalé (refus de l'employeur) / Abandonné (je ne poursuis pas, raison dans Motif User). Couleur de ligne selon le statut ; vues filtrées « Mes candidatures » et « À postuler » |
| R | Comm | **Manuel** |
| S | URL | Code |
| T | Titre | Code |
| U | Entreprise | Code — nom de l'entreprise |
| V | Localisation | Code |
| W | Dutch Required? | Claude P2 — mandatory / preferred / vide |
| X | Salaire affiché | Claude P2 — salaire réellement affiché dans le titre ou la description (ni l'alerte email ni RapidAPI ne le fournissent) |
| Y | Salaire estimé | Claude P2 |
| Z | Description entreprise | Claude P2 — résumé 2-3 phrases |
| AA | Résumé | Claude P2 — analyse complète |
| AB | Points forts | Claude P2 |
| AC | Red flags | Claude P2 |
| AD | Taille entreprise | Claude P2 — estimée |
| AE | Secteur | API |
| AF | Séniorité | API |
| AG | Funding / Type | Claude P2 — Série A/B, Bootstrapped, Corporate… |
| AH | Description offre | API — description complète |
| AI | Source | Code — email LinkedIn |
| AJ | Question 1 | **Manuel** |
| AK | Response 1 | Code — généré par `--answer-questions` |
| AL | Question 2 | **Manuel** |
| AM | Response 2 | Code |
| AN | Question 3 | **Manuel** |
| AO | Response 3 | Code |
| AP | Answer Questions | Code — commande CLI à copier-coller |
| AQ | Adapt CV | **Manuel** |
| AR | Adapted CV | Code — lien vers l'onglet Adapt CV (`--adapt-cv`) |
| AS | Statut offre | Code — `Ouverte` / `Fermée` / `Supprimée` sur LinkedIn, écrit par `--check-offer-open` et `--rescore-p2` (vide = jamais vérifiée) |
| AT | Date statut offre | Code — date de la dernière vérification |
| AU | Motif statut offre | Code — motif lisible (ne prend plus de candidatures / page introuvable) |

**Règles importantes :**
- Colonnes A-C : figées après insertion, jamais écrasées
- Colonnes D-G (Date P1 → Go P2?) : écrites à l'insertion puis uniquement par `--rescore-p1` (P1_START_COL) — la P2 n'y écrit jamais (Résumé P1 et Go P2? viennent de `p1_reason` / `p1_go`, pas de `reject_reason` / `hard_reject` que la P2 réécrit)
- Colonnes H+ : écrasées par le scoring P2 (P2_START_COL = "Date P2")
- Colonnes AS-AU (`OFFER_STATUS_COLUMNS`) : écrites uniquement par `mark_offer_status()`, jamais par la P2. Ajoutées à l'en-tête (Offres et Doublons) par `sync_header_columns()` si la feuille ne les a pas encore
- Colonnes manuelles (`MANUAL_COLUMNS`) : jamais écrasées par le code — Score User, Reco User, Motif User, Statut, Comm, Question 1/2/3, Adapt CV
- Dédoublonnage par **ID LinkedIn** (col B) à chaque insertion et avant tout scoring
- Les offres sont triées par score décroissant à l'insertion

### Onglet "Doublons"

Republications d'une offre déjà connue : même titre + même entreprise (normalisés : casse, accents, ponctuation, mentions entre parenthèses et H/F ignorés ; localisation ignorée) mais un autre ID LinkedIn. LinkedIn republie souvent la même offre (autre ville, autre jour, plusieurs alertes).
- **Fenêtre de 90 jours** (`REPUBLICATION_MAX_DAYS`, depuis 2026-12-28) : une offre n'est un doublon que si l'offre la plus récente de même titre + entreprise dans Offres a une Date offre à moins de 90 jours de la sienne (avant ou après, pour les rattrapages d'historique). Au-delà, c'est un nouveau recrutement : elle va dans Offres et est scorée. Date absente d'un côté → doublon
- Colonnes : `Doublon de (ID)` (ID LinkedIn de l'original resté dans Offres) + les mêmes colonnes que Offres
- Rangées au scan **avant la P1** (`split_duplicates()`) : ni Claude ni crédit RapidAPI, cellules P1/P2 vides
- Leurs IDs comptent comme « déjà connus » (`get_sheets_job_state`) : jamais retraitées
- Rattrapage du 2026-12-10 : 871 lignes déplacées depuis Offres (sauvegarde complète : onglet `Backup Offres 2026-12-10`). Une ligne avec une saisie manuelle n'est jamais déplacée, sauf si Motif User contient « doublon »

### Onglet "Cache API" — 3 colonnes

| Col | Nom |
|-----|-----|
| A | enriched_at |
| B | linkedin_url |
| C | api_raw_json |

Évite les re-requêtes à la RapidAPI. Toujours consulté avant tout appel API. Un appel échoué (429, quota) n'est pas mis en cache.

## Profil de scoring (cv/profile.yaml)

Tous les critères sont dans `cv/profile.yaml` — **modifier ce fichier suffit** pour changer le comportement du scoring. C'est la **seule source de vérité** : les prompts P1 et P2 sont construits par `build_profile_block()` dans `scorer.py`, qui ne contient en dur que la mécanique (format JSON, pondérations, règles de lecture de la localisation). Ne jamais réécrire un critère du candidat dans le code.

**Orientation (depuis 2026-09-11) : AI Product Builder, pas management.**
Le candidat cible les rôles où il construit lui-même des outils/produits internes avec l'IA (cf. `search_intent` dans `profile.yaml`). Les rôles de direction et de management hiérarchique lourd ne sont plus des strong match.

**Élargissement (depuis 2026-11-25) : Business Systems / IT & Ops.** Même priorité que Product Builder : porter la stack ERP/CRM/SaaS/données d'une PME ou scale-up (≤300 pers.), y compris non tech (retail, e-commerce, marketplace), et y intégrer l'IA en restant hands-on.

**Recentrage (depuis 2026-12-10) : sortie des postes d'ingénieur.** Product / Forward Deployed / AI / Solutions Engineer, PM en grosse équipe produit et Chief of Staff / BizOps sans build passent en rôles faibles (le candidat y est en concurrence avec des développeurs ou des PM de carrière). Freelance / mission longue accepté au même titre qu'un CDI. Entreprises de 300 à 1000 pers. acceptées (ex. Alan). Sauvegardes datées (profil, CV, profile_memo, LinkedIn, Malt) : `backups/AAAA-MM-JJ/` (gitignoré).

- **Rôles forts** : Product Builder, AI Product Builder, Ops & Product Builder, Internal Tools Lead, AI Automation / Business Automation, AI Ops, Head of Business Systems / Business Technology, Business Systems / Business Applications Lead, ERP / CRM Lead, Systems & Automation Lead, AI Transformation / AI Enablement Lead, Head of IT & Operations / Head of Digital & IT **en PME/scale-up (≤1000 pers., idéalement retail / e-commerce / distribution 50-300 pers.)**
- **Rôles acceptables** : BizOps / Business Operations / Strategic Operations (si automation + IA + tooling), Product Ops, Data & AI Lead, Analytics Engineer, IT PM / Digital Transformation, Head of Ops/Product **en petite structure (<100 pers.)**, CIO / DSI **en PME (<300 pers.)**
- **Rôles faibles** : Product / Forward Deployed / AI / Solutions Engineer, PM / Technical PM / Senior PM en grosse équipe produit, Chief of Staff
- **Rôles rejetés** : dev logiciel classique, ML/MLOps/data science pur, DevOps/SRE/infra pur, finance, RH, sales pur, AM individuel, régie/ESN, junior, **direction dans une structure > 1000 pers. (ou > 300 si purement managérial)**
- **Le contenu prime sur le titre** : les prompts P1 et P2 cherchent des signaux (outils internes, automatisation, agents IA, ownership end-to-end, discovery interne). Un titre générique avec ces signaux est noté haut ; un titre prestigieux purement managérial est noté bas. En P1, un titre ambigu n'est pas rejeté (role=6) — c'est la P2 qui tranche sur la description.
- **Entreprises cibles** : PME/scale-up retail / e-commerce / distribution 50-300 pers., startup/scale-up tech 20-300 pers., entreprise tech 300-1000 pers. avec équipe interne autonome, SaaS, fintech, marketplace, mobilité, énergie, retail tech, IA
- **Contrat** : CDI ou freelance / mission longue (convertible en CDI) — régie / ESN toujours rejetée. **Préférence temporaire (depuis 2026-12-10)** : freelance à temps partiel ou freelance full remote, bonus +1 au score (`contract_types.current_preference`)
- **Salaire minimum** : 80k€ brut/an (hard reject si explicitement < 70k€) — le marché Product Builder BE se situe souvent entre 75k et 110k
- **Localisation** : Belgique (max 1h Bruxelles) en priorité ; Lille et Paris acceptés sur site depuis 2026-12-11 (`location.secondary_areas`, location = 6, jamais un KO) ; remote / hybride accepté, y compris un poste ou une mission 100 % remote basé hors de Belgique

## Points techniques importants

### Parsing des emails LinkedIn
Les emails LinkedIn sont en **texte brut** (pas HTML). Format :
```
Titre du poste
Nom entreprise
Ville
Voir l'offre d'emploi : https://www.linkedin.com/comm/jobs/view/ID/?...
```
L'ID est extrait et l'URL canonique `linkedin.com/jobs/view/ID/` est reconstituée.
3 expéditeurs traités : `jobalerts-noreply@linkedin.com`, `jobs-listings@linkedin.com`, `jobs-noreply@linkedin.com`.
Gmail est paginé (maxResults=500 par page) pour ne rater aucun email sur de longues fenêtres.

### Offres des cabinets de recrutement (`agency_emails.py`)
Emails écrits à la main par des recruteurs (freelance surtout), HTML libre : 0, 1 ou plusieurs offres par email.
- Expéditeurs : `AGENCY_SENDERS` en tête de `agency_emails.py` (domaine → nom du cabinet, sous-domaines inclus) — Vivid Resourcing, G2 Recruitment, BlueBirds (newsletter hebdo « Opportunités », plusieurs missions par email), Movemeon. Ajouter une ligne pour un nouveau cabinet
- **Alertes Movemeon** (`jobalerts@movemeon.com`, 1 poste par email, 2 lignes de texte) : le lien « View Role » `portal.movemeon.com/jobs/<id>?code=…` ouvre l'API publique `prod-api.movemeon.com/job-listings/public/<id>?code=…` → offre complète (description, salaire/TJM, contrat, lieu), sans Claude. ID `movemeon-<id>`, URL = ce lien. Le code **expire après quelques jours** (403 « Invalid or expired access code ») : une alerte ancienne retombe sur l'extraction Claude de l'email (description courte → P1 seule)
- **Récap hebdo Movemeon** (newsletter.movemeon.com) : liens vers `/dashboard/candidate/jobs/<id>`, réservés aux connectés (API 401) → offres extraites de l'email (entreprise | titre | salaire | lieu), P1 seule
- **Description courte** (texte propre à l'offre < 400 car., `MIN_FULL_DESCRIPTION` : récap Movemeon, alerte au lien expiré) : la description commence par `SHORT_DESC_MARK` et l'offre reste en P1 — `has_full_description()` l'écarte de la P2 au scan comme au `--rescore-p2`
- Claude indisponible (limite de dépense, clé invalide) : l'extraction s'arrête au premier refus, les emails non lus seront repris au scan suivant
- Claude Haiku (`MODEL_P1`, effort low, sortie structurée) extrait titre, client (ou description anonyme entre parenthèses), lieu, contrat, rémunération et recopie la description fidèlement. Relance générique sans poste précis → aucune offre
- **ID (col B)** : `mail-<id message Gmail>`, `-2`, `-3`… pour les offres suivantes du même email. Dérivé de l'URL (col S, lien direct vers l'email : `https://mail.google.com/mail/?authuser=…[&offer=N]#all/<id>`) par `_linkedin_id()` → dédoublonnage, `--rescore-id`, `--answer-questions` et `--adapt-cv` marchent avec cet ID
- Source (col AI) : `Email <cabinet>`. Salaire affiché : rémunération de l'email
- Pas d'enrichissement RapidAPI ni de vérification LinkedIn (`is_linkedin_offer()`) : la description est dans l'email ; `--rescore-p2` la relit dans la col AH
- Un email dont une offre est déjà dans le Sheets n'est pas relu (0 appel Claude) ; un email sans offre est relu à chaque scan qui le couvre (~0,001 $)
- Passe ensuite en P1 puis P2 comme une offre LinkedIn (même seuil)

### Veille web de la tâche planifiée Claude (`veille_sheet.py`)
Une tâche planifiée Claude (hebdomadaire, sur claude.ai, hors de ce repo) cherche des offres sur le web hors LinkedIn et les ajoute dans l'onglet **« Veille emploi hebdomadaire »** du Sheets (gid 507982982). Elle ne note pas : elle ramène des offres plausibles avec une fiche détaillée, que le scan suivant importe et note en P1 puis P2.

**Côté tâche (claude.ai)**
- Prompt de référence : `cv/veille_prompt.md` (gitignoré, sur Drive). Le modifier là puis le recoller dans la tâche planifiée : la tâche n'a pas accès à ce repo
- Elle écrit via le connecteur Google Sheets du compte Alphalyr, à qui le Sheets est partagé en éditeur. Elle n'écrit que dans cet onglet, à la suite des lignes existantes
- Outils : recherche web et lecture de pages uniquement, avec un nombre de consultations limité — d'où un ordre de priorité dans le prompt (Belgique rôles systèmes, Belgique direction de petites structures, remote, Lille/Paris). Le connecteur Firecrawl de l'organisation a une clé refusée (seul le propriétaire de l'organisation peut la changer) ; une tâche planifiée n'a pas accès au navigateur
- Sites qui bloquent la lecture depuis le cloud : Indeed, StepStone.be (en cours de passe), Welcome to the Jungle (403). Jobat demande de ne pas reproduire son contenu : il sert seulement à repérer les offres
- La tâche refuse de recopier le texte des annonces : colonne Description = **fiche reformulée** (≥ 400 car. : missions, outils, taille, langues, contrat, rémunération). Suffisant pour la P2
- **Rattrapage** : lancer la tâche à la main avec en tête du prompt « EXÉCUTION EXCEPTIONNELLE DE RATTRAPAGE : cherche les offres publiées au cours des 30 derniers jours (au lieu de 7), et ajoute jusqu'à N offres. Le reste des consignes est inchangé. », puis `python main.py`
- Rendement observé (2026-12-28, deux passes de rattrapage sur 30 jours) : 17 offres, meilleures notes P2 de 7/10, aucune très forte. Les alertes LinkedIn restent la source principale ; la veille couvre ce qu'elles ratent (directions d'ASBL, offres de cabinets, sites carrière). Les offres « Product Builder » des cabinets de conseil (Thiga…) ressemblent à la cible par le titre mais sortent en NO GO (consultant chez le client)

**Côté script**
- Colonnes lues par leur nom d'en-tête : Semaine du, Date de publication, Poste, Entreprise, Lieu, Contrat, Pourquoi ça colle, Lien, Statut, Salaire affiché, Source, Description. L'onglet n'est jamais modifié par le script
- Lu en entier à chaque scan (pas de fenêtre de dates) ; les offres déjà dans Offres ou Doublons sont écartées par le filtre habituel. `--no-veille` pour ne pas le lire
- **ID (col B)** : `web-<empreinte de l'URL>` (`web_offer_id()` dans `sheets_output.py`, URL normalisée : hôte sans www, sans fragment ni `utm_*`) — c'est aussi l'ID de repli de `_linkedin_id()` pour toute URL http non reconnue
- Description < 400 car. (lignes antérieures à la colonne Description) : marquée `SHORT_DESC_MARK`, P1 seule. Sinon P1 puis P2 comme une offre de cabinet
- Source (col AI) : `Veille Claude (<site>)`. Pas d'enrichissement RapidAPI ni de vérification LinkedIn
- Une ligne importée n'est jamais relue : compléter après coup la Description dans l'onglet de veille ne change rien. Pour faire passer en P2 une offre restée en P1 (les 60 lignes de l'ancien format, importées le 2026-12-28 sans description) : écrire la description dans la col AH de l'onglet Offres (à la place du texte `SHORT_DESC_MARK`), puis `python main.py --rescore-id web-xxxx --enrich-limit 0`. Pour les retrouver : col B commençant par `web-`, ou col AI contenant « Veille »

### Dédoublonnage
Basé sur l'**ID LinkedIn** (col B), pas l'URL complète — robuste aux variations de paramètres de tracking. Complété par la détection des republications (titre + entreprise) décrite dans l'onglet « Doublons ».
- Au démarrage d'un scan : les IDs existants + les IDs avec Date P2 déjà remplie sont chargés depuis le Sheets
- Avant P1 : les offres déjà présentes sont exclues (zéro appel Claude inutile)
- Avant P2 : les offres dont Date P2 est déjà remplie sont exclues
- À l'écriture : doublon silencieusement ignoré

### Scoring — deux passes

**Modèles (depuis 2026-12-22)** : P1 = `claude-haiku-5-5` effort `low` ; P2 et `--answer-questions` = `claude-sonnet-5-6` effort `high`, explicite car le défaut de Sonnet 5.6 est `medium` (~0,04 $/offre, le coût n'est pas une contrainte pour l'utilisateur ; pas de Haiku 5.6 au 2026-12-22) — constantes `MODEL_P1` / `MODEL_P2` en tête de `scorer.py`. La P2 passe par `client.beta.messages` avec `fallbacks="default"` : si Sonnet refuse une requête, l'API la rejoue sur un autre modèle. Réponses en **sorties structurées** (`output_config.format`, schémas `P1_SCHEMA` / `P2_SCHEMA`) : JSON toujours valide. `_call_json()` signale clairement une réponse tronquée (`max_tokens`), non conforme au schéma (`schema_enforcement_failed`, Sonnet 5.6), refusée ou vide.

**Passe 1 (batch)**
- 1 seul appel Claude pour toutes les offres (batches de 50, `time.sleep(3)` entre batches)
- Input : titre | entreprise | localisation | salaire
- Output : `[{id, score, go, reason}]` — reason toujours rempli (raison rejet ou point fort du score)
- Formule : `score = (role×5 + company×3 + location×2) / 10`
- La détection hors-Belgique est entièrement déléguée à Claude (pas de pré-filtre Python)

**Passe 2 (individuel)**
- 1 appel Claude par offre, 5 workers en parallèle
- Input : profil complet + description complète (non tronquée), `max_tokens=10000` (réflexion incluse, doublé à chaque essai, 3 essais)
- Output JSON : `{hard_reject, score_role, score_company, score_location, score_total, recommendation, dutch_required, salary_displayed, salary_estimate, company_size, company_funding, company_description, strengths, red_flags, summary}`
- Déclenché si : score P1 >= 5 **et** description disponible (> 150 chars)
- En cas d'erreur Claude (429, timeout) : `p2_failed=True` → ligne non écrasée dans le Sheets

**Seuil unique**
| Constante | Valeur | Rôle |
|-----------|--------|------|
| `PRE_ENRICHMENT_THRESHOLD` | 5 | Score P1 min pour déclencher l'enrichissement API et Go P2? = GO |

### Colonnes protégées
- `P1_START_COL = "Date P1"` : les rescores P1 écrivent de la col D à G inclus
- `P2_START_COL = "Date P2"` : les rescores P2 n'écrivent qu'à partir de la col H
- `MANUAL_COLUMNS` : jamais écrasées, même avec `--rescore-force`
- `job_to_p1_updates()` / `job_to_p2_updates()` : batchUpdate cellule par cellule pour respecter ces contraintes

### ScoredJob._extra
Les champs d'enrichissement (`company_size`, `company_industry`, `seniority_level`, `company_funding`, `company_description`, `recommendation`, `dutch_required`, `p2_failed`…) transitent via `_extra` et sont fusionnés dans `to_dict()`.

### Enrichissement RapidAPI
- Endpoint : `GET /v2/linkedin/get?id=JOB_ID` (jobs-api14.p.rapidapi.com)
- 50 crédits/mois — quota se renouvelle mensuellement
- Retourne : description complète, secteur, séniorité (taille/funding estimés par Claude P2)
- `jobs_to_enrich = jobs` (tous les jobs passent par la boucle) — `max_jobs` limite seulement les appels API réels, pas la lecture du cache

### Auth Google OAuth
- `token.json` est généré au premier run (ouvre un navigateur)
- Scopes requis : `gmail.readonly` + `spreadsheets`
- Si le token expire : supprimer `token.json` et relancer **en foreground** dans un terminal PowerShell direct — le navigateur ne peut pas s'ouvrir si lancé en background via Claude Code

## Problèmes connus et solutions

| Problème | Cause | Solution |
|----------|-------|----------|
| `Rate limit 429 Claude` | 5 workers P2 sur gros volume | Les lignes avec `p2_failed=True` ne sont pas écrasées — relancer `--rescore-id ID` ou `--rescore-p2` après quelques minutes |
| `Score P2 = 0, Résumé vide` | Erreur Claude lors du rescore, lignes vidées manuellement | Vider les colonnes H→AP de la ligne dans le Sheets, relancer `--rescore-id ID` |
| `429 RapidAPI` | Quota 50 appels/mois épuisé | `--enrich-limit 0` pour cache uniquement ; quota se renouvelle mensuellement |
| `WSGITimeoutError` OAuth | Lancé en background | Lancer en foreground dans un terminal PowerShell, pas via Claude Code |
| `charmap codec error` | Windows UTF-8 | Toujours préfixer avec `$env:PYTHONIOENCODING="utf-8"` |
| `ACCESS_TOKEN_SCOPE_INSUFFICIENT` | Token créé sans scope Sheets | Supprimer `token.json`, relancer |
| Offres sans description après P1 | API quota épuisé ou offre expirée | Normal — scorées en P1 uniquement, Go P2? = NO GO |

## Coûts estimés (usage quotidien ~20 offres/jour)

| Service | Coût |
|---------|------|
| Claude Haiku P1 (batch ~20 offres) | ~0.001$/jour |
| Claude Haiku P2 (~5 offres enrichies) | ~0.003$/jour |
| RapidAPI Jobs API (~5 offres/jour) | ~3$/mois (50 crédits/mois) |
| Google APIs | Gratuit |
| **Total** | **~3$/mois** |

## Améliorations futures identifiées

- [ ] **Scheduler n8n** : trigger quotidien à 8h (`python main.py`)
- [ ] **Sources supplémentaires** : Welcome to the Jungle, Indeed Belgique via RSS
- [ ] **Notification email/Slack** : résumé des offres GO directement
- [ ] **Tier 2 Anthropic** : passer $40 de crédits pour éviter les 429 P2 sur gros volumes
- [ ] **API alternative** : voir `src/_fantastic_jobs_api.py` (Fantastic.Jobs, 200 crédits/mois) si RapidAPI épuisée
