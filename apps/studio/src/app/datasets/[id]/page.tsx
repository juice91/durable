import { permanentRedirect } from "next/navigation";
import { legacyTarget, routes } from "@/lib/routes";

/** `/datasets/:id` is now `/test-suites/:id`. A permanent redirect that keeps the query string; an id no path can carry goes to the list. */
export default async function DatasetRedirect({
  params,
  searchParams,
}: {
  params: Promise<{ id: string }>;
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const [{ id }, search] = await Promise.all([params, searchParams]);
  // `id` is the decoded path segment; rebuild the old pathname with it encoded again.
  permanentRedirect(legacyTarget(`/datasets/${encodeURIComponent(id)}`, search) ?? routes.testSuites());
}
