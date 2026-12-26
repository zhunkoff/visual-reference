English | [Русский](README.ru.md)

# The World, Illustrated

[world-illustrated.com](https://world-illustrated.com/) is an open educational
website offering visual guides across disciplines in English and Russian.

[English catalog](https://world-illustrated.com/en/) | [Russian catalog](https://world-illustrated.com/ru/)

Materials are available to read and share online. Visual reference guides
also provide SVGs and standalone printable PDFs for download. Each material
links to publicly accessible sources so readers can verify its key facts and figures.
Planned subject areas include history, sociology, literature, health, construction
and home improvement, electrical engineering, energy, and cooking.

This repository contains the editable materials, website code, and tools for
building, checking and publishing the site.

## Repository layout

- [materials/](materials/) — editable guides and input assets.
- [sections/](sections/) — localized section names and icons.
- [latex/](latex/) — shared guide layouts.
- [site/](site/) — website styles and catalog artwork.
- [build-env/](build-env/) — versioned build environment recipe and image reference.
- [scripts/](scripts/) — build, validation and deployment scripts.
- [.github/workflows/](.github/workflows/) — CI and deployment workflows.

Generated files are stored in the ignored `build/` and `dist/` directories.

## Build and preview

From a clean checkout, build with the pinned reference environment:

```sh
./scripts/build-image.sh
docker run --rm --platform linux/amd64 --user "$(id -u):$(id -g)" \
  --volume "$PWD:/work" world-illustrated-build just build check
```

With the required local dependencies installed, you can run `just build check`
directly on macOS and Linux. After the build, serve `dist/` locally:

```sh
python3 -m http.server 8000 --bind 127.0.0.1 --directory dist
```

Open [the local preview](http://127.0.0.1:8000/).

## Development and publishing

- [Development](DEVELOPMENT.md) — build requirements, preview with a different
  base path, and instructions for adding reference guides and sections.
- [Production deployment and recovery](DEPLOYMENT.md) — publication of a
  validated build, post-deployment checks and recovery.
- [Production hosting](HOSTING.md) — document root and SFTP configuration.
- [Repository guidance](AGENTS.md) — project priorities and working agreements.

## Roadmap

The [roadmap (in Russian)](ROADMAP.md) covers website development, proposed
materials, demand research and how proposals move into GitHub Issues.

## License

- **Materials** — Original text, infographics, illustrations, and their editable sources and published versions are licensed under [Creative Commons Attribution 4.0 International (CC BY 4.0)](LICENSE).
- **Code** — Original website code and build scripts are licensed under the [MIT License](LICENSE-MIT).

Third-party materials are subject to the terms given in their credits.

© 2026 Sergey Zhunkov
