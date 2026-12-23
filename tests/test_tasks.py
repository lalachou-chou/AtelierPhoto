from datetime import UTC, datetime

import pytest
from PySide6.QtWidgets import QDialog, QMessageBox

from atelier.store import SCHEMA_VERSION, Store, pack, uid
from atelier.task_dialog import TaskDialog


def test_delete_incomplete_analysis_removes_its_partial_batch(store, tmp_path):
    profile = store.create_profile("Analyse")
    batch = store.create_batch(profile, "Incomplet", {}, .5)
    job = store.new_job(profile, "analysis", {"batch": batch, "paths": []})
    store.update_job(job, state="paused")
    store.save_photo(uid(), batch, tmp_path / "source.jpg", {"decision": "keep"})
    cache = store.private_dir(profile, "batches", batch)
    (cache / "preview.png").write_bytes(b"preview")
    assert not store.batch_ready(batch)
    store.delete_job(job, profile)
    assert store.unfinished_jobs(profile) == []
    assert store.batches(profile) == []
    assert store.photos(batch) == []
    assert not cache.exists()


def test_delete_export_preserves_batch_and_exported_files(store, tmp_path):
    profile = store.create_profile("Export")
    batch = store.create_batch(profile, "Terminé", {}, .5)
    output = tmp_path / "export.jpg"
    output.write_bytes(b"finished export")
    job = store.new_job(profile, "export", {"batch": batch, "outputs": [str(output)]})
    store.update_job(job, state="failed")
    store.delete_job(job, profile)
    assert store.unfinished_jobs(profile) == []
    assert store.batch(batch)["name"] == "Terminé"
    assert output.read_bytes() == b"finished export"


def test_delete_training_task_preserves_profile_and_partial_samples(store):
    profile = store.create_profile("Apprentissage")
    reportage = uid()
    job = store.new_job(profile, "training", {
        "catalog": [{"id": reportage, "name": "Reportage", "rush": ["photo.jpg"], "kept": ["retenue.jpg"]}]})
    with store.db:
        store.db.execute("UPDATE profiles SET model=?", (pack({"previous": True}),))
    store.add_training(uid(), profile, reportage, "rush", "photo.jpg", {})
    store.update_job(job, state="paused")
    store.delete_job(job, profile)
    assert store.model(profile) == {"previous": True}
    assert len(store.training(profile)) == 1
    [saved] = store.reportages(profile)
    assert saved["rush"] == ["photo.jpg"] and not saved["ready"]


def test_delete_task_rejects_other_profiles_and_running_or_finished_tasks(store):
    profile, other = store.create_profile("Un"), store.create_profile("Deux")
    job = store.new_job(profile, "analysis", {"batch": None, "paths": []})
    with pytest.raises(ValueError, match="profil"):
        store.delete_job(job, other)
    for state in ("running", "done", "superseded"):
        store.update_job(job, state=state)
        with pytest.raises(ValueError, match="Seule"):
            store.delete_job(job, profile)
    store.update_job(job, state="pending")
    store.delete_job(job, profile)
    assert store.unfinished_jobs(profile) == []


@pytest.mark.parametrize("action", ["resume", "delete"])
def test_task_dialog_returns_chosen_task_and_action(qapp, action):
    jobs = [{"id": str(i), "kind": kind, "state": "paused", "created": "2026-11-02", "cursor": i}
            for i, kind in enumerate(("analysis", "training", "export"))]
    dialog = TaskDialog(jobs)
    try:
        dialog.list.setCurrentRow(2)
        getattr(dialog, action).click()
        assert dialog.result() == QDialog.DialogCode.Accepted
        assert dialog.action == action
        assert dialog.selected_job()["id"] == "2"
    finally:
        dialog.close()


def test_empty_or_running_tasks_cannot_be_selected_for_action(qapp):
    for jobs in ([], [{"id": "1", "kind": "analysis", "state": "running", "created": "", "cursor": 0}]):
        dialog = TaskDialog(jobs)
        try:
            assert not dialog.resume.isEnabled() and not dialog.delete.isEnabled()
            dialog.choose("delete")
            assert dialog.result() != QDialog.DialogCode.Accepted
        finally:
            dialog.close()


@pytest.mark.parametrize("confirmed", [True, False])
def test_window_task_deletion_confirmation_and_labels(qapp, store, monkeypatch, confirmed):
    from atelier.app import Window

    profile = store.create_profile("Interface")
    batch = store.create_batch(profile, "Lot", {}, .5)
    job = store.new_job(profile, "export", {"batch": batch, "items": [], "outputs": []})
    store.update_job(job, state="paused")
    window = Window(store.root)
    decisions = iter([QDialog.DialogCode.Accepted, QDialog.DialogCode.Rejected])

    def choose_delete(dialog):
        dialog.action = "delete"
        return next(decisions)

    monkeypatch.setattr(TaskDialog, "exec", choose_delete)
    monkeypatch.setattr(QMessageBox, "question", lambda *a: QMessageBox.StandardButton.Yes if confirmed else QMessageBox.StandardButton.No)
    try:
        # Sorting only: no editing, cropping or prompt controls remain.
        for name in ("before_button", "filter_button", "retouch_button", "crop_button", "prompt_input", "sliders"):
            assert not hasattr(window, name), name
        window.resume_button.click()
        assert len(store.unfinished_jobs(profile)) == (0 if confirmed else 1)
        assert window.resume_button.text() == f"Gérer les tâches ({0 if confirmed else 1})"
        assert store.batch(batch)["name"] == "Lot"
    finally:
        window.close()


def test_library_from_another_schema_is_refused(store):
    with store.db:
        store.db.execute(f"PRAGMA user_version={SCHEMA_VERSION - 1}")
    with pytest.raises(RuntimeError, match="autre version"):
        Store(store.root)


def test_deleting_a_profile_erases_all_its_data_and_nothing_else(store):
    profiles = [store.create_profile(name) for name in ("Supprimé", "Conservé")]
    for profile in profiles:
        batch = store.create_batch(profile, "Lot", store.snapshot(profile, "test"), .5)
        store.save_photo(uid(), batch, "photo.jpg", {"embedding": [1.], "decision": "keep", "manual_decision": True})
        store.validate(batch, profile)
        reportage, group = uid(), uid()
        store.new_job(profile, "training", {
            "catalog": [{"id": reportage, "name": "R", "rush": ["a.jpg"], "kept": ["b.jpg"]}],
            "reference_catalog": [{"id": group, "name": "G", "paths": ["c.jpg"]}]})
        store.add_training(uid(), profile, reportage, "rush", "a.jpg", {})
        store.add_reference(profile, uid(), "empreinte", "c.jpg", {}, group=group, path="c.jpg")
        with store.db:
            store.db.execute("INSERT INTO quarantine(profile,path,original) VALUES(?,'x','x')", (profile,))
        (store.private_dir(profile, "batches", batch) / "photo.png").write_bytes(b"preview")
    tables = [row["name"] for row in store.rows("SELECT name FROM sqlite_master WHERE type='table'")]
    before = {table: len(store.rows(f"SELECT * FROM {table}")) for table in tables}
    assert all(count == 2 for count in before.values()), before
    store.delete_profile(profiles[0])
    assert {table: len(store.rows(f"SELECT * FROM {table}")) for table in tables} == dict.fromkeys(tables, 1)
    assert [p["id"] for p in store.profiles()] == [profiles[1]]
    assert [p.name for p in (store.root / "profiles").iterdir()] == [profiles[1]]


def test_batches_and_tasks_show_local_time(store):
    profile = store.create_profile("Dates")
    batch = store.create_batch(profile, "Lot", {}, .5)
    store.new_job(profile, "export", {"batch": batch})
    with store.db:
        store.db.execute("UPDATE batches SET created='2026-12-23 23:38:59'")
        store.db.execute("UPDATE jobs SET created='2026-12-23 23:38:59'")
    expected = datetime(2026, 12, 23, 23, 38, 59, tzinfo=UTC).astimezone().strftime("%d/%m/%Y %H:%M")
    assert store.batches(profile)[0]["created"] == expected
    assert store.unfinished_jobs(profile)[0]["created"] == expected
