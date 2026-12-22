"""Cancel and failure paths of the connection dialog.

Unless noted, requests are cancelled right after being sent, so nothing has to
answer them.
The dialog is never accepted: no connection settings are written.
"""

import json
import uuid

import pytest

from qgis.PyQt import QtCore, QtWidgets

from qgis_geonode import apiclient
from qgis_geonode.conf import ConnectionSettings, WfsVersion
from qgis_geonode.gui.connection_dialog import ConnectionDialog
from qgis_geonode.httpclient import NetworkResponse, RequestToPerform

BASE_URL = "http://127.0.0.1:9000"


@pytest.fixture(autouse=True)
def pristine_api_cache():
    apiclient.invalidate_api_cache()
    yield
    apiclient.invalidate_api_cache()


def _edit_dialog(qtbot) -> ConnectionDialog:
    dialog = ConnectionDialog(
        ConnectionSettings(
            id=uuid.uuid4(), name="test", base_url=BASE_URL, page_size=10
        )
    )
    qtbot.addWidget(dialog)
    return dialog


def _cache_as_supported() -> None:
    apiclient._ingest_probe_response(
        BASE_URL,
        NetworkResponse(
            request=RequestToPerform(url=QtCore.QUrl(f"{BASE_URL}/api/v2/")),
            http_status=200,
            body=json.dumps({"datasets": f"{BASE_URL}/api/v2/datasets/"}).encode(),
        ),
    )


def _ok_button(dialog: ConnectionDialog) -> QtWidgets.QPushButton:
    return dialog.buttonBox.button(QtWidgets.QDialogButtonBox.StandardButton.Ok)


def test_cancelling_the_connection_test_keeps_a_working_connection(
    qgis_application, qtbot
):
    _cache_as_supported()
    dialog = _edit_dialog(qtbot)
    original_text = dialog.connection_pb.text()

    dialog.test_connection()
    assert dialog.connection_pb.text() == "Cancel"
    with qtbot.waitSignal(dialog._test_connection_probe.finished, timeout=5000):
        dialog.connection_pb.click()

    assert apiclient.is_api_client_supported(BASE_URL)
    assert dialog.bar.currentItem() is None
    assert dialog.connection_pb.text() == original_text
    assert dialog.options_gb.isEnabled()
    assert _ok_button(dialog).isEnabled()


def test_wfs_version_detection_can_be_cancelled_from_its_button(
    qgis_application, qtbot
):
    _cache_as_supported()
    dialog = _edit_dialog(qtbot)
    original_text = dialog.detect_wfs_version_pb.text()

    dialog.detect_wfs_version()
    assert dialog.detect_wfs_version_pb.text() == "Cancel"
    assert dialog.detect_wfs_version_pb.isEnabled()
    assert not dialog.wfs_version_cb.isEnabled()
    assert not dialog.page_size_sb.isEnabled()
    with qtbot.waitSignal(dialog.discovery_task.finished, timeout=5000):
        dialog.detect_wfs_version_pb.click()

    assert dialog.detect_wfs_version_pb.text() == original_text
    assert dialog.wfs_version_cb.isEnabled()
    assert dialog.page_size_sb.isEnabled()


def test_opening_an_untested_connection_tests_it(qgis_application, qtbot):
    dialog = _edit_dialog(qtbot)
    probe = dialog._test_connection_probe
    assert probe is not None
    assert dialog.connection_pb.text() == "Cancel"
    with qtbot.waitSignal(probe.finished, timeout=5000):
        dialog.connection_pb.click()

    assert dialog._test_connection_probe is probe
    assert dialog.bar.currentItem() is None
    assert dialog.name_le.isEnabled()
    assert dialog.url_le.isEnabled()
    assert not _ok_button(dialog).isEnabled()


def test_opening_a_new_or_tested_connection_does_not_test_it(qgis_application, qtbot):
    new_dialog = ConnectionDialog()
    qtbot.addWidget(new_dialog)
    assert new_dialog._test_connection_probe is None

    _cache_as_supported()
    assert _edit_dialog(qtbot)._test_connection_probe is None


def _select_wfs_version(dialog: ConnectionDialog, version: WfsVersion) -> None:
    dialog.wfs_version_cb.setCurrentIndex(dialog.wfs_version_cb.findData(version))


def test_cancelling_wfs_version_detection_keeps_the_selected_version(
    qgis_application, qtbot
):
    _cache_as_supported()
    dialog = _edit_dialog(qtbot)
    _select_wfs_version(dialog, WfsVersion.V_2_0_0)

    dialog.detect_wfs_version()
    with qtbot.waitSignal(dialog.discovery_task.finished, timeout=5000):
        dialog.detect_wfs_version_pb.click()

    assert dialog.bar.currentItem() is None
    assert dialog.wfs_version_cb.currentData() is WfsVersion.V_2_0_0


def test_failed_wfs_version_detection_warns_and_resets_the_version(
    qgis_application, qtbot
):
    _cache_as_supported()
    dialog = _edit_dialog(qtbot)
    _select_wfs_version(dialog, WfsVersion.V_2_0_0)

    # the mock server has no /gs/ows
    dialog.detect_wfs_version()
    with qtbot.waitSignal(dialog.discovery_task.finished, timeout=5000):
        pass

    assert dialog.bar.currentItem().text() == "Unable to detect WFS version"
    assert dialog.wfs_version_cb.currentData() is WfsVersion.V_1_1_0
