"""End-to-end cancellation test for ``LayerUploaderTask``.

Phase 7 #3: drives a real ``LayerUploaderTask`` through the QGIS task
manager, points its POST at the mock ``/httpclient/slow`` endpoint, and
cancels mid-flight. Asserts that:

* ``task_done`` fires with ``False``,
* ``task.response`` carries a ``NetworkError`` with
  ``ErrorKind.CANCELLED``.

The CPU work (layer export, multipart assembly) is stubbed via a tiny
subclass — the point of this test is the cancel propagation through the
nested ``QEventLoop`` in ``run()`` to the in-flight ``Request``, not the
shapefile-export pipeline.
"""

import uuid

import pytest
import qgis.core
from qgis.PyQt import QtCore, QtNetwork, sip

from qgis_geonode.httpclient import ErrorKind, NetworkResponse
from qgis_geonode.tasks.tasks import LayerUploaderTask


MOCK_BASE = "http://127.0.0.1:9000"


class _StubbedUploaderTask(LayerUploaderTask):
    """Skip the layer-export / multipart-build CPU work.

    The cancel test only cares about the network leg of ``run()``: dispatch
    a Request, wait inside the nested event loop, and observe that
    ``cancel()`` propagates to the in-flight reply. We override the file-
    touching helpers so the test doesn't need a real shapefile fixture.
    """

    def _is_layer_uploadable(self) -> bool:
        # Tell run() to skip _export_layer_to_temp_dir; source_path is
        # constructed from the layer URI but never read by our stubbed
        # _prepare_multipart.
        return True

    def _export_layer_style(self):
        return None, "skipped in test"

    def _prepare_multipart(self, source_path, sld_path=None):
        multipart = QtNetwork.QHttpMultiPart(
            QtNetwork.QHttpMultiPart.ContentType.FormDataType
        )
        part = QtNetwork.QHttpPart()
        part.setHeader(
            QtNetwork.QNetworkRequest.KnownHeaders.ContentDispositionHeader,
            'form-data; name="probe"',
        )
        part.setBody(b"x")
        multipart.append(part)
        return multipart


def test_layer_uploader_task_cancellation(
    qgis_application, mock_geonode_server, qtbot, qtlog
):
    # An in-memory layer is enough — the stubbed methods above never
    # actually export it. We only need a valid QgsMapLayer to satisfy the
    # constructor and the layer.dataProvider().dataSourceUri() read inside
    # run().
    layer = qgis.core.QgsVectorLayer(
        "Point?crs=EPSG:4326", "cancel-test-layer", "memory"
    )
    assert layer.isValid()

    upload_url = QtCore.QUrl(f"{MOCK_BASE}/httpclient/slow")
    task = _StubbedUploaderTask(
        layer=layer,
        upload_url=upload_url,
        allow_public_access=False,
        authcfg="",
        network_task_timeout=10000,
    )

    # /httpclient/slow sleeps 2s; firing cancel() at ~500ms lands well
    # inside the network wait, after the worker thread has reached
    # loop.exec_() but before the response arrives.
    QtCore.QTimer.singleShot(500, task.cancel)

    qgis.core.QgsApplication.taskManager().addTask(task)

    with qtbot.waitSignal(task.task_done, timeout=10000) as blocker:
        pass

    (result,) = blocker.args
    assert result is False, "task_done(result) should be False on cancel"
    assert task.response is not None, "response should be populated even on cancel"
    assert task.response.error is not None
    assert task.response.error.kind == ErrorKind.CANCELLED
    # the reply belongs to the worker thread and must be aborted from there
    assert not [r.message for r in qtlog.records if "another thread" in r.message]


def _polling_task(task_class=_StubbedUploaderTask, status_path="executionrequest"):
    layer = qgis.core.QgsVectorLayer("Point?crs=EPSG:4326", "poll-test-layer", "memory")
    assert layer.isValid()
    return task_class(
        layer=layer,
        upload_url=QtCore.QUrl(f"{MOCK_BASE}/api/v2/uploads/upload"),
        allow_public_access=False,
        authcfg="",
        network_task_timeout=10000,
        execution_request_url_template=(
            f"{MOCK_BASE}/api/v2/{status_path}/{{execution_id}}"
        ),
    )


def test_layer_uploader_task_cancellation_while_polling(
    qgis_application, mock_geonode_server, qtbot
):
    task = _polling_task()
    with qtbot.waitSignal(task.upload_received, timeout=10000):
        qgis.core.QgsApplication.taskManager().addTask(task)
    # the first poll is answered at once: by now the task waits for the next one
    qtbot.wait(500)
    # shorter than the poll interval: the cancel must interrupt the wait
    with qtbot.waitSignal(task.task_done, timeout=1500) as blocker:
        task.cancel()

    (result,) = blocker.args
    assert result is False
    assert task.response.error is not None
    assert task.response.error.kind == ErrorKind.CANCELLED


class _CancelledAfterPollTask(_StubbedUploaderTask):
    """The cancel lands just as a poll is answered."""

    def _dispatch_request_blocking(self, request):
        self.response = NetworkResponse(
            request=request,
            http_status=200,
            body=b'{"request": {"status": "running"}}',
        )
        qgis.core.QgsTask.cancel(self)


def test_poll_answered_while_cancelling_is_reported_as_cancelled(qgis_application):
    task = _polling_task(_CancelledAfterPollTask)

    response = task._poll_execution_status("x")

    assert response.error is not None
    assert response.error.kind == ErrorKind.CANCELLED


def _shapefile_uploader_task(shp_path):
    layer = qgis.core.QgsVectorLayer(str(shp_path), "roads", "ogr")
    assert layer.isValid()
    return LayerUploaderTask(
        layer=layer,
        upload_url=QtCore.QUrl(f"{MOCK_BASE}/api/v2/uploads/upload"),
        allow_public_access=False,
        authcfg="",
        network_task_timeout=10000,
    )


def test_shapefile_missing_a_sidecar_is_not_uploadable_as_is(
    qgis_application, tmp_path
):
    shp_path = tmp_path / "roads.shp"
    options = qgis.core.QgsVectorFileWriter.SaveVectorOptions()
    options.driverName = "ESRI Shapefile"
    qgis.core.QgsVectorFileWriter.writeAsVectorFormatV3(
        qgis.core.QgsVectorLayer("Point?crs=EPSG:4326", "roads", "memory"),
        str(shp_path),
        qgis.core.QgsCoordinateTransformContext(),
        options,
    )
    prj_path = shp_path.with_suffix(".prj")
    # not written where the PROJ database is unavailable
    prj_path.touch()
    assert _shapefile_uploader_task(shp_path)._is_layer_uploadable()

    prj_path.unlink()

    assert not _shapefile_uploader_task(shp_path)._is_layer_uploadable()


class _FileUploaderTask(_StubbedUploaderTask):
    """Upload a real file and record whether it was released in time."""

    def __init__(self, file_path, **kwargs):
        super().__init__(**kwargs)
        self.file_path = file_path
        self.file = None
        self.released_before_finished = None

    def _prepare_multipart(self, source_path, sld_path=None):
        multipart = super()._prepare_multipart(source_path, sld_path=sld_path)
        self.file = QtCore.QFile(str(self.file_path), multipart)
        assert self.file.open(QtCore.QIODevice.OpenModeFlag.ReadOnly)
        part = QtNetwork.QHttpPart()
        part.setHeader(
            QtNetwork.QNetworkRequest.KnownHeaders.ContentDispositionHeader,
            'form-data; name="base_file"; filename="data.bin"',
        )
        part.setBodyDevice(self.file)
        multipart.append(part)
        return multipart

    def finished(self, result):
        self.released_before_finished = sip.isdeleted(self.file)
        super().finished(result)


def test_upload_files_are_released_before_the_task_finishes(
    qgis_application, mock_geonode_server, qtbot, tmp_path
):
    file_path = tmp_path / "data.bin"
    file_path.write_bytes(b"x" * 1024)
    layer = qgis.core.QgsVectorLayer("Point?crs=EPSG:4326", "file-test-layer", "memory")
    task = _FileUploaderTask(
        file_path,
        layer=layer,
        upload_url=QtCore.QUrl(f"{MOCK_BASE}/httpclient/status/400"),
        allow_public_access=False,
        authcfg="",
        network_task_timeout=10000,
    )

    with qtbot.waitSignal(task.task_done, timeout=10000) as blocker:
        qgis.core.QgsApplication.taskManager().addTask(task)

    assert blocker.args == [False]
    assert task.response.error.http_status == 400
    # finished() removes the temp dir, which fails on Windows for an open file
    assert task.released_before_finished


class _FastPollingTask(_StubbedUploaderTask):
    _POLL_INTERVAL_MS = 10


def test_failed_status_polls_are_tolerated(
    qgis_application, mock_geonode_server, qtbot
):
    failures = _FastPollingTask._POLL_MAX_CONSECUTIVE_FAILURES - 1
    # the mock counts polls per run id
    task = _polling_task(
        _FastPollingTask,
        status_path=f"executionrequest/flaky/{failures}/{uuid.uuid4().hex}",
    )

    with qtbot.waitSignal(task.task_done, timeout=10000) as blocker:
        qgis.core.QgsApplication.taskManager().addTask(task)

    assert blocker.args == [True]
    assert task.response.ok


def test_upload_fails_after_too_many_failed_status_polls(
    qgis_application, mock_geonode_server, qtbot
):
    failures = _FastPollingTask._POLL_MAX_CONSECUTIVE_FAILURES
    task = _polling_task(
        _FastPollingTask,
        status_path=f"executionrequest/flaky/{failures}/{uuid.uuid4().hex}",
    )

    with qtbot.waitSignal(task.task_done, timeout=10000) as blocker:
        qgis.core.QgsApplication.taskManager().addTask(task)

    assert blocker.args == [False]
    assert task.response.error.http_status == 503


class _CancelledAfterFailedPollTask(_StubbedUploaderTask):
    """The cancel lands while waiting to retry a failed poll."""

    def _dispatch_request_blocking(self, request):
        self.response = LayerUploaderTask._synthesise_error_response(
            request.url, "poll failed"
        )

    def _sleep_between_polls(self):
        qgis.core.QgsTask.cancel(self)


def test_cancel_after_a_failed_poll_is_reported_as_cancelled(qgis_application):
    task = _polling_task(_CancelledAfterFailedPollTask)

    response = task._poll_execution_status("x")

    assert response.error.kind == ErrorKind.CANCELLED
