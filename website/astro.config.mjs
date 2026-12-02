// @ts-check
import { fileURLToPath } from 'node:url';
import { defineConfig, envField, fontProviders } from 'astro/config';
import tailwindcss from '@tailwindcss/vite';
import starlight from '@astrojs/starlight';
import cloudflare from '@astrojs/cloudflare';
import starlightLlmsTxt from 'starlight-llms-txt';
import starlightPageActions from 'starlight-page-actions';
import headingAnchors from './src/integrations/heading-anchors.mjs';
import peleDiagrams from './src/integrations/pele.mjs';

const astro_image_mode =
  process.env.BUB_ASTRO_IMAGE_MODE ?? (process.argv.includes('dev') ? 'dev' : 'build');

/** @type {import('@astrojs/cloudflare').Options['imageService']} */
const image_service =
  astro_image_mode === 'dev' ? 'cloudflare' : { build: 'compile', runtime: 'passthrough' };

export default defineConfig({
  // Preserve HTML-aware spacing between inline elements after the Astro 7 upgrade.
  compressHTML: true,
  // Prefetch internal pages on hover/touch for instant navigation across docs and site pages.
  prefetch: {
    prefetchAll: true,
    defaultStrategy: 'hover',
  },
  // The site has no per-user state; avoid provisioning an unused SESSION KV namespace.
  session: false,
  // The site is fully prerendered; Cloudflare Workers serves the generated static assets.
  adapter: cloudflare({
    // Prefer an explicit mode from the calling command so local docs workflows
    // stay deterministic. Fall back to the Astro command name for direct
    // `pnpm dev` / `pnpm build` usage inside `website/`.
    imageService: image_service,
    prerenderEnvironment: 'node',
  }),
  site: process.env.SITE_URL ?? 'https://bub.build',
  fonts: [
    {
      provider: fontProviders.fontsource(),
      name: 'Outfit',
      cssVariable: '--font-outfit',
      weights: ['100 900'],
      styles: ['normal'],
      subsets: ['latin', 'latin-ext'],
      fallbacks: [
        '-apple-system',
        'BlinkMacSystemFont',
        'Segoe UI',
        'Roboto',
        'Helvetica Neue',
        'Noto Sans',
        'Arial',
        'sans-serif',
      ],
    },
    {
      provider: fontProviders.fontsource(),
      name: 'JetBrains Mono',
      cssVariable: '--font-jetbrains-mono',
      weights: ['100 800'],
      styles: ['normal'],
      subsets: ['latin', 'latin-ext'],
      fallbacks: ['ui-monospace', 'monospace'],
    },
  ],
  env: {
    schema: {
      SITE_URL: envField.string({
        context: 'client',
        access: 'public',
        default: 'https://bub.build',
        optional: true,
        url: true,
      }),
    },
  },
  vite: {
    // Keep the dependency cache of `astro build` away from the one `astro dev`
    // uses. When both share `node_modules/.vite`, every build rewrites the
    // optimized deps and a running dev server answers with "There is a new
    // version of the pre-bundle" instead of hot-reloading.
    cacheDir:
      process.env.VITE_CACHE_DIR ??
      (astro_image_mode === 'dev' ? 'node_modules/.vite' : 'node_modules/.vite-build'),
    plugins: [tailwindcss()],
    resolve: {
      alias: {
        '@': fileURLToPath(new URL('./src', import.meta.url)),
        '@examples': fileURLToPath(new URL('./examples', import.meta.url)),
      },
    },
  },
  integrations: [
    // Let headings carry an explicit id so every locale shares the same anchor.
    headingAnchors(),
    // Transform Mermaid fences before Starlight highlights code blocks.
    peleDiagrams(),
    starlight({
      title: 'Bub',
      description: 'Build an agent in Python or customize the Bub application.',
      favicon: '/favicon.ico',
      head: [
        {
          tag: 'meta',
          attrs: {
            name: 'theme-color',
            content: '#ffffff',
            media: '(prefers-color-scheme: light)',
          },
        },
        {
          tag: 'meta',
          attrs: {
            name: 'theme-color',
            content: '#0a0a0a',
            media: '(prefers-color-scheme: dark)',
          },
        },
        {
          tag: 'link',
          attrs: {
            rel: 'icon',
            type: 'image/png',
            href: '/favicon-light.png',
            sizes: '64x64',
            media: '(prefers-color-scheme: light)',
            'data-favicon-theme': 'light',
          },
        },
        {
          tag: 'link',
          attrs: {
            rel: 'icon',
            type: 'image/png',
            href: '/favicon-dark.png',
            sizes: '64x64',
            media: '(prefers-color-scheme: dark)',
            'data-favicon-theme': 'dark',
          },
        },
        {
          tag: 'script',
          attrs: {
            src: '/favicon-theme.js',
            defer: true,
          },
        },
      ],
      logo: {
        light: './src/assets/bub-logo.png',
        dark: './src/assets/bub-logo-dark.png',
        alt: 'Bub',
      },
      components: {
        Head: './src/components/StarlightHead.astro',
        ThemeSelect: './src/components/ui/ThemeToggle.astro',
      },
      // Use the resolved file URL so Vite's module graph reliably
      // includes global.css on every Starlight docs page in dev mode.
      // (Astro scopes CSS per-page from the import graph; with a
      // relative path Vite occasionally fails to resolve / dedupe in
      // dev, leaving the docs route unstyled even though
      // `astro build` + preview both work.)
      customCss: [fileURLToPath(new URL('./src/styles/global.css', import.meta.url))],
      disable404Route: true,
      locales: {
        root: {
          label: 'English',
          lang: 'en',
        },
        'zh-cn': {
          label: '简体中文',
          lang: 'zh-CN',
        },
      },
      social: [{ icon: 'github', label: 'GitHub', href: 'https://github.com/bubbuild/bub' }],
      plugins: [
        starlightPageActions({
          position: 'table-of-contents',
          actions: {
            chatgpt: true,
            claude: true,
            githubCopilot: true,
            markdown: true,
          },
        }),
        starlightLlmsTxt({
          promote: ['docs/getting-started', 'docs/getting-started/**', 'docs/concepts/**'],
          demote: ['docs/migration/**'],
          customSelectors: {
            all: ['.sl-anchor-link'],
          },
          customSets: [
            {
              label: 'Core SDK',
              description:
                'Embed bub.core.Agent, tools, events, Tape memory, and HTTP services in Python.',
              paths: [
                'docs/getting-started',
                'docs/getting-started/**',
                'docs/concepts/**',
                'docs/sdk',
                'docs/sdk/**',
              ],
            },
            {
              label: 'Bub App',
              description:
                'Run and extend the Bub CLI, gateway, tools, skills, subagents, plugins, and deployment.',
              paths: ['docs/getting-started', 'docs/getting-started/**', 'docs/app/**'],
            },
            {
              label: 'Integrations',
              description:
                'Reuse the Bub app or integrate MCP, Agent Plugins, ACP, AG-UI, local models, storage, and observability.',
              paths: ['docs/integrations/**'],
            },
            {
              label: 'Reference',
              description:
                'CLI commands, settings, built-in tools, Python API, and plugin hooks reference.',
              paths: ['docs/reference/**'],
            },
          ],
          optionalLinks: [
            {
              label: 'GitHub Repository',
              url: 'https://github.com/bubbuild/bub',
              description: 'Source code, issues, and releases for Bub',
            },
            {
              label: 'Bub Hub',
              url: 'https://hub.bub.build',
              description: 'Discover community plugins and extensions',
            },
          ],
        }),
      ],
      sidebar: [
        {
          label: 'Get started',
          translations: { 'zh-CN': '开始' },
          items: [
            'docs/getting-started',
            'docs/getting-started/install',
            'docs/getting-started/quickstart',
          ],
        },
        {
          label: 'Concepts',
          translations: { 'zh-CN': '核心概念' },
          items: [
            'docs/concepts/agent',
            'docs/concepts/turn',
            'docs/concepts/tape',
            'docs/concepts/events',
          ],
        },
        {
          label: 'Use Bub App',
          translations: { 'zh-CN': '使用 Bub 应用' },
          items: [
            {
              label: 'Run',
              translations: { 'zh-CN': '运行' },
              collapsed: false,
              items: [
                'docs/app/workspace',
                'docs/app/configure',
                'docs/app/terminal',
                'docs/app/gateway',
              ],
            },
            {
              label: 'Extend',
              translations: { 'zh-CN': '扩展' },
              collapsed: false,
              items: [
                'docs/app/tools',
                'docs/app/skills',
                'docs/app/subagents',
                'docs/app/plugins',
              ],
            },
            {
              label: 'Distribute and deploy',
              translations: { 'zh-CN': '分发与部署' },
              collapsed: false,
              items: ['docs/app/distribution', 'docs/app/deploy'],
            },
          ],
        },
        {
          label: 'Build your own Bub Agent',
          translations: { 'zh-CN': '构建你的 Bub Agent' },
          items: [
            'docs/sdk',
            'docs/sdk/tools',
            'docs/sdk/events',
            'docs/sdk/tape',
            'docs/sdk/web-service',
          ],
        },
        {
          label: 'Integrations',
          translations: { 'zh-CN': '集成' },
          items: [
            'docs/integrations/reuse-app',
            'docs/integrations/mcp',
            {
              label: 'Portable Agent Plugins',
              translations: { 'zh-CN': '使用 Agent Plugins' },
              slug: 'docs/integrations/agent-plugins',
            },
            'docs/integrations/acp',
            'docs/integrations/ag-ui',
            'docs/integrations/local-models',
            'docs/integrations/storage',
            'docs/integrations/observability',
          ],
        },
        {
          label: 'Reference',
          translations: { 'zh-CN': '参考' },
          items: [
            'docs/reference/cli',
            'docs/reference/settings',
            'docs/reference/tools',
            'docs/reference/python-api',
            'docs/reference/hooks',
          ],
        },
        {
          label: 'Migration',
          translations: { 'zh-CN': '迁移' },
          items: ['docs/migration/v0-6'],
        },
      ],
    }),
  ],
});
