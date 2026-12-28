"""
Collecte les offres de la veille hebdomadaire faite par une tâche planifiée Claude.

La tâche cherche sur le web (Jobat, StepStone, Free-Work, Welcome to the Jungle…, pas
LinkedIn) et ajoute ses trouvailles dans l'onglet VEILLE_TAB du Sheets, une ligne par
offre, avec la description complète en colonne « Description ». Ce module relit cet
onglet : la notation (P1 puis P2) reste celle du script, sur le profil de cv/profile.yaml.

Colonnes lues par leur nom d'en-tête (l'ordre peut changer) : Semaine du, Date de
publication, Poste, Entreprise, Lieu, Contrat, Lien, Salaire affiché, Source, Description.
Les lignes antérieures à l'ajout de « Description » n'en ont pas : elles sont marquées
courtes (SHORT_DESC_MARK) et restent en P1, comme une offre de cabinet résumée.

ID (colonne B de Offres) : web-<empreinte de l'URL> (sheets_output.web_offer_id).
Une ligne déjà dans Offres ou Doublons est ignorée par le filtre habituel de main.py ;
l'onglet de veille n'est jamais modifié.
"""

import re

from gmail_collector import JobOffer
from sheets_output import get_sheets_service, SHORT_DESC_MARK, web_offer_id

VEILLE_TAB = "Veille emploi hebdomadaire"

# Même seuil que les offres de cabinets : en dessous, P1 seule
MIN_FULL_DESCRIPTION = 400

DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _date(value: str) -> str:
    m = DATE_RE.match((value or "").strip())
    return m.group(0) if m else ""


def collect_jobs_from_veille(spreadsheet_id: str, service=None) -> list[JobOffer]:
    service = service or get_sheets_service()
    try:
        rows = service.spreadsheets().values().get(
            spreadsheetId=spreadsheet_id, range=f"'{VEILLE_TAB}'!A1:Z",
        ).execute().get("values", [])
    except Exception as e:
        print(f"[Veille] Onglet « {VEILLE_TAB} » illisible : {e}")
        return []
    if len(rows) < 2:
        return []

    header = [h.strip() for h in rows[0]]

    def cell(row, name):
        i = header.index(name) if name in header else -1
        return row[i].strip() if 0 <= i < len(row) else ""

    jobs, skipped = [], 0
    for row in rows[1:]:
        url, title = cell(row, "Lien"), cell(row, "Poste")
        if not url.startswith("http") or not title:
            skipped += 1
            continue
        contract = cell(row, "Contrat")
        salary = cell(row, "Salaire affiché")
        description = cell(row, "Description")
        head = "\n".join(x for x in [f"Contrat : {contract}" if contract else "",
                                     f"Rémunération : {salary}" if salary else ""] if x)
        if len(description) < MIN_FULL_DESCRIPTION:
            # Pas de description complète : le résumé de la veille suffit pour la P1
            why = cell(row, "Pourquoi ça colle")
            description = "\n".join(x for x in [SHORT_DESC_MARK, head, description or why] if x)
        else:
            description = f"{head}\n\n{description}" if head else description
        site = cell(row, "Source")
        jobs.append(JobOffer(
            id=web_offer_id(url), title=title, company=cell(row, "Entreprise"), location=cell(row, "Lieu"),
            description=description, url=url,
            source=f"Veille Claude ({site})" if site else "Veille Claude",
            salary=salary,
            email_date=_date(cell(row, "Date de publication")) or _date(cell(row, "Semaine du")),
        ))
    print(f"[Veille] {len(jobs)} offre(s) dans l'onglet « {VEILLE_TAB} »"
          + (f" ({skipped} ligne(s) sans lien ni poste ignorée(s))" if skipped else ""))
    return jobs
