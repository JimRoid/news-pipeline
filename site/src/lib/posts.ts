import { getCollection, type CollectionEntry } from 'astro:content';

export type Post = CollectionEntry<'posts'>;

export const SITE_NAME = 'News';
export const SITE_NAME_EN = 'Tech Digest';

export async function allPosts(): Promise<Post[]> {
  const posts = await getCollection('posts');
  return posts.sort((a, b) => b.data.pubDate.valueOf() - a.data.pubDate.valueOf());
}

export const postUrl = (p: Post) => '/p/' + p.data.slug + '/';

export function sourceName(p: Post): string {
  if (p.data.sourceName) return p.data.sourceName;
  const orig = p.data.sources.find((s) => s.kind !== 'discussion' && s.kind !== 'related') ?? p.data.sources[0];
  return orig?.name ?? '綜合來源';
}

export function sourceUrl(p: Post): string | undefined {
  return p.data.sourceUrl ?? p.data.sources[0]?.url;
}

export function hostOf(url?: string): string {
  if (!url) return '';
  try {
    return new URL(url).hostname.replace(/^www\./, '');
  } catch {
    return '';
  }
}

export const fmtDate = (d: Date) =>
  new Intl.DateTimeFormat('zh-TW', { year: 'numeric', month: '2-digit', day: '2-digit', timeZone: 'Asia/Taipei' })
    .format(d)
    .replace(/\//g, '/');

export const fmtDateTime = (d: Date) =>
  new Intl.DateTimeFormat('zh-TW', { dateStyle: 'long', timeStyle: 'short', timeZone: 'Asia/Taipei' }).format(d);
