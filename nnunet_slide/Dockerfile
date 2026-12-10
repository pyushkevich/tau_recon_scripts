# nnU-Net v2 inference on images in Google Cloud Storage, with models from Hugging Face.
# Build:  docker build -t pyushkevich/tau-nnunet:latest .
# Run:    docker run --gpus all ... pyushkevich/tau-nnunet:latest python /app/run_nnunet.py --help
#
# nnunetv2 2.8.1 needs torch >= 2.1.2 (but not 2.9.x); the CUDA 12.1 base needs NVIDIA driver >= 525.
FROM pytorch/pytorch:2.4.1-cuda12.1-cudnn9-runtime

ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    HF_HOME=/tmp/hf_cache \
    nnUNet_raw=/tmp/nnUNet_raw \
    nnUNet_preprocessed=/tmp/nnUNet_preprocessed \
    nnUNet_results=/tmp/nnUNet_results

COPY requirements.txt /app/
RUN pip install --no-cache-dir -r /app/requirements.txt

WORKDIR /app
COPY run_nnunet.py /app/
RUN chmod +x /app/run_nnunet.py

CMD ["python", "/app/run_nnunet.py", "--help"]
