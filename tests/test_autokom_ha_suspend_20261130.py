"""Regression checks for the temporary single-server AUTOKOM operating mode."""
from pathlib import Path
import os
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'scripts/lib'))

from autokom_ha_feature import is_enabled, set_enabled


def test_ha_feature_flag_is_opt_in_by_default(tmp_path):
    missing = tmp_path / 'ha-mode.env'
    assert is_enabled(path=missing, environ={}) is False
    assert is_enabled(path=missing, environ={'AUTOKOM_HA_ENABLED': 'false'}) is False
    assert is_enabled(path=missing, environ={'AUTOKOM_HA_ENABLED': 'true'}) is True


def test_root_flag_file_overrides_environment(tmp_path):
    if os.geteuid() != 0:
        import pytest
        pytest.skip('The central flag file is root-owned in production.')
    path = tmp_path / 'ha-mode.env'
    path.write_text('AUTOKOM_HA_ENABLED=false\n', encoding='utf-8')
    os.chmod(path, 0o600)
    assert is_enabled(path=path, environ={'AUTOKOM_HA_ENABLED': 'true'}) is False
    path.write_text('AUTOKOM_HA_ENABLED=true\n', encoding='utf-8')
    os.chmod(path, 0o600)
    assert is_enabled(path=path, environ={'AUTOKOM_HA_ENABLED': 'false'}) is True



def test_set_enabled_writes_a_root_only_atomic_feature_file(tmp_path):
    if os.geteuid() != 0:
        import pytest
        pytest.skip('The central feature file is root-owned in production.')
    secret_dir = tmp_path / 'secrets'
    secret_dir.mkdir(mode=0o700)
    os.chmod(secret_dir, 0o700)
    path = secret_dir / 'ha-mode.env'
    set_enabled(False, path=path)
    assert path.read_text(encoding='utf-8') == 'AUTOKOM_HA_ENABLED=false\n'
    assert path.stat().st_mode & 0o777 == 0o600
    assert is_enabled(path=path) is False
    set_enabled(True, path=path)
    assert is_enabled(path=path) is True


def test_backend_and_runtime_force_single_server_when_flag_is_off():
    settings = (ROOT / 'platform/backend/config/settings.py').read_text()
    runs = (ROOT / 'platform/backend/apps/deployments/runs/services.py').read_text()
    worker = (ROOT / 'platform/backend/apps/deployments/runs/worker.py').read_text()
    broker = (ROOT / 'scripts/lib/autokom_platform_broker.py').read_text()
    assert "AUTOKOM_HA_ENABLED = env_bool('AUTOKOM_HA_ENABLED', False)" in settings
    assert "if not getattr(settings, 'AUTOKOM_HA_ENABLED', False):" in runs
    assert "'cloud_delivery_requested':bool(settings.AUTOKOM_HA_ENABLED and not private_preview" in worker
    assert 'timeout=(880 if private_preview else 280)' in worker
    assert "'image_digest':image, 'restored_image':bool(restore)" in broker
    assert "cloud_delivery = ha_feature_enabled() and params.get('cloud_delivery_requested') is True" in broker
    assert "'high_availability_requested':cloud_delivery and params.get('ha_requested') is True" in broker


def test_cloud_controllers_and_update_sync_fail_closed():
    autopublish = (ROOT / 'scripts/ha/autokom_ha_autopublish.py').read_text()
    delivery = (ROOT / 'scripts/ha/autokom_ha_delivery.py').read_text()
    sync = (ROOT / 'scripts/lib/autokom_ha_worker_sync.py').read_text()
    update = (ROOT / 'scripts/lib/autokom_private_update.py').read_text()
    assert "if not ha_feature_enabled():" in autopublish
    assert "doc.get('cloud_delivery_requested') is not True" in autopublish
    assert "if not ha_feature_enabled():" in delivery
    assert "if not ha_feature_enabled():" in sync
    assert "synchronisation MIG ignorée (mode serveur principal)" in update


def test_client_and_api_no_longer_offer_ha_during_suspension():
    deploy = (ROOT / 'platform/frontend/src/pages/Deploy.jsx').read_text()
    stack = (ROOT / 'platform/frontend/src/pages/StackDeploy.jsx').read_text()
    workflow = (ROOT / 'platform/frontend/src/services/projectWorkflow.js').read_text()
    serializers = (ROOT / 'platform/backend/apps/projects/configurations/serializers.py').read_text()
    assert 'haute disponibilité est temporairement suspendue' not in deploy.lower()
    assert 'checked={Boolean(form.highAvailability)}' not in deploy
    assert 'Disponibilité et réplicas GCP' not in (ROOT / 'platform/frontend/src/pages/LiveProjectSettings.jsx').read_text()
    assert 'high_availability_requested:false' in stack
    assert 'high_availability_requested: false' in workflow
    assert "not settings.AUTOKOM_HA_ENABLED" in serializers


def test_gcp_teardown_preserves_primary_and_reusable_ha_data():
    teardown = (ROOT / 'scripts/ha/autokom_ha_teardown.py').read_text()
    assert "PRIMARY = 'instance-20261028-090021'" in teardown
    assert "MIG = 'autokom-ha-rmig'" in teardown
    assert "GCS state bucket, Artifact Registry, instance templates and HA service account are deliberately preserved" in teardown
    assert "DNS records are never modified" in teardown
    assert "set_ha_feature_enabled(False)" in teardown
    assert "SUPPRIMER-AUTOKOM-HA" in teardown
