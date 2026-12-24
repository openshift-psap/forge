"""Tests for the PostgreSQL parity-report generator (Rule 10)."""

from __future__ import annotations

import textwrap

from forge.projects.dch_perf.toolbox.analyze.compare_report import parse_baseline

BASELINE_SNIPPET = textwrap.dedent(
    """
    ### 5.1 Throughput — completed requests per second

    | Backend | Size | Shape | Config | 1 | 2 | 4 | 8 | 16 | 32 | 64 | 128 | 256 | 512 | 1024 |
    |---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
    | postgres | S | narrow | direct | 11.9 | 23.0 | 39.8 | 85.3 | 129.9 | 85.8 | 194.6 | 114.2 | 117.4~ | 114.2 | 117.8 |
    | postgres | S | narrow | DCH default | 8.2 | 11.5 | 13.5 | 13.9 | 14.0 | 14.0 | 14.1 | 13.9 | 13.8† | 6.4† | 11.7† |
    | postgres | S | narrow | DCH headroom | 10.6 | 18.6 | 30.9 | 35.2 | 36.3 | 36.0 | 36.4 | 30.5 | 38.0 | 34.8† | 36.9† |
    | postgres | M | narrow | direct | 2.2 | 4.5 | 8.1 | 12.5 | 13.0 | 13.4 | 20.2 | 14.6~ | 19.9 | 18.9 | 20.9 |
    | postgres | M | narrow | DCH default | 1.4 | 1.4 | 1.5 | 1.5 | 1.5 | 1.4† | 1.5† | 1.4† | 1.5† | 1.5† | 1.3† |
    | postgres | M | narrow | DCH headroom | 1.5 | 2.6 | 3.8 | 4.0 | 3.7 | 3.6 | 4.0† | 3.2† | 3.1† | 3.5† | 3.8† |

    ### 5.2 Latency — p95 of end-to-end DoGet, milliseconds

    | Backend | Size | Shape | Config | 1 | 2 | 4 | 8 | 16 | 32 | 64 | 128 | 256 | 512 | 1024 |
    |---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
    | postgres | S | narrow | direct | 154 | 158 | 184 | 166 | 201 | 712 | 572 | 1859 | 1803 | 1795 | 1810 |
    | postgres | S | narrow | DCH default | 167 | 259 | 454 | 848 | 1603 | 2911 | 5574 | 12837 | 23207† | 31471† | 53469† |
    | postgres | S | narrow | DCH headroom | 134 | 153 | 184 | 341 | 678 | 1116 | 2141 | 4470 | 9904 | 18493† | 26846† |
    | postgres | M | narrow | direct | 715 | 738 | 793 | 1075 | 2378 | 5186 | 5656 | 16770 | 9218 | 8147 | 6718 |
    | postgres | M | narrow | DCH default | 1106 | 3177 | 5384 | 12178 | 21758 | 32368† | 35731† | 41181† | 49954† | 66603† | 90488† |
    | postgres | M | narrow | DCH headroom | 1038 | 1181 | 1638 | 3259 | 7024 | 15511 | 24065† | 27157† | 28332† | 33802† | 30912† |

    ### 5.3 Error rates above 0.1 %
    """
)


def test_parse_baseline_postgres_rows(tmp_path) -> None:
    path = tmp_path / "README-status.md"
    path.write_text(BASELINE_SNIPPET, encoding="utf-8")

    baseline = parse_baseline(path)

    key_s_direct = ("postgres", "S", "narrow", "direct", 64)
    key_s_default = ("postgres", "S", "narrow", "dch/default", 256)
    key_m_headroom = ("postgres", "M", "narrow", "dch/headroom", 1024)

    assert baseline[key_s_direct]["tps"] == 194.6
    assert baseline[key_s_direct]["p95"] == 572.0
    assert baseline[key_s_default]["tps"] == 13.8
    assert baseline[key_s_default]["tps_dirty"] is True
    assert baseline[key_s_default]["p95"] == 23207.0
    assert baseline[key_m_headroom]["tps"] == 3.8
    assert baseline[key_m_headroom]["tps_dirty"] is True
    assert baseline[key_m_headroom]["p95"] == 30912.0


def test_verdict_higher_is_better() -> None:
    from forge.projects.dch_perf.toolbox.analyze.compare_report import verdict

    # throughput: higher is better
    assert verdict(100, 105, 0.10, higher_is_better=True) == "OK"
    assert verdict(100, 120, 0.10, higher_is_better=True) == "IMPROVED"
    assert verdict(100, 80, 0.10, higher_is_better=True) == "REGRESSED"
    assert verdict(100, None, 0.10) == "MISSING"
    assert verdict(None, 100, 0.10) == "MISSING"
    assert verdict(0, 10, 0.20) == "OK"  # zero baseline -> ratio 0, not div-by-zero
    # latency: lower is better
    assert verdict(100, 90, 0.20, higher_is_better=False) == "OK"  # 10% lower -> OK
    assert verdict(100, 70, 0.20, higher_is_better=False) == "IMPROVED"  # 30% lower -> improved
    assert verdict(100, 130, 0.20, higher_is_better=False) == "REGRESSED"  # 30% higher -> regressed


def test_verdict_zero_baseline_no_divzero() -> None:
    from forge.projects.dch_perf.toolbox.analyze.compare_report import verdict

    # Ensure no ZeroDivisionError when baseline is 0
    assert verdict(0, 0, 0.2) == "OK"
    assert verdict(0, 5, 0.2) == "OK"
