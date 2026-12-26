from logmind.core.config import Settings


def test_analysis_window_defaults_are_split():
    settings = Settings(_env_file=None)

    assert settings.effective_patrol_interval_minutes == 5
    assert settings.effective_anomaly_window_minutes == 5
    assert settings.effective_lookback_minutes == 10


def test_split_windows_do_not_inherit_legacy_cooldown():
    settings = Settings(_env_file=None, analysis_cooldown_minutes=30)

    assert settings.effective_patrol_interval_minutes == 5
    assert settings.effective_anomaly_window_minutes == 5
    assert settings.effective_lookback_minutes == 10


def test_explicit_split_windows_override_legacy_cooldown():
    settings = Settings(
        _env_file=None,
        analysis_cooldown_minutes=30,
        analysis_patrol_interval_minutes=5,
        analysis_anomaly_window_minutes=5,
        analysis_lookback_minutes=10,
    )

    assert settings.effective_patrol_interval_minutes == 5
    assert settings.effective_anomaly_window_minutes == 5
    assert settings.effective_lookback_minutes == 10


def test_http_access_defaults_include_nginx_and_ingress_indices():
    settings = Settings(_env_file=None)

    assert settings.http_access_index_list == (
        "nginx-log-json",
        "ingress-nginx-master-external-log",
    )
    assert settings.http_access_ingress_4xx_min_count == 20
    assert settings.http_access_ingress_4xx_min_rate == 0.10
    assert settings.http_access_route_baseline_min_samples == 6
    assert settings.http_access_route_baseline_min_days == 3
    assert settings.http_access_route_baseline_rate_multiplier == 2.0
    assert settings.http_access_route_baseline_rate_delta == 0.10
    assert settings.http_access_run_history_limit == 288
    assert settings.http_access_max_notification_sites == 5
    assert settings.http_access_sample_size == 20
