from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[1]


def test_chart_configmap_exposes_public_app_url():
    values = yaml.safe_load((ROOT / "deploy/helm/pylog/values.yaml").read_text())
    template = (ROOT / "deploy/helm/pylog/templates/configmap.yaml").read_text()

    assert values["config"]["publicAppUrl"] == "https://logmind.internal.company.com"
    assert "PUBLIC_APP_URL" in template
    assert ".Values.config.publicAppUrl" in template
