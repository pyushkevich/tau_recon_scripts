#!/usr/bin/env python3
"""
Run a trained nnU-Net (v2) model stored on Hugging Face on an image stored in
Google Cloud Storage, and upload the segmentation and, optionally, the
per-label posterior probability maps back to Google Cloud Storage.

Example:

    run_nnunet.py \\
        -m myorg/my-nnunet-models/Dataset101_Foo/nnUNetTrainer__nnUNetPlans__2d \\
        -i gs://bucket/specimen/slide_rgb.nii.gz \\
        -o gs://bucket/specimen/slide_seg.nii.gz \\
        -p gs://bucket/specimen/slide_posterior_%03d.nii.gz

Several images can be processed with one model load (batch mode) by giving
-b/--pair INPUT OUTPUT [POSTERIORS] repeatedly instead of -i/-o/-p:

    run_nnunet.py -m <model> -b gs://.../a.jpg gs://.../a_seg.nii.gz \\
                             -b gs://.../b.jpg gs://.../b_seg.nii.gz

The model is given as  <org>/<repo>[/<path/in/repo>][@<revision>]. The path
should point to the nnU-Net training output folder (the one that contains
plans.json, dataset.json and fold_X/). If it is omitted, or points higher up,
the folder is found automatically, provided there is only one. Set HF_TOKEN
in the environment to read private repositories.

Input and output URLs may also be local paths, which is handy for testing.
Google Cloud credentials are taken from GOOGLE_APPLICATION_CREDENTIALS.

The posterior URL must contain a printf integer pattern such as %03d, which
is replaced by the index of the output channel of the network (for regular
label-based models, channel k holds the probability of label k, including
the background, label 0).
"""

import argparse
import os
import re
import shutil
import sys
import tempfile
import traceback

import numpy as np

_gcs_client = None


def gcs_client():
    global _gcs_client
    if _gcs_client is None:
        from google.cloud import storage
        _gcs_client = storage.Client()
    return _gcs_client


def is_gs(url):
    return url.startswith('gs://')


def download(url, local_path):
    print(f'Downloading {url}', flush=True)
    if is_gs(url):
        from google.cloud.storage import Blob
        Blob.from_string(url, client=gcs_client()).download_to_filename(local_path)
    else:
        shutil.copyfile(url, local_path)


def upload(local_path, url):
    print(f'Uploading {url}', flush=True)
    if is_gs(url):
        from google.cloud.storage import Blob
        Blob.from_string(url, client=gcs_client()).upload_from_filename(local_path)
    else:
        os.makedirs(os.path.dirname(os.path.abspath(url)), exist_ok=True)
        shutil.copyfile(local_path, url)


def file_ending(path):
    name = os.path.basename(path).lower()
    for ext in ('.nii.gz', '.ome.tiff', '.ome.tif'):
        if name.endswith(ext):
            return ext
    return os.path.splitext(name)[1]


def has_ending(path, endings):
    return any(os.path.basename(path).lower().endswith(e.lower()) for e in endings)


def parse_hf_model(spec):
    """Split <org>/<repo>[/<subdir>][@<revision>] into its parts."""
    spec = re.sub(r'^(hf|huggingface)://', '', spec)
    revision = None
    if '@' in spec:
        spec, revision = spec.rsplit('@', 1)
    parts = [p for p in spec.split('/') if p]
    if len(parts) < 2:
        raise ValueError(f'Model "{spec}" must have the form <org>/<repo>[/<path>][@<revision>]')
    return '/'.join(parts[:2]), '/'.join(parts[2:]), revision


def fetch_model(spec, folds, checkpoint, cache_dir):
    """Download the model from Hugging Face and return the nnU-Net model folder."""
    from huggingface_hub import snapshot_download

    repo_id, subdir, revision = parse_hf_model(spec)
    prefix = f'{subdir}/' if subdir else ''

    # Only download the json files and the checkpoints that will be used
    patterns = [f'{prefix}*.json']
    if folds is None:
        patterns.append(f'{prefix}*fold_*/{checkpoint}')
    else:
        patterns += [f'{prefix}*fold_{f}/{checkpoint}' for f in folds]

    print(f'Downloading model {repo_id} (path: "{subdir}", revision: {revision}) from Hugging Face', flush=True)
    root = snapshot_download(repo_id=repo_id, revision=revision, allow_patterns=patterns, cache_dir=cache_dir)
    search_root = os.path.join(root, subdir)
    if not os.path.isdir(search_root):
        raise RuntimeError(f'Path "{subdir}" not found in Hugging Face repo {repo_id}')

    candidates = sorted(d for d, _, files in os.walk(search_root)
                        if 'plans.json' in files and 'dataset.json' in files)
    if len(candidates) == 0:
        raise RuntimeError(f'No nnU-Net model folder (with plans.json and dataset.json) in {repo_id}/{subdir}')
    if len(candidates) > 1:
        rel = [os.path.relpath(c, root) for c in candidates]
        raise RuntimeError(f'Multiple nnU-Net model folders in {repo_id}/{subdir}, pick one of: {rel}')
    print(f'Using model folder {os.path.relpath(candidates[0], root)}', flush=True)
    return candidates[0]


def write_image(arr, fname, props):
    """
    Write an image in nnU-Net axis order (z,y,x; 2D images have z=1) with the
    geometry of the image that was read. Used for posteriors (the write_seg()
    methods of the nnU-Net reader/writers always cast to an integer type) and
    for segmentations in a format that the reader/writer cannot write.
    """
    import SimpleITK as sitk

    if 'sitk_stuff' in props:
        st = props['sitk_stuff']
        if len(st['spacing']) == 2:
            arr = arr[0]
        img = sitk.GetImageFromArray(arr)
        img.SetSpacing(st['spacing'])
        img.SetOrigin(st['origin'])
        img.SetDirection(st['direction'])
        if 'original_orientation' in st:
            img = sitk.DICOMOrient(img, st['original_orientation'])
        sitk.WriteImage(img, fname, True)
    elif 'nibabel_stuff' in props:
        import nibabel
        from nibabel.orientations import io_orientation, axcodes2ornt, ornt_transform
        nb = props['nibabel_stuff']
        data = arr.transpose((2, 1, 0))
        if 'reoriented_affine' in nb:
            img = nibabel.Nifti1Image(data, affine=nb['reoriented_affine'])
            img = img.as_reoriented(ornt_transform(axcodes2ornt('RAS'), io_orientation(nb['original_affine'])))
        else:
            img = nibabel.Nifti1Image(data, affine=nb['original_affine'])
        nibabel.save(img, fname)
    else:
        # Natural images / TIFF: no geometry beyond the pixel grid
        if arr.shape[0] == 1:
            arr = arr[0]
        sitk.WriteImage(sitk.GetImageFromArray(arr), fname, True)


def read_input(train_rw_class, local_inputs, verbose):
    """
    Read the input image(s) with the reader/writer that the model was trained
    with (this keeps the axis ordering the model expects). If it cannot read the
    files, pick a reader/writer based on the file extension.
    """
    from nnunetv2.imageio.reader_writer_registry import determine_reader_writer_from_file_ending
    try:
        rw = train_rw_class()
        return rw, *rw.read_images(local_inputs)
    except Exception as e:
        ext = file_ending(local_inputs[0])
        rw_class = determine_reader_writer_from_file_ending(
            ext, local_inputs[0], allow_nonmatching_filename=True, verbose=verbose)
        print(f'WARNING: model was trained with {train_rw_class.__name__}, which failed to read '
              f'{ext} files ({e}); using {rw_class.__name__} instead. '
              f'Check that the axis ordering is consistent.', flush=True)
        rw = rw_class()
        return rw, *rw.read_images(local_inputs)


def check_posterior_pattern(parser, pattern):
    if not re.search(r'%0?\d*d', pattern):
        parser.error(f'Posterior URL {pattern} must contain an integer pattern such as %03d')
    try:
        pattern % 0
    except (TypeError, ValueError) as e:
        parser.error(f'Invalid posterior pattern {pattern}: {e}')


def run_case(predictor, inputs, output, posteriors, workdir, args):
    """Download, segment and upload one image."""
    # Download the input images, keeping the file names (the extension determines the format)
    local_inputs = []
    for k, url in enumerate(inputs):
        local = os.path.join(workdir, f'input_{k:04d}_{os.path.basename(url)}')
        download(url, local)
        local_inputs.append(local)

    rw, data, props = read_input(predictor.plans_manager.image_reader_writer_class, local_inputs, args.verbose)
    n_chan = len(predictor.dataset_json['channel_names'])
    if data.shape[0] != n_chan:
        raise RuntimeError(f'Model expects {n_chan} input channel(s) '
                           f'{predictor.dataset_json["channel_names"]}, but the input has {data.shape[0]}')
    print(f'Input image: shape {data.shape[1:]}, channels {data.shape[0]}, spacing {props["spacing"]}', flush=True)

    # Run inference (only the spacing is passed in, as nnU-Net expects)
    want_prob = posteriors is not None
    result = predictor.predict_single_npy_array(
        data, {'spacing': props['spacing']}, None, None, save_or_return_probabilities=want_prob)
    seg, prob = result if want_prob else (result, None)
    del data

    # Save and upload the segmentation. Use the reader/writer if it supports the
    # output format, otherwise write with SimpleITK/nibabel
    local_seg = os.path.join(workdir, 'seg_' + os.path.basename(output))
    if has_ending(output, type(rw).supported_file_endings):
        rw.write_seg(seg, local_seg, props)
    else:
        write_image(seg.astype(np.uint8 if seg.max() < 255 else np.uint16), local_seg, props)
    upload(local_seg, output)

    # Save and upload the posteriors
    if prob is not None:
        print(f'Writing {prob.shape[0]} posterior maps', flush=True)
        to_uint8 = args.posterior_dtype == 'uint8' or file_ending(posteriors) in ('.png', '.bmp')
        for k in range(prob.shape[0]):
            url = posteriors % k
            p = prob[k]
            p = np.clip(np.round(p * 255.0), 0, 255).astype(np.uint8) if to_uint8 else p.astype(np.float32)
            local = os.path.join(workdir, f'post_{k:03d}_{os.path.basename(url)}')
            write_image(p, local, props)
            upload(local, url)


def main():
    parser = argparse.ArgumentParser(
        description='Run a Hugging Face hosted nnU-Net v2 model on images in Google Cloud Storage',
        formatter_class=argparse.RawDescriptionHelpFormatter, epilog=__doc__)
    parser.add_argument('-m', '--model', required=True,
                        help='Hugging Face model: <org>/<repo>[/<path/to/model/folder>][@<revision>]')
    parser.add_argument('-i', '--input', nargs='+',
                        help='Input image URL(s) (gs:// or local). Give one URL per input channel '
                             'if the model takes channels in separate files (_0000, _0001, ...)')
    parser.add_argument('-o', '--output',
                        help='Output segmentation URL (gs:// or local)')
    parser.add_argument('-p', '--posteriors', default=None,
                        help='Output posterior URL pattern, must contain %%03d (or similar), '
                             'replaced by the output channel index')
    parser.add_argument('-b', '--pair', nargs='+', action='append', metavar='URL', default=[],
                        help='Batch mode, repeatable instead of -i/-o/-p: INPUT OUTPUT [POSTERIORS]. '
                             'Separate the files of a multi-file input with commas. The model is '
                             'loaded once for all images')
    parser.add_argument('--posterior-dtype', choices=['float32', 'uint8'], default='float32',
                        help='Data type of posterior images; uint8 stores round(255*p). '
                             'Forced to uint8 for .png/.bmp outputs (default: float32)')
    parser.add_argument('-f', '--folds', nargs='+', default=None,
                        help='Folds to use, e.g. "0 1 2 3 4" or "all" (default: all folds in the model)')
    parser.add_argument('-c', '--checkpoint', default='checkpoint_final.pth',
                        help='Checkpoint file name (default: checkpoint_final.pth)')
    parser.add_argument('-s', '--step-size', type=float, default=0.5,
                        help='Sliding window step size as a fraction of the patch size (default: 0.5)')
    parser.add_argument('--disable-tta', action='store_true',
                        help='Disable test time augmentation (mirroring); faster but less accurate')
    parser.add_argument('-d', '--device', choices=['auto', 'cuda', 'cpu'], default='auto',
                        help='Device to run on (default: cuda if available)')
    parser.add_argument('--hf-cache', default=None,
                        help='Hugging Face cache directory (default: $HF_HOME)')
    parser.add_argument('--keep-temp', action='store_true',
                        help='Do not delete the local working directory')
    parser.add_argument('-v', '--verbose', action='store_true', help='Verbose nnU-Net output')
    args = parser.parse_args()

    # Build the list of (inputs, output, posteriors) cases and check them before doing any work
    cases = []
    if args.input or args.output:
        if not (args.input and args.output):
            parser.error('-i and -o must be given together')
        cases.append((args.input, args.output, args.posteriors))
    elif args.posteriors:
        parser.error('-p requires -i and -o (use a third --pair value in batch mode)')
    for pair in args.pair:
        if len(pair) not in (2, 3):
            parser.error(f'--pair takes INPUT OUTPUT [POSTERIORS], got {pair}')
        cases.append((pair[0].split(','), pair[1], pair[2] if len(pair) == 3 else None))
    if not cases:
        parser.error('Specify -i/-o or at least one --pair')
    for _, _, post in cases:
        if post is not None:
            check_posterior_pattern(parser, post)

    import torch
    from nnunetv2.inference.predict_from_raw_data import nnUNetPredictor

    # Pick the device
    if args.device == 'auto':
        device = torch.device('cuda', 0) if torch.cuda.is_available() else torch.device('cpu')
    else:
        device = torch.device(args.device, 0) if args.device == 'cuda' else torch.device('cpu')
    print(f'Using device {device}', flush=True)

    folds = None
    if args.folds is not None:
        folds = tuple(f if f == 'all' else int(f) for f in args.folds)

    workdir = tempfile.mkdtemp(prefix='nnunet_')
    failed = []
    try:
        # Get the model
        model_dir = fetch_model(args.model, folds, args.checkpoint, args.hf_cache)
        predictor = nnUNetPredictor(
            tile_step_size=args.step_size, use_gaussian=True, use_mirroring=not args.disable_tta,
            perform_everything_on_device=True, device=device, verbose=args.verbose,
            verbose_preprocessing=args.verbose, allow_tqdm=True)
        predictor.initialize_from_trained_model_folder(model_dir, use_folds=folds, checkpoint_name=args.checkpoint)

        # Process each case in its own scratch directory; in batch mode, keep
        # going after a failure and report it at the end
        for k, (inputs, output, posteriors) in enumerate(cases):
            print(f'=== Case {k + 1} of {len(cases)}: {output}', flush=True)
            casedir = os.path.join(workdir, f'case_{k:05d}')
            os.makedirs(casedir)
            try:
                run_case(predictor, inputs, output, posteriors, casedir, args)
            except Exception as e:
                if len(cases) == 1:
                    raise
                traceback.print_exc()
                failed.append(output)
            if not args.keep_temp:
                shutil.rmtree(casedir, ignore_errors=True)
    finally:
        if args.keep_temp:
            print(f'Working directory kept: {workdir}')
        else:
            shutil.rmtree(workdir, ignore_errors=True)

    if failed:
        print(f'FAILED {len(failed)} of {len(cases)} cases:', *failed, sep='\n  ', flush=True)
        return 1
    print('Done', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
