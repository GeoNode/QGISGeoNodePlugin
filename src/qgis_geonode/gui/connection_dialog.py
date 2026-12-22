import os
import re
import typing
import uuid

import qgis.core
from qgis.gui import QgsMessageBar
from qgis.PyQt import (
    QtWidgets,
    QtCore,
    QtGui,
    QtXml,
)
from qgis.PyQt.uic import loadUiType

from .. import apiclient, utils
from ..apiclient.base import BaseGeonodeClient
from ..apiclient import (
    ApiSupport,
    api_client_support,
    api_support_check,
    is_api_client_supported,
)
from ..conf import ConnectionSettings, WfsVersion, settings_manager, plugin_metadata
from ..httpclient import ErrorKind, Request, NetworkResponse, RequestToPerform
from ..utils import tr
from packaging import version as packaging_version


DialogUi, _ = loadUiType(
    os.path.join(os.path.dirname(__file__), "../ui/connection_dialog.ui")
)


class ConnectionDialog(QtWidgets.QDialog, DialogUi):
    name_le: QtWidgets.QLineEdit
    url_le: QtWidgets.QLineEdit
    authcfg_acs: qgis.gui.QgsAuthConfigSelect
    page_size_sb: QtWidgets.QSpinBox
    wfs_version_cb: QtWidgets.QComboBox
    detect_wfs_version_pb: QtWidgets.QPushButton
    network_timeout_sb: QtWidgets.QSpinBox
    connection_pb: QtWidgets.QPushButton
    buttonBox: QtWidgets.QDialogButtonBox
    options_gb: QtWidgets.QGroupBox
    bar: qgis.gui.QgsMessageBar
    detected_version_gb: qgis.gui.QgsCollapsibleGroupBox
    detected_version_le: QtWidgets.QLineEdit
    detected_capabilities_lw: QtWidgets.QListWidget

    connection_id: uuid.UUID
    discovery_task: typing.Optional[Request]
    _test_connection_probe: typing.Optional[Request]
    geonode_client: BaseGeonodeClient = None

    def __init__(self, connection_settings: typing.Optional[ConnectionSettings] = None):
        super().__init__()
        self.setupUi(self)
        # ``connection_pb`` and ``detect_wfs_version_pb`` are intentionally
        # absent here — they get flipped to a "Cancel" affordance instead of
        # disabled while their respective probes are in flight (see
        # ``_set_button_to_cancel`` / ``_restore_button``).
        self._widgets_to_toggle_during_connection_test = [
            self.buttonBox,
            self.authcfg_acs,
            self.options_gb,
            self.page_size_sb,
            self.wfs_version_cb,
            self.connection_details,
            self.detected_version_gb,
        ]
        self._original_button_texts = {}
        self.bar = QgsMessageBar()
        self.bar.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Fixed
        )
        self.layout().insertWidget(
            0, self.bar, alignment=QtCore.Qt.AlignmentFlag.AlignTop
        )
        self.discovery_task = None
        self._test_connection_probe = None
        self._populate_wfs_version_combobox()
        if connection_settings is not None:
            self.connection_id = connection_settings.id
            self.name_le.setText(connection_settings.name)
            self.url_le.setText(connection_settings.base_url)
            self.authcfg_acs.setConfigId(connection_settings.auth_config)
            self.page_size_sb.setValue(connection_settings.page_size)
            wfs_version_index = self.wfs_version_cb.findData(
                connection_settings.wfs_version
            )
            self.wfs_version_cb.setCurrentIndex(wfs_version_index)

            self.detected_version_gb.setEnabled(False)
            self.buttonBox.button(
                QtWidgets.QDialogButtonBox.StandardButton.Ok
            ).setEnabled(False)

        else:
            self.connection_id = uuid.uuid4()
        self.update_connection_details()
        # self.buttonBox.button(QtWidgets.QDialogButtonBox.StandardButton.Ok).setEnabled(False)
        ok_signals = [
            self.name_le.textChanged,
            self.url_le.textChanged,
        ]
        for signal in ok_signals:
            signal.connect(self.update_ok_buttons)
        self.detect_wfs_version_pb.clicked.connect(self.detect_wfs_version)
        self.connection_pb.clicked.connect(self.test_connection)
        self._original_button_texts = {
            self.connection_pb: self.connection_pb.text(),
            self.detect_wfs_version_pb: self.detect_wfs_version_pb.text(),
        }
        # disallow names that have a slash since that is not compatible with how we
        # are storing plugin state in QgsSettings
        self.name_le.setValidator(
            QtGui.QRegularExpressionValidator(
                QtCore.QRegularExpression("[^\\/]+"), self.name_le
            )
        )

        # Plugin's docs open through the help button
        self.buttonBox.button(
            QtWidgets.QDialogButtonBox.StandardButton.Help
        ).clicked.connect(
            lambda: QtGui.QDesktopServices.openUrl(
                QtCore.QUrl(plugin_metadata.get("homepage"))
            )
        )
        self.update_ok_buttons()
        # OK stays disabled until the connection has been tested
        if (
            connection_settings is not None
            and self.connection_pb.isEnabled()
            and not is_api_client_supported(connection_settings.base_url)
        ):
            self.test_connection()

    def validate_geonode_url(self):

        inserted_url = QtCore.QUrl(self.url_le.text().strip().rstrip("#/"))

        if inserted_url.isValid() == False:
            return False
        elif inserted_url.path() != "":
            return False
        else:
            return True

    def _populate_wfs_version_combobox(self):
        self.wfs_version_cb.clear()
        for name, member in WfsVersion.__members__.items():
            self.wfs_version_cb.addItem(member.value, member)
        v_1_1_0_index = self.wfs_version_cb.findData(WfsVersion.V_1_1_0)
        self.wfs_version_cb.setCurrentIndex(v_1_1_0_index)

    def _set_button_to_cancel(
        self,
        button: QtWidgets.QAbstractButton,
        cancel_callback: typing.Callable[[], None],
    ) -> None:
        """Flip *button* into a cancel affordance for the duration of a probe.

        Disconnects the original click handler, rebinds the click to the
        provided cancel callable, and re-labels the button to ``Cancel``.
        Pair every call with :meth:`_restore_button` from the matching
        completion handler.
        """
        try:
            button.clicked.disconnect()
        except TypeError:
            pass
        button.clicked.connect(cancel_callback)
        button.setText(tr("Cancel"))
        button.setEnabled(True)

    def _restore_button(
        self,
        button: QtWidgets.QAbstractButton,
        original_handler: typing.Callable[[], None],
    ) -> None:
        try:
            button.clicked.disconnect()
        except TypeError:
            pass
        button.clicked.connect(original_handler)
        original_text = self._original_button_texts.get(button)
        if original_text is not None:
            button.setText(original_text)

    def detect_wfs_version(self):
        for widget in self._widgets_to_toggle_during_connection_test:
            widget.setEnabled(False)
        # the group holds the button that becomes "Cancel"
        self.options_gb.setEnabled(True)
        current_settings = self.get_connection_settings()
        query = QtCore.QUrlQuery()
        query.addQueryItem("service", "WFS")
        query.addQueryItem("request", "GetCapabilities")
        url = QtCore.QUrl(f"{current_settings.base_url}/gs/ows")
        url.setQuery(query)
        self.discovery_task = Request(parent=self)
        self.discovery_task.finished.connect(self.handle_wfs_version_detection_test)
        utils.show_message(
            self.bar,
            tr("Detecting WFS version..."),
            add_loading_widget=True,
            cancel_callback=self.discovery_task.cancel,
        )
        self._set_button_to_cancel(
            self.detect_wfs_version_pb, self.discovery_task.cancel
        )
        self.discovery_task.send(
            RequestToPerform(url=url),
            authcfg=current_settings.auth_config,
            timeout_ms=current_settings.network_requests_timeout,
        )

    def get_connection_settings(self) -> ConnectionSettings:
        return ConnectionSettings(
            id=self.connection_id,
            name=self.name_le.text().strip(),
            base_url=self.url_le.text().strip().rstrip("#/"),
            auth_config=self.authcfg_acs.configId(),
            page_size=self.page_size_sb.value(),
            wfs_version=self.wfs_version_cb.currentData(),
        )

    def test_connection(self):
        for widget in self._widgets_to_toggle_during_connection_test:
            widget.setEnabled(False)

        current_settings = self.get_connection_settings()
        self._test_connection_probe = apiclient.probe_api_client(
            current_settings.base_url,
            auth_config=current_settings.auth_config,
            timeout_ms=current_settings.network_requests_timeout,
            parent=self,
        )
        utils.show_message(
            self.bar,
            tr("Testing connection..."),
            add_loading_widget=True,
            cancel_callback=self._test_connection_probe.cancel,
        )
        self._set_button_to_cancel(
            self.connection_pb, self._test_connection_probe.cancel
        )
        # probe_api_client populates the cache from its own finished slot
        # before this one runs, so api_client_support reflects the probe
        # outcome.
        self._test_connection_probe.finished.connect(
            lambda response, url=current_settings.base_url: self.handle_discovery_test(
                api_client_support(url),
                cancelled=response.error is not None
                and response.error.kind is ErrorKind.CANCELLED,
            )
        )

    def handle_discovery_test(self, support: ApiSupport, cancelled: bool = False):
        self._restore_button(self.connection_pb, self.test_connection)
        self.enable_post_test_connection_buttons()
        if cancelled:
            self.bar.clearWidgets()
            self.update_connection_details()
            return

        if support is ApiSupport.SUPPORTED:
            message = "Connection is valid"
            level = qgis.core.Qgis.Info
        elif support is ApiSupport.UNSUPPORTED:
            message = api_support_check().unsupported_message()
            level = qgis.core.Qgis.Critical
        else:
            message = "This GeoNode instance does not support the API client."
            level = qgis.core.Qgis.Critical

        utils.show_message(self.bar, message, level)
        self.update_connection_details()

    def handle_wfs_version_detection_test(self, response: NetworkResponse):
        self._restore_button(self.detect_wfs_version_pb, self.detect_wfs_version)
        self.enable_post_test_connection_buttons()
        if response.error is not None and response.error.kind is ErrorKind.CANCELLED:
            self.bar.clearWidgets()
            return
        # TODO: set the default to WfsVersion.AUTO when this QGIS issue has been resolved:
        #
        # https://github.com/qgis/QGIS/issues/47254
        #
        default_version = WfsVersion.V_1_1_0
        version = default_version
        if response.ok:
            raw_response = QtCore.QByteArray(response.body)
            detected_versions = _get_wfs_declared_versions(raw_response)
            preference_order = [
                "1.1.0",
                "2.0.0",
                "1.0.0",
            ]
            for preference in preference_order:
                if preference in detected_versions:
                    version = WfsVersion(preference)
                    break
            else:
                version = default_version
            self.bar.clearWidgets()
        else:
            utils.show_message(
                self.bar,
                tr("Unable to detect WFS version"),
                level=qgis.core.Qgis.Warning,
            )
        index = self.wfs_version_cb.findData(version)
        self.wfs_version_cb.setCurrentIndex(index)

    def update_connection_details(self):
        # Determine if API is reachable
        api_supported = is_api_client_supported(self.url_le.text().strip().rstrip("#/"))

        self.detected_capabilities_lw.clear()
        self.detected_version_le.clear()

        if api_supported:
            # Enable the detected_version group box and OK button
            self.detected_version_gb.setEnabled(True)
            self.buttonBox.button(
                QtWidgets.QDialogButtonBox.StandardButton.Ok
            ).setEnabled(True)

            current_settings = self.get_connection_settings()
            client: BaseGeonodeClient = apiclient.get_geonode_client(current_settings)

            # No version stored; just show "v2 API available"
            self.detected_version_le.setText("API v2 available")

            # Show capabilities from client
            self.detected_capabilities_lw.insertItems(
                0, [cap.name for cap in client.capabilities]
            )
        else:
            self.detected_version_gb.setEnabled(False)
            self.buttonBox.button(
                QtWidgets.QDialogButtonBox.StandardButton.Ok
            ).setEnabled(False)

    def enable_post_test_connection_buttons(self):
        for widget in self._widgets_to_toggle_during_connection_test:
            try:
                widget.setEnabled(True)
            except RuntimeError:
                pass
        self.update_ok_buttons()

    def accept(self):
        connection_settings = self.get_connection_settings()
        name_pattern = re.compile(
            rf"^{connection_settings.name}$|^{connection_settings.name}(\(\d+\))$"
        )
        duplicate_names = []
        for connection_conf in settings_manager.list_connections():
            if connection_conf.id == connection_settings.id:
                continue  # we don't want to compare against ourselves
            if name_pattern.search(connection_conf.name) is not None:
                duplicate_names.append(connection_conf.name)
        if len(duplicate_names) > 0:
            connection_settings.name = (
                f"{connection_settings.name}({len(duplicate_names)})"
            )
        settings_manager.save_connection_settings(connection_settings)
        settings_manager.set_current_connection(connection_settings.id)
        super().accept()

    def update_ok_buttons(self):

        url_status = self.validate_geonode_url()

        enabled_state = self.name_le.text() != "" and self.url_le.text() != ""
        self.connection_pb.setEnabled(enabled_state)
        if url_status != True:
            self.buttonBox.button(
                QtWidgets.QDialogButtonBox.StandardButton.Ok
            ).setEnabled(False)
            self.connection_pb.setEnabled(False)
            message = "Please insert only the domain of a valid GeoNode URL"
            level = qgis.core.Qgis.Info
            utils.show_message(self.bar, message, level)


def _get_wfs_declared_versions(raw_response: QtCore.QByteArray) -> typing.List[str]:
    """
    Parse capabilities response and retrieve WFS versions supported by the WFS server.
    """

    capabilities_doc = QtXml.QDomDocument()
    loaded = capabilities_doc.setContent(raw_response, True)
    result = []
    if loaded:
        root = capabilities_doc.documentElement()
        if not root.isNull():
            operations_meta_elements = root.elementsByTagName("ows:OperationsMetadata")
            operations_meta_element = operations_meta_elements.at(0)
            if not operations_meta_element.isNull():
                for operation_node in operations_meta_element.childNodes():
                    op_name = operation_node.attributes().namedItem("name").nodeValue()
                    if op_name == "GetCapabilities":
                        operation_el = operation_node.toElement()
                        for par_node in operation_el.elementsByTagName("ows:Parameter"):
                            param_name = (
                                par_node.attributes().namedItem("name").nodeValue()
                            )
                            if param_name == "AcceptVersions":
                                param_el = par_node.toElement()
                                for val_node in param_el.elementsByTagName("ows:Value"):
                                    result.append(val_node.firstChild().nodeValue())
    return result
