# SWE-rebench images keep the repository in their working directory, owned by root. Tasks run as a normal user, who
# must own the files to edit them. Changing the owner is the only step that runs as root, and it has
# no network. Older images need their own Python environment first on the PATH.
ARG BASE
FROM $BASE
RUN --network=none ["chown", "--recursive", "65534:65534", "."]
ENV PATH=/opt/conda/envs/testbed/bin:$PATH
# The images' own uv cache belongs to root, and uv stops if it can't write to its cache.
ENV UV_CACHE_DIR=/tmp/uv-cache
USER 65534:65534
