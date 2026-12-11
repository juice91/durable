import type { APIRoute } from "astro";
import { robotsTxt } from "../../scripts/seo.mjs";

// Generated, not a file in public/, so the sitemap line follows SITE_URL and SITE_BASE (a custom domain needs no edit).
export const GET: APIRoute = () => new Response(robotsTxt(), { headers: { "Content-Type": "text/plain; charset=utf-8" } });
