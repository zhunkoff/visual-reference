FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

LABEL org.opencontainers.image.source="https://github.com/zhunkoff/world-illustrated" \
      org.opencontainers.image.description="The World, Illustrated reference build environment"

ENV LANG=C.UTF-8 LC_ALL=C.UTF-8 TZ=UTC
SHELL ["/bin/bash", "-e", "-o", "pipefail", "-c"]

# Debian's signed archive metadata and package hashes still apply. Only the
# expiration check is disabled because snapshots are intentionally historical.
COPY debian.sources /etc/apt/sources.list.d/debian.sources
RUN apt-get -o APT::Update::Error-Mode=any -o Acquire::Retries=3 update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends \
        fonts-dejavu-core just poppler-utils python3 python3-html5lib python3-pil texlive-lang-cyrillic \
        texlive-latex-extra texlive-luatex texlive-pictures \
    && rm -rf /var/lib/apt/lists/*

# Preserve the complete installed package inventory, including transitive
# dependencies and the packages inherited from the pinned base image.
RUN mkdir -p /usr/local/share/world-illustrated-build-env \
    && dpkg-query -W -f='${binary:Package}\t${Version}\n' \
        | sort > /usr/local/share/world-illustrated-build-env/packages.tsv \
    && { lualatex --version; pdftocairo -v; pdfinfo -v; just --version; python3 --version; \
         python3 -c 'import html5lib, PIL; print("html5lib", html5lib.__version__); print("Pillow", PIL.__version__)'; \
       } > /usr/local/share/world-illustrated-build-env/tools.txt 2>&1

WORKDIR /work
