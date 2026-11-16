"""The platform's v2 scorer, copied VERBATIM from upstream so it cannot drift.

WHY THIS FILE EXISTS. On 2026-08-31 the platform shipped difficulty-weighted
scoring (upstream 9b8fe05, tag v0.2.0) and /scoring/network-config now advertises
scoring_version "v2". Our solvers kept optimising the v1 AdvancedScorer in
utils/scoring.py, so every local score, every acceptance decision and every
repair trade-off has been computed against an objective the platform retired --
and our published median rank fell from ~24 to ~66 while local scores stayed
flat at 67-69. A local scorer that disagrees with the validator does not merely
mis-rank: it teaches the search the wrong thing, every round.

So the v2 arithmetic is NOT reimplemented here. The blocks below are extracted
byte-for-byte from upstream utils/scoring.py at the commit named in UPSTREAM_REF,
because the one property this module must have is that it agrees with the
validator exactly. Re-deriving it "cleanly" is how a 0.001 divergence gets
introduced and then optimised against for a week.

WHAT CHANGED, in one paragraph, because it inverts what the search should chase:
core is a difficulty-weighted F1 over six intrinsic classes (indels carry 0.80 of
the weight, 1bp indels alone 0.40; SNPs carry 0.20) at 0.70, plus a germline
precision term exp(-fp_per_target/8) at 0.30 which is strictly monotone -- every
region false positive now costs, where v1's fp_pen saturated at zero for ~72% of
the field. v1's completeness, fp_rate and quality components are gone; Ti/Tv and
het:hom survive only as a loose pass/fail plausibility gate.

compute_score_v2 returns None when it cannot be computed. That is deliberate
upstream behaviour and must be preserved: v1 and v2 are different scales, so a
caller must NOT fall back to v1 -- it skips the round instead of mixing scales.
"""
from __future__ import annotations

import logging
import math
from typing import Any, Dict, List, Optional

import pysam

logger = logging.getLogger(__name__)

#: The upstream commit these blocks were copied from -- a PINNED SHA, never a branch.
#: t_v2_scoring_parity.py re-extracts from this ref and fails if a single byte differs.
#:
#: It was 'upstream/main' for about an hour and that was a bug: the watcher fetched
#: PR #39 mid-merge, upstream/main moved 67651d0 -> 289e54a, the extraction line numbers
#: shifted and the parity test went red on a copy that had not changed. A parity test
#: pinned to a moving ref does not test parity, it tests whether upstream stood still.
#: Upstream MOVING is a separate signal and minos-upstream already watches for it.
UPSTREAM_REF = '67651d03205d6a31359e5aae5fc1e88203bddcdd'

# ---------------------------------------------------------------- upstream 1093-1257
# Difficulty-weighted scoring (v2)
#
# v1 weights core F1 by truth counts, so the most numerous class dominates; v2
# weights by intrinsic difficulty instead.
#
# The weights are fixed constants and must not be derived from observed results:
# a validator scores only its assigned subset, so field-derived weights would
# make two honest validators disagree about the same submission. Classes are
# defined by intrinsic properties of the truth variant only — type, indel
# length, zygosity.
DIFFICULTY_WEIGHTS = {
    "snp_hom":     0.02,
    "snp_het":     0.18,
    "indel_1bp":   0.40,
    "indel_2_3bp": 0.16,
    "indel_4_7bp": 0.10,
    "indel_8bp":   0.14,
}

# Plausibility is a gate, not points: a callset can fail it but cannot earn by
# it. The bounds are deliberately loose — they reject malformed output and are
# not a tuning target.
GATE_TITV_MAX_DELTA = 0.6
GATE_HETHOM_MAX_DELTA = 1.5

# Germline precision decay: exp(-fp_per_target / GERMLINE_FP_SCALE). Must stay
# strictly monotone in fp_per_target — every false positive costs something, at
# every rate.
GERMLINE_FP_SCALE = 8.0

V2_CORE_WEIGHT = 0.70
V2_GERMLINE_WEIGHT = 0.30


def _is_hom_alt(gt: str) -> bool:
    """True for any homozygous-ALT genotype, including multi-allelic 2/2, 3/3."""
    parts = [p for p in str(gt or "").replace("|", "/").split("/") if p != ""]
    if len(parts) < 2 or not all(p.isdigit() for p in parts):
        return False
    return len(set(parts)) == 1 and parts[0] != "0"


def classify_variant_difficulty(record: Dict[str, Any]) -> str:
    """Bucket one truth variant by intrinsic difficulty.

    Uses only properties of the variant itself, never of the callset or the
    field, so every validator classifies identically.

    Zygosity must come from ``truth_genotype``: an FN has no ALT call to be
    zygous about, so reading the call would file every missed hom variant as
    het. The call is a fallback only for records with no truth genotype (FPs).
    """
    ref = str(record.get("ref") or "")
    alt = str(record.get("alt") or "")
    indel_len = abs(len(ref) - len(alt))
    # Equal-length alleles are a substitution (MNP) whatever the record is typed
    # as, so they fall through to the zygosity branch rather than the length
    # ladder below.
    if indel_len > 0:
        if indel_len >= 8:
            return "indel_8bp"
        if indel_len >= 4:
            return "indel_4_7bp"
        if indel_len >= 2:
            return "indel_2_3bp"
        return "indel_1bp"
    gt = str(record.get("truth_genotype") or record.get("called_genotype") or "")
    return "snp_hom" if _is_hom_alt(gt) else "snp_het"


def difficulty_class_counts(variant_records) -> Dict[str, Dict[str, int]]:
    """Per-class TP/FN/FP counts from hap.py per-variant records."""
    counts = {k: {"tp": 0, "fn": 0, "fp": 0} for k in DIFFICULTY_WEIGHTS}
    for rec in variant_records or []:
        cls = rec.get("classification")
        if cls not in ("TP", "FN", "FP"):
            continue
        key = classify_variant_difficulty(rec)
        if key in counts:
            counts[key][cls.lower()] += 1
    return counts


def difficulty_weighted_f1(class_counts: Dict[str, Dict[str, int]]) -> Optional[float]:
    """F1 per class, combined by fixed difficulty weight.

    A class with no truth variants in this round is dropped and the remaining
    weights renormalised, so a region containing no long indels is not scored as
    if the miner had failed them.
    """
    if not class_counts:
        return None
    total_w = 0.0
    acc = 0.0
    for key, w in DIFFICULTY_WEIGHTS.items():
        c = class_counts.get(key)
        if not c:
            continue
        tp, fn, fp = c.get("tp", 0), c.get("fn", 0), c.get("fp", 0)
        if tp + fn <= 0:
            # Absent truth drops the class only when nothing was called in it;
            # otherwise it stays in at F1 0 so its FPs are still priced.
            if fp <= 0:
                continue
            acc += w * 0.0        # all calls in this class are wrong
            total_w += w
            continue
        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn)
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
        acc += w * f1
        total_w += w
    if total_w <= 0:
        return None
    return acc / total_w


def _usable_ratio(value) -> Optional[float]:
    """A ratio that can be compared, or None.

    Zero, negative, non-finite and non-numeric all mean "not measurable" rather
    than "measured as zero": a ti/tv or het/hom of 0 is what an empty or
    degenerate callset produces, not a real ratio.
    """
    try:
        ratio = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(ratio) or ratio <= 0:
        return None
    return ratio


def plausibility_gate(metrics: Dict[str, float]) -> bool:
    """False when the callset is malformed enough to disqualify.

    Semantics, stated explicitly because the v1 reasoning does not survive here:

    * Truth ratio unmeasurable -- skip. There is nothing to compare against, and
      that is the round's property, not the miner's.
    * Truth measurable, query not -- FAIL. Under v1 these ratios were scored
      components, so an absent one simply earned nothing. In v2 the gate is
      pass/fail, so treating absent as "skip" turns it into a free pass: a
      callset with no homozygous SNP calls would sidestep the het/hom check
      entirely, which is a bypass a miner can choose.
    * Both measurable -- compare against the threshold.
    """
    for truth_key, query_key, max_delta in (
        ("titv_truth_snp", "titv_query_snp", GATE_TITV_MAX_DELTA),
        ("hethom_truth_snp", "hethom_query_snp", GATE_HETHOM_MAX_DELTA),
    ):
        truth_ratio = _usable_ratio(metrics.get(truth_key))
        if truth_ratio is None:
            continue
        query_ratio = _usable_ratio(metrics.get(query_key))
        if query_ratio is None:
            logger.warning(
                f"Plausibility gate failed: {truth_key} is measurable "
                f"({truth_ratio:.3f}) but {query_key} is not "
                f"({metrics.get(query_key)!r})"
            )
            return False
        if abs(query_ratio - truth_ratio) > max_delta:
            return False
    return True

# ---------------------------------------------------------------- upstream 1396-1453 (dedented from AdvancedScorer)
def compute_score_v2(
    metrics: Dict[str, float],
    class_counts: Optional[Dict[str, Dict[str, int]]] = None,
) -> Optional[float]:
    """Difficulty-weighted score, or None when it cannot be computed.

        score = 100 * (0.70*core + 0.30*germline)   , gated

    Two direct measures against truth over two different populations, so
    neither double-counts the other. v1's completeness, FP-rate and quality
    components are deliberately absent: the first restates core recall, the
    second reduced in practice to a call-count proxy, and the third is now
    the plausibility gate.

    Returns None rather than a wrong number when per-variant records or the
    germline FP measurement are unavailable. The caller does NOT fall back
    to v1 on None — v1 and v2 are different scales, so it skips the miner
    for that round instead of mixing them in one ranking.
    """
    core = difficulty_weighted_f1(class_counts) if class_counts else None
    if core is None:
        return None

    fp_per_target = metrics.get('fp_per_target')
    if fp_per_target is None:
        # Without a germline FP measurement precision cannot be priced;
        # decline rather than score on core alone.
        return None

    # Enforce the scorer's own input contract rather than trusting the
    # producer. max(0.0, nan) returns 0.0 -- NaN compares False against
    # everything -- so a non-finite rate silently became exp(0) == 1.0, a
    # PERFECT germline component. A negative rate does the same. Both are
    # "this measurement is broken", never "this miner was flawless".
    try:
        fp_rate = float(fp_per_target)
    except (TypeError, ValueError):
        logger.error(f"v2: fp_per_target is not numeric ({fp_per_target!r})")
        return None
    if not math.isfinite(fp_rate) or fp_rate < 0:
        logger.error(
            f"v2: fp_per_target must be a finite, non-negative rate; "
            f"got {fp_rate!r}. Declining to score."
        )
        return None
    germline = math.exp(-fp_rate / GERMLINE_FP_SCALE)

    if not plausibility_gate(metrics):
        return 0.0

    score = 100.0 * (V2_CORE_WEIGHT * core + V2_GERMLINE_WEIGHT * germline)
    # A score outside [0, 100] means a component broke its own contract.
    # Emitting it would put an impossible number into consensus.
    if not math.isfinite(score) or not (0.0 <= score <= 100.0):
        logger.error(f"v2: computed an out-of-range score ({score!r}); declining")
        return None
    return score


# ---------------------------------------------------------------- upstream 1455-1665
def _representative_alt(alts, truth_genotype, called_genotype) -> Optional[str]:
    """The ALT a benchmark decision is about, at a possibly multi-allelic site.

    Prefers the allele the truth genotype selects, then the call's, then the
    first. Reads only the record itself, so every validator agrees.
    """
    alts = list(alts or [])
    if not alts:
        return None
    if len(alts) == 1:
        return alts[0]
    for gt in (truth_genotype, called_genotype):
        for token in str(gt or "").replace("|", "/").split("/"):
            if token.isdigit():
                idx = int(token)
                if 1 <= idx <= len(alts):     # 0 is REF, alleles are 1-based
                    return alts[idx - 1]
    return alts[0]


def parse_happy_vcf(vcf_path: str, truth_vcf_path: str = None) -> Optional[List[Dict[str, Any]]]:
    """Parse hap.py annotated VCF to extract per-variant TP/FP/FN classifications.

    Parsing is ATOMIC: either every record is read, or None is returned. A
    partial list would be indistinguishable from a complete one, and the v2
    core is computed from these records -- dropping the FNs and FPs after a
    mid-file failure while keeping the TPs before it inflates the score, in the
    miner's favour, silently. None means "could not parse"; an empty list means
    "parsed fine, no benchmark decisions in the file", and the two are not
    interchangeable.

    hap.py annotated VCFs have FORMAT fields:
    - BD: Benchmark Decision (TP, FP, FN)
    - BVT: Benchmark Variant Type (SNP, INDEL)

    Also extracts call-level details from the QUERY sample:
    - GT: Called genotype (e.g. 0/1, 1/1)
    - DP: Read depth
    - AD: Allele depth (ref,alt counts)
    - GQ: Genotype quality

    Args:
        vcf_path: Path to hap.py output .vcf.gz file
        truth_vcf_path: Optional path to truth VCF to determine which
                        variants are synthetic (have SYNTHETIC INFO flag)

    Returns:
        One dict per benchmark decision (NOT per ALT allele) with keys: chrom,
        pos, ref, alt, alt_alleles, variant_type, classification, quality,
        filter_status, called_genotype, truth_genotype, read_depth,
        allele_depth, genotype_quality, is_synthetic.

        ``truth_genotype`` is the zygosity source for scoring; ``called_genotype``
        describes what the miner called and is absent for an FN by definition.
    """
    results = []
    vcf_path = str(vcf_path)

    try:
        import pysam
    except ImportError:
        logger.warning("pysam not installed, cannot parse hap.py VCF for variant-level results")
        return None

    # Build set of synthetic positions from truth VCF if provided.
    # Test the INFO keys, not str(rec.info): pysam's VariantRecordInfo has no
    # string form containing the flag names.
    synthetic_positions = set()
    if truth_vcf_path:
        try:
            truth_vcf = pysam.VariantFile(str(truth_vcf_path))
            for rec in truth_vcf:
                try:
                    keys = set(rec.info.keys())
                except Exception:  # noqa: BLE001 - malformed INFO on one record
                    continue
                if "SYNTHETIC" in keys:
                    synthetic_positions.add((rec.chrom, rec.pos))
            truth_vcf.close()
            logger.info(f"Loaded {len(synthetic_positions)} synthetic positions from truth VCF")
            if not synthetic_positions:
                logger.warning(
                    f"No SYNTHETIC-flagged variants found in {truth_vcf_path}; "
                    f"is_synthetic will be False for every record. If this truth "
                    f"VCF is expected to carry synthetic variants, the flag name "
                    f"or the file is wrong."
                )
        except Exception as e:
            logger.warning(f"Could not parse truth VCF for synthetic flags: {e}")

    try:
        vcf_in = pysam.VariantFile(vcf_path)
    except Exception as e:
        logger.error(f"Failed to open hap.py VCF {vcf_path}: {e}")
        return None

    try:
        for record in vcf_in:
            # hap.py output has two samples: TRUTH and QUERY
            # BD and BVT are in the FORMAT fields for each sample
            for sample_name in record.samples:
                sample = record.samples[sample_name]

                bd = sample.get("BD", None)
                bvt = sample.get("BVT", None)

                if bd is None or bvt is None:
                    continue

                # Only record TP, FP, FN (skip N = not assessed)
                if bd not in ("TP", "FP", "FN"):
                    continue

                # For TRUTH sample: TP and FN
                # For QUERY sample: TP and FP
                # Avoid double-counting TPs (only take from TRUTH)
                if bd == "TP" and sample_name != "TRUTH":
                    continue
                if bd == "FP" and sample_name != "QUERY":
                    continue
                if bd == "FN" and sample_name != "TRUTH":
                    continue

                # Extract call-level details from QUERY sample
                query_sample = record.samples.get("QUERY")
                called_genotype = None
                read_depth = None
                allele_depth = None
                genotype_quality = None

                if query_sample is not None:
                    gt = query_sample.get("GT", None)
                    if gt is not None:
                        called_genotype = "/".join(str(a) if a is not None else "." for a in gt)
                    dp = query_sample.get("DP", None)
                    if dp is not None:
                        read_depth = int(dp)
                    ad = query_sample.get("AD", None)
                    if ad is not None:
                        allele_depth = ",".join(str(a) for a in ad)
                    gq = query_sample.get("GQ", None)
                    if gq is not None:
                        genotype_quality = float(gq)

                # Zygosity for scoring comes from TRUTH: an FN has no call to
                # be zygous about. See classify_variant_difficulty.
                truth_sample = record.samples.get("TRUTH")
                truth_genotype = None
                if truth_sample is not None:
                    tgt = truth_sample.get("GT", None)
                    if tgt is not None:
                        truth_genotype = "/".join(
                            str(a) if a is not None else "." for a in tgt
                        )

                # Determine if variant is synthetic
                is_synthetic = None
                if synthetic_positions:
                    is_synthetic = (record.chrom, record.pos) in synthetic_positions

                # One row per benchmark decision, not per ALT: BD/BVT describe
                # the whole record, so expanding over record.alts would count a
                # single TP/FP/FN once per allele. The representative allele is
                # the one the genotype selects, so indel length is measured
                # against it; the rest are kept in alt_alleles.
                alts = list(record.alts or [])
                alt_repr = _representative_alt(alts, truth_genotype, called_genotype)
                if bvt not in ("SNP", "INDEL"):
                    # Infer rather than coerce to SNP: SNP is the lowest-weighted
                    # v2 class, so a parsing surprise must not discount itself.
                    inferred = "INDEL" if len(str(record.ref or "")) != len(str(alt_repr or "")) else "SNP"
                    logger.warning(
                        f"Unrecognised BVT {bvt!r} at {record.chrom}:{record.pos}; "
                        f"inferred {inferred} from alleles"
                    )
                    variant_type = inferred
                else:
                    variant_type = bvt

                results.append({
                    "chrom": record.chrom,
                    "pos": record.pos,
                    "ref": record.ref,
                    "alt": alt_repr,
                    "alt_alleles": ",".join(alts) if len(alts) > 1 else None,
                    "variant_type": variant_type,
                    "classification": bd,
                    "quality": float(record.qual) if record.qual is not None else None,
                    "filter_status": ",".join(record.filter.keys()) if record.filter else None,
                    "called_genotype": called_genotype,
                    "truth_genotype": truth_genotype,
                    "read_depth": read_depth,
                    "allele_depth": allele_depth,
                    "genotype_quality": genotype_quality,
                    "is_synthetic": is_synthetic,
                })

        logger.info(f"Parsed {len(results)} variant-level results from hap.py VCF")
    except Exception as e:
        # Discard what was accumulated. Returning it would hand the caller a
        # truncated callset that looks complete: the records before the failure
        # keep their TPs while the FNs and FPs after it vanish.
        logger.error(
            f"Error parsing hap.py VCF after {len(results)} record(s); "
            f"discarding the partial parse: {e}"
        )
        return None
    finally:
        vcf_in.close()

    return results
