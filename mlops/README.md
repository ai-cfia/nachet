# MLOps

The standalone [dataset release tools](datasets/README.md) publish reviewed
COCO versions, generate seed crops and provide verified training inputs. Their
storage adapter, registry migration, dependencies and tests live in `datasets/`.

The [dataset release Argo workflows](datasets/README.md#argo-release-and-smoke-workflows)
can prepare verified labels from a named FiftyOne field, publish
and validate the exact manifest, or run a small integration smoke test against
a separately provisioned test registry and object store. FiftyOne preparation
is the default `source-mode`; use explicit `source-mode=publish-only` for an
already-prepared release. Their templates are included in
`workflows/kustomization.yaml` alongside the training workflows.

## Train from a reviewed release

Use the dataset release workflow to prepare a release from a named FiftyOne
label set, or prepare it with the standalone exporter. Set `generate-crops=true`
before publishing when the release will serve both trainers; otherwise the
release is detector-only. Hand off the publication's dataset name, version,
manifest SHA-256, and S3 bucket.
[Reviewed-data handoff in #968](https://github.com/ai-cfia/nachet/issues/968)

Both Argo training workflows require a published dataset. Supply
`dataset-name`, `dataset-version` and `expected-manifest-sha256` from the release.
Set `dataset-container` if the bucket differs from `DATASET_CONTAINER` in the
release credentials Secret. Use the default `smoke` profile for a small release.

On Howard, External Secrets syncs the `nachet-training-dataset-release` Secret
from Vault. Training and evaluation containers load it through `envFrom`.
The Secret needs
`DATASET_DATABASE_URL`, `DATASET_REGISTRY_SCHEMA` for a non-default PostgreSQL
schema, and S3 read credentials. For Ceph, use the dataset-specific
`S3_ENDPOINT_URL`, `S3_ACCESS_KEY`, and `S3_SECRET_KEY` settings. Grant read
access to the release registry and the bucket's release objects. The PVC
still holds optional external evaluation inputs and release exports.

Set `model-source` to an `s3://bucket/prefix/` model snapshot URI to download
the base model into the training pod's RAM-backed scratch volume. Use the
dataset secret's `S3_ACCESS_KEY` and `S3_SECRET_KEY` with list and read access
to the model prefix. The training launcher downloads the files and removes
them when it exits. A resume uses the checkpoint's own model files when it
contains both the model and image processor configurations. In that case
`model-source` can be left blank.

The `verify-dataset-release` step runs `nachet-dataset-release verify-training`
on the dataset release image, without a GPU or trainer image. It verifies the
ready release, manifest pin, object checksums and training splits before the
workflow initializes the MLflow run. Detector releases also need reviewed
bounding boxes in `train`. Training rechecks the same identity without a second
media scan. Run the check yourself with the dataset release CLI:

```bash
uv run --project mlops/datasets nachet-dataset-release \
  verify-training <dataset-name> <dataset-version> \
  --expected-manifest-sha256 <sha256> --kind detector
```

`--container` defaults to `DATASET_CONTAINER`. RT-DETR reads the reviewed detection PNGs and
boxes. Swin reads the published crops and their labels. Both assign class
indices by sorted reviewed COCO category ID. Training streams verified media by batch
from S3 without a local image cache. The parent and child MLflow runs record
`dataset_name`, `dataset_version`, and `dataset_manifest_sha256`.

Both trainers learn from `train` and monitor progress on `test`. If either split
has no samples for the selected model, the workflow stops before GPU training.
The `validation` split stays available for checkpoint evaluation. MLflow records
`dataset_split=test` to prevent resuming a run that used a different split.

## Inspect the training dataset

The shared `dataset-eda` CPU template in `nachet-dataset-utilities` uses the
dataset release image (`dataset-image`) to read release metadata. It runs
alongside training, even for smoke runs and runs without checkpoint evaluation.
The parent MLflow run stores the reports under `dataset/<name>/<version>/<kind>/`.

If reports are missing, check `dataset-eda` in Argo. Reporting failures
do not stop training. Checkpoint review waits for both steps to finish.
The report has a ten-minute timeout including scheduling and one retry
on failure.

- `species_distribution.png` compares Train, Test and Validation using
  classifier crops or detector annotations.
- `seed_histogram.png` groups species by their total seed count across all
  splits. Seed counts use classifier crops or detector annotations, depending
  on the training kind.
- `species_distribution.csv` includes every species in every split. Each
  photograph counts once per species present, even with repeated boxes.
- `summary.json` reports the minimum, maximum, mean, sample standard deviation
  and coefficient of variation of seed counts across species for each split
  and the full release. A seed is one classifier crop or detector annotation,
  depending on the training kind. Missing species count as zero. Source
  photograph counts remain available in `splits` and in the CSV.
  The combined summary lists species whose counts fall more than 1.5
  interquartile ranges below the first quartile or above the third.
  If crops were never generated, crop counts are blank in the CSV and
  null in the summary.

## Evaluate candidate checkpoints

Set `evaluation-sets` on the training workflow to choose the datasets for
checkpoint and export evaluation. Leave it at `[]` to stop after checkpoint
review. When sets are selected, a CPU step on the trainer image checks them
before training.

Before deploying these templates, let any runs using the old external inputs
finish model release. A run paused at checkpoint review may otherwise resume
with a release template that requires inputs the old workflow never supplied.

When updating a saved submission, replace `train-dir` and `validation-dir`
or `dataset-config` with the release parameters above. Move any
`external-validation-dir` or `external-validation-config` into a named
entry in `evaluation-sets`. The standalone trainer CLIs still accept local data.

The training workflow passes the checked sets to `nachet-model-release`.
For a standalone model release, supply the nonempty `evaluation-sets` output
from `check-evaluation-sets` as `resolved-evaluation-sets` in place of
`validation-input`.

Give each set a unique name and one source. This classifier example compares
the training release’s Validation images with a separate UAT folder.

```json
[
  {"name": "base", "release": "training"},
  {"name": "uat", "path": "UAT"}
]
```

UAT can run alone. For a detector, use a COCO config such as
`[{"name":"uat","path":"uat.json"}]`. Paths and relative references in
detector configs resolve from the mounted inputs directory. Keep the files
unchanged until the workflow finishes. Only the path and working directory
identify external inputs. The workflow cannot prove independence for copied
files or crops that lack source metadata.

For a different release, replace `"training"` with an object containing
`name`, `version`, `manifest_sha256` and `container`. Each release-backed
set uses the full Validation split for that model. For a batch or image source,
select an existing release or external input for that group. To prepare a new
release from a saved FiftyOne view, use [the export CLI](datasets/README.md)
with `--view`, preserve the Validation assignments and publish the release.
Enable crop generation for classifier datasets.

Release preflight verifies released files against their checksums. Evaluators read the
images directly from the release. For external inputs, preflight checks that
the images can be read and compares labels with the training release.

The workflow keeps overlapping samples and warns when it finds a match or
cannot rule one out. If an image was used during training, its score is not
independent. Evaluation sets may overlap each other.

### Review results

Each checkpoint and exported variant has one MLflow child run per dataset.
Use the run IDs shown at review time to find `evaluation/evaluation-input.json`.
It records the input, skipped samples and class counts. Classifier counts refer
to scored crops. Detector counts refer to boxes, so one photo can contribute
several times.

If evaluation fails, publication stops. Completed reports remain in MLflow.
Reviewers decide whether to publish based on the scores. The model package
includes the candidate report references and the results for each exported
variant.

## Pin workflow images

`trainer-image`, `export-image`, `dataset-image` and `utility-image` take full
container image references, like the preparation workflow's image parameters. To
use the exact same build for every step and retry, supply a digest at submission
time. For example:

```text
trainer-image=ghcr.io/ai-cfia/nachet-classifier-trainer@sha256:<digest>
export-image=ghcr.io/ai-cfia/nachet-export@sha256:<digest>
dataset-image=ghcr.io/ai-cfia/nachet-dataset-release@sha256:<digest>
utility-image=ghcr.io/ai-cfia/nachet-utility@sha256:<digest>
```

Each workflow uses only the images its steps need:

| Workflow | Image parameters | Steps on the utility image |
| --- | --- | --- |
| Classifier and detector training | all four | run initialization, checkpoint listing and selection, staging before evaluation |
| Model release | `trainer-image`, `export-image`, `utility-image` | selection check, staging before evaluation and publication |
| Model export | `export-image`, `utility-image` | staging before conversion and browser preparation |

Use the detector trainer repository for detector runs. Dataset preflight and
EDA use `dataset-image`. Training passes the trainer, export and utility
references to model release, which passes the export and utility references to
model export. For a standalone run, enter the same references on the release or
export submission form. Model export no longer takes `trainer-image`. Use a
trainer image that supports the tracking inputs in the submitted template.
With no override, each image parameter uses its `:main` build. Digest pins
use `IfNotPresent` to reuse the exact cached image when available. Tagged
references use `Always` to check the registry at startup.

## MLflow tracking and resume

Both training workflows accept `mlflow-experiment-name`, `mlflow-run-name`, and
`mlflow-child-run-name`. A name selects an existing item or creates it. Parent
names are scoped to the experiment, and child names are scoped to the parent.
The default experiment depends on the trainer, and both run names default to
the Argo workflow name.

Use `mlflow-experiment-id`, `mlflow-run-id`, or `mlflow-child-run-id` to
select an existing item by ID. A child ID also identifies its parent and
experiment. If you provide both a name and an ID for the same item, they must
match. Use IDs to distinguish runs with the same name.

Set `mlflow-experiment-description`, `mlflow-run-description`, or
`mlflow-child-run-description` to replace that item's description. Leave a
description blank to keep its current value.

Argo retries reuse the same child. To resume a failed child in a new workflow,
enter its `mlflow-child-run-id` or select its parent and provide its child
name. Training uses the latest ready checkpoint from that child by default.
Set `resume-checkpoint` to select a step, and use `resume-training-run` to
restrict the search to the workflow that saved it. Use the same pinned dataset
release as the source. If the child failed before archiving a checkpoint, the
default retry restarts training in the same child. MLflow retains that child's
original parameters and adds the new metrics and checkpoints.

Existing submissions can still use `resume-mlflow-run-id` with
`resume-training-run` and `resume-checkpoint`. When the selected checkpoint
comes from a failed child, the continuation reuses that child. A continuation
from a successful child can use a new child under the same parent.

## Training checkpoints

Both trainers save full resume checkpoints to pod-local RAM each epoch
and upload them through the existing MLflow integration. The full
profile keeps the two most recent checkpoints locally; the smoke profile keeps
one. `checkpoint-retention` can override this count.

The review dropdown includes successfully archived checkpoints from that
workflow, even after local rotation removes them. Evaluation,
export, and release download the selected archive into their own pod.
Standalone export takes the MLflow parent run ID, the producing workflow
name (`training-run`), and the checkpoint name.

Retries prefer the newest archived checkpoint from the current workflow.
Checkpoints that were only saved locally are unavailable after the pod is removed.

Local completeness is derived from the checkpoint's files. MLflow's READY
status identifies available archives; there is no second persisted status
file. Each checkpoint restore has one lock owner, downloads
into staging and publishes the complete folder with an atomic rename. A retry
clears staging left by a killed owner before downloading again.

Install the shared commands with `uv sync --locked --project mlops/utility`.
Use `nachet-mlflow-run` to initialize a parent run and `nachet-checkpoints` to
list, validate, or restore checkpoints. Set `MLFLOW_TRACKING_URI` to the
training run's tracking server before working with archived checkpoints.

To stage one checkpoint from MLflow, run the installed command.

```bash
uv run --project mlops/utility nachet-checkpoints \
  --mlflow-run-id <parent-run-id> --run-id <training-workflow> \
  stage --checkpoint checkpoint-<step> --destination /tmp/checkpoint-<step>
```

The same commands are published as the slim `ghcr.io/ai-cfia/nachet-utility`
image for CPU workflow steps. It is tagged with the `mlops/utility` package
version and the commit SHA, and excludes PyTorch, Transformers, CUDA and ONNX
Runtime. The image runs as a non-root user and needs a writable `/tmp` and
checkpoint destination. Its build tests a local MLflow run, checkpoint
listing, selection and staging. A change to `mlops/utility` rebuilds this image
and both trainer images.

Saving stays enabled because training needs model weights, optimizer,
scheduler and RNG state to resume. RAM-backed storage would lose its contents
with the pod. Leave room for another checkpoint while it is being saved and
for any older checkpoints selected for review. This retention limit applies
to each training run, not the entire PVC: retained runs, restored candidates,
dataset inputs, base models and exports still need a storage budget.


## Example approval workflow

`workflows/example-workflow-template.yaml` is a small control-flow example used
to verify Nachet's Argo Workflows setup before model-training steps are added.
It accepts a `dataset-name` parameter and runs three steps:

1. `validate-input` checks the dataset name and publishes it as an output.
2. `await-approval` pauses the workflow.
3. `record-approval` consumes the validated output after the workflow resumes.

The example does not process a dataset or train a model. It checks that a
parameter reaches the run, that one step can pass an output to another, and
that the run can stop for review before it continues.

## Deployment

The template is deployed from Git. Howard's `nachet-mlops` Argo CD application
watches the `mlops/workflows` directory on Nachet's `main` branch and
synchronizes its rendered resources to the `argo-workflows` namespace.
Kustomize packages the tested `scripts/record-stage.sh` file into a ConfigMap
that the example mounts read-only. The ConfigMap keeps a stable name because the
`WorkflowTemplate` refers to that name directly.

Merging a change updates the template in Howard; it does not start a workflow
run. Do not apply the template manually in Howard because Argo CD owns the
deployed copy.

Deleting a manifest from Kustomize stops GitOps from managing it, but Argo CD
removes the live resource only when pruning is enabled for the application
(`prune` during sync). If the `nachet-mlops` application has pruning enabled,
its next sync removes deleted templates automatically. If pruning is disabled,
the resource remains in the cluster as an orphan and an operator must remove it
once:

```bash
kubectl config current-context
kubectl delete workflowtemplate nachet-dataset-release-smoke \
  --namespace argo-workflows \
  --ignore-not-found
kubectl get workflowtemplate nachet-dataset-release-smoke \
  --namespace argo-workflows
```

The final command should report `NotFound`. This deletes the template only, not
existing workflow runs created from it. Confirm the Argo CD application points
to the desired Howard cluster before running the deletion.

For local testing outside Howard, apply it with:

```bash
kubectl apply --kustomize mlops/workflows
```

Run the script checks independently with:

```bash
mlops/workflows/tests/record-stage-test.sh
```

## Run the workflow

In the Argo Workflows UI:

1. Open **Workflow Templates**.
2. Select `nachet-workflow-control-example`.
3. Submit the template, using either the default dataset name or a test value.
4. Wait for the run to stop at `await-approval`.
5. Review the completed step, then select **Resume** to continue.

For this example, resuming the workflow means approving it. Terminate the run
if it should not continue. There is no separate approve/reject record yet.

The same workflow can be submitted from the command line:

```bash
argo submit \
  --namespace argo-workflows \
  --from workflowtemplate/nachet-workflow-control-example \
  --parameter dataset-name=my-dataset
```
