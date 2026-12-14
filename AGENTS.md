# Repository guidance

*The World, Illustrated* publishes bilingual infographics on a static site and as
standalone printable PDFs. See [ROADMAP.md](ROADMAP.md) for proposed material
and the process for moving a topic into a GitHub issue.

Read `AGENTS.local.md` at the repository root if it exists.

## Materials and languages

- Provide English and Russian for each published guide, including the web
  page, SVG, and standalone PDF. Share the diagram, data, and layout across
  languages where possible.
- For quick-reference infographics, fit as much useful information as possible
  on one A4 sheet in each language while keeping it legible when printed at
  100% scale.
- Cite sources for facts, figures, and maps. Record the date, units, and
  geographic scope where they matter. Credit third-party assets and record
  their applicable license or permission.
- Keep generated files under `build/` or `dist/`. Track editable sources and
  input assets with the material.
- Keep [README.md](README.md) and [README.ru.md](README.ru.md) in sync when
  changing shared project information.

## Issues and pull requests

- Use the [new material form](.github/ISSUE_TEMPLATE/material.yml) for a
  guide and the [technical task form](.github/ISSUE_TEMPLATE/task.yml) for
  build, site, documentation, or maintenance work. Use the
  [pull request template](.github/pull_request_template.md) for PRs.
- Write issue and PR titles and descriptions in English by default. Follow
  the relevant form when creating an issue or PR through a CLI or API.
  Distinguish agreed scope from open questions and use verifiable acceptance
  criteria.
- For a roadmap topic, check existing issues and published guides for
  duplicates. Include the demand metric, period, and source in the new
  issue. Verify the issue link before removing that topic from the roadmap,
  and reference the issue number in the commit or PR that removes it.

## Verification

- Check changes to content against its sources. Inspect affected HTML, SVG,
  and PDF outputs in both languages when changing content or layout.
- Check browser and download links, language switching, and print layout
  where affected. Report the checks performed and their results in the PR.

## Licensing

- Original materials and their editable sources use
  [CC BY 4.0](LICENSE). Preserve attribution to **Sergey Zhunkov**.
- Record the author and CC BY 4.0 license URL in each PDF's metadata. Identify
  the license for the guide, SVG, and PDF on the download page. Reserve the
  printed footer for source citations and required third-party notices. Use the
  shared `guidesources` environment for both.
- Original site code and build scripts use [MIT](LICENSE-MIT).
