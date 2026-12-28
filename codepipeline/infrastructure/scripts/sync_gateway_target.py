"""Have the gateway re-read this app's tool list after a deploy, and fail if it can't.

The gateway target uses ListingMode DEFAULT, so the gateway keeps its own copy of the tool list.
CloudFormation only refreshes it when the target itself changes, not when a new image changes the tools.

Usage: sync_gateway_target.py <app stack name> <region>
"""
import sys
import time

import boto3

IN_PROGRESS = {"CREATING", "UPDATING", "SYNCHRONIZING"}
TIMEOUT_SECONDS = 300


def wait(client, gateway_id: str, target_id: str) -> dict:
    deadline = time.monotonic() + TIMEOUT_SECONDS
    while True:
        target = client.get_gateway_target(gatewayIdentifier=gateway_id, targetId=target_id)
        if target["status"] not in IN_PROGRESS:
            return target
        if time.monotonic() > deadline:
            sys.exit(f"Gateway target is still {target['status']} after {TIMEOUT_SECONDS}s")
        time.sleep(5)


def main(stack: str, region: str) -> None:
    stacks = boto3.client("cloudformation", region_name=region).describe_stacks(StackName=stack)["Stacks"]
    outputs = {o["OutputKey"]: o["OutputValue"] for o in stacks[0].get("Outputs", [])}
    gateway_id, target_id = outputs["GatewayId"], outputs["GatewayTargetId"]

    client = boto3.client("bedrock-agentcore-control", region_name=region)
    wait(client, gateway_id, target_id)
    client.synchronize_gateway_targets(gatewayIdentifier=gateway_id, targetIdList=[target_id])
    target = wait(client, gateway_id, target_id)
    if target["status"] != "READY":
        sys.exit(f"Gateway target is {target['status']}: {target.get('statusReasons')}")
    print(f"Gateway target {target['name']} is READY, last synchronized {target.get('lastSynchronizedAt')}")


if __name__ == "__main__":
    main(*sys.argv[1:])
