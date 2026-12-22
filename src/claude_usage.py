"""
Dépense Claude (API) de l'organisation, par modèle — commande --claude-usage.

L'API Anthropic ne donne pas le solde de crédit restant : seulement ce qui a été
dépensé (Usage and Cost Analytics API). Le solde estimé = montant rechargé
(fourni par l'utilisateur) − dépense depuis la recharge.

Limites de la donnée :
- montants avant déduction des crédits, en dollars ;
- retard de 4 h en général, jusqu'à 24 h (data_refreshed_at) ;
- toute l'organisation : inclut les usages hors Alpheo (Console, Claude Code…).

Nécessite une clé Admin API (sk-ant-admin01-…) dans .env : ANTHROPIC_ADMIN_KEY.
Le SDK installé (0.x) n'a pas l'Admin API (arrivée en 1.x) : appel HTTP direct.
"""

import os
from collections import defaultdict
from datetime import datetime, timedelta, timezone

import requests

COST_URL = "https://api.anthropic.com/v1/organizations/analytics/cost"
HEADERS_BASE = {
    "anthropic-version": "2026-10-21",
    "anthropic-beta": "analytics-usage-cost-2026-08-24",
}
MAX_SPAN_DAYS = 31  # une requête couvre au plus 31 jours


def _fetch_cost_by_model(admin_key: str, start: datetime, end: datetime) -> tuple[dict, str]:
    """Somme des coûts (en dollars) par modèle sur [start, end). Retourne ({modèle: $}, data_refreshed_at)."""
    totals: dict[str, float] = defaultdict(float)
    refreshed = ""
    params = {
        "starting_at": start.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "ending_at": end.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "group_by[]": "model",
        "limit": 1000,
    }
    page = None
    while True:
        q = dict(params, **({"page": page} if page else {}))
        r = requests.get(COST_URL, headers={**HEADERS_BASE, "x-api-key": admin_key}, params=q, timeout=30)
        if r.status_code in (401, 403):
            raise PermissionError(
                f"HTTP {r.status_code} — clé refusée. Il faut une clé Admin API (sk-ant-admin01-…) "
                f"dans ANTHROPIC_ADMIN_KEY, pas la clé API habituelle. Détail : {r.text[:200]}"
            )
        r.raise_for_status()
        body = r.json()
        refreshed = body.get("data_refreshed_at") or refreshed
        for row in body.get("data", []):
            model = (row.get("group") or {}).get("model") or "(sans modèle : outils, sessions…)"
            amount_cents = float((row.get("cost") or {}).get("amount") or 0)
            totals[model] += amount_cents / 100
        if body.get("has_more") and body.get("next_page"):
            page = body["next_page"]
        else:
            return dict(totals), refreshed


def run_claude_usage(since: str = "", credit: float | None = None):
    admin_key = os.environ.get("ANTHROPIC_ADMIN_KEY", "")
    if not admin_key:
        print("\n[Claude] ANTHROPIC_ADMIN_KEY absente de .env.")
        print("[Claude] Créer une clé Admin API (rôle admin requis) : https://platform.claude.com/keys/admin-keys")
        print("[Claude] puis ajouter dans .env : ANTHROPIC_ADMIN_KEY=sk-ant-admin01-…")
        return

    now = datetime.now(timezone.utc)
    if since:
        start = datetime.strptime(since, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        label = f"depuis le {since}"
    else:
        start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        label = f"ce mois-ci (depuis le {start:%Y-%m-%d})"
    # L'API refuse les dates avant 2026-01-01 et au-delà de 365 jours en arrière
    floor = max(datetime(2026, 1, 1, tzinfo=timezone.utc), now - timedelta(days=365))
    if start < floor:
        print(f"[Claude] Début ramené au {floor:%Y-%m-%d} (l'API ne remonte pas plus loin)")
        start = floor

    totals: dict[str, float] = defaultdict(float)
    refreshed = ""
    chunk_start = start
    try:
        while chunk_start < now:  # découpe en tranches de 31 jours max
            chunk_end = min(chunk_start + timedelta(days=MAX_SPAN_DAYS), now)
            part, ref = _fetch_cost_by_model(admin_key, chunk_start, chunk_end)
            for m, v in part.items():
                totals[m] += v
            refreshed = ref or refreshed
            chunk_start = chunk_end
    except PermissionError as e:
        print(f"\n[Claude] {e}")
        return
    except requests.RequestException as e:
        print(f"\n[Claude] Erreur API : {e}")
        return

    total = sum(totals.values())
    print(f"\n[Claude] Dépense API de l'organisation {label} : {total:.2f} $")
    for model, v in sorted(totals.items(), key=lambda kv: -kv[1]):
        if v >= 0.005:
            print(f"  {v:8.2f} $  {model}")
    if refreshed:
        print(f"  (données complètes jusqu'au {refreshed} — retard habituel 4 h, jusqu'à 24 h)")
    print("  Montants avant déduction des crédits ; inclut tout l'usage de l'organisation, pas seulement Alpheo.")
    if credit is not None:
        print(f"\n[Claude] Solde estimé : {credit:.2f} $ rechargés − {total:.2f} $ dépensés = {credit - total:.2f} $")
        if not since:
            print("  (pour que l'estimation soit juste, --usage-since doit être la date de la recharge)")
    print("  Solde exact : https://platform.claude.com/settings/billing")
