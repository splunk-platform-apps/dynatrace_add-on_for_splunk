"""Request and response types shared by the Dynatrace inputs."""
from typing import Any, Dict, List, NewType, Set, TypedDict, Union

MetricSelector = NewType('MetricSelector', str)
APIToken = NewType('APIToken', str)
Tenant = NewType('Tenant', str)
EntityID = NewType('EntityID', str)
CollectionInterval = NewType('CollectionInterval', int)
WrittenSinceParam = NewType('WrittenSince', dict)
StartTime = NewType('StartTime', int)
URL = NewType('URL', str)
Params = NewType('Params', dict)
ResponseSelector = NewType('ResponseSelector', str)
Dimension = NewType('Dimension', Union[EntityID, str])
DimensionType = NewType('DimensionType', str)
MetricId = NewType('MetricId', str)
PathParam = NewType('PathParam', str)


class Entity(TypedDict):
    lastSeenTms: int
    firstSeenTms: int
    entityId: str
    managementZones: List[Dict]
    toRelationships: Dict
    fromRelationships: Dict
    tags: List[Dict]
    icon: Dict
    displayName: str
    properties: Dict
    type: str


class MetricDescriptorCollection(TypedDict):
    totalCount: int
    nextPageKey: str
    warnings: List[str]
    metrics: List[Dict]


class MetricDescriptor(TypedDict):
    dduBillable: bool
    billable: bool
    lastWritten: int
    impactRelevant: bool
    minimumValue: float
    maximumValue: float
    latency: int
    resolutionInfSupported: bool
    unitDisplayFormat: str
    dimensionCardinalities: List[Dict]
    defaultAggregation: str
    rootCauseRelevant: bool
    dimensionDefinitions: List[Dict]
    entityType: List[str]
    metricId: MetricId
    metricSelector: MetricSelector
    scalar: bool
    aggregationTypes: List[str]
    metricValueType: str
    created: int
    transformations: List[str]
    unit: str
    warnings: List[str]
    tags: List[str]
    displayName: str
    description: str


class DimensionMap(TypedDict):
    dimensionType: DimensionType
    dimension: Dimension


class DataPoint(TypedDict):
    "Splunk type"
    dimensionMap: DimensionMap
    timestamp: str
    value: Any
    resolution: str


class MetricSeries(TypedDict):
    dimensionMap: DimensionMap
    timestamps: List[str]
    values: List[Any]
    dimensions: Set[Dict]


class MetricSeriesCollection(TypedDict):
    dataPointCountRatio: float
    dimensionCountRatio: float
    appliedOptionalFilters: List[Dict]
    metricId: MetricId
    warnings: List[str]
    data: List[Dict]


class MetricData(TypedDict):
    resolution: str
    totalCount: int
    nextPageKey: str
    warnings: List[str]
    result: List[Dict]


class Problem(TypedDict):
    json: str
