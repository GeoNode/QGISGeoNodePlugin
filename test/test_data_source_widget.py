"""Connection probing in ``GeonodeDataSourceWidget``.

``probe_api_client`` is replaced by a fake that answers after a set delay, so
the tests count probes without touching the network. Connections are saved in
a test-only settings group.
"""

import json
import sys
import types
import typing
import uuid
from unittest import mock

import pytest
import qgis.core
import qgis.gui
from qgis.PyQt import QtCore, QtWidgets

from qgis_geonode import apiclient, conf
from qgis_geonode.httpclient import (
    ErrorKind,
    NetworkError,
    NetworkResponse,
    RequestToPerform,
)

# generated file, absent from a source checkout
sys.modules.setdefault(
    "qgis_geonode.resources", types.ModuleType("qgis_geonode.resources")
)

SETTINGS_GROUP = "qgis_geonode_test_data_source_widget"

GEONODE_4_ROOT = {"datasets": "", "resources": ""}
GEONODE_3_ROOT = {"layers": "", "resources": ""}
UNREACHABLE = None

URL_A = "http://a.example"
URL_B = "http://b.example"


class _FakeProbe(QtCore.QObject):
    """Stands in for the ``Request`` returned by ``probe_api_client``."""

    finished = QtCore.pyqtSignal(object)

    def __init__(
        self,
        base_url: str,
        api_root: typing.Optional[typing.Dict],
        delay_ms: int,
        parent: typing.Optional[QtCore.QObject] = None,
    ):
        super().__init__(parent)
        self._base_url = base_url
        self._api_root = api_root
        self._completed = False
        self._timer = QtCore.QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._answer)
        self._timer.start(delay_ms)

    def cancel(self) -> None:
        self._finish(error_kind=ErrorKind.CANCELLED)

    def _answer(self) -> None:
        if self._api_root is None:
            self._finish(error_kind=ErrorKind.TRANSPORT)
        else:
            self._finish(body=json.dumps(self._api_root).encode())

    def _finish(
        self, body: bytes = b"", error_kind: typing.Optional[ErrorKind] = None
    ) -> None:
        if self._completed:
            return
        self._completed = True
        self._timer.stop()
        url = f"{self._base_url}/api/v2/"
        error = None
        if error_kind is not None:
            error = NetworkError(kind=error_kind, url=url, message="fake")
        response = NetworkResponse(
            request=RequestToPerform(url=QtCore.QUrl(url)),
            http_status=200 if error is None else None,
            body=body,
            error=error,
        )
        apiclient._ingest_probe_response(self._base_url, response)
        self.finished.emit(response)


class _FakeServers:
    """What each base url answers on ``/api/v2/``, and which urls got probed."""

    def __init__(self):
        self.probed: typing.List[str] = []
        self._answers: typing.Dict[str, typing.Tuple[typing.Optional[dict], int]] = {}

    def serve(
        self, base_url: str, api_root: typing.Optional[typing.Dict], delay_ms: int = 0
    ) -> None:
        self._answers[base_url] = (api_root, delay_ms)

    def probe_api_client(
        self, base_url, auth_config=None, timeout_ms=5000, parent=None
    ) -> _FakeProbe:
        self.probed.append(base_url)
        api_root, delay_ms = self._answers[base_url]
        return _FakeProbe(base_url, api_root, delay_ms, parent=parent)


def _add_connection(name: str, base_url: str, current: bool = False) -> None:
    connection = conf.ConnectionSettings(
        id=uuid.uuid4(), name=name, base_url=base_url, page_size=10
    )
    conf.settings_manager.save_connection_settings(connection)
    if current:
        conf.settings_manager.set_current_connection(connection.id)


@pytest.fixture
def widget_module(qgis_application, monkeypatch):
    # imported here: loading the widget's .ui file needs a running QgsApplication
    from qgis_geonode.gui import geonode_data_source_widget

    map_canvas = qgis.gui.QgsMapCanvas()
    monkeypatch.setattr(
        geonode_data_source_widget,
        "iface",
        mock.Mock(**{"mapCanvas.return_value": map_canvas}),
    )
    return geonode_data_source_widget


@pytest.fixture
def servers(widget_module, monkeypatch):
    # keep the developer's saved connections out of reach
    monkeypatch.setattr(conf.settings_manager, "BASE_GROUP_NAME", SETTINGS_GROUP)
    qgis.core.QgsSettings().remove(SETTINGS_GROUP)
    apiclient.invalidate_api_cache()
    fake_servers = _FakeServers()
    monkeypatch.setattr(
        widget_module, "probe_api_client", fake_servers.probe_api_client
    )
    yield fake_servers
    apiclient.invalidate_api_cache()
    qgis.core.QgsSettings().remove(SETTINGS_GROUP)


@pytest.fixture
def make_widget(widget_module, servers):
    # the widget looks for the data source manager's stack in its parent
    parent = QtWidgets.QWidget()
    stack = QtWidgets.QStackedWidget(parent)
    stack.setObjectName("mOptionsStackedWidget")

    def factory():
        return widget_module.GeonodeDataSourceWidget(
            parent,
            QtCore.Qt.WindowType.Widget,
            qgis.core.QgsProviderRegistry.WidgetMode.Embedded,
        )

    yield factory
    # destroy the widget now, together with any probe still pending
    parent.deleteLater()
    QtCore.QCoreApplication.sendPostedEvents(parent, QtCore.QEvent.Type.DeferredDelete)


@pytest.mark.parametrize(
    "api_root",
    [
        pytest.param(UNREACHABLE, id="unreachable"),
        pytest.param(GEONODE_3_ROOT, id="geonode-3"),
    ],
)
def test_unusable_connection_is_probed_once(servers, make_widget, qtbot, api_root):
    servers.serve(URL_A, api_root)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    qtbot.wait(200)
    assert servers.probed == [URL_A]
    assert widget.api_client is None


def test_valid_connection_is_activated_after_one_probe(servers, make_widget, qtbot):
    servers.serve(URL_A, GEONODE_4_ROOT)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    qtbot.wait(200)
    assert servers.probed == [URL_A]
    assert widget.api_client.base_url == URL_A
    assert widget.search_btn.isEnabled()


def test_cancelling_the_connection_check_ends_it(servers, make_widget, qtbot):
    servers.serve(URL_A, GEONODE_4_ROOT, delay_ms=60000)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    widget.discovery_task.cancel()
    qtbot.wait(200)
    assert servers.probed == [URL_A]
    assert widget.api_client is None


def test_search_on_unusable_connection_probes_once(
    servers, make_widget, widget_module, qtbot
):
    servers.serve(URL_A, UNREACHABLE)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    qtbot.wait(100)
    messages = []
    widget.search_finished.connect(messages.append)
    widget.search_geonode()
    qtbot.wait(200)
    assert servers.probed == [URL_A, URL_A]
    assert messages == [widget_module._INVALID_CONNECTION_MESSAGE]


def test_only_the_current_connection_is_activated(servers, make_widget, qtbot):
    # "a" is listed first and answers after "b"
    servers.serve(URL_A, GEONODE_4_ROOT, delay_ms=100)
    servers.serve(URL_B, GEONODE_4_ROOT)
    _add_connection("a", URL_A)
    _add_connection("b", URL_B, current=True)
    widget = make_widget()
    qtbot.wait(300)
    assert widget.connections_cmb.currentText() == "b"
    assert widget.api_client.base_url == URL_B
    assert servers.probed == [URL_B]


def test_probe_of_a_connection_left_meanwhile_is_ignored(servers, make_widget, qtbot):
    servers.serve(URL_A, GEONODE_4_ROOT)
    servers.serve(URL_B, GEONODE_4_ROOT, delay_ms=100)
    _add_connection("a", URL_A, current=True)
    _add_connection("b", URL_B)
    widget = make_widget()
    qtbot.wait(50)
    # over to "b", then back to "a" while "b" is still being checked
    widget.connections_cmb.setCurrentIndex(1)
    widget.connections_cmb.setCurrentIndex(0)
    qtbot.wait(300)
    assert servers.probed == [URL_A, URL_B]
    assert widget.connections_cmb.currentText() == "a"
    assert widget.api_client.base_url == URL_A


def test_finished_probe_is_deleted(servers, make_widget, qtbot):
    servers.serve(URL_A, GEONODE_4_ROOT)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    assert len(widget.findChildren(_FakeProbe)) == 1
    qtbot.wait(100)
    assert widget.findChildren(_FakeProbe) == []


def _search_buttons_enabled(widget) -> typing.List[bool]:
    buttons = (widget.search_btn, widget.previous_btn, widget.next_btn)
    return [button.isEnabled() for button in buttons]


@pytest.mark.parametrize(
    "api_root",
    [
        pytest.param(UNREACHABLE, id="unreachable"),
        pytest.param(GEONODE_3_ROOT, id="geonode-3"),
    ],
)
def test_search_buttons_are_disabled_on_unusable_connection(
    servers, make_widget, qtbot, api_root
):
    servers.serve(URL_A, api_root)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    qtbot.wait(100)
    assert _search_buttons_enabled(widget) == [False, False, False]
    # the end of a search enables the search controls again
    widget.search_geonode()
    qtbot.wait(100)
    assert _search_buttons_enabled(widget) == [False, False, False]


_VECTOR = apiclient.models.GeonodeResourceType.VECTOR_LAYER


@pytest.mark.parametrize(
    "layer_types, expected",
    [
        pytest.param([_VECTOR], True, id="vector"),
        pytest.param([], False, id="no-resource-type"),
    ],
)
def test_search_buttons_after_activating_a_valid_connection(
    servers, make_widget, qtbot, layer_types, expected
):
    conf.settings_manager.store_current_search_filters(
        apiclient.models.GeonodeApiSearchFilters(layer_types=layer_types)
    )
    servers.serve(URL_A, GEONODE_4_ROOT)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    qtbot.wait(100)
    assert widget.api_client is not None
    # one page: nowhere to go with Previous and Next
    assert _search_buttons_enabled(widget) == [expected, False, False]


def test_search_requests_the_first_page(servers, make_widget, qtbot, monkeypatch):
    servers.serve(URL_A, GEONODE_4_ROOT)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    qtbot.wait(100)
    requested = []
    monkeypatch.setattr(
        widget.api_client,
        "get_dataset_list",
        lambda search_filters: requested.append(search_filters.page),
    )
    third_of_five = apiclient.models.GeonodePaginationInfo(
        total_records=50, current_page=3, page_size=10
    )
    for button in (widget.next_btn, widget.previous_btn, widget.search_btn):
        # the answer to the previous search
        widget.handle_dataset_list([], third_of_five)
        button.click()
    assert requested == [4, 2, 1]


@pytest.mark.parametrize(
    "api_root",
    [
        pytest.param(UNREACHABLE, id="unreachable"),
        pytest.param(GEONODE_3_ROOT, id="geonode-3"),
    ],
)
def test_sorting_and_pagination_are_disabled_on_unusable_connection(
    servers, make_widget, qtbot, api_root
):
    servers.serve(URL_A, api_root)
    servers.serve(URL_B, GEONODE_4_ROOT)
    _add_connection("a", URL_A, current=True)
    _add_connection("b", URL_B)
    widget = make_widget()
    controls = (
        widget.sort_field_cmb,
        widget.reverse_order_chb,
        widget.pagination_info_la,
    )
    for index, expected in ((0, False), (1, True), (0, False)):
        widget.connections_cmb.setCurrentIndex(index)
        qtbot.wait(100)
        assert [control.isEnabled() for control in controls] == [expected] * 3


def test_enter_in_title_does_not_search_during_the_connection_check(
    servers, make_widget, qtbot, monkeypatch
):
    servers.serve(URL_A, GEONODE_4_ROOT, delay_ms=200)
    _add_connection("a", URL_A, current=True)
    widget = make_widget()
    searches = []
    widget.search_started.connect(lambda: searches.append(True))
    check = widget.discovery_task
    qtbot.keyClick(widget.title_le, QtCore.Qt.Key.Key_Return)
    assert searches == []
    assert servers.probed == [URL_A]
    assert widget.discovery_task is check
    assert widget.message_bar.currentItem().text() == "Checking connection..."
    qtbot.wait(300)
    # the check is over: Enter searches
    monkeypatch.setattr(widget.api_client, "get_dataset_list", mock.Mock())
    qtbot.keyClick(widget.title_le, QtCore.Qt.Key.Key_Return)
    assert searches == [True]


@pytest.mark.parametrize("service, hinted", [("OGC_WCS", True), ("OGC_WFS", False)])
def test_failed_wcs_load_mentions_the_supported_versions(
    widget_module, service, hinted
):
    from qgis_geonode.apiclient import models
    from qgis_geonode.gui.search_result_widget import SearchResultWidget

    result_widget = mock.Mock(
        dataset_loader_task=mock.Mock(
            service_type=models.GeonodeService[service], layer=None
        )
    )
    SearchResultWidget.handle_loading_error(result_widget)
    message = result_widget.data_source_widget.show_message.call_args.args[0]
    assert ("limitation of QGIS" in message) is hinted
