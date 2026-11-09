# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Cross-Region CloudWatch alarm mirror.

Polls tagged alarms in source Regions, publishes their state as custom
metrics in the preferred Region, and creates a mirror alarm for each.
Deployed by template.yaml; this file is the readable, fully commented
reference copy of the same code.
"""
import hashlib
import os

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

# The tag that enrolls a source alarm into mirroring.
TAG_KEY = os.environ["ALARM_TAG_KEY"]
TAG_VALUE = os.environ["ALARM_TAG_VALUE"]
# Regions to read tagged alarms from. No resources are created in them.
SOURCE_REGIONS = [r.strip() for r in os.environ["SOURCE_REGIONS"].split(",")]
# The only namespace the IAM policy allows this function to write to.
NAMESPACE = os.environ["METRIC_NAMESPACE"]
# Mirror alarms carry this prefix; IAM scopes alarm creation to it.
MIRROR_PREFIX = os.environ["MIRROR_PREFIX"]
# CloudWatch alarm names are limited to 255 characters.
MAX_ALARM_NAME = 255
# AWS API errors that mark one Region or one alarm as failed for this run.
API_ERRORS = (BotoCoreError, ClientError)
# Short timeouts and few retries for source Regions, so an unreachable Region
# fails within seconds instead of consuming the function timeout and
# preventing the healthy Regions from publishing.
SOURCE_CONFIG = Config(connect_timeout=2, read_timeout=5,
                       retries={"total_max_attempts": 2, "mode": "standard"})

# Client for the preferred Region, where metrics and mirrors are created.
cw_local = boto3.client("cloudwatch")
# Per-Region clients are created once and reused across invocations.
_clients = {}


def clients(region):
    """Return cached (tagging, cloudwatch) clients for a source Region."""
    if region not in _clients:
        _clients[region] = (
            boto3.client("resourcegroupstaggingapi", region_name=region,
                         config=SOURCE_CONFIG),
            boto3.client("cloudwatch", region_name=region, config=SOURCE_CONFIG),
        )
    return _clients[region]


def mirror_name(alarm_name, source_region):
    """Return the mirror alarm name, kept within the 255-character limit.

    Long names are truncated and end in a hash of the full name, so the
    mirror stays unique. Its dimensions and description keep the full
    source alarm name.
    """
    name = f"{MIRROR_PREFIX}{source_region}-{alarm_name}"
    if len(name) <= MAX_ALARM_NAME:
        return name
    digest = hashlib.sha256(name.encode()).hexdigest()[:8]
    return f"{name[:MAX_ALARM_NAME - 9]}-{digest}"


def collect(source_region):
    """Return (alarm_name, value) for every tagged alarm in one Region."""
    tagging, cw = clients(source_region)

    # 1. Find enrolled alarms in bulk. Metric alarms and composite alarms
    #    share the cloudwatch:alarm resource type, so both are returned.
    names = []
    paginator = tagging.get_paginator("get_resources")
    for page in paginator.paginate(
        TagFilters=[{"Key": TAG_KEY, "Values": [TAG_VALUE]}],
        ResourceTypeFilters=["cloudwatch:alarm"],
    ):
        for resource in page["ResourceTagMappingList"]:
            # Alarm ARN format: arn:aws:cloudwatch:region:account:alarm:Name
            names.append(resource["ResourceARN"].split(":alarm:", 1)[1])

    # 2. Read current states in batches of 100, the API maximum.
    #    AlarmTypes must list CompositeAlarm explicitly; omitting the
    #    parameter returns metric alarms only.
    results = []
    for i in range(0, len(names), 100):
        resp = cw.describe_alarms(
            AlarmNames=names[i:i + 100],
            AlarmTypes=["MetricAlarm", "CompositeAlarm"],
            MaxRecords=100,
        )
        for alarm in resp.get("MetricAlarms", []) + resp.get("CompositeAlarms", []):
            # ALARM maps to 1. OK and INSUFFICIENT_DATA map to 0.
            value = 1.0 if alarm["StateValue"] == "ALARM" else 0.0
            results.append((alarm["AlarmName"], value))
    return results


def reconcile_mirror_alarms(discovered):
    """Create a mirror alarm for each tagged alarm that lacks one.

    Mirrors are created, never updated or deleted: removing a tag stops
    mirroring and leaves its mirror in INSUFFICIENT_DATA for manual review.
    Returns (created, failed) counts.
    """
    # One read lists existing mirrors, so unchanged runs make no writes.
    existing = set()
    paginator = cw_local.get_paginator("describe_alarms")
    for page in paginator.paginate(AlarmNamePrefix=MIRROR_PREFIX):
        for alarm in page["MetricAlarms"]:
            existing.add(alarm["AlarmName"])

    created = failed = 0
    for alarm_name, source_region in discovered:
        name = mirror_name(alarm_name, source_region)
        if name in existing:
            continue  # mirror already exists; nothing to do
        # Settings explained in Step 6: a binary 1-of-1 reflection of ALARM
        # versus not ALARM, Maximum so an ALARM datapoint is not averaged
        # away, and missing data left missing so the health alarm is the
        # only signal for a stopped pipeline.
        try:
            cw_local.put_metric_alarm(
                AlarmName=name,
                AlarmDescription=f"Mirrors alarm '{alarm_name}' in {source_region}",
                Namespace=NAMESPACE,
                MetricName="MirroredAlarmState",
                Dimensions=[
                    {"Name": "AlarmName", "Value": alarm_name},
                    {"Name": "SourceRegion", "Value": source_region},
                ],
                Statistic="Maximum",
                Period=60,
                EvaluationPeriods=1,
                DatapointsToAlarm=1,
                Threshold=1.0,
                ComparisonOperator="GreaterThanOrEqualToThreshold",
                TreatMissingData="missing",
            )
            created += 1
        except API_ERRORS as err:
            # One alarm that cannot be mirrored does not stop the others.
            print(f"Could not create mirror {name}: {err}")
            failed += 1
    return created, failed


def lambda_handler(event, context):
    """Poll every source Region, publish all states, and create any
    mirror alarms that are missing."""
    metric_data = []
    discovered = []     # (alarm_name, source_region) pairs seen this run
    failed_regions = []  # source Regions that could not be read this run
    for source_region in SOURCE_REGIONS:
        try:
            states = collect(source_region)
        except API_ERRORS as err:
            # One failing Region does not stop the healthy Regions from
            # publishing; the missing heartbeat reports the failure.
            print(f"Could not read {source_region}: {err}")
            failed_regions.append(source_region)
            continue
        for alarm_name, value in states:
            discovered.append((alarm_name, source_region))
            # One metric per source alarm, keyed by name and Region.
            metric_data.append({
                "MetricName": "MirroredAlarmState",
                "Dimensions": [
                    {"Name": "AlarmName", "Value": alarm_name},
                    {"Name": "SourceRegion", "Value": source_region},
                ],
                "Value": value,
                "Unit": "Count",
            })

    created, failed_mirrors = reconcile_mirror_alarms(discovered)

    # The heartbeat is published only when every listed Region was read and
    # every missing mirror was created. Otherwise the pipeline health alarm
    # fires, and the function log names what failed.
    if not failed_regions and not failed_mirrors:
        metric_data.append(
            {"MetricName": "PipelineHeartbeat", "Value": 1.0, "Unit": "Count"})

    # PutMetricData accepts at most 1,000 entries per call.
    for i in range(0, len(metric_data), 1000):
        cw_local.put_metric_data(
            Namespace=NAMESPACE, MetricData=metric_data[i:i + 1000])

    return {
        "published": len(metric_data),
        "mirrorsCreated": created,
        "mirrorsFailed": failed_mirrors,
        "failedRegions": failed_regions,
    }
