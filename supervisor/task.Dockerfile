# SWE-rebench images keep the repository in /testbed, owned by root. Tasks run as a normal user, who
# must own the files to edit them. Changing the owner is the only step that runs as root, and it has
# no network. The PATH puts the repository's own Python environment first.
ARG BASE
FROM $BASE
RUN --network=none ["chown", "--recursive", "65534:65534", "/testbed"]
ENV PATH=/opt/conda/envs/testbed/bin:$PATH
USER 65534:65534
