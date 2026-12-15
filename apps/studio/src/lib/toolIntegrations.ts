// Tools that serve one outside service (`integration`) are listed apart from the general ones, under its name.

/** The heading tools that serve one outside service are listed under, apart from the general ones. */
export const INTEGRATIONS_TITLE = "Integrations";

/** `items` split into the general ones and, per service (in name order), the ones that serve it. */
export function byIntegration<T>(items: readonly T[], serviceOf: (item: T) => string | null | undefined): { general: T[]; services: { service: string; items: T[] }[] } {
  const general: T[] = [];
  const services = new Map<string, T[]>();
  for (const item of items) {
    const service = serviceOf(item);
    if (!service) general.push(item);
    else services.set(service, [...(services.get(service) ?? []), item]);
  }
  return { general, services: [...services].sort(([a], [b]) => a.localeCompare(b)).map(([service, list]) => ({ service, items: list })) };
}
