"""
Score les offres d'emploi avec Claude en deux passes :
- Passe 1 (batch) : 1 seul appel pour toutes les offres → score GO/NO-GO chiffré, 0 verbosité
- Passe 2 (individuel) : 1 appel par offre enrichie → analyse complète + estimation salaire
"""

import os
import json
import time
import yaml

import anthropic

PROFILE_PATH = os.path.join(os.path.dirname(__file__), "..", "cv", "profile.yaml")
PRE_ENRICHMENT_THRESHOLD = 5  # score P1 min → déclenche enrichissement + P2
ENRICHMENT_THRESHOLD = PRE_ENRICHMENT_THRESHOLD  # alias pour compatibilité

# ---------------------------------------------------------------------------
# Dataclass
# ---------------------------------------------------------------------------

from dataclasses import dataclass

@dataclass
class ScoredJob:
    id: str
    title: str
    company: str
    location: str
    description: str
    url: str
    source: str
    salary: str
    collected_at: str
    email_date: str = ""

    score_total: int = 0
    score_role: int = 0
    score_company: int = 0
    score_location: int = 0
    hard_reject: bool = False
    reject_reason: str = ""
    strengths: str = ""
    red_flags: str = ""
    summary: str = ""
    salary_estimate: str = ""  # estimé par Claude en passe 2

    def to_dict(self) -> dict:
        return self.__dict__

    @classmethod
    def from_job_dict(cls, job: dict) -> "ScoredJob":
        obj = cls(
            id=job.get("id", ""),
            title=job.get("title", ""),
            company=job.get("company", ""),
            location=job.get("location", ""),
            description=job.get("description", ""),
            url=job.get("url", ""),
            source=job.get("source", ""),
            salary=job.get("salary", ""),
            collected_at=job.get("collected_at", ""),
            email_date=job.get("email_date", ""),
        )
        # Préserve les champs d'enrichissement API non déclarés dans le dataclass
        obj._extra = {
            k: job[k] for k in (
                "company_size", "company_industry", "seniority_level",
                "company_funding", "company_description",
                "score_p1", "p1_reason", "p1_go", "date_scoring_p1",
                "scored_p2", "date_scoring_p2",
                "api_enriched", "from_cache", "recommendation", "dutch_required",
                "p1_failed", "p2_failed",
            ) if k in job
        }
        return obj

    def to_dict(self) -> dict:
        d = self.__dict__.copy()
        extra = d.pop("_extra", {})
        d.update(extra)
        return d


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def load_profile() -> dict:
    with open(PROFILE_PATH, "r", encoding="utf-8") as f:
        return yaml.safe_load(f)


# Les modèles réfléchissent avant de répondre (thinking adaptatif) ; l'effort règle combien.
# P1 = tri sur le titre, volume élevé → Haiku 5.5, effort low.
# P2 = jugement fin de la description face au profil → Sonnet 5.6, effort high
# (explicite : le défaut de Sonnet 5.6 est medium ; ~0,04 $ par offre). Si Sonnet
# refuse une requête (classifieurs de sécurité), l'API la rejoue sur un autre
# modèle (fallbacks "default", Sonnet uniquement : Haiku 5.5 n'a pas de repli
# côté serveur). Pas de Haiku 5.6 à ce jour.
MODEL_P1, EFFORT_P1 = "claude-haiku-5-5", "low"
MODEL_P2, EFFORT_P2 = "claude-sonnet-5-6", "high"
FALLBACK_BETA = "server-side-fallback-2026-07-01"
# Au-delà d'environ 21 000 tokens, le SDK exige le streaming pour un appel
# (« Streaming is required… ») : le budget doublé à chaque essai est plafonné ici.
MAX_TOKENS_CAP = 20000

# Erreurs définitives : réessayer ne sert à rien (limite de dépense atteinte,
# clé invalide, requête mal formée…). Les 429 / 5xx sont déjà réessayés par le SDK.
FATAL_API_ERRORS = (
    anthropic.BadRequestError, anthropic.AuthenticationError,
    anthropic.PermissionDeniedError, anthropic.NotFoundError,
)


def explain_api_error(e: Exception) -> str:
    """Message lisible pour les erreurs API fréquentes."""
    msg = str(e)
    if "usage limits" in msg:
        return ("limite de dépense de l'organisation Anthropic atteinte — appels Claude bloqués. "
                "Relever le plafond dans la Console (Settings → Limits) ou attendre la date indiquée : " + msg[-160:])
    return msg


def _call_json(client: anthropic.Anthropic, *, model: str, effort: str, schema: dict,
               max_tokens: int, messages: list, system: str | None = None) -> dict:
    """
    Appel Claude en sorties structurées (output_config.format) : la réponse est
    forcément un JSON conforme au schéma, sans texte ni markdown autour.
    Lève une erreur explicite si la réponse est tronquée, refusée ou vide —
    au lieu du cryptique « Expecting value: line 1 column 1 (char 0) ».
    max_tokens inclut la réflexion du modèle : prévoir large (seul l'usage réel est facturé).
    """
    kwargs = {"system": system} if system else {}
    max_tokens = min(max_tokens, MAX_TOKENS_CAP)
    output_config = {"effort": effort, "format": {"type": "json_schema", "schema": schema}}
    if model.startswith(("claude-sonnet-5-5", "claude-sonnet-5-6")):
        message = client.beta.messages.create(
            model=model, max_tokens=max_tokens, messages=messages, output_config=output_config,
            betas=[FALLBACK_BETA], fallbacks="default", **kwargs,
        )
    else:
        message = client.messages.create(
            model=model, max_tokens=max_tokens, messages=messages, output_config=output_config,
            **kwargs,
        )
    # Après un repli, seul le texte qui suit le dernier bloc "fallback" est la réponse finale.
    blocks = list(message.content)
    last_fb = max((i for i, b in enumerate(blocks) if b.type == "fallback"), default=-1)
    raw = "".join(b.text for b in blocks[last_fb + 1:] if b.type == "text").strip()
    if message.stop_reason == "max_tokens":
        raise ValueError(f"réponse tronquée (max_tokens={max_tokens} atteint, {len(raw)} car. reçus)")
    if message.stop_reason == "schema_enforcement_failed":
        raise ValueError("réponse non conforme au schéma JSON (stop_reason=schema_enforcement_failed)")
    if message.stop_reason == "refusal":
        raise ValueError("refus de Claude (stop_reason=refusal)")
    if not raw:
        raise ValueError(f"réponse vide (stop_reason={message.stop_reason})")
    try:
        return json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError(f"JSON illisible ({e}) — début : {raw[:150]!r}") from e


P1_SCHEMA = {
    "type": "object",
    "properties": {
        "offers": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "score": {"type": "number"},
                    "go": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["id", "score", "go", "reason"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["offers"],
    "additionalProperties": False,
}

_P2_STRING_FIELDS = [
    "reject_reason", "salary_displayed", "salary_estimate", "company_size", "company_funding",
    "company_description", "strengths", "red_flags", "summary",
]
P2_SCHEMA = {
    "type": "object",
    "properties": {
        "hard_reject": {"type": "boolean"},
        "score_role": {"type": "number"},
        "score_company": {"type": "number"},
        "score_location": {"type": "number"},
        "score_total": {"type": "number"},
        "recommendation": {"type": "string", "enum": ["GO", "NO GO"]},
        "dutch_required": {"type": "string", "enum": ["mandatory", "preferred", ""]},
        **{f: {"type": "string"} for f in _P2_STRING_FIELDS},
    },
    "required": [
        "hard_reject", "score_role", "score_company", "score_location", "score_total",
        "recommendation", "dutch_required", *_P2_STRING_FIELDS,
    ],
    "additionalProperties": False,
}


# ---------------------------------------------------------------------------
# Passe 1 — batch, compact, GO/NO-GO uniquement
# ---------------------------------------------------------------------------

def _bullets(items) -> str:
    return "\n".join(f"  - {x}" for x in items)


def build_profile_block(profile: dict, detailed: bool = False) -> str:
    """
    Bloc PROFIL commun aux prompts P1 et P2, construit uniquement depuis profile.yaml :
    c'est la seule source de vérité sur ce que cherche le candidat. Les prompts ne
    contiennent en dur que la mécanique de scoring (format JSON, pondérations).
    """
    ident = profile.get("identity", {})
    roles = profile["target_roles"]
    comps = profile["target_companies"]
    loc = profile["location"]
    pay = profile["compensation"]
    contract = profile.get("contract_types", {})
    pref = contract.get("current_preference", {})

    candidate = ", ".join(filter(None, [
        ident.get("title", ""),
        f"{ident['experience_years']} ans XP" if ident.get("experience_years") else "",
        ident.get("education", ""),
        ident.get("location", ""),
    ]))

    parts = [
        f"CANDIDAT : {candidate}",
        f"Positionnement : {' '.join(ident.get('positioning', '').split())}",
        f"Ce qu'il VEUT : {ident.get('wants', '')}",
        f"Ce qu'il NE VEUT PLUS : {ident.get('does_not_want', '')}",
        f"Intention de recherche : {' '.join(profile.get('search_intent', '').split())}",
        "",
        "RÔLES IDÉAUX (role 9-10) :\n" + _bullets(roles["strong_match"]),
        "RÔLES ACCEPTABLES (role 6-8) :\n" + _bullets(roles["acceptable"]),
        "RÔLES FAIBLES (role 2-4, pas un KO dur) :\n" + _bullets(roles.get("weak", [])),
        "RÔLES KO (role 0-2) :\n" + _bullets(roles["reject"]),
        "",
        "ENTREPRISES CIBLES (company 8-10) :\n" + _bullets(comps["strong_match"]),
        "ENTREPRISES ACCEPTABLES (company 5-7) :\n" + _bullets(comps["acceptable"]),
        "ENTREPRISES KO (company 1-3) :\n" + _bullets(comps["reject"]),
        "",
        f"LOCALISATION : {loc['required_country']}{' en priorité' if loc.get('secondary_areas') else ' uniquement'}, max {loc['max_commute_minutes']} min "
        f"de {ident.get('location', 'Bruxelles')}, villes préférées : {', '.join(loc.get('preferred_cities', []))}. "
        f"Remote / hybride accepté : {'oui' if loc.get('remote_ok') else 'non'}. KO si : {loc.get('reject_if', '')}.",
        f"Exemples de localisations valides : {loc.get('local_examples', '')}",
        *([
            f"ZONES SECONDAIRES hors du pays, acceptées sur site (location = {sec['score']}, "
            f"jamais un KO) : {'; '.join(sec.get('zones', []))}"
        ] if (sec := loc.get("secondary_areas")) else []),
        "",
        f"SALAIRE : minimum souhaité {pay['min_gross_annual_eur']}€ brut/an, préféré {pay.get('preferred', '')}. "
        f"Rejet dur uniquement si le salaire affiché est explicitement < {pay.get('hard_reject_below_eur', 70000)}€. "
        f"{' '.join(pay.get('notes', '').split())}",
        "",
        "CONTRAT acceptés :\n" + _bullets(contract.get("accepted", ["CDI"])),
        f"  {' '.join(contract.get('notes', '').split())}",
    ]
    if pref:
        parts += [
            f"PRÉFÉRENCE ACTUELLE (temporaire, depuis {pref.get('since', '')}) : "
            f"{' '.join(pref.get('situation', '').split())}",
            _bullets(pref.get("preferred_now", [])),
            f"  Règle : {' '.join(pref.get('scoring_rule', '').split())}",
        ]
    if detailed:
        sig = profile.get("positive_signals", {})
        skills = profile.get("skills_valued", {})
        parts += [
            "",
            "SIGNAUX POSITIFS DANS LA DESCRIPTION (font MONTER score_role, quel que soit le titre) :",
            _bullets(sig.get("very_strong", []) + sig.get("strong", [])),
            "SIGNAUX NÉGATIFS (font BAISSER score_role, même si le titre est prestigieux) :",
            _bullets(profile.get("negative_signals", [])),
            "",
            "COMPÉTENCES : " + "; ".join(skills.get("high", []) + skills.get("medium", [])),
            "Secteurs bonus : " + ", ".join(skills.get("bonus", [])),
            f"Limite connue : {' '.join(ident.get('known_limits', '').split())} Le signaler en red flag si c'est le cas.",
            f"Séniorité : {' '.join(profile.get('seniority_preferences', {}).get('notes', '').split())}",
            "Red flags :\n" + _bullets(profile.get("red_flags", [])),
            "Langues : " + ", ".join(f"{k} {v}" for k, v in profile.get("languages", {}).items()),
        ]
    return "\n".join(parts)


def build_pass1_system(profile: dict) -> str:
    return f"""Tu es un filtre de recrutement. Évalue chaque offre selon le profil ci-dessous.

{build_profile_block(profile)}

RÈGLES DE SCORE (0-10) :
- score = (role×5 + company×3 + location×2) / 10, arrondi, puis bonus éventuel de la
  préférence actuelle (plafonné à 10)
- location : 10 = ville préférée ou hybride près de la base, 7 = dans le pays à moins
  de la durée max, zone secondaire du profil = sa valeur, 5 = full-remote,
  0 = hors du pays (et hors zones secondaires) sans remote
- go=true si score>=4 ET pas de KO dur

IMPORTANT — en P1 tu ne vois que le titre : en cas de doute sur un titre ambigu
(ex: "Business Operations Manager", "Operations & Systems Manager", "Digital Lead"),
NE PAS rejeter. Mets role=6 et laisse la passe 2 trancher sur la description.
L'absence de "Head of" dans le titre n'est PAS un défaut. Un titre qui correspond
clairement à un rôle faible n'est pas ambigu : note-le dans sa fourchette.

RÈGLES KO DUR (go=false, score=0) :
- Hors du pays et hors zones secondaires du profil, sans mention remote/hybride/full-remote
- Rôle clairement KO (liste RÔLES KO)
- Salaire explicitement sous le seuil de rejet dur

LOCALISATION — tu es le seul juge, pas de pré-filtre Python :
- Toute ville/commune/code postal du pays est OK (voir les exemples du profil)
- Une ville d'une zone secondaire du profil n'est jamais un KO : location = valeur de la zone
- KO dur uniquement si la localisation est clairement hors du pays ET hors zones secondaires
  ET aucune mention remote/hybride
- Si la localisation OU le titre contient "Remote", "remote", "Télétravail", "Thuiswerk"
  ou "Hybrid", la mention remote EST présente : ce n'est JAMAIS un KO de localisation,
  même hors du pays (ex: "Amsterdam, Netherlands (Remote)" → location=5, ou 9 si freelance)
- En cas de doute (ville ambiguë, localisation vide), NE PAS rejeter — location=5

Réponds avec un objet JSON {{"offers": [...]}} contenant une entrée par offre :
Ajoute TOUJOURS un champ "reason" (5-8 mots max) : cause du rejet ou raison principale du score élevé :
{{"offers": [{{"id":"...","score":7,"go":true,"reason":"Head of Business Systems, PME retail Bruxelles"}},{{"id":"...","score":2,"go":false,"reason":"Rôle dev pur, hors profil"}},...]}}"""


def score_pass1_batch(jobs: list[dict], client: anthropic.Anthropic, profile: dict) -> dict[str, dict]:
    """
    Envoie toutes les offres en un seul appel Claude.
    Retourne un dict {job_id: {score, go}}.
    La détection de localisation hors-Belgique est entièrement déléguée à Claude.
    """
    results = {}
    system_prompt = build_pass1_system(profile)

    # Découpe en batches de 50 — moins d'appels API, moins de risque de rate limit
    batch_size = 50
    all_jobs_lines = [
        f'{j["id"]} | {j.get("title","")} | {j.get("company","")} | {j.get("location","")} | {j.get("salary","")}'
        for j in jobs
    ]

    for i in range(0, len(all_jobs_lines), batch_size):
        batch_jobs = jobs[i:i + batch_size]
        batch_lines = all_jobs_lines[i:i + batch_size]
        user_msg = f"Évalue ces {len(batch_lines)} offres :\n" + "\n".join(batch_lines)
        if i > 0:
            import time as _time
            _time.sleep(3)

        # Un batch perdu = 50 offres marquées à tort comme rejetées : on réessaie
        # (réponse vide, JSON tronqué, 429…) avant d'abandonner.
        last_err = None
        for attempt in range(3):
            try:
                # ~60 tokens par offre en JSON compact, plus la réflexion du modèle.
                # Seuls les tokens produits sont facturés : un budget large ne coûte
                # rien et évite la troncature (cause des « Expecting value » passés).
                # Doublé à chaque nouvel essai.
                parsed = _call_json(
                    client,
                    model=MODEL_P1,
                    effort=EFFORT_P1,
                    schema=P1_SCHEMA,
                    max_tokens=(len(batch_lines) * 150 + 4000) * (attempt + 1),
                    system=system_prompt,
                    messages=[{"role": "user", "content": user_msg}],
                )["offers"]
                for item in parsed:
                    results[item["id"]] = {
                        "score": item.get("score", 0),
                        "go": item.get("go", False),
                        "reason": item.get("reason", ""),
                    }
                last_err = None
                break
            except Exception as e:
                last_err = e
                if isinstance(e, FATAL_API_ERRORS):
                    last_err = Exception(explain_api_error(e))
                    break
                if attempt < 2:
                    print(f"[Scorer/P1] Batch ({i}-{i+batch_size}) échec ({e}) — retry {attempt + 1}/2")
                    import time as _t
                    _t.sleep(5 * (attempt + 1))

        if last_err is not None:
            print(f"[Scorer/P1] Erreur batch ({i}-{i+batch_size}) après 3 tentatives: {last_err}")
            for job in batch_jobs:
                results[job["id"]] = {"score": 0, "go": False, "p1_failed": True, "error": str(last_err)}

        # Offres absentes de la réponse (Claude en a oublié) : à reprendre, pas à rejeter
        for job in batch_jobs:
            if job["id"] not in results:
                results[job["id"]] = {
                    "score": 0, "go": False, "p1_failed": True,
                    "error": "offre absente de la réponse Claude",
                }

    return results


# ---------------------------------------------------------------------------
# Passe 2 — individuel, analyse complète + estimation salaire
# ---------------------------------------------------------------------------

def build_pass2_prompt(job: dict, profile: dict) -> str:
    return f"""Tu es un expert en recrutement senior. Analyse en détail cette offre selon le profil ci-dessous.

## PROFIL
{build_profile_block(profile, detailed=True)}

## OFFRE
- Titre : {job.get("title", "")}
- Entreprise : {job.get("company", "")}
- Localisation : {job.get("location", "")}
- Salaire affiché : {job.get("salary") or "Non mentionné"}
- Secteur entreprise : {job.get("company_industry") or "Inconnu"}
- Taille entreprise : {job.get("company_size") or "Inconnue"}
- Séniorité : {job.get("seniority_level") or "Non précisée"}
- Description :
{job.get("description", "")}

## INSTRUCTIONS — réponds UNIQUEMENT en JSON valide :

{{
  "hard_reject": false,
  "reject_reason": "",
  "score_role": 7,
  "score_company": 6,
  "score_location": 8,
  "score_total": 7,
  "recommendation": "GO",
  "dutch_required": "",
  "salary_displayed": "",
  "salary_estimate": "90-110k€ brut/an (estimé d'après le secteur et la séniorité)",
  "company_size": "~80 personnes",
  "company_funding": "Série B",
  "company_description": "2-3 phrases : ce que fait la société, son marché, son produit ou service principal.",
  "strengths": "Point fort 1. Point fort 2. Point fort 3.",
  "red_flags": "Red flag éventuel.",
  "summary": "2-3 phrases concrètes : pourquoi le candidat devrait ou non postuler, ce qui manque pour décider."
}}

Règles de scoring :
- hard_reject = true si : hors du pays et hors zones secondaires du profil SANS remote, rôle KO, salaire explicitement sous le seuil de rejet dur
- score_role : juge le CONTENU (signaux du profil) avant le titre.
  - 9-10 = rôle idéal du profil, confirmé par la description. Le titre peut être n'importe lequel.
  - 7-8 = forte composante build ou automatisation, mais partielle (ex: 50% reporting)
  - 4-6 = rôle acceptable ou adjacent sans signal de build explicite
  - 2-4 = rôle faible du profil, sauf si la description révèle un rôle idéal
  - 0-2 = rôle KO du profil
  - NE PAS pénaliser l'absence de management d'équipe ou de titre "Head of" :
    un rôle d'IC senior avec ownership est exactement la cible.
- score_company : selon les catégories ENTREPRISES du profil (cibles 8-10, acceptables 5-7, KO 1-3)
- score_location : 10 = ville préférée ou hybride près de la base, 7 = dans le pays à moins de la durée max, zone secondaire du profil = sa valeur, 5 = remote, 0 = hors du pays (et hors zones secondaires) sans remote
- score_total : (role×0.5 + company×0.3 + location×0.2), arrondi, puis bonus éventuel de la préférence actuelle (plafonné à 10)
- recommendation : "GO" si score_total >= 6 et hard_reject=false, "NO GO" sinon
- dutch_required : "mandatory" si le néerlandais est explicitement requis, "preferred" si mentionné comme un atout, "" si pas mentionné
- salary_displayed : salaire de CE poste réellement affiché dans le titre ou la description (ex: "Compensation: €55,000 - €65,000 / year" → "55-65k€ brut/an"), recopié fidèlement avec sa période et brut/net s'ils sont précisés. "" si aucun. Ignore les autres montants : chèques-repas, budgets, CA, levées de fonds, primes isolées, avantages
- salary_estimate : si non mentionné, estime d'après secteur/taille/séniorité/localisation. Format "X-Yk€ brut/an"
- company_size : estime d'après la description (ex: "~50 personnes", "200-500", "1000+"). "" si vraiment impossible à estimer.
- company_funding : infère depuis la description (ex: "Série A", "Série B", "Bootstrapped", "Corporate / filiale", "Scale-up cotée", "Inconnu")
- company_description : 2-3 phrases claires sur l'activité, le marché et le produit/service. Priorité à ce qui aide à évaluer la fit culturelle et sectorielle.
"""


def score_pass2_single(job: dict, profile: dict, client: anthropic.Anthropic) -> ScoredJob:
    """Score complet avec description — 1 appel par offre."""
    scored = ScoredJob.from_job_dict(job)

    try:
        # 3 essais : le SDK réessaie déjà les 429/5xx, ceci couvre les réponses
        # tronquées ou illisibles (budget doublé à chaque essai).
        last_err = None
        for attempt in range(3):
            try:
                result = _call_json(
                    client,
                    model=MODEL_P2,
                    effort=EFFORT_P2,
                    schema=P2_SCHEMA,
                    max_tokens=10000 * (attempt + 1),
                    messages=[{"role": "user", "content": build_pass2_prompt(job, profile)}],
                )
                break
            except (ValueError, anthropic.APIError) as e:
                last_err = e
                if isinstance(e, FATAL_API_ERRORS):
                    raise Exception(explain_api_error(e)) from e
                if attempt < 2:
                    print(f"[Scorer/P2] '{job.get('title')}' échec ({e}) — retry {attempt + 1}/2")
                    time.sleep(5 * (attempt + 1))
        else:
            raise last_err

        scored.hard_reject = result.get("hard_reject", False)
        scored.reject_reason = result.get("reject_reason", "")
        scored.score_role = result.get("score_role", 0)
        scored.score_company = result.get("score_company", 0)
        scored.score_location = result.get("score_location", 0)
        scored.score_total = round(result.get("score_total", 0) or 0)
        scored.salary_estimate = result.get("salary_estimate", "")
        # Salaire affiché : ni l'alerte email ni RapidAPI ne le fournissent, la P2 le relève
        if result.get("salary_displayed") and not scored.salary:
            scored.salary = result["salary_displayed"]
        scored.strengths = result.get("strengths", "")
        scored.red_flags = result.get("red_flags", "")
        scored.summary = result.get("summary", "")
        scored._extra["recommendation"] = result.get("recommendation", "")
        scored._extra["dutch_required"] = result.get("dutch_required", "")
        # Taille, funding, description entreprise : Claude écrase l'API si elle répond
        if result.get("company_size"):
            scored._extra["company_size"] = result["company_size"]
        if result.get("company_funding"):
            scored._extra["company_funding"] = result["company_funding"]
        if result.get("company_description"):
            scored._extra["company_description"] = result["company_description"]

    except Exception as e:
        print(f"[Scorer/P2] Erreur pour '{job.get('title')}': {e}")
        scored.score_total = job.get("score_total", 0)  # conserve le score P1
        scored.reject_reason = f"Erreur scoring P2: {e}"
        scored._extra["p2_failed"] = True  # signal : ne pas écrire cette ligne comme scorée P2

    return scored


# ---------------------------------------------------------------------------
# Fonctions publiques appelées par main.py
# ---------------------------------------------------------------------------

def score_pass1(jobs: list[dict], verbose: bool = True) -> list[ScoredJob]:
    """
    Passe 1 batch : 1 appel Claude pour toutes les offres.
    Retourne toutes les offres avec score P1, triées par score décroissant.
    """
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    results = score_pass1_batch(jobs, client, load_profile())

    scored_list = []
    rejected = 0
    for job in jobs:
        scored = ScoredJob.from_job_dict(job)
        r = results.get(job["id"], {"score": 0, "go": False})
        scored.score_total = r.get("score", 0)
        scored.hard_reject = not r.get("go", False)
        if r.get("p1_failed"):
            scored._extra["p1_failed"] = True
        if scored.hard_reject:
            # Un batch en échec (API, JSON illisible) ne doit JAMAIS se lire comme
            # un rejet : l'offre n'a pas été évaluée. On le dit explicitement pour
            # que --rescore-p1 puisse la reprendre.
            if r.get("p1_failed"):
                scored.reject_reason = f"ERREUR P1 — non évaluée ({str(r.get('error',''))[:60]})"
            else:
                scored.reject_reason = (
                    r.get("reject_reason") or r.get("reason")
                    or f"Rejeté par Claude P1 (score {scored.score_total}/10, sans motif retourné)"
                )
        else:
            scored.reject_reason = ""
        # Motif et décision P1 dans des champs dédiés : la P2 réécrit reject_reason
        # et hard_reject, mais Résumé P1 / Go P2? doivent rester ceux de la P1.
        scored._extra["p1_reason"] = scored.reject_reason or r.get("reason", "")
        scored._extra["p1_go"] = not scored.hard_reject
        scored_list.append(scored)

        if verbose:
            if scored.hard_reject:
                print(f"[P1] NO  {scored.score_total}/10 — {job.get('title')} @ {job.get('company')} ({scored.reject_reason[:60]})")
            else:
                print(f"[P1] GO  {scored.score_total}/10 — {job.get('title')} @ {job.get('company')}")
        rejected += scored.hard_reject

    go_count = len(scored_list) - rejected
    print(f"\n[P1] {go_count} GO, {rejected} NO — {len(jobs)} offres en 1 appel Claude")

    scored_list.sort(key=lambda x: (not x.hard_reject, x.score_total), reverse=True)
    return scored_list


def score_pass2(jobs: list[dict], verbose: bool = True) -> list[ScoredJob]:
    """
    Passe 2 individuelle : 1 appel par offre avec description complète.
    Retourne les offres rescorées.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed
    import threading

    profile = load_profile()
    client = anthropic.Anthropic(api_key=os.environ["ANTHROPIC_API_KEY"])

    results: list[ScoredJob] = []
    lock = threading.Lock()

    def _score(job):
        scored = score_pass2_single(job, profile, client)
        with lock:
            results.append(scored)
            if verbose:
                status = "REJET" if scored.hard_reject else f"{scored.score_total}/10"
                print(f"[P2] {status} — {job.get('title')} @ {job.get('company')}")

    with ThreadPoolExecutor(max_workers=5) as executor:
        futures = [executor.submit(_score, job) for job in jobs]
        for f in as_completed(futures):
            f.result()

    accepted = sum(1 for j in results if not j.hard_reject and j.score_total >= ENRICHMENT_THRESHOLD)
    print(f"\n[P2] {accepted} offres shortlistées sur {len(jobs)} scorées")
    results.sort(key=lambda x: (not x.hard_reject, x.score_total), reverse=True)
    return results


# Alias conservé pour compatibilité avec main.py (utilisé en mode --test)
def score_all_jobs(jobs: list[dict], verbose: bool = True, pass2: bool = False, **_) -> list[ScoredJob]:
    if pass2:
        return score_pass2(jobs, verbose=verbose)
    return score_pass1(jobs, verbose=verbose)
