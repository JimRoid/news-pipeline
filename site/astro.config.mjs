// @ts-check
import { defineConfig } from 'astro/config';
import sitemap from '@astrojs/sitemap';

// 本地原型用的展示網站。之後若要上線，把 site 改成正式網址。
export default defineConfig({
  site: process.env.SITE_URL || 'http://localhost:4321',
  integrations: [sitemap()],
});
