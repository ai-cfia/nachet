# Reviewed dataset releases (MLOps)

This standalone project prepares, publishes and reads reviewed training datasets.
The database owns release metadata, image membership and reviewed labels. Blob
storage holds the prepared detection PNGs and generated classification crops.
`DatasetController` generates COCO, membership, metadata and manifest JSON from
those database records when requested. JSON exports are outputs, not separately
maintained release inputs.

The publisher, registry, migrations, readers and tests belong to MLOps and do not
import the backend application. The external detector trainer is unchanged; the
reader is its integration point.

Storage providers come from the standalone `nachet-blob==0.1.1` project in
[`mlops/blob`](../blob/README.md), installed as a local editable dependency.
Its `blob` module is a temporary copy of `backend/app/blob/`.
`DatasetController` uses `BlobStorageAdapter`, which delegates to that module's
`BlobStorageInterface` and S3/Azure implementations. Dataset-specific extensions
in `dataset_release/providers/` preserve atomic create-only publication, SDK
credential-chain support, Azure connection strings, and connection/stream cleanup.
They use inheritance while leaving the reviewed shared `blob` package unchanged.
The worker adapter keeps synchronous SDK calls off the controller event loop. See
[the copy's provenance and differences](../blob/PROVENANCE.md) for the future
extraction into `nachet/common`; the backend source remains unchanged.

Keep `mlops/blob/` beside `mlops/datasets/` when checking out, copying or mounting
the source for a job. `uv sync --locked` installs both projects. The dataset
wheel contains `dataset_release` and its `utility` helpers; deployments that
install wheels must also supply the matching standalone `nachet-blob` wheel.
The dataset project explicitly declares the Azure Core, boto3, botocore, and
Loguru dependencies used by its provider extensions.

Run `uv sync --locked` and `uv run --no-sync python -I -m pytest` from this
directory. FiftyOne is a runtime dependency for curation and export.
Hugging Face Datasets is test-only. The provider
publication/readback tests construct both S3 and Azure adapters through
`BlobStorageAdapter.from_environment()`, using deterministic SDK transports.
CI additionally builds and installs both wheels in a separate environment,
checks dependency compatibility, and runs `tests/check_install.py` to verify
provider inheritance and the CLI without backend or legacy imports. These local
checks do not contact live storage services.

Set `DATASET_TEST_MONGO_URI` to a disposable MongoDB instance to run the
FiftyOne integration tests; without it, those tests skip.

## Database entities and files

| Entity | Stored information |
| --- | --- |
| `dataset_release` | Name/version, author, description, dates, previous version, PNG conversion revision, crop option/recipe, reviewed COCO categories/annotations and extra attributes, statistics, status and checksums. |
| `dataset_membership` | Release reference, image order and COCO ID, exact exported filename, PNG SHA-256, dimensions, split, sources, extra image attributes and verified byte size. |
| `dataset_crop` | Release reference, annotation ID, output order, pixel rectangle, crop SHA-256 and byte size. Image, category and split are derived from reviewed labels and membership. |

COCO categories, annotations and extensible source attributes retain their JSON
structure in database columns. The release metadata fields and per-image
membership are stored as entities rather than repeated inside a stored release
specification. Array order is preserved because it contributes to release identity.
Images with identical PNG bytes can retain separate COCO IDs and provenance.

```text
<dataset bucket>/
  png/detection/<sha256>.png          # prepared images, uploaded beforehand
  png/classification/<sha256>.png     # crops generated during publication
```

New releases do not upload `coco.json` or `release.json`. Their familiar
`releases/<name>/<version>/...` keys identify generated documents; they are not
physical blob locations. Use the controller or the `export` command to obtain
them. The existing manifest hash and training-reference fields remain available
for pinning and integrity checks.

Registrations created before migration `c83f26d5ea02` retain their original blob
snapshots and hashes. They are marked `database_backed=false` and continue to be
read through the legacy snapshot path. The migration does not copy old JSON into
new entities or rewrite blobs. Complete old staging releases with the previous
runtime, or its original `ReleaseSpec` through the library API, before retiring
that workflow. New releases use the database workflow below.

## Migration runbook

Run from `mlops/datasets/` and install the locked dependencies:

```bash
uv sync --locked
```

Set `DATASET_DATABASE_URL` to an explicit async SQLAlchemy URL, such as
`postgresql+psycopg://<user>:<password>@<host>/<database>`. PostgreSQL defaults to
schema `nachet_datasets`; `DATASET_REGISTRY_SCHEMA` can select another existing
MLOps schema. Provision its role and permissions beforehand. Local testing can
use `sqlite+aiosqlite:///dataset-registry.local` without a schema.
Settings load from the environment, `.env`, or `DATASET_ENV_FILE`.

Before upgrading an existing registry:

1. Stop publisher/preparation jobs and back up the registry database. Retain the
   existing dataset blobs for legacy releases.
2. Confirm the selected registry and current revision:

   ```bash
   uv run alembic -c alembic.ini current
   ```

3. Apply the standalone migrations:

   ```bash
   uv run alembic -c alembic.ini upgrade head
   uv run alembic -c alembic.ini current
   ```

   Expect revision `c83f26d5ea02`. It follows `a895d501ea01`, extends
   `dataset_release`, allows `draft` status, and creates `dataset_membership` and
   `dataset_crop`. Existing registrations remain intact and use their legacy
   snapshot path. No blob reads or writes occur during migration.
4. Check the tables in the selected MLOps schema, then validate an existing ready
   release with its saved manifest hash before restarting jobs.

These commands run only the standalone MLOps migration history, not backend
migrations. Argo CD does not invoke them automatically. Publication does not
create schemas, tables, buckets or permissions. This change has not been applied
to a live server.

Downgrading to `a895d501ea01` is supported only while no database-backed releases
exist. Once new entities have been created, downgrading would discard the source
of truth; the migration refuses it. Roll back by restoring the pre-upgrade backup
and previous runtime instead. Do not delete new rows merely to bypass that guard.

## Create release metadata

Register metadata once in the database, using CLI options or
`DatasetController.create_release(ReleaseDefinition(...))`:

```bash
uv run python -m dataset_release --container training-datasets \
  create reviewed-seeds v1 --author reviewer \
  --conversion-revision <image-preparation-revision> \
  --description "Reviewed seed images" --dataset-cutoff-date 2026-11-02
```

Record the revision used to prepare the PNGs. Optional `--previous-version`
records a prior-version reference. `--generate-crops` enables classification
crops at publication. Without it, the release remains detector-only. A
classifier-ready release must generate crops. Creation reserves a unique name
and version with status `draft`. There is no metadata JSON input or template to
keep in sync.

Each release needs explicit `train`, `validation` or `test` membership before
export. Curators can assign it in the FiftyOne dataset-utilities workflow before
exporting reviewed labels. Known `specimen_group` values crossing splits emit a
warning because sample-level splitting can leak related specimens between
evaluation sets; publication is not blocked. Duplicate image paths across splits
remain invalid. Neither the exporter nor the publisher invents splits or specimen
identities. PNG hashes identify the exact saved file bytes, including PNG
encoding. The publisher verifies those bytes against
`png/detection/<sha256>.png` in the selected container.

## Curate imported FiftyOne datasets

Label merging and split assignment happen after samples are registered in
FiftyOne. They live in `dataset_curation/` and use the same
`nachet-dataset-release` image as the release workflows. The curation workflow
overrides the image's default release command to run the curation modules.
See [preparation documentation](../preparation/README.md#post-registration-dataset-curation)
for the registration step that precedes curation.

Deploy `nachet-dataset-utilities` from
`mlops/workflows/dataset-utilities-workflow-template.yaml` with the shared
dataset image. The Argo CD-managed Kustomize deployment should include the new
template and remove `nachet-label-set-merge`. Removing the old manifest from
kustomization does not delete an already-deployed resource; delete it explicitly
after the new template is available:

```bash
kubectl delete workflowtemplate nachet-label-set-merge \
  -n argo-workflows --ignore-not-found
```

The merge operation keeps its existing behavior: copy verified detections from
the ordered source fields into a new field. On each sample it skips a box if its
intersection over union (IoU) with a kept box from an earlier field exceeds 95%.
Matching uses box coordinates regardless of class. Exactly 95% overlap keeps
both boxes.

All operations default to disabled. Choose audit, repair, merge, split, or a
combination. A run with no operation enabled fails validation before mutating
the dataset. Split-only runs must name one existing detection field. When merge
and split are enabled, audit and optional repair run after merge and before
split; split targets the new merged destination field.

The same workflow can run a bounding-box and split audit. By default the audit
does not change labels. It reports sample and detection counts, invalid boxes
grouped by reason, existing
sample-level split values, and up to 20 examples with sample ID, detection ID,
label field, label, normalized box, and a suggested clipped box. An empty
`audit-label-sets` JSON array audits every FiftyOne `Detections` field. A
nonempty array limits the scan. A normal audit fails the step when invalid boxes
are found, so split and other later steps cannot continue with known bad
coordinates. When merge is enabled, the merged field already exists at this
point; rerun the audit/repair-only workflow against that field rather than
attempting to recreate it.
Set `audit-tag-issues=true` to tag invalid detections for review in the FiftyOne
App; the default `bbox-needs-repair` tag can be changed with `box-issue-tag`.
When audit and repair are enabled together, the workflow automatically enables
audit tagging so repair can consume those tags.

### Audit boxes and existing splits

```bash
argo submit -n argo-workflows --from workflowtemplate/nachet-dataset-utilities \
  -p dataset-name=collection-01-review \
  -p audit-enabled=true \
  -p 'audit-label-sets=["boxes_combined"]' \
  -p audit-split-label-set=boxes_combined \
  -p audit-tag-issues=true
```

FiftyOne bounding boxes are normalized `[x, y, width, height]`. The audit marks
negative starts, non-positive dimensions, non-finite or nonnumeric coordinates,
and boxes extending past the normalized image bounds. Boxes that retain positive
area after clipping are reported as repairable. Fully outside boxes and
malformed, non-finite, zero-area, or negative-area boxes require manual review.
Audit, repair, FiftyOne export, label merging, and pixel-space COCO validation
use the same bounding-box rule engine; release export still rejects rather than
silently clipping invalid labels.
Right and bottom boundary sums allow at most two binary64 floating-point steps
(ULPs) at the image limit to account for float storage and normalized-to-pixel
round-off. This is about `4.44e-16` in normalized coordinates and `4.55e-13`
pixels at a height of 1080. Larger overruns, negative starts, and non-positive
dimensions remain invalid. Accepted round-off never changes stored coordinates.
The audit also reports every existing split value. During split assignment, the
workflow logs the preexisting values among eligible samples before overwriting
them.

Correction is a separate gated operation. Set `repair-boxes-enabled=true` on a
second run after reviewing the tagged audit. Repair selects only detections with
the configured issue tag, checks and calculates clipping once for those boxes,
then clips safely repairable boxes to `[0, 1]` and removes the issue tag.
Untagged boxes are neither inspected nor corrected. If any tagged box is
unrepairable, no coordinates or tags are changed. Tags on already-valid boxes
are cleared without changing their coordinates. A clipped detection's issue
tag is replaced with `bbox-repaired`; an already-valid detection's stale issue
tag is simply removed.

A repair-only run reuses existing audit tags without running audit again:

```bash
argo submit -n argo-workflows --from workflowtemplate/nachet-dataset-utilities \
  -p dataset-name=collection-01-review \
  -p repair-boxes-enabled=true \
  -p 'audit-label-sets=["boxes_combined"]'
```

Repair does not run a full pre- or post-audit. Run audit separately for a fresh
dataset-wide check. Avoid concurrent edits during repair: candidates are
preflighted before mutation, but batched writes are not a dataset-wide transaction.

Repair never changes labels, the `verified` tag, categories, detections, or image
data. It only clips out-of-bounds normalized coordinates for boxes with positive
area, replaces the configured issue tag with `bbox-repaired` on corrected
detections, and clears stale issue tags from already-valid detections. Unsafely
malformed labels remain unchanged for human correction.

### Merge only

```bash
argo submit -n argo-workflows --from workflowtemplate/nachet-dataset-utilities \
  -p dataset-name=collection-01-review \
  -p merge-enabled=true \
  -p 'source-label-sets=["boxes_20261119","boxes_sam3"]' \
  -p combined-label-set=boxes_combined
```

Use a new top-level field name. The merge refuses to overwrite an existing
field. Samples with no verified detections have no value in the merged field.

### Split only

```bash
argo submit -n argo-workflows --from workflowtemplate/nachet-dataset-utilities \
  -p dataset-name=collection-01-review \
  -p split-enabled=true \
  -p split-label-set=boxes_combined \
  -p split-percentages=70,15,15 \
  -p randomization-seed=review-split-v1
```

`split-label-set` names exactly one FiftyOne `Detections` field. Only samples
with at least one detection tagged `verified` in this field and a nonempty
`source_species` are eligible. A verified detection in another field does not
qualify a sample. Every eligible sample's existing sample-level `split` value
is overwritten; samples outside the target label set, without a verified
detection in it, or without a known species keep their current value.

The percentages are comma-separated in `train,test,validation` order, must be
finite and nonnegative, and must total 100. The default is `70,15,15`. The
workflow defaults to seed `31337`; the standalone command defaults to
`nachet-dataset-split-v1`. The same seed, species, and sample IDs produce the
same assignment. Adding/removing eligible samples can change assignments.
Within each species, samples are ordered by a seeded SHA-256 key; integer counts
use largest remainders, with ties awarded in train, test, validation order.
Small species may consequently receive zero samples in one or more splits.
Counts by species and in total, plus exclusion counts, are logged.

Splits are stored on the sample, not on the label field. Changing the split
while targeting one label set also changes it for any other label sets on the
same sample.

### Merge and split

```bash
argo submit -n argo-workflows --from workflowtemplate/nachet-dataset-utilities \
  -p dataset-name=collection-01-review \
  -p merge-enabled=true \
  -p split-enabled=true \
  -p 'source-label-sets=["boxes_20261119","boxes_sam3"]' \
  -p combined-label-set=boxes_combined \
  -p split-percentages=70,15,15 \
  -p randomization-seed=review-split-v1
```

The workflow merges first and assigns splits only after a successful merge. The
operations are sequential, not transactional. If merging succeeds but split
assignment fails, retry with split-only targeting the merged destination field;
the merge destination cannot be reused as a new merge destination.

Splitting is per sample, not per specimen. Photos of the same physical
specimen can land in different splits and inflate evaluation metrics.
Publication warns when a known `specimen_group` crosses splits, but does not
block release. Duplicate image paths across splits remain invalid. Review the
warning and consider the evaluation leakage risk before publishing.

To prepare a release from the selected labels, submit `nachet-dataset-release`
with `label-set-name` set to that field. The workflow always selects the
`verified` tag.

## Prepare reviewed labels

Choose one input workflow for the draft release. Both save reviewed labels and
membership atomically in the database. The release preserves COCO IDs, decimal
boxes, extra attributes, and source provenance for the selected records.

### From FiftyOne

Run the default release workflow or use the dataset release package's `prepare`
command. It requires an explicit
`FIFTYONE_DATABASE_URI`; it never falls back to a local FiftyOne database.
Prepared datasets provide `image_sha256` and saved image dimensions, so media
paths do not need to be mounted in the export pod:

```bash
uv sync --project mlops/datasets --locked
uv run --project mlops/datasets --no-sync python \
  -m dataset_release --container training-datasets \
  prepare reviewed-seeds v1 \
  --fiftyone-dataset-name seeds --label-field boxes_sam3 \
  --author reviewer --conversion-revision png-converter-v1 \
  --generate-crops true --overwrite false
```

The preparation command keeps detections in `boxes_sam3`
that carry the `verified` label tag. An image with mixed tags contributes only
its verified boxes. Images with no matching boxes are excluded, and an empty
selection fails before saving the draft.

The one-step command uses `verified`, `image_sha256`, `split`, and `sources`
as its fixed field contract. Every sample included in the release needs an
explicit `split` and a `Detections` field. Optional `sources` is a list of
provenance records; when absent, the original path and FiftyOne sample ID are
recorded. Image dimensions must be saved in FiftyOne metadata; the exporter
checks them against the labels-only COCO result and does not read media files.
The lower-level `fiftyone_export` command additionally supports `--view` and
custom `--split-field`, `--sha256-field`, and `--sources-field` inputs.
Selected samples without a valid `split` are excluded from both the membership
and COCO export. The first information log reports species with splits, counts
by split, releasable samples, and skipped samples. If no selected samples have
a valid split, preparation fails. Run the [split-only workflow](#split-only)
against the same FiftyOne dataset and label field, then rerun the release.
Split assignment overwrites eligible samples' existing splits, so retain the
intended percentages and seed. Samples without a nonempty `source_species` are
excluded from automatic assignment; curate their species and rerun splitting,
or explicitly assign their reviewed split before releasing. The exporter never
substitutes a default split.

Invalid bounding boxes still block preparation; they are never clipped or dropped.
The error reports the annotation ID, COCO image ID and blob filename, image
dimensions, pixel-space `[x, y, width, height]` box, any FiftyOne sample IDs in
the image provenance, and each failed bounds check. Boundary sums retain full
decimal precision in diagnostics; overruns beyond the two-ULP round-off allowance
still fail preparation.
Other COCO contract errors identify duplicate IDs or category names, conflicting
image splits, missing annotation references, and invalid image hashes or object
keys with their relevant IDs and values. Field validation errors also include
the field location and the rejected input.

The training-time `dataset-eda` artifact reports the published release's final
distribution. It cannot report FiftyOne samples skipped before publication;
the preparation log provides that source-side selection summary.

Set `--generate-crops false` only for a detector-only release. The classifier
reader requires the generated crops and rejects a release without a crop recipe.

The exporter writes only temporary labels with `export_media=False` and
`abs_paths=True`, then saves the resulting membership and labels in SQL. It
does not copy images. Pause annotation edits during export; the script does not
lock the FiftyOne App. Preparation validates the full export before saving a
matching internal draft. The lower-level `fiftyone_export` module remains
available for operators working with an explicitly pre-registered draft.

### From an existing web COCO export

Register each image's verified exported filename, PNG hash, split and optional
provenance using `add-image` or the catalog's `add_membership` API. For example:

```bash
uv run python -m dataset_release --container training-datasets \
  add-image reviewed-seeds v1 --file-name /datasets/reviewed/seed.png \
  --sha256 <64-character-png-sha256> --split train \
  --original-path collection/tray/seed.tiff --specimen-group seed-1

uv run python -m dataset_release.fiftyone_export \
  --container training-datasets --name reviewed-seeds --version v1 \
  --coco labels.json
```

Repeat `add-image` for every exported image. Bulk callers can add each
`ImageMembership` through the catalog API without authoring a membership JSON
file. Reviewed COCO must match the registered paths exactly except for slash
direction. Missing, duplicated or conflicting membership fails preparation;
matching does not fall back to basename or image order.

For the web App's `@voxel51/io/export_samples`, choose Labels only, COCO, the
reviewed field and Absolute paths. The [upstream I/O plugin](https://github.com/voxel51/fiftyone-plugins/blob/main/plugins/io/__init__.py)
defaults Absolute paths to false. Inspect `images[].file_name` in the actual
export before registering membership. If the export rewrites paths, register a
verified mapping using the actual exported names or re-export with absolute
paths. The deployed App behavior still needs live verification.

A draft can be re-prepared with corrected labels for the same membership.
Membership additions stop after labels are prepared. Publication freezes the
release: further changes require a new version.

## Publish and request JSON

Publish the prepared database release by name and version:

```bash
uv run python -m dataset_release --container training-datasets \
  publish reviewed-seeds v1
uv run python -m dataset_release --container training-datasets \
  inspect reviewed-seeds v1
uv run python -m dataset_release --container training-datasets \
  validate reviewed-seeds v1 --expected-manifest-sha256 <saved-manifest-sha256>
```

The controller derives label statistics from reviewed COCO and stores them with
the release: bounding-box/class availability, class count, and counts of images
with one or multiple reviewed objects. Negative images count in neither object
count. `inspect` returns these statistics, descriptive metadata and split counts.

Before training, `verify-training` checks the pinned release, every media file
and the splits the selected trainer reads: `train` and `test`. Detector releases
also need reviewed bounding boxes in `train`; classifier releases need crops.
It prints the identity that training records in MLflow. Both training workflows
run this command on the dataset release image before they start a trainer pod.
`--container` defaults to `DATASET_CONTAINER`.

```bash
uv run python -m dataset_release --container training-datasets \
  verify-training reviewed-seeds v1 \
  --expected-manifest-sha256 <saved-manifest-sha256> --kind detector
```

Generate JSON only when a consumer needs it:

```bash
uv run python -m dataset_release --container training-datasets \
  export reviewed-seeds v1 metadata
uv run python -m dataset_release --container training-datasets \
  export reviewed-seeds v1 membership
uv run python -m dataset_release --container training-datasets \
  export reviewed-seeds v1 coco --output coco.json
uv run python -m dataset_release --container training-datasets \
  export reviewed-seeds v1 manifest --output release.json
```

`metadata`, `membership`, `spec` and prepared `coco` documents can be exported from
a draft. A manifest requires a ready release and validates the referenced files.
`--output` refuses to overwrite a file. Without it, JSON goes to stdout.
The Python API is `await controller.export_json(name, version, document)`.
The FiftyOne preparation command also accepts an optional `--output-dir` to
request generated COCO/spec files. These exports can be discarded and regenerated;
they do not become publication inputs. `create`, `add-image`, preparation and
metadata/membership/spec/COCO exports need database access only, without blob
credentials for database-backed releases.

## Storage, publication and retries

`DATASET_BLOB_PROVIDER` selects `s3` (default) or `azure`. S3 uses boto3's standard
credential/role providers or explicit `S3_ACCESS_KEY` and `S3_SECRET_KEY` together.
Optional settings are `S3_REGION_NAME`, `S3_ENDPOINT_URL`, `S3_USE_SSL`, `S3_VERIFY`
and `S3_SESSION_TOKEN`; `AWS_ENDPOINT_URL_S3`, `AWS_REGION` and
`AWS_DEFAULT_REGION` are also supported. Azure uses
`AZURE_STORAGE_CONNECTION_STRING`. Close the adapter when a library job finishes.
Use an existing container and provide publisher access for publication and file
validation.

Publication locks and changes the draft to `staging`, fixing the request hash and
crop recipe before expensive work. It verifies existing detection PNG bytes and
dimensions, optionally writes crops, records verified sizes and crop lineage,
generates the manifest, validates its files, then commits `ready` and the manifest
checksum. Database-backed outputs commit after each image, so retries resume at the
first uncommitted image instead of repeating completed downloads and crop generation.
They replace only the current image's crop rows and never materialize the full crop
lineage as ORM objects. Skipped images are still checked against their recorded size
and SHA during final validation. Detection-only publication writes no blobs. JSON is
UTF-8 with sorted keys, compact separators and finite numbers. COCO array order is
preserved.

Crop generation uses reviewed boxes, floors left/top and ceils right/bottom,
converts to RGB, and saves PNG at compression level 6 using OpenCV. Its recorded
recipe pins the algorithm and OpenCV version. Each crop inherits the image's
split. Unchanged PNG bytes reuse their blob key.

A failed publication remains `staging` and cannot be read for training. Retry
`publish <name> <version>` to finish it; identical concurrent publishers reuse the
same registration and content. Conflicting inputs require another version.
New releases reconstruct documents from database entities and check the recorded
manifest hash on read. Legacy releases continue checking their saved blob JSON.
Missing/corrupted PNGs or altered published records fail validation.

Crop writes use atomic non-overwriting storage operations. S3 requires support
for `If-None-Match: *`; conditional conflicts can be retried without overwriting.
S3 uploads send the literal payload SHA-256 (`x-amz-content-sha256`) instead of
boto3's default unsigned trailer, so Ceph RGW can reject a body that does not match
the signed hash. Proxies in front of the endpoint must preserve it. Because crop keys
contain the SHA-256 of their bytes, publication accepts conditional-write collisions
without reading them immediately and sends identical crops once per run. Release
validation reads and verifies each unique crop key; S3 publication does not issue a
post-upload metadata `HEAD`.
Grant trainers read access to the registry and dataset objects; restrict writes
to publishers. Database backups are now essential for new release metadata,
membership and labels, while blob retention protects PNG bytes and legacy
snapshots. Direct administrator edits can bypass application locks; saved hashes
detect changes on read. Deletion, garbage collection, live migration application
and cluster job deployment are outside these tools.

## Training integration

Python jobs publish or resume a specification with
`DatasetController.publish_release(spec)`. Use
`get_release_registration(name, version)` to read registry state, including staging
registrations, and `load_verified_release(name, version, expected_manifest_sha256)`
to verify a ready release and return its registration, manifest and reviewed COCO.

`dataset_release.reader.ReleasedDataset` resolves a verified release and fetches
detector images or classifier crops one at a time through the MLOps blob adapter. It does
not require a shared FiftyOne PVC or create a permanent local image collection.
Full verification at open reads the entire release; each later sample read also
verifies its checksum. Measure those reads and representative training epochs
before introducing a cache or staging layer. Blocking provider reads/writes run in
worker threads so they do not block the asynchronous controller.

```python
from dataset_release.reader import ReleasedDataset

# controller is a DatasetController configured with the job's BlobStorageAdapter,
# standalone registry session factory and dataset container.
reader = await ReleasedDataset.open(
    controller, "reviewed-seeds", "v1", expected_manifest_sha256=saved_hash
)
reference = reader.training_reference({"max_train_samples": 32})

async for record in reader.detector_records("train"):
    # record: image_id, image={path, bytes}, width, height, objects={id, area,
    # bbox, category}; category IDs are zero-based in sorted COCO-ID order.
    consume(record)

async for record in reader.classifier_records("validation"):
    # record: image={path, bytes}, label, image_id, annotation_id, release ID.
    consume(record)
```

The detector records match the fields produced by the current script's
`load_coco_as_hf_dataset()`. HuggingFace `datasets.Image` accepts the image bytes
representation. The external adapter must build each split separately and keep
the full version category mapping. The reader retains negative images with no
boxes, which the legacy loader currently drops. It does not apply class filters,
reject lists, random splits or sample limits; any deliberate training subset
must be recorded in `dataset_run_settings` and preserve the version's splits.

Log the returned reference with MLflow; retain it with checkpoints and evaluation
reports, require the saved manifest hash on resume/evaluation, and pass
`reference['model_dataset']` into model registration's existing `Model.dataset`
field. The manifest fixes split membership, so its hash pins the splits too.
The external trainer's random-split and validation-as-test fallback must not be
used for release inputs. This implementation provides the reader and reference
contract; it does not change that external trainer or automatically wire MLflow.

## Validation

From `mlops/datasets/`:

```bash
uv run --locked python -I -m pytest
```

Provider tests run separately from `mlops/blob/` with `uv run pytest`.
Dataset adapter and publication/reader integration tests remain in this project.
The dataset CI job also runs when the sibling blob project changes.

Set `NACHET_MODEL_CCDS` to the local `nachet-model-ccds` checkout to enable the
compatibility test against its actual `nachetmodel/coco_to_hf_dataset.py`.
The `dev` dependency group installs Hugging Face Datasets for the
compatibility test. It is not needed by the release publisher.
That test compares labels, decimal boxes and decoded pixels in all three saved
splits. Without the variable, only that external compatibility test is skipped.

The suite exercises publication, interrupted uploads, identical and conflicting
retries, concurrent publishers, corrected versions, missing/corrupt files,
provenance, split leakage, crop dimensions, negative detection images, the
database migrations and atomic S3 request behavior. It also publishes and recovers
releases through the actual copied S3/Azure providers using fake SDK transports.
It uses temporary SQLite databases and in-memory object stores; it does not establish production S3/Azure
compatibility, live PostgreSQL deployment, GPU training quality or throughput.

## Argo release workflow

`../workflows/dataset-release-workflow-template.yaml` defines
`nachet-dataset-release`. It starts with an S3 payload-hash preflight that
confirms the endpoint rejects a body that does not match its signed
`x-amz-content-sha256`; a release stops before preparation if the endpoint or
proxy does not enforce the header. The release S3 identity needs
`s3:PutObject` and `s3:DeleteObject` on
`smoke/payload-sha256/*` so the uniquely named probes are cleaned up. Its
default `source-mode=fiftyone` then runs one `prepare-release` pod, followed by
the existing publish and validate pods. Preparation checks the registry state
before exporting FiftyOne data. `overwrite` defaults to `false`; when false, an
existing non-draft release fails immediately instead of exporting for several
minutes. Set `overwrite=true` to replace a database-backed release with a newly
exported draft. The reset and reviewed-label write happen in one transaction after
the export succeeds.
Supply `fiftyone-dataset-name`, `label-set-name`, `author`, and
`conversion-revision`. The
preparation operation validates the complete request, exports only `verified`
detections from the named field using `image_sha256`, and records a matching SQL
draft internally before publication. The FiftyOne dataset name is independent
of the release `dataset-name`.

The export path uses the fixed `nachet-preparation-cold-s3` Secret for
`FIFTYONE_DATABASE_URI` and optional
`FIFTYONE_DATABASE_NAME`. Those credentials are mounted only in the
preparation pod. Preparation, publication, and validation use the fixed
`nachet-dataset-release` Secret for registry and storage settings. Secret names
are deployment configuration, not workflow inputs.
The workflow requires both FiftyOne selection parameters together and validates
complete input before writing release state. Use `source-mode=publish-only` for
an already-prepared release, including recovery of staging or ready releases.
The draft state is an internal SQL implementation detail: operators neither
create nor select it in Argo. Use publish-only to retry an existing prepared
release without re-exporting it. The template does not assign splits or run
migrations.

The `nachet-dataset-release-smoke` WorkflowTemplate is no longer supported.
Delete any previously deployed copy before using the updated release template:

```bash
kubectl delete workflowtemplate nachet-dataset-release-smoke \
  -n argo-workflows --ignore-not-found
```

### Provision the runtime

The template uses namespace `argo-workflows` and service account `argo-workflow`,
and is included in the existing Kustomize bundle. Howard's Argo CD application
owns deployment from Git; do not manually apply the template there. A merge
deploys the template but does not submit runs.

The image build uses the `mlops` context so `datasets` and `blob` stay siblings:

```bash
docker build -f mlops/datasets/Dockerfile -t nachet-dataset-release:local mlops
```

The build runs the dataset tests before producing the non-root runtime.
`.github/workflows/mlops-datasets-build.yml` builds and signs
`ghcr.io/ai-cfia/nachet-dataset-release` using the existing PR, commit, branch and
version tag patterns. The release workflow requires the `image`
parameter, and dataset utilities uses `curation-image`; pass an immutable digest
for the intended code. Do not use the floating `main` tag. The shared
runtime includes FiftyOne for curation but not Hugging Face Datasets or test
dependencies.

Publication has a 24-hour Argo execution deadline and validation has an 8-hour
deadline; FiftyOne preparation retains its 30-minute deadline. A pod that
exceeds its deadline is terminated, even if it is still processing images.

Release commands log stage starts, completions, and a heartbeat every 30 seconds,
including during blocked storage or database calls. Media preparation and
validation report completed/total images and crops, stage elapsed seconds,
combined image/crop throughput, an approximate ETA (unknown until the first item
completes), and the current image, annotation, or object key. Python exceptions produce a
failure report with the stage, last operation, and exception type without logging
exception text or credentials. If the pod is terminated externally, its last
heartbeat identifies the work in flight.
During `prepare-release`, `exporting-fiftyone` reports scanned/total FiftyOne
samples, the sample currently being validated, and transitions such as COCO
serialization and validation.
ETA is an estimate based on completed items, not a workflow timeout.

The CLI sends progress to stderr and keeps stdout as JSON for Argo's published
dataset reference. The default log level is INFO; routine S3 object transfers
are DEBUG. Set `LOGURU_LEVEL=DEBUG` when per-object transfer details are needed.
For Argo runs, pass `--parameter log-level=DEBUG`; the workflow parameter is
`INFO` by default and propagates `LOGURU_LEVEL` to preparation, publish, and
validation pods.

Provision the existing bucket and standalone registry using the migration runbook
above. Provide a Kubernetes Secret named `nachet-dataset-release` containing:

- `DATASET_DATABASE_URL` and, for PostgreSQL, `DATASET_REGISTRY_SCHEMA`.
- `DATASET_BLOB_PROVIDER` (`s3` or `azure`) and its storage settings documented
  above. For Howard/Ceph, explicitly set `S3_ENDPOINT_URL` or
  `AWS_ENDPOINT_URL_S3`; `MLFLOW_S3_ENDPOINT_URL` is not a release setting.
- The S3 credentials/role configuration or `AZURE_STORAGE_CONNECTION_STRING`.

### Submit a run

After the image and template are deployed:

```bash
argo submit --namespace argo-workflows \
  --from workflowtemplate/nachet-dataset-release \
  --parameter 'image=ghcr.io/ai-cfia/nachet-dataset-release@sha256:<digest>' \
  --parameter dataset-name=reviewed-seeds \
  --parameter dataset-version=v1 \
  --parameter fiftyone-dataset-name=collection-01-review \
  --parameter label-set-name=boxes_combined \
  --parameter author=reviewer \
  --parameter conversion-revision="$CODE_REVISION" \
  --parameter generate-crops=true \
  --parameter overwrite=false
```

For an existing prepared release, add `--parameter source-mode=publish-only`
instead of the FiftyOne and creation metadata parameters.

### Offline lifecycle tests

The retained lifecycle test helper lives in
`../workflows/scripts/dataset_release_smoke.py`; it is not shipped in the runtime
image or exposed through an Argo workflow. Its offline tests live in
`../workflows/tests/test_dataset_release_smoke.py`. They explicitly load the same
provider fixture plugin as the dataset tests from
`mlops.datasets.tests.dataset_blob_fixtures`, defined in
`tests/dataset_blob_fixtures.py`. From the repository root, run them
with the dataset project's environment and pytest configuration:

```bash
uv run --project mlops/datasets --no-sync python -I -m pytest \
  -c mlops/datasets/pyproject.toml \
  mlops/workflows/tests/test_dataset_release_smoke.py -q
```

These tests use SQLite and fake S3/Azure SDK transports; they do not prove live
registry/object-store connectivity, live FiftyOne export, trainer integration,
or GPU model quality.

The configuration adds the MLOps and repository roots to pytest's import path so
the provider package and the fixture module can be imported through `blob` and
`mlops.datasets.tests`, respectively.
