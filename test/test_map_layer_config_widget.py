"""GeoNode page of the layer properties, for a layer loaded from a connection."""

import json
import uuid

import pytest

import qgis.core
from qgis.PyQt import QtCore

from qgis_geonode import apiclient, conf
from qgis_geonode.apiclient import models
from qgis_geonode.gui.geonode_map_layer_config_widget import (
    GeonodeMapLayerConfigWidget,
)
from qgis_geonode.httpclient import (
    HttpMethod,
    NetworkResponse,
    Request,
    RequestToPerform,
)

CONNECTION_URL = "https://geonode.example.org"
# what the server calls itself in dataset links, when it differs
OTHER_SITE_URL = "http://geonode.internal"
SETTINGS_GROUP = "qgis_geonode_test_map_layer_config_widget"


@pytest.fixture(autouse=True)
def pristine_api_cache():
    apiclient.invalidate_api_cache()
    yield
    apiclient.invalidate_api_cache()


@pytest.fixture
def connection(qgis_application, monkeypatch):
    """A saved connection, kept apart from the real ones."""
    monkeypatch.setattr(conf.settings_manager, "BASE_GROUP_NAME", SETTINGS_GROUP)
    monkeypatch.setattr(conf.plugin_metadata, "help_page", "", raising=False)
    connection_settings = conf.ConnectionSettings(
        id=uuid.uuid4(), name="test", base_url=CONNECTION_URL, page_size=10
    )
    conf.settings_manager.save_connection_settings(connection_settings)
    yield connection_settings
    qgis.core.QgsSettings().remove(SETTINGS_GROUP)


@pytest.fixture
def sent_requests(monkeypatch):
    """Requests are recorded here instead of being sent."""
    sent = []
    monkeypatch.setattr(
        Request, "send", lambda self, request, **kwargs: sent.append(request)
    )
    return sent


def _probe_response(metadata_api: bool) -> NetworkResponse:
    endpoints = ["datasets", "metadata"] if metadata_api else ["datasets"]
    root = {name: f"{CONNECTION_URL}/api/v2/{name}/" for name in endpoints}
    return NetworkResponse(
        request=RequestToPerform(url=QtCore.QUrl(f"{CONNECTION_URL}/api/v2/")),
        http_status=200,
        body=json.dumps(root).encode(),
    )


def _dataset(site_url: str) -> models.Dataset:
    return models.Dataset(
        pk=7,
        uuid=uuid.uuid4(),
        name="geonode:test",
        dataset_sub_type=models.GeonodeResourceType.VECTOR_LAYER,
        title="title",
        abstract="abstract",
        published_date=None,
        spatial_extent=qgis.core.QgsRectangle(0, 0, 1, 1),
        temporal_extent=None,
        srid=qgis.core.QgsCoordinateReferenceSystem("EPSG:4326"),
        thumbnail_url="",
        link=f"{site_url}/api/v2/datasets/7",
        detail_url=f"{site_url}/catalogue/#/dataset/7",
        keywords=[],
        category=None,
        service_urls={},
        default_style=models.BriefGeonodeStyle(name="", sld_url=""),
        permissions=[models.GeonodePermission.CHANGE_RESOURCEBASE_METADATA],
        language="",
        license="",
        constraints="",
        owner="",
        metadata_author="",
    )


def _widget(
    connection: conf.ConnectionSettings, site_url: str
) -> GeonodeMapLayerConfigWidget:
    layer = qgis.core.QgsVectorLayer("Point?crs=EPSG:4326", "test", "memory")
    layer.setCustomProperty(
        models.DATASET_CONNECTION_CUSTOM_PROPERTY_KEY, str(connection.id)
    )
    layer.setCustomProperty(
        models.DATASET_CUSTOM_PROPERTY_KEY, _dataset(site_url).to_json()
    )
    return GeonodeMapLayerConfigWidget(layer, None, None)


@pytest.mark.parametrize(
    "site_url",
    [
        pytest.param(CONNECTION_URL, id="link-on-connection-url"),
        pytest.param(OTHER_SITE_URL, id="link-on-other-url"),
    ],
)
@pytest.mark.parametrize(
    "metadata_api, expected_path",
    [
        pytest.param(True, "/api/v2/metadata/instance/7", id="with-metadata-api"),
        pytest.param(False, "/api/v2/datasets/7", id="without-metadata-api"),
    ],
)
def test_metadata_upload_endpoint(
    connection, sent_requests, site_url, metadata_api, expected_path
):
    apiclient._ingest_probe_response(CONNECTION_URL, _probe_response(metadata_api))
    widget = _widget(connection, site_url)
    widget.upload_metadata()
    (request,) = sent_requests
    assert request.method == HttpMethod.PATCH
    assert request.url.toString() == f"{site_url}{expected_path}"


def test_metadata_upload_endpoint_when_the_widget_probes(connection, sent_requests):
    widget = _widget(connection, OTHER_SITE_URL)
    (probe,) = widget._connection_probes
    probe.finished.emit(_probe_response(metadata_api=True))
    sent_requests.clear()
    widget.upload_metadata()
    (request,) = sent_requests
    assert request.url.toString() == f"{OTHER_SITE_URL}/api/v2/metadata/instance/7"
