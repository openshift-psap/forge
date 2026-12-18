import gzip

from projects.cluster.library.prom.replay import (
    _decompress_openmetrics,
    _find_existing_capture_dirs,
)


def test_replay_quotes_extended_label_names_in_temporary_dump(tmp_path):
    original = (
        b"# TYPE servicemeshoperator3_istiod_total gauge\n"
        b'servicemeshoperator3_istiod_total{app.kubernetes.io/version="1.2",'
        rb'note="keep ,app.kubernetes.io/version=literal and \"quotes\""'
        b',service-name="istiod","already.quoted"="value"} 1 1795384007.040\n'
        b'other_metric{job="prometheus"} 2 1795384007.040\n'
        b"# EOF\n"
    )
    archive = tmp_path / "open_metrics.gz"
    archive.write_bytes(gzip.compress(original))
    output = tmp_path / "open_metrics.txt"

    _decompress_openmetrics(archive, output)

    assert output.read_bytes() == original.replace(
        b'{app.kubernetes.io/version="1.2"', b'{"app.kubernetes.io/version"="1.2"'
    ).replace(b',service-name="istiod"', b',"service-name"="istiod"')
    assert gzip.decompress(archive.read_bytes()) == original


def test_find_existing_capture_dirs_ignores_postprocess_report_copies(tmp_path):
    # layout of a replot download: the real capture from the test run...
    capture_dir = (
        tmp_path
        / "replot"
        / "001__llmd__smoke__simple-tp1-x1"
        / "010__prometheus_metrics"
        / "001__capture_prometheus_metrics_vllm"
    )
    (capture_dir / "_meta").mkdir(parents=True)
    (capture_dir / "_meta" / "metadata.yaml").write_text("name: capture\n")

    # ...and the report output of the original run's postprocessing, which
    # reuses the capture directory name but only holds plots
    report_dir = (
        tmp_path
        / "replot"
        / "002__postprocessing"
        / "reports"
        / "001__llmd__smoke__simple-tp1-x1"
        / "prometheus_metrics"
        / "001__capture_prometheus_metrics_vllm"
    )
    report_dir.mkdir(parents=True)
    (report_dir / "vllm_gpu_memory.html").write_text("<html></html>")

    result = _find_existing_capture_dirs(tmp_path)

    assert result == {"vllm": capture_dir}
