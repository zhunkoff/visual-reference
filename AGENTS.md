# Repository guidance

[*The World, Illustrated*](https://world-illustrated.com/) is an open educational
website offering visual guides across disciplines in English and Russian. The
website is the project's main product. This repository supports its development,
material authoring, validation, and publication.

See [ROADMAP.md](ROADMAP.md) for website development directions, proposed
materials, and the process for moving proposals into GitHub Issues. See
[DEVELOPMENT.md](DEVELOPMENT.md) for build and authoring instructions and
[DEPLOYMENT.md](DEPLOYMENT.md) for production deployment and recovery.

Read `AGENTS.local.md` at the repository root if it exists.

## Website priorities

- Prioritize changes that improve the usefulness of the site for visitors.
  Consider demand data when planning new materials and improvements.
- Design for desktop and mobile reading, accessible presentation, and clear
  navigation. Maintain a consistent visual identity across the website.
- Make materials discoverable by search engines. Maintain accurate localized
  page metadata, canonical URLs, language links, and crawl files.

## Materials and languages

- Provide English and Russian web pages for each published material. The web
  page is the primary publication format and may include additional explanations,
  data, or interactive illustrations when useful for readers.
- Provide a downloadable SVG and standalone printable PDF in both languages for
  every visual reference guide. Share the diagram, data, and layout across
  languages where possible. Define the publication outputs for other material
  formats in their issues and extend the site and build as needed.
- For quick-reference infographics, fit as much useful information as possible
  on one A4 sheet in each language while keeping it legible when printed at
  100% scale.
- Cite sources for facts, figures, and maps. Record the date, units, and
  geographic scope where they matter. Credit third-party assets and record
  their applicable license or permission.
- Keep generated files under `build/` or `dist/`. Track editable sources and
  input assets with the material.
- Keep both language versions of the README, development, and deployment
  documentation in sync when changing shared project information.

## Issues and pull requests

- Use the [new material form](.github/ISSUE_TEMPLATE/material.yml) for new
  publications and the [technical task form](.github/ISSUE_TEMPLATE/task.yml) for
  build, site, documentation, or maintenance work. Use the
  [pull request template](.github/pull_request_template.md) for PRs.
- Write issue and PR titles and descriptions in English by default. Follow
  the relevant form when creating an issue or PR through a CLI or API.
  Distinguish agreed scope from open questions and use verifiable acceptance
  criteria.
- For a roadmap proposal, check existing issues, website functionality, and
  published materials for duplicates as applicable. Include the expected outcome,
  the demand metric, period, and source for material topics, and supporting
  evidence for website improvements where available. Verify the issue link
  before removing the proposal from the roadmap, and reference the issue number
  in the commit or PR that removes it.

## Verification

- Check changes to content against its sources. Inspect affected web pages and
  guide SVG and PDF outputs in both languages when changing content or layout.
- Check desktop and mobile browser layouts, catalog navigation, language
  switching, download links, SEO metadata, and print layout where applicable.
  Report the checks performed and their results in the PR or change summary.
- After an approved production deployment, verify the affected publicly served
  pages and files according to the deployment procedure.

## Licensing

- Original materials and their editable sources use
  [CC BY 4.0](LICENSE). Preserve attribution to **Sergey Zhunkov**.
- Record the author and CC BY 4.0 license URL in each PDF's metadata. Identify
  the license for the material and its downloadable files on its page. Reserve the
  printed footer for source citations and required third-party notices. Use the
  shared `guidesources` environment for both.
- Original site code and build scripts use [MIT](LICENSE-MIT).
