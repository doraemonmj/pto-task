#!/usr/bin/env bash
# Unprivileged checks run before a repository-controlled target is installed.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$REPO_DIR"

bash -n task-daemon.sh task-submit.sh pypto-setup.sh setup.sh deploy.sh npu_lock.sh \
    scripts/repo-auto-update-deploy.sh scripts/repo-auto-update-adapter.sh \
    modules/repo_auto_update/updater.sh
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$REPO_DIR" \
    python3 -m unittest discover -s tests -p 'test_update_manifest.py'
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$REPO_DIR" \
    python3 -m unittest discover -s tests -p 'test_submit_limits.py'
python3 -B -m unittest discover -s tests -p 'test_queue_errors.py'
command -p python3 -B -m unittest discover -s tests -p 'test_aic_frequency.py'
PYTHONDONTWRITEBYTECODE=1 PYTHONPATH="$REPO_DIR" \
    python3 -m unittest discover -s tests -p 'test_usage*.py'
PYTHONDONTWRITEBYTECODE=1 \
    python3 -m unittest discover -s tests -p 'test_monitor*.py'
PYTHONDONTWRITEBYTECODE=1 \
    python3 -m unittest discover -s tests -p 'test_device_usage.py'
PYTHONDONTWRITEBYTECODE=1 \
    python3 -m unittest discover -s tests -p 'test_ci_lifecycle.py'
command -p python3 -B -m unittest discover -s tests -p 'test_staging*.py'
python3 -B -m unittest discover -s tests -p 'test_task_history.py'
python3 -B -m unittest discover -s tests -p 'test_task_ids.py'
python3 -B -m unittest discover -s tests -p 'test_daemon_log.py'
python3 -B -m unittest discover -s tests -p 'test_queue_wait.py'
python3 -B -m unittest discover -s tests -p 'test_queue_list.py'
python3 -B -m unittest discover -s tests -p 'test_queue_health.py'
python3 -B -m unittest discover -s tests -p 'test_task_docker.py'
bash tests/test_usage_install.sh
bash tests/test_ptoas_option.sh
bash tests/test_device_policy.sh
bash tests/test_reap_orphans_race.sh
bash tests/test_scheduler_core.sh
bash tests/test_priority_queue.sh
python3 -B -m unittest discover -s tests -p 'test_priority_boost.py'
bash tests/test_pool_aware_reservation.sh
bash tests/test_device_group_affinity.sh
bash tests/test_whitelist_pools.sh
bash tests/test_eight_card_limit.sh
bash tests/test_queue_timeout.sh
bash tests/test_auto_update_retry.sh
bash tests/test_deploy_upgrade_guard.sh
bash tests/test_inplace_upgrade.sh
bash tests/test_repo_auto_update_adapter.sh
bash tests/test_repo_auto_update_branch.sh
bash tests/test_repo_auto_update_layout.sh
bash tests/test_pypto_setup.sh

echo 'repository-controlled update candidate tests passed'
