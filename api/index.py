"""Aegis API: FastAPI app served as a Vercel Python function (all /api/* routes)."""

from __future__ import annotations

import asyncio
import datetime as dt
import sys
from functools import lru_cache
from pathlib import Path

import math
from typing import Literal

from fastapi import FastAPI, HTTPException, Query
from pydantic import BaseModel, Field, field_validator

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _lib import anomaly, config, hs_codes, jurisdiction, memo, mirror, radar, registry, sanctions, trade  # noqa: E402
from _lib.names import normalize  # noqa: E402

app = FastAPI(
    title="Aegis API",
    description="Open-Source Trade Intelligence & Dual-Use Sanctions Radar: sanctions screening, route risk, briefings.",
    version="1.0.0",
    docs_url="/api/docs",
    openapi_url="/api/openapi.json",
)


def _valid_hs(v: str) -> str:
    code = hs_codes.clean_hs(v)
    if not hs_codes.HS_PATTERN.match(code):
        raise ValueError("Enter a six-digit HS code.")
    if not hs_codes.real_chapter(code):
        raise ValueError(f"Not a valid HS code: {code[:2]} is not an HS chapter. Chapters run 01–97, and 77 is unused.")
    return code


def _valid_intermediary(v: str) -> str:
    v = v.upper()
    if v not in config.INTERMEDIARIES:
        raise ValueError("Transit country not covered. Choose one from the list.")
    return v


def _screenable(v: str) -> str:
    """The lists are matched in Latin script: a name with no Latin letters or digits cannot be screened."""
    v = v.strip()
    if len(v) < 2:
        raise ValueError("Enter a name of at least two characters.")
    if not normalize(v):
        raise ValueError(f"'{v[:40]}' has no Latin or Cyrillic letters. Enter the name in Latin or Cyrillic script to screen it.")
    return v


def _valid_weights(v: dict[str, float] | None) -> dict[str, float] | None:
    if v is None:
        return None
    if set(v) - set(anomaly.WEIGHTS) or any(x < 0 or x > 100 for x in v.values()):
        raise ValueError("Route risk weights must be parts of the score, each from 0 to 100. Reset the weights and try again.")
    return v


class Review(BaseModel):
    """An officer's decision on one listed match for one screened name."""

    subject: str = Field(max_length=200)
    match_id: str = Field(max_length=200)
    decision: Literal["same", "different"]
    reason: str = Field(max_length=300)
    at: str | None = Field(default=None, max_length=40, description="When the officer recorded it (ISO 8601)")
    by: str | None = Field(default=None, max_length=80, description="Who recorded it")

    @field_validator("reason")
    @classmethod
    def _reason(cls, v: str) -> str:
        v = v.strip()
        if len(v) < 10:
            raise ValueError("Give a reason of at least 10 characters for the decision.")
        return v


class AssessRequest(BaseModel):
    company: str = Field(min_length=2, max_length=200, examples=["Tech Alliance LLC"])
    jurisdiction: str | None = Field(default=None, examples=["KG"])
    ubos: list[str] = Field(default_factory=list, max_length=10)
    hs: str = Field(examples=["854231"])
    exporter: str = config.DEFAULT_EXPORTER
    intermediary: str = Field(examples=["KG"])
    live: bool = False
    weights: dict[str, float] | None = Field(default=None, description="Route risk weights; rescaled to 100")
    # A buyer and 10 owners, up to 8 listed hits each
    reviews: list[Review] = Field(default_factory=list, max_length=100)

    @field_validator("company")
    @classmethod
    def _strip(cls, v: str) -> str:
        return _screenable(v)

    @field_validator("ubos")
    @classmethod
    def _ubos(cls, v: list[str]) -> list[str]:
        return [_screenable(u[:120]) for u in v if u and u.strip()]

    @field_validator("hs")
    @classmethod
    def _hs(cls, v: str) -> str:
        return _valid_hs(v)

    @field_validator("jurisdiction")
    @classmethod
    def _jur(cls, v: str | None) -> str | None:
        return v.strip().upper()[:2] if v and v.strip() else None

    @field_validator("exporter")
    @classmethod
    def _exporter(cls, v: str) -> str:
        if v not in config.EXPORTERS:
            raise ValueError("Exporter not covered. Choose one from the list.")
        return v

    @field_validator("intermediary")
    @classmethod
    def _intermediary(cls, v: str) -> str:
        return _valid_intermediary(v)

    @field_validator("weights")
    @classmethod
    def _weights(cls, v: dict[str, float] | None) -> dict[str, float] | None:
        return _valid_weights(v)


class CalculateRequest(BaseModel):
    """What-if input for route risk: yearly exports entered by the user instead of fetched."""

    hs: str = Field(examples=["848210"])
    intermediary: str = Field(examples=["KZ"])
    years: list[int] = Field(min_length=3, max_length=20, examples=[[2017, 2018, 2019, 2020, 2021, 2022, 2023, 2024, 2025]])
    values: list[float] = Field(description="Exports to the transit country per year")
    russia: list[float] = Field(description="Direct exports to Russia per year")
    screening: Literal["CLEAN", "PARTIAL", "MATCH"] = "CLEAN"
    weights: dict[str, float] | None = None

    @field_validator("hs")
    @classmethod
    def _hs(cls, v: str) -> str:
        return _valid_hs(v)

    @field_validator("intermediary")
    @classmethod
    def _intermediary(cls, v: str) -> str:
        return _valid_intermediary(v)

    @field_validator("weights")
    @classmethod
    def _weights(cls, v: dict[str, float] | None) -> dict[str, float] | None:
        return _valid_weights(v)

    @field_validator("values", "russia")
    @classmethod
    def _amounts(cls, v: list[float]) -> list[float]:
        if any(not math.isfinite(x) or x < 0 or x > 1e12 for x in v):
            raise ValueError("Enter export values between 0 and 1 trillion.")
        return v

    def model_post_init(self, _context) -> None:
        if not (len(self.years) == len(self.values) == len(self.russia)):
            raise ValueError("Enter both export values for every year.")


async def _assess(req: AssessRequest) -> dict:
    classification = hs_codes.classify(req.hs)
    entity, series, monthly = await asyncio.gather(
        sanctions.screen(req.company, req.jurisdiction, req.ubos, req.live),
        trade.get_series(req.exporter, req.intermediary, req.hs, req.live),
        trade.get_monthly(req.exporter, req.intermediary, req.hs, req.live),
    )
    entity = sanctions.apply_reviews(entity, [r.model_dump() for r in req.reviews])
    route = anomaly.analyse(series, classification, req.intermediary, req.weights)
    query = {
        **req.model_dump(),
        "exporter_name": config.EXPORTERS[req.exporter]["name"],
        "intermediary_name": config.INTERMEDIARIES[req.intermediary]["name"],
        "jurisdiction_name": config.JURISDICTIONS.get(req.jurisdiction or "", req.jurisdiction or "country not given"),
    }
    return {
        "query": query,
        "classification": classification,
        "entity": entity,
        "series": series,
        "route": route,
        "monthly": anomaly.monthly_stats(monthly) if monthly else None,
        "unit_values": anomaly.unit_values(series),
        "mirror": mirror.get(req.exporter, req.intermediary, req.hs),
        "flows": trade.flows(req.exporter, req.hs),
        "sankey": mirror.sankey(req.exporter, req.hs),
        "verdict": memo.decide(entity, route, classification),
        "generated_at": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"),
    }


@lru_cache(maxsize=1)
def _robustness() -> dict:
    """Share of bundled corridors whose band is unchanged when all components are weighted equally."""
    data = trade.bundled()
    exporter = config.DEFAULT_EXPORTER
    same = total = 0
    for partner in config.INTERMEDIARIES:
        for hs in data["data"][exporter][partner]:
            series = trade._from_bundle(exporter, partner, hs)
            route = anomaly.analyse(series, hs_codes.classify(hs), partner)
            same += route["band"] == route["sensitivity"]["equal"]["band"]
            total += 1
    return {"exporter": config.EXPORTERS[exporter]["name"], "corridors": total, "band_unchanged": same}


@app.get("/api/health")
def health() -> dict:
    return {
        "status": "ok",
        "trade_cache": trade.bundled()["meta"]["retrieved"],
        "sanctions_snapshot": sanctions.snapshot_meta()["retrieved"],
        "live": {
            "comtrade_key": bool(config.COMTRADE_API_KEY),
            "opensanctions_key": bool(config.OPENSANCTIONS_API_KEY),
            "redis": bool(config.UPSTASH_URL and config.UPSTASH_TOKEN),
            "llm": bool(config.LLM_API_KEY and config.LLM_BASE_URL and config.LLM_MODEL),
        },
    }


@app.get("/api/reference")
def reference() -> dict:
    meta = trade.bundled()["meta"]
    snap = sanctions.snapshot_meta()
    months = (trade.bundled_monthly() or {}).get("meta", {}).get("months", [])
    return {
        "exporters": [{"code": k, "name": v["name"], "bundled": k in config.BUNDLED_EXPORTERS}
                      for k, v in config.EXPORTERS.items()],
        "intermediaries": [{"code": k, "name": v["name"], "exposure": jurisdiction.profile(k)["exposure"]}
                           for k, v in config.INTERMEDIARIES.items()],
        "jurisdictions": [{"iso2": k, "name": v} for k, v in config.JURISDICTIONS.items()],
        "hs_codes": hs_codes.catalogue(),
        "tiers": hs_codes.chpl()["tiers"],
        "chpl_version": hs_codes.chpl()["meta"]["version"],
        "trade": {"years": meta["years"], "retrieved": meta["retrieved"], "source": meta["source"],
                  "unit": meta["unit"]},
        "sanctions": {"retrieved": snap["retrieved"], "entities": snap["entities"]},
        "monthly": {"months": [months[0], months[-1]] if months else None},
        "mirror": mirror.meta(),
        "baseline_years": list(config.BASELINE_YEARS),
        "z_threshold": config.Z_THRESHOLD,
        "weights": anomaly.WEIGHTS,
        "robustness": _robustness(),
    }


@app.get("/api/hs/{code}")
def hs_lookup(code: str) -> dict:
    hs = hs_codes.clean_hs(code)
    if not hs_codes.HS_PATTERN.match(hs):
        raise HTTPException(422, "Enter a six-digit HS code.")
    return hs_codes.classify(hs)


# shortcut: per instance, so a memo that lands on another instance just recomputes
_recent: dict[str, dict] = {}


@app.post("/api/assess")
async def assess(req: AssessRequest) -> dict:
    out = _recent[req.model_dump_json()] = await _assess(req)
    if len(_recent) > 32:
        _recent.pop(next(iter(_recent)))
    return out


@app.post("/api/memo")
async def briefing(req: AssessRequest) -> dict:
    """Builds on the assessment /api/assess just returned for the same request, when this instance has it."""
    return await memo.build(_recent.get(req.model_dump_json()) or await _assess(req))


@app.get("/api/radar")
def radar_view(exporter: str = Query(default=config.DEFAULT_EXPORTER)) -> dict:
    data = radar.matrix(exporter)
    if data is None:
        raise HTTPException(404, "Radar covers Germany and EU-27 only.")
    return data


@app.get("/api/company")
async def company(name: str = Query(min_length=2, max_length=200),
                  country_code: str | None = Query(default=None, alias="country")) -> dict:
    cc = country_code.strip().upper()[:2] if country_code and country_code.strip() else None
    return await registry.lookup(name.strip(), cc)


class BatchRow(BaseModel):
    # Not checked with _screenable here: one unscreenable name must not reject the whole list
    company: str = Field(max_length=200)
    country: str | None = None
    hs: str | None = None
    intermediary: str | None = None


class BatchRequest(BaseModel):
    rows: list[BatchRow] = Field(min_length=1, max_length=50)
    exporter: str = config.DEFAULT_EXPORTER


@app.post("/api/calculate")
def calculate(req: CalculateRequest) -> dict:
    """Route risk and action for user-entered yearly exports (same formulas as /api/assess)."""
    classification = hs_codes.classify(req.hs)
    series = {"years": req.years, "values": req.values, "russia": req.russia, "unit": "EUR"}
    route = anomaly.analyse(series, classification, req.intermediary, req.weights)
    verdict = memo.decide({"status": req.screening}, route, classification)
    return {"classification": classification, "route": route, "verdict": verdict}


@app.post("/api/batch")
async def batch(req: BatchRequest) -> dict:
    """Screen up to 50 buyers against the snapshot lists; add item and route checks when given."""
    exporter = req.exporter if req.exporter in config.EXPORTERS else config.DEFAULT_EXPORTER
    out = []
    for n, row in enumerate(req.rows, 1):
        issues: list[str] = []
        raw_cc = (row.country or "").strip().upper()
        cc = raw_cc if raw_cc in config.ISO2 else None
        try:
            name = _screenable(row.company)
        except ValueError as e:
            # The item and route are still checked, but the row blocks shipping: an unscreened name is never a clean one
            name, entity = row.company.strip(), None
            issues.append(f"Not screened: {e}")
        else:
            entity = await sanctions.screen(name, cc, [], live=False)
        if raw_cc and not cc:
            issues.append(f"Unknown country code '{row.country.strip()[:12]}'; "
                          + ("name screened without a country." if entity else "country not used."))
        top = entity["subjects"][0]["matches"][:1] if entity else []
        result = {
            "row": n, "company": name, "country": cc,
            "entity_status": entity and entity["status"], "entity_score": entity and entity["score"],
            "best_match": top[0]["name"] if top else None,
            "best_lists": top[0]["lists"] if top else [],
            "best_similarity": top[0]["score"] if top else None,
            "hs": None, "chpl_tier": None, "intermediary": None, "route_score": None, "route_band": None,
            "route_no_baseline": None,
            "verdict": None if entity else "HOLD", "issues": issues,
        }
        raw_hs = (row.hs or "").strip()
        hs = hs_codes.clean_hs(raw_hs)
        raw_inter = (row.intermediary or "").strip().upper()
        if raw_hs and not hs_codes.HS_PATTERN.match(hs):
            issues.append(f"HS code '{raw_hs[:12]}' is not six digits; item and route not checked.")
        elif raw_hs and not hs_codes.real_chapter(hs):
            issues.append(f"HS code '{raw_hs}' is outside HS chapters 01–97 (77 unused); item and route not checked.")
        elif hs:
            c = hs_codes.classify(hs)
            result.update(hs=hs, chpl_tier=c["tier"])
            inter = raw_inter or cc or ""
            series = trade._from_bundle(exporter, inter, hs) if inter in config.INTERMEDIARIES else None
            if series:
                route = anomaly.analyse(series, c, inter)
                result.update(intermediary=inter, route_score=route["score"], route_band=route["band"],
                              route_no_baseline=route["no_baseline"])
                if entity:
                    result["verdict"] = memo.decide(entity, route, c)["code"]
            elif not inter:
                issues.append("No transit country; route not checked.")
            elif inter not in config.INTERMEDIARIES:
                name = config.JURISDICTIONS.get(inter, inter[:12])
                issues.append(f"{name} is not a covered transit country. Add one in the intermediary column "
                              f"({', '.join(config.INTERMEDIARIES)}); route not checked.")
            else:
                issues.append(f"No trade data for this item to {inter}; route not checked.")
        else:
            issues.append("No HS code; item and route not checked.")
        if result["verdict"] is None:
            # Without the route check only the name was screened: a clean name is not a clean shipment
            result["verdict"] = {"MATCH": "STOP", "PARTIAL": "HOLD"}.get(entity["status"], "NAME ONLY")
        out.append(result)
    order = {"STOP": 0, "HOLD": 1, "RED FLAG": 2, "ELEVATED": 3, "NAME ONLY": 4, "STANDARD": 5}
    out.sort(key=lambda r: (order[r["verdict"]], -(r["route_score"] or 0), -(r["best_similarity"] or 0)))
    summary = {code: sum(r["verdict"] == code for r in out) for code in order}
    return {"rows": out, "summary": summary, "exporter": exporter, "count": len(out)}
