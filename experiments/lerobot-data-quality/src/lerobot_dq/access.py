"""IAM for contributors. A prefix naming convention is not access control; this policy is."""

from __future__ import annotations


def contributor_policy(bucket: str, project: str, collection: str, partition: str = "aws") -> dict:
    """Least privilege for one contributor to one collection.

    They can upload videos and manifests for this collection and read its reports.
    They cannot read or write anything belonging to another project or collection.
    """
    arn = f"arn:{partition}:s3:::{bucket}"
    scope = f"{project}/{collection}"
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Sid": "UploadVideosAndManifests",
                "Effect": "Allow",
                "Action": ["s3:PutObject", "s3:AbortMultipartUpload"],
                "Resource": [f"{arn}/uploads/{scope}/*", f"{arn}/manifests/{scope}/*"],
            },
            {
                "Sid": "ReadOwnCollection",
                "Effect": "Allow",
                "Action": "s3:GetObject",
                "Resource": [
                    f"{arn}/uploads/{scope}/*",
                    f"{arn}/manifests/{scope}/*",
                    f"{arn}/reports/{scope}/*",
                ],
            },
            {
                "Sid": "ListOwnCollection",
                "Effect": "Allow",
                "Action": "s3:ListBucket",
                "Resource": arn,
                "Condition": {
                    "StringLike": {"s3:prefix": [f"uploads/{scope}/*", f"manifests/{scope}/*", f"reports/{scope}/*"]}
                },
            },
        ],
    }
