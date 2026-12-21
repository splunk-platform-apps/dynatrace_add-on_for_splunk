import json
import os
import sys
import time
import uuid

import import_declare_test  # noqa: F401 - load the add-on's bundled libraries first
from splunklib import modularinput as smi
from splunktaucclib.modinput_wrapper import base_modinput as base_mi

import util

bin_dir = os.path.basename(__file__)


class ModInputdynatrace_timeseries_single_metric(base_mi.BaseModInput):

    def __init__(self):
        use_single_instance = False
        self.correlation_id = uuid.uuid4()
        super(ModInputdynatrace_timeseries_single_metric, self).__init__("splunk_ta_dynatrace",
                                                                         "dynatrace_timeseries_single_metric",
                                                                         use_single_instance)
        self.global_checkbox_fields = None

    def get_scheme(self):
        """overloaded splunklib modularinput method"""
        scheme = super(ModInputdynatrace_timeseries_single_metric, self).get_scheme()
        scheme.title = ("Dynatrace Timeseries Single Metric")
        scheme.description = (
            "Go to the add-on\'s configuration UI and configure modular inputs under the Inputs menu.")
        scheme.use_external_validation = True
        scheme.streaming_mode_xml = True

        scheme.add_argument(smi.Argument("name", title="Name",
                                         description="",
                                         required_on_create=True))

        """
        For customized inputs, hard code the arguments here to hide argument detail from users.
        For other input types, arguments should be get from input_module. Defining new input types could be easier.
        """
        scheme.add_argument(smi.Argument("dynatrace_account", title="Dynatrace Account",
                                         description="",
                                         required_on_create=True,
                                         required_on_edit=False))
        scheme.add_argument(smi.Argument("dynatrace_collection_interval", title="Dynatrace Collection Interval",
                                         description="Relative timeframe passed to Dynatrace API. Timeframe of data to be collected at each polling interval.",
                                         required_on_create=True,
                                         required_on_edit=False))
        scheme.add_argument(smi.Argument("dynatrace_metric", title="Dynatrace Metric",
                                         description="https://www.dynatrace.com/support/help/dynatrace-api/timeseries/how-do-i-fetch-the-metrics-of-monitored-entities/#available-timeseries",
                                         required_on_create=True,
                                         required_on_edit=False))
        scheme.add_argument(smi.Argument("aggregation_type", title="Aggregation Type",
                                         description="",
                                         required_on_create=True,
                                         required_on_edit=False))

        return scheme

    def get_app_name(self):
        return "Splunk_TA_Dynatrace"

    def validate_input(self, definition):
        pass

    def collect_events(helper, ew):
        verify = util.get_ssl_certificate_verification(helper)
        account = helper.get_arg("dynatrace_account")
        opt_dynatrace_tenant = util.parse_url(account["username"])
        headers = util.prepare_dynatrace_headers(account["password"])
        opt_dynatrace_metric = helper.get_arg('dynatrace_metric')
        opt_aggregation_type = helper.get_arg('aggregation_type')
        opt_dynatrace_collection_interval = helper.get_arg('dynatrace_collection_interval')

        api_url = opt_dynatrace_tenant + '/api/v1/timeseries'
        parameters = {'queryMode': 'total',
                      'relativeTime': opt_dynatrace_collection_interval,
                      'aggregationType': opt_aggregation_type,
                      'timeseriesId': opt_dynatrace_metric
                      }
        hecTime = 0

        response = util.legacy_get(helper, api_url, headers, verify, parameters)
        if response is None:
            return

        data = response.json()

        entityDict = data["result"]["entities"]
        timeseriesId = data["result"]["timeseriesId"]
        aggregationType = data["result"]["aggregationType"]
        unit = data["result"]["unit"]

        resultDict = {}

        for entityKeyList, results in data["result"]["dataPoints"].items():
            entities = entityKeyList.split(", ")

            for entity in entities:
                entityTypeName, entityId = entity.split("-")
                entityTypeLabel = entityTypeName.lower() + "Id"
                resultDict.update({entityTypeLabel: entityId})
                entityNameLabel = entityTypeName.lower() + "Name"
                resultDict.update({entityNameLabel: entityDict[entity]})

            for result in results:
                eventTimeStr = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(result[0] / 1000))
                hecTime = result[0] / 1000
                resultValue = result[1]
                resultDict.update({"timestamp": eventTimeStr})
                resultDict.update({"value": resultValue})
                resultDict.update({"aggregation": aggregationType})
                resultDict.update({"unit": unit})
                resultDict.update({"timeseriesId": timeseriesId})

                HECEvent = json.dumps(resultDict, sort_keys=True)
                event = helper.new_event(data=HECEvent, time=hecTime, host=None, index=None, source=None,
                                         sourcetype=None, done=True, unbroken=True)
                ew.write_event(event)

        #   Save the name of the Dynatrace Server that this data came from
        event = helper.new_event(data='{"dynatrace_server":"' + opt_dynatrace_tenant + '"}', time=hecTime, host=None,
                                 index=None, source=None, sourcetype=None, done=True, unbroken=True)
        ew.write_event(event)

    def get_account_fields(self):
        account_fields = []
        account_fields.append("dynatrace_account")
        return account_fields

    def get_checkbox_fields(self):
        checkbox_fields = []
        checkbox_fields.append("ssl_certificate_verification")
        return checkbox_fields

    def get_global_checkbox_fields(self):
        if self.global_checkbox_fields is None:
            checkbox_name_file = os.path.join(bin_dir, 'global_checkbox_param.json')
            try:
                if os.path.isfile(checkbox_name_file):
                    with open(checkbox_name_file, 'r') as fp:
                        self.global_checkbox_fields = json.load(fp)
                else:
                    self.global_checkbox_fields = []
            except Exception as e:
                self.log_error('Get exception when loading global checkbox parameter names. ' + str(e))
                self.global_checkbox_fields = []
        return self.global_checkbox_fields


if __name__ == "__main__":
    exitcode = ModInputdynatrace_timeseries_single_metric().run(sys.argv)
    sys.exit(exitcode)
