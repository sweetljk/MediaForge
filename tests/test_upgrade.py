"""Behavioural acceptance tests for the portable 0.2 upgrade."""
import os
import sys
import time
from pathlib import Path

import pytest
from PIL import Image

from mediaforge.core.models import Job, JobStatus
from mediaforge.engines.process import run_process
from mediaforge.jobs.manager import JobManager
from mediaforge.services.history import HistoryStore
from mediaforge.services.settings import Settings
from mediaforge.services.tools import ToolRegistry


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIAFORGE_DATA_DIR", str(tmp_path / "data"))
    return Settings(output_dir=str(tmp_path))


def settle(manager):
    deadline = time.monotonic() + 20
    while manager.active_count and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not manager.active_count
    return manager.jobs()


@pytest.mark.parametrize("concurrency", [1, 2])
def test_batch_overwrite_never_replaces_other_input(settings, tmp_path, concurrency):
    settings.concurrency = concurrency
    settings.overwrite = "overwrite"
    manager = JobManager(settings, ToolRegistry(settings))
    png, jpg = tmp_path / "同名.png", tmp_path / "同名.jpg"
    Image.new("RGB", (24, 24), "red").save(png)
    Image.new("RGB", (48, 48), "blue").save(jpg)
    originals = [p.read_bytes() for p in (png, jpg)]
    try:
        manager.add_many(Job("image", [p], "jpeg", tmp_path, {"overwrite_confirmed": True}) for p in (png, jpg))
        manager.start()
        jobs = settle(manager)
        assert [p.read_bytes() for p in (png, jpg)] == originals
        assert len({j.output_paths[0] for j in jobs}) == 2
        for j, size in zip(jobs, (24, 48)):
            assert j.input_bytes == j.inputs[0].stat().st_size
            assert j.output_bytes == j.output_paths[0].stat().st_size
            with Image.open(j.output_paths[0]) as img:
                assert img.size == (size, size)
    finally:
        manager.shutdown(wait=True)


def test_recovery_after_crash_preserves_parameters_and_drops_overwrite(settings, tmp_path):
    src = tmp_path / "source.png"
    Image.new("RGB", (24, 24), "green").save(src)
    run_process([sys.executable, "-c", """
import os,sys
from pathlib import Path
from mediaforge.services.settings import Settings
from mediaforge.jobs.manager import JobManager
from mediaforge.core.models import Job
settings=Settings(overwrite='overwrite')
manager=JobManager(settings,None)
p=Path(sys.argv[1])
manager.add(Job('image',[p],'jpeg',p.parent,{'width':10,'overwrite_confirmed':True}))
os._exit(0)
""", str(src)], timeout=10)
    old = tmp_path / "source.jpg"
    old.write_bytes(b"do not replace")
    manager = JobManager(settings, ToolRegistry(settings))
    assert manager.restored_count == 1 and manager.active_count == 0
    assert manager.jobs()[0].params["overwrite"] == "rename"
    assert not manager.history.recover()
    manager.start()
    job = settle(manager)[0]
    assert job.status == JobStatus.COMPLETED
    assert old.read_bytes() == b"do not replace"
    with Image.open(job.output_paths[0]) as img:
        assert img.width == 10
    manager.shutdown(wait=True)
    assert not manager.history.recover()


def test_exit_and_explicit_cancel_have_different_recovery(settings, tmp_path, monkeypatch):
    import threading
    entered = threading.Event()
    def work(job, output, context):
        entered.set()
        context.cancel.wait(5)
        context.check_cancelled()
    monkeypatch.setattr("mediaforge.jobs.manager.converter_for", lambda *args: work)
    manager = JobManager(settings, None, isolate_native=False)
    src = tmp_path / "a.png"
    src.write_bytes(b"test")
    group = [Job("image", [src], "jpeg", tmp_path) for _ in range(4)]
    manager.add_many(group)
    manager.cancel(group[1].id)
    manager.remove(group[2].id)
    manager.start()
    assert entered.wait(5)
    manager.shutdown(wait=True)
    recovered = JobManager(settings, None)
    assert [j.id for j in recovered.jobs()] == [group[0].id, group[3].id]
    assert all(j.status == JobStatus.PENDING for j in recovered.jobs())
    assert [r["id"] for r in recovered.history.load()] == [group[1].id]
    recovered.shutdown(wait=True)


def test_history_queries_and_clear_leave_pending_files_intact(settings, tmp_path):
    history = HistoryStore()
    src = tmp_path / "文件_100%.png"
    src.write_bytes(b"unchanged")
    pending = Job("image", [src], "jpeg", tmp_path)
    history.enqueue([pending])
    history.release([pending.id])
    for i in range(6):
        job = Job("image", [src], "jpeg", tmp_path)
        job.transition(JobStatus.RUNNING)
        job.transition(JobStatus.FAILED if i == 0 else JobStatus.COMPLETED)
        history.record(job)
    rows, count, page = history.page("文件_100%", "completed", "image", 2, 2)
    assert (len(rows), count, page) == (1, 5, 2)
    assert history.page("JPeG", "failed")[1] == 1
    assert history.page("missing")[1] == 0
    assert history.stats() == {"completed": 5, "failed": 1}
    history.clear()
    assert not history.load() and src.read_bytes() == b"unchanged"
    assert history.recover()[0].id == pending.id


@pytest.mark.integration
def test_real_track_picker_thumbnail_and_batch_preflight(settings, tmp_path, qapp):
    from mediaforge.services.inspection import inspect_file
    from mediaforge.ui.params import ParamsDialog
    from mediaforge.converters.media import validate_batch
    from mediaforge.engines.ffmpeg import probe
    tools = ToolRegistry(settings)
    if not all(tools.get(k).available for k in ("ffmpeg", "ffprobe")):
        pytest.skip("FFmpeg not available")
    src = tmp_path / "双音轨.mp4"
    run_process([tools.require("ffmpeg"), "-v", "error", "-f", "lavfi", "-i", "color=c=blue:s=160x120:r=10",
                 "-f", "lavfi", "-i", "sine=frequency=440", "-f", "lavfi", "-i", "sine=frequency=660",
                 "-t", "0.5", "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "libx264",
                 "-c:a", "aac", "-metadata:s:a:1", "language=eng", str(src)], timeout=30)
    info = inspect_file(src, tools)
    assert info["thumbnail"].startswith(b"\x89PNG")
    tracks = [s for s in info["streams"] if s["codec_type"] == "audio"]
    dialog = ParamsDialog("video", {}, tools.encoders(), target="webm", tracks=tracks)
    fields = dialog.fields
    assert fields["video_codec"].findData("h264") == -1
    assert fields["audio_codec"].findData("aac") == -1
    fields["preset"].setCurrentIndex(fields["preset"].findData("mobile"))
    fields["audio_track"].setCurrentIndex(2)
    assert "eng" in fields["audio_track"].currentText()
    values = dialog.values()
    assert (values["video_codec"], values["audio_codec"], values["audio_track"]) == ("vp9", "opus", "1")
    job = Job("video", [src], "webm", tmp_path, values)
    bad = Job("video", [src], "webm", tmp_path, {"video_codec": "copy"})
    errors = validate_batch([job, bad], tools, {str(src): info})
    assert len(errors) == 1 and src.name in errors[0]
    manager = JobManager(settings, tools)
    manager.add(job)
    manager.start()
    result = settle(manager)[0]
    manager.shutdown(wait=True)
    assert result.status == JobStatus.COMPLETED, result.error
    streams = probe(result.output_paths[0], tools)["streams"]
    assert [s["codec_name"] for s in streams] == ["vp9", "opus"]
    assert streams[1]["tags"]["language"] == "eng"
    dialog.deleteLater()
