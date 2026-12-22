import typing
import xml.etree.ElementTree as ET
from pathlib import Path
from uuid import UUID

import qgis.core
import qgis.gui
import qgis.utils

from qgis.PyQt import (
    QtCore,
    QtGui,
    QtWidgets,
    QtXml,
)
from qgis.PyQt.uic import loadUiType

from .. import (
    conf,
    styles,
    utils,
)
from ..apiclient import (
    base,
    get_geonode_client,
    is_api_client_supported,
    models,
    has_metadata_api,
    probe_api_client,
)
from ..httpclient import (
    HttpMethod,
    NetworkError,
    NetworkResponse,
    Request,
    RequestToPerform,
)
from ..metadata import populate_metadata
from ..utils import (
    log,
    tr,
)

WidgetUi, _ = loadUiType(Path(__file__).parents[1] / "ui/qgis_geonode_layer_dialog.ui")


class GeonodeMapLayerConfigWidget(qgis.gui.QgsMapLayerConfigWidget, WidgetUi):
    style_gb: qgis.gui.QgsCollapsibleGroupBox
    download_style_pb: QtWidgets.QPushButton
    upload_style_pb: QtWidgets.QPushButton
    metadata_gb: qgis.gui.QgsCollapsibleGroupBox
    download_metadata_pb: QtWidgets.QPushButton
    upload_metadata_pb: QtWidgets.QPushButton
    links_gb: qgis.gui.QgsCollapsibleGroupBox
    source_connection_la: QtWidgets.QLabel
    open_detail_url_pb: QtWidgets.QPushButton
    open_link_url_pb: QtWidgets.QPushButton
    upload_gb: qgis.gui.QgsCollapsibleGroupBox
    geonode_connection_cb: QtWidgets.QComboBox
    public_access_chb: QtWidgets.QCheckBox
    upload_layer_pb: QtWidgets.QPushButton
    message_bar: qgis.gui.QgsMessageBar

    _apply_geonode_style: bool
    _apply_geonode_metadata: bool
    _layer_upload_api_client: typing.Optional[base.BaseGeonodeClient]
    _api_client: typing.Optional[base.BaseGeonodeClient]
    _has_metadata_api: bool
    _download_style_request: typing.Optional[Request]
    _upload_style_request: typing.Optional[Request]
    _upload_metadata_request: typing.Optional[Request]

    @property
    def connection_settings(self) -> typing.Optional[conf.ConnectionSettings]:
        """Settings of the connection this layer was loaded from, if any."""
        connection_settings_id = self.layer.customProperty(
            models.DATASET_CONNECTION_CUSTOM_PROPERTY_KEY
        )
        result = None
        if connection_settings_id is not None:
            # the id is looked up among the saved connections rather than
            # handed straight to the settings manager: for a connection that
            # has been deleted meanwhile, the latter reports a
            # ConnectionSettings with empty name and base_url instead of
            # signalling that it is gone
            stored_id = UUID(connection_settings_id)
            for connection_settings in conf.settings_manager.list_connections():
                if connection_settings.id == stored_id:
                    result = connection_settings
                    break
        return result

    def __init__(self, layer, canvas, parent):
        super().__init__(layer, canvas, parent)
        self.setupUi(self)
        self.setProperty("helpPage", conf.plugin_metadata.get("help_page"))
        self.open_detail_url_pb.setIcon(
            QtGui.QIcon(":/plugins/qgis_geonode/mIconGeonode.svg")
        )
        self.download_style_pb.setIcon(
            QtGui.QIcon(":/images/themes/default/mActionRefresh.svg")
        )
        self.upload_style_pb.setIcon(
            QtGui.QIcon(":/images/themes/default/mActionFileSave.svg")
        )
        self.message_bar = qgis.gui.QgsMessageBar()
        self.message_bar.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Minimum, QtWidgets.QSizePolicy.Policy.Fixed
        )
        self.layout().insertWidget(0, self.message_bar)
        self.public_access_chb.setChecked(True)
        self._download_style_request = None
        self._upload_style_request = None
        self._upload_metadata_request = None
        self._apply_geonode_style = False
        self._apply_geonode_metadata = False
        self.layer = layer
        self._layer_upload_api_client = None
        self._has_metadata_api = False
        if self.connection_settings is not None:
            self._api_client = get_geonode_client(self.connection_settings)
            self._has_metadata_api = has_metadata_api(self.connection_settings.base_url)
        else:
            self._api_client = None
        self._connect_metadata_download_handlers()
        self._connection_probes: typing.List[Request] = []
        self._layer_came_from_geonode = (
            self.layer.customProperty(models.DATASET_CONNECTION_CUSTOM_PROPERTY_KEY)
            is not None
        )
        if self._layer_came_from_geonode:
            # This layer belongs to the GeoNode it was loaded from, so there is
            # no upload target to choose: offering the other connections would
            # let a user holding credentials for several of them push changes
            # to the wrong server. The upload group box goes away entirely and
            # the GeoNode source group states which GeoNode the layer is bound
            # to instead
            self._show_source_connection()
            self.upload_gb.setVisible(False)
        else:
            self.source_connection_la.setVisible(False)
            self.upload_layer_pb.clicked.connect(self.upload_layer_to_geonode)
            self._refresh_upload_connections()
        # the style and metadata controls need this layer's own api client,
        # and the api-support cache is otherwise only warmed by
        # the Data Source Manager's GeoNode tab
        if self._layer_came_from_geonode:
            self._probe_origin_connection()
        self._toggle_style_controls(enabled=False)
        self._toggle_link_controls(enabled=False)
        self._toggle_metadata_controls(enabled=False)
        if self.layer.customProperty(models.DATASET_CUSTOM_PROPERTY_KEY) is not None:
            # this layer came from GeoNode
            self.download_style_pb.clicked.connect(self.download_style)
            self.upload_style_pb.clicked.connect(self.upload_style)
            self.open_detail_url_pb.clicked.connect(self.open_detail_url)
            self.open_link_url_pb.clicked.connect(self.open_link_url)
            self.download_metadata_pb.clicked.connect(self.download_metadata)
            self.upload_metadata_pb.clicked.connect(self.upload_metadata)
            self._toggle_link_controls(enabled=True)
            # Style and metadata toggles dereference ``self._api_client``;
            # only enable them when the api client is actually resolved.
            # When the cache was cold at init, the probe handler will
            # re-toggle these once the api client has been refreshed.
            self._toggle_geonode_layer_controls()
        else:  # this is not a GeoNode layer
            pass

    def apply(self):
        self.message_bar.clearWidgets()
        if self._apply_geonode_style:
            self._apply_sld()
            self._apply_geonode_style = False
        if self._apply_geonode_metadata:
            self._apply_metadata()
            self._apply_geonode_metadata = False

    def get_dataset(self) -> typing.Optional[models.Dataset]:
        serialized_dataset = self.layer.customProperty(
            models.DATASET_CUSTOM_PROPERTY_KEY
        )
        if serialized_dataset is not None:
            result = models.Dataset.from_json(serialized_dataset)
        else:
            result = None
        return result

    def update_dataset(self, new_dataset: models.Dataset) -> None:
        serialized = new_dataset.to_json()
        self.layer.setCustomProperty(models.DATASET_CUSTOM_PROPERTY_KEY, serialized)

    def download_style(self):
        dataset = self.get_dataset()
        self._download_style_request = Request(parent=self)
        self._download_style_request.finished.connect(self.handle_style_downloaded)
        self._toggle_style_controls(enabled=False)
        self._show_message(
            message="Retrieving style...",
            add_loading_widget=True,
            cancel_callback=self._download_style_request.cancel,
        )
        self._download_style_request.send(
            RequestToPerform(url=QtCore.QUrl(dataset.default_style.sld_url)),
            authcfg=self.connection_settings.auth_config,
            timeout_ms=self._api_client.network_requests_timeout,
        )

    def handle_style_downloaded(self, response: NetworkResponse):
        self._toggle_style_controls(enabled=True)
        if not response.ok:
            self._show_message(
                f"Unable to retrieve GeoNode style: {response.error.message}",
                level=qgis.core.Qgis.Warning,
            )
            return
        sld_named_layer, error_message = styles.deserialize_sld_doc(
            QtCore.QByteArray(response.body)
        )
        if sld_named_layer is None:
            self._show_message(
                message=(
                    f"Unable to download and parse SLD style from remote "
                    f"GeoNode: {error_message}"
                ),
                level=qgis.core.Qgis.Warning,
            )
            return
        dataset = self.get_dataset()
        dataset.default_style.sld = sld_named_layer
        self.update_dataset(dataset)
        self._apply_geonode_style = True
        self.apply()

    def upload_style(self):
        self.apply()
        sld_data = self._prepare_style_for_upload()
        if sld_data is None:
            return
        serialized_sld, content_type = sld_data
        dataset = self.get_dataset()
        self._upload_style_request = Request(parent=self)
        self._upload_style_request.finished.connect(self.handle_style_uploaded)
        self._toggle_style_controls(enabled=False)
        self._show_message(
            message="Uploading style...",
            add_loading_widget=True,
            cancel_callback=self._upload_style_request.cancel,
        )
        # GeoServer 3 rejects a PUT on the ".sld" URL
        style_url = dataset.default_style.sld_url.removesuffix(".sld")
        self._upload_style_request.send(
            RequestToPerform(
                url=QtCore.QUrl(style_url),
                method=HttpMethod.PUT,
                payload=serialized_sld,
                content_type=content_type,
            ),
            authcfg=self.connection_settings.auth_config,
            timeout_ms=self._api_client.network_requests_timeout,
        )

    def _prepare_style_for_upload(self) -> typing.Optional[typing.Tuple[str, str]]:
        doc = QtXml.QDomDocument()
        error_message = ""
        self.layer.exportSldStyle(doc, error_message)
        log(f"exportSldStyle error_message: {error_message!r}")
        if error_message == "":
            serialized_sld = doc.toString(0)
            if self.layer.type() == qgis.core.QgsMapLayerType.VectorLayer:
                # For vector layers QGIS exports SLD version 1.1.0.
                #
                # According to GeoServer docs here:
                #
                #     https://docs.geoserver.org/stable/en/user/rest/api/styles.html#styles-format
                #
                # updating an SLD v1.1.0 requires a content-type of
                # `application/vnd.ogc.se+xml`. I've not been able to find mention to
                # this content-type in the OGC standards for Symbology (SE v1.1.0)
                # nor Styled Layer Descriptor Profile for WMS v1.1.0 though (I
                # probably missed it). However, it seems to work OK
                # with GeoNode+GeoServer.
                result = (serialized_sld, "application/vnd.ogc.se+xml")
            elif self.layer.type() == qgis.core.QgsMapLayerType.RasterLayer:
                result = self._prepare_raster_style_for_upload(serialized_sld)
            else:
                raise NotImplementedError("Unknown layer type")
        else:
            result = None
        return result

    def _prepare_raster_style_for_upload(
        self, sld_generated_by_qgis: str
    ) -> typing.Tuple[str, str]:
        """Prepare raster SLD for uploading to remote GeoNode.

        For raster layers, QGIS exports SLD version 1.0.0 with an element of
        `sld:UserLayer`. We modify to `sld:NamedLayer` and adjust the content-type
        accordingly.

        """

        nsmap = {
            "sld": "http://www.opengis.net/sld",
            "ogc": "http://www.opengis.net/ogc",
            "xlink": "http://www.w3.org/1999/xlink",
            "se": "http://www.opengis.net/se",
        }
        old_root = ET.fromstring(sld_generated_by_qgis)
        old_user_style_el = old_root.find(f".//{{{nsmap['sld']}}}UserStyle")
        old_name_el = old_user_style_el.find(f"./{{{nsmap['sld']}}}Name")
        new_root = ET.Element(f"{{{nsmap['sld']}}}StyledLayerDescriptor")
        new_root.set("version", "1.0.0")
        named_layer_el = ET.SubElement(new_root, f"{{{nsmap['sld']}}}NamedLayer")
        name_el = ET.SubElement(named_layer_el, f"{{{nsmap['sld']}}}Name")
        name_el.text = old_name_el.text
        named_layer_el.append(old_user_style_el)
        new_serialized = ET.tostring(new_root, encoding="unicode")
        content_type = "application/vnd.ogc.sld+xml"
        return new_serialized, content_type

    def handle_style_uploaded(self, response: NetworkResponse) -> None:
        self._toggle_style_controls(enabled=True)
        if response.ok and response.http_status == 200:
            self._show_message("Style uploaded successfully!")
            return
        err = response.error
        error_message_parts = ["Could not upload style"]
        if err is not None:
            if err.qt_error:
                error_message_parts.append(err.qt_error)
            if err.http_status is not None:
                error_message_parts.append(f"HTTP {err.http_status}")
            error_message_parts.append(err.message)
        elif response.http_status is not None:
            error_message_parts.append(f"HTTP {response.http_status}")
            if response.http_reason:
                error_message_parts.append(response.http_reason)
        self._show_message(
            " - ".join(p for p in error_message_parts if p),
            level=qgis.core.Qgis.Warning,
        )

    def download_metadata(self) -> None:
        """Initiate download of metadata from the remote GeoNode"""

        self._toggle_metadata_controls(enabled=False)
        self._show_message("Retrieving metadata...", add_loading_widget=True)
        dataset = self.get_dataset()
        self._api_client.get_dataset_detail(dataset, get_style_too=False)

    def handle_metadata_download_error(self, error: NetworkError) -> None:
        self._toggle_metadata_controls(enabled=True)
        self._show_message(
            f"Unable to retrieve GeoNode metadata: {error.message}",
            level=qgis.core.Qgis.Warning,
        )

    def handle_metadata_downloaded(self, downloaded_dataset: models.Dataset) -> None:
        self._toggle_metadata_controls(enabled=True)
        self.update_dataset(downloaded_dataset)
        self._apply_geonode_metadata = True
        self.apply()

    def _apply_metadata(self) -> None:
        dataset = self.get_dataset()
        updated_metadata = populate_metadata(self.layer.metadata(), dataset)
        self.layer.setMetadata(updated_metadata)
        # sync layer properties with the reloaded SLD and/or Metadata from GeoNode
        self.sync_layer_properties()

    # FIXME: rather use the api_client to perform the metadata upload
    def upload_metadata(self) -> None:
        self.apply()
        current_metadata = self.layer.metadata()
        dataset = self.get_dataset()
        metadata_link = (
            dataset.metadata_link if self._has_metadata_api else dataset.link
        )

        self._upload_metadata_request = Request(parent=self)
        self._upload_metadata_request.finished.connect(self.handle_metadata_uploaded)
        self._toggle_metadata_controls(enabled=False)
        self._show_message(
            message="Uploading metadata...",
            add_loading_widget=True,
            cancel_callback=self._upload_metadata_request.cancel,
        )
        self._upload_metadata_request.send(
            RequestToPerform(
                url=QtCore.QUrl(metadata_link),
                method=HttpMethod.PATCH,
                payload={
                    "title": current_metadata.title(),
                    "abstract": current_metadata.abstract(),
                },
                content_type="application/json",
            ),
            authcfg=self._api_client.auth_config,
            timeout_ms=self._api_client.network_requests_timeout,
        )

    def handle_metadata_uploaded(self, response: NetworkResponse) -> None:
        self._toggle_metadata_controls(enabled=True)
        if response.ok and response.http_status == 200:
            self._show_message("Metadata uploaded successfully!")
            return
        err = response.error
        error_message_parts = ["Could not upload metadata"]
        if err is not None:
            if err.qt_error:
                error_message_parts.append(err.qt_error)
            if err.http_status is not None:
                error_message_parts.append(f"HTTP {err.http_status}")
            error_message_parts.append(err.message)
        elif response.http_status is not None:
            error_message_parts.append(f"HTTP {response.http_status}")
            if response.http_reason:
                error_message_parts.append(response.http_reason)
        self._show_message(
            " - ".join(p for p in error_message_parts if p),
            level=qgis.core.Qgis.Warning,
        )

    def open_detail_url(self) -> None:
        dataset = self.get_dataset()
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(dataset.detail_url))

    def open_link_url(self) -> None:
        dataset = self.get_dataset()
        QtGui.QDesktopServices.openUrl(QtCore.QUrl(dataset.link))

    def upload_layer_to_geonode(self) -> None:
        connection_settings: conf.ConnectionSettings = (
            self.geonode_connection_cb.currentData()
        )
        if connection_settings is None:
            return
        self._toggle_upload_controls(enabled=False)
        if is_api_client_supported(connection_settings.base_url):
            self._start_upload(connection_settings)
            return
        # nothing has contacted this GeoNode yet - the upload is the first
        # thing that actually needs it, so probe it now
        self._show_message("Contacting GeoNode...", add_loading_widget=True)
        probe = probe_api_client(
            connection_settings.base_url,
            auth_config=connection_settings.auth_config,
            timeout_ms=connection_settings.network_requests_timeout,
            parent=self,
        )
        probe.finished.connect(
            lambda _response, settings=connection_settings: self._start_upload(settings)
        )
        self._connection_probes.append(probe)

    def _start_upload(self, connection_settings: conf.ConnectionSettings) -> None:
        self._layer_upload_api_client = get_geonode_client(connection_settings)
        if self._layer_upload_api_client is None:
            self._toggle_upload_controls(enabled=True)
            self._show_message(
                f"{connection_settings.name} is not a GeoNode this plugin can "
                f"upload to",
                level=qgis.core.Qgis.Critical,
            )
            return
        if not self._supports_uploading_this_layer(self._layer_upload_api_client):
            self._layer_upload_api_client = None
            self._toggle_upload_controls(enabled=True)
            self._show_message(
                f"{connection_settings.name} does not accept uploads of this "
                f"layer type",
                level=qgis.core.Qgis.Critical,
            )
            return
        self._show_message("Uploading layer to GeoNode...", add_loading_widget=True)
        self._layer_upload_api_client.dataset_uploaded.connect(
            self.handle_layer_uploaded
        )
        self._layer_upload_api_client.dataset_upload_processing.connect(
            self.handle_layer_upload_processing
        )
        self._layer_upload_api_client.dataset_upload_error_received.connect(
            self.handle_layer_upload_error
        )
        self._layer_upload_api_client.upload_layer(
            self.layer, allow_public_access=self.public_access_chb.isChecked()
        )

    def handle_layer_upload_processing(self):
        # POST is done; the server is now ingesting asynchronously. Keep the
        # spinner and the controls disabled, just swap the message.
        self._show_message(
            "Upload received. GeoNode is processing the dataset...",
            add_loading_widget=True,
        )

    def handle_layer_uploaded(self):
        self._toggle_upload_controls(enabled=True)
        self._show_message("Layer uploaded successfully!")

    def handle_layer_upload_error(self, error: NetworkError):
        self._toggle_upload_controls(enabled=True)
        fragments = [error.qt_error or None]
        if error.http_status is not None:
            fragments.append(f"HTTP {error.http_status}")
        fragments.append(error.message)
        self._show_message(
            " - ".join(f for f in fragments if f),
            level=qgis.core.Qgis.Critical,
        )
        self._layer_upload_api_client = None

    def _supports_uploading_this_layer(self, client: base.BaseGeonodeClient) -> bool:
        target_capability = {
            qgis.core.QgsMapLayerType.VectorLayer: models.ApiClientCapability.UPLOAD_VECTOR_LAYER,
            qgis.core.QgsMapLayerType.RasterLayer: models.ApiClientCapability.UPLOAD_RASTER_LAYER,
        }[self.layer.type()]
        return target_capability in client.capabilities

    def _populate_geonode_connection_combo_box(
        self, connections: typing.List[conf.ConnectionSettings]
    ) -> None:
        previous = self.geonode_connection_cb.currentData()
        self.geonode_connection_cb.clear()
        for connection in connections:
            self.geonode_connection_cb.addItem(connection.name, connection)
        if previous is not None:
            for index in range(self.geonode_connection_cb.count()):
                if self.geonode_connection_cb.itemData(index).id == previous.id:
                    self.geonode_connection_cb.setCurrentIndex(index)
                    break

    def _show_source_connection(self) -> None:
        """State which GeoNode this layer comes from.

        Nothing else in the dialog names it, since the connection combo box
        lives in the upload group box, which is hidden for these layers.
        """

        origin = self.connection_settings
        if origin is not None:
            described_connection = f"<b>{origin.name}</b> ({origin.base_url})"
        else:
            # the connection was deleted after the layer had been loaded from
            # it, so all that is left of its origin is the id kept in the
            # layer's custom property
            stored_id = self.layer.customProperty(
                models.DATASET_CONNECTION_CUSTOM_PROPERTY_KEY
            )
            described_connection = tr(
                "a GeoNode connection that no longer exists (id {})"
            ).format(stored_id)
        self.source_connection_la.setText(
            tr("This layer comes from {}").format(described_connection)
        )

    def _probe_origin_connection(self) -> None:
        """Probe the connection this layer came from, if its cache entry is cold.

        Only that one: probing every saved connection here would hit each
        registered GeoNode on every opening of the dialog.
        """

        origin = self.connection_settings
        if origin is None or is_api_client_supported(origin.base_url):
            return
        probe = probe_api_client(
            origin.base_url,
            auth_config=origin.auth_config,
            timeout_ms=origin.network_requests_timeout,
            parent=self,
        )
        probe.finished.connect(self._handle_origin_probe_finished)
        self._connection_probes.append(probe)

    def _handle_origin_probe_finished(self, _response: NetworkResponse) -> None:
        # Style/metadata controls of GeoNode-imported layers depend on
        # ``self._api_client`` (its ``capabilities`` list). If init left it
        # as ``None`` because the cache was cold, refresh it now that the
        # probe has landed and re-toggle.
        if (
            self._api_client is None
            and self.connection_settings is not None
            and self.layer.customProperty(models.DATASET_CUSTOM_PROPERTY_KEY)
            is not None
        ):
            self._api_client = get_geonode_client(self.connection_settings)
            self._has_metadata_api = has_metadata_api(self.connection_settings.base_url)
            self._connect_metadata_download_handlers()
            self._toggle_geonode_layer_controls()

    def _connect_metadata_download_handlers(self) -> None:
        if self._api_client is None:
            return
        self._api_client.dataset_detail_received.connect(
            self.handle_metadata_downloaded
        )
        self._api_client.dataset_detail_error_received.connect(
            self.handle_metadata_download_error
        )

    def _refresh_upload_connections(self) -> None:
        """Offer the saved connections as upload targets.

        Whether one of them really is a usable GeoNode is settled when the
        user uploads - see :meth:`upload_layer_to_geonode` - so that opening
        this dialog costs no requests.
        """

        connections = conf.settings_manager.list_connections()
        self._populate_geonode_connection_combo_box(connections)
        self._toggle_upload_controls(enabled=len(connections) > 0)

    def _toggle_geonode_layer_controls(self) -> None:
        ready = self._api_client is not None
        self._toggle_style_controls(enabled=ready)
        self._toggle_metadata_controls(enabled=ready)

    def _apply_sld(self) -> None:
        dataset = self.get_dataset()
        sld_load_error_msg = ""
        sld_load_result = self.layer.readSld(
            dataset.default_style.sld, sld_load_error_msg
        )
        if sld_load_result:
            self.sync_layer_properties()
        else:
            self._show_message(
                message=f"Could not load GeoNode style: {sld_load_error_msg}",
                level=qgis.core.Qgis.Warning,
            )

    def _show_message(
        self,
        message: str,
        level: typing.Optional[qgis.core.Qgis.MessageLevel] = qgis.core.Qgis.Info,
        add_loading_widget: bool = False,
        cancel_callback: typing.Optional[typing.Callable[[], None]] = None,
    ) -> None:
        utils.show_message(
            self.message_bar,
            message,
            level,
            add_loading_widget,
            cancel_callback=cancel_callback,
        )

    def find_parent_by_type(self, obj, target_type):
        # Find the desired object by type
        # from a structure: self.parent().parent()...
        current_obj = obj
        while current_obj is not None:
            if isinstance(current_obj, target_type):
                return current_obj
            if hasattr(current_obj, "parent"):
                current_obj = current_obj.parent()
            else:
                break
        return None

    def sync_layer_properties(self):
        # get layer properties dialog
        # We need to find QDialog object from a structure like:
        # self.parent().parent()...
        properties_dialog = self.find_parent_by_type(self, QtWidgets.QDialog)

        if properties_dialog is not None:
            # Sync GeoNode's SLD or / and metadata with the layer properties dialog
            properties_dialog.syncToLayer()
        else:
            self._show_message(
                "The corresponding layer properties from GeoNode cannot be loaded correctly...",
                level=qgis.core.Qgis.Critical,
            )

    def _toggle_link_controls(self, enabled: bool) -> None:
        # the group box holds the source text too, so it stays enabled for a
        # layer that came from a GeoNode even when the dataset details it
        # links to could not be fetched - only the buttons follow ``enabled``
        self.links_gb.setEnabled(enabled or self._layer_came_from_geonode)
        for widget in (self.open_detail_url_pb, self.open_link_url_pb):
            widget.setEnabled(enabled)

    def _toggle_style_controls(self, enabled: bool) -> None:
        widgets = []
        if enabled and self.connection_settings is not None:
            can_load_style = models.loading_style_supported(
                self.layer.type(), self._api_client.capabilities
            )
            log(f"can_load_style: {can_load_style}")
            can_modify_style = models.modifying_style_supported(
                self.layer.type(), self._api_client.capabilities
            )
            dataset = self.get_dataset()
            allowed_to_modify = (
                models.GeonodePermission.CHANGE_DATASET_STYLE in dataset.permissions
            )
            is_service = self.layer.dataProvider().name().lower() in ("wfs", "wcs")
            has_geonode_style = dataset.default_style.sld is not None
            if can_load_style and has_geonode_style and is_service:
                widgets.append(self.download_style_pb)
            else:
                self.download_style_pb.setEnabled(False)
            if (
                allowed_to_modify
                and can_modify_style
                and has_geonode_style
                and is_service
            ):
                widgets.append(self.upload_style_pb)
            else:
                self.upload_style_pb.setEnabled(False)
            if len(widgets) > 0:
                widgets.append(self.style_gb)
        else:
            widgets.append(self.style_gb)
        for widget in widgets:
            widget.setEnabled(enabled)

    def _toggle_metadata_controls(self, enabled: bool) -> None:
        widgets = []
        if enabled and self.connection_settings is not None:
            can_load_metadata = (
                models.ApiClientCapability.LOAD_LAYER_METADATA
                in self._api_client.capabilities
            )
            if can_load_metadata:
                widgets.append(self.download_metadata_pb)
            else:
                self.download_metadata_pb.setEnabled(False)
            can_modify_metadata = (
                models.ApiClientCapability.MODIFY_LAYER_METADATA
                in self._api_client.capabilities
            )
            dataset = self.get_dataset()
            allowed_to_modify = (
                models.GeonodePermission.CHANGE_RESOURCEBASE_METADATA
                in dataset.permissions
            )
            log(f"allowed_to_modify metadata: {allowed_to_modify}")
            if can_modify_metadata and allowed_to_modify:
                widgets.append(self.upload_metadata_pb)
            else:
                self.upload_metadata_pb.setEnabled(False)
            if len(widgets) > 0:
                widgets.append(self.metadata_gb)
        else:
            widgets.append(self.metadata_gb)
        log(f"widgets:{[w.__class__.__name__ for w in widgets]}")
        for widget in widgets:
            widget.setEnabled(enabled)

    def _toggle_upload_controls(self, enabled: bool) -> None:
        self.upload_gb.setEnabled(enabled)
