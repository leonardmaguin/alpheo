"""
Orchestrateur principal du Job Scanner.

Usage:
    python main.py                    # scan des dernières 24h
    python main.py --days 7           # scan des 7 derniers jours
    python main.py --from-day 15 --days 7  # fenêtre glissante J-15 à J-8
    python main.py --test             # test avec offres fictives (sans Gmail)
    python main.py --no-enrich        # sans enrichissement Firecrawl
"""

import os
import sys
import argparse
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from dotenv import load_dotenv

# Force UTF-8 output on Windows
if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")

load_dotenv(Path(__file__).parent / ".env")
sys.path.insert(0, str(Path(__file__).parent / "src"))

from timeutil import now_stamp
from run_log import start_run_log
from gmail_collector import collect_jobs_from_gmail
from agency_emails import collect_jobs_from_agency_emails
from veille_sheet import collect_jobs_from_veille, VEILLE_TAB
from scorer import score_all_jobs, PRE_ENRICHMENT_THRESHOLD, ENRICHMENT_THRESHOLD
from job_api import enrich_jobs_with_api
from sheets_output import write_jobs_to_sheets, get_sheets_service, get_or_create_spreadsheet, COLUMNS, TAB_NAME, job_to_row, job_to_p1_updates, job_to_p2_updates, _col_letter, _linkedin_id, get_sheets_job_state, write_adapt_cv_prompt, get_offer_keys, split_duplicates, write_duplicates, is_linkedin_offer, has_full_description

SPREADSHEET_ID = os.environ.get("GOOGLE_SPREADSHEET_ID", "")


def _ask_enrich_limit(jobs: list[dict], sheets_service=None, spreadsheet_id: str = "") -> int | None:
    """
    Affiche la répartition des offres par score P1 et demande combien enrichir.

    Les crédits RapidAPI sont limités (50/mois) : seules les offres absentes du
    cache en consomment un, donc on compte et on propose uniquement celles-là.

    Retourne le nombre d'appels API autorisés, ou None pour « toutes ».
    En mode non interactif (cron, n8n, pipe), renvoie None sans rien demander.
    """
    from job_api import get_api_cache

    # Offres nécessitant un vrai appel API (les autres sont gratuites via le cache)
    try:
        cache = get_api_cache(sheets_service, spreadsheet_id)
    except Exception:
        cache = {}
    need_api = [j for j in jobs if j.get("url") not in cache]
    cached = len(jobs) - len(need_api)

    print()
    print("     Répartition des offres retenues (score P1) :")
    for threshold in (9, 8, 7, 6, 5):
        n_tot = sum(1 for j in jobs if (j.get("score_p1") or 0) >= threshold)
        n_api = sum(1 for j in need_api if (j.get("score_p1") or 0) >= threshold)
        if n_tot:
            print(f"       >= {threshold}/10 : {n_tot:>3} offre(s)  ({n_api} appel(s) API)")
    if cached:
        print(f"     {cached} offre(s) déjà en cache — enrichies gratuitement")
    print(f"     {len(need_api)} offre(s) nécessitent un crédit RapidAPI (50/mois)")

    if not need_api:
        return None  # rien à facturer, le cache suffit

    # Non interactif (cron, n8n, sortie redirigée) : ne pas bloquer
    if not sys.stdin.isatty():
        print("     (mode non interactif — toutes les offres sont enrichies)")
        return None

    print()
    print(f"     Combien d'offres enrichir via l'API ? "
          f"[Entrée = toutes ({len(need_api)}), 0 = cache uniquement]")
    while True:
        try:
            answer = input("     Nombre d'appels API > ").strip()
        except (EOFError, KeyboardInterrupt):
            print("\n     → interrompu, enrichissement du cache uniquement")
            return 0
        if answer == "":
            return None
        if answer.isdigit():
            n = int(answer)
            if n > len(need_api):
                print(f"     Seules {len(need_api)} offres ont besoin d'un appel — on prendra ce nombre.")
                return len(need_api)
            return n
        print("     Entre un nombre (ou Entrée pour tout enrichir, 0 pour aucun appel).")


def run_test_mode():
    print("\n=== MODE TEST ===\n")
    return [
        {
            "id": "test_1", "source": "test",
            "title": "Head of Operations", "company": "Mobility Scale-up",
            "location": "Brussels, Belgium", "salary": "110-130k€",
            "description": "Série B, 80 personnes. Cherche Head of Ops pour piloter une équipe de 15, déployer des OKRs et automatiser nos process. Stack: SQL, Notion, Zapier. Mobilité durable.",
            "url": "https://linkedin.com/jobs/view/test1", "collected_at": "",
        },
        {
            "id": "test_2", "source": "test",
            "title": "Senior Software Engineer", "company": "Big Corp SA",
            "location": "Paris, France", "salary": "70-85k€",
            "description": "Développeur Python senior pour rejoindre notre équipe backend. 5 ans d'expérience requis en Django/FastAPI.",
            "url": "https://linkedin.com/jobs/view/test2", "collected_at": "",
        },
        {
            "id": "test_3", "source": "test",
            "title": "Chief of Staff", "company": "AI Startup (confidentiel)",
            "location": "Hybrid - Belgium", "salary": "",
            "description": "Nous cherchons un bras droit du CEO pour une startup IA en hypercroissance. Profil ops + product, à l'aise avec la data et les outils IA.",
            "url": "https://linkedin.com/jobs/view/test3", "collected_at": "",
        },
        {
            "id": "test_4", "source": "test",
            "title": "Country Services Manager - Belgium", "company": "Eaton",
            "location": "Bruxelles", "salary": "",
            "description": "",  # description vide — pour tester la passe 1 → enrichissement → passe 2
            "url": "https://linkedin.com/jobs/view/test4", "collected_at": "",
        },
    ]


def run_rescore_p1():
    """
    Récupère depuis le Sheets toutes les lignes dont Date P1 est vide,
    relance le scoring P1 et met à jour les colonnes Date P1 / Score P1 / Résumé P1 / Go P2?.
    Ne touche pas aux colonnes avant (Date ajout, ID, Date offre) ni aux colonnes manuelles.
    """
    service = get_sheets_service()
    sid = get_or_create_spreadsheet(service, SPREADSHEET_ID)

    print("\n[Rescore P1] Lecture du Sheets (lignes sans Date P1)...")
    last_col = _col_letter(len(COLUMNS) - 1)
    result = service.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{TAB_NAME}!A2:{last_col}"
    ).execute()
    rows = result.get("values", [])

    def col(name):
        idx = COLUMNS.index(name)
        return lambda row: row[idx] if idx < len(row) else ""

    get_date_p1  = col("Date P1")
    get_url      = col("URL")
    get_title    = col("Titre")
    get_company  = col("Entreprise")
    get_location = col("Localisation")
    get_salary   = col("Salaire affiché")
    get_date_off = col("Date offre")
    get_go_p2    = col("Go P2?")

    from sheets_output import ARCHIVE_MARK
    to_rescore = []
    for i, row in enumerate(rows):
        if get_date_p1(row):
            continue
        # Offres hors fenêtre de scoring (--score-days) : gardées pour l'analyse, jamais scorées
        if get_go_p2(row) == ARCHIVE_MARK:
            continue
        url = get_url(row)
        if not url:
            continue
        to_rescore.append({
            "sheet_row": i + 2,
            "id": f"p1rescore_{i}",
            "url": url,
            "title": get_title(row),
            "company": get_company(row),
            "location": get_location(row),
            "salary": get_salary(row),
            "email_date": get_date_off(row),
            "description": "",
            "source": "sheets_rescore_p1",
            "collected_at": "",
        })

    if not to_rescore:
        print("[Rescore P1] Aucune ligne sans Date P1.")
        return

    print(f"[Rescore P1] {len(to_rescore)} ligne(s) à scorer :")
    for j in to_rescore:
        print(f"  ligne {j['sheet_row']} | {j['title']} @ {j['company']}")

    from scorer import score_all_jobs, PRE_ENRICHMENT_THRESHOLD
    scored = score_all_jobs(to_rescore, verbose=True, pass2=False)
    p1_date = now_stamp()

    url_to_row = {j["url"]: j["sheet_row"] for j in to_rescore}

    # Collecte tous les updates en une seule liste, puis un seul batchUpdate
    # (évite le 429 Sheets : 60 write requests/min si on fait 1 requête par ligne)
    all_updates = []
    log_lines = []
    failed = 0
    for job in scored:
        d = job.to_dict()
        if d.get("p1_failed"):
            failed += 1
            print(f"[Rescore P1] Erreur Claude — {d['title']} @ {d['company']} (Date P1 non écrite, sera retenté)")
            continue
        d["score_p1"] = job.score_total
        d["date_scoring_p1"] = p1_date
        url = d.get("url", "")
        row_num = url_to_row.get(url)
        if not row_num:
            continue
        all_updates.extend(job_to_p1_updates(d, row_num))
        score = d.get("score_p1", "?")
        reason = d.get("reject_reason") or d.get("p1_reason", "")
        log_lines.append(f"[Rescore P1] Ligne {row_num} — {score}/10 — {d['title']} @ {d['company']} | {reason}")

    # Découpe en sous-batches de 1000 ranges (limite Sheets API) avec pause entre chacun
    import time as _time
    SHEETS_BATCH = 1000
    for i in range(0, len(all_updates), SHEETS_BATCH):
        chunk = all_updates[i:i + SHEETS_BATCH]
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=sid,
            body={"valueInputOption": "USER_ENTERED", "data": chunk},
        ).execute()
        if i + SHEETS_BATCH < len(all_updates):
            _time.sleep(1)

    for line in log_lines:
        print(line)
    print(f"\n[Rescore P1] {len(log_lines)} ligne(s) mises à jour.")
    if failed:
        print(f"[Rescore P1] {failed} offre(s) non scorées (erreur Claude) — relancer --rescore-p1 pour les retenter.")


def run_rescore_p2(min_score: int, enrich_limit: int = None, force: bool = False, only_id: str = "",
                   from_date: str = "", p2_before: str = "", check_online: bool = True, mode: str = "run"):
    """
    Récupère depuis le Sheets les lignes éligibles, les enrichit et les rescore en P2.
    only_id      : si fourni, cible uniquement la ligne avec cet ID LinkedIn (implique force=True).
    from_date    : AAAA-MM-JJ — ignore les offres dont la Date offre est antérieure.
    p2_before    : AAAA-MM-JJ — avec force, ne rescore que les offres sans P2 ou dont la Date P2
                   est antérieure (les P2 plus récentes ont déjà le profil actuel).
    check_online : vérifie sur LinkedIn (gratuit) que l'offre est encore ouverte.
    mode :
      "count" : décompte instantané depuis le Sheets, sans vérification LinkedIn ni écriture
      "check" : vérifie sur LinkedIn et écrit Statut offre (Ouverte / Fermée / Supprimée), puis décompte
      "run"   : vérifie (sauf vérification de moins de 24 h), écrit le statut, enrichit et score en P2
    """
    from sheets_output import _linkedin_id, mark_offer_status, OFFER_STATUS_OPEN, offer_check_is_fresh

    service = get_sheets_service()
    sid = get_or_create_spreadsheet(service, SPREADSHEET_ID)

    if only_id:
        label = f"ID LinkedIn = {only_id}"
    elif force:
        label = "avec ou sans P2"
    else:
        label = "sans P2"
    print(f"\n[Rescore P2] Lecture du Sheets (Score P1 >= {min_score}, {label})...")
    result = service.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{TAB_NAME}!A2:{_col_letter(len(COLUMNS) - 1)}"
    ).execute()
    rows = result.get("values", [])

    def col(name):
        idx = COLUMNS.index(name)
        return lambda row: row[idx] if idx < len(row) else ""

    get_score_p1     = col("Score P1 /10")
    get_date_p2      = col("Date P2")
    get_url          = col("URL")
    get_title        = col("Titre")
    get_company      = col("Entreprise")
    get_location     = col("Localisation")
    get_salary       = col("Salaire affiché")
    get_email_date   = col("Date offre")
    get_offer_status = col("Statut offre")
    get_status_date  = col("Date statut offre")
    get_description  = col("Description offre")

    already_gone = 0
    to_rescore = []
    for i, row in enumerate(rows):
        score_p1_raw = get_score_p1(row)
        date_p2 = get_date_p2(row)
        url = get_url(row)
        status = get_offer_status(row)

        if only_id:
            if _linkedin_id(url) != only_id:
                continue
        else:
            if not score_p1_raw:
                continue
            if date_p2 and not force:
                continue
            # Date P2 au format 'AAAA-MM-JJ HH:MM' : la comparaison de chaînes suffit
            if date_p2 and p2_before and date_p2[:10] >= p2_before:
                continue
            try:
                score_p1 = int(score_p1_raw)
            except ValueError:
                continue
            if score_p1 < min_score:
                continue
            # Date offre au format AAAA-MM-JJ : la comparaison de chaînes suffit.
            # Sans date, on ne peut pas garantir que l'offre est récente → ignorée.
            if from_date and get_email_date(row)[:10] < from_date:
                continue
            # Déjà constatée fermée ou supprimée : une offre close ne rouvre pas,
            # ni revérifiée ni rescorée (--rescore-id passe outre).
            if status and status != OFFER_STATUS_OPEN:
                already_gone += 1
                continue
        # Offre de cabinet résumée en une ligne : rien de plus à donner à la P2
        if not is_linkedin_offer(url) and not has_full_description(get_description(row)):
            continue
        try:
            score_p1 = int(score_p1_raw) if score_p1_raw else 0
        except ValueError:
            score_p1 = 0
        to_rescore.append({
            "sheet_row": i + 2,  # 1-indexed, +1 pour header
            "id": f"rescore_{i}",
            "score_p1": score_p1,
            "url": url,
            "title": get_title(row),
            "company": get_company(row),
            "location": get_location(row),
            "salary": get_salary(row),
            "email_date": get_email_date(row),
            "offer_status": status,
            "offer_status_date": get_status_date(row),
            # Offre d'un email de cabinet : la description vient de l'email (déjà dans le
            # Sheets) ; une offre LinkedIn la reprend du cache API ou de RapidAPI.
            "description": "" if is_linkedin_offer(url) else get_description(row),
            "source": "sheets_rescore",
            "collected_at": "",
        })

    if from_date and not only_id:
        print(f"[Rescore P2] Filtre : Date offre >= {from_date}")
    if p2_before and not only_id:
        print(f"[Rescore P2] Filtre : sans P2 ou Date P2 < {p2_before}")
    if already_gone:
        print(f"[Rescore P2] {already_gone} offre(s) déjà marquée(s) fermée(s)/supprimée(s) (col. Statut offre) — ignorées")
    if not to_rescore:
        print("[Rescore P2] Aucune offre à rescorer.")
        return

    # Offres fermées ou supprimées sur LinkedIn : inutile de payer un crédit RapidAPI
    # et un appel Claude pour une offre à laquelle on ne peut plus postuler.
    # Chaque vérification est écrite dans le Sheets (Ouverte comprise) : une offre
    # vue ouverte il y a moins de 24 h n'est pas revérifiée par le run qui suit.
    if mode != "count" and check_online and not only_id:
        from job_api import check_linkedin_statuses
        # Une offre vue ouverte il y a moins de 24 h n'est pas revérifiée (ni en
        # --check-offer-open ni en --rescore-p2) : seules les offres jamais vérifiées,
        # restées inconnues ou vérifiées il y a plus de 24 h repassent par LinkedIn.
        # Les offres reçues par email d'un cabinet n'ont pas de page LinkedIn : jamais vérifiées.
        to_check = [j for j in to_rescore
                    if is_linkedin_offer(j["url"])
                    and not (j["offer_status"] == OFFER_STATUS_OPEN and offer_check_is_fresh(j["offer_status_date"]))]
        n_email = sum(1 for j in to_rescore if not is_linkedin_offer(j["url"]))
        n_fresh = len(to_rescore) - len(to_check) - n_email
        if n_fresh:
            print(f"[Rescore P2] {n_fresh} offre(s) vérifiée(s) ouverte(s) il y a moins de 24 h — pas revérifiée(s)")
        if n_email:
            print(f"[Rescore P2] {n_email} offre(s) reçue(s) par email d'un cabinet — pas de vérification LinkedIn")
        statuses, reasons = {}, {}
        if to_check:
            print(f"\n[Rescore P2] Vérification sur LinkedIn ({len(to_check)} offres, gratuit, ~1 s/offre)...")
            statuses, reasons = check_linkedin_statuses(to_check)
        gone = [j for j in to_check if statuses.get(j["url"]) in ("closed", "removed")]
        unknown = sum(1 for j in to_check if statuses.get(j["url"]) == "unknown")
        opened = sum(1 for j in to_check if statuses.get(j["url"]) == "online")
        if to_check:
            print(f"[Rescore P2] Résultat : {opened} ouverte(s), {len(gone)} fermée(s)/supprimée(s), {unknown} inconnue(s)")
        if gone:
            print(f"[Rescore P2] Offres plus en ligne, ignorées :")
            for j in gone:
                label = "fermée" if statuses[j["url"]] == "closed" else "supprimée"
                print(f"  {label:9} | ligne {j['sheet_row']} | {j.get('email_date','')[:10]} | {j['title']} @ {j['company']}")
        if unknown:
            print(f"[Rescore P2] {unknown} offre(s) au statut inconnu (LinkedIn n'a pas donné de réponse exploitable, "
                  f"même au 2e essai) — conservées, non marquées, revérifiées au prochain passage :")
            for j in to_check:
                if statuses.get(j["url"]) == "unknown":
                    print(f"  {reasons.get(j['url'], '?'):22} | ligne {j['sheet_row']} | {j['title']} @ {j['company']}")
        marks = [(j["sheet_row"], statuses[j["url"]]) for j in to_check
                 if statuses.get(j["url"]) in ("online", "closed", "removed")]
        if marks:
            n = mark_offer_status(service, sid, marks)
            print(f"[Rescore P2] {n} ligne(s) mises à jour dans le Sheets (Statut offre, Date statut offre, Motif statut offre)")
        to_rescore = [j for j in to_rescore if j not in gone]
        if not to_rescore:
            print("[Rescore P2] Aucune offre encore en ligne.")
            return

    # L'enrichissement consomme la liste dans l'ordre : avec --enrich-limit, les crédits
    # vont aux premières offres. On met donc en tête les meilleurs scores P1, puis les
    # plus récentes (plus de chances d'être encore ouvertes à la candidature).
    to_rescore.sort(key=lambda j: (j["score_p1"], j.get("email_date", "")), reverse=True)

    if mode != "run" or len(to_rescore) <= 60:
        what = "à traiter" if mode == "run" else "restantes, à scorer en P2 (ouvertes ou non vérifiées)"
        print(f"\n[Rescore P2] {len(to_rescore)} offre(s) {what} :")
        for j in to_rescore:
            st = f" | {j['offer_status'] or 'non vérifiée'}" if mode == "count" else ""
            print(f"  ligne {j['sheet_row']} | P1 {j['score_p1']}/10 | {j.get('email_date','')[:10]}{st} | {j['title']} @ {j['company']}")

    # Décompte : seules les offres absentes du cache consomment un crédit RapidAPI
    from job_api import get_api_cache
    from scorer import MODEL_P2
    cache = get_api_cache(service, sid)
    from_email = [j for j in to_rescore if not is_linkedin_offer(j["url"])]
    cached = sum(1 for j in to_rescore if j["url"] in cache)
    need_credit = len(to_rescore) - cached - len(from_email)
    credits_used = need_credit if enrich_limit is None else min(need_credit, enrich_limit)
    print(f"\n[Rescore P2] Décompte :")
    print(f"  {len(to_rescore)} offre(s) à scorer en P2 ({MODEL_P2})")
    if mode == "count":
        verified = sum(1 for j in to_rescore if j["offer_status"] == OFFER_STATUS_OPEN)
        print(f"  dont {verified} vérifiée(s) ouverte(s), {len(to_rescore) - verified} jamais vérifiée(s) sur LinkedIn"
              f" (--check-offer-open pour écarter les fermées)")
    print(f"  {cached} déjà dans le cache API (0 crédit)")
    if from_email:
        print(f"  {len(from_email)} reçue(s) par email d'un cabinet, description déjà connue (0 crédit)")
    print(f"  {need_credit} à enrichir via RapidAPI → {credits_used} crédit(s) utilisé(s)"
          + (f" (plafonné par --enrich-limit {enrich_limit})" if enrich_limit is not None and need_credit > enrich_limit else ""))
    print(f"  Coût Claude estimé : ~{0.04 * (cached + credits_used + len(from_email)):.2f} $ (~0,04 $ par offre)")
    print(f"  Crédits restants ce mois-ci : python main.py --api-quota")
    if mode != "run":
        print(f"\n[Rescore P2] Aucune offre enrichie ni scorée. Pour lancer : même commande avec --rescore-p2 à la place de --{'count-only' if mode == 'count' else 'check-offer-open'}")
        return

    # Enrichissement
    linkedin_jobs = [j for j in to_rescore if is_linkedin_offer(j["url"])]
    if linkedin_jobs:
        print(f"\n[Rescore P2] Enrichissement ({len(linkedin_jobs)} offres)...")
        linkedin_jobs = enrich_jobs_with_api(
            linkedin_jobs,
            max_jobs=enrich_limit,
            sheets_service=service,
            spreadsheet_id=sid,
        )
    to_rescore = linkedin_jobs + from_email

    has_desc = [j for j in to_rescore if has_full_description(j.get("description", ""))]
    no_desc  = [j for j in to_rescore if not has_full_description(j.get("description", ""))]
    if no_desc:
        print(f"[Rescore P2] {len(no_desc)} offre(s) sans description (pas d'appel P2) :")
        for j in no_desc:
            print(f"  {j['title']} @ {j['company']}")

    if not has_desc:
        print("[Rescore P2] Aucune description disponible — arrêt.")
        return

    # Scoring P2
    print(f"\n[Rescore P2] Scoring P2 sur {len(has_desc)} offre(s)...")
    from scorer import score_pass2
    rescored = score_pass2(has_desc, verbose=True)
    p2_date = now_stamp()

    # Index url → sheet_row pour mise à jour
    url_to_row = {j["url"]: j["sheet_row"] for j in to_rescore}

    last_col = _col_letter(len(COLUMNS) - 1)
    updated = 0
    for scored in rescored:
        d = scored.to_dict()
        d["scored_p2"] = True
        d["date_scoring_p2"] = p2_date
        url = d.get("url", "")
        row_num = url_to_row.get(url)
        if not row_num:
            print(f"[Rescore P2] URL introuvable dans le Sheets : {url}")
            continue
        if d.get("p2_failed"):
            print(f"[Rescore P2] Ligne {row_num} ignorée (erreur P2) — {d['title']} @ {d['company']}")
            continue
        updates = job_to_p2_updates(d, row_num)
        service.spreadsheets().values().batchUpdate(
            spreadsheetId=sid,
            body={"valueInputOption": "USER_ENTERED", "data": updates},
        ).execute()
        reco = d.get("recommendation", "")
        print(f"[Rescore P2] Ligne {row_num} mise à jour — {d['title']} @ {d['company']} → {d.get('score_total','?')}/10 {reco}")
        updated += 1

    print(f"\n[Rescore P2] {updated} ligne(s) mises à jour dans le Sheets.")


def run_answer_questions(linkedin_id: str):
    """
    Lit les questions Q1/Q2/Q3 depuis le Sheets pour l'offre donnée,
    appelle Claude Sonnet pour y répondre, écrit les réponses en retour.
    """
    from question_answerer import answer_questions_for_job

    service = get_sheets_service()
    sid = get_or_create_spreadsheet(service, SPREADSHEET_ID)

    print(f"\n[Questions] Lecture du Sheets pour ID LinkedIn = {linkedin_id}...")
    result = service.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{TAB_NAME}!A2:{_col_letter(len(COLUMNS)-1)}"
    ).execute()
    rows = result.get("values", [])

    def col(name):
        idx = COLUMNS.index(name)
        return lambda row: row[idx] if idx < len(row) else ""

    get_url         = col("URL")
    get_title       = col("Titre")
    get_company     = col("Entreprise")
    get_location    = col("Localisation")
    get_salary      = col("Salaire affiché")
    get_industry    = col("Secteur")
    get_size        = col("Taille entreprise")
    get_seniority   = col("Séniorité")
    get_summary     = col("Résumé")
    get_strengths   = col("Points forts")
    get_co_desc     = col("Description entreprise")
    get_desc        = col("Description offre")
    get_q1          = col("Question 1")
    get_q2          = col("Question 2")
    get_q3          = col("Question 3")

    target_row = None
    target_data = None
    for i, row in enumerate(rows):
        url = get_url(row)
        if _linkedin_id(url) == linkedin_id:
            target_row = i + 2  # 1-indexed + header
            target_data = row
            break

    if not target_row:
        print(f"[Questions] ID LinkedIn {linkedin_id} introuvable dans le Sheets.")
        return

    job = {
        "title":               get_title(target_data),
        "company":             get_company(target_data),
        "location":            get_location(target_data),
        "salary":              get_salary(target_data),
        "company_industry":    get_industry(target_data),
        "company_size":        get_size(target_data),
        "seniority_level":     get_seniority(target_data),
        "summary":             get_summary(target_data),
        "strengths":           get_strengths(target_data),
        "company_description": get_co_desc(target_data),
        "description":         get_desc(target_data),
    }

    questions = [get_q1(target_data), get_q2(target_data), get_q3(target_data)]
    active = [q for q in questions if q and q.strip()]
    if not active:
        print(f"[Questions] Aucune question remplie pour cette offre (colonnes Question 1/2/3 vides).")
        return

    print(f"[Questions] {len(active)} question(s) trouvée(s) pour : {job['title']} @ {job['company']}")
    for i, q in enumerate(active):
        print(f"  Q{i+1}: {q}")

    responses = answer_questions_for_job(job, questions)

    # Écriture des réponses dans le Sheets
    updates = []
    for resp_key, col_name in [("response_1", "Response 1"), ("response_2", "Response 2"), ("response_3", "Response 3")]:
        col_letter = _col_letter(COLUMNS.index(col_name))
        updates.append({
            "range": f"{TAB_NAME}!{col_letter}{target_row}",
            "values": [[responses[resp_key]]],
        })

    service.spreadsheets().values().batchUpdate(
        spreadsheetId=sid,
        body={"valueInputOption": "USER_ENTERED", "data": updates},
    ).execute()

    print(f"\n[Questions] Réponses écrites dans la ligne {target_row} :")
    for i, (resp_key, _) in enumerate([("response_1", ""), ("response_2", ""), ("response_3", "")]):
        r = responses[resp_key]
        if r:
            print(f"\n  Q{i+1}: {questions[i]}")
            print(f"  → {r}")


CV_BASE_DIR = Path(__file__).parent / "cv" / "base"
CV_BUSINESS_SYSTEMS = CV_BASE_DIR / "CV - Business Systems.docx"
CV_GENERAL_MANAGER = CV_BASE_DIR / "CV - General Manager.docx"
# Titres de direction générale / opérations : on part alors du CV General Manager.
# Tous les autres rôles (Business Systems, AI, Product Builder…) partent du CV Business Systems.
GENERAL_MANAGER_TITLE_KEYWORDS = (
    "general manager", "managing director", "country manager", "ceo", "coo",
    "chief operating", "head of operations", "director of operations", "vp operations",
    "directeur général", "directeur des opérations",
)


def pick_base_cv(title: str) -> Path:
    """CV de base à joindre au prompt d'adaptation, selon le titre du poste."""
    t = title.lower()
    if any(re.search(rf"\b{re.escape(k)}\b", t) for k in GENERAL_MANAGER_TITLE_KEYWORDS):
        return CV_GENERAL_MANAGER
    return CV_BUSINESS_SYSTEMS


def run_adapt_cv(linkedin_id: str):
    """
    Lit le contexte de l'offre depuis le Sheets + profile_memo.md,
    compose un prompt d'adaptation CV prêt à coller dans l'interface Claude avec le CV de base
    choisi par pick_base_cv() (cv/base/), et l'écrit dans l'onglet 'Adapt CV' du Sheets.
    """
    service = get_sheets_service()
    sid = get_or_create_spreadsheet(service, SPREADSHEET_ID)

    print(f"\n[Adapt CV] Lecture du Sheets pour ID LinkedIn = {linkedin_id}...")
    result = service.spreadsheets().values().get(
        spreadsheetId=sid, range=f"{TAB_NAME}!A2:{_col_letter(len(COLUMNS)-1)}"
    ).execute()
    rows = result.get("values", [])

    def col(name):
        idx = COLUMNS.index(name)
        return lambda row: row[idx] if idx < len(row) else ""

    get_url        = col("URL")
    get_title      = col("Titre")
    get_company    = col("Entreprise")
    get_location   = col("Localisation")
    get_salary     = col("Salaire affiché")
    get_salary_est = col("Salaire estimé")
    get_size       = col("Taille entreprise")
    get_industry   = col("Secteur")
    get_seniority  = col("Séniorité")
    get_funding    = col("Funding / Type")
    get_co_desc    = col("Description entreprise")
    get_desc       = col("Description offre")
    get_summary    = col("Résumé")
    get_strengths  = col("Points forts")
    get_red_flags  = col("Red flags")
    get_dutch      = col("Dutch Required?")
    get_score_p2   = col("Score P2 /10")
    get_reco       = col("Reco P2")

    target_row = None
    target_data = None
    for i, row in enumerate(rows):
        if _linkedin_id(get_url(row)) == linkedin_id:
            target_row = i + 2
            target_data = row
            break

    if not target_row:
        print(f"[Adapt CV] ID LinkedIn {linkedin_id} introuvable dans le Sheets.")
        return

    title    = get_title(target_data)
    company  = get_company(target_data)
    location = get_location(target_data)

    print(f"[Adapt CV] Offre trouvée : {title} @ {company} (ligne {target_row})")
    base_cv = pick_base_cv(title)
    if not base_cv.exists():
        print(f"[Adapt CV] Attention : CV de base introuvable ({base_cv})")

    # Lecture du profile_memo.md
    memo_path = Path(__file__).parent / "cv" / "profile_memo.md"
    profile_memo = memo_path.read_text(encoding="utf-8") if memo_path.exists() else ""

    # Composition du prompt
    now = now_stamp()
    prompt = f"""Tu es un expert en recrutement et en rédaction de CV.
Je t'envoie mon CV ({base_cv.name} en pièce jointe) et le contexte d'une offre d'emploi.
Adapte mon CV à cette offre en :
1. Reformulant le titre et l'accroche pour matcher le rôle et l'entreprise
2. Réordonnant et reformulant les bullet points de chaque expérience pour mettre en avant ce qui est le plus pertinent pour ce poste
3. Gardant strictement la même mise en page, les mêmes sections, le même nombre de pages

CONTRAINTES ABSOLUES :
- Ne pas inventer de faits ou d'expériences non présentes dans le CV original
- Garder exactement la même structure et mise en page (1 page)
- Ne pas supprimer d'expériences, seulement les reformuler / réordonner les bullets
- Retourner un fichier Word (.docx) modifié, pas du texte brut
- Ne pas mentionner les éléments marqués "NE PAS CITER EN CANDIDATURE" dans profile_memo

---

## OFFRE D'EMPLOI

**Poste :** {title}
**Entreprise :** {company}
**Localisation :** {location}
**Salaire affiché :** {get_salary(target_data) or "Non précisé"}
**Salaire estimé :** {get_salary_est(target_data) or "Non précisé"}
**Séniorité :** {get_seniority(target_data) or "Non précisé"}
**Taille entreprise :** {get_size(target_data) or "Non précisé"}
**Secteur :** {get_industry(target_data) or "Non précisé"}
**Funding / Type :** {get_funding(target_data) or "Non précisé"}
**Dutch required :** {get_dutch(target_data) or "Non mentionné"}
**Score P2 :** {get_score_p2(target_data) or "N/A"}/10 — {get_reco(target_data) or ""}

**Description entreprise :**
{get_co_desc(target_data) or "Non disponible"}

**Description complète du poste :**
{get_desc(target_data) or "Non disponible"}

**Analyse P2 — Résumé :**
{get_summary(target_data) or "Non disponible"}

**Points forts :**
{get_strengths(target_data) or "Non disponible"}

**Red flags :**
{get_red_flags(target_data) or "Aucun"}

---

## MON PROFIL (contexte interne — ne pas citer directement)

{profile_memo}

---

Génère le CV adapté en .docx en respectant strictement les contraintes ci-dessus.
"""

    label = f"{company} — {title}"
    sheets_url = write_adapt_cv_prompt(service, sid, linkedin_id, label, prompt)

    # Met à jour la colonne "Adapt CV" dans l'onglet Offres avec la date
    adapt_cv_col = _col_letter(COLUMNS.index("Adapt CV"))
    adapted_cv_col = _col_letter(COLUMNS.index("Adapted CV"))
    service.spreadsheets().values().batchUpdate(
        spreadsheetId=sid,
        body={"valueInputOption": "RAW", "data": [
            {"range": f"{TAB_NAME}!{adapt_cv_col}{target_row}", "values": [[now]]},
            {"range": f"{TAB_NAME}!{adapted_cv_col}{target_row}", "values": [[f"Voir onglet 'Adapt CV' — {label}"]]},
        ]},
    ).execute()

    print(f"[Adapt CV] Prompt écrit dans l'onglet 'Adapt CV' du Sheets.")
    print(f"[Adapt CV] Ouvre le Sheets, va dans l'onglet 'Adapt CV', copie le prompt de la ligne '{label}',")
    print(f"           colle-le dans l'interface Claude avec ce CV en pièce jointe : {base_cv}")
    print(f"[Adapt CV] {sheets_url}")


def main():
    parser = argparse.ArgumentParser(description="Job Scanner — trouve les offres qui te correspondent")
    parser.add_argument("--days", type=int, default=1, help="Nombre de jours à couvrir (défaut: 1)")
    parser.add_argument("--from-day", type=int, default=0,
                        help="Décalage de départ en jours (ex: --from-day 15 --days 7 = J-15 à J-8)")
    parser.add_argument("--test", action="store_true", help="Mode test avec offres fictives")
    parser.add_argument("--test-one", type=str, default="", metavar="URL",
                        help="Teste le pipeline complet sur une seule URL LinkedIn")
    parser.add_argument("--no-enrich", action="store_true", help="Désactive l'enrichissement via API")
    parser.add_argument("--no-agency-emails", action="store_true",
                        help="Ne lit que les alertes LinkedIn, pas les emails des cabinets (agency_emails.py)")
    parser.add_argument("--only-agency-emails", action="store_true",
                        help="Ne lit que les emails des cabinets, pas les alertes LinkedIn")
    parser.add_argument("--no-veille", action="store_true",
                        help=f"Ne lit pas l'onglet « {VEILLE_TAB} » (offres trouvées sur le web par la tâche planifiée Claude)")
    parser.add_argument("--score-days", type=int, default=None, metavar="N",
                        help="Score seulement les offres des N derniers jours (Date offre) ; les plus anciennes "
                             "sont écrites dans le Sheets sans scoring (Go P2? = ARCHIVE), pour l'analyse")
    parser.add_argument("--enrich-limit", type=int, default=None, metavar="N",
                        help="Limite le nombre d'appels API réels (ex: --enrich-limit 1 pour tester)")
    parser.add_argument("--no-sheets", action="store_true", help="N'écrit pas dans Google Sheets")
    parser.add_argument("--output-json", type=str, help="Sauvegarde les résultats en JSON")
    parser.add_argument("--rescore-p2", action="store_true",
                        help="Enrichit et rescore en P2 toutes les lignes Sheets sans Date scoring P2")
    parser.add_argument("--rescore-min-score", type=int, default=5, metavar="N",
                        help="Score P1 minimum pour --rescore-p2 (défaut: 5, même seuil que le scan)")
    parser.add_argument("--rescore-force", action="store_true",
                        help="Rescore même les lignes qui ont déjà une P2")
    parser.add_argument("--rescore-id", type=str, default="", metavar="LINKEDIN_ID",
                        help="Rescore uniquement l'offre avec cet ID LinkedIn (implique --rescore-force)")
    parser.add_argument("--rescore-from-date", type=str, default="", metavar="AAAA-MM-JJ",
                        help="--rescore-p2 : ignore les offres dont la Date offre est antérieure")
    parser.add_argument("--rescore-p2-before", type=str, default="", metavar="AAAA-MM-JJ",
                        help="--rescore-p2 : rescore les offres sans P2 ou dont la Date P2 est antérieure "
                             "(implique --rescore-force ; les P2 plus récentes sont gardées)")
    parser.add_argument("--no-online-check", action="store_true",
                        help="--rescore-p2 : ne vérifie pas sur LinkedIn si l'offre est encore en ligne")
    parser.add_argument("--count-only", action="store_true",
                        help="Décompte instantané des offres que --rescore-p2 traiterait (crédits RapidAPI, coût Claude), "
                             "sans vérification LinkedIn ni écriture. Mêmes filtres que --rescore-p2")
    parser.add_argument("--check-offer-open", action="store_true",
                        help="Vérifie sur LinkedIn (gratuit) que les offres sont encore ouvertes et écrit Statut offre, "
                             "puis affiche le décompte — sans enrichir ni scorer. Mêmes filtres que --rescore-p2")
    parser.add_argument("--rescore-p1", action="store_true",
                        help="Score en P1 toutes les lignes du Sheets dont Date P1 est vide (sans collecter les emails)")
    parser.add_argument("--p1-only", action="store_true",
                        help="Collecte + P1 + écriture Sheets, sans enrichissement RapidAPI ni P2")
    parser.add_argument("--api-quota", action="store_true",
                        help="Affiche le quota RapidAPI restant (crédits du mois) et quitte")
    parser.add_argument("--claude-usage", action="store_true",
                        help="Affiche la dépense API Claude par modèle (mois en cours). Nécessite ANTHROPIC_ADMIN_KEY dans .env")
    parser.add_argument("--usage-since", type=str, default="", metavar="AAAA-MM-JJ",
                        help="--claude-usage : date de début (ex : date de la dernière recharge)")
    parser.add_argument("--credit", type=float, default=None, metavar="DOLLARS",
                        help="--claude-usage : montant rechargé, pour estimer le solde restant")
    parser.add_argument("--answer-questions", type=str, default="", metavar="LINKEDIN_ID",
                        help="Lit les questions Q1/Q2/Q3 du Sheets et génère les réponses avec Claude Sonnet")
    parser.add_argument("--adapt-cv", type=str, default="", metavar="LINKEDIN_ID",
                        help="Compose un prompt d'adaptation CV pour l'offre donnée et l'écrit dans l'onglet 'Adapt CV'")
    args = parser.parse_args()

    mode = next(
        (name for name in ("answer_questions", "adapt_cv", "api_quota", "claude_usage", "rescore_p1",
                           "count_only", "check_offer_open", "rescore_p2", "rescore_id", "test_one", "test")
         if getattr(args, name, None)),
        "scan",
    ).replace("_", "-")
    log_path = start_run_log(mode)

    print("=" * 60)
    print("JOB SCANNER")
    print(f"Log : {log_path}")
    print("=" * 60)

    if args.answer_questions:
        run_answer_questions(args.answer_questions)
        return

    if args.adapt_cv:
        run_adapt_cv(args.adapt_cv)
        return

    if args.api_quota:
        from job_api import get_quota_status
        q = get_quota_status()
        if not q:
            print("\n[Quota] Impossible de lire le quota (RAPIDAPI_KEY absente ou API injoignable)")
        else:
            rem, lim = q["remaining"], q["limit"]
            print(f"\n[Quota RapidAPI] {rem}/{lim} requête(s) restante(s) ce mois-ci")
            if rem == 0:
                print("[Quota] Épuisé — l'enrichissement utilisera uniquement le cache.")
                print("[Quota] Le quota se renouvelle mensuellement (date d'abonnement RapidAPI).")
            elif rem < 10:
                print("[Quota] Bientôt épuisé — pense à --enrich-limit pour cibler les meilleures offres.")
        return

    if args.claude_usage:
        if args.usage_since:
            try:
                datetime.strptime(args.usage_since, "%Y-%m-%d")
            except ValueError:
                print(f"\n--usage-since attend une date AAAA-MM-JJ (reçu : {args.usage_since})")
                return
        from claude_usage import run_claude_usage
        run_claude_usage(since=args.usage_since, credit=args.credit)
        return

    if args.rescore_p1:
        run_rescore_p1()
        return

    if args.rescore_p2 or args.rescore_id or args.count_only or args.check_offer_open:
        for flag, value in (("--rescore-from-date", args.rescore_from_date),
                            ("--rescore-p2-before", args.rescore_p2_before)):
            if value:
                try:
                    datetime.strptime(value, "%Y-%m-%d")
                except ValueError:
                    print(f"\n{flag} attend une date AAAA-MM-JJ (reçu : {value})")
                    return
        run_rescore_p2(
            min_score=args.rescore_min_score,
            enrich_limit=args.enrich_limit,
            force=args.rescore_force or bool(args.rescore_id) or bool(args.rescore_p2_before),
            only_id=args.rescore_id,
            from_date=args.rescore_from_date,
            p2_before=args.rescore_p2_before,
            check_online=not args.no_online_check,
            mode="count" if args.count_only else "check" if args.check_offer_open else "run",
        )
        return

    if args.only_agency_emails and args.no_agency_emails:
        print("\n--only-agency-emails et --no-agency-emails s'excluent : choisir l'un des deux.")
        return

    # --- Chargement de l'état du Sheets (avant la collecte : un email de cabinet
    # déjà traité ne repasse pas par l'extraction Claude) ---
    existing_ids: set = set()
    p2_done_ids: set = set()
    offer_keys: dict = {}
    if not args.no_sheets and not args.test and not args.test_one:
        try:
            _svc_pre = get_sheets_service()
            _sid_pre = get_or_create_spreadsheet(_svc_pre, SPREADSHEET_ID)
            existing_ids, p2_done_ids = get_sheets_job_state(_svc_pre, _sid_pre)
            offer_keys = get_offer_keys(_svc_pre, _sid_pre)
        except Exception as e:
            print(f"[Sheets] Impossible de charger l'état existant : {e}")

    # --- ÉTAPE 1 : Collecte ---
    if args.test_one:
        # Mode test sur une seule URL : injecte une offre factice avec l'URL fournie
        import re as _re
        m = _re.search(r"/jobs/view/(\d+)", args.test_one)
        job_id = m.group(1) if m else "test"
        raw_jobs = [{
            "id": f"test_{job_id}", "source": "test_one",
            "title": "?", "company": "?", "location": "?",
            "description": "", "url": f"https://www.linkedin.com/jobs/view/{job_id}/",
            "salary": "", "email_date": "", "collected_at": "",
        }]
        print(f"\n=== MODE TEST ONE — {raw_jobs[0]['url']} ===\n")
    elif args.test:
        raw_jobs = run_test_mode()
    else:
        end_day = args.from_day + args.days
        if args.from_day > 0:
            print(f"\n[1/4] Collecte fenêtre glissante : J-{end_day} à J-{args.from_day}...")
        else:
            print(f"\n[1/4] Collecte des {args.days} dernier(s) jour(s)...")
        raw_jobs = [] if args.only_agency_emails else [j.to_dict() for j in collect_jobs_from_gmail(
            days_back=end_day,
            skip_days=args.from_day,
        )]

        if not args.no_agency_emails:
            raw_jobs += [j.to_dict() for j in collect_jobs_from_agency_emails(
                days_back=end_day,
                skip_days=args.from_day,
                known_ids=existing_ids,
            )]

        # Veille web de la tâche planifiée Claude (onglet du Sheets) : lue en entier, les
        # offres déjà connues sont écartées par le filtre ci-dessous. Pas de fenêtre de dates.
        if not args.no_veille and not args.only_agency_emails and not args.no_sheets:
            raw_jobs += [j.to_dict() for j in collect_jobs_from_veille(SPREADSHEET_ID)]

    if not raw_jobs:
        print("Aucune offre collectée.")
        return
    print(f"     → {len(raw_jobs)} offre(s) collectée(s)")
    already_known = sum(1 for j in raw_jobs if _linkedin_id(j.get("url", "")) in existing_ids)
    if already_known:
        print(f"     → {already_known} offre(s) déjà dans le Sheets (skip P1+P2)")

    # Filtre P1 : exclut les offres déjà dans le Sheets (par ID LinkedIn)
    new_jobs = [j for j in raw_jobs if _linkedin_id(j.get("url", "")) not in existing_ids]

    # Republications (même titre + entreprise sous un autre ID) : onglet Doublons,
    # sans P1 ni enrichissement — elles ne consomment ni Claude ni crédit RapidAPI.
    new_jobs, duplicates = split_duplicates(new_jobs, offer_keys)
    if duplicates:
        print(f"     → {len(duplicates)} republication(s) d'offres déjà connues (onglet Doublons, non scorées)")
        if not args.no_sheets and not args.test and not args.test_one:
            write_duplicates(duplicates, spreadsheet_id=SPREADSHEET_ID)

    # Hors fenêtre de scoring : écrites sans P1 ni P2 (base d'offres pour l'analyse)
    if args.score_days is not None:
        from timeutil import to_local_date
        from datetime import timedelta
        cutoff = to_local_date(datetime.now(timezone.utc) - timedelta(days=args.score_days))
        archived = [j for j in new_jobs if j.get("email_date") and j["email_date"] < cutoff]
        new_jobs = [j for j in new_jobs if j not in archived]
        if archived:
            print(f"     → {len(archived)} offre(s) antérieure(s) au {cutoff} : écrites sans scoring (Go P2? = ARCHIVE)")
            if not args.no_sheets and not args.test and not args.test_one:
                write_jobs_to_sheets([{**j, "archived": True} for j in archived], spreadsheet_id=SPREADSHEET_ID)

    if not new_jobs:
        print("Aucune nouvelle offre à scorer.")
        return

    # --- ÉTAPE 2a : Scoring passe 1 (sans description) ---
    print(f"\n[2/4] Scoring passe 1 ({len(new_jobs)} nouvelle(s) offre(s))...")
    p1_date = now_stamp()
    scored_p1 = score_all_jobs(new_jobs, verbose=True, pass2=False)

    # Offres à enrichir : non-rejetées avec score passe 1 >= seuil pré-enrichissement
    to_enrich = [j for j in scored_p1 if not j.hard_reject and j.score_total >= PRE_ENRICHMENT_THRESHOLD]
    hard_rejected = [j for j in scored_p1 if j.hard_reject]
    low_score = [j for j in scored_p1 if not j.hard_reject and j.score_total < PRE_ENRICHMENT_THRESHOLD]

    print(f"     → {len(to_enrich)} offre(s) retenues pour enrichissement (score P1 >= {PRE_ENRICHMENT_THRESHOLD})")
    print(f"     → {len(low_score)} offre(s) score trop bas, {len(hard_rejected)} rejetées définitivement")

    def _with_p1(scored_job):
        d = scored_job.to_dict()
        d["score_p1"] = scored_job.score_total
        d["date_scoring_p1"] = p1_date
        return d

    # --- ÉTAPE 2b : --p1-only : écriture Sheets P1 + résumé, sans enrichissement ni P2 ---
    if args.p1_only:
        all_p1_dicts = [_with_p1(j) for j in scored_p1]
        if not args.no_sheets:
            print(f"\n[3/4] Export vers Google Sheets (P1 uniquement)...")
            sheets_url = write_jobs_to_sheets(all_p1_dicts, spreadsheet_id=SPREADSHEET_ID)
            print(f"     → {sheets_url}")
        print(f"\n[Résumé P1-only] {len(to_enrich)} offre(s) iraient en P2 si tu relances sans --p1-only :")
        for j in sorted(to_enrich, key=lambda x: x.score_total, reverse=True):
            print(f"  {j.score_total}/10 — {j.title} @ {j.company}")
        return

    # Sauvegarde le score P1 avant que la passe 2 ne l'écrase
    to_enrich_dicts = []
    for j in to_enrich:
        d = j.to_dict()
        d["score_p1"] = j.score_total
        d["date_scoring_p1"] = p1_date
        to_enrich_dicts.append(d)

    # Offres reçues par email d'un cabinet : la description est dans l'email,
    # rien à demander à RapidAPI (qui ne connaît que les offres LinkedIn).
    from_email = [d for d in to_enrich_dicts if not is_linkedin_offer(d.get("url", ""))]
    to_enrich_dicts = [d for d in to_enrich_dicts if is_linkedin_offer(d.get("url", ""))]
    if from_email:
        print(f"     → {len(from_email)} offre(s) hors LinkedIn (cabinet, veille) : description déjà connue, sans enrichissement")

    if not args.no_enrich and os.environ.get("RAPIDAPI_KEY") and to_enrich_dicts:
        enrich_limit = args.enrich_limit
        if args.test or args.test_one:
            enrich_limit = enrich_limit or 1  # toujours limité à 1 en mode test
        print(f"\n[3/4] Enrichissement API ({len(to_enrich_dicts)} offres{f', max {enrich_limit} appels' if enrich_limit else ''})...")
        # Initialise le service Sheets pour le cache (réutilise la connexion existante)
        try:
            _sheets_svc = get_sheets_service()
            _sid = get_or_create_spreadsheet(_sheets_svc, SPREADSHEET_ID)
        except Exception:
            _sheets_svc, _sid = None, ""

        # Les crédits RapidAPI sont limités (50/mois) : montre la répartition par
        # score et laisse choisir combien d'offres enrichir. Seules les offres
        # absentes du cache consomment un crédit.
        # Les crédits vont aux meilleures offres : l'enrichissement consomme la
        # liste dans l'ordre, donc on la trie par score P1 décroissant.
        to_enrich_dicts.sort(key=lambda d: d.get("score_p1", 0), reverse=True)

        if enrich_limit is None and not args.test and not args.test_one:
            enrich_limit = _ask_enrich_limit(to_enrich_dicts, _sheets_svc, _sid)
            if enrich_limit == 0:
                print("     → 0 appel API : seules les offres déjà en cache seront enrichies")

        to_enrich_dicts = enrich_jobs_with_api(
            to_enrich_dicts,
            max_jobs=enrich_limit,
            sheets_service=_sheets_svc,
            spreadsheet_id=_sid,
        )
    else:
        if not args.no_enrich and to_enrich_dicts:
            print(f"\n[3/4] Enrichissement ignoré (RAPIDAPI_KEY non défini)")

    to_enrich_dicts += from_email

    # --- ÉTAPE 2c : Scoring passe 2 (avec description si disponible) ---
    # Skip les offres dont P2 est déjà faite dans le Sheets (ne devrait pas arriver
    # puisqu'on filtre P1, mais sécurise en cas de run partiel précédent)
    has_description = [j for j in to_enrich_dicts
                       if has_full_description(j.get("description", ""))
                       and _linkedin_id(j.get("url", "")) not in p2_done_ids]
    no_description  = [j for j in to_enrich_dicts
                       if not has_full_description(j.get("description", ""))
                       or _linkedin_id(j.get("url", "")) in p2_done_ids]

    final_scored = []
    if has_description:
        print(f"\n[3b/4] Scoring passe 2 ({len(has_description)} offres avec description)...")
        rescored = score_all_jobs(has_description, verbose=True, pass2=True)
        p2_date = now_stamp()
        for j in rescored:
            d = j.to_dict()
            if d.get("p2_failed"):
                # Erreur Claude (ex: rate limit) — traiter comme sans P2
                d["scored_p2"] = False
                d["date_scoring_p2"] = ""
            else:
                d["scored_p2"] = True
                d["date_scoring_p2"] = p2_date
            final_scored.append(d)
    # Offres sans description : conserve le score passe 1, pas de P2
    for j in no_description:
        j["scored_p2"] = False
        j["date_scoring_p2"] = ""
        final_scored.append(j)

    # Rassemble tout pour le Sheets
    all_jobs_dict = (
        final_scored
        + [_with_p1(j) for j in low_score]
        + [_with_p1(j) for j in hard_rejected]
    )

    # --- ÉTAPE 4 : Output ---
    if not args.no_sheets:
        print(f"\n[4/4] Export vers Google Sheets...")
        sheets_url = write_jobs_to_sheets(all_jobs_dict, spreadsheet_id=SPREADSHEET_ID)
        print(f"     → {sheets_url}")
    else:
        print(f"\n[4/4] Export Sheets ignoré (--no-sheets)")

    if args.output_json:
        with open(args.output_json, "w", encoding="utf-8") as f:
            json.dump(all_jobs_dict, f, ensure_ascii=False, indent=2)
        print(f"     → JSON sauvegardé : {args.output_json}")

    _print_run_summary(all_jobs_dict)


def _print_run_summary(jobs: list[dict]) -> None:
    """
    Résumé des offres de CE run (pas de tout le Sheets), en deux blocs :
    celles jugées en P2 sur la description, et celles qui n'ont qu'un score P1
    (titre seul) en attente de P2 — à reprendre avec --rescore-p2.
    """
    def _bar(score) -> str:
        n = max(0, min(10, int(round(score or 0))))
        return "█" * n + "░" * (10 - n)

    p2_done = [j for j in jobs if j.get("scored_p2")
               and not j.get("hard_reject") and j.get("score_total", 0) >= ENRICHMENT_THRESHOLD]
    p2_pending = [j for j in jobs if not j.get("scored_p2") and j.get("p1_go", not j.get("hard_reject"))
                  and j.get("score_p1", j.get("score_total", 0)) >= ENRICHMENT_THRESHOLD]
    p2_done.sort(key=lambda x: x.get("score_total", 0), reverse=True)
    p2_pending.sort(key=lambda x: x.get("score_p1", x.get("score_total", 0)), reverse=True)

    print("\n" + "=" * 60)
    print(f"RÉSUMÉ DU RUN — Shortlist P2 ({len(p2_done)} offre(s), score P2 >= {ENRICHMENT_THRESHOLD})")
    print("=" * 60)
    if p2_done:
        for j in p2_done:
            score = j.get("score_total", 0)
            print(f"  {_bar(score)} {score}/10 — {j.get('title')} @ {j.get('company')}")
            print(f"           {j.get('summary', '')[:120]}")
            print(f"           {j.get('url', '')}")
            print()
    else:
        print("  Aucune offre retenue en P2.\n")

    print("-" * 60)
    print(f"EN ATTENTE DE P2 — score P1 seul, sur le titre ({len(p2_pending)} offre(s))")
    print("-" * 60)
    if p2_pending:
        # Hors LinkedIn sans description complète : --rescore-p2 ne les reprendra pas
        p1_only = lambda j: (not is_linkedin_offer(j.get("url", ""))
                             and not has_full_description(j.get("description", "")))
        for j in p2_pending:
            score = j.get("score_p1", j.get("score_total", 0))
            note = ("  [P2 en erreur]" if j.get("p2_failed")
                    else "  [description courte : P1 seule]" if p1_only(j) else "")
            print(f"  P1 {score}/10 — {j.get('title')} @ {j.get('company')}{note}")
            print(f"           {j.get('url', '')}")
        n_short = sum(1 for j in p2_pending if p1_only(j))
        if n_short < len(p2_pending):
            print("\n  → python main.py --rescore-p2")
        if n_short:
            print(f"  ({n_short} offre(s) sans description complète : ouvrir le lien, la P2 ne peut pas les noter)")
    else:
        print("  Aucune.")
    print("=" * 60)


if __name__ == "__main__":
    main()
