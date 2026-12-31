import re
from pathlib import Path

from dynatrace_types import (
    DataPoint,
    DimensionMap,
    MetricData,
    MetricDescriptor,
    MetricSelector,
    MetricSeries,
    MetricSeriesCollection,
    Tenant,
)


def flatten_and_zip_timeseries(timeseries_data: MetricData):
    series_collection: MetricSeriesCollection
    series: MetricSeries
    dimension_map_dict: DimensionMap
    resolution: str = timeseries_data["resolution"]

    for series_collection in timeseries_data["result"]:
        for series in series_collection["data"]:
            timestamps_list = series["timestamps"]
            values_list = series["values"]
            dimension_map_dict = series["dimensionMap"]

            # Iterate over each timestamp-value pair
            for timestamp, value in zip(timestamps_list, values_list):
                # Create a new dictionary merging the 'dimension_map', 'timestamp', and 'value'
                data_point = {
                    **dimension_map_dict,
                    "timestamp": timestamp,
                    "value": value,
                    "resolution": resolution,
                }

                yield data_point


def build_event_data(
    item: DataPoint,
    metric_descriptor: MetricDescriptor,
    opt_dynatrace_tenant: Tenant,
    metric_selector: MetricSelector,
):
    event_data = {
        **item,
        **{
            "metric_name": metric_descriptor["metricId"],
            "value": item["value"],
            "dynatraceTenant": opt_dynatrace_tenant,
            "metric_selector_used": metric_selector,
        },
        **({"unit": metric_descriptor["unit"]} if "unit" in metric_descriptor else {}),
    }
    return event_data


def parse_metric_selector(metric_selectors: list[str]) -> MetricSelector:
    """Parse a list of metric selectors into a string for the API call.

    Args:
        metric_selectors (list): A list of metric selectors.

    Returns:
        MetricSelector: A string of metric selectors.
    """
    return MetricSelector("\n".join(metric_selectors))


def parse_metric_selectors_from_file(file_path: Path):
    with open(file_path) as f:
        file_content = f.read()

    return parse_metric_selectors_text_area(file_content)


def parse_metric_selectors_text_area(textarea_input: str) -> list[MetricSelector]:
    """Scan line by line, if there is leading whitespace or tabs, it's a continuation of the previous line.
    Strip them and append them to the previous selector.
    @param textarea_input: The text area input
    @return: A list of metric selectors
    """

    # Combine the lines that are continuations of the previous line
    joined_sub_expressions = re.sub(re.compile(r"\n\s+:"), ":", textarea_input)

    # Split the lines into a list
    parsed_metric_selectors_str = joined_sub_expressions.splitlines()

    # Convert each string in the list to a MetricSelector
    parsed_metric_selectors = [MetricSelector(selector) for selector in parsed_metric_selectors_str]

    return parsed_metric_selectors
