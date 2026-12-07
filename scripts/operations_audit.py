"""Read-only deployed evidence collection. Run with authorized AWS credentials."""
import argparse, json, time
from datetime import datetime, timezone
import boto3


def main():
    p = argparse.ArgumentParser()
    p.add_argument('--region', default='ap-south-1')
    p.add_argument('--environment', default='dev', choices=['dev','test','prod'])
    args = p.parse_args()
    session = boto3.Session(region_name=args.region)
    cf = session.client('cloudformation')
    result = {'timestamp': datetime.now(timezone.utc).isoformat(), 'stacks': {}, 'tables': {}}
    env = args.environment
    names = [f'medislot-{n}-{env}' for n in ('network','data','iam','auth','api','workflows','doctor-dashboard')]
    for name in names:
        drift_id = cf.detect_stack_drift(StackName=name)['StackDriftDetectionId']
        for _ in range(120):
            status = cf.describe_stack_drift_detection_status(StackDriftDetectionId=drift_id)
            if status['DetectionStatus'] != 'DETECTION_IN_PROGRESS':
                break
            time.sleep(5)
        result['stacks'][name] = {k: status.get(k) for k in ('DetectionStatus','StackDriftStatus','DriftedStackResourceCount')}
    ddb = session.client('dynamodb')
    for page in cf.get_paginator('list_stack_resources').paginate(StackName=f'medislot-data-{env}'):
        for resource in page['StackResourceSummaries']:
            if resource['ResourceType'] == 'AWS::DynamoDB::Table':
                name = resource['PhysicalResourceId']
                result['tables'][name] = ddb.describe_continuous_backups(TableName=name)['ContinuousBackupsDescription']['PointInTimeRecoveryDescription']
    db = session.client('rds').describe_db_instances(DBInstanceIdentifier=f'medislot-{env}-mysql')['DBInstances'][0]
    result['rds'] = {k: db.get(k) for k in ('BackupRetentionPeriod','LatestRestorableTime','MultiAZ','DBInstanceStatus')}
    cw = session.client('cloudwatch')
    result['alarms'] = [{k: a.get(k) for k in ('AlarmName','StateValue','AlarmActions')} for page in cw.get_paginator('describe_alarms').paginate(AlarmNamePrefix=f'medislot-{env}-') for a in page['MetricAlarms']]
    print(json.dumps(result, default=str, indent=2))
    if any(v['DetectionStatus'] != 'DETECTION_COMPLETE' or v['StackDriftStatus'] != 'IN_SYNC' for v in result['stacks'].values()):
        raise SystemExit(1)

if __name__ == '__main__':
    main()
