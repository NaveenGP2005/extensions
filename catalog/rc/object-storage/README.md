# Object storage extension

Use this extension when your workload stores, reads, lists or deletes objects in
an object store, such as Amazon S3, an S3-compatible store like MinIO or
Cloudflare R2, Google Cloud Storage or Azure Blob Storage.

The profile comes from the code. A Condition of kind `rc.object_storage` says
which object storage API your code uses, which portable actions it performs
(`read`, `write`, `delete`, `list`), and what it fixes itself, such as
path-style addressing or a hardcoded bucket name. Anything the code leaves open
stays out of the Condition, and the platform decides it.

The first release is [`0.1.0`](releases/0.1.0/runtimeconditions.extension.yaml).

## Relationship to `aws.s3`

[`aws.s3`](../../aws/s3/README.md) describes an AWS-specific workload bound to
Amazon S3 API operations: it lists exact S3 API operation names (for example
`PutObject`, `GetObject`, `CreateMultipartUpload`, `ListDirectoryBuckets`),
supports AWS-specific concepts (`service`, `object_lambda`), and omits
configuration and credential environment variables because AWS SDKs use their
standard AWS credential/region chain. While a downstream adapter may fulfill
`aws.s3` with an S3-compatible store, `aws.s3`'s vocabulary itself models Amazon
S3.

`rc.object_storage` is vendor-neutral and covers two portable patterns that
`aws.s3` does not address:

1. **Single-API portability (`s3_compatible`, `gcs`, `azure_blob`)**: workloads
   written against one object-store API (such as S3-compatible clients targeting
   AWS S3, MinIO, Cloudflare R2, or Ceph RGW) that need portable `access`
   permissions (`read`, `write`, `delete`, `list`), optional `pathStyle`
   addressing, and explicit `configuration` environment-variable bindings for
   bucket, endpoint, region, and credentials.
2. **Multi-backend switching (`any`)**: workloads (such as Loki, GitLab, or
   cloud-agnostic storage layers) that switch across S3-compatible, Google Cloud
   Storage, and Azure Blob Storage at run time via `configuration.alternatives`,
   identifying each backend choice with `type` and an optional `selector`
   variable.

Use `aws.s3` when an adapter needs exact Amazon S3 API operation granularity
for AWS IAM policies or S3-only features; use `rc.object_storage` when your
workload is portable across object-storage providers or multi-backend
configurations.

## Interface types

| Interface type | API / backend |
| --- | --- |
| `s3_compatible` | Amazon S3 or S3-compatible HTTP APIs (MinIO, Cloudflare R2, Ceph RGW, DigitalOcean Spaces) |
| `gcs` | Google Cloud Storage API |
| `azure_blob` | Azure Blob Storage API |
| `any` | Object storage where the code does not fix one protocol or switches backends at run time |

## Interface fields

| Field | Types | What it says |
| --- | --- | --- |
| `access` | all (required) | Portable actions performed on the store (`read`, `write`, `delete`, `list`), each listed once. |
| `pathStyle` | `s3_compatible` | `true` when path-style S3 addressing is required (common with MinIO or local S3 endpoints). |
| `bucketName` | all | Fixed bucket or container name, only when hardcoded in application code. |

## Configuration

`configuration` is optional and lists only the names of environment variables
read by your code or SDK, never their values.

- Use `configuration.env` for a single set of environment variables.
- Use `configuration.alternatives` for two or more independent sets. Under
  `interface.type: any`, each item may specify `type` (`s3_compatible`, `gcs`,
  or `azure_blob`) to identify which backend that variable set configures.

Each entry has `property` (camelCase), `name` (env var name), optional
`sensitive` (`boolean`), and optional `required` (`boolean`). Known `property`
values are `bucket`, `endpoint`, `region`, `pathStyle`, `accessKey`,
`secretKey`, `credentials`, and `selector`. Other camelCase property names are
allowed.

## Example: S3-compatible bucket with read and write access

A Python service configures a `boto3` S3 client from environment variables with
path-style addressing so it works seamlessly against MinIO as well as AWS S3,
reading and writing artifact objects:

```python
import os
import boto3
from botocore.config import Config

bucket = os.environ["OBJECT_STORAGE_BUCKET"]
s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["S3_ENDPOINT_URL"],
    region_name=os.getenv("AWS_REGION"),
    aws_access_key_id=os.environ["AWS_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["AWS_SECRET_ACCESS_KEY"],
    config=Config(s3={"addressing_style": "path"}),
)

s3.put_object(Bucket=bucket, Key="reports/daily.json", Body=b"{}")
obj = s3.get_object(Bucket=bucket, Key="reports/daily.json")
```

This is the [resulting profile](examples/bucket-read-write-profile.yaml):

```yaml
apiVersion: runtimeconditions.io/v1alpha1
kind: RuntimeConditionsProfile
metadata:
  name: bucket-read-write
workload:
  uri: https://example.com/bucket-read-write
extensions:
  - https://runtimeconditions.io/extensions/rc/object-storage/0.1.0/runtimeconditions.extension.yaml:0.1.0
conditions:
  - name: artifacts-bucket
    kind: rc.object_storage
    interface:
      type: s3_compatible
      access: [read, write]
      pathStyle: true
    configuration:
      env:
        - property: bucket
          name: OBJECT_STORAGE_BUCKET
          required: true
        - property: endpoint
          name: S3_ENDPOINT_URL
          required: true
        - property: region
          name: AWS_REGION
        - property: accessKey
          name: AWS_ACCESS_KEY_ID
          sensitive: true
          required: true
        - property: secretKey
          name: AWS_SECRET_ACCESS_KEY
          sensitive: true
          required: true
```

## Example: multi-backend object storage switched at run time

A Go service switches between S3-compatible storage, Google Cloud Storage, and
Azure Blob Storage based on `STORAGE_BACKEND`, performing reads, writes,
listings, and deletes:

```go
switch os.Getenv("STORAGE_BACKEND") {
case "s3":
	// Uses S3_BUCKET, optional S3_ENDPOINT, AWS_REGION, AWS_ACCESS_KEY_ID, AWS_SECRET_ACCESS_KEY
	return newS3Store(os.Getenv("S3_BUCKET"), os.Getenv("S3_ENDPOINT"))
case "gcs":
	// Uses GCS_BUCKET and optional GOOGLE_APPLICATION_CREDENTIALS
	return newGCSStore(os.Getenv("GCS_BUCKET"))
case "azure":
	// Uses AZURE_CONTAINER and AZURE_STORAGE_ACCOUNT_URL
	return newAzureBlobStore(os.Getenv("AZURE_CONTAINER"), os.Getenv("AZURE_STORAGE_ACCOUNT_URL"))
}
```

This is the [resulting profile](examples/multi-backend-storage-profile.yaml):

```yaml
apiVersion: runtimeconditions.io/v1alpha1
kind: RuntimeConditionsProfile
metadata:
  name: multi-backend-storage
workload:
  uri: https://example.com/multi-backend-storage
extensions:
  - https://runtimeconditions.io/extensions/rc/object-storage/0.1.0/runtimeconditions.extension.yaml:0.1.0
conditions:
  - name: object-store
    kind: rc.object_storage
    interface:
      type: any
      access: [read, write, list, delete]
    configuration:
      alternatives:
        - type: s3_compatible
          env:
            - property: selector
              name: STORAGE_BACKEND
              required: true
            - property: bucket
              name: S3_BUCKET
              required: true
            - property: endpoint
              name: S3_ENDPOINT
            - property: region
              name: AWS_REGION
            - property: accessKey
              name: AWS_ACCESS_KEY_ID
              sensitive: true
            - property: secretKey
              name: AWS_SECRET_ACCESS_KEY
              sensitive: true
        - type: gcs
          env:
            - property: selector
              name: STORAGE_BACKEND
              required: true
            - property: bucket
              name: GCS_BUCKET
              required: true
            - property: credentials
              name: GOOGLE_APPLICATION_CREDENTIALS
              sensitive: true
        - type: azure_blob
          env:
            - property: selector
              name: STORAGE_BACKEND
              required: true
            - property: bucket
              name: AZURE_CONTAINER
              required: true
            - property: endpoint
              name: AZURE_STORAGE_ACCOUNT_URL
              required: true
```

## What this extension does not say

It does not hold endpoint URLs, credentials, or cloud account IDs, and it does
not enumerate provider-specific IAM actions or bucket lifecycle/CORS policies.
A bucket name appears in `bucketName` only when hardcoded in application code.

