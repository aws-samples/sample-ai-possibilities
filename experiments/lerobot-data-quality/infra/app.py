#!/usr/bin/env python3
"""CDK app. Settings come from cdk.json context and can be overridden with `-c name=value`."""

import os

import aws_cdk as cdk
from stack import LerobotDqStack, Settings

app = cdk.App()
LerobotDqStack(
    app,
    app.node.get_context("stackName"),
    settings=Settings.from_context(app.node),
    # Deploys to whatever account and Region the CLI credentials point at.
    env=cdk.Environment(account=os.environ.get("CDK_DEFAULT_ACCOUNT"), region=os.environ.get("CDK_DEFAULT_REGION")),
    description="Audit robot episode recordings with TwelveLabs Pegasus on Amazon Bedrock",
)
app.synth()
