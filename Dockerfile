FROM debian:trixie-slim@sha256:8aa5a7bf5a1955bddbe7d74fcdd0b91ab30e74362a8b73af672b0481b35b44a0

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        fonts-dejavu-core just poppler-utils python3 python3-html5lib python3-pil texlive-lang-cyrillic \
        texlive-latex-extra texlive-luatex texlive-pictures \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /work
COPY justfile ./
COPY scripts/ scripts/
COPY site/ site/
COPY latex/ latex/
COPY materials/ materials/
COPY sections/ sections/

CMD ["just", "build", "check"]
