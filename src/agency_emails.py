"""
Collecte les offres envoyées par email par des cabinets de recrutement (freelance surtout).

Contrairement aux alertes LinkedIn, ces emails sont rédigés à la main par un recruteur :
HTML libre, une ou plusieurs offres, ou simple relance sans offre précise. Un parseur
fixe ne tiendrait pas : Claude Haiku extrait les offres (sortie structurée) et recopie
leur description. La description étant déjà dans l'email, ces offres ne passent ni par
RapidAPI ni par la vérification LinkedIn.

Identifiant d'une offre (colonne « ID LinkedIn ») : mail-<id du message Gmail>, suivi de
-2, -3… pour la 2e, 3e offre d'un même email. Il est dérivé de l'URL (lien direct vers
l'email) par sheets_output._linkedin_id, comme l'ID LinkedIn l'est d'une URL /jobs/view/.

Cas particulier, les alertes Movemeon (jobalerts@movemeon.com) : l'email ne donne que deux
lignes, mais son lien « View Role » (portal.movemeon.com/jobs/<id>?code=…) ouvre l'API
publique de Movemeon, qui renvoie l'offre complète — sans appel Claude. ID : movemeon-<id>.
Le récap hebdo Movemeon (newsletter) pointe vers des pages réservées aux connectés : ses
offres sont extraites de l'email comme les autres, avec une ligne de description (P1 seule).
"""

import html
import os
import re
import time
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser

import anthropic
import requests

from gmail_collector import (
    JobOffer, get_gmail_service, decode_email_body,
    _execute_with_retry, _get_message_with_retry, GMAIL_GET_DELAY,
)
from scorer import _call_json, MODEL_P1, explain_api_error, FATAL_API_ERRORS
from timeutil import to_local_date
from sheets_output import SHORT_DESC_MARK

# Domaine de l'expéditeur → nom du cabinet (colonne Source). Ajouter une ligne suffit.
# Un sous-domaine compte (newsletter.movemeon.com, sarbacane.bluebirds.partners…).
AGENCY_SENDERS = {
    "vividresourcing.com": "Vivid Resourcing",
    "g2recruitment.com": "G2 Recruitment",
    "bluebirds.partners": "BlueBirds",
    "movemeon.com": "Movemeon",
}

MOVEMEON_JOB_RE = re.compile(r"portal\.movemeon\.com/jobs/(\d+)\?code=([A-Za-z0-9_-]+)")
MOVEMEON_API = "https://prod-api.movemeon.com/job-listings/public/{id}"

# En dessous (texte propre à l'offre, hors en-tête), la description est marquée courte : P1 seule
MIN_FULL_DESCRIPTION = 400

# Au-delà, le texte est tronqué avant l'extraction (signature et historique en fin d'email)
MAX_EMAIL_CHARS = 15000

EXTRACT_SCHEMA = {
    "type": "object",
    "properties": {
        "offers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "title": {"type": "string"},
                    "company": {"type": "string"},
                    "location": {"type": "string"},
                    "contract": {"type": "string"},
                    "rate": {"type": "string"},
                    "description": {"type": "string"},
                },
                "required": ["title", "company", "location", "contract", "rate", "description"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["offers"],
    "additionalProperties": False,
}

EXTRACT_SYSTEM = """Tu extrais les offres d'emploi ou de mission d'un email envoyé par un cabinet de recrutement.

Règles :
- Une offre = un poste ou une mission précise (un intitulé de poste). Un email peut en contenir 0, 1 ou plusieurs.
- Relance générique sans poste précis (« êtes-vous disponible ? », « plusieurs clients recrutent »), simple suivi de conversation, newsletter éditoriale, webinaire : renvoie offers = [].
- Une offre listée plusieurs fois dans l'email (plusieurs rubriques) n'est renvoyée qu'une fois.
- Une offre de recrutement interne du cabinet lui-même (il recrute pour sa propre équipe) est une offre comme une autre : company = le cabinet.
- title : l'intitulé du poste, tel qu'écrit (sans « Freelance » ni le lieu s'ils sont en suffixe).
- company : le client final s'il est nommé ; sinon une courte description anonyme entre parenthèses telle que donnée par l'email, ex. « (Confidentiel — AI consultancy, PME) ». Jamais le nom du cabinet de recrutement.
- location : ville / région / pays, et le rythme sur site s'il est donné (ex. « Brussels — hybride 2 j/sem. sur site »). Vide si inconnu.
- contract : Freelance / CDI / Freelance ou CDI…, avec la durée si donnée (ex. « Freelance — 12 mois + extensions »). Vide si inconnu.
- rate : la rémunération affichée telle quelle (TJM, salaire mensuel ou annuel). Vide si absente.
- description : recopie FIDÈLEMENT, sans résumer ni reformuler, tout le texte de l'email qui concerne cette offre (missions, profil, conditions, langues, liens), plus le contexte commun à toutes les offres de l'email. Exclus les formules de politesse, la signature et l'historique de conversation cité."""


class _TextExtractor(HTMLParser):
    """HTML → texte : un saut de ligne par bloc, puces pour les <li>."""
    BLOCKS = {"p", "div", "br", "tr", "li", "ul", "ol", "table", "h1", "h2", "h3", "h4"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._skip = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script", "head"):
            self._skip += 1
        elif tag == "li":
            self.parts.append("\n- ")
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("style", "script", "head"):
            self._skip = max(0, self._skip - 1)
        elif tag in self.BLOCKS:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self._skip:
            self.parts.append(data)


def html_to_text(body: str) -> str:
    """Texte lisible d'un corps d'email (HTML ou déjà texte), lignes vides réduites."""
    if "<" in body and ">" in body:
        # Historique cité (réponse Gmail / Outlook) : on ne garde que le nouveau message
        body = re.split(r'<div class="gmail_quote|<div id="appendonsend"|<hr', body, maxsplit=1)[0]
        parser = _TextExtractor()
        parser.feed(body)
        text = "".join(parser.parts)
    else:
        text = html.unescape(body)
    text = text.replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", l).strip() for l in text.splitlines()]
    text = "\n".join(lines)
    return re.sub(r"\n{3,}", "\n\n", text).strip()


def email_offer_url(account: str, msg_id: str, index: int) -> str:
    """Lien direct vers l'email ; &offer=N (N >= 2) distingue les offres d'un même email.
    Le paramètre est avant le # : Gmail l'ignore, le lien ouvre bien l'email."""
    offer = f"&offer={index + 1}" if index else ""
    return f"https://mail.google.com/mail/?authuser={account}{offer}#all/{msg_id}"


def _header(message: dict, name: str) -> str:
    for h in message.get("payload", {}).get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _agency_of(sender: str) -> str:
    m = re.search(r"@([\w.-]+)", sender)
    domain = m.group(1).lower() if m else ""
    for d, name in AGENCY_SENDERS.items():
        if domain == d or domain.endswith("." + d):
            return name
    return ""


def extract_offers(client: anthropic.Anthropic, subject: str, text: str) -> list[dict]:
    """Offres contenues dans un email (liste vide si aucune)."""
    # Liens de tracking (souvent plusieurs centaines de caractères) : inutiles et coûteux
    text = re.sub(r"\(?https?://\S{150,}\)?", "", text)
    content = f"Objet : {subject}\n\n{text[:MAX_EMAIL_CHARS]}"
    result = _call_json(
        client, model=MODEL_P1, effort="low", schema=EXTRACT_SCHEMA, max_tokens=16000,
        system=EXTRACT_SYSTEM, messages=[{"role": "user", "content": content}],
    )
    return [o for o in result.get("offers", []) if o.get("title", "").strip()]


def _description(offer: dict, agency: str, sender: str) -> str:
    header = [f"Via : {agency} ({sender})"]
    if offer.get("contract"):
        header.append(f"Contrat : {offer['contract']}")
    if offer.get("rate"):
        header.append(f"Rémunération : {offer['rate']}")
    if offer.get("location"):
        header.append(f"Lieu : {offer['location']}")
    body = offer.get("description", "").strip()
    mark = [SHORT_DESC_MARK] if len(body) < MIN_FULL_DESCRIPTION else []
    return "\n".join(mark + header) + "\n\n" + body


def _movemeon_salary(job: dict) -> str:
    sal = job.get("salary") or {}
    unit = ((sal.get("currency") or {}).get("unit")) or "€"
    def rng(lo, hi, suffix):
        if lo and hi and lo != hi:
            return f"{lo:,}–{hi:,} {unit}{suffix}".replace(",", " ")
        v = hi or lo
        return f"{v:,} {unit}{suffix}".replace(",", " ") if v else ""
    parts = [p for p in (rng(sal.get("minYearly"), sal.get("maxYearly"), "/an"),
                         rng(sal.get("minDayRate"), sal.get("maxDayRate"), "/jour")) if p]
    if parts:
        return " ; ".join(parts)
    return "Compétitif (non chiffré)" if job.get("salaryType") == "COMPETETIVE" else ""


def fetch_movemeon_offer(role_id: str, code: str) -> dict | None:
    """Offre complète depuis l'API publique Movemeon (le code vient du lien de l'email)."""
    try:
        r = requests.get(MOVEMEON_API.format(id=role_id), params={"code": code},
                         headers={"User-Agent": "Mozilla/5.0"}, timeout=20)
    except requests.RequestException as e:
        print(f"[Cabinets] Movemeon {role_id} : erreur réseau ({type(e).__name__})")
        return None
    if r.status_code != 200:
        # 403 « Invalid or expired access code » : le code du lien expire après quelques jours
        if r.status_code != 403:
            print(f"[Cabinets] Movemeon {role_id} : HTTP {r.status_code}")
        return None
    job = (r.json() or {}).get("results")
    if not isinstance(job, dict) or not job.get("title"):
        return None
    locs = job.get("locations") or []
    location = " / ".join(", ".join(x for x in (l.get("city"), l.get("country")) if x) for l in locs)
    flex = {"HYBRID": "hybride", "REMOTE": "full remote", "ON_SITE": "sur site", "ONSITE": "sur site"}.get(
        job.get("flexibility") or "", (job.get("flexibility") or "").lower())
    if flex:
        location = f"{location} — {flex}" if location else flex
    company = "" if job.get("isConfidential") else ((job.get("company") or {}).get("name") or "")
    contract = {"PERMANENT": "CDI", "INTERIM": "Freelance / mission", "FREELANCE": "Freelance",
                "CONTRACT": "Freelance / mission"}.get(job.get("contractType") or "", job.get("contractType") or "")
    sections = [
        job.get("hook", ""),
        ("Entreprise :\n" + job["aboutCompany"]) if job.get("aboutCompany") else "",
        html_to_text(job.get("jobDescription") or ""),
        ("Prérequis :\n" + "\n".join(f"- {x}" for x in job["mainRequirements"])) if job.get("mainRequirements") else "",
        ("Pourquoi postuler :\n" + job["whyApply"]) if job.get("whyApply") else "",
        job.get("additionalDetails", ""),
    ]
    langs = ", ".join(l.get("name", "") for l in job.get("languages") or [])
    years = (job.get("totalYearsExperience") or {}).get("min")
    extra = [f"Langues : {langs}" if langs else "", f"Expérience : {years} ans minimum" if years else ""]
    return {
        "title": job["title"].strip(),
        "company": company or "(Confidentiel)",
        "location": location,
        "contract": contract,
        "rate": _movemeon_salary(job),
        "description": "\n\n".join(x.strip() for x in sections + ["\n".join(e for e in extra if e)] if x and x.strip()),
        "industry": ", ".join(c.get("name", "") for c in job.get("industryCategories") or []),
    }


def collect_jobs_from_agency_emails(days_back: int = 1, skip_days: int = 0,
                                    known_ids: set | None = None) -> list[JobOffer]:
    """
    Offres des emails de cabinets (AGENCY_SENDERS) dans la fenêtre [J-days_back, J-skip_days].
    known_ids : IDs déjà dans le Sheets — un email dont une offre y est déjà n'est pas relu
    (ni appel Claude). Un email sans offre est relu à chaque scan qui le couvre.
    """
    known_ids = known_ids or set()
    if not AGENCY_SENDERS:
        return []
    if not os.environ.get("ANTHROPIC_API_KEY"):
        print("[Cabinets] ANTHROPIC_API_KEY non défini — emails des cabinets ignorés")
        return []

    service = get_gmail_service()
    account = service.users().getProfile(userId="me").execute().get("emailAddress", "")

    since = (datetime.now(timezone.utc) - timedelta(days=days_back)).strftime("%Y/%m/%d")
    senders = " OR ".join(AGENCY_SENDERS)
    query = f"from:({senders}) after:{since}"
    if skip_days > 0:
        query += f" before:{(datetime.now(timezone.utc) - timedelta(days=skip_days)).strftime('%Y/%m/%d')}"

    messages, page_token = [], None
    while True:
        params = {"userId": "me", "q": query, "maxResults": 500}
        if page_token:
            params["pageToken"] = page_token
        result = _execute_with_retry(service.users().messages().list(**params), "emails des cabinets")
        messages.extend(result.get("messages", []))
        page_token = result.get("nextPageToken")
        if not page_token:
            break

    if not messages:
        print("[Cabinets] Aucun email de cabinet sur la période")
        return []
    known_msgs = {i.split("-")[1] for i in known_ids if i.startswith("mail-")}
    to_read = [m for m in messages if m["id"] not in known_msgs]

    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])
    jobs: list[JobOffer] = []
    seen_mm: set = set()
    empty = mm_expired = not_read = 0
    claude_down = False
    for i, m in enumerate(to_read):
        full = _get_message_with_retry(service, m["id"])
        if i + 1 < len(to_read):
            time.sleep(GMAIL_GET_DELAY)
        if not full:
            continue
        sender = _header(full, "From")
        agency = _agency_of(sender)
        if not agency:
            continue
        subject = _header(full, "Subject")
        sender_name = re.sub(r"\s*<.*>", "", sender).strip('" ') or sender
        body = decode_email_body(full)
        ms = int(full.get("internalDate", 0))
        email_date = to_local_date(datetime.fromtimestamp(ms / 1000, tz=timezone.utc)) if ms else ""

        # Alerte Movemeon : l'offre complète vient de l'API publique, pas de Claude.
        # Code expiré (alerte de plus de quelques jours) : repli sur l'extraction de l'email.
        mm_links = list(dict.fromkeys(MOVEMEON_JOB_RE.findall(body)))
        mm_done = 0
        for role_id, code in (mm_links if agency == "Movemeon" else []):
            if f"movemeon-{role_id}" in known_ids or f"movemeon-{role_id}" in seen_mm:
                mm_done += 1
                continue
            o = fetch_movemeon_offer(role_id, code)
            if o:
                seen_mm.add(f"movemeon-{role_id}")
                mm_done += 1
                jobs.append(JobOffer(
                    id=f"movemeon-{role_id}",
                    title=o["title"], company=o["company"], location=o["location"],
                    description=_description(o, agency, "alerte Movemeon"),
                    url=f"https://portal.movemeon.com/jobs/{role_id}?code={code}",
                    source=f"Email {agency}", salary=o["rate"], email_date=email_date,
                ))
        if mm_done:
            continue
        if mm_links and agency == "Movemeon":
            mm_expired += 1

        if claude_down:
            not_read += 1
            continue
        try:
            offers = extract_offers(client, subject, html_to_text(body))
        except FATAL_API_ERRORS as e:
            # Limite de dépense, clé invalide… : inutile d'essayer les emails suivants
            print(f"[Cabinets] Claude indisponible — extraction arrêtée : {explain_api_error(e)}")
            claude_down = True
            not_read += 1
            continue
        except (ValueError, anthropic.APIError) as e:
            print(f"[Cabinets] Extraction impossible — « {subject} » : {explain_api_error(e)}")
            continue
        if not offers:
            empty += 1
            continue
        for n, o in enumerate(offers):
            jobs.append(JobOffer(
                id=f"mail-{m['id']}" + (f"-{n + 1}" if n else ""),
                title=o["title"].strip(),
                company=o.get("company", "").strip(),
                location=o.get("location", "").strip(),
                description=_description(o, agency, sender_name),
                url=email_offer_url(account, m["id"], n),
                source=f"Email {agency}",
                salary=o.get("rate", "").strip(),
                email_date=email_date,
            ))

    skipped = len(messages) - len(to_read)
    print(f"[Cabinets] {len(messages)} email(s) de cabinet"
          + (f" ({skipped} déjà traité(s))" if skipped else "")
          + f" → {len(jobs)} offre(s)"
          + (f", {empty} email(s) sans offre précise" if empty else "")
          + (f", {not_read} email(s) non lu(s) faute de Claude (repris au prochain scan)" if not_read else "")
          + (f" — {mm_expired} alerte(s) Movemeon au lien expiré (repli sur l'email, description courte)"
             if mm_expired else ""))
    return jobs
