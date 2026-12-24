# Job Scanner — Guide de Setup

Scanner automatique d'offres d'emploi avec scoring Claude.

## Structure du projet

```
job-scanner/
├── main.py                  # Orchestrateur principal
├── cv/profile.yaml          # Ton profil et critères de matching (sur Drive)
├── requirements.txt
├── .env.example             # → copier en .env
├── credentials.json         # → à créer (Google Cloud)
└── src/
    ├── gmail_collector.py   # Lecture des alertes LinkedIn Gmail
    ├── scorer.py            # Scoring Claude API
    ├── enricher.py          # Enrichissement Firecrawl
    └── sheets_output.py     # Export Google Sheets
```

---

## Étape 1 — Installer les dépendances Python

```powershell
cd C:\chemin\vers\Alpheo
pip install -r requirements.txt
```

---

## Étape 2 — Clé API Anthropic

1. Va sur https://console.anthropic.com/settings/keys
2. Crée une nouvelle clé API
3. Copie-la dans `.env` : `ANTHROPIC_API_KEY=sk-ant-...`

---

## Étape 3 — Google Cloud (Gmail + Sheets)

### 3a. Créer un projet Google Cloud

1. Va sur https://console.cloud.google.com/
2. Crée un nouveau projet : `job-scanner`
3. Dans "APIs & Services" → "Enable APIs" → active :
   - **Gmail API**
   - **Google Sheets API**

### 3b. Créer les credentials OAuth

1. "APIs & Services" → "Credentials" → "Create Credentials" → "OAuth client ID"
2. Type : **Desktop application**
3. Nom : `job-scanner`
4. Télécharge le JSON → renomme-le `credentials.json`
5. Place-le dans `C:\chemin\vers\Alpheo\`

### 3c. Configurer l'écran de consentement OAuth

1. "APIs & Services" → "OAuth consent screen"
2. User type : **External**
3. Ajoute ton email `ton.email@gmail.com` dans "Test users"

---

## Étape 4 — Clé API Firecrawl (optionnel mais recommandé)

1. Va sur https://www.firecrawl.dev/ → crée un compte
2. Récupère ta clé API
3. Ajoute dans `.env` : `FIRECRAWL_API_KEY=fc-...`

Sans Firecrawl, le scoring fonctionne mais sans enrichissement des offres vagues.

---

## Étape 5 — Créer le fichier .env

```powershell
Copy-Item .env.example .env
# Puis édite .env avec tes clés
```

---

## Étape 6 — Premier lancement (test)

```powershell
# Test sans Gmail ni Sheets pour vérifier que Claude score correctement
python main.py --test --no-sheets

# Si ça marche, vrai lancement (ouvrira un navigateur pour autoriser Gmail)
python main.py --days 7 --no-enrich
```

Au premier run avec Gmail, un navigateur s'ouvrira pour l'autorisation OAuth.
Un fichier `token.json` sera créé — il ne faudra plus se ré-authentifier.

---

## Utilisation quotidienne

Toujours préfixer avec :
```powershell
$env:PYTHONIOENCODING="utf-8"
```

### Collecter de nouvelles offres

```powershell
# Scan standard des dernières 24h
python main.py

# Rattrapage sur N jours (ex : les 9 derniers jours)
python main.py --days 9

# Fenêtre glissante : de J-15 à J-8 (7 jours, en sautant les 8 derniers)
python main.py --from-day 8 --days 7

# P1 uniquement : collecte + scoring P1 + écriture Sheets, sans RapidAPI ni P2
# Affiche combien d'offres iraient en P2 — utile avant de consommer des crédits API
python main.py --days 9 --p1-only

# Sans enrichissement RapidAPI (plus rapide, économise des crédits)
python main.py --no-enrich

# Sauvegarder aussi en JSON
python main.py --output-json results.json
```

### Adapter le CV à une offre

```powershell
# Génère un prompt d'adaptation CV pour l'offre (col B du Sheets = ID LinkedIn)
python main.py --adapt-cv 4379033220
```

Crée un prompt complet dans l'onglet "Adapt CV" du Sheets (contexte offre + cv/profile_memo.md).
Ensuite : ouvre l'onglet "Adapt CV", copie le prompt, colle-le dans l'interface Claude
avec **le CV de base indiqué par la commande** en pièce jointe — Claude retourne le CV adapté en .docx.

Le CV de base est choisi selon le titre du poste (`pick_base_cv()` dans `main.py`) :
`cv/base/CV - General Manager.docx` pour les postes de direction générale / opérations
(General Manager, COO, Head of Operations…), `cv/base/CV - Business Systems.docx` sinon.
Ranger le CV adapté dans `cv/generated/AAAA-MM-JJ Entreprise/CV - Leonard Maguin.pdf`
(+ le .docx), sous un nom neutre puisque c'est le fichier que voit le recruteur.

---

### Rescorer depuis le Sheets (sans Gmail)

```powershell
# Rescorer toutes les lignes dont Date P1 est vide
python main.py --rescore-p1

# Rescorer toutes les lignes Go P2? = GO dont Date P2 est vide (score P1 >= 5 par défaut, même seuil que le scan)
# Enrichissement RapidAPI inclus (utilise le cache si déjà enrichi, sinon appel API)
python main.py --rescore-p2

# Même chose sans appel RapidAPI (cache uniquement — 0 crédit consommé)
python main.py --rescore-p2 --enrich-limit 0

# Rescorer P2 avec un seuil P1 minimum personnalisé
python main.py --rescore-p2 --rescore-min-score 7

# Rescorer P2 même les lignes qui ont déjà une Date P2 (après correction du prompt)
python main.py --rescore-p2 --rescore-force --enrich-limit 0

# Rescorer une offre précise par son ID LinkedIn (col B du Sheets)
python main.py --rescore-id 4379033220
```

#### Rescorer la P2 sans gaspiller de crédits

Le rescore P2 écarte, avant toute dépense :
- les offres **mal notées** : `--rescore-min-score N` (score P1 minimum, 5 par défaut) ;
- les offres **trop vieilles** : `--rescore-from-date AAAA-MM-JJ` (colonne « Date offre ») ;
- les offres **plus en ligne** : vérification gratuite sur la page publique LinkedIn (0 crédit
  RapidAPI, ~1 s par offre). Le résultat est écrit dans le Sheets (colonnes « Statut offre »,
  « Date statut offre », « Motif statut offre ») : `Ouverte`, `Fermée` ou `Supprimée`.
  Une offre fermée ou supprimée n'est plus jamais revérifiée ni rescorée ; une offre vue
  ouverte il y a moins de 24 h n'est pas revérifiée. `--no-online-check` saute la vérification.
  Statut **inconnu** : LinkedIn n'a pas donné de réponse exploitable (le plus souvent HTTP 429/999,
  limitation des requêtes anonymes après quelques centaines d'appels, ou délai dépassé), même
  après un 2e essai. L'offre est conservée, non marquée, et revérifiée au prochain passage —
  la raison est affichée pour chacune.

Trois commandes, avec les mêmes filtres :

| Commande | Vérifie sur LinkedIn | Écrit dans le Sheets | Enrichit + score P2 |
|----------|---------------------|----------------------|---------------------|
| `--count-only` | non (quelques secondes) | non | non |
| `--check-offer-open` | oui (sauf vérifiées ouvertes < 24 h) | Statut offre | non |
| `--rescore-p2` | oui (sauf vérifiées < 24 h) | Statut offre + colonnes P2 | oui |

```powershell
# 1. Crédits RapidAPI restants ce mois-ci (cet appel peut lui-même coûter 1 crédit)
python main.py --api-quota

# 2. Décompte instantané : nb d'offres, crédits RapidAPI nécessaires, coût Claude estimé.
#    Rien n'est vérifié ni écrit.
python main.py --count-only --rescore-min-score 5

# 3. Vérifier sur LinkedIn quelles offres sont encore ouvertes et l'écrire dans le Sheets,
#    puis afficher le décompte des offres restantes. Rien n'est enrichi ni scoré.
#    Sans --rescore-from-date : toutes les offres, même les très anciennes.
python main.py --check-offer-open --rescore-min-score 5

# 4. Ajuster les filtres avec --count-only jusqu'à rentrer dans le quota, puis lancer
#    (ajouter --enrich-limit N pour plafonner les crédits RapidAPI)
python main.py --rescore-p2 --rescore-min-score 7 --rescore-from-date 2026-12-01
```

La P2 tourne sur Claude Sonnet 5.6 (~0,04 $ par offre) ; la P1 sur Claude Haiku 5.5.

### Suivre la dépense Claude

L'API Anthropic ne donne pas le solde de crédit restant (il est visible dans la Console :
https://platform.claude.com/settings/billing). `--claude-usage` affiche ce qui a été **dépensé**,
par modèle, et peut estimer le solde à partir du montant rechargé.

Une fois : créer une clé Admin API (rôle admin de l'organisation requis ; un compte Console
individuel doit d'abord créer une organisation sur https://platform.claude.com/settings/organization) :
1. Ouvrir https://platform.claude.com/keys/admin-keys
2. **Create admin key** → nom (ex. `alpheo-usage`), expiration → **Add**
3. Copier le secret (`sk-ant-admin01-…`, affiché une seule fois) dans `.env` :
   `ANTHROPIC_ADMIN_KEY=sk-ant-admin01-…`

Cette clé ne peut pas appeler Claude, mais elle donne accès à l'administration de l'organisation :
à garder uniquement dans `.env` (jamais commitée).

```powershell
# Dépense du mois en cours, par modèle
python main.py --claude-usage

# Solde estimé : 20 $ rechargés le 1er décembre, moins la dépense depuis
python main.py --claude-usage --usage-since 2026-12-01 --credit 20
```

Limites : montants avant déduction des crédits, données en retard de 4 h (jusqu'à 24 h),
et toute l'organisation est comptée (pas seulement Alpheo).

### Enrichissement RapidAPI

Il n'existe pas de commande d'enrichissement seul. L'enrichissement se fait :
- Automatiquement lors d'un scan (`python main.py`) pour les offres score P1 >= 5
- Lors d'un `--rescore-p2` pour les offres Go P2? = GO sans Date P2

Le cache (onglet "Cache API" du Sheets) évite les re-requêtes : si l'URL est déjà dans
le cache, aucun crédit RapidAPI n'est consommé. Une offre absente du cache mais avec
"Description offre" vide n'est pas un indicateur fiable — l'enrichissement peut avoir
échoué (offre expirée, quota épuisé). Utilise `--enrich-limit 0` pour forcer le cache
uniquement, ou `--enrich-limit N` pour limiter les appels API réels.

---

## Automatisation avec n8n

Pour lancer le script automatiquement chaque matin :

1. Dans n8n, crée un nouveau workflow
2. **Trigger** : Schedule (tous les jours à 8h00)
3. **Action** : Execute Command
   ```
   python C:\chemin\vers\Alpheo\main.py
   ```

---

## Résultat : Google Sheets

Le script crée automatiquement un Google Sheets "Job Scanner" avec les colonnes :

| Score | Titre | Entreprise | Résumé | Points forts | Red flags | URL | Statut |
|-------|-------|-----------|--------|-------------|-----------|-----|--------|

**Colonne Statut** : à remplir manuellement avec `Postulé` / `Pas intéressé` / `En cours`

---

## Ajuster le profil

Edite [cv/profile.yaml](cv/profile.yaml) pour modifier :
- Les rôles cibles / à rejeter
- Le salaire minimum
- Les types d'entreprises
- Les red flags

Les changements sont pris en compte au prochain run sans toucher au code.

---

## Coûts estimés

| Service | Usage | Coût estimé |
|---------|-------|------------|
| Claude Haiku | ~50 offres/jour | ~0.01$/jour |
| Firecrawl | ~10 enrichissements/jour | ~0.05$/jour |
| Google APIs | Gmail + Sheets | Gratuit |

**Total : < 2$/mois** pour un usage quotidien.

