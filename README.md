# Sample: Cross-Region CloudWatch Composite Alarms via Tag-Based Alarm Mirroring

Sample code accompanying the AWS Support Official article *Building cross-Region
composite alarms with Amazon CloudWatch using tag-based alarm mirroring*.

Amazon CloudWatch composite alarms can only reference alarms in the same account and
Region. This sample mirrors the state of tagged alarms from any number of source
Regions into one preferred Region, where a composite alarm can evaluate them alongside
local alarms. For example, you can alert only when an AWS Direct Connect connection is
down in **both** of a workload's Regions. One CloudFormation stack deploys everything.

> **This is sample code, for non-production usage.** You should work with your
> security and legal teams to meet your organizational security, regulatory and
> compliance requirements before deployment.

## Architecture

```
Source Region(s)                          Preferred Region
----------------                          ----------------
Tagged alarms                             EventBridge Scheduler (every minute)
  cross-region-mirror = enabled                    |
        ^                                          v
        |  1. find tagged alarms          Mirror Lambda function
        |     (Resource Groups Tagging)            |
        |  2. read state (DescribeAlarms)          |- publishes MirroredAlarmState (1 = ALARM, 0 = other)
        +------------------------------------------|- publishes PipelineHeartbeat (only if every Region
                                                   |  was read and every new mirror was created)
                                                   |- creates XR-Mirror-* alarms for new tagged alarms
                                                   v
                                          Mirror alarms + XR-Pipeline-Health
                                                   |
                                                   v
                                          Your composite alarm (any AND / OR / AT_LEAST logic)
                                          also references local alarms in this Region

No resources are created in source Regions.
```

## Prerequisites

- Existing CloudWatch alarms in one or more source Regions. The sample reads their
  state and does not modify them.
- A preferred Region where the composite alarm will live and where the stack is
  deployed. Using a workload Region keeps its alarms local and mirrors only the
  others. A separate Region isolates the composite from an event in a workload
  Region, but every alarm must then be mirrored. Source alarms keep their own
  actions in either case.
- A single AWS account. Cross-account mirroring is out of scope.
- Permissions to create IAM roles, Lambda functions, EventBridge schedules, and
  CloudWatch alarms.

## Files

| File | Purpose |
|------|---------|
| `template.yaml` | CloudFormation template: IAM role, mirror Lambda, schedule, pipeline health alarm |
| `lambda_function.py` | Fully commented reference copy of the mirror function (the same code is inline in the template) |
| `test-fixture-alarms.yaml` | Optional: creates five sample alarms and a composite in a Region for testing |

## Deploy

Deploy once, in the **preferred Region**:

```bash
aws cloudformation deploy \
  --template-file template.yaml \
  --stack-name xr-alarm-mirror \
  --parameter-overrides SourceRegions="us-west-2,eu-west-3" \
  --capabilities CAPABILITY_IAM \
  --region us-west-1
```

Or upload `template.yaml` in the CloudFormation console and set **Source Regions to
poll**. The stack completes in about two minutes. Wait for `XR-Pipeline-Health` to
reach OK before enrolling alarms.

## Parameters

| Parameter | Required | Default | Description |
|-----------|----------|---------|-------------|
| `SourceRegions` | Yes | None | Comma-separated Regions to poll for tagged alarms. Update the stack to add a Region. |
| `AlarmTagKey` | No | `cross-region-mirror` | Tag key that enrolls an alarm |
| `AlarmTagValue` | No | `enabled` | Tag value that must accompany the key |
| `MetricNamespace` | No | `CrossRegionAlarm` | Namespace for mirrored state and heartbeat metrics |
| `MirrorAlarmPrefix` | No | `XR-Mirror-` | Name prefix for automatically created mirror alarms |
| `PollRateMinutes` | No | `1` | Poll interval. Higher values add latency without reducing metric cost. |
| `HealthAlarmSnsTopicArn` | No | None | Optional SNS topic for pipeline health alarm notifications |

## Use

1. In a source Region, open an alarm and add the tag `cross-region-mirror` =
   `enabled`. Metric alarms and composite alarms can both be tagged.
2. On the next poll, a mirror alarm named `XR-Mirror-<source-region>-<alarm-name>`
   appears in the preferred Region. No other action is required.
3. Create a composite alarm in the preferred Region over the mirror alarms, any local
   alarms, and `XR-Pipeline-Health`. Always include `XR-Pipeline-Health` with `OR` at
   the top level, outside any `AND` group, so a stopped pipeline is never silent:

```
(ALARM("XR-Mirror-us-west-2-MyDXAlarm") AND ALARM("XR-Mirror-eu-west-3-MyDXAlarm"))
  OR ALARM("XR-Pipeline-Health")
```

To stop mirroring an alarm, remove its tag. Its mirror alarm is left in place
(INSUFFICIENT_DATA) for you to review and delete.

## Test

```bash
# Force a source alarm into ALARM without touching real resources
aws cloudwatch set-alarm-state --region us-west-2 \
  --alarm-name "MyDXAlarm" --state-value ALARM --state-reason "test"

# The mirror alarm and your composite follow on the next poll. Revert:
aws cloudwatch set-alarm-state --region us-west-2 \
  --alarm-name "MyDXAlarm" --state-value OK --state-reason "revert"
```

To test the failure path, set the mirror function's reserved concurrency to `0`,
confirm `XR-Pipeline-Health` and your composite fire while the mirror alarms move to
INSUFFICIENT_DATA rather than ALARM, then set reserved concurrency back to `1`.

## Cost

Cost grows with the number of alarms you mirror: one custom metric and one alarm each.
Lambda and EventBridge Scheduler usage at one invocation per minute is negligible.
See [Amazon CloudWatch pricing](https://aws.amazon.com/cloudwatch/pricing/).

## Cleanup

```bash
# 1. Delete your composite alarms, then the mirror alarms (created at runtime, not
#    owned by the stack). List them with:
aws cloudwatch describe-alarms --alarm-name-prefix "XR-Mirror-" --region us-west-1 \
  --query 'MetricAlarms[].AlarmName' --output text

# 2. Delete the stack
aws cloudformation delete-stack --stack-name xr-alarm-mirror --region us-west-1
```

Remove the `cross-region-mirror` tags from source alarms. Custom metrics expire once
datapoints stop and are no longer billed.

## Notes

- The function polls an explicit Region list so that monitoring scope is a deliberate
  decision. Add a Region by updating the stack's `SourceRegions` parameter.
- Mirror alarms use 1 out of 1 datapoint so they reflect the source alarm's state
  without applying a second evaluation. Tune the source alarm if a signal is noisy.
- The pipeline health alarm uses 3 out of 3 datapoints with missing data treated as
  breaching, so a single slow run does not page but a stopped pipeline fires within a
  few minutes.
- If a listed Region cannot be read or a mirror alarm cannot be created, the function
  still publishes the states it did read, but withholds the heartbeat, so
  `XR-Pipeline-Health` fires. The function log names the Region or alarm that failed.
- Mirror alarms are created once and are not updated. If you change the mirror alarm
  settings in the code, delete the existing mirror alarms; the next run recreates them.
- If `XR-Mirror-<source-region>-<alarm-name>` would exceed the 255-character alarm name
  limit, the name is shortened and ends in a hash of the full name. The mirror alarm's
  dimensions and description keep the full source alarm name.

## Security considerations

Two customer-owned guardrails keep the composite alarm trustworthy. Test both in a
non-production account first.

- **Control who can enroll alarms.** Anyone who can tag an alarm with the enrollment
  tag (`cross-region-mirror` by default) can enroll it. Enrolling creates a mirror
  alarm, which is billed, and feeds the alarm's state into your composites. Restrict
  `cloudwatch:TagResource`, `cloudwatch:UntagResource`, `tag:TagResources`, and
  `tag:UntagResources` for this tag key, for example with an `aws:TagKeys` or
  `aws:RequestTagKeys` condition in IAM or an SCP.
- **Protect the metric namespace.** Mirror alarms and `XR-Pipeline-Health` evaluate
  metrics in the `CrossRegionAlarm` namespace (or the namespace you set). Any principal
  in the account that can call `cloudwatch:PutMetricData` on that namespace can publish
  values that hide a real alarm or a stopped pipeline. Restrict writes to the mirror
  function's role, for example with this SCP or permissions boundary statement:

```json
{
  "Sid": "OnlyMirrorRoleWritesMirrorNamespace",
  "Effect": "Deny",
  "Action": "cloudwatch:PutMetricData",
  "Resource": "*",
  "Condition": {
    "StringEquals": { "cloudwatch:namespace": "CrossRegionAlarm" },
    "ArnNotLike": { "aws:PrincipalArn": "arn:aws:iam::*:role/xr-alarm-mirror-MirrorFunctionRole-*" }
  }
}
```

Replace `xr-alarm-mirror` with your stack name and `CrossRegionAlarm` with your
namespace.

## Related

- AWS Support Official article on re:Post (link added on publication)
- [Amazon CloudWatch composite alarms](https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/Create_Composite_Alarm.html)
- [Automate customized deployment of cross-account/cross-Region CloudWatch dashboards using tags](https://aws.amazon.com/blogs/mt/automate-customized-deployment-of-cross-account-cross-region-cloudwatch-dashboards-using-tags/): the dashboard counterpart to this alarm pattern

## Security

See [CONTRIBUTING.md](CONTRIBUTING.md#security-issue-notifications) for how to report security issues.

## License

This library is licensed under the MIT-0 License. See the [LICENSE](LICENSE) file.
