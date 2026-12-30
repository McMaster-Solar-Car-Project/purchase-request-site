import os
from uuid import uuid4

from src.services import submission_workflow as workflow


def test_orphan_sweep_respects_age_names_and_symlinks(site):
    root = workflow.get_settings().sessions_root
    root.mkdir()
    ref = str(uuid4())
    candidate = workflow.batch_folder(root, ref)
    candidate.mkdir()
    legacy = root / "legacy"
    legacy.mkdir()
    workflow.batch_folder(root, str(uuid4())).symlink_to(legacy)
    workflow.batch_folder(root, str(uuid4())).mkdir()
    os.utime(candidate, (0, 0))
    assert workflow.clean_orphans() == [ref]
    assert candidate.exists()
    assert workflow.clean_orphans(apply=True) == [ref]
    assert not candidate.exists() and legacy.exists()
