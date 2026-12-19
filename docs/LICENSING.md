# Lead-Brain source distribution

Lead-Brain-owned code is licensed under [GNU AGPL version 3 only](../LICENSE). Keep the [copyright and credits](../NOTICE), license and warranty disclaimer. Mark modified versions prominently with the change and date. Distribute covered derivatives under the same terms. Third-party code and data retain their own licenses.

## What the archive contains

The self-hosted source package includes editable code, migrations, dependency specifications, locks, build and installation scripts, documentation and notices. Users fetch dependencies and service images from their providers. The package excludes private configuration, collected data, dependency trees, generated bundles, browser binaries, containers and model weights. The separate Actor distribution is outside this review.

If users interact remotely with your modified version, prominently offer them free download of the corresponding source for that running revision, including local modifications and build scripts. Provide a working link in the UI and expose the offer to API users. A link to a different upstream revision is insufficient. See [AGPL sections 5–7 and 13](https://opensource.org/license/agpl-v3).

## Third-party notices

The [Phase 11 inventory](phase11-dependencies.tsv) records 331 Python package occurrences across five environments and 170 web entries. The [web lockfile](../web/package-lock.json) records the JavaScript dependencies. These lists document separately installed software. Metadata alone cannot clear compiled artifacts for redistribution.

- [Valkey 8.1.13](https://github.com/valkey-io/valkey/blob/8.1/COPYING) runs separately under [BSD-3-Clause](licenses/Valkey-COPYING.txt). Retain both copyrights, conditions and disclaimer in source and reproduce them in documentation or accompanying materials for binary redistribution. Do not imply endorsement. The redis Python package is a protocol client. Only explicit legacy conversion uses the operator’s existing Redis server image under its original terms.
- [Crawl4AI 0.9.6](licenses/Crawl4AI-0.9.6-LICENSE.txt) adds an attribution clause to Apache 2.0. Preserve the exact [credit](../NOTICE.crawl4ai) in distributions, web credits and command help. Include it in acknowledgments or a footnote for publications and prominently in public uses. AGPL section 7(b) permits reasonable attribution. The archive supplies an independent adapter and does not relicense or bundle the upstream implementation. Review the broader publication requirement before combining or redistributing it.
- [Browser Use 0.11.13](licenses/Browser-Use-0.11.13-LICENSE.txt) uses MIT terms. Keep its copyright and permission notice with copies or substantial portions. Retain [Apache 2.0](licenses/Apache-2.0.txt) and the [modification notice](../NOTICE) for the adapted Playwright policy.

## Prebuilt distribution is deferred

Before distributing images, generated browser assets, native packages or executables, inventory exact artifacts including OS, browser, fonts and transitive dependencies. Resolve ambiguous license metadata upstream. Retain applicable MIT, BSD, ISC, PSF, Apache and other texts, copyright notices, disclaimers and change records. Include required CC BY credits and modification indications for caniuse-lite data. Provide applicable MPL covered-file source, LGPL library source and relinking rights (including psycopg and libvips), and complete corresponding source and required installation information for GPL and AGPL components. Review bundled native libraries, codecs and model rights separately. Exclude material lacking redistribution permission, including unapproved Widevine builds. Data providers retain their own [usage terms](../README.md#discovery-and-privacy).
