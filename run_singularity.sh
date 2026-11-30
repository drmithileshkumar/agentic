#!/bin/bash
singularity exec \
  --bind /home/agentic:/home/agentic \
  --bind /usr/bin/python3.11:/usr/bin/python3.11 \
  --bind /usr/lib64/python3.11:/usr/lib64/python3.11 \
  --bind /usr/lib64/libpython3.11.so.1.0:/usr/lib64/libpython3.11.so.1.0 \
  --bind /usr/lib64/libcrypto.so.1.1:/usr/lib64/libcrypto.so.1.1 \
  --bind /usr/lib64/libssl.so.1.1:/usr/lib64/libssl.so.1.1 \
  --bind /usr/bin/git:/usr/bin/git \
  --bind /usr/libexec/git-core:/usr/libexec/git-core \
  --bind /etc/pki:/etc/pki \
  --bind /lib64:/hostlib64 \
  ~/agentic/ubuntu_22.04.sif bash -c "
export PATH='/home/agentic/.elan/bin:/usr/bin:\$PATH'
export HOME=/home/agentic
export LD_LIBRARY_PATH='/lib/x86_64-linux-gnu:/usr/lib64:/hostlib64'
export PYTHONPATH='/home/agentic/agentic/hpc-venv/lib/python3.11/site-packages'
export GIT_SSL_CAINFO=/etc/pki/tls/certs/ca-bundle.crt
cd /home/agentic/agentic
/usr/bin/python3.11 -u run_proofs.py \$@
"
