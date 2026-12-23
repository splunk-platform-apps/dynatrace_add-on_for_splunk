"""Request and response types shared by the Dynatrace inputs."""

from typing import Any, NewType, TypedDict, Union

MetricSelector = NewType("MetricSelector", str)
APIToken = NewType("APIToken", str)
Tenant = NewType("Tenant", str)
EntityID = NewType("EntityID", str)
CollectionInterval = NewType("CollectionInterval", int)
WrittenSinceParam = NewType("WrittenSince", dict)
StartTime = NewType("StartTime", int)
URL = NewType("URL", str)
Params = NewType("Params", dict)
ResponseSelector = NewType("ResponseSelector", str)
Dimension = NewType("Dimension", Union[EntityID, str])
DimensionType = NewType("DimensionType", str)
MetricId = NewType("MetricId", str)
PathParam = NewType("PathParam", str)


class Entity(TypedDict):
    lastSeenTms: int
    firstSeenTms: int
    entityId: str
    managementZones: list[dict]
    toRelationships: dict
    fromRelationships: dict
    tags: list[dict]
    icon: dict
    displayName: str
    properties: dict
    type: str


class MetricDescriptorCollection(TypedDict):
    totalCount: int
    nextPageKey: str
    warnings: list[str]
    metrics: list[dict]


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
    dimensionCardinalities: list[dict]
    defaultAggregation: str
    rootCauseRelevant: bool
    dimensionDefinitions: list[dict]
    entityType: list[str]
    metricId: MetricId
    metricSelector: MetricSelector
    scalar: bool
    aggregationTypes: list[str]
    metricValueType: str
    created: int
    transformations: list[str]
    unit: str
    warnings: list[str]
    tags: list[str]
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
    timestamps: list[str]
    values: list[Any]
    dimensions: set[dict]


class MetricSeriesCollection(TypedDict):
    dataPointCountRatio: float
    dimensionCountRatio: float
    appliedOptionalFilters: list[dict]
    metricId: MetricId
    warnings: list[str]
    data: list[dict]


class MetricData(TypedDict):
    resolution: str
    totalCount: int
    nextPageKey: str
    warnings: list[str]
    result: list[dict]


class Problem(TypedDict):
    json: str
