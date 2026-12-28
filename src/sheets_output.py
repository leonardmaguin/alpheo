"""
Écrit les offres scorées dans un Google Sheets dédié.
Crée l'onglet s'il n'existe pas, dédoublonne par URL, ajoute en haut.
"""

import os
from datetime import datetime, timezone

from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from timeutil import now_stamp

SCOPES = [
    "https://www.googleapis.com/auth/gmail.readonly",
    "https://www.googleapis.com/auth/spreadsheets",
]
TOKEN_PATH = "token.json"
CREDENTIALS_PATH = "credentials.json"

SHEET_NAME = "Job Scanner"
TAB_NAME = "Offres"

COLUMNS = [
    "Date ajout",           # date d'ajout dans le Sheets
    "ID LinkedIn",          # identifiant numérique extrait de l'URL LinkedIn
    "Date offre",           # date de l'email LinkedIn (YYYY-MM-DD)
    "Date P1",              # date du scoring P1
    "Score P1 /10",         # score passe 1 (titre + entreprise + localisation)
    "Résumé P1",            # raison rejet ou score P1
    "Go P2?",               # GO si score >= seuil et non rejeté, NO GO sinon
    "Date P2",              # date de la passe 2 (vide si non réalisée)
    "Score P2 /10",         # score passe 2 (vide si P2 non réalisée)
    "Reco P2",              # GO ou NO GO selon Claude en P2
    "Rôle",                 # score rôle (P2)
    "Score Entreprise",     # score entreprise (P2)
    "Lieu",                 # score localisation (P2)
    "Score User",            # score manuel (à remplir)
    "Reco User",             # recommandation manuelle
    "Motif User",            # motif manuel
    "Statut",               # manuel, liste déroulante : À postuler / Postulé / Entretien / Offre reçue / Recalé / Abandonné
    "Comm",                 # commentaire libre
    "URL",
    "Titre",
    "Entreprise",           # nom de l'entreprise (col T)
    "Localisation",
    "Dutch Required?",      # mandatory / preferred / vide si non mentionné (P2)
    "Salaire affiché",
    "Salaire estimé",       # estimé par Claude en passe 2
    "Description entreprise",
    "Résumé",               # analyse complète P2 (vide si P2 non réalisée)
    "Points forts",
    "Red flags",
    "Taille entreprise",
    "Secteur",
    "Séniorité",
    "Funding / Type",
    "Description offre",    # description complète récupérée via API
    "Source",
    "Question 1",
    "Response 1",
    "Question 2",
    "Response 2",
    "Question 3",
    "Response 3",
    "Answer Questions",     # commande CLI pour déclencher les réponses aux questions
    "Adapt CV",             # date de génération du prompt (rempli par --adapt-cv)
    "Adapted CV",           # lien vers l'onglet Adapt CV (rempli par --adapt-cv)
    "Statut offre",         # Ouverte / Fermée / Supprimée — vérifié sur LinkedIn (vide = jamais vérifiée)
    "Date statut offre",    # date de la dernière vérification
    "Motif statut offre",   # motif lisible
]

# Colonnes du statut de l'offre sur LinkedIn : écrites uniquement par
# mark_offer_status(), jamais par la P2 (qui les remettrait à vide).
OFFER_STATUS_COLUMNS = ("Statut offre", "Date statut offre", "Motif statut offre")
OFFER_STATUS_OPEN = "Ouverte"
OFFER_STATUS_LABELS = {
    "online":  (OFFER_STATUS_OPEN, "Candidatures ouvertes (LinkedIn)"),
    "closed":  ("Fermée", "Ne prend plus de candidatures (LinkedIn)"),
    "removed": ("Supprimée", "Offre retirée de LinkedIn (page introuvable)"),
}
# Une offre vue ouverte depuis moins longtemps n'est pas revérifiée par --rescore-p2.
OFFER_RECHECK_HOURS = 24


def offer_check_is_fresh(status_date: str) -> bool:
    """Vrai si la vérification datée 'YYYY-MM-DD HH:MM' (heure locale) a moins de OFFER_RECHECK_HOURS."""
    from datetime import timedelta
    from timeutil import local_now
    try:
        checked = datetime.strptime(status_date.strip()[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return False
    return local_now().replace(tzinfo=None) - checked < timedelta(hours=OFFER_RECHECK_HOURS)

ADAPT_CV_TAB = "Adapt CV"
ADAPT_CV_COLUMNS = ["ID LinkedIn", "Entreprise — Titre", "Prompt"]


def get_sheets_service():
    creds = None
    if os.path.exists(TOKEN_PATH):
        creds = Credentials.from_authorized_user_file(TOKEN_PATH, SCOPES)
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            try:
                creds.refresh(Request())
            except Exception:
                os.remove(TOKEN_PATH)
                creds = None
        if not creds or not creds.valid:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_PATH, SCOPES)
            creds = flow.run_local_server(port=0)
        with open(TOKEN_PATH, "w") as token:
            token.write(creds.to_json())
    return build("sheets", "v4", credentials=creds)


def get_or_create_spreadsheet(service, spreadsheet_id: str = "") -> str:
    """Retourne l'ID du spreadsheet (crée si non fourni)."""
    if spreadsheet_id:
        return spreadsheet_id

    spreadsheet = service.spreadsheets().create(body={
        "properties": {"title": SHEET_NAME},
        "sheets": [{"properties": {"title": TAB_NAME}}],
    }).execute()

    sheet_id = spreadsheet["spreadsheetId"]
    print(f"[Sheets] Spreadsheet créé : https://docs.google.com/spreadsheets/d/{sheet_id}")
    return sheet_id


def ensure_header(service, spreadsheet_id: str):
    """Crée l'en-tête si la feuille est vide."""
    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"{TAB_NAME}!A1:A1"
    ).execute()

    if not result.get("values"):
        service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=f"{TAB_NAME}!A1",
            valueInputOption="RAW",
            body={"values": [COLUMNS]},
        ).execute()

        # Mise en forme : header en gras, fond bleu foncé
        sheet_meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
        sheet_id_int = next(
            s["properties"]["sheetId"]
            for s in sheet_meta["sheets"]
            if s["properties"]["title"] == TAB_NAME
        )
        service.spreadsheets().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"requests": [{
                "repeatCell": {
                    "range": {"sheetId": sheet_id_int, "startRowIndex": 0, "endRowIndex": 1},
                    "cell": {"userEnteredFormat": {
                        "backgroundColor": {"red": 0.13, "green": 0.27, "blue": 0.53},
                        "textFormat": {"bold": True, "foregroundColor": {"red": 1, "green": 1, "blue": 1}},
                    }},
                    "fields": "userEnteredFormat(backgroundColor,textFormat)",
                }
            }]}
        ).execute()


def _col_letter(index: int) -> str:
    """Convertit un index 0-based en lettre(s) de colonne Sheets (A, B, ..., Z, AA, AB...)."""
    result = ""
    n = index + 1
    while n > 0:
        n, remainder = divmod(n - 1, 26)
        result = chr(65 + remainder) + result
    return result


def get_sheets_job_state(service, spreadsheet_id: str) -> tuple[set, set]:
    """
    Retourne deux sets d'IDs LinkedIn depuis le Sheets :
    - existing_ids : tous les IDs déjà présents (pour skip P1)
    - p2_done_ids  : IDs dont la colonne 'Date P2' est non vide (pour skip P2)

    On se base sur l'ID LinkedIn (col B) plutôt que l'URL pour être robuste
    aux variations d'URL (paramètres tracking, /comm/ vs direct, etc.).
    """
    id_col_index = COLUMNS.index("ID LinkedIn")
    date_p2_col_index = COLUMNS.index("Date P2")
    last_col = _col_letter(max(id_col_index, date_p2_col_index))

    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"{TAB_NAME}!A2:{last_col}"
    ).execute()

    rows = result.get("values", [])
    existing_ids = set()
    p2_done_ids = set()

    for row in rows:
        linkedin_id = row[id_col_index] if id_col_index < len(row) else ""
        date_p2 = row[date_p2_col_index] if date_p2_col_index < len(row) else ""
        if linkedin_id:
            existing_ids.add(linkedin_id)
            if date_p2:
                p2_done_ids.add(linkedin_id)

    # Les doublons déjà rangés dans l'onglet Doublons sont aussi "connus" :
    # sans ça, chaque scan les redétecterait et les réécrirait.
    existing_ids |= get_duplicate_ids(service, spreadsheet_id)

    return existing_ids, p2_done_ids


# --- Doublons -----------------------------------------------------------------
# LinkedIn republie la même offre sous un nouvel ID (autre ville, autre jour,
# autre alerte). Le dédoublonnage par ID ne les voit pas : chaque republication
# repassait en P1, parfois en P2 (= un crédit RapidAPI). On compare donc aussi
# titre + entreprise normalisés, localisation ignorée (même poste multi-villes).
# Les doublons vont dans un onglet à part, sans scoring, avec l'ID de l'original.

DUP_TAB = "Doublons"
DUP_COLUMNS = ["Doublon de (ID)"] + COLUMNS


def dedup_key(title: str, company: str) -> str:
    """Clé titre + entreprise insensible à la casse, aux accents, à la ponctuation
    et aux mentions (H/F), (m/f/x), (Brussels)… Vide si le titre est vide."""
    import unicodedata
    def norm(s: str) -> str:
        s = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode().lower()
        s = _re.sub(r"\(.*?\)|\[.*?\]", " ", s)                      # (H/F), (Brussels)…
        s = _re.sub(r"\b[mhfx]\s*/\s*[mhfx](\s*/\s*[mhfx])?\b", " ", s)  # m/f, h/f/x sans parenthèses
        s = _re.sub(r"[^a-z0-9]+", " ", s)
        return " ".join(s.split())
    t = norm(title)
    return f"{t}|{norm(company)}" if t else ""


def get_duplicate_ids(service, spreadsheet_id: str) -> set:
    """IDs LinkedIn déjà rangés dans l'onglet Doublons (vide si l'onglet n'existe pas)."""
    id_idx = DUP_COLUMNS.index("ID LinkedIn")
    col = _col_letter(id_idx)
    try:
        result = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id, range=f"{DUP_TAB}!{col}2:{col}"
        ).execute()
    except Exception:
        return set()
    return {r[0] for r in result.get("values", []) if r and r[0]}


# Une offre n'est une republication que si l'original a été publié à moins de
# REPUBLICATION_MAX_DAYS jours d'elle : au-delà, c'est souvent un nouveau recrutement
# (et l'original, archivé ou fermé, ne doit pas bloquer la nouvelle offre).
REPUBLICATION_MAX_DAYS = 90


def _offer_date(value: str):
    """Date offre (AAAA-MM-JJ…) → date, None si vide ou illisible."""
    from datetime import date
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def get_offer_keys(service, spreadsheet_id: str) -> dict:
    """{clé titre+entreprise: (ID LinkedIn, Date offre)} des offres de l'onglet Offres.
    Pour une clé présente plusieurs fois, garde l'offre la plus récente."""
    id_idx, d_idx, t_idx, c_idx = (COLUMNS.index(c) for c in ("ID LinkedIn", "Date offre", "Titre", "Entreprise"))
    width = max(id_idx, d_idx, t_idx, c_idx) + 1
    rows = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id, range=f"{TAB_NAME}!A2:{_col_letter(width - 1)}"
    ).execute().get("values", [])
    keys = {}
    for row in rows:
        row = row + [""] * (width - len(row))
        k = dedup_key(row[t_idx], row[c_idx])
        if not k:
            continue
        d = _offer_date(row[d_idx])
        prev = keys.get(k)
        if prev is None or (d and (prev[1] is None or d > prev[1])):
            keys[k] = (row[id_idx], d)
    return keys


def split_duplicates(jobs: list[dict], known_keys: dict,
                     max_days: int = REPUBLICATION_MAX_DAYS) -> tuple[list[dict], list[tuple[dict, str]]]:
    """Sépare les offres uniques des republications.
    Retourne (uniques, [(doublon, ID de l'original)]). Une offre est une republication
    si une offre de même titre + entreprise a été publiée à moins de max_days jours
    d'elle (avant ou après : vaut aussi pour un rattrapage d'historique). Date absente
    d'un côté → republication, par prudence. Une republication interne au lot (même
    offre reçue dans plusieurs alertes) pointe vers la 1re du lot."""
    keys = dict(known_keys)
    unique, dups = [], []
    for job in jobs:
        k = dedup_key(job.get("title", ""), job.get("company", ""))
        d = _offer_date(job.get("email_date", ""))
        orig = keys.get(k) if k else None
        if orig and (d is None or orig[1] is None or abs((d - orig[1]).days) <= max_days):
            dups.append((job, orig[0]))
        else:
            if k:
                keys[k] = (_linkedin_id(job.get("url", "")), d)
            unique.append(job)
    return unique, dups


def ensure_dup_tab(service, spreadsheet_id: str):
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="sheets.properties.title").execute()
    if any(s["properties"]["title"] == DUP_TAB for s in meta["sheets"]):
        return
    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": DUP_TAB, "gridProperties": {"frozenRowCount": 1}}}}]},
    ).execute()
    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id, range=f"{DUP_TAB}!A1",
        valueInputOption="RAW", body={"values": [DUP_COLUMNS]},
    ).execute()


def write_duplicates(dups: list[tuple[dict, str]], spreadsheet_id: str = "") -> int:
    """Ajoute les republications à l'onglet Doublons (non scorées). Retourne le nombre écrit."""
    if not dups:
        return 0
    service = get_sheets_service()
    spreadsheet_id = get_or_create_spreadsheet(service, spreadsheet_id)
    ensure_dup_tab(service, spreadsheet_id)
    sync_header_columns(service, spreadsheet_id)
    known = get_duplicate_ids(service, spreadsheet_id)
    rows, seen = [], set()
    for job, original_id in dups:
        jid = _linkedin_id(job.get("url", ""))
        if jid in known or jid in seen:
            continue
        seen.add(jid)
        row = _row_aligned_to_columns({**job, "p1_failed": True})  # non scorée : cellules P1 vides
        rows.append([original_id] + row)
    if rows:
        service.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id, range=f"{DUP_TAB}!A2",
            valueInputOption="USER_ENTERED", insertDataOption="INSERT_ROWS",
            body={"values": rows},
        ).execute()
    return len(rows)


SHORTLIST_THRESHOLD = 5

# Première colonne modifiée par un rescore P1 (colonnes avant = Date ajout, ID, Date offre)
P1_START_COL = "Date P1"

# Première colonne modifiée par la P2 (les colonnes P1, Go P2? inclus, ne sont
# jamais écrites par la P2)
P2_START_COL = "Date P2"

# Colonnes manuelles — jamais écrasées par le code
MANUAL_COLUMNS = {"Score User", "Reco User", "Motif User", "Statut", "Comm",
                  "Question 1", "Question 2", "Question 3", "Adapt CV"}

import re as _re

def _linkedin_id(url: str) -> str:
    """ID de l'offre (col. B) dérivé de son URL : l'ID LinkedIn d'une URL /jobs/view/ID,
    mail-<id Gmail>[-N] pour une offre reçue par email d'un cabinet, movemeon-<id> pour une
    alerte Movemeon (agency_emails.py)."""
    m = _re.search(r"/jobs/view/(\d+)", url)
    if m:
        return m.group(1)
    m = _re.search(r"portal\.movemeon\.com/(?:dashboard/candidate/)?jobs/(\d+)", url)
    if m:
        return f"movemeon-{m.group(1)}"
    m = _re.search(r"mail\.google\.com/.*#all/([0-9a-f]+)", url)
    if m:
        n = _re.search(r"[?&]offer=(\d+)", url)
        return f"mail-{m.group(1)}" + (f"-{n.group(1)}" if n else "")
    if _re.match(r"https?://", url or ""):
        return web_offer_id(url)
    return ""


def web_offer_id(url: str) -> str:
    """ID d'une offre trouvée sur un autre site (veille_sheet.py) : web-<empreinte de l'URL>.
    L'URL est normalisée (hôte en minuscules, sans www, sans fragment ni paramètres utm_*)
    pour qu'une même offre garde le même ID."""
    import hashlib
    from urllib.parse import urlsplit, parse_qsl, urlencode
    parts = urlsplit(url.strip())
    host = parts.netloc.lower().removeprefix("www.")
    query = urlencode([(k, v) for k, v in parse_qsl(parts.query) if not k.lower().startswith("utm_")])
    norm = f"{host}{parts.path.rstrip('/')}" + (f"?{query}" if query else "")
    return "web-" + hashlib.sha1(norm.encode()).hexdigest()[:12]


# Go P2? d'une offre écrite sans scoring (hors fenêtre --score-days)
ARCHIVE_MARK = "ARCHIVE"

# Première ligne de la description d'une offre de cabinet résumée en une ou deux lignes
# (récap Movemeon, alerte au lien expiré) : trop peu pour la P2, l'offre reste en P1.
SHORT_DESC_MARK = "[Description courte : offre résumée dans l'email, pas de P2]"


def has_full_description(description: str) -> bool:
    """Description assez riche pour la P2."""
    return len(description or "") > 150 and not (description or "").startswith(SHORT_DESC_MARK)


def is_linkedin_offer(url: str) -> bool:
    """Offre LinkedIn (enrichissable via RapidAPI, vérifiable en ligne) ou non (email de cabinet)."""
    return bool(_re.search(r"/jobs/view/\d+", url))


def job_to_row(job: dict) -> list:
    """Convertit un job dict en ligne Google Sheets."""
    is_rejected = job.get("hard_reject", False)
    scored_p2 = job.get("scored_p2", False)  # True uniquement si la passe 2 a été exécutée
    score_p1 = job.get("score_p1", job.get("score_total", 0))
    score_p2 = job.get("score_total", 0) if scored_p2 else ""
    date_p2 = job.get("date_scoring_p2", "") if scored_p2 else ""

    effective_score = job.get("score_total", 0)

    # Go P2? et Résumé P1 sont des sorties de la P1 : jamais dérivées de la P2,
    # qui réécrit hard_reject / reject_reason / score_total.
    if "p1_go" in job:
        go_p2 = job["p1_go"] and (score_p1 or 0) >= SHORTLIST_THRESHOLD
    else:
        go_p2 = not is_rejected and (score_p1 or 0) >= SHORTLIST_THRESHOLD
    if "p1_reason" in job:
        resume_p1 = job["p1_reason"]
    else:
        resume_p1 = "" if scored_p2 or job.get("p2_failed") else job.get("reject_reason", "")

    # Résumé P2 : analyse complète Claude, uniquement si P2 réalisée
    resume_p2 = job.get("summary", "") if scored_p2 else ""

    # Recommandation P2 : priorité à la valeur retournée par Claude, sinon dérivée du score
    if scored_p2:
        reco_p2 = job.get("recommendation") or ("NO GO" if is_rejected else ("GO" if effective_score >= SHORTLIST_THRESHOLD else "NO GO"))
    else:
        reco_p2 = ""

    now = now_stamp()
    date_p1 = job.get("date_scoring_p1", now)

    # P1 en échec (erreur API, JSON illisible) : l'offre n'a PAS été évaluée.
    # On laisse Date P1 / Score P1 / Go P2? vides pour que --rescore-p1 la
    # reprenne — écrire un 0 ferait passer une panne pour un rejet définitif.
    if job.get("archived"):
        # Hors fenêtre de scoring (--score-days) : gardée pour l'analyse, jamais scorée.
        # ARCHIVE dans Go P2? écarte la ligne de --rescore-p1 (Date P1 vide).
        date_p1 = ""
        score_p1 = ""
        go_p2_cell = ARCHIVE_MARK
        resume_p1 = "Non scorée : offre antérieure à la fenêtre de scoring, gardée pour l'analyse"
    elif job.get("p1_failed"):
        date_p1 = ""
        score_p1 = ""
        go_p2_cell = ""
    else:
        go_p2_cell = "GO" if go_p2 else "NO GO"

    return [
        now,                                                     # Date ajout
        _linkedin_id(job.get("url", "")),                        # ID LinkedIn
        job.get("email_date", ""),                               # Date offre
        date_p1,                                                 # Date P1
        score_p1,                                                # Score P1 /10
        resume_p1,                                               # Résumé P1
        go_p2_cell,                                              # Go P2?
        date_p2,                                                 # Date P2
        score_p2,                                                # Score P2 /10
        reco_p2,                                                 # Reco P2
        job.get("score_role", "") if scored_p2 else "",          # Rôle
        job.get("score_company", "") if scored_p2 else "",       # Score Entreprise
        job.get("score_location", "") if scored_p2 else "",      # Lieu
        "",  # Score User — manuel
        "",  # Reco User — manuel
        "",  # Motif User — manuel
        "",  # Statut — manuel
        "",  # Comm — manuel
        job.get("url", ""),                                      # URL
        job.get("title", ""),                                    # Titre
        job.get("company", ""),                                  # Entreprise
        job.get("location", ""),                                 # Localisation
        job.get("dutch_required", "") if scored_p2 else "",      # Dutch Required?
        job.get("salary", ""),                                   # Salaire affiché
        job.get("salary_estimate", "") if scored_p2 else "",     # Salaire estimé
        job.get("company_description", ""),                      # Description entreprise
        resume_p2,                                               # Résumé
        job.get("strengths", "") if scored_p2 else "",           # Points forts
        job.get("red_flags", "") if scored_p2 else "",           # Red flags
        job.get("company_size", ""),                             # Taille entreprise
        job.get("company_industry", ""),                         # Secteur
        job.get("seniority_level", ""),                          # Séniorité
        job.get("company_funding", ""),                          # Funding / Type
        job.get("description", ""),                              # Description offre
        job.get("source", ""),                                   # Source
        "",  # Question 1 — manuel
        "",  # Response 1
        "",  # Question 2 — manuel
        "",  # Response 2
        "",  # Question 3 — manuel
        "",  # Response 3
        f'python main.py --answer-questions {_linkedin_id(job.get("url", ""))}',  # Answer Questions
        "",  # Adapt CV — manuel
        "",  # Adapted CV — rempli par --adapt-cv
        "",  # Statut offre — rempli par --rescore-p2 (vérification LinkedIn)
        "",  # Date statut offre
        "",  # Motif statut offre
    ]


def _row_aligned_to_columns(job: dict) -> list:
    """
    job_to_row() alignée sur COLUMNS : complète par des "" si la ligne est plus
    courte que l'entête.

    Les helpers de rescore indexent full_row par la position dans COLUMNS :
    ajouter une colonne à COLUMNS sans ajouter sa valeur dans job_to_row()
    provoquait un IndexError au moment de l'écriture (cas de 'Adapted CV').
    Mieux vaut écrire une cellule vide que planter en plein rescore.
    """
    row = job_to_row(job)
    if len(row) < len(COLUMNS):
        missing = [COLUMNS[i] for i in range(len(row), len(COLUMNS))]
        print(f"[Sheets] Colonnes sans valeur dans job_to_row() : {', '.join(missing)} — complétées à vide")
        row = row + [""] * (len(COLUMNS) - len(row))
    return row


def job_to_p1_updates(job: dict, row_num: int) -> list[dict]:
    """
    Retourne une liste de dicts {range, values} pour mettre à jour uniquement les colonnes P1
    (Date P1, Score P1, Résumé P1, Go P2?), sans toucher les colonnes avant ni les manuelles.
    """
    full_row = _row_aligned_to_columns(job)
    p1_start_idx = COLUMNS.index(P1_START_COL)
    p2_start_idx = COLUMNS.index(P2_START_COL)
    updates = []
    for i in range(p1_start_idx, p2_start_idx):
        if COLUMNS[i] in MANUAL_COLUMNS:
            continue
        col = _col_letter(i)
        updates.append({
            "range": f"{TAB_NAME}!{col}{row_num}",
            "values": [[full_row[i]]],
        })
    return updates


def job_to_p2_updates(job: dict, row_num: int) -> list[dict]:
    """
    Retourne une liste de dicts {range, values} pour mettre à jour uniquement les colonnes P2,
    en sautant les colonnes manuelles (Score User, Reco User, etc.) pour ne pas les écraser.
    """
    full_row = _row_aligned_to_columns(job)
    p2_start_idx = COLUMNS.index(P2_START_COL)
    updates = []
    for i in range(p2_start_idx, len(COLUMNS)):
        if COLUMNS[i] in MANUAL_COLUMNS or COLUMNS[i] in OFFER_STATUS_COLUMNS:
            continue
        col = _col_letter(i)
        updates.append({
            "range": f"{TAB_NAME}!{col}{row_num}",
            "values": [[full_row[i]]],
        })
    return updates


def sync_header_columns(service, spreadsheet_id: str):
    """
    Ajoute en fin d'en-tête les colonnes que le code connaît mais pas encore la
    feuille (onglets Offres et Doublons), en élargissant la grille si besoin.
    Ne touche à rien si l'en-tête existant ne correspond pas au début de la
    liste attendue : mieux vaut signaler qu'écrire au mauvais endroit.
    """
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id, fields="sheets.properties").execute()
    props = {s["properties"]["title"]: s["properties"] for s in meta["sheets"]}
    for tab, expected in ((TAB_NAME, COLUMNS), (DUP_TAB, DUP_COLUMNS)):
        if tab not in props:
            continue
        header = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id, range=f"{tab}!1:1"
        ).execute().get("values", [[]])
        header = header[0] if header else []
        if not header or len(header) >= len(expected):
            continue
        if header != expected[:len(header)]:
            print(f"[Sheets] En-tête de « {tab} » différent du code — colonnes non ajoutées")
            continue
        grid_cols = props[tab]["gridProperties"].get("columnCount", 0)
        if grid_cols < len(expected):
            service.spreadsheets().batchUpdate(
                spreadsheetId=spreadsheet_id,
                body={"requests": [{"appendDimension": {
                    "sheetId": props[tab]["sheetId"], "dimension": "COLUMNS",
                    "length": len(expected) - grid_cols,
                }}]},
            ).execute()
        missing = expected[len(header):]
        service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=f"{tab}!{_col_letter(len(header))}1",
            valueInputOption="RAW",
            body={"values": [missing]},
        ).execute()
        print(f"[Sheets] Colonnes ajoutées à « {tab} » : {', '.join(missing)}")


def mark_offer_status(service, spreadsheet_id: str, marks: list[tuple[int, str]]) -> int:
    """
    Écrit Statut / Date / Motif du résultat de la vérification LinkedIn.
    marks : [(numéro de ligne dans Offres, "online" | "closed" | "removed")]. Retourne le nombre écrit.
    """
    if not marks:
        return 0
    sync_header_columns(service, spreadsheet_id)
    first = _col_letter(COLUMNS.index(OFFER_STATUS_COLUMNS[0]))
    last = _col_letter(COLUMNS.index(OFFER_STATUS_COLUMNS[-1]))
    today = now_stamp()
    data = []
    for row_num, status in marks:
        label, motif = OFFER_STATUS_LABELS[status]
        data.append({"range": f"{TAB_NAME}!{first}{row_num}:{last}{row_num}",
                     "values": [[label, today, motif]]})
    for i in range(0, len(data), 200):
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=spreadsheet_id,
            body={"valueInputOption": "USER_ENTERED", "data": data[i:i + 200]},
        ).execute()
    return len(data)


def write_jobs_to_sheets(jobs: list[dict], spreadsheet_id: str = "") -> str:
    """
    Écrit les offres dans Google Sheets.
    Retourne l'URL du spreadsheet.
    """
    service = get_sheets_service()
    spreadsheet_id = get_or_create_spreadsheet(service, spreadsheet_id)
    ensure_header(service, spreadsheet_id)
    sync_header_columns(service, spreadsheet_id)
    existing_ids, _ = get_sheets_job_state(service, spreadsheet_id)

    new_jobs = [j for j in jobs if _linkedin_id(j.get("url", "")) not in existing_ids]
    if not new_jobs:
        print("[Sheets] Aucune nouvelle offre à ajouter (toutes déjà présentes)")
        return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"

    # Tri par score décroissant
    new_jobs.sort(key=lambda x: x.get("score_total", 0), reverse=True)
    rows = [job_to_row(j) for j in new_jobs]

    # Insère après le header (ligne 2) pour avoir les nouvelles offres en haut
    service.spreadsheets().values().append(
        spreadsheetId=spreadsheet_id,
        range=f"{TAB_NAME}!A2",
        valueInputOption="USER_ENTERED",
        insertDataOption="INSERT_ROWS",
        body={"values": rows},
    ).execute()

    print(f"[Sheets] {len(new_jobs)} nouvelle(s) offre(s) ajoutée(s)")
    url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"
    print(f"[Sheets] {url}")
    return url


def ensure_adapt_cv_tab(service, spreadsheet_id: str) -> int:
    """Crée l'onglet 'Adapt CV' s'il n'existe pas. Retourne son sheetId."""
    meta = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    for sheet in meta["sheets"]:
        if sheet["properties"]["title"] == ADAPT_CV_TAB:
            return sheet["properties"]["sheetId"]

    service.spreadsheets().batchUpdate(
        spreadsheetId=spreadsheet_id,
        body={"requests": [{"addSheet": {"properties": {"title": ADAPT_CV_TAB}}}]},
    ).execute()

    service.spreadsheets().values().update(
        spreadsheetId=spreadsheet_id,
        range=f"{ADAPT_CV_TAB}!A1",
        valueInputOption="RAW",
        body={"values": [ADAPT_CV_COLUMNS]},
    ).execute()

    meta2 = service.spreadsheets().get(spreadsheetId=spreadsheet_id).execute()
    return next(
        s["properties"]["sheetId"]
        for s in meta2["sheets"]
        if s["properties"]["title"] == ADAPT_CV_TAB
    )


def write_adapt_cv_prompt(service, spreadsheet_id: str, linkedin_id: str, label: str, prompt: str) -> str:
    """
    Écrit ou met à jour le prompt d'adaptation CV dans l'onglet 'Adapt CV'.
    Retourne l'URL directe vers la cellule du prompt.
    """
    ensure_adapt_cv_tab(service, spreadsheet_id)

    result = service.spreadsheets().values().get(
        spreadsheetId=spreadsheet_id,
        range=f"{ADAPT_CV_TAB}!A2:A1000",
    ).execute()
    rows = result.get("values", [])

    target_row = None
    for i, row in enumerate(rows):
        if row and row[0] == linkedin_id:
            target_row = i + 2
            break

    if target_row:
        service.spreadsheets().values().update(
            spreadsheetId=spreadsheet_id,
            range=f"{ADAPT_CV_TAB}!A{target_row}",
            valueInputOption="RAW",
            body={"values": [[linkedin_id, label, prompt]]},
        ).execute()
    else:
        service.spreadsheets().values().append(
            spreadsheetId=spreadsheet_id,
            range=f"{ADAPT_CV_TAB}!A2",
            valueInputOption="RAW",
            insertDataOption="INSERT_ROWS",
            body={"values": [[linkedin_id, label, prompt]]},
        ).execute()

    return f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"
