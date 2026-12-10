# nnU-Net inference container

`run_nnunet.py` downloads a trained nnU-Net v2 model from Hugging Face, runs it on an
image in Google Cloud Storage, and uploads the segmentation and (optionally) the
per-channel posterior maps back to GCS. It is meant to run as a Kubernetes job
(see `../yaml/nnunet.template.yaml`).

```bash
python /app/run_nnunet.py \
    -m <org>/<repo>[/<path/to/nnUNetTrainer__nnUNetPlans__2d>][@<revision>] \
    -i gs://bucket/path/image.nii.gz \
    -o gs://bucket/path/image_seg.nii.gz \
    [-p gs://bucket/path/image_posterior_%03d.nii.gz] [--posterior-dtype uint8] \
    [-f 0 1 2 3 4] [--disable-tta] [-s 0.5]
```

* Batch mode: instead of `-i/-o/-p`, give `-b INPUT OUTPUT [POSTERIORS]` once per image
  (comma-separate the files of a multi-file input); the model is loaded once, failed
  images are reported at the end and make the exit code nonzero. This is what
  `svs_to_cloud.sh blockface_nnunet_all` uses, with `../yaml/nnunet.template.yaml`.
* The model path points to the nnU-Net training output folder (with `plans.json`,
  `dataset.json`, `fold_X/checkpoint_final.pth`); it can be left out if the repo
  holds only one model. Only the json files and the needed checkpoints are downloaded.
  Set `HF_TOKEN` for private repos.
* `-i` takes one file, or one file per channel if the model was trained with
  channels in separate files. Input and output formats follow the file extension;
  the image is read with the reader the model was trained with when possible
  (e.g. a model trained on PNGs reads JPEGs), and outputs in formats that reader
  cannot write (e.g. `.nii.gz` for a PNG model) are written with SimpleITK.
* nnU-Net resamples the input to the spacing it was trained on, so the spacing in
  the input header must match the training data (PNG/TIFF images have spacing 1).
* Posterior `%03d` is the network output channel; for label-based models that is
  the label (0 = background). Posteriors are float32, or uint8 (255 × p) for
  `--posterior-dtype uint8` and for `.png`/`.bmp` outputs.
* Paths that do not start with `gs://` are treated as local files (for testing).

Build and push:

```bash
docker build --platform linux/amd64 -t pyushkevich/tau-nnunet:latest .
docker push pyushkevich/tau-nnunet:latest
```
