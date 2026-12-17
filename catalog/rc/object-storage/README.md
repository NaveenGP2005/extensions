# Object storage extension

Use this extension when your workload stores, reads, lists or deletes objects in
an object store, such as an S3-compatible store like MinIO or Cloudflare R2,
Google Cloud Storage or Azure Blob Storage.

The profile comes from the code. A Condition of kind `rc.object_storage` says
which object storage API your code uses, which portable actions it performs
(`read`, `write`, `delete`, `list`), and what it fixes itself, such as
path-style addressing, a fixed bucket name, or a hardcoded Azure Storage account
name. Anything the code leaves open stays out of the Condition, and the platform
decides it. When a workload uses more than one bucket or container (for example,
reading inputs from one bucket and writing outputs to another), emit one named
`rc.object_storage` Condition per distinct bucket or container, each with its
own `access` list.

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
   using an S3-compatible endpoint (MinIO, Cloudflare R2, Ceph RGW, DigitalOcean
   Spaces), Google Cloud Storage, or Azure Blob Storage that need portable
   `access` actions (`read`, `write`, `delete`, `list`), optional `pathStyle`
   addressing or `accountName`, and explicit `configuration` environment-variable
   bindings.
2. **Multi-backend switching (`any`)**: workloads (such as Loki, GitLab, or
   cloud-agnostic storage layers) that switch across S3-compatible, Google Cloud
   Storage, and Azure Blob Storage at run time via `configuration.alternatives`,
   identifying each backend choice with `type` and an optional `selector`
   variable.

For S3 clients targeting AWS directly, profilers decide from the code alone:
emit `rc.object_storage` (`s3_compatible`) only when the code sets a custom
endpoint (`endpoint_url`, `BaseEndpoint`, `endpointOverride`, `endpoint`),
explicitly configures addressing style (`addressing_style`, `UsePathStyle`,
`forcePathStyle`), or uses a non-AWS S3 client (such as a MinIO SDK). Emit
`aws.s3` for a default Amazon S3 SDK client targeting AWS directly. Never emit
both for the same bucket.

## Interface types

| Interface type | API / backend |
| --- | --- |
| `s3_compatible` | S3-compatible HTTP APIs (MinIO, Cloudflare R2, Ceph RGW, DigitalOcean Spaces) or S3 clients with a custom endpoint or addressing style |
| `gcs` | Google Cloud Storage API |
| `azure_blob` | Azure Blob Storage API |
| `any` | Object storage where the code does not fix one protocol or switches backends at run time |

## Interface fields

| Field | Types | What it says |
| --- | --- | --- |
| `access` | all (required) | Portable actions performed on the store (`read`, `write`, `delete`, `list`), each listed once. |
| `pathStyle` | `s3_compatible` | `true` forces path-style URLs, `false` forces virtual-hosted-style URLs; leave it out unless the code sets the addressing style. |
| `bucketName` | all | Fixed bucket or container name, only when hardcoded in application code. |
| `accountName` | `azure_blob` | Fixed Azure Storage account name when hardcoded in code (including the `<account>` prefix in `https://<account>.blob.core.windows.net`). |

## Configuration

`configuration` is optional and lists only the names of environment variables
explicitly read by application code, never their values. Omit implicit AWS,
Google Cloud, and Azure core SDK default credential and region chains unless
explicitly read in code.

- Use `configuration.env` for a single set of environment variables.
- Use `configuration.alternatives` for two or more independent sets. Under
  `interface.type: any`, each item may specify `type` (`s3_compatible`, `gcs`,
  or `azure_blob`) to identify which backend that variable set configures.

Each entry has `property` (camelCase), `name` (env var name), optional
`sensitive` (`boolean`), and optional `required` (`boolean`). Known `property`
values are `bucket`, `endpoint`, `region`, `pathStyle`, `accessKey`,
`secretKey`, `accountName`, `connectionString`, `credentials`, and `selector`.
Mark `connectionString` as `sensitive: true` when it embeds an account key or
SAS token. A `selector` is the environment variable the code reads to pick which
backend to use at run time. Other camelCase property names are allowed.

## Example: S3-compatible bucket with read and write access

A Python service configures a `boto3` S3 client from environment variables
explicitly read in application code with path-style addressing so it works
against MinIO or any S3-compatible store, reading and writing artifact objects:

```python
import os
import boto3
from botocore.config import Config

bucket = os.environ["OBJECT_STORAGE_BUCKET"]
s3 = boto3.client(
    "s3",
    endpoint_url=os.environ["S3_ENDPOINT_URL"],
    region_name=os.getenv("S3_REGION"),
    aws_access_key_id=os.environ["S3_ACCESS_KEY_ID"],
    aws_secret_access_key=os.environ["S3_SECRET_ACCESS_KEY"],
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
          name: S3_REGION
        - property: accessKey
          name: S3_ACCESS_KEY_ID
          sensitive: true
          required: true
        - property: secretKey
          name: S3_SECRET_ACCESS_KEY
          sensitive: true
          required: true
```

## Example: multi-backend object storage switched at run time

A Go service switches between S3-compatible storage, Google Cloud Storage, and
Azure Blob Storage based on `STORAGE_BACKEND`, writing and reading an object on
each backend:

```go
package storage

import (
	"bytes"
	"context"
	"fmt"
	"io"
	"os"

	"cloud.google.com/go/storage"
	"github.com/Azure/azure-sdk-for-go/sdk/storage/azblob"
	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/config"
	"github.com/aws/aws-sdk-go-v2/service/s3"
)

func roundTrip(ctx context.Context, key string, payload []byte) ([]byte, error) {
	backend := os.Getenv("STORAGE_BACKEND")
	switch backend {
	case "s3":
		cfg, err := config.LoadDefaultConfig(ctx)
		if err != nil {
			return nil, err
		}
		endpoint := os.Getenv("S3_ENDPOINT_URL")
		bucket := os.Getenv("S3_BUCKET")
		client := s3.NewFromConfig(cfg, func(o *s3.Options) {
			o.BaseEndpoint = aws.String(endpoint)
		})
		if _, err := client.PutObject(ctx, &s3.PutObjectInput{
			Bucket: aws.String(bucket), Key: aws.String(key), Body: bytes.NewReader(payload),
		}); err != nil {
			return nil, err
		}
		out, err := client.GetObject(ctx, &s3.GetObjectInput{
			Bucket: aws.String(bucket), Key: aws.String(key),
		})
		if err != nil {
			return nil, err
		}
		defer out.Body.Close()
		return io.ReadAll(out.Body)

	case "gcs":
		client, err := storage.NewClient(ctx)
		if err != nil {
			return nil, err
		}
		defer client.Close()
		bkt := client.Bucket(os.Getenv("GCS_BUCKET"))
		wc := bkt.Object(key).NewWriter(ctx)
		if _, err := wc.Write(payload); err != nil {
			return nil, err
		}
		if err := wc.Close(); err != nil {
			return nil, err
		}
		rc, err := bkt.Object(key).NewReader(ctx)
		if err != nil {
			return nil, err
		}
		defer rc.Close()
		return io.ReadAll(rc)

	case "azure":
		client, err := azblob.NewClientFromConnectionString(os.Getenv("AZURE_STORAGE_CONNECTION_STRING"), nil)
		if err != nil {
			return nil, err
		}
		container := os.Getenv("AZURE_STORAGE_CONTAINER")
		if _, err := client.UploadBuffer(ctx, container, key, payload, &azblob.UploadBufferOptions{}); err != nil {
			return nil, err
		}
		get, err := client.DownloadStream(ctx, container, key, nil)
		if err != nil {
			return nil, err
		}
		retryReader := get.NewRetryReader(ctx, &azblob.RetryReaderOptions{})
		defer retryReader.Close()
		return io.ReadAll(retryReader)

	default:
		return nil, fmt.Errorf("unsupported STORAGE_BACKEND: %q", backend)
	}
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
      access: [read, write]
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
              name: S3_ENDPOINT_URL
              required: true
        - type: gcs
          env:
            - property: selector
              name: STORAGE_BACKEND
              required: true
            - property: bucket
              name: GCS_BUCKET
              required: true
        - type: azure_blob
          env:
            - property: selector
              name: STORAGE_BACKEND
              required: true
            - property: bucket
              name: AZURE_STORAGE_CONTAINER
              required: true
            - property: connectionString
              name: AZURE_STORAGE_CONNECTION_STRING
              sensitive: true
              required: true
```

## What this extension does not say

It does not hold endpoint URLs, credentials, or cloud account IDs, and it does
not model creating or deleting buckets and containers, pre-signed URLs or SAS
tokens, versioned object access, or bucket lifecycle and CORS policies. A bucket
or container name appears in `bucketName` (and an Azure Storage account name in
`accountName`) only when hardcoded in application code.
