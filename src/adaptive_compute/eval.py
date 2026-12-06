"""CLI self-check and offline benchmark entry point."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

import numpy as np

from adaptive_compute import benchmark
from adaptive_compute.adaptive import adaptive_decision
from adaptive_compute.benchmark import (
    AdaptiveParams,
    run_and_write_results,
    run_benchmark,
    write_results,
)
from adaptive_compute.bootstrap import adaptive_bootstrap_stream, paired_bootstrap_deltas
from adaptive_compute.equiv_probe import deterministic_probe_signature, run_and_write_probe
from adaptive_compute.generators import BATTERY, generate
from adaptive_compute.metrics import delta
from adaptive_compute.reference import (
    DEFAULT_ALPHA,
    DEFAULT_B_REF,
    DEFAULT_DELTA,
    UnresolvedReferenceError,
    decision_from_delta,
    fixed_budget_reference,
)
from adaptive_compute.strata import classify_delta

CHECK_MCSE_REPLICATIONS = 8
CHECK_MCSE_RHO = 0.1
CHECK_ADAPTIVE_BATCH = 64
CHECK_ADAPTIVE_B_MAX = 1024
COMPARE_DIR = Path("results/betting-cs-retest")


def _hard_member_mcse(member: str, replications: int = 6) -> float:
    params, _generator = BATTERY[member]
    scores_a, scores_b, y = generate(params)
    root = np.random.SeedSequence(params.seed)
    estimates = []
    for seed_sequence in root.spawn(replications):
        bootstrap = paired_bootstrap_deltas(
            scores_a,
            scores_b,
            y,
            draws=DEFAULT_B_REF,
            seed=seed_sequence,
        )
        estimates.append(float(np.mean(bootstrap.deltas)))
    return float(np.std(estimates, ddof=1))


def _equivalence_guard() -> tuple[str | None, int]:
    params, _generator = BATTERY["small_effect"]
    scores_a, scores_b, y = generate(params)
    expected = decision_from_delta(delta(scores_a, scores_b, y), DEFAULT_DELTA)
    total_draws = 0
    for instrument in ("eb", "betting"):
        candidate = max(benchmark.DEFAULT_CANDIDATES[instrument], key=lambda item: item.b_max)
        result = adaptive_decision(
            scores_a,
            scores_b,
            y,
            b=candidate.b,
            alpha=candidate.alpha,
            b_max=candidate.b_max,
            instrument=instrument,
            margin=DEFAULT_DELTA,
            seed=12345,
        )
        total_draws += result.draws_consumed
        if result.decision != expected or result.draws_consumed >= candidate.b_max:
            return (
                f"adaptive ({instrument}) did not certify small_effect equivalence "
                f"before B_max={candidate.b_max}",
                total_draws,
            )
    return None, total_draws


def _check() -> int:
    failure, total_draws = _equivalence_guard()
    if failure is not None:
        print(failure, file=sys.stderr)
        return 1
    for name, (params, _generator) in BATTERY.items():
        scores_a, scores_b, y = generate(params)
        plugin_delta = delta(scores_a, scores_b, y)
        branch_seed = 90_000 + params.seed
        first = paired_bootstrap_deltas(
            scores_a,
            scores_b,
            y,
            draws=DEFAULT_B_REF,
            seed=branch_seed,
        )
        second = paired_bootstrap_deltas(
            scores_a,
            scores_b,
            y,
            draws=DEFAULT_B_REF,
            seed=branch_seed,
        )
        if not np.array_equal(first.deltas, second.deltas):
            print(f"determinism failed for {name}", file=sys.stderr)
            return 1

        # Count every resample consumed, including the replay run, so the
        # printed total is the exact draw count spent by the check.
        total_draws += first.draws_consumed + second.draws_consumed
        # Classify from the plug-in delta before invoking the fixed-budget
        # reference; boundary members are deliberately outside recovery scoring.
        stratum = classify_delta(plugin_delta, DEFAULT_DELTA)
        if stratum == "boundary":
            continue

        try:
            result = fixed_budget_reference(
                scores_a,
                scores_b,
                y,
                b_ref=DEFAULT_B_REF,
                seed=branch_seed,
            )
        except UnresolvedReferenceError:
            # A non-boundary member should always resolve at B_ref; if one ever
            # straddles, fail the check cleanly instead of aborting on a traceback.
            print(
                f"reference did not resolve for non-boundary member {name}",
                file=sys.stderr,
            )
            return 1
        expected = decision_from_delta(plugin_delta, DEFAULT_DELTA)
        if result.decision != expected:
            print(
                f"decision recovery failed for {name}: expected {expected}, got {result.decision}",
                file=sys.stderr,
            )
            return 1
        total_draws += result.draws_consumed

    easy_params, _generator = BATTERY["easy_lopsided"]
    easy_scores_a, easy_scores_b, easy_y = generate(easy_params)
    adaptive_first = adaptive_decision(
        easy_scores_a,
        easy_scores_b,
        easy_y,
        margin=DEFAULT_DELTA,
        alpha=DEFAULT_ALPHA,
        b=CHECK_ADAPTIVE_BATCH,
        b_max=CHECK_ADAPTIVE_B_MAX,
        seed=12345,
    )
    adaptive_second = adaptive_decision(
        easy_scores_a,
        easy_scores_b,
        easy_y,
        margin=DEFAULT_DELTA,
        alpha=DEFAULT_ALPHA,
        b=CHECK_ADAPTIVE_BATCH,
        b_max=CHECK_ADAPTIVE_B_MAX,
        seed=12345,
    )
    if adaptive_first != adaptive_second:
        print("adaptive int-seed determinism failed", file=sys.stderr)
        return 1
    seed_sequence = np.random.SeedSequence(12345)
    adaptive_ss_first = adaptive_decision(
        easy_scores_a,
        easy_scores_b,
        easy_y,
        margin=DEFAULT_DELTA,
        alpha=DEFAULT_ALPHA,
        b=CHECK_ADAPTIVE_BATCH,
        b_max=CHECK_ADAPTIVE_B_MAX,
        seed=seed_sequence,
    )
    adaptive_ss_second = adaptive_decision(
        easy_scores_a,
        easy_scores_b,
        easy_y,
        margin=DEFAULT_DELTA,
        alpha=DEFAULT_ALPHA,
        b=CHECK_ADAPTIVE_BATCH,
        b_max=CHECK_ADAPTIVE_B_MAX,
        seed=seed_sequence,
    )
    if adaptive_ss_first != adaptive_ss_second or adaptive_ss_first != adaptive_first:
        print("adaptive SeedSequence determinism failed", file=sys.stderr)
        return 1
    if (
        adaptive_first.decision == "abstain"
        or adaptive_first.draws_consumed >= CHECK_ADAPTIVE_B_MAX
    ):
        print("adaptive did not resolve easy_lopsided before B_max", file=sys.stderr)
        return 1
    if adaptive_first.draws_consumed % CHECK_ADAPTIVE_BATCH != 0:
        print("adaptive draw accounting is not batch-exact", file=sys.stderr)
        return 1
    total_draws += (
        adaptive_first.draws_consumed
        + adaptive_second.draws_consumed
        + adaptive_ss_first.draws_consumed
        + adaptive_ss_second.draws_consumed
    )

    betting_first = adaptive_decision(
        easy_scores_a,
        easy_scores_b,
        easy_y,
        margin=DEFAULT_DELTA,
        alpha=DEFAULT_ALPHA,
        b=CHECK_ADAPTIVE_BATCH,
        b_max=CHECK_ADAPTIVE_B_MAX,
        seed=12345,
        instrument="betting",
    )
    betting_second = adaptive_decision(
        easy_scores_a,
        easy_scores_b,
        easy_y,
        margin=DEFAULT_DELTA,
        alpha=DEFAULT_ALPHA,
        b=CHECK_ADAPTIVE_BATCH,
        b_max=CHECK_ADAPTIVE_B_MAX,
        seed=12345,
        instrument="betting",
    )
    if betting_first != betting_second:
        print("betting adaptive int-seed determinism failed", file=sys.stderr)
        return 1
    if betting_first.decision == "abstain" or betting_first.draws_consumed >= CHECK_ADAPTIVE_B_MAX:
        print("betting adaptive did not resolve easy_lopsided before B_max", file=sys.stderr)
        return 1
    total_draws += betting_first.draws_consumed + betting_second.draws_consumed

    flat_scores = np.array([0.0, 0.1, 0.2, 0.3])
    flat_y = np.array([0, 0, 1, 1])
    abstain = adaptive_decision(
        flat_scores,
        flat_scores,
        flat_y,
        margin=DEFAULT_DELTA,
        alpha=DEFAULT_ALPHA,
        b=8,
        b_max=16,
        seed=6789,
    )
    if abstain.decision != "abstain" or abstain.draws_consumed != 16:
        print("adaptive abstain accounting failed", file=sys.stderr)
        return 1
    total_draws += abstain.draws_consumed

    reference_stream = paired_bootstrap_deltas(
        easy_scores_a,
        easy_scores_b,
        easy_y,
        draws=32,
        seed=2468,
    )
    adaptive_stream = next(
        adaptive_bootstrap_stream(
            easy_scores_a,
            easy_scores_b,
            easy_y,
            batch_draws=32,
            max_draws=32,
            seed=2468,
        )
    )
    if np.array_equal(reference_stream.deltas, adaptive_stream.deltas):
        print("reference and adaptive streams unexpectedly matched", file=sys.stderr)
        return 1
    total_draws += reference_stream.draws_consumed + adaptive_stream.draws_consumed

    params, _generator = BATTERY["near_delta_boundary"]
    scores_a, scores_b, y = generate(params)
    root = np.random.SeedSequence(20260919)
    estimates = []
    for seed_sequence in root.spawn(CHECK_MCSE_REPLICATIONS):
        bootstrap = paired_bootstrap_deltas(
            scores_a,
            scores_b,
            y,
            draws=DEFAULT_B_REF,
            seed=seed_sequence,
        )
        estimates.append(float(np.mean(bootstrap.deltas)))
        total_draws += bootstrap.draws_consumed

    mcse = float(np.std(estimates, ddof=1))
    if mcse > CHECK_MCSE_RHO * DEFAULT_DELTA:
        print(
            f"B_ref sizing failed for near_delta_boundary: "
            f"MCSE {mcse:.6f} > {CHECK_MCSE_RHO * DEFAULT_DELTA:.6f}",
            file=sys.stderr,
        )
        return 1

    for member in ("heavy_tailed", "rare_event_imbalance"):
        hard_mcse = _hard_member_mcse(member)
        if not np.isfinite(hard_mcse):
            print(f"hard-member MCSE diagnostic failed for {member}", file=sys.stderr)
            return 1

    probe_first = deterministic_probe_signature()
    probe_second = deterministic_probe_signature()
    if probe_first != probe_second:
        print("equivalence probe determinism failed", file=sys.stderr)
        return 1

    print(f"eval check passed; draws_consumed={total_draws}")
    return 0


def _run() -> int:
    result = run_and_write_results()
    verdict = "H1 HOLDS" if result.h1_holds else "H1 NEGATIVE RESULT"
    print(f"eval run wrote results; {verdict}")
    return 0


def _compare() -> int:
    eb = run_benchmark(
        instrument="eb",
        candidates=(
            AdaptiveParams(b=64, alpha=DEFAULT_ALPHA, b_max=2048),
            AdaptiveParams(b=64, alpha=DEFAULT_ALPHA, b_max=1024),
        ),
    )
    betting = run_benchmark(instrument="betting")
    write_results(
        eb,
        md_path=COMPARE_DIR / "results-eb.md",
        json_path=COMPARE_DIR / "results-eb.json",
    )
    write_results(
        betting,
        md_path=COMPARE_DIR / "results-betting.md",
        json_path=COMPARE_DIR / "results-betting.json",
    )
    flipped = (
        not eb.savings_pareto_pass and betting.savings_pareto_pass and betting.false_stop_test_pass
    )
    headline = "YES" if flipped else "NO"
    if flipped:
        headline_detail = "flipped to true while preserving §7"
    elif betting.false_stop_test_pass:
        headline_detail = "did not flip because savings still failed (§7 held)"
    else:
        headline_detail = "did not flip because §7 failed"
    lines = [
        "# Betting-CS Re-test Comparison",
        "",
        (f"Headline verdict: **{headline}** — betting savings_pareto_pass {headline_detail}."),
        "",
        "| arm | false_stop_test_pass | savings_pareto_pass | h1_holds | b | B_max |",
        "| --- | ---: | ---: | ---: | ---: | ---: |",
        (
            f"| EB | {eb.false_stop_test_pass} | {eb.savings_pareto_pass} | "
            f"{eb.h1_holds} | {eb.tuned_params.b} | {eb.tuned_params.b_max} |"
        ),
        (
            f"| Betting | {betting.false_stop_test_pass} | {betting.savings_pareto_pass} | "
            f"{betting.h1_holds} | {betting.tuned_params.b} | {betting.tuned_params.b_max} |"
        ),
        "",
        "Both arms use the shared fixed-B grid and fixed adaptive batch size b=64.",
    ]
    (COMPARE_DIR / "comparison.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"eval compare wrote results; betting savings flip: {headline}")
    return 0


def _equiv_probe() -> int:
    verdict = run_and_write_probe()
    print(f"eval equiv-probe wrote results; verdict: {verdict}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--check", action="store_true", help="run the seeded self-consistency check"
    )
    parser.add_argument("--run", action="store_true", help="run the offline benchmark")
    parser.add_argument("--compare", action="store_true", help="run EB and betting A/B benchmark")
    parser.add_argument(
        "--equiv-probe",
        action="store_true",
        help="run the offline equivalence-band heterogeneity probe",
    )
    args = parser.parse_args(argv)
    if args.check:
        return _check()
    if args.run:
        return _run()
    if args.compare:
        return _compare()
    if args.equiv_probe:
        return _equiv_probe()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
