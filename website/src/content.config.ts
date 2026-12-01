import { defineCollection } from 'astro:content';
import { docsLoader, i18nLoader } from '@astrojs/starlight/loaders';
import { docsSchema, i18nSchema } from '@astrojs/starlight/schema';
import { file, glob } from 'astro/loaders';
import { z } from 'astro/zod';
import { languages, type Locale } from './i18n/ui';

const localeValues = Object.keys(languages) as [Locale, ...Locale[]];

const posts = defineCollection({
  loader: glob({ pattern: '**/*.md', base: './src/content/posts' }),
  schema: z.object({
    title: z.string(),
    description: z.string(),
    date: z.coerce.date(),
    locale: z.enum(localeValues),
    tags: z.array(z.string()).optional(),
  }),
});

const userwall = defineCollection({
  loader: file('./src/data/userwall.yml'),
  schema: z.object({
    name: z.string(),
    handle: z.string(),
    platform: z.string().optional(),
    github: z.string().optional(),
    text: z.string(),
    ref: z.url().optional(),
  }),
});

const github = defineCollection({
  loader: async () => {
    const contributorLimit = 15;
    const apiBase = 'https://api.github.com';
    const headers: Record<string, string> = {
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
      ...(process.env.GITHUB_TOKEN ? { Authorization: `Bearer ${process.env.GITHUB_TOKEN}` } : {}),
    };

    let stars = 0;
    let contributors: Array<{
      login: string;
      avatar_url: string;
      html_url: string;
      contributions: number;
      type: string;
    }> = [];

    try {
      const [repoRes, contribRes] = await Promise.allSettled([
        fetch(`${apiBase}/repos/bubbuild/bub`, { headers, signal: AbortSignal.timeout(5_000) }),
        fetch(
          `${apiBase}/repos/bubbuild/bub/contributors?per_page=${contributorLimit + 10}&anon=false`,
          { headers, signal: AbortSignal.timeout(5_000) },
        ),
      ]);

      if (repoRes.status === 'fulfilled' && repoRes.value.ok) {
        const data = (await repoRes.value.json()) as { stargazers_count?: number };
        stars = data.stargazers_count ?? 0;
      }

      if (contribRes.status === 'fulfilled' && contribRes.value.ok) {
        const data = (await contribRes.value.json()) as Array<{
          login: string;
          avatar_url: string;
          html_url: string;
          contributions: number;
          type: string;
        }>;
        if (Array.isArray(data)) {
          contributors = data
            .filter((contributor) => contributor.type === 'User')
            .slice(0, contributorLimit)
            .map((contributor) => ({
              login: contributor.login,
              avatar_url: contributor.avatar_url,
              html_url: contributor.html_url,
              contributions: contributor.contributions,
              type: contributor.type,
            }));
        }
      }
    } catch {
      // Fall back to empty stats when offline or rate-limited.
    }

    const starsFormatted =
      stars <= 0
        ? undefined
        : stars >= 1_000
          ? `${(stars / 1_000).toFixed(1).replace(/\.0$/, '')}k`
          : String(stars);

    return [{ id: 'stats', stars, starsFormatted, contributors }];
  },
  schema: z.object({
    stars: z.number(),
    starsFormatted: z.string().optional(),
    contributors: z.array(
      z.object({
        login: z.string(),
        avatar_url: z.string(),
        html_url: z.string(),
        contributions: z.number(),
        type: z.string(),
      }),
    ),
  }),
});

export const collections = {
  docs: defineCollection({ loader: docsLoader(), schema: docsSchema() }),
  i18n: defineCollection({ loader: i18nLoader(), schema: i18nSchema() }),
  github,
  posts,
  userwall,
};
