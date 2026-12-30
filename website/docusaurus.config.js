// @ts-check
import {readFileSync} from 'node:fs';

const repo = 'https://github.com/Tautulli/Tautulli';
const baseDomain = 'docs.tautulli.com';
const releasedUrl = `https://${baseDomain}`;
const nightlyUrl = `https://nightly.${baseDomain}`;

// Cloudflare Workers sets WORKERS_CI_BRANCH in its builds.
// master is the released site. Every other branch is a preview with noindex.
// nightly uses nightlyUrl. The other branches use their own previewURL.
const branch = process.env.WORKERS_CI_BRANCH;
const nightly = branch === 'nightly';
const preview = Boolean(branch) && branch !== 'master';

// The newest version in the changelog.
const [, version] = readFileSync(
  new URL('../CHANGELOG.md', import.meta.url),
  'utf8',
).match(/## (v[\d.]+)/);

// Sanitize branch name (e.g., "feat/my-branch" -> "feat-my-branch")
// to match Cloudflare's preview slug and construct the Worker preview URL.
const branchSlug = branch
  ? branch.toLowerCase().replace(/[^a-z0-9-]/g, '-').replace(/^-+|-+$/g, '')
  : '';
const previewUrl = branchSlug
  ? `https://${branchSlug}.${baseDomain}`
  : '';

// generate-docs.py writes these pages. Their edit links open the source file.
const editSources = {
  'api-reference.md': 'website/docs/_api-reference.md',
  'changelog.md': 'website/docs/_changelog.md',
  'exporter-guide.md': 'website/docs/_exporter-guide.md',
};

/** @type {import('@docusaurus/types').Config} */
module.exports = {
  title: 'Tautulli',
  tagline: 'Monitor your Plex Media Server',
  favicon: 'img/favicon.ico',
  url:
    process.env.DOCS_URL ||
    (nightly ? nightlyUrl : preview ? previewUrl : releasedUrl),
  baseUrl: process.env.DOCS_BASE_URL || '/',
  noIndex: preview,
  // Pages build to installation.html. Cloudflare Pages serves it at
  // /installation and redirects /installation.html there.
  trailingSlash: false,

  onBrokenLinks: 'throw',
  onBrokenAnchors: 'throw',
  markdown: {
    // .md files are CommonMark. Only .mdx files get MDX parsing.
    format: 'detect',
    hooks: {onBrokenMarkdownLinks: 'throw'},
  },

  presets: [
    [
      'classic',
      /** @type {import('@docusaurus/preset-classic').Options} */
      ({
        docs: {
          routeBasePath: '/',
          sidebarPath: './sidebars.js',
          // Pull requests target nightly, and nightly holds everything on master.
          editUrl: ({docPath}) =>
            `${repo}/edit/nightly/${editSources[docPath] ?? `website/docs/${docPath}`}`,
        },
        blog: false,
        pages: false,
        theme: {customCss: './src/css/custom.css'},
      }),
    ],
  ],

  themes: [
    [
      '@easyops-cn/docusaurus-search-local',
      {
        hashed: 'filename',
        docsRouteBasePath: '/',
        indexBlog: false,
        indexPages: false,
      },
    ],
  ],

  themeConfig: {
    colorMode: {defaultMode: 'dark'},
    ...(nightly && {
      announcementBar: {
        content: `These docs follow the nightly branch and may describe unreleased changes. <a href="${releasedUrl}">Read the released docs</a>.`,
        backgroundColor: 'var(--ifm-color-emphasis-100)',
        textColor: 'var(--ifm-font-color-base)',
        isCloseable: false,
      },
    }),
    navbar: {
      title: 'Tautulli',
      logo: {alt: 'Tautulli', src: 'img/logo.svg'},
      items: [
        ...(preview ? [] : [{href: nightlyUrl, label: 'Nightly docs', position: 'right'}]),
        {href: 'https://tautulli.com/discord', label: 'Discord', position: 'right'},
        {href: repo, label: 'GitHub', position: 'right'},
      ],
    },
    footer: {
      copyright: `These docs cover Tautulli ${version}.<br>` +
        `Copyright © ${new Date().getFullYear()} Tautulli.<br>` +
        'Tautulli is not affiliated with, sponsored, or endorsed by Plex, Inc. Plex is a trademark of Plex, Inc.'
    }
  },
};
