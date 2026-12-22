"""Cancel paths of the connection dialog.

Requests are cancelled right after being sent, so nothing has to answer them.
The dialog is never accepted: no connection settings are written.
"""

import json
import uuid

import pytest

from qgis.PyQt import QtCore, QtWidgets

from qgis_geonode import apiclient
from qgis_geonode.conf import ConnectionSettings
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
