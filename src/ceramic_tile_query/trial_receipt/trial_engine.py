"""Pure rule-trial engine: understanding, isolated arm evaluation, comparison, reuse verdict.

Isolation invariant
-------------------
Every arm compiles its own ephemeral lattice/policy index from the exact rule lists passed
in and calls the pure beam / compliance functions directly.  This module never imports or
mutates the shared ``TileAliasLatticeService`` / ``WetZoneBanGuardService`` caches and never
writes temporary rules into ``lexicon_editions``.  Consequently a trial running concurrently
with a formal ``pipeline.resolve_query`` cannot influence the formal adjudication.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any, Sequence

from ceramic_tile_query.glaze_dialect_parser import GlazeDialectParserService
from ceramic_tile_query.slip_rating_norm import SlipNormalizationInput, SlipRatingNormService
from ceramic_tile_query.tile_alias_lattice import AliasRule
from ceramic_tile_query.tile_alias_lattice.rewrite_lattice import (
    compile_acyclic_lattice,
    decode_rewrite_beam,
)
from ceramic_tile_query.trial_receipt.contracts import (
    ARM_OFFICIAL,
    ARM_TEMPORARY,
    COMPOSITION_OVERLAY,
)
from ceramic_tile_query.wetzone_ban_guard import WetZoneCandidateSpec, WetZonePolicy
from ceramic_tile_query.wetzone_ban_guard.wet_compliance import (
    compile_policy_index,
    evaluate_wet_compliance,
)


def canonical_json(obj: Any) -> str:
    """Deterministic JSON encoding for fingerprints and idempotency keys."""
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def fingerprint(obj: Any) -> str:
    """SHA-256 fingerprint of a canonical JSON document."""
    return hashlib.sha256(canonical_json(obj).encode("utf-8")).hexdigest()


def normalize_alias_rules(raw: Sequence[Any] | None) -> list[dict[str, Any]]:
    """Validate and normalize alias rule dicts into plain JSON-safe records."""
    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw or ()):
        if isinstance(item, AliasRule):
            result.append(item.to_dict())
            continue
        if not isinstance(item, dict):
            raise ValueError(f"alias_rules[{index}] must be an object, got {type(item).__name__}")
        try:
            src = str(item["src"])
            dst = str(item["dst"])
        except KeyError as exc:
            raise ValueError(f"alias_rules[{index}] missing required field {exc}") from exc
        slot = str(item.get("slot", "FINISH")).upper()
        weight = float(item.get("weight", 0.9))
        if not (0.0 < weight <= 1.0):
            raise ValueError(f"alias_rules[{index}] weight must be within (0, 1], got {weight}")
        result.append({"src": src, "dst": dst, "weight": weight, "slot": slot})
    return result


def normalize_wetzone_policies(raw: Sequence[Any] | None) -> list[dict[str, Any]]:
    """Validate and normalize wet-zone policy dicts (constructor performs date checks)."""
    result: list[dict[str, Any]] = []
    for index, item in enumerate(raw or ()):
        if isinstance(item, WetZonePolicy):
            result.append(item.to_dict())
            continue
        if not isinstance(item, dict):
            raise ValueError(
                f"wetzone_policies[{index}] must be an object, got {type(item).__name__}"
            )
        try:
            policy = WetZonePolicy(
                policy_id=str(item["policy_id"]),
                zone=str(item["zone"]),
                min_din_grade=str(item["min_din_grade"]),
                min_barefoot=str(item.get("min_barefoot", "NONE")),
                max_absorption_pct=float(item["max_absorption_pct"]),
                effective_from=str(item["effective_from"]),
                effective_to=str(item["effective_to"]),
                priority=int(item.get("priority", 100)),
            )
        except KeyError as exc:
            raise ValueError(f"wetzone_policies[{index}] missing required field {exc}") from exc
        except (TypeError, ValueError) as exc:
            raise ValueError(f"wetzone_policies[{index}] invalid: {exc}") from exc
        result.append(policy.to_dict())
    return result


def assemble_lattice_terms(parsed: Any, profile: Any) -> list[tuple[str, str, str]]:
    """Assemble lattice query terms from dialect, absorption, slip, and zone cues.

    Mirrors ``CeramicQueryPipeline._build_lattice_terms`` so trial and formal rewrites use
    exactly the same term assembly for a shared understanding.
    """
    terms: list[tuple[str, str, str]] = []
    for tok in parsed.tokens:
        if tok.category == "DIALECT_TERM":
            slot = "BODY" if tok.canonical_hint.endswith(("BIa", "BIb", "BIII")) else "FINISH"
            if tok.canonical_hint.startswith("SLIP_GUARD"):
                slot = "SLIP"
            terms.append((tok.normalized_text, slot, tok.canonical_hint))
    if profile.iso_absorption_band != "UNKNOWN":
        terms.append(
            (profile.iso_absorption_band, "ABSORPTION", f"{profile.iso_absorption_band}({profile.absorption_bound_expr})")
        )
    if profile.din_grade != "UNRATED_SLIP":
        terms.append((profile.din_grade, "SLIP", f"{profile.din_grade}(BAREFOOT_{profile.barefoot_grade})"))
    if parsed.inferred_zone != "UNKNOWN":
        terms.append((parsed.inferred_zone, "ZONE", parsed.inferred_zone))
    return terms


def build_understanding(
    parser_service: GlazeDialectParserService,
    slip_service: SlipRatingNormService,
    *,
    raw_query: str,
    query_id: str,
    zone_hint: str | None,
) -> dict[str, Any]:
    """Run the stateless parser + slip normalizer once; both arms share this understanding."""
    parsed = parser_service.parse_query(raw_query=raw_query, query_id=query_id, zone_hint=zone_hint)
    dialect_hints = tuple(tok.canonical_hint for tok in parsed.tokens if tok.category == "DIALECT_TERM")
    profile = slip_service.normalize(
        SlipNormalizationInput(
            din_grade=parsed.extracted_din_grade,
            barefoot_grade=parsed.extracted_barefoot_grade,
            ptv=parsed.extracted_ptv,
            ramp_angle=parsed.extracted_ramp_angle,
            absorption_pct=parsed.extracted_absorption_pct,
            absorption_band=parsed.extracted_absorption_band,
            dialect_hints=dialect_hints,
        )
    )
    terms = assemble_lattice_terms(parsed, profile)
    dialect_surfaces: list[str] = []
    for tok in parsed.tokens:
        if tok.category == "DIALECT_TERM" and tok.normalized_text not in dialect_surfaces:
            dialect_surfaces.append(tok.normalized_text)
    return {
        "query_id": query_id,
        "parsed": parsed.to_dict(),
        "slip_absorption_profile": profile.to_dict(),
        "lattice_terms": [list(term) for term in terms],
        "dialect_surfaces": dialect_surfaces,
        "inferred_zone": parsed.inferred_zone,
        "raw_query": raw_query,
    }


def merge_temporary_rule_sets(
    official_alias_rules: Sequence[dict[str, Any]],
    official_policies: Sequence[dict[str, Any]],
    temp_alias_rules: Sequence[dict[str, Any]],
    temp_policies: Sequence[dict[str, Any]],
    composition: str,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], dict[str, Any]]:
    """Compose the effective rule set for the temporary arm.

    * ``STANDALONE`` — only the supplied temporary rules.
    * ``OVERLAY`` — temporary alias rules override official rules sharing the same surface
      ``src`` (new surfaces are appended); temporary policies replace every official policy of
      the same ``zone`` (candidate zone policy sets are whole-zone replacements, which avoids
      overlapping half-open windows between two versions of one zone).
    """
    temp_alias = normalize_alias_rules(temp_alias_rules)
    temp_policies = normalize_wetzone_policies(temp_policies)

    if composition != COMPOSITION_OVERLAY:
        return temp_alias, temp_policies, {
            "composition": composition,
            "alias_sources": [r["src"] for r in temp_alias],
            "policy_ids": [p["policy_id"] for p in temp_policies],
        }

    temp_srcs = [r["src"] for r in temp_alias]
    replaced_srcs = sorted({r["src"] for r in official_alias_rules if r["src"] in set(temp_srcs)})
    added_srcs = sorted({r["src"] for r in temp_alias if r["src"] not in {o["src"] for o in official_alias_rules}})
    merged_alias = [dict(r) for r in official_alias_rules if r["src"] not in set(temp_srcs)]
    merged_alias.extend(dict(r) for r in temp_alias)

    temp_zones = {p["zone"] for p in temp_policies}
    replaced_zones = sorted(z for z in temp_zones if any(p["zone"] == z for p in official_policies))
    merged_policies = [dict(p) for p in official_policies if p["zone"] not in temp_zones]
    merged_policies.extend(dict(p) for p in temp_policies)

    return merged_alias, merged_policies, {
        "composition": COMPOSITION_OVERLAY,
        "alias_overridden_sources": replaced_srcs,
        "alias_added_sources": added_srcs,
        "policy_replaced_zones": replaced_zones,
        "temporary_policy_zones": sorted(temp_zones),
    }


def _colloquial_mappings(
    dialect_surfaces: Sequence[str],
    compiled: dict[str, list[AliasRule]],
) -> list[dict[str, Any]]:
    """Record the top rewrite edge for every foreman dialect surface under one arm."""
    mappings: list[dict[str, Any]] = []
    for surface in dialect_surfaces:
        group = compiled.get(surface, [])
        top = group[0].to_dict() if group else None
        mappings.append(
            {
                "surface": surface,
                "matched_in_dictionary": bool(group),
                "candidate_rule_count": len(group),
                "top_rule": top,
                "top_canonical": top["dst"] if top else None,
            }
        )
    return mappings


def run_rule_arm(
    *,
    arm: str,
    basis_edition_id: str,
    basis_version: int | None,
    basis_config_hash: str,
    alias_rules: Sequence[dict[str, Any]],
    wetzone_policies: Sequence[dict[str, Any]],
    understanding: dict[str, Any],
    eval_date: str,
    receipt_query_id: str,
    beam_width: int = 5,
    length_alpha: float = 0.65,
    max_ngram_repeat: int = 1,
) -> dict[str, Any]:
    """Evaluate one arm end-to-end with fully isolated compiled indexes."""
    alias_records = [
        r if isinstance(r, AliasRule) else AliasRule(r["src"], r["dst"], float(r["weight"]), r.get("slot", "FINISH"))
        for r in normalize_alias_rules(alias_rules)
    ]
    # Compilation performs Tarjan SCC cycle detection and raises AliasCycleError on cycles.
    compiled = compile_acyclic_lattice(alias_records)
    terms = [tuple(term) for term in understanding.get("lattice_terms", [])]
    hypotheses = decode_rewrite_beam(
        query_terms=terms,
        compiled_lattice=compiled,
        beam_width=beam_width,
        length_alpha=length_alpha,
        max_ngram_repeat=max_ngram_repeat,
    )
    best = hypotheses[0]
    profile = understanding.get("slip_absorption_profile", {})
    parsed_dict = understanding.get("parsed", {})

    policy_records = [
        p if isinstance(p, WetZonePolicy) else WetZonePolicy(
            policy_id=str(p["policy_id"]),
            zone=str(p["zone"]),
            min_din_grade=str(p["min_din_grade"]),
            min_barefoot=str(p.get("min_barefoot", "NONE")),
            max_absorption_pct=float(p["max_absorption_pct"]),
            effective_from=str(p["effective_from"]),
            effective_to=str(p["effective_to"]),
            priority=int(p.get("priority", 100)),
        )
        for p in normalize_wetzone_policies(wetzone_policies)
    ]
    # Strict half-open window validation; raises PolicyWindowOverlapError on conflicts.
    policy_index, warnings = compile_policy_index(policy_records, strict_windows=True)
    spec = WetZoneCandidateSpec(
        query_id=receipt_query_id,
        zone=str(understanding.get("inferred_zone") or parsed_dict.get("inferred_zone") or "UNKNOWN"),
        din_grade=str(profile.get("din_grade", "UNRATED_SLIP")),
        barefoot_grade=str(profile.get("barefoot_grade", "NONE")),
        absorption_pct=profile.get("absorption_pct"),
        iso_absorption_band=str(profile.get("iso_absorption_band", "UNKNOWN")),
        eval_date=eval_date,
    )
    ban_order = evaluate_wet_compliance(
        spec, policy_index, warnings, basis_edition_id, basis_config_hash
    )

    rule_fingerprint = fingerprint(
        {"alias_rules": [r.to_dict() if isinstance(r, AliasRule) else r for r in alias_records],
         "wetzone_policies": [p.to_dict() if isinstance(p, WetZonePolicy) else p for p in policy_records]}
    )
    mappings = _colloquial_mappings(understanding.get("dialect_surfaces", []), compiled)

    rewrite = {
        "equivalence_expression": best.equivalence_expression,
        "canonical_tokens": list(best.canonical_tokens),
        "bio_tags": list(best.bio_tags),
        "slot_assignments": dict(best.slot_assignments),
        "length_normalized_score": round(best.length_normalized_score, 6),
        "valid_transitions": best.valid_transitions,
        "standard_equivalence_rewrite": (
            f"{best.equivalence_expression} || {profile.get('equivalence_formula', '')}"
        ),
        "colloquial_mappings": mappings,
        "beam_candidates": [h.to_dict() for h in hypotheses[:beam_width]],
        "matched_dialect_surface_count": sum(1 for m in mappings if m["matched_in_dictionary"]),
    }
    wetzone = ban_order.to_dict()
    verdict = "WETZONE_BANNED" if not ban_order.allowed else "ALLOWED"
    return {
        "arm": arm,
        "basis": {
            "edition_id": basis_edition_id,
            "version": basis_version,
            "config_hash": basis_config_hash,
            "rule_fingerprint": rule_fingerprint,
            "alias_rule_count": len(alias_records),
            "wetzone_policy_count": len(policy_records),
        },
        "rewrite": rewrite,
        "wetzone": wetzone,
        "verdict": verdict,
    }


def arm_decision_signature(arm: dict[str, Any]) -> dict[str, Any]:
    """Semantic decision signature used to judge whether a 换版 touched this receipt."""
    rewrite = arm.get("rewrite", {})
    wetzone = arm.get("wetzone", {})
    return {
        "rewrite_expression": rewrite.get("equivalence_expression"),
        "canonical_tokens": list(rewrite.get("canonical_tokens", [])),
        "wet_allowed": bool(wetzone.get("allowed")),
        "wet_ban_title": wetzone.get("ban_title"),
        "applied_policy_id": wetzone.get("applied_policy_id"),
        "violated_clauses": list(wetzone.get("violated_clauses", [])),
        "verdict": arm.get("verdict"),
    }


def build_comparison(official_arm: dict[str, Any], temporary_arm: dict[str, Any]) -> dict[str, Any]:
    """Build the side-by-side difference report for the foreman."""
    off_sig = arm_decision_signature(official_arm)
    tmp_sig = arm_decision_signature(temporary_arm)

    rewrite_changed = off_sig["rewrite_expression"] != tmp_sig["rewrite_expression"] or (
        off_sig["canonical_tokens"] != tmp_sig["canonical_tokens"]
    )
    wet_changed = (
        off_sig["wet_allowed"] != tmp_sig["wet_allowed"]
        or off_sig["applied_policy_id"] != tmp_sig["applied_policy_id"]
        or off_sig["violated_clauses"] != tmp_sig["violated_clauses"]
    )
    verdict_changed = off_sig["verdict"] != tmp_sig["verdict"]

    differences: list[dict[str, Any]] = []
    if rewrite_changed:
        differences.append(
            {
                "axis": "COLLOQUIAL_REWRITE",
                "field": "equivalence_expression",
                "official": off_sig["rewrite_expression"],
                "temporary": tmp_sig["rewrite_expression"],
            }
        )
    if wet_changed:
        differences.append(
            {
                "axis": "WET_ZONE_VERDICT",
                "field": "allowed",
                "official": off_sig["wet_allowed"],
                "temporary": tmp_sig["wet_allowed"],
            }
        )
        differences.append(
            {
                "axis": "WET_ZONE_POLICY",
                "field": "applied_policy_id",
                "official": off_sig["applied_policy_id"],
                "temporary": tmp_sig["applied_policy_id"],
            }
        )
        if off_sig["violated_clauses"] != tmp_sig["violated_clauses"]:
            differences.append(
                {
                    "axis": "WET_ZONE_CLAUSES",
                    "field": "violated_clauses",
                    "official": off_sig["violated_clauses"],
                    "temporary": tmp_sig["violated_clauses"],
                }
            )

    off_rewrite = official_arm["rewrite"]["equivalence_expression"]
    tmp_rewrite = temporary_arm["rewrite"]["equivalence_expression"]
    off_wet = "禁代" if not off_sig["wet_allowed"] else "放行"
    tmp_wet = "禁代" if not tmp_sig["wet_allowed"] else "放行"

    if not rewrite_changed and not wet_changed:
        summary = (
            f"临时规则与正式词典试算结果一致：俗称改写均为「{off_rewrite}」；"
            f"湿区裁决均为「{off_wet}」（政策 {off_sig['applied_policy_id']}）。"
        )
    else:
        parts: list[str] = []
        if rewrite_changed:
            parts.append(f"俗称改写由正式词典的「{off_rewrite}」变为临时规则的「{tmp_rewrite}」")
        if wet_changed:
            parts.append(
                f"湿区裁决由正式词典的「{off_wet}（{off_sig['applied_policy_id']}）」"
                f"变为临时规则的「{tmp_wet}（{tmp_sig['applied_policy_id']}）」"
            )
        summary = "；".join(parts) + "。"

    return {
        "rewrite_changed": rewrite_changed,
        "wet_verdict_changed": wet_changed,
        "verdict_changed": verdict_changed,
        "difference_count": len(differences),
        "differences": differences,
        "official_signature": off_sig,
        "temporary_signature": tmp_sig,
        "summary": summary,
    }


def diff_lexicon_basis(old_basis: dict[str, Any], new_payload: dict[str, Any]) -> dict[str, Any]:
    """Structured rule-level diff between a frozen basis and a current edition payload."""
    old_alias = normalize_alias_rules(old_basis.get("alias_rules"))
    new_alias = normalize_alias_rules(new_payload.get("alias_rules"))
    old_policies = normalize_wetzone_policies(old_basis.get("wetzone_policies"))
    new_policies = normalize_wetzone_policies(new_payload.get("wetzone_policies"))

    old_alias_map: dict[tuple[str, str], dict[str, Any]] = {
        (r["slot"], r["src"]): r for r in old_alias
    }
    new_alias_map: dict[tuple[str, str], dict[str, Any]] = {
        (r["slot"], r["src"]): r for r in new_alias
    }
    alias_added: list[dict[str, Any]] = []
    alias_removed: list[dict[str, Any]] = []
    alias_changed: list[dict[str, Any]] = []
    for key, new_r in new_alias_map.items():
        old_r = old_alias_map.get(key)
        if old_r is None:
            alias_added.append(new_r)
        elif old_r["dst"] != new_r["dst"] or round(float(old_r["weight"]), 6) != round(
            float(new_r["weight"]), 6
        ):
            alias_changed.append({"key": list(key), "old": old_r, "new": new_r})
    for key, old_r in old_alias_map.items():
        if key not in new_alias_map:
            alias_removed.append(old_r)

    old_policy_map = {p["policy_id"]: p for p in old_policies}
    new_policy_map = {p["policy_id"]: p for p in new_policies}
    policy_added = [p for pid, p in new_policy_map.items() if pid not in old_policy_map]
    policy_removed = [p for pid, p in old_policy_map.items() if pid not in new_policy_map]
    policy_changed: list[dict[str, Any]] = []
    for pid, new_p in new_policy_map.items():
        old_p = old_policy_map.get(pid)
        if old_p is None:
            continue
        fields = ("zone", "min_din_grade", "min_barefoot", "max_absorption_pct",
                  "effective_from", "effective_to", "priority")
        changed_fields = {
            f: {"old": old_p.get(f), "new": new_p.get(f)}
            for f in fields
            if old_p.get(f) != new_p.get(f)
        }
        if changed_fields:
            policy_changed.append({"policy_id": pid, "changed_fields": changed_fields})

    return {
        "alias": {
            "added": alias_added[:50],
            "removed": alias_removed[:50],
            "changed": alias_changed[:50],
            "added_count": len(alias_added),
            "removed_count": len(alias_removed),
            "changed_count": len(alias_changed),
        },
        "wetzone_policies": {
            "added": policy_added[:50],
            "removed": policy_removed[:50],
            "changed": policy_changed[:50],
            "added_count": len(policy_added),
            "removed_count": len(policy_removed),
            "changed_count": len(policy_changed),
        },
        "has_any_change": bool(
            alias_added or alias_removed or alias_changed
            or policy_added or policy_removed or policy_changed
        ),
    }


def mark_query_relevant(
    diff: dict[str, Any],
    understanding: dict[str, Any],
    canonical_tokens: Sequence[str] | None = None,
) -> dict[str, Any]:
    """Flag rule changes that touch surfaces/canonicals/zone exercised by this receipt."""
    surfaces = set(understanding.get("dialect_surfaces", []))
    terms = understanding.get("lattice_terms", [])
    for term in terms:
        if len(term) >= 2:
            surfaces.add(str(term[0]))
    canonicals = {str(tok) for tok in (canonical_tokens or ())}
    zone = str(understanding.get("inferred_zone") or "UNKNOWN")

    relevant_alias_changes: list[dict[str, Any]] = []
    for change in diff["alias"]["changed"]:
        key = change.get("key") or []
        src = key[1] if len(key) > 1 else None
        if src in surfaces or change["new"].get("dst") in canonicals or change["old"].get("dst") in canonicals:
            relevant_alias_changes.append(change)
    for rule in diff["alias"]["added"] + diff["alias"]["removed"]:
        if rule.get("src") in surfaces or rule.get("dst") in canonicals:
            relevant_alias_changes.append({"rule": rule})

    relevant_policy_changes: list[dict[str, Any]] = []
    for change in diff["wetzone_policies"]["changed"]:
        fields = change.get("changed_fields", {})
        zone_field = fields.get("zone")
        zones_touched = {zone}
        if zone_field:
            zones_touched.add(str(zone_field.get("old")))
            zones_touched.add(str(zone_field.get("new")))
        if zone in zones_touched:
            relevant_policy_changes.append(change)
    for policy in diff["wetzone_policies"]["added"] + diff["wetzone_policies"]["removed"]:
        if policy.get("zone") == zone:
            relevant_policy_changes.append({"policy": policy})

    diff["query_relevant"] = {
        "zone": zone,
        "surfaces": sorted(surfaces),
        "alias_changes_touching_query": relevant_alias_changes,
        "policy_changes_touching_zone": relevant_policy_changes,
        "has_relevant_change": bool(relevant_alias_changes or relevant_policy_changes),
    }
    return diff


__all__ = [
    "canonical_json",
    "fingerprint",
    "normalize_alias_rules",
    "normalize_wetzone_policies",
    "assemble_lattice_terms",
    "build_understanding",
    "merge_temporary_rule_sets",
    "run_rule_arm",
    "arm_decision_signature",
    "build_comparison",
    "diff_lexicon_basis",
    "mark_query_relevant",
]
