// Every page is listed by id, so a missing page fails the build.

/** @type {import('@docusaurus/plugin-content-docs').SidebarsConfig} */
module.exports = {
  docs: [
    'index',
    {
      type: 'category',
      label: 'Getting Started',
      collapsed: true,
      items: ['installation', 'tautulli-login'],
    },
    {
      type: 'category',
      label: 'Getting Help',
      collapsed: true,
      items: [
        'frequently-asked-questions',
        'asking-for-support',
        'debugging',
      ],
    },
    {
      type: 'category',
      label: 'Using Tautulli',
      collapsed: true,
      items: [
        'notification-agents-guide',
        'custom-notification-conditions',
        'exporter-guide',
        '3rd-party-apis-guide',
      ],
    },
    {
      type: 'category',
      label: 'Extending Tautulli',
      collapsed: true,
      items: ['custom-scripts', 'api-reference'],
    },
    'changelog',
  ],
};
