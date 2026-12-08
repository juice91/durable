import { permanentRedirect } from "next/navigation";
import { legacyTarget, routes } from "@/lib/routes";

/** `/datasets` is now `/test-suites` (the menu already said "Test suites"). A permanent redirect that keeps the query string. */
export default async function DatasetsRedirect({
  searchParams,
}: {
  searchParams: Promise<Record<string, string | string[] | undefined>>;
}) {
  const search = await searchParams;
  permanentRedirect(legacyTarget("/datasets", search) ?? routes.testSuites());
}
