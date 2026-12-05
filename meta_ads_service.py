"""Meta Marketing API v21.0 service for automated Instagram post promotions."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from meta_publisher import GRAPH_API_BASE_URL, _extract_meta_error

logger = logging.getLogger(__name__)

DEFAULT_ADS_COUNTRIES = [
    "US", "CA", "PR", "ES", "GB", "DE", "FR", "IT", "PT",
    "MX", "PA", "CR", "CL", "UY",
]
DEFAULT_SAVED_AUDIENCE_NAME = "mujeres"
DEFAULT_IG_POSITIONS = ("stream", "reels", "story")
DEPRECATED_IG_POSITIONS = {"explore", "explore_home"}
EU_DSA_COUNTRIES = {
    "AT", "BE", "BG", "HR", "CY", "CZ", "DK", "EE", "FI", "FR",
    "DE", "GR", "HU", "IE", "IT", "LV", "LT", "LU", "MT", "NL",
    "PL", "PT", "RO", "SK", "SI", "ES", "SE", "IS", "LI", "NO",
}


class MetaAdsError(RuntimeError):
    """Raised when creating a Meta Ads promotion fails."""


@dataclass(frozen=True, slots=True)
class MetaAdResult:
    """Identifiers and budget summary of a created Meta Ads promotion."""

    ad_account_id: str
    campaign_id: str
    adset_id: str
    creative_id: str
    ad_id: str
    daily_budget_usd: float
    duration_days: int
    status: str
    audience_used: str = ""
    payment_method_summary: str = ""


async def list_accessible_ad_accounts(access_token: str) -> list[dict[str, Any]]:
    """Return active/accessible Meta Ad Accounts for the configured token."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
        response = await client.get(
            f"{GRAPH_API_BASE_URL}/me/adaccounts",
            params={
                "fields": "id,name,account_status,currency",
                "access_token": access_token,
            },
        )
        if response.is_error:
            raise MetaAdsError(
                f"No se pudieron listar cuentas publicitarias: {_extract_meta_error(response)}"
            )
        return list(response.json().get("data", []))


async def _resolve_facebook_page_info(
    client: httpx.AsyncClient,
    access_token: str,
    ig_user_id: str,
) -> tuple[str, str]:
    response = await client.get(
        f"{GRAPH_API_BASE_URL}/me/accounts",
        params={
            "fields": "id,name,instagram_business_account",
            "access_token": access_token,
        },
    )
    if response.is_error:
        raise MetaAdsError(
            f"Error obteniendo páginas de Facebook vinculadas: {_extract_meta_error(response)}"
        )

    pages = response.json().get("data", [])
    for page in pages:
        ig_acc = page.get("instagram_business_account") or {}
        if str(ig_acc.get("id", "")) == str(ig_user_id):
            return str(page["id"]), str(page.get("name", "")).strip()

    if pages:
        return str(pages[0]["id"]), str(pages[0].get("name", "")).strip()
    raise MetaAdsError(
        "No se encontró ninguna Página de Facebook vinculada a IG_USER_ID para crear el AdCreative."
    )


async def _resolve_facebook_page_id(
    client: httpx.AsyncClient,
    access_token: str,
    ig_user_id: str,
) -> str:
    page_id, _ = await _resolve_facebook_page_info(client, access_token, ig_user_id)
    return page_id


def _requires_dsa_fields(targeting: dict[str, Any]) -> bool:
    """Return True if targeting includes EU/EEA countries requiring `dsa_beneficiary`/`dsa_payor`."""
    geo = targeting.get("geo_locations") if isinstance(targeting, dict) else {}
    if not isinstance(geo, dict):
        return False
    countries = geo.get("countries") or []
    return any(str(c).strip().upper() in EU_DSA_COUNTRIES for c in countries)


async def _check_boost_eligibility(
    client: httpx.AsyncClient,
    ig_media_id: str,
    access_token: str,
) -> None:
    response = await client.get(
        f"{GRAPH_API_BASE_URL}/{ig_media_id}",
        params={
            "fields": "boost_eligibility_info",
            "access_token": access_token,
        },
    )
    if response.is_error:
        logger.warning(
            "No se pudo verificar boost_eligibility_info de media_id=%s: %s",
            ig_media_id,
            _extract_meta_error(response),
        )
        return

    info = response.json().get("boost_eligibility_info") or {}
    eligible = info.get("eligible_to_boost")
    if eligible is False:
        reasons = info.get("boost_ineligible_reason") or "Sin razón especificada"
        raise MetaAdsError(
            f"La publicación {ig_media_id} no es elegible para promocionar en Meta Ads: {reasons}"
        )


def _clean_instagram_positions(raw_positions: Any) -> list[str]:
    """Filter out deprecated IG placements (e.g. `explore` in v21+) and return valid defaults."""
    if isinstance(raw_positions, (list, tuple)):
        cleaned = [
            str(pos).strip().lower()
            for pos in raw_positions
            if str(pos).strip().lower() not in DEPRECATED_IG_POSITIONS
            and str(pos).strip()
        ]
        if cleaned:
            return cleaned
    return list(DEFAULT_IG_POSITIONS)


def _default_fallback_targeting() -> dict[str, Any]:
    return {
        "geo_locations": {"countries": DEFAULT_ADS_COUNTRIES},
        "age_min": 25,
        "age_max": 54,
        "publisher_platforms": ["instagram"],
        "instagram_positions": list(DEFAULT_IG_POSITIONS),
        "targeting_automation": {"advantage_audience": 0},
    }


async def _inspect_ad_account_billing(
    client: httpx.AsyncClient,
    normalized_act: str,
    access_token: str,
) -> str:
    """Verify ad account is active and inspect its configured payment method (`funding_source`)."""
    response = await client.get(
        f"{GRAPH_API_BASE_URL}/{normalized_act}",
        params={
            "fields": "id,name,account_status,disable_reason,funding_source,funding_source_details,currency",
            "access_token": access_token,
        },
    )
    if response.is_error:
        logger.warning(
            "No se pudo inspeccionar facturación de %s: %s",
            normalized_act,
            _extract_meta_error(response),
        )
        return "Tarjeta predeterminada de la cuenta (no verificable por permisos)"

    payload = response.json()
    account_status = payload.get("account_status")
    if account_status is not None and int(account_status) != 1:
        disable_reason = payload.get("disable_reason", "N/A")
        raise MetaAdsError(
            f"La cuenta publicitaria {normalized_act} no está activa "
            f"(account_status={account_status}, disable_reason={disable_reason}). "
            "Verifica la tarjeta o el estado de facturación en Meta Ads Manager."
        )

    details = payload.get("funding_source_details")
    funding_source = payload.get("funding_source")
    if isinstance(details, dict) and details.get("display_string"):
        return str(details["display_string"]).strip()
    if funding_source:
        return f"Método de pago activo en cuenta (id={funding_source})"

    logger.warning(
        "La cuenta %s no devolvió funding_source (puede requerir permiso ads_read/finance o no tener tarjeta vinculada).",
        normalized_act,
    )
    return "Sin detalle visible (Meta cobrará al método principal configurado si existe)"


def _sanitize_saved_targeting(raw_targeting: dict[str, Any]) -> dict[str, Any]:
    """Strip non-IG / read-only saved-audience fields and normalize Advantage+ flags for v21."""
    targeting = dict(raw_targeting)
    for drop_key in (
        "facebook_positions",
        "messenger_positions",
        "audience_network_positions",
        "effective_audience_network_positions",
        "effective_facebook_positions",
        "effective_messenger_positions",
        "device_platforms",
        "targeting_optimization",
        "brand_safety_content_filter_levels",
        "is_saved_audience",
    ):
        targeting.pop(drop_key, None)

    targeting["publisher_platforms"] = ["instagram"]
    targeting["instagram_positions"] = _clean_instagram_positions(
        targeting.get("instagram_positions")
    )
    # Explicit age_max < 65 or saved demographic specs require advantage_audience=0 in v21+
    targeting["targeting_automation"] = {"advantage_audience": 0}
    return targeting


def _minimal_ig_targeting_from(
    raw_targeting: dict[str, Any],
    *,
    include_positions: bool = True,
) -> dict[str, Any]:
    """Build a minimal v21-safe IG targeting dict preserving core demographic keys."""
    minimal: dict[str, Any] = {
        "geo_locations": raw_targeting.get("geo_locations") or {"countries": DEFAULT_ADS_COUNTRIES},
        "publisher_platforms": ["instagram"],
        "targeting_automation": {"advantage_audience": 0},
    }
    if include_positions:
        minimal["instagram_positions"] = _clean_instagram_positions(
            raw_targeting.get("instagram_positions")
        )
    for key in ("genders", "age_min", "age_max", "locales"):
        if key in raw_targeting and raw_targeting[key] is not None:
            minimal[key] = raw_targeting[key]
    return minimal


async def _cleanup_empty_campaign(
    client: httpx.AsyncClient,
    campaign_id: str,
    access_token: str,
) -> None:
    """Best-effort delete of an orphan campaign when AdSet/Creative/Ad creation fails."""
    try:
        await client.post(
            f"{GRAPH_API_BASE_URL}/{campaign_id}",
            data={"status": "DELETED", "access_token": access_token},
        )
    except Exception:
        pass


async def _resolve_saved_audience_targeting(
    client: httpx.AsyncClient,
    normalized_act: str,
    audience_name: str,
    access_token: str,
) -> tuple[dict[str, Any], str]:
    """Fetch Saved Audience by name (e.g. 'mujeres') and extract its `targeting` spec for Instagram."""
    target_norm = audience_name.strip().lower()
    if not target_norm:
        return _default_fallback_targeting(), "Predeterminado (sin nombre de público configurado)"

    response = await client.get(
        f"{GRAPH_API_BASE_URL}/{normalized_act}/saved_audiences",
        params={
            "fields": "id,name,targeting",
            "limit": 100,
            "access_token": access_token,
        },
    )
    if response.is_error:
        logger.warning(
            "No se pudieron consultar saved_audiences de %s (%s); usando targeting predeterminado.",
            normalized_act,
            _extract_meta_error(response),
        )
        return _default_fallback_targeting(), f"Predeterminado (error consultando '{audience_name}')"

    audiences = response.json().get("data", [])
    matched = next(
        (a for a in audiences if str(a.get("name", "")).strip().lower() == target_norm),
        None,
    )
    if matched is None:
        matched = next(
            (a for a in audiences if target_norm in str(a.get("name", "")).strip().lower()),
            None,
        )

    if matched is None or not isinstance(matched.get("targeting"), dict):
        logger.warning(
            "No se encontró el público guardado '%s' en %s; usando targeting predeterminado.",
            audience_name,
            normalized_act,
        )
        return _default_fallback_targeting(), f"Predeterminado (no se encontró '{audience_name}')"

    targeting = _sanitize_saved_targeting(matched["targeting"])

    matched_name = str(matched.get("name", audience_name))
    matched_id = str(matched.get("id", ""))
    label = f"Público guardado '{matched_name}' (id={matched_id})"
    logger.info("Usando %s para Meta Ads en %s.", label, normalized_act)
    return targeting, label


async def inspect_meta_ads_setup(
    access_token: str,
    ad_account_id: str,
    saved_audience_name: str = DEFAULT_SAVED_AUDIENCE_NAME,
) -> tuple[str, str]:
    """Return `(payment_method_summary, audience_summary)` for diagnostics/previews."""
    if not ad_account_id:
        return "META_AD_ACCOUNT_ID no configurado", "N/A"
    normalized_act = (
        ad_account_id if ad_account_id.startswith("act_") else f"act_{ad_account_id}"
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
        payment_summary = await _inspect_ad_account_billing(client, normalized_act, access_token)
        _, audience_label = await _resolve_saved_audience_targeting(
            client, normalized_act, saved_audience_name, access_token
        )
        return payment_summary, audience_label


async def promote_instagram_post(
    access_token: str,
    ig_user_id: str,
    ad_account_id: str,
    ig_media_id: str,
    post_name: str,
    daily_budget_usd: float,
    duration_days: int,
    target_link: str = "",
    saved_audience_name: str = DEFAULT_SAVED_AUDIENCE_NAME,
    dsa_beneficiary: str = "",
    dsa_payor: str = "",
) -> MetaAdResult:
    """Create Campaign -> AdSet (using saved audience + account card) -> AdCreative -> Ad in Meta Ads."""
    normalized_act = (
        ad_account_id if ad_account_id.startswith("act_") else f"act_{ad_account_id}"
    )
    safe_daily_usd = round(min(max(daily_budget_usd or 4.0, 1.0), 25.0), 2)
    safe_days = min(max(int(duration_days or 5), 1), 30)
    daily_budget_cents = int(round(safe_daily_usd * 100))

    now_utc = datetime.now(timezone.utc)
    start_time = (now_utc + timedelta(minutes=5)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    end_time = (now_utc + timedelta(days=safe_days)).strftime("%Y-%m-%dT%H:%M:%S+0000")
    clean_name = post_name.strip()[:80] or f"IG_{ig_media_id}"

    async with httpx.AsyncClient(timeout=httpx.Timeout(30.0)) as client:
        await _check_boost_eligibility(client, ig_media_id, access_token)
        payment_summary = await _inspect_ad_account_billing(client, normalized_act, access_token)
        targeting, audience_used = await _resolve_saved_audience_targeting(
            client,
            normalized_act,
            saved_audience_name,
            access_token,
        )
        page_id, page_name = await _resolve_facebook_page_info(client, access_token, ig_user_id)
        resolved_beneficiary = (dsa_beneficiary or page_name or "NELHEALTHCOACH").strip()
        resolved_payor = (dsa_payor or resolved_beneficiary).strip()

        # 1. Campaign
        camp_resp = await client.post(
            f"{GRAPH_API_BASE_URL}/{normalized_act}/campaigns",
            data={
                "name": f"NHC - {clean_name}",
                "objective": "OUTCOME_ENGAGEMENT",
                "status": "ACTIVE",
                "special_ad_categories": "[]",
                "is_adset_budget_sharing_enabled": "false",
                "access_token": access_token,
            },
        )
        if camp_resp.is_error:
            raise MetaAdsError(
                f"Error creando Campaign en Meta Ads: {_extract_meta_error(camp_resp)}"
            )
        campaign_id = str(camp_resp.json()["id"])

        # 2. AdSet (OUTCOME_ENGAGEMENT + POST_ENGAGEMENT requires ON_POST + promoted_object.page_id in v21+)
        adset_payload = {
            "name": f"NHC AdSet - {clean_name}",
            "campaign_id": campaign_id,
            "daily_budget": str(daily_budget_cents),
            "billing_event": "IMPRESSIONS",
            "optimization_goal": "POST_ENGAGEMENT",
            "destination_type": "ON_POST",
            "promoted_object": json.dumps({"page_id": page_id}),
            "bid_strategy": "LOWEST_COST_WITHOUT_CAP",
            "start_time": start_time,
            "end_time": end_time,
            "targeting": json.dumps(targeting),
            "status": "ACTIVE",
            "access_token": access_token,
        }
        if _requires_dsa_fields(targeting):
            adset_payload["dsa_beneficiary"] = resolved_beneficiary
            adset_payload["dsa_payor"] = resolved_payor

        adset_resp = await client.post(
            f"{GRAPH_API_BASE_URL}/{normalized_act}/adsets",
            data=adset_payload,
        )
        if adset_resp.is_error:
            first_err = _extract_meta_error(adset_resp)
            if (
                "3858081" in first_err or "anunciante" in first_err.lower() or "beneficiary" in first_err.lower()
            ) and "dsa_beneficiary" not in adset_payload:
                logger.warning(
                    "Meta exigió dsa_beneficiary/dsa_payor (%s); reintentando con '%s'.",
                    first_err,
                    resolved_beneficiary,
                )
                adset_payload["dsa_beneficiary"] = resolved_beneficiary
                adset_payload["dsa_payor"] = resolved_payor
                adset_resp = await client.post(
                    f"{GRAPH_API_BASE_URL}/{normalized_act}/adsets",
                    data=adset_payload,
                )
                if adset_resp.is_error:
                    first_err = _extract_meta_error(adset_resp)
            minimal_targeting = _minimal_ig_targeting_from(targeting)
            if adset_resp.is_error and minimal_targeting != targeting:
                logger.warning(
                    "Meta rechazó AdSet con targeting completo (%s); reintentando con targeting demográfico limpio.",
                    first_err,
                )
                retry_payload = {**adset_payload, "targeting": json.dumps(minimal_targeting)}
                adset_resp = await client.post(
                    f"{GRAPH_API_BASE_URL}/{normalized_act}/adsets",
                    data=retry_payload,
                )
        if adset_resp.is_error:
            retry_err = _extract_meta_error(adset_resp)
            no_pos_targeting = _minimal_ig_targeting_from(targeting, include_positions=False)
            logger.warning(
                "Meta rechazó AdSet con posiciones IG (%s); reintentando sin instagram_positions explícito.",
                retry_err,
            )
            retry_payload_no_pos = {**adset_payload, "targeting": json.dumps(no_pos_targeting)}
            adset_resp = await client.post(
                f"{GRAPH_API_BASE_URL}/{normalized_act}/adsets",
                data=retry_payload_no_pos,
            )
        if adset_resp.is_error:
            err_msg = _extract_meta_error(adset_resp)
            await _cleanup_empty_campaign(client, campaign_id, access_token)
            raise MetaAdsError(
                f"Error creando AdSet en Meta Ads (campaign_id={campaign_id}): {err_msg}"
            )
        adset_id = str(adset_resp.json()["id"])

        # 3. AdCreative from published IG media
        creative_resp = await client.post(
            f"{GRAPH_API_BASE_URL}/{normalized_act}/adcreatives",
            data={
                "name": f"NHC Creative - {clean_name}",
                "object_id": page_id,
                "instagram_user_id": ig_user_id,
                "source_instagram_media_id": ig_media_id,
                "access_token": access_token,
            },
        )
        if creative_resp.is_error:
            err_msg = _extract_meta_error(creative_resp)
            await _cleanup_empty_campaign(client, campaign_id, access_token)
            raise MetaAdsError(
                f"Error creando AdCreative en Meta Ads (adset_id={adset_id}): {err_msg}"
            )
        creative_id = str(creative_resp.json()["id"])

        # 4. Ad
        ad_resp = await client.post(
            f"{GRAPH_API_BASE_URL}/{normalized_act}/ads",
            data={
                "name": f"NHC Ad - {clean_name}",
                "adset_id": adset_id,
                "creative": json.dumps({"creative_id": creative_id}),
                "status": "ACTIVE",
                "access_token": access_token,
            },
        )
        if ad_resp.is_error:
            err_msg = _extract_meta_error(ad_resp)
            await _cleanup_empty_campaign(client, campaign_id, access_token)
            raise MetaAdsError(
                f"Error creando Ad en Meta Ads (creative_id={creative_id}): {err_msg}"
            )
        ad_id = str(ad_resp.json()["id"])

    logger.info(
        "Promoción Meta Ads creada: ad_account=%s, campaign=%s, adset=%s, ad=%s ($%.2f/día x %d días, audience=%s, pago=%s).",
        normalized_act,
        campaign_id,
        adset_id,
        ad_id,
        safe_daily_usd,
        safe_days,
        audience_used,
        payment_summary,
    )
    return MetaAdResult(
        ad_account_id=normalized_act,
        campaign_id=campaign_id,
        adset_id=adset_id,
        creative_id=creative_id,
        ad_id=ad_id,
        daily_budget_usd=safe_daily_usd,
        duration_days=safe_days,
        status="ACTIVE",
        audience_used=audience_used,
        payment_method_summary=payment_summary,
    )


async def fetch_meta_ads_weekly_insights(
    access_token: str,
    ad_account_id: str,
    since_date: str,
    until_date: str,
) -> list[dict[str, Any]]:
    """Fetch campaign-level Meta Ads performance metrics for `[since_date, until_date]`."""
    if not ad_account_id:
        return []

    normalized_act = (
        ad_account_id if ad_account_id.startswith("act_") else f"act_{ad_account_id}"
    )
    try:
        async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
            response = await client.get(
                f"{GRAPH_API_BASE_URL}/{normalized_act}/insights",
                params={
                    "level": "campaign",
                    "fields": "campaign_id,campaign_name,spend,impressions,reach,clicks,cpc,cpm,actions",
                    "time_range": json.dumps({"since": since_date, "until": until_date}),
                    "limit": 50,
                    "access_token": access_token,
                },
            )
            if response.is_error:
                logger.warning(
                    "No se pudieron consultar métricas de Meta Ads (%s): %s",
                    normalized_act,
                    _extract_meta_error(response),
                )
                return []
            return list(response.json().get("data", []))
    except Exception as exc:
        logger.warning("Error consultando insights de Meta Ads (%s): %s", normalized_act, exc)
        return []
