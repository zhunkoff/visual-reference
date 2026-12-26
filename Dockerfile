# check=skip=InvalidDefaultArgInFrom
# The ordinary build supplies the required immutable base from build-env/image.lock.
ARG BUILD_ENV_IMAGE
FROM ${BUILD_ENV_IMAGE}

WORKDIR /work
COPY justfile ./
COPY scripts/ scripts/
COPY site/ site/
COPY latex/ latex/
COPY materials/ materials/
COPY sections/ sections/

CMD ["just", "build", "check"]
