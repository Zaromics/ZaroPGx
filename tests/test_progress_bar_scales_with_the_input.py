"""A small input's bar is not weighed as a whole genome's.

Every step's weight is what it takes on a 30x genome (STEP_EXPECTED_SECONDS), so on a
small input the steps that grow with the input were weighed hundreds of times over,
and the steps that do not (PharmCAT, the report) were left a sliver. Watched on 0.4.6:
a 57 KB VCF's bar was at 91% ten seconds in and stayed there for the 22 seconds
PharmCAT and the report took; a 19 KB CRAM's sat at 99% for the last 18 of its 28.

A size-dependent step now weighs its share of the input it was measured on
(MEASURED_INPUT_BYTES), down to MIN_STEP_SECONDS. The whole-genome replays in
tests/test_progress_parallel_steps.py carry no size and are unchanged.
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from app.services.workflow_progress_calculator import WorkflowProgressCalculator
from tests.test_progress_parallel_steps import T0, _longest_flat_seconds, _steps_at

# (step, start s, end s, reports per-batch progress), from the step rows of jobs run
# on 2026-12-13 against a stack of main's code and 0.4.6's images.
SMALL_CRAM = (
    {"file_type": "cram", "needs_gatk": True, "needs_hla": True, "file_size": 19_532},
    [
        ("header_analysis", 0, 0, False),
        ("gatk_cram_sam_to_bam", 4, 4, False),
        ("hla_typing", 4, 4, False),
        ("pypgx_bam2vcf", 4, 9, False),
        ("pypgx_analysis", 9, 9, False),
        ("pharmcat_analysis", 9, 12, False),
        ("report_generation", 15, 28, False),
    ],
)


# A 57 KB VCF (test_data/pharmcat.example.vcf). Report generation reports its own
# progress: 0 when it starts, 35 a second later, then nothing until it ends 31 s in.
SMALL_VCF = (
    {"file_type": "vcf", "needs_pypgx": True, "file_size": 56_983},
    [
        ("header_analysis", 0, 0, False),
        ("pypgx_analysis", 4, 9, True),
        ("pharmcat_analysis", 9, 13, False),
        ("report_generation", 15, 46, False),
    ],
)


def _with_report_checkpoints(rows, t):
    """The report step's own progress at second t of SMALL_VCF: 0, then 35."""
    for row in rows:
        if row["step_name"] == "report_generation" and row["status"] == "running":
            row["output_data"] = {"progress_percent": 35 if t >= 16 else 0}
    return rows


def _replay(job, label):
    cfg, plan = job
    end = max(e for _, _, e, _ in plan)
    WorkflowProgressCalculator._previous_progress_cache.pop(label, None)
    return [
        (
            t,
            WorkflowProgressCalculator()
            .calculate_progress_from_steps(
                _with_report_checkpoints(_steps_at(plan, t), t),
                cfg,
                workflow_id=label,
                now=T0 + timedelta(seconds=t),
            )
            .progress_percentage,
        )
        for t in range(0, end + 2)
    ]


def test_a_small_cram_s_bar_follows_its_own_time():
    curve = _replay(SMALL_CRAM, "small-cram")
    end = curve[-1][0]
    values = [p for _, p in curve]
    assert values == sorted(values), "the bar ran backwards"
    assert values[-1] == 100
    # Was 99% from second 9 of 28 to the end.
    assert _longest_flat_seconds([(t * 5, p) for t, p in curve]) <= 5 * 4, curve
    assert max(abs(p - 100 * t / end) for t, p in curve) <= 30, curve
    assert dict(curve)[15] < 80, "the report's 13 seconds are a real share of this job"


def test_a_small_vcf_s_bar_moves_through_its_report():
    """Was 91% at 10 s, held to the end; with sizes alone, 73% at 17 s, held for
    the 29 seconds the report took past its last checkpoint."""
    curve = _replay(SMALL_VCF, "small-vcf")
    at = dict(curve)
    values = [p for _, p in curve]
    assert values == sorted(values), "the bar ran backwards"
    assert values[-1] == 100
    assert at[10] < 60, curve
    assert at[28] - at[17] >= 10, "the render moves the bar"


def test_without_the_size_nothing_changes():
    calc = WorkflowProgressCalculator()
    for step in ("pypgx_analysis", "pypgx_bam2vcf", "report_generation"):
        assert calc._expected_seconds(step, {"file_type": "vcf"}) == (
            calc.STEP_EXPECTED_SECONDS[step]
        )


def test_a_whole_genome_weighs_what_it_was_measured_at():
    calc = WorkflowProgressCalculator()
    genome = {"file_type": "bam", "file_size": 41_195_285_204}
    assert calc._expected_seconds("pypgx_bam2vcf", genome) == 200
    bigger = {"file_type": "bam", "file_size": 90_000_000_000}
    assert calc._expected_seconds("pypgx_bam2vcf", bigger) == 200


def test_a_small_input_scales_only_the_steps_that_grow_with_it():
    calc = WorkflowProgressCalculator()
    small = {"file_type": "vcf", "file_size": 56_983}
    assert calc._expected_seconds("pypgx_analysis", small) == calc.MIN_STEP_SECONDS
    assert calc._expected_seconds("mtdna_analysis", small) == calc.MIN_STEP_SECONDS
    assert calc._expected_seconds("pharmcat_analysis", small) == 15
    assert calc._expected_seconds("report_generation", small) == 15
    # A step that weighs less than the floor keeps its own weight.
    assert calc._expected_seconds("header_analysis", small) == 2


def test_the_size_comes_from_the_job_s_file_analysis():
    metadata = {
        "workflow": {"file_type": "vcf", "needs_pypgx": True},
        "file_analysis": {"file_type": "vcf", "file_size": 56_983},
    }
    config = WorkflowProgressCalculator.config_from_metadata(metadata)
    assert config["file_size"] == 56_983
    assert config["needs_pypgx"] is True
    assert WorkflowProgressCalculator.config_from_metadata(None) == {}
