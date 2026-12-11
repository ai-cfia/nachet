# MLOps workflow utilities

The utility image verifies dataset releases, initializes MLflow runs, stages
and restores checkpoints, and publishes approved models. Both trainers install
the same Python package for checkpoint archives and dataset release pins.
The Transformers checkpoint callback and training batch transforms live in
the training runtime.

Build from the repository root and run a command from the installed package.

```bash
docker build -f mlops/utility/Dockerfile -t nachet-utility:local mlops
docker run --rm nachet-utility:local -m nachet_utility.checkpoints --help
```

## Publish an approved release

`nachet_utility.model_release` adapts the
[original release script](https://github.com/ai-cfia/nachet-model-ccds/blob/229a3d40d384a9db05eb83a6201005818104e202/exporter/ModelRelease.py)
from nachet-model-ccds. It keeps the original upload: create the repository if
needed, then upload the release as a Hugging Face PR. It no longer converts the
model or uploads training state.

Run it only after the checkpoint and its exports have been evaluated and a
person has approved the release. Supply `HF_TOKEN` from the Vault secret
manager. The output directory must not exist yet:

```bash
docker run --rm --platform linux/amd64 \
  --user "$(id -u):$(id -g)" --env HF_TOKEN \
  --mount type=bind,src=/absolute/checkpoint,dst=/checkpoint,readonly \
  --mount type=bind,src=/absolute/exports,dst=/exports,readonly \
  --mount type=bind,src=/absolute/review,dst=/review,readonly \
  --mount type=bind,src=/absolute/releases,dst=/releases \
  nachet-utility:local -m nachet_utility.model_release \
  --checkpoint /checkpoint --exports /exports/run-1 \
  --model-card /review/README.md --output /releases/seed-model \
  --repo-id cfia-ai-lab/approved-model-repository --browser
```

The release contains the checkpoint's `config.json`,
`preprocessor_config.json` and `model.safetensors`, the reviewed model card as
`README.md`, and the FP32 model at `onnx/model.onnx`.

- `--browser` puts the FP16 CAM model at `onnx/model.onnx` instead and adds the
  classifier head at the repository root, as Mini expects.
- `--include-int8` adds `onnx/model_quantized.onnx`. It has no CAM output.
- `--evaluation` copies reports into `evaluation/`. Give them distinct
  filenames.

New repositories are public. The Hub PR keeps the release off `main` until
someone merges it, but anyone can see the PR's files. A failed run may leave
partial files; retry with a new output directory.

Mini's RT-DETR entries currently request `onnx/model_patched.onnx`; this
script packages detector ONNX at `onnx/model.onnx`.

