import { defineCollection } from 'astro:content';
import { glob } from 'astro/loaders';
import { z } from 'astro/zod';

const posts = defineCollection({
  loader: glob({ pattern: '**/*.md', base: './src/content/posts' }),
  schema: z.object({
    title: z.string(),
    description: z.string(),
    pubDate: z.coerce.date(),
    slug: z.string(),
    lang: z.string().default('zh-TW'),
    category: z.string().optional(),
    topic: z.string().optional(),
    tags: z.array(z.string()).default([]),
    sources: z
      .array(z.object({ name: z.string(), url: z.string(), kind: z.string().optional() }))
      .default([]),
    sourceUrl: z.string().optional(),
    sourceTitle: z.string().optional(),
    sourceName: z.string().optional(),
    candidateId: z.string().optional(),
    score: z.number().optional(),
    heat: z
      .object({ points: z.number().optional(), comments: z.number().optional(), mentions: z.number().optional() })
      .optional(),
    cover: z.string().optional(),
    coverAlt: z.string().optional(),
    coverCredit: z.string().optional(),
    generatedBy: z.string(),
    mock: z.boolean().default(false),
  }),
});

export const collections = { posts };
